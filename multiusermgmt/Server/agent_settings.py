"""Per-agent Hermes settings a web user may change, and how they reach the agent's container.

Only the keys in ``SETTINGS`` can be set: each is a real Hermes ``config.yaml`` path (see
hermes_cli/config_defaults.py) with a type and bounds, so a user can tune the agent but cannot reach the
terminal backend, MCP servers, credentials or anything else that would leave the container's sandbox.
``soul`` is the agent's identity text (``$HERMES_HOME/SOUL.md``).

Values are stored in ``agent_settings`` and handed to the container as environment variables
(``settings_env``); ``agent_runtime.BOOT_SCRIPT`` applies them with ``hermes config set`` before the
gateway starts, and unsets keys that were managed here before but are not any more. They are enforced on
every container start, so the agent's own edits to these keys do not outlive a restart.

Hermes keeps a session's system prompt for its whole life (prompt caching), so a changed ``soul`` or
personality reaches the web console on its next session (``agents.console_session``).
"""

from __future__ import annotations

import json
import re
import uuid
import zoneinfo
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

SOUL_MAX_CHARS = 20_000
# Toolsets a user may switch off (agent.disabled_toolsets); names from toolsets.TOOLSETS.
TOOLSET_CHOICES = ("web", "search", "vision", "image_gen", "browser", "terminal", "file", "code_execution",
                   "skills", "memory", "session_search", "cronjob", "delegation", "todo", "tts")
_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
_TIMEZONE = re.compile(r"[A-Za-z0-9_+/-]{1,64}")


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: Literal["bool", "int", "float", "enum", "list", "name", "timezone"]
    label: str
    help: str
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None


SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec("agent.max_turns", "int", "单次任务最多轮数",
                "每条指令最多调用工具的轮数；不设置为不限制", minimum=1, maximum=1000),
    SettingSpec("agent.reasoning_effort", "enum", "推理强度",
                "支持推理的模型思考的深度；不设置为模型默认",
                choices=("minimal", "low", "medium", "high", "xhigh")),
    SettingSpec("agent.disabled_toolsets", "list", "禁用的工具集",
                "智能体不能使用的工具集", choices=TOOLSET_CHOICES),
    SettingSpec("agent.gateway_timeout", "int", "空闲超时（秒）",
                "智能体完全空闲多久后结束当前任务；0 为不限制", minimum=0, maximum=86_400),
    SettingSpec("display.personality", "name", "性格",
                "内置或 personalities 中定义的性格名称，如 concise、teacher"),
    SettingSpec("memory.memory_enabled", "bool", "长期记忆", "智能体是否记住跨对话的信息"),
    SettingSpec("memory.user_profile_enabled", "bool", "用户画像", "智能体是否维护对你的了解（偏好、习惯）"),
    SettingSpec("compression.enabled", "bool", "上下文压缩", "对话过长时自动压缩早期内容"),
    SettingSpec("compression.threshold", "float", "压缩阈值",
                "上下文占用达到模型窗口的这个比例时压缩", minimum=0.1, maximum=0.95),
    SettingSpec("approvals.mode", "enum", "危险命令审批",
                "manual：每次询问；smart：由模型判断；off：不审批", choices=("manual", "smart", "off")),
    SettingSpec("approvals.single_query_mode", "enum", "网页控制台的危险命令",
                "网页控制台无法当场审批：deny 拒绝并让智能体换个办法，approve 自动批准",
                choices=("deny", "approve")),
    SettingSpec("timezone", "timezone", "时区", "IANA 时区，如 Asia/Shanghai"),
)
SPECS = {spec.key: spec for spec in SETTINGS}


class SettingsError(ValueError):
    """``field`` is the offending key (or "soul")."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _check(spec: SettingSpec, value: Any) -> Any:
    def fail(message: str) -> SettingsError:
        return SettingsError(spec.key, f"{spec.label}（{spec.key}）{message}")

    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise fail("必须是 true 或 false")
        return value
    if spec.kind in {"int", "float"}:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise fail("必须是" + ("整数" if spec.kind == "int" else "数字"))
        # Range first: int/float comparison is exact, whereas float() of a huge JSON integer overflows. NaN fails here too.
        if not spec.minimum <= value <= spec.maximum:
            raise fail(f"必须在 {spec.minimum:g} 到 {spec.maximum:g} 之间")
        if spec.kind == "int" and not float(value).is_integer():
            raise fail("必须是整数")
        return int(value) if spec.kind == "int" else float(value)
    if spec.kind == "enum":
        if value not in spec.choices:
            raise fail("必须是 " + "、".join(spec.choices) + " 之一")
        return value
    if spec.kind == "list":
        if not isinstance(value, list) or any(item not in spec.choices for item in value):
            raise fail("只能包含 " + "、".join(spec.choices))
        return sorted(set(value), key=spec.choices.index)
    if not isinstance(value, str):
        raise fail("必须是文本")
    if spec.kind == "name":
        if not _NAME.fullmatch(value):
            raise fail("只能包含字母、数字、- 和 _（最多 40 个）")
        return value
    try:
        if not _TIMEZONE.fullmatch(value):
            raise ValueError(value)
        zoneinfo.ZoneInfo(value)
    except (ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
        raise fail("不是有效的时区") from None
    return value


def validate(settings: dict[str, Any], soul: str | None) -> tuple[dict[str, Any], str | None]:
    """The normalized settings and soul; a None value drops the key (back to Hermes' default)."""
    clean: dict[str, Any] = {}
    for key, value in settings.items():
        spec = SPECS.get(key)
        if spec is None:
            raise SettingsError(key, f"不支持的设置项：{key}")
        if value is not None:
            clean[key] = _check(spec, value)
    if soul is not None:
        soul = soul.replace("\r\n", "\n").strip()
        if any(ord(ch) < 32 and ch not in "\n\t" or ord(ch) == 127 for ch in soul):
            raise SettingsError("soul", "身份设定不能包含控制字符")
        if len(soul) > SOUL_MAX_CHARS:
            raise SettingsError("soul", f"身份设定最多 {SOUL_MAX_CHARS} 个字符")
        soul = soul or None
    return clean, soul


def _config_value(value: Any) -> str:
    """What ``hermes config set`` parses back to ``value`` (it coerces bools, numbers and JSON lists)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return json.dumps(value)
    return str(value)


def settings_env(settings: dict[str, Any], soul: str | None) -> dict[str, str]:
    """Container environment for BOOT_SCRIPT; empty when nothing is managed (Hermes' own defaults)."""
    env: dict[str, str] = {}
    lines = [f"{spec.key}={_config_value(settings[spec.key])}" for spec in SETTINGS if spec.key in settings]
    if lines:
        env["MUM_CONFIG_SET"] = "\n".join(lines)
    if soul is not None:
        env["MUM_SOUL"] = soul
    return env


def schema() -> list[dict[str, Any]]:
    return [{"key": s.key, "type": s.kind, "label": s.label, "help": s.help, "choices": list(s.choices),
             "minimum": s.minimum, "maximum": s.maximum} for s in SETTINGS]


async def load_settings_row(conn: AsyncConnection, agent_id: uuid.UUID) -> dict | None:
    cur = await conn.execute("SELECT settings, soul, updated_at FROM agent_settings WHERE agent_id = %s", (agent_id,))
    return await cur.fetchone()


async def load_agent_settings(conn: AsyncConnection, agent_id: uuid.UUID) -> tuple[dict[str, Any], str | None]:
    row = await load_settings_row(conn, agent_id)
    return (row["settings"], row["soul"]) if row else ({}, None)


async def save_agent_settings(conn: AsyncConnection, agent_id: uuid.UUID, settings: dict[str, Any],
                              soul: str | None) -> None:
    """Replaces the agent's settings and soul; nothing left means the row is removed."""
    if not settings and soul is None:
        await conn.execute("DELETE FROM agent_settings WHERE agent_id = %s", (agent_id,))
        return
    await conn.execute(
        """INSERT INTO agent_settings (agent_id, settings, soul) VALUES (%s, %s, %s)
           ON CONFLICT (agent_id) DO UPDATE SET settings = EXCLUDED.settings, soul = EXCLUDED.soul, updated_at = now()""",
        (agent_id, Jsonb(settings), soul))
