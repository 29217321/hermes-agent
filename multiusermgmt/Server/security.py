"""Password hashing, opaque tokens, email codes and access-token JWTs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt

JWT_ALGORITHM = "HS256"
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_LEN = 2**14, 8, 1, 32


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    """scrypt (stdlib) with a random salt, encoded as ``scrypt$n$r$p$salt$digest``. CPU-bound: call off the event loop."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_LEN)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str | None) -> bool:
    try:
        algorithm, n, r, p, salt, digest = (encoded or "").split("$")
        cost = int(n), int(r), int(p)
        expected = _unb64(digest)
    except ValueError:
        return False
    if algorithm != "scrypt":
        return False
    actual = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=cost[0], r=cost[1], p=cost[2], dklen=len(expected))
    return hmac.compare_digest(actual, expected)


# Checked against when the email is unknown, so a miss costs as long as a wrong password.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_verification_code() -> str:
    return f"{secrets.randbelow(10**6):06d}"


def verification_code_digest(secret: str, user_id: uuid.UUID, code: str) -> str:
    """Keyed so a leaked table cannot be brute-forced offline over the 10^6 possible codes."""
    return hmac.new(secret.encode(), f"email-verify:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def create_access_token(secret: str, user_id: uuid.UUID, session_id: uuid.UUID, ttl_minutes: int) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": str(user_id), "sid": str(session_id), "typ": "access",
               "iat": now, "exp": now + timedelta(minutes=ttl_minutes)}
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def decode_access_token(secret: str, token: str) -> tuple[uuid.UUID, uuid.UUID]:
    """``(user_id, session_id)``; raises ``jwt.PyJWTError`` or ``ValueError`` for anything not a live access token."""
    payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM], options={"require": ["exp", "sub", "sid"]})
    if payload.get("typ") != "access":
        raise jwt.InvalidTokenError("not an access token")
    return uuid.UUID(str(payload["sub"])), uuid.UUID(str(payload["sid"]))
