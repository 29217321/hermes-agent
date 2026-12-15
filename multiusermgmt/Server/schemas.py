"""Request and response bodies."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, EmailStr, Field, field_validator


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str | None = Field(default=None, max_length=64)


class VerifyEmailIn(BaseModel):
    email: EmailStr
    code: str = Field(pattern=r"^\d{6}$")
    # The password chosen at registration; binds the code to the person who chose it.
    password: str = Field(min_length=1, max_length=128)


class ResendCodeIn(BaseModel):
    email: EmailStr


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    # "desktop": the refresh token comes in the response body (no cookie); the web page keeps the cookie.
    client: Literal["web", "desktop"] = "web"


class RefreshIn(BaseModel):
    """A desktop client's refresh token (from a "desktop" login); the web page sends the cookie instead."""
    refresh_token: str = Field(min_length=1, max_length=200)


class UserOut(BaseModel):
    id: uuid.UUID
    email: str | None
    display_name: str


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"]
    expires_in: int
    user: UserOut
    # Only for a "desktop" login: keep it in the OS credential store; valid REFRESH_TOKEN_TTL_DAYS.
    refresh_token: str | None = None
    refresh_expires_in: int | None = None


class IdentityOut(BaseModel):
    id: int
    provider: Literal["wechat", "qq"]
    nickname: str | None
    avatar_url: str | None
    created_at: datetime
    last_login_at: datetime


class AccountOut(BaseModel):
    user_id: uuid.UUID
    email: str | None
    email_verified: bool
    # Email + password sign-in works; False for accounts created by WeChat / QQ until they bind an email.
    has_password: bool
    display_name: str
    balance_cents: int
    currency: str
    created_at: datetime
    identities: list[IdentityOut]


class LinkStartOut(BaseModel):
    # Provider page the browser opens next; the state cookie was set by this response.
    authorize_url: str


class BindEmailIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class ConfirmEmailIn(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class BillingRecordOut(BaseModel):
    id: int
    kind: str
    amount_cents: int
    balance_after_cents: int
    description: str
    agent_id: uuid.UUID | None
    created_at: datetime


class BillingPage(BaseModel):
    items: list[BillingRecordOut]
    next_before_id: int | None


def _no_control_chars(value: str, field: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field} must not contain control characters")
    return value


class ModelConfigIn(BaseModel):
    """An OpenAI-compatible chat endpoint, e.g. https://api.example.com/v1, and the model to use there."""

    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=200)
    # On update, omitted or empty keeps the stored token.
    api_token: str | None = Field(default=None, max_length=4096)

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str) -> str:
        value = _no_control_chars(value.strip(), "base_url").rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("base_url must be an http:// or https:// URL")
        if parts.username or parts.password or parts.fragment:
            raise ValueError("base_url must not contain credentials or a #fragment")
        return value

    @field_validator("model")
    @classmethod
    def _model(cls, value: str) -> str:
        value = _no_control_chars(value.strip(), "model")
        if not value:
            raise ValueError("model must not be blank")
        return value

    @field_validator("api_token")
    @classmethod
    def _token(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if any(ch.isspace() for ch in value):
            raise ValueError("api_token must not contain whitespace")
        return _no_control_chars(value, "api_token") or None


class ModelSummary(BaseModel):
    base_url: str
    model: str
    token_set: bool
    token_hint: str | None
    updated_at: datetime | None
    # The platform's default model (Server/.env, AGENT_DEFAULT_MODEL_*): the agent has no model of its own.
    platform_default: bool = False


class ModelConfigOut(BaseModel):
    configured: bool
    config: ModelSummary | None
    # What the agent uses while ``configured`` is false (null: no platform default either).
    platform_default: ModelSummary | None = None
    # False when the configuration was saved but the container could not be replaced to apply it.
    applied: bool = True
    apply_error: str | None = None


class AgentSettingsIn(BaseModel):
    """Replaces the agent's managed settings: keys from GET /api/agents/settings-schema; an omitted key (or
    null) goes back to Hermes' default. ``soul`` is the agent's identity (SOUL.md); null = Hermes' default."""

    settings: dict[str, bool | int | float | str | list[str] | None] = Field(default_factory=dict, max_length=50)
    soul: str | None = Field(default=None, max_length=20_000)
    # Start a fresh web-console session, so the new identity and settings take effect at once.
    new_session: bool = False


class AgentSettingsOut(BaseModel):
    settings: dict[str, bool | int | float | str | list[str]]
    soul: str | None
    updated_at: datetime | None
    console_session: int
    # False when the settings were saved but the container could not be replaced to apply them.
    applied: bool = True
    apply_error: str | None = None


class SettingFieldOut(BaseModel):
    key: str
    type: Literal["bool", "int", "float", "enum", "list", "name", "timezone"]
    label: str
    help: str
    choices: list[str]
    minimum: float | None
    maximum: float | None


class SettingsSchemaOut(BaseModel):
    fields: list[SettingFieldOut]
    soul_max_chars: int


class AgentCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    # JSON key "model_config"; the attribute differs because pydantic reserves model_config.
    llm: ModelConfigIn | None = Field(default=None, alias="model_config")
    # Hermes settings and identity the container starts with (same rules as PUT .../settings).
    settings: dict[str, bool | int | float | str | list[str] | None] = Field(default_factory=dict, max_length=50)
    soul: str | None = Field(default=None, max_length=20_000)

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("name must not be blank")
        return value


class AgentOut(BaseModel):
    id: uuid.UUID
    name: str
    status: Literal["creating", "running", "paused", "failed", "deleting"]
    # The agent's Hermes profile inside its user's container (one container per user).
    profile: str
    container_name: str
    container_id: str | None
    image: str
    error: str | None
    busy: bool
    created_at: datetime
    updated_at: datetime
    paused_at: datetime | None
    # Generation of the web console's Hermes session (POST .../console/new-session starts the next one).
    console_session: int = 0
    # The web console shows its key bar (配置智能体 → 控制台窗口).
    show_console_keys: bool = False
    model: ModelSummary | None = None
    # Live Podman state ("running", "exited", ...); "missing" when the container is gone, None when unknown.
    container_state: str | None = None


class AgentDeleteIn(BaseModel):
    # The agent's name, typed again by the user: the second confirmation of an irreversible delete.
    confirm_name: str = Field(min_length=1, max_length=64)


class AgentListOut(BaseModel):
    items: list[AgentOut]
    runtime_available: bool


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


class MessageOut(BaseModel):
    id: int
    role: Literal["user", "agent"]
    content: str
    exit_code: int | None
    created_at: datetime
