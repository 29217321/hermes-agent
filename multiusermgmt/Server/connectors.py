"""Connectors: accounts and machines an agent may use for its user (配置智能体 → 连接器).

Each kind is a small form (``KINDS``): plain fields are stored as JSON, secret fields encrypted with the
agent's SecretBox (context ``<agent id>:<kind>``). Saving applies every enabled connector to the agent's
Hermes profile (agent_runtime.CONNECTORS_SCRIPT): ``connectors.json`` (mode 600, credentials included) and a
skill, ``skills/tanggou/tanggou-connectors/SKILL.md``, that tells the agent what is connected and how to use
it with the tools in its container (ssh, curl, Python's imaplib/smtplib). Hermes is not modified; the agent
uses the connectors through its own terminal tool, under its approval settings. The skill names no secret:
the agent reads them from the file when it needs them.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection

from host_install import AGENT_DATA_DIR
from secretbox import SecretBox


class ConnectorError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    type: str = "text"          # text | password | textarea | number | select | bool
    required: bool = False
    secret: bool = False        # encrypted; never returned; empty on save keeps the stored value
    default: object = None
    hint: str = ""
    options: tuple[tuple[str, str], ...] = ()  # select: (value, label)
    max_length: int = 500
    pattern: str = ""           # full-match regex for text fields
    show_if: tuple[str, str] | None = None     # only relevant when field == value


@dataclass(frozen=True)
class Kind:
    key: str
    title: str
    description: str
    fields: tuple[Field, ...]


_HOST = r"[A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:]+\]|[0-9A-Fa-f:]+"
_USER = r"[A-Za-z0-9._-][A-Za-z0-9._@-]{0,63}"

KINDS: dict[str, Kind] = {k.key: k for k in (
    Kind("local_pc", "连接本地电脑",
         "让智能体通过 SSH 登录你的电脑，在上面查看文件、运行命令。你的电脑需要开启 SSH 服务，并且能从互联网访问"
         "（有公网地址，或用路由器端口映射、frp 等内网穿透）。建议为智能体单独建一个权限受限的账户。",
         (Field("host", "电脑地址", required=True, pattern=_HOST, hint="公网 IP 或域名，例如 home.example.com"),
          Field("port", "SSH 端口", "number", required=True, default=22),
          Field("username", "登录用户名", required=True, pattern=_USER),
          Field("auth", "登录方式", "select", required=True, default="key",
                options=(("key", "SSH 私钥（推荐）"), ("password", "密码"))),
          Field("private_key", "SSH 私钥", "textarea", secret=True, max_length=16_000, show_if=("auth", "key"),
                hint="粘贴整段私钥（-----BEGIN … PRIVATE KEY----- 开头）。请为智能体单独生成一对密钥，并把公钥加入电脑的 authorized_keys"),
          Field("password", "登录密码", "password", secret=True, max_length=200, show_if=("auth", "password")),
          Field("work_dir", "默认工作目录", hint="可选，例如 /home/me/projects 或 D:\\work", max_length=300),
          Field("os", "电脑系统", "select", default="linux",
                options=(("linux", "Linux"), ("macos", "macOS"), ("windows", "Windows（OpenSSH）"))))),
    Kind("baidu_netdisk", "连接百度网盘",
         "让智能体通过百度网盘开放平台读写你的网盘文件。先在百度网盘开放平台（pan.baidu.com/union）创建应用，"
         "得到 AppKey 和 SecretKey，再按平台文档用授权码或设备码方式授权，得到 Refresh Token。"
         "智能体只能访问该应用的目录和你授权的范围。",
         (Field("app_key", "AppKey", required=True, pattern=r"[A-Za-z0-9]{8,64}"),
          Field("secret_key", "SecretKey", "password", required=True, secret=True, max_length=200),
          Field("refresh_token", "Refresh Token", "password", required=True, secret=True, max_length=1000,
                hint="有效期约 10 年；智能体每次刷新后会自己保存新的令牌。重新填写会替换它"),
          Field("app_dir", "应用目录", required=True, default="/apps/", max_length=300, pattern=r"/apps/[^\x00-\x1f]*",
                hint="通常是 /apps/<应用名称>，智能体默认在这里读写"))),
    Kind("qq_mail", "连接QQ邮箱",
         "让智能体通过 IMAP/SMTP 读取和发送你的 QQ 邮件。先在 QQ 邮箱网页版“设置 → 账户”中开启 IMAP/SMTP 服务，"
         "并生成授权码（不是 QQ 密码）。",
         (Field("email", "邮箱地址", required=True, pattern=r"[A-Za-z0-9._%+-]+@(qq|foxmail|vip\.qq)\.com",
                hint="例如 12345678@qq.com"),
          Field("auth_code", "授权码", "password", required=True, secret=True, max_length=100,
                hint="在 QQ 邮箱设置中生成的 16 位授权码"),
          Field("display_name", "发件人名称", max_length=100, hint="可选，发信时显示的名字"),
          Field("allow_send", "允许智能体发送邮件", "bool", default=False,
                hint="不勾选时智能体只能读取邮件；勾选后，它发信前也会先向你确认"))),
)}

SKILL_DIR = "skills/tanggou/tanggou-connectors"
CONNECTORS_FILE = "connectors.json"
BAIDU_TOKEN_FILE = "baidu_netdisk_token.json"


def schema() -> list[dict]:
    return [{"kind": k.key, "title": k.title, "description": k.description,
             "fields": [{"key": f.key, "label": f.label, "type": f.type, "required": f.required, "secret": f.secret,
                         "default": f.default, "hint": f.hint, "max_length": f.max_length,
                         "options": [{"value": v, "label": label} for v, label in f.options],
                         "show_if": list(f.show_if) if f.show_if else None} for f in k.fields]}
            for k in KINDS.values()]


def _relevant(field: Field, values: dict) -> bool:
    return field.show_if is None or values.get(field.show_if[0]) == field.show_if[1]


def validate(kind_key: str, config: dict, secrets: dict, stored_secrets: dict) -> tuple[dict, dict]:
    """(plain config, secrets to store) for a save; ``secrets`` values that are empty keep ``stored_secrets``."""
    kind = KINDS.get(kind_key)
    if kind is None:
        raise ConnectorError("kind", "不支持的连接器")
    plain: dict = {}
    for field in kind.fields:
        if field.secret:
            continue
        value = config.get(field.key, field.default)
        if field.type == "bool":
            value = bool(value)
        elif field.type == "number":
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
                raise ConnectorError(field.key, f"{field.label}必须是 1 到 65535 之间的整数")
        elif field.type == "select":
            if value not in {v for v, _ in field.options}:
                raise ConnectorError(field.key, f"请选择{field.label}")
        else:
            value = value.strip() if isinstance(value, str) else ""
            if len(value) > field.max_length or any(ord(c) < 0x20 for c in value):
                raise ConnectorError(field.key, f"{field.label}格式不正确")
            if value and field.pattern and not re.fullmatch(field.pattern, value):
                raise ConnectorError(field.key, f"{field.label}格式不正确")
        plain[field.key] = value
    stored: dict = {}
    for field in kind.fields:
        if not field.secret:
            continue
        given = secrets.get(field.key)
        if given is not None and not isinstance(given, str):
            raise ConnectorError(field.key, f"{field.label}格式不正确")
        value = given.strip() if given and given.strip() else stored_secrets.get(field.key, "")
        if len(value) > field.max_length:
            raise ConnectorError(field.key, f"{field.label}过长")
        if value:
            stored[field.key] = value
    for field in kind.fields:
        if field.required and _relevant(field, plain) and not (plain.get(field.key) if not field.secret else stored.get(field.key)):
            raise ConnectorError(field.key, f"请填写{field.label}")
    if kind_key == "local_pc":
        need = "private_key" if plain["auth"] == "key" else "password"
        if not stored.get(need):
            raise ConnectorError(need, "请填写" + ("SSH 私钥" if need == "private_key" else "登录密码"))
        if need == "private_key" and "PRIVATE KEY-----" not in stored[need]:
            raise ConnectorError(need, "SSH 私钥格式不正确")
        stored = {need: stored[need]}  # the other method's secret is dropped
    return plain, stored


# ---------- storage ----------

async def load_all(conn: AsyncConnection, box: SecretBox, agent_id: uuid.UUID) -> dict[str, dict]:
    """kind -> {enabled, config, secrets (decrypted), updated_at} for the configured connectors."""
    cur = await conn.execute(
        "SELECT kind, enabled, config, secrets, updated_at FROM agent_connectors WHERE agent_id = %s", (agent_id,))
    out = {}
    for row in await cur.fetchall():
        secrets = json.loads(box.decrypt(row["secrets"], f"{agent_id}:{row['kind']}")) if row["secrets"] else {}
        out[row["kind"]] = {"enabled": row["enabled"], "config": row["config"], "secrets": secrets,
                            "updated_at": row["updated_at"]}
    return out


async def save(conn: AsyncConnection, box: SecretBox, agent_id: uuid.UUID, kind: str, enabled: bool,
               config: dict, secrets: dict) -> None:
    blob = box.encrypt(json.dumps(secrets), f"{agent_id}:{kind}") if secrets else None
    await conn.execute(
        """INSERT INTO agent_connectors (agent_id, kind, enabled, config, secrets) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (agent_id, kind) DO UPDATE SET enabled = EXCLUDED.enabled, config = EXCLUDED.config,
                                                      secrets = EXCLUDED.secrets, updated_at = now()""",
        (agent_id, kind, enabled, json.dumps(config), blob))


async def delete(conn: AsyncConnection, agent_id: uuid.UUID, kind: str) -> None:
    await conn.execute("DELETE FROM agent_connectors WHERE agent_id = %s AND kind = %s", (agent_id, kind))


def summary(stored: dict[str, dict]) -> list[dict]:
    """What the page shows: every kind, its plain config and which secrets are set (never their values)."""
    items = []
    for kind in KINDS.values():
        entry = stored.get(kind.key)
        items.append({"kind": kind.key, "configured": entry is not None,
                      "enabled": bool(entry and entry["enabled"]),
                      "config": entry["config"] if entry else {},
                      "secrets_set": sorted(entry["secrets"]) if entry else [],
                      "updated_at": entry["updated_at"].isoformat() if entry and isinstance(entry["updated_at"], datetime)
                      else None})
    return items


# ---------- what the agent gets ----------

def profile_files(profile: str, stored: dict[str, dict]) -> tuple[str, str]:
    """(connectors.json, SKILL.md) for the enabled connectors; both empty when none is enabled."""
    enabled = {k: v for k, v in stored.items() if v["enabled"] and k in KINDS}
    if not enabled:
        return "", ""
    home = f"{AGENT_DATA_DIR}/profiles/{profile}"
    data = {k: {**v["config"], **v["secrets"]} for k, v in enabled.items()}
    return json.dumps(data, ensure_ascii=False, indent=2), _skill(home, enabled)


def _skill(home: str, enabled: dict[str, dict]) -> str:
    path = f"{home}/{CONNECTORS_FILE}"
    load = f'python3 -c "import json; c = json.load(open(\'{path}\'))[\'<连接器>\']"'
    parts = [f"""---
name: tanggou-connectors
description: "用户在唐狗平台为你配置的连接器：{'、'.join(KINDS[k].title for k in enabled)}。用户要求访问其电脑、网盘或邮箱时使用。"
version: 1.0.0
author: tanggou
metadata:
  hermes:
    tags: [Connectors, SSH, Email, Storage]
---

# 唐狗连接器

用户通过平台为你配置了下列连接器。凭据保存在 `{path}`（JSON，键为连接器名称）。规则：

- 只在用户要求或任务明确需要时使用连接器；涉及删除、覆盖、发送等改变外部数据的操作，先向用户说明并确认。
- 绝不在回复、日志或文件中写出凭据（密码、授权码、私钥、令牌）；用程序读取文件，不要用 cat 显示它。
- 这些设置由平台管理，不要修改 `{CONNECTORS_FILE}`。
"""]
    if "local_pc" in enabled:
        c = enabled["local_pc"]["config"]
        target = f"{c['username']}@{c['host']}"
        if c["auth"] == "key":
            how = (f"私钥在 JSON 的 `local_pc.private_key`。使用前写入临时文件（权限 600），例如：\n\n"
                   f"```bash\nKEY=$(mktemp) && chmod 600 \"$KEY\" && python3 -c \"import json; print(json.load(open('{path}'))"
                   f"['local_pc']['private_key'])\" > \"$KEY\"\n"
                   f"ssh -i \"$KEY\" -p {c['port']} -o StrictHostKeyChecking=accept-new {target} '<命令>'\nrm -f \"$KEY\"\n```")
        else:
            how = (f"密码在 JSON 的 `local_pc.password`，用 sshpass 传入（不要写在命令行里）：\n\n"
                   f"```bash\nexport SSHPASS=$(python3 -c \"import json; print(json.load(open('{path}'))['local_pc']['password'])\")\n"
                   f"sshpass -e ssh -p {c['port']} -o StrictHostKeyChecking=accept-new {target} '<命令>'\n```")
        parts.append(f"""## 连接本地电脑（local_pc）

用户的电脑：`{target}`，端口 {c['port']}，系统 {dict(KINDS['local_pc'].fields[7].options)[c['os']]}
{f"，默认工作目录 `{c['work_dir']}`" if c.get('work_dir') else ''}。{how}

复制文件用 `scp`（同样的 `-i`/`-P {c['port']}` 参数）。第一次连接会记录电脑的主机密钥；之后密钥变化时 ssh 会拒绝连接，这时停下来告诉用户，不要绕过。
""")
    if "baidu_netdisk" in enabled:
        c = enabled["baidu_netdisk"]["config"]
        state = f"{home}/{BAIDU_TOKEN_FILE}"
        parts.append(f"""## 连接百度网盘（baidu_netdisk）

使用百度网盘开放平台 xpan 接口，默认在 `{c['app_dir']}` 下读写。JSON 中有 `app_key`、`secret_key`、`refresh_token`。

- **令牌：** 当前令牌保存在 `{state}`（`access_token`、`refresh_token`、`expires_at`）。文件不存在时，用 JSON 里的 `refresh_token` 换取：
  `GET https://openapi.baidu.com/oauth/2.0/token?grant_type=refresh_token&refresh_token=…&client_id=<app_key>&client_secret=<secret_key>`。
  每次刷新都会得到**新的** refresh_token，旧的随即失效：立即把返回的 `access_token`、`refresh_token` 和到期时间写回 `{state}`（权限 600）。access_token 约 30 天有效，过期前刷新。
- **列目录：** `GET https://pan.baidu.com/rest/2.0/xpan/file?method=list&dir=<目录>&access_token=…`
- **文件信息与下载：** `GET https://pan.baidu.com/rest/2.0/xpan/multimedia?method=filemetas&fsids=[<fs_id>]&dlink=1&access_token=…`，再请求 `dlink&access_token=…`，请求头 `User-Agent: pan.baidu.com`。
- **上传：** 按文档依次调用 `precreate`、`superfile2`（分片，4 MB）和 `create`。
- 用 Python（urllib）或 curl 实现；接口返回 `errno` 非 0 时说明原因，不要重试太多次。
""")
    if "qq_mail" in enabled:
        c = enabled["qq_mail"]["config"]
        send = ("可以发送邮件，但每次发送前都要把收件人、主题和正文给用户确认。"
                if c.get("allow_send") else "**只允许读取邮件，不要发送任何邮件。**")
        parts.append(f"""## 连接QQ邮箱（qq_mail）

邮箱 `{c['email']}`，授权码在 JSON 的 `qq_mail.auth_code`。{send}

- **读取：** Python `imaplib.IMAP4_SSL("imap.qq.com", 993)`，`login(email, auth_code)`；先 `select("INBOX", readonly=True)` 再搜索，避免改变已读状态（除非用户要求）。用 `email` 模块解析邮件，注意解码中文主题和正文。
- **发送：** `smtplib.SMTP_SSL("smtp.qq.com", 465)`，`login(email, auth_code)`；发件人 `{c.get('display_name') or ''} <{c['email']}>`。
""")
    parts.append(f"\n读取凭据的通用写法：`{load}`\n")
    return "\n".join(parts)
