"""OpenAI chat-only relay. The selected model, destination and upstream credential are server-owned."""

import hmac
import json
import logging
from uuid import UUID

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

import attachments
from deps import CurrentUserDep, PoolDep, SecretBoxDep, api_error
from policy import PUBLIC_ATTRIBUTES, alias

router = APIRouter(prefix="/api", tags=["models"])
logger = logging.getLogger(__name__)


async def _request_error(response: httpx.Response) -> tuple[bool, str]:
    """Only return known categories and field names, never provider-supplied text."""
    if response.status_code not in (400, 403, 422):
        return False, "-"
    body = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > 65536:
                return False, "-"
            body.extend(chunk)
        document = json.loads(body)
    except (httpx.HTTPError, ValueError, RecursionError):
        logger.warning("Cannot decode model error response (HTTP %s)", response.status_code)
        return False, "-"
    if not isinstance(document, dict):
        return False, "-"
    error = document.get("error", document)
    if not isinstance(error, dict):
        return False, "-"
    overflow = error.get("code") in ("context_length_exceeded", "context_window_exceeded")
    message = error.get("message")
    if response.status_code == 403:
        if error.get("code") == "access_denied" and message == "IP access denied by API-Key restrictions.":
            logger.warning("Model relay upstream_ip_denied=True: check the API key's outbound IP allowlist")
        return False, "-"
    fields = ("reasoning_effort", "enable_thinking", "temperature", "top_p", "max_tokens",
              "max_completion_tokens", "tool_choice", "parallel_tool_calls", "tools", "stream_options",
              "response_format", "messages", "model")
    for field in fields:
        if error.get("param") == field:
            return overflow, field
    if isinstance(message, str):
        for field in fields:
            if field in message:
                return overflow, field
    return overflow, "-"


@router.get("/models")
async def catalog(user: CurrentUserDep, pool: PoolDep):
    async with pool.connection() as conn:
        row = await (await conn.execute("""
            SELECT default_model_id, (SELECT jsonb_agg(attributes || jsonb_build_object('id',id) ORDER BY position)
                FROM platform_models WHERE enabled) AS models FROM platform_defaults""")).fetchone()
    models = (row["models"] or []) if row else []
    return {"default_model_id": row["default_model_id"] if row else None,
            "models": [{k: v for k, v in model.items() if k == "id" or k in PUBLIC_ATTRIBUTES} for model in models]}


@router.post("/relay/v1/chat/completions", include_in_schema=False)
async def completions(request: Request, pool: PoolDep, box: SecretBoxDep, payload: dict):
    bearer = request.headers.get("authorization", "")
    try:
        agent_id = UUID(hex=bearer.removeprefix("Bearer tg-").partition(".")[0])
    except ValueError:
        raise api_error(401, "invalid_relay", "无效的智能体凭据") from None
    if not hmac.compare_digest(bearer.encode(), f"Bearer {box.relay_token(agent_id)}".encode()):
        raise api_error(401, "invalid_relay", "无效的智能体凭据")
    async with pool.connection() as conn:
        row = await (await conn.execute("""
            SELECT m.id, m.base_url, m.model, m.token_ciphertext, m.attributes FROM agents a
            JOIN users u ON u.id=a.user_id AND u.status='active'
            CROSS JOIN platform_defaults d
            JOIN platform_models m ON m.enabled
            WHERE a.id=%s AND a.status='running' AND m.id=COALESCE(a.selected_model_id,d.default_model_id)
        """, (agent_id,))).fetchone()
    if not row or payload.get("model") != alias(row["id"]):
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
    if not upstream.is_success or media not in ("text/event-stream", "application/json"):
        try:
            overflow, field = await _request_error(upstream) if media == "application/json" else (False, "-")
        finally:
            await upstream.aclose()
        logger.warning("Model relay agent=%s model=%s upstream_status=%d context_overflow=%s field_hint=%s",
                       agent_id, row["id"], upstream.status_code, overflow, field)
        if overflow:
            raise api_error(400, "context_length_exceeded", "请求超过模型上下文窗口，请缩短输入、减少附件或开始新话题")
        if upstream.status_code in (400, 422):
            raise api_error(400, "model_request_rejected", "模型服务拒绝了请求，请核对模型名称、能力和请求参数")
        raise api_error(429 if upstream.status_code == 429 else 502, "model_error", "模型服务请求失败")

    async def content():
        try:
            # Buffer one event line, not the entire stream. Do not echo provider auth diagnostics.
            async for line in upstream.aiter_lines():
                yield (line.replace(key, "[redacted]") + "\n").encode()
        finally:
            await upstream.aclose()

    return StreamingResponse(content(), media_type=media)
