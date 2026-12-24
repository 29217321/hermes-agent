"""OpenAI chat-only relay. The selected model, destination and upstream credential are server-owned."""

import ipaddress
import json
import logging
import re
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

import attachments
from config import LOCAL_HOST, Settings
from deps import CurrentUserDep, PoolDep, SecretBoxDep, api_error
from policy import PUBLIC_ATTRIBUTES, alias
from security import token_digest

router = APIRouter(prefix="/api", tags=["models"])
logger = logging.getLogger(__name__)


_EFFORT_REJECTION = re.compile(
    r"""(?:unsupported|invalid|unknown|unrecognized|不支持|无效的?)\s*(?:parameter|value|argument|参数)?"""
    r"""(?:\s+for)?[:'"` ]*reasoning_effort\b"""
    r"""|\breasoning_effort['"` :]*(?:is\s+)?(?:not supported|unsupported|invalid|not allowed|must be|should be|不支持|无效)""",
    re.IGNORECASE,
)


async def _request_error(response: httpx.Response) -> tuple[bool, str, bool]:
    """Only return known categories and field names, never provider-supplied text."""
    if response.status_code not in (400, 403, 422):
        return False, "-", False
    body = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > 65536:
                return False, "-", False
            body.extend(chunk)
        document = json.loads(body)
    except (httpx.HTTPError, ValueError, RecursionError):
        logger.warning("Cannot decode model error response (HTTP %s)", response.status_code)
        return False, "-", False
    if not isinstance(document, dict):
        return False, "-", False
    error = document.get("error", document)
    if not isinstance(error, dict):
        return False, "-", False
    overflow = error.get("code") in ("context_length_exceeded", "context_window_exceeded")
    message = error.get("message")
    if response.status_code == 403:
        if error.get("code") == "access_denied" and message == "IP access denied by API-Key restrictions.":
            logger.warning("Model relay upstream_ip_denied=True: check the API key's outbound IP allowlist")
        return False, "-", False
    fields = ("reasoning_effort", "enable_thinking", "temperature", "top_p", "max_tokens",
              "max_completion_tokens", "tool_choice", "parallel_tool_calls", "tools", "stream_options",
              "response_format", "messages", "model")
    for field in fields:
        if error.get("param") == field:
            return overflow, field, field == "reasoning_effort"
    if isinstance(message, str):
        for field in fields:
            if field in message:
                rejected = not error.get("param") and bool(_EFFORT_REJECTION.search(message))
                return overflow, field, rejected
    return overflow, "-", False


@router.get("/models")
async def catalog(user: CurrentUserDep, pool: PoolDep):
    async with pool.connection() as conn:
        row = await (await conn.execute("""
            SELECT default_model_id, (SELECT jsonb_agg(attributes || jsonb_build_object('id',id) ORDER BY position)
                FROM platform_models WHERE enabled) AS models FROM platform_defaults""")).fetchone()
    models = (row["models"] or []) if row else []
    return {"default_model_id": row["default_model_id"] if row else None,
            "models": [{k: v for k, v in model.items() if k == "id" or k in PUBLIC_ATTRIBUTES} for model in models]}


def _matches_source(settings: Settings, host: str, source: str | None) -> bool:
    node = next((item for item in settings.hosts() if item.name == host), None)
    if not node:
        return False
    url = urlsplit(node.podman_url)
    if url.scheme == "unix":
        return host == LOCAL_HOST
    if url.scheme != "ssh" or not source or not url.hostname:
        return False
    try:
        peer = ipaddress.ip_address(source)
        if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped:
            peer = peer.ipv4_mapped
        return peer == ipaddress.IPv4Address(url.hostname)
    except ValueError:
        return False


@router.post("/relay/v1/chat/completions", include_in_schema=False)
async def completions(request: Request, pool: PoolDep, box: SecretBoxDep, payload: dict):
    bearer = request.headers.get("authorization", "")
    if not bearer.startswith("Bearer tg-"):
        raise api_error(401, "invalid_relay", "无效的智能体凭据")
    async with pool.connection() as conn:
        row = await (await conn.execute("""
            SELECT t.agent_id,t.host,c.host AS deployed_host,a.status AS agent_status,u.status AS user_status,
                   m.id,m.base_url,m.model,m.token_ciphertext,m.attributes
            FROM agent_relay_tokens t JOIN agents a ON a.id=t.agent_id
            JOIN users u ON u.id=a.user_id
            LEFT JOIN user_containers c ON c.user_id=a.user_id
            LEFT JOIN platform_defaults d ON d.singleton
            LEFT JOIN platform_models m ON m.enabled AND m.id=COALESCE(a.selected_model_id,d.default_model_id)
            WHERE t.digest=%s AND t.expires_at > clock_timestamp()
        """, (token_digest(bearer.removeprefix("Bearer ")),))).fetchone()
    if not row:
        raise api_error(401, "invalid_relay", "无效或已过期的智能体凭据")
    agent_id = row["agent_id"]
    # Only the loopback reverse proxy is trusted by Uvicorn; never parse client-supplied headers here.
    source = request.client.host if request.client else None
    if row["host"] != row["deployed_host"] or not _matches_source(request.app.state.settings, row["host"], source):
        logger.warning("Model relay rejected source for agent=%s host=%s peer=%s", agent_id, row["host"], source)
        raise api_error(403, "relay_source_denied", "智能体部署节点或请求来源不符")
    if (row["agent_status"] != "running" or row["user_status"] != "active" or not row["id"]
            or payload.get("model") != alias(row["id"])):
        raise api_error(403, "model_unavailable", "模型不可用或已切换，请重新启动对话")
    if not isinstance(payload.get("messages"), list):
        raise api_error(422, "invalid_messages", "缺少消息列表")
    await attachments.expand(pool, request.app.state, agent_id, payload["messages"])
    if not row["attributes"]["supports_tools"]:
        for field in ("tools", "tool_choice", "parallel_tool_calls"):
            payload.pop(field, None)
    if not row["attributes"]["supports_reasoning"]:
        payload.pop("reasoning_effort", None)
        payload.pop("reasoning", None)
    if not row["attributes"]["supports_vision"]:
        for message in payload["messages"]:
            parts = message.get("content") if isinstance(message, dict) else None
            if isinstance(parts, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in parts):
                raise api_error(422, "unsupported_vision", "该模型不支持图片")
    payload["model"] = row["model"]
    try:
        key = box.decrypt(row["token_ciphertext"], f"model:{row['id']}")
    except ValueError:
        raise api_error(503, "model_key_error", "模型配置不可用，请联系管理员") from None
    # Never forward caller headers, cookies, query strings or upstream redirects/errors.
    while True:
        outgoing = httpx.Request("POST", row["base_url"] + "/chat/completions", json=payload,
                                 headers={"Authorization": f"Bearer {key}"},
                                 extensions={"timeout": httpx.Timeout(300, connect=10).as_dict()})
        logger.info("Model relay agent=%s model=%s request_bytes=%d messages=%d",
                    agent_id, row["id"], len(outgoing.content), len(payload["messages"]))
        try:
            upstream = await request.app.state.http.send(outgoing, stream=True, follow_redirects=False)
        except httpx.HTTPError as exc:
            logger.warning("Model relay agent=%s model=%s transport=%s", agent_id, row["id"], type(exc).__name__)
            raise api_error(502, "model_unavailable", "模型服务连接失败") from None
        media = upstream.headers.get("content-type", "").partition(";")[0].strip().lower()
        if upstream.is_success and media in ("text/event-stream", "application/json"):
            break
        try:
            overflow, field, rejected_effort = (
                await _request_error(upstream) if media == "application/json" else (False, "-", False)
            )
        finally:
            await upstream.aclose()
        logger.warning("Model relay agent=%s model=%s upstream_status=%d context_overflow=%s field_hint=%s",
                       agent_id, row["id"], upstream.status_code, overflow, field)
        if overflow:
            raise api_error(400, "context_length_exceeded", "请求超过模型上下文窗口，请缩短输入、减少附件或开始新话题")
        if upstream.status_code in (400, 422):
            # Reasoning support does not imply support for OpenAI's optional effort control.
            if rejected_effort and "reasoning_effort" in payload:
                del payload["reasoning_effort"]
                logger.info("Model relay model=%s retrying without reasoning_effort", row["id"])
                continue
            hint = f"（参数提示：{field}）" if field != "-" else ""
            raise api_error(400, "model_request_rejected", f"模型服务拒绝了请求，请核对模型名称、能力和请求参数{hint}")
        raise api_error(429 if upstream.status_code == 429 else 502, "model_error", "模型服务请求失败")

    async def content():
        try:
            # Buffer one event line, not the entire stream. Do not echo provider auth diagnostics.
            async for line in upstream.aiter_lines():
                yield (line.replace(key, "[redacted]") + "\n").encode()
        finally:
            await upstream.aclose()

    return StreamingResponse(content(), media_type=media)
