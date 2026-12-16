"""Built-in HTTPS, so no nginx is needed in front of the server.

``TLS_MODE=acme``  obtains and renews a Let's Encrypt (or any ACME CA) certificate by itself, answering
                   the HTTP-01 challenge on port 80. The certificate is reloaded without a restart.
``TLS_MODE=files`` serves a certificate you manage (e.g. certbot); it is reloaded when the files change.
                   By default it is certbot's /etc/letsencrypt/live/<PUBLIC_BASE_URL host>/, the same files
                   BackendService serves on 443; ../init.sh lets the service user read them, also after every
                   renewal (a certbot deploy hook), and then sets HTTP_PORT=0 so port 80 stays free for
                   ``certbot renew --standalone``.

With ``HTTP_PORT`` (80 by default) the server also listens there and redirects plain HTTP to the HTTPS
origin from ``PUBLIC_BASE_URL``; in ACME mode that listener also answers the CA's challenges.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import ssl
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from config import Settings

logger = logging.getLogger(__name__)

ACME_CHALLENGE_PREFIX = "/.well-known/acme-challenge/"
RENEW_BEFORE = dt.timedelta(days=30)
CHECK_INTERVAL_SECONDS = 12 * 3600
RETRY_INTERVAL_SECONDS = 3600
FILES_CHECK_INTERVAL_SECONDS = 3600
# Key and full chain in one file, so a renewal replaces both atomically.
CERT_BUNDLE = "certificate.pem"


def tls_context(certfile: Path, keyfile: Path | None = None) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    context.load_cert_chain(certfile, keyfile)
    return context


def certificate_expiry(certfile: Path) -> dt.datetime | None:
    """``notAfter`` of the first certificate in the file, or None when there is no readable certificate."""
    try:
        cert = x509.load_pem_x509_certificate(certfile.read_bytes())
    except (OSError, ValueError):
        return None
    return cert.not_valid_after_utc


def _certificate_names(certfile: Path) -> set[str]:
    try:
        cert = x509.load_pem_x509_certificate(certfile.read_bytes())
        return set(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                   .get_values_for_type(x509.DNSName))
    except (OSError, ValueError, x509.ExtensionNotFound):
        return set()


def _write_private(path: Path, data: bytes) -> None:
    """Atomic write, readable by the service user only."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)


class AcmeCertificates:
    """One certificate for ``settings.acme_domains``, kept in ``settings.tls_state_dir``.

    Blocking (``acme`` uses ``requests``): call ``ensure`` from a worker thread. ``challenges`` is
    shared with the port-80 listener, which serves ``token → key authorization`` while an order is open.
    """

    def __init__(self, settings: Settings, challenges: dict[str, str]) -> None:
        self._settings = settings
        self._challenges = challenges
        self._dir = settings.tls_state_dir
        self.bundle = self._dir / CERT_BUNDLE

    def needs_certificate(self, now: dt.datetime | None = None) -> bool:
        expiry = certificate_expiry(self.bundle)
        now = now or dt.datetime.now(dt.UTC)
        return (expiry is None or expiry - now < RENEW_BEFORE
                or _certificate_names(self.bundle) != set(self._settings.acme_domains))

    def ensure(self) -> bool:
        """Obtains a certificate when missing, expiring or for other domains; True when a new one was written."""
        if not self.needs_certificate():
            return False
        self._obtain()
        return True

    def _account_key(self):
        import josepy

        path = self._dir / "account-key.pem"
        if path.is_file():
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        else:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            _write_private(path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
        return josepy.JWKRSA(key=key)

    def _client(self):
        from acme import client, errors, messages

        account_file = self._dir / "account.json"
        net = client.ClientNetwork(self._account_key(), user_agent="hermes-multiusermgmt")
        directory = client.ClientV2.get_directory(self._settings.acme_directory_url, net)
        acme = client.ClientV2(directory, net)
        saved = json.loads(account_file.read_text()) if account_file.is_file() else {}
        if saved.get("directory") == self._settings.acme_directory_url and saved.get("uri"):
            net.account = messages.RegistrationResource(uri=saved["uri"], body=messages.Registration())
            return acme
        registration = messages.NewRegistration.from_data(
            email=self._settings.acme_email or None, terms_of_service_agreed=True)
        try:
            account = acme.new_account(registration)
        except errors.ConflictError as exc:  # this key already has an account at the CA
            account = messages.RegistrationResource(uri=exc.location, body=messages.Registration())
            net.account = account
        account_file.write_text(json.dumps({"directory": self._settings.acme_directory_url, "uri": account.uri}))
        return acme

    def _obtain(self) -> None:
        from acme import challenges, crypto_util, messages

        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        domains = list(self._settings.acme_domains)
        logger.info("Requesting a TLS certificate for %s from %s", ", ".join(domains),
                    self._settings.acme_directory_url)
        acme = self._client()
        key = ec.generate_private_key(ec.SECP256R1())
        key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        order = acme.new_order(crypto_util.make_csr(key_pem, domains))
        tokens: list[str] = []
        try:
            for authz in order.authorizations:
                if authz.body.status == messages.STATUS_VALID:
                    continue
                challenge = next((c for c in authz.body.challenges if isinstance(c.chall, challenges.HTTP01)), None)
                if challenge is None:
                    raise RuntimeError(f"the CA offers no HTTP-01 challenge for {authz.body.identifier.value}")
                response, validation = challenge.response_and_validation(acme.net.key)
                token = challenge.chall.encode("token")
                self._challenges[token] = validation
                tokens.append(token)
                acme.answer_challenge(challenge, response)
            deadline = dt.datetime.now() + dt.timedelta(seconds=120)
            order = acme.poll_and_finalize(order, deadline)
        finally:
            for token in tokens:
                self._challenges.pop(token, None)
        _write_private(self.bundle, key_pem + order.fullchain_pem.encode())
        logger.info("TLS certificate for %s valid until %s", ", ".join(domains), certificate_expiry(self.bundle))


def http_listener_app(settings: Settings, challenges: dict[str, str]):
    """Port-80 ASGI app: ACME HTTP-01 answers, everything else a redirect to the HTTPS origin."""
    origin = settings.public_base_url

    async def app(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        path: str = scope["path"]
        if path.startswith(ACME_CHALLENGE_PREFIX) and (answer := challenges.get(path[len(ACME_CHALLENGE_PREFIX):])):
            status, headers, body = 200, [(b"content-type", b"text/plain")], answer.encode()
        else:
            # Always to our own origin, never to the request's Host header (no open redirect).
            query = scope.get("query_string", b"").decode("latin-1")
            target = origin + path + (f"?{query}" if query else "")
            status, headers, body = 308, [(b"location", target.encode("latin-1"))], b""
        await send({"type": "http.response.start", "status": status,
                    "headers": headers + [(b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    return app


class _SecondaryServer(uvicorn.Server):
    """Leaves signal handling to the HTTPS server; it is stopped when that one stops."""

    @contextlib.contextmanager
    def capture_signals(self):  # uvicorn >= 0.29
        yield

    def install_signal_handlers(self) -> None:  # older uvicorn
        pass


async def _start_secondary(server: uvicorn.Server) -> asyncio.Task:
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()  # bind error etc.: uvicorn logs it and exits
            raise RuntimeError(f"port {server.config.port} listener stopped during start-up")
        await asyncio.sleep(0.05)
    return task


@contextlib.asynccontextmanager
async def management_listener(app):
    server = _SecondaryServer(uvicorn.Config(app, host="127.0.0.1", port=8443, lifespan="off",
                                             proxy_headers=False, access_log=False))
    task = await _start_secondary(server)
    try:
        yield
    finally:
        server.should_exit = True
        await task


def files_reloader(context: ssl.SSLContext, certfile: Path, keyfile: Path) -> Callable[[], Awaitable[None]]:
    """For TLS_MODE=files: a ``refresh`` that loads the pair into ``context`` once either file has changed."""
    stamp = (certfile.stat().st_mtime_ns, keyfile.stat().st_mtime_ns)

    async def refresh() -> None:
        nonlocal stamp
        current = (certfile.stat().st_mtime_ns, keyfile.stat().st_mtime_ns)
        if current == stamp:
            return
        # A scratch load first: certbot swaps the certificate and the key one at a time (and the key is
        # readable only once its deploy hook has run); a failed load_cert_chain on the live context would
        # leave it with the new certificate and no key, failing every handshake until the next check.
        tls_context(certfile, keyfile)
        context.load_cert_chain(certfile, keyfile)
        stamp = current
        logger.info("Reloaded TLS certificate from %s", certfile)

    return refresh


async def _keep_fresh(refresh: Callable[[], Awaitable[None]], interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await refresh()
        except Exception:
            logger.exception("TLS certificate refresh failed; retrying in %ss", RETRY_INTERVAL_SECONDS)
            interval = RETRY_INTERVAL_SECONDS
        else:
            interval = CHECK_INTERVAL_SECONDS


async def serve_https(app, settings: Settings, **uvicorn_options) -> None:
    challenges: dict[str, str] = {}
    secondary = None
    if settings.http_port:
        secondary = _SecondaryServer(uvicorn.Config(http_listener_app(settings, challenges), host=settings.host,
                                                    port=settings.http_port, lifespan="off", log_config=None,
                                                    access_log=False))
    secondary_task = await _start_secondary(secondary) if secondary else None
    refresher = None
    try:
        lock = threading.Lock()
        if settings.tls_mode == "acme":
            certificates = AcmeCertificates(settings, challenges)

            def obtain() -> bool:
                with lock:
                    return certificates.ensure()

            await asyncio.to_thread(obtain)
            context = tls_context(certificates.bundle)

            async def refresh() -> None:
                if await asyncio.to_thread(obtain):
                    context.load_cert_chain(certificates.bundle)  # new handshakes use it at once

            refresher = asyncio.create_task(_keep_fresh(refresh, CHECK_INTERVAL_SECONDS))
        else:
            certfile, keyfile = settings.tls_cert_file, settings.tls_key_file
            context = tls_context(certfile, keyfile)
            refresher = asyncio.create_task(_keep_fresh(files_reloader(context, certfile, keyfile),
                                                        FILES_CHECK_INTERVAL_SECONDS))

        config = uvicorn.Config(app, host=settings.host, port=settings.port, **uvicorn_options)
        config.load()
        config.ssl = context
        await uvicorn.Server(config).serve()
    finally:
        if refresher:
            refresher.cancel()
        if secondary:
            secondary.should_exit = True
            await secondary_task
