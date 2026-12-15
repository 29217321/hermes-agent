"""Server settings, read from environment variables and an optional Server/.env file."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from agent_settings import SettingsError
from agent_settings import validate as validate_settings
from host_install import HostInstall, InstallError

SERVER_DIR = Path(__file__).resolve().parent
# certbot keeps <domain>/fullchain.pem and privkey.pem here; TLS_MODE=files defaults to them.
LETSENCRYPT_LIVE = "/etc/letsencrypt/live"


class ConfigError(RuntimeError):
    """A required setting is missing or invalid."""


def parse_env_file(path: Path) -> dict[str, str]:
    """``KEY=VALUE`` lines; blank lines and ``#`` comments are skipped, one pair of quotes is stripped."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _default_podman_url() -> str:
    uid = os.getuid()
    return "unix:///run/podman/podman.sock" if uid == 0 else f"unix:///run/user/{uid}/podman/podman.sock"


LOCAL_HOST = "local"
_HOST_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


@dataclass(frozen=True)
class HostConfig:
    """One machine that runs agent containers through its (rootless) Podman API socket.

    ``podman_url`` is ``unix:///...`` on the server's own machine or
    ``ssh://user@host[:port]/run/user/<uid>/podman/podman.sock`` for another one.
    """

    name: str
    podman_url: str
    # Placement limit (agents creating or running here); None = unlimited, single-host setups only.
    max_agents: int | None = None
    # Private key for ssh:// hosts; the host key must already be in known_hosts.
    identity: str | None = None
    # A draining host keeps its agents but receives no new ones.
    draining: bool = False
    # Where this host keeps agent data (absolute path on that host); None = Settings.agent_data_root.
    data_root: str | None = None


@dataclass(frozen=True)
class Settings:
    database_url: str
    jwt_secret: str
    # 32-byte AES key for per-agent model API tokens (MODEL_CONFIG_KEY, base64).
    model_config_key: bytes = b""
    public_base_url: str = "http://localhost:8080"
    client_dir: Path = SERVER_DIR.parent / "Client"
    host: str = "0.0.0.0"
    port: int = 8080
    # Built-in HTTPS (see tls.py): "off" (plain HTTP on PORT), "files" (TLS_CERT_FILE / TLS_KEY_FILE, by default
    # certbot's /etc/letsencrypt/live/<PUBLIC_BASE_URL host>/) or "acme" (automatic Let's Encrypt).
    # With TLS, HTTP_PORT redirects to HTTPS (0 = no listener).
    tls_mode: str = "off"
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None
    http_port: int = 0
    acme_domains: tuple[str, ...] = ()
    acme_email: str = ""
    acme_directory_url: str = "https://acme-v02.api.letsencrypt.org/directory"
    tls_state_dir: Path = SERVER_DIR / "tls"
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    cookie_secure: bool = False
    verification_code_ttl_minutes: int = 15
    verification_resend_seconds: int = 60
    smtp_host: str = ""
    smtp_port: int = 465  # SMTP over SSL; any other port connects in plain text, then STARTTLS (SMTP_STARTTLS)
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    wechat_app_id: str = ""
    wechat_app_secret: str = ""
    wechat_mp_app_id: str = ""
    wechat_mp_app_secret: str = ""
    qq_app_id: str = ""
    qq_app_key: str = ""
    podman_url: str = field(default_factory=_default_podman_url)
    # User container data on each host: <root>/users/<user id>/containers/<container id>/hermes-home (see agent_runtime).
    agent_data_root: str = str(Path.home() / "multiusermgmt_data")
    # From AGENT_HOSTS_FILE; empty means one unlimited host "local" at podman_url (see hosts()).
    agent_hosts: tuple[HostConfig, ...] = ()
    agent_image: str = "docker.io/nousresearch/hermes-agent:latest"
    # Set: containers run the host's Hermes install (host_install.py) on agent_base_image instead of agent_image.
    hermes_install: HostInstall | None = None
    agent_base_image: str = "docker.io/library/ubuntu:24.04"
    agent_memory_limit: str = "2g"
    agent_cpus: float = 1.0
    agent_pids_limit: int = 512
    agent_env: Mapping[str, str] = field(default_factory=dict)
    agent_exec_timeout_seconds: int = 900
    # The Hermes Agent defaults of new agents (Server/.env, section "Hermes Agent defaults", init.sh asks):
    # the model an agent uses until its user configures its own, and its initial agent_settings.
    default_model_base_url: str = ""
    default_model_name: str = ""
    default_model_api_key: str = ""
    default_settings: Mapping[str, object] = field(default_factory=dict)
    max_agents_per_user: int = 3
    signup_bonus_cents: int = 1000
    agent_create_fee_cents: int = 200
    agent_message_fee_cents: int = 0
    currency: str = "CNY"

    @property
    def base_path(self) -> str:
        """The path PUBLIC_BASE_URL puts the app under ("" at the site root, e.g. "/AgentService" behind
        BackendService): cookie paths and redirects to the client start with it."""
        return urlsplit(self.public_base_url).path.rstrip("/")

    def container_image(self) -> str:
        return self.agent_base_image if self.hermes_install else self.agent_image

    def data_root(self, host: str) -> str:
        config = next((h for h in self.hosts() if h.name == host), None)
        return (config.data_root if config and config.data_root else self.agent_data_root).rstrip("/")

    def hosts(self) -> tuple[HostConfig, ...]:
        return self.agent_hosts or (HostConfig(LOCAL_HOST, self.podman_url),)


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value <= 0:
        raise ConfigError(f"{name} must be > 0")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _path(raw: str) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (SERVER_DIR / path).resolve()


def _model_config_key(raw: str) -> bytes:
    hint = ("MODEL_CONFIG_KEY must be 32 random bytes in base64; generate one with "
            "python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'")
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except (binascii.Error, ValueError):
        raise ConfigError(hint) from None
    if len(key) != 32:
        raise ConfigError(hint)
    return key


def _require_qualified_image(image: str, setting: str = "HERMES_AGENT_IMAGE") -> str:
    """Ubuntu's Podman has no unqualified-search registries, so ``hermes-agent:latest`` would never resolve."""
    first = image.split("/", 1)[0]
    if "/" not in image or not ("." in first or ":" in first or first == "localhost"):
        raise ConfigError(f"{setting} must include its registry, e.g. docker.io/{image} "
                          f"or localhost/{image}; got {image!r}")
    return image


def load_hosts_file(path: Path) -> tuple[HostConfig, ...]:
    """``{"hosts": [{"name", "podman_url", "max_agents", "identity"?, "draining"?}, ...]}``."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["hosts"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError(f"AGENT_HOSTS_FILE {path}: expected {{\"hosts\": [...]}} ({exc})") from None
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"AGENT_HOSTS_FILE {path}: \"hosts\" must be a non-empty list")
    hosts: list[HostConfig] = []
    for entry in entries:
        where = f"AGENT_HOSTS_FILE host {entry.get('name') if isinstance(entry, dict) else entry!r}"
        if not isinstance(entry, dict) or set(entry) - {"name", "podman_url", "max_agents", "identity", "draining", "data_root"}:
            raise ConfigError(f"{where}: allowed keys are name, podman_url, max_agents, identity, draining, data_root")
        name, url = entry.get("name"), entry.get("podman_url")
        if not isinstance(name, str) or not _HOST_NAME.match(name):
            raise ConfigError(f"{where}: name must be 1-32 lowercase letters, digits or '-'")
        scheme = urlsplit(url).scheme if isinstance(url, str) else ""
        if scheme not in {"unix", "ssh"}:
            # tcp:// would expose an unauthenticated, root-equivalent API on the network.
            raise ConfigError(f"{where}: podman_url must be unix:///... or ssh://user@host/...")
        if scheme == "ssh" and not (urlsplit(url).username and urlsplit(url).hostname and urlsplit(url).path):
            raise ConfigError(f"{where}: ssh podman_url must look like ssh://user@host[:port]/path/to/podman.sock")
        max_agents = entry.get("max_agents")
        if max_agents is None and len(entries) > 1:
            raise ConfigError(f"{where}: max_agents is required when there is more than one host")
        if max_agents is not None and (not isinstance(max_agents, int) or isinstance(max_agents, bool)
                                       or max_agents < 0):
            raise ConfigError(f"{where}: max_agents must be a whole number >= 0")
        identity = entry.get("identity")
        if identity is not None:
            identity = str(Path(identity).expanduser())
            if not Path(identity).is_file():
                raise ConfigError(f"{where}: identity file {identity} does not exist")
        data_root = entry.get("data_root")
        if data_root is not None and not (isinstance(data_root, str) and data_root.startswith("/")):
            raise ConfigError(f"{where}: data_root must be an absolute path on that host")
        hosts.append(HostConfig(name=name, podman_url=url, max_agents=max_agents, identity=identity,
                                draining=bool(entry.get("draining", False)), data_root=data_root))
    names = [host.name for host in hosts]
    if len(set(names)) != len(names):
        raise ConfigError(f"AGENT_HOSTS_FILE {path}: host names must be unique")
    return tuple(hosts)


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Real environment variables override values from ``Server/.env``."""
    if env is None:
        env_file = SERVER_DIR / ".env"
        merged = parse_env_file(env_file) if env_file.is_file() else {}
        merged.update(os.environ)
        env = merged

    def text(name: str, default: str = "") -> str:
        return env.get(name, default).strip() or default

    database_url = text("DATABASE_URL")
    if not database_url:
        raise ConfigError("DATABASE_URL is required, e.g. postgresql://hermes_mum:<password>@127.0.0.1:5432/multiusermgmt")
    jwt_secret = text("JWT_SECRET")
    if len(jwt_secret) < 32:
        raise ConfigError("JWT_SECRET must be at least 32 characters; generate one with "
                          "python3 -c 'import secrets; print(secrets.token_urlsafe(48))'")
    model_config_key = _model_config_key(text("MODEL_CONFIG_KEY"))
    public_base_url = text("PUBLIC_BASE_URL", "http://localhost:8080").rstrip("/")
    scheme = urlsplit(public_base_url).scheme
    if scheme not in {"http", "https"}:
        raise ConfigError("PUBLIC_BASE_URL must start with http:// or https://")

    agent_env: dict[str, str] = {}
    if agent_env_file := text("AGENT_ENV_FILE"):
        path = _path(agent_env_file)
        if not path.is_file():
            raise ConfigError(f"AGENT_ENV_FILE {path} does not exist")
        agent_env = parse_env_file(path)

    tls_mode = text("TLS_MODE", "off").lower()
    if tls_mode not in {"off", "files", "acme"}:
        raise ConfigError(f"TLS_MODE must be off, files or acme, got {tls_mode!r}")
    tls_on = tls_mode != "off"
    if tls_on and scheme != "https":
        raise ConfigError("TLS_MODE needs PUBLIC_BASE_URL to start with https://")
    tls_cert_file = tls_key_file = None
    if tls_mode == "files":
        # Default: certbot's layout for the PUBLIC_BASE_URL host, the certificate BackendService serves too.
        live = Path(LETSENCRYPT_LIVE) / (urlsplit(public_base_url).hostname or "")
        tls_cert_file = _path(text("TLS_CERT_FILE", str(live / "fullchain.pem")))
        tls_key_file = _path(text("TLS_KEY_FILE", str(live / "privkey.pem")))
        for path in (tls_cert_file, tls_key_file):
            # One message for both: a user who may not enter /etc/letsencrypt/live cannot tell them apart.
            if not (os.path.isfile(path) and os.access(path, os.R_OK)):
                raise ConfigError(f"TLS certificate file {path} does not exist or is not readable by this user "
                                  "(../init.sh grants the service user read access)")
    http_port = _int(env, "HTTP_PORT", 80 if tls_on else 0)
    acme_domains = tuple(d.strip().lower() for d in text("ACME_DOMAINS").split(",") if d.strip()) \
        or ((urlsplit(public_base_url).hostname or "",) if tls_mode == "acme" else ())
    if tls_mode == "acme" and not http_port:
        raise ConfigError("TLS_MODE=acme answers the CA on port 80: HTTP_PORT must not be 0")

    hermes_install = None
    if install_dir := text("HERMES_INSTALL_DIR"):
        root = _path(install_dir)
        hermes_install = HostInstall(root, _path(text("HERMES_INSTALL_HOME")) if text("HERMES_INSTALL_HOME")
                                     else root.parent)
        try:
            hermes_install.check()
        except InstallError as exc:
            raise ConfigError(str(exc)) from None

    agent_data_root = str(Path(text("AGENT_DATA_ROOT", str(Path.home() / "multiusermgmt_data"))).expanduser())
    if not agent_data_root.startswith("/"):
        raise ConfigError("AGENT_DATA_ROOT must be an absolute path (or start with ~/)")

    agent_hosts: tuple[HostConfig, ...] = ()
    if hosts_file := text("AGENT_HOSTS_FILE"):
        agent_hosts = load_hosts_file(_path(hosts_file))

    default_model_base_url = text("AGENT_DEFAULT_MODEL_BASE_URL").rstrip("/")
    default_model_name = text("AGENT_DEFAULT_MODEL_NAME")
    if default_model_base_url or default_model_name:
        if urlsplit(default_model_base_url).scheme not in {"http", "https"} or not urlsplit(default_model_base_url).netloc:
            raise ConfigError("AGENT_DEFAULT_MODEL_BASE_URL must be an http(s):// URL, e.g. https://api.example.com/v1")
        if not default_model_name:
            raise ConfigError("AGENT_DEFAULT_MODEL_NAME is required with AGENT_DEFAULT_MODEL_BASE_URL")
    defaults = {key: value for key, value in (("timezone", text("AGENT_DEFAULT_TIMEZONE")),
                                              ("approvals.mode", text("AGENT_DEFAULT_APPROVALS_MODE"))) if value}
    try:
        default_settings, _ = validate_settings(defaults, None)
    except SettingsError as exc:
        raise ConfigError(f"AGENT_DEFAULT_{exc.field.upper().replace('.', '_')}: {exc}") from None

    currency = text("CURRENCY", "CNY").upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ConfigError("CURRENCY must be a 3-letter ISO 4217 code")

    return Settings(
        database_url=database_url,
        jwt_secret=jwt_secret,
        model_config_key=model_config_key,
        public_base_url=public_base_url,
        client_dir=_path(text("CLIENT_DIR", str(SERVER_DIR.parent / "Client"))),
        host=text("HOST", "0.0.0.0"),
        port=_int(env, "PORT", 443 if tls_on else 8080, minimum=1),
        tls_mode=tls_mode,
        tls_cert_file=tls_cert_file,
        tls_key_file=tls_key_file,
        http_port=http_port,
        acme_domains=acme_domains,
        acme_email=text("ACME_EMAIL"),
        acme_directory_url=text("ACME_DIRECTORY_URL", "https://acme-v02.api.letsencrypt.org/directory"),
        tls_state_dir=_path(text("TLS_STATE_DIR", str(SERVER_DIR / "tls"))),
        access_token_ttl_minutes=_int(env, "ACCESS_TOKEN_TTL_MINUTES", 15, minimum=1),
        refresh_token_ttl_days=_int(env, "REFRESH_TOKEN_TTL_DAYS", 30, minimum=1),
        cookie_secure=_bool(env, "COOKIE_SECURE", scheme == "https"),
        verification_code_ttl_minutes=_int(env, "VERIFICATION_CODE_TTL_MINUTES", 15, minimum=1),
        verification_resend_seconds=_int(env, "VERIFICATION_RESEND_SECONDS", 60),
        smtp_host=text("SMTP_HOST"),
        smtp_port=_int(env, "SMTP_PORT", 465, minimum=1),
        smtp_user=text("SMTP_USER"),
        smtp_password=env.get("SMTP_PASSWORD", ""),
        smtp_from=text("SMTP_FROM"),
        smtp_starttls=_bool(env, "SMTP_STARTTLS", True),
        wechat_app_id=text("WECHAT_APP_ID"),
        wechat_app_secret=text("WECHAT_APP_SECRET"),
        wechat_mp_app_id=text("WECHAT_MP_APP_ID"),
        wechat_mp_app_secret=text("WECHAT_MP_APP_SECRET"),
        qq_app_id=text("QQ_APP_ID"),
        qq_app_key=text("QQ_APP_KEY"),
        podman_url=text("PODMAN_URL", _default_podman_url()),
        agent_hosts=agent_hosts,
        agent_data_root=agent_data_root,
        agent_image=_require_qualified_image(text("HERMES_AGENT_IMAGE", "docker.io/nousresearch/hermes-agent:latest")),
        hermes_install=hermes_install,
        agent_base_image=_require_qualified_image(text("AGENT_BASE_IMAGE", "docker.io/library/ubuntu:24.04"), "AGENT_BASE_IMAGE"),
        agent_memory_limit=text("AGENT_MEMORY_LIMIT", "2g"),
        agent_cpus=_float(env, "AGENT_CPUS", 1.0),
        agent_pids_limit=_int(env, "AGENT_PIDS_LIMIT", 512, minimum=16),
        agent_env=agent_env,
        agent_exec_timeout_seconds=_int(env, "AGENT_EXEC_TIMEOUT_SECONDS", 900, minimum=10),
        max_agents_per_user=_int(env, "MAX_AGENTS_PER_USER", 3, minimum=1),
        signup_bonus_cents=_int(env, "SIGNUP_BONUS_CENTS", 1000),
        agent_create_fee_cents=_int(env, "AGENT_CREATE_FEE_CENTS", 200),
        agent_message_fee_cents=_int(env, "AGENT_MESSAGE_FEE_CENTS", 0),
        currency=currency,
        default_model_base_url=default_model_base_url,
        default_model_name=default_model_name,
        default_model_api_key=text("AGENT_DEFAULT_MODEL_API_KEY"),
        default_settings=default_settings,
    )
