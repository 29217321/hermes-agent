"""Server settings, read from environment variables and an optional Server/.env file."""

from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

SERVER_DIR = Path(__file__).resolve().parent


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
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    cookie_secure: bool = False
    verification_code_ttl_minutes: int = 15
    verification_resend_seconds: int = 60
    smtp_host: str = ""
    smtp_port: int = 587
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
    agent_image: str = "docker.io/nousresearch/hermes-agent:latest"
    agent_memory_limit: str = "2g"
    agent_cpus: float = 1.0
    agent_pids_limit: int = 512
    agent_env: Mapping[str, str] = field(default_factory=dict)
    agent_exec_timeout_seconds: int = 900
    max_agents_per_user: int = 3
    signup_bonus_cents: int = 1000
    agent_create_fee_cents: int = 200
    agent_message_fee_cents: int = 0
    currency: str = "CNY"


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


def _require_qualified_image(image: str) -> str:
    """Ubuntu's Podman has no unqualified-search registries, so ``hermes-agent:latest`` would never resolve."""
    first = image.split("/", 1)[0]
    if "/" not in image or not ("." in first or ":" in first or first == "localhost"):
        raise ConfigError(f"HERMES_AGENT_IMAGE must include its registry, e.g. docker.io/{image} "
                          f"or localhost/{image}; got {image!r}")
    return image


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
        raise ConfigError("DATABASE_URL is required, e.g. postgresql://hermes_mum:<password>@127.0.0.1:5432/hermes_multiuser")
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
        port=_int(env, "PORT", 8080, minimum=1),
        access_token_ttl_minutes=_int(env, "ACCESS_TOKEN_TTL_MINUTES", 15, minimum=1),
        refresh_token_ttl_days=_int(env, "REFRESH_TOKEN_TTL_DAYS", 30, minimum=1),
        cookie_secure=_bool(env, "COOKIE_SECURE", scheme == "https"),
        verification_code_ttl_minutes=_int(env, "VERIFICATION_CODE_TTL_MINUTES", 15, minimum=1),
        verification_resend_seconds=_int(env, "VERIFICATION_RESEND_SECONDS", 60),
        smtp_host=text("SMTP_HOST"),
        smtp_port=_int(env, "SMTP_PORT", 587, minimum=1),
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
        agent_image=_require_qualified_image(text("HERMES_AGENT_IMAGE", "docker.io/nousresearch/hermes-agent:latest")),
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
    )
