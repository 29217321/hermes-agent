"""The installer and console publish the same validated, versioned policy."""

import json
import logging
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

import agent_settings
from agent_runtime import MANAGED_DIR, MAX_PROFILE_FILE_MIB, RELAY_DIR, AgentRuntime, RuntimePolicy, RuntimeUnavailable
from config import Settings
from schemas import ModelConfigIn
from secretbox import SecretBox


class CatalogEntry(ModelConfigIn):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: UUID
    name: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=500)
    supports_vision: bool = False
    supports_tools: bool = True
    supports_reasoning: bool = False
    enabled: bool = True
    key_set: bool = False

    @model_validator(mode="after")
    def endpoint(self):
        url = urlsplit(self.base_url)
        if (not self.base_url.startswith("https://") or any(c in self.base_url for c in "?\\# @")
                or url.port == 0):
            raise ValueError("模型地址必须使用 HTTPS，不能包含查询参数")
        if self.api_token and not self.api_token.isascii():
            raise ValueError("模型密钥必须使用 ASCII")
        return self


PUBLIC_ATTRIBUTES = {"name", "version", "description", "supports_vision", "supports_tools", "supports_reasoning"}
MAX_ATTACHMENTS = 5


class Storage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    images_mb: int = Field(10, ge=1, le=30)
    files_mb: int = Field(10, ge=1, le=MAX_PROFILE_FILE_MIB)
    audio_mb: int = Field(20, ge=1, le=MAX_PROFILE_FILE_MIB)
    video_mb: int = Field(100, ge=1, le=MAX_PROFILE_FILE_MIB)
    agent_mb: int = Field(500, ge=1, le=1048576)
    user_mb: int = Field(2048, ge=1, le=1048576)
    count: int = Field(MAX_ATTACHMENTS, ge=1, le=MAX_ATTACHMENTS)
    draft_hours: int = Field(24, ge=1, le=720)
    keep_days: int = Field(30, ge=1, le=365)


CatalogName = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\s,\x00-\x1f\x7f]+$")]
ESSENTIAL_SKILLS = {"hermes-agent"}


class Policy(BaseModel):
    storage: Storage = Field(default_factory=Storage)
    model_config = ConfigDict(extra="forbid")
    config_version: int = Field(default=0, ge=0)
    models: list[CatalogEntry] = Field(default_factory=list, max_length=100)
    default_model_id: UUID | None = None
    timezone: str = "Asia/Shanghai"
    approvals: Literal["manual", "smart", "off"] = "manual"
    max_turns: int = Field(default=60, ge=1, le=500)
    disabled_toolsets: list[CatalogName] = Field(default_factory=list, max_length=512)
    disabled_skills: list[CatalogName] = Field(default_factory=list, max_length=1024)
    memory_mb: int = Field(default=2048, ge=256, le=1048576)
    cpus: float = Field(default=1, ge=0.1, le=256)
    pids: int = Field(default=512, ge=16, le=65536)
    timeout: int = Field(default=900, ge=10, le=86400)

    @model_validator(mode="after")
    def check(self):
        agent_settings.validate({"timezone": self.timezone}, None)
        if ESSENTIAL_SKILLS.intersection(self.disabled_skills):
            raise ValueError("Hermes 必需技能不可单独禁用")
        if any(len(items) != len(set(items)) for items in (self.disabled_toolsets, self.disabled_skills)):
            raise ValueError("工具集或 Skills 重复")
        enabled = {m.id for m in self.models if m.enabled}
        if len({m.id for m in self.models}) != len(self.models):
            raise ValueError("模型 ID 重复")
        if (enabled or self.default_model_id) and self.default_model_id not in enabled:
            raise ValueError("请选择已启用的默认模型")
        return self


READ_POLICY = """
    SELECT d.policy, d.config_version, d.updated_at, d.default_model_id,
        COALESCE((SELECT jsonb_agg(m.attributes || jsonb_build_object(
            'id',m.id,'base_url',m.base_url,'model',m.model,'enabled',m.enabled,'key_set',true)
            ORDER BY m.position) FROM platform_models m), '[]') AS models
    FROM platform_defaults d
"""


def unpack(row: dict | None) -> dict:
    if not row:
        return {**Policy().model_dump(), "updated_at": None}
    values = row.pop("policy")
    values["storage"] = Storage.model_validate(values.get("storage", {})).model_dump()
    row["models"] = [{k: v for k, v in model.items() if k in CatalogEntry.model_fields}
                     for model in row["models"]]
    return {**values, **row}


def read_policy(conn: psycopg.Connection) -> dict:
    return unpack(conn.execute(READ_POLICY).fetchone())


def save_policy(conn: psycopg.Connection, box: SecretBox, policy: Policy) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('tanggou:policy'))")
    current = conn.execute("SELECT config_version FROM platform_defaults").fetchone()
    if policy.config_version != (current["config_version"] if current else 0):
        raise ValueError("配置已更新，请刷新页面后再保存")
    for index, entry in enumerate(policy.models):
        if entry.api_token:
            token = box.encrypt(entry.api_token, f"model:{entry.id}")
        else:
            old = conn.execute("SELECT token_ciphertext FROM platform_models WHERE id=%s AND base_url=%s",
                               (entry.id, entry.base_url)).fetchone()
            if not old:
                raise ValueError("新增模型或更换地址时必须填写密钥")
            token = old["token_ciphertext"]
        public = entry.model_dump(include=PUBLIC_ATTRIBUTES)
        conn.execute("""INSERT INTO platform_models(id,attributes,base_url,model,enabled,token_ciphertext,position)
            VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET
            attributes=excluded.attributes, base_url=excluded.base_url, model=excluded.model,
            enabled=excluded.enabled, token_ciphertext=excluded.token_ciphertext, position=excluded.position""",
                     (entry.id, Jsonb(public), entry.base_url, entry.model, entry.enabled, token, index))
    settings = policy.model_dump(exclude={"models", "default_model_id", "config_version"})
    conn.execute("""INSERT INTO platform_defaults(default_model_id,policy) VALUES (%s,%s)
        ON CONFLICT (singleton) DO UPDATE SET default_model_id=excluded.default_model_id, policy=excluded.policy,
        config_version=platform_defaults.config_version+1, updated_at=now()""",
                 (policy.default_model_id, Jsonb(settings)))
    try:
        conn.execute("DELETE FROM platform_models WHERE NOT (id=ANY(%s::uuid[]))", ([m.id for m in policy.models],))
    except psycopg.errors.ForeignKeyViolation:
        raise ValueError("模型仍被智能体使用，请先禁用或切换模型") from None
    conn.execute("""UPDATE agents SET config_sync_status='pending',config_sync_error=NULL
                    WHERE status IN ('creating','running','paused')""")


def publish(database_url: str, box: SecretBox, policy: Policy) -> None:
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        save_policy(conn, box, policy)


async def validate_startup(pool, box: SecretBox, public_url: str) -> None:
    async with pool.connection() as conn:
        row = await (await conn.execute(READ_POLICY)).fetchone()
        if not row:
            return
        data = unpack(row)
        data.pop("updated_at")
        settings = Policy.model_validate(data)
        if settings.default_model_id and not public_url.startswith("https://"):
            raise ValueError("PUBLIC_BASE_URL must use HTTPS for model relay")
        keys = await (await conn.execute("SELECT id,token_ciphertext FROM platform_models")).fetchall()
        for key in keys:
            box.decrypt(key["token_ciphertext"], f"model:{key['id']}")


def alias(model_id: UUID) -> str:
    return f"tanggou-{model_id.hex}"


def runtime_policy(row: dict) -> RuntimePolicy:
    values = row["policy"] or Policy().model_dump()
    return RuntimePolicy(memory_mb=values["memory_mb"], cpus=values["cpus"], pids=values["pids"],
                         timeout=values["timeout"])


def relay_certificate(settings: Settings) -> str:
    if not settings.tls_cert_file:
        return ""
    # Re-encode only the public leaf: a PEM file may also contain a private key.
    cert = x509.load_pem_x509_certificate(settings.tls_cert_file.read_bytes())
    if cert.issuer != cert.subject:
        return ""
    return cert.public_bytes(Encoding.PEM).decode("ascii").strip()


def managed_files(values: dict, public_url: str, certificate: str) -> tuple[str, str]:
    relay_url = public_url.rstrip("/") + "/api/relay/v1"
    # Hermes caches key_cmd results. Report remaining lifetime, never a fresh TTL on each read.
    provider = {
        "base_url": relay_url, "api_mode": "chat_completions", "ssl_verify": True,
        "key_cmd": (
            f'set -eu; read -r expiry token < {RELAY_DIR}/"$(basename "$HERMES_HOME")"; '
            'ttl=$((expiry - $(date +%s))); test "$ttl" -gt 5; '
            """printf '{"access_token":"%s","expires_in":%s}\\n' "$token" "$ttl" """
        ),
    }
    if certificate:
        provider["ssl_ca_cert"] = f"{MANAGED_DIR}/relay.crt"
    managed = {
        "model": {"provider": "custom:tanggou-relay", "base_url": relay_url,
                  "api_mode": "chat_completions"},
        "providers": {"tanggou-relay": provider},
        "approvals": {"mode": values["approvals"], "single_query_mode": "deny"},
        "terminal": {"backend": "local"},
        "mcp": {"auto_reload_on_config_change": False},
    }
    # Catalog aliases only. No provider addresses, provider credentials or user input in dotenv.
    names = ",".join(alias(UUID(item["id"])) for item in values["models"] if item["enabled"])
    return json.dumps(managed), f"TANGGOU_MODELS={names}\nTANGGOU_POLICY_VERSION={values['config_version']}"


def sync_hosts(settings: Settings, runtime: AgentRuntime, *, check: bool = False) -> list[str]:
    failed = []
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        # Serialize installer, admin saves and retries; never publish an earlier caller's stale snapshot.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('tanggou:policy'))")
        values = read_policy(conn)
        if not values["config_version"]:
            raise ValueError("尚未初始化平台策略")
        try:
            certificate = relay_certificate(settings)
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("Cannot read the relay TLS certificate; policy not published")
            return [host.name for host in settings.hosts()]
        config, dotenv = managed_files(values, settings.public_base_url, certificate)
        for host in settings.hosts():
            try:
                runtime.sync_policy(host.name, config, dotenv, certificate, check=check)
            except RuntimeUnavailable:
                logging.getLogger(__name__).exception("Global policy sync failed on %s", host.name)
                failed.append(host.name)
    return failed
