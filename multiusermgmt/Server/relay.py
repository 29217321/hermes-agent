"""OpenAI chat-only relay. The selected model, destination and upstream credential are server-owned."""

import hmac
from uuid import UUID

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from deps import CurrentUserDep, PoolDep, SecretBoxDep, api_error
from policy import alias

router = APIRouter(prefix="/api", tags=["models"])


@router.get("/models")
async def catalog(user: CurrentUserDep, pool: PoolDep):
    async with pool.connection() as conn:
        row = await (await conn.execute("""
            SELECT default_model_id, (SELECT jsonb_agg(attributes || jsonb_build_object('id',id) ORDER BY position)
                FROM platform_models WHERE enabled) AS models FROM platform_defaults""")).fetchone()
    return {"default_model_id": row["default_model_id"] if row else None,
            "models": (row["models"] or []) if row else []}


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
    try:
        upstream = await request.app.state.http.send(outgoing, stream=True, follow_redirects=False)
    except httpx.HTTPError:
        raise api_error(502, "model_unavailable", "模型服务连接失败") from None
    media = upstream.headers.get("content-type", "").partition(";")[0].strip().lower()
    if not upstream.is_success or media not in ("text/event-stream", "application/json"):
        await upstream.aclose()
        raise api_error(429 if upstream.status_code == 429 else 502, "model_error", "模型服务请求失败")

    async def content():
        try:
            # Buffer one event line, not the entire stream. Do not echo provider auth diagnostics.
            async for line in upstream.aiter_lines():
                yield (line.replace(key, "[redacted]") + "\n").encode()
        finally:
            await upstream.aclose()

    return StreamingResponse(content(), media_type=media)
