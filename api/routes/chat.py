"""api/routes/chat.py —— Web 前端对话入口（SSE 流式返回）

前端 web/index.html 优先调用 POST /chat/stream（text/event-stream），
失败再降级到 /webhook/generic。这里把流水线结果按小块以 SSE 推给前端：
  data: {"text": "..."}   × N
  data: [DONE]
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from channels.base import InboundMessage
from channels.handler import handle_message_result
from gateway.limiter import limiter
from infra.settings import get_settings

router = APIRouter(tags=["chat"])

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",       # 关掉 Nginx 缓冲，逐条下发
}


def _sse(payload: str) -> str:
    """把一段文本包成一条 SSE data 帧。"""
    return f"data: {payload}\n\n"


async def _chunk_reply(reply: str, size: int = 24, delay: float = 0.0) -> AsyncIterator[str]:
    """把整段回复切片成 SSE 帧（delay=0 时仅用于测试）。"""
    for i in range(0, len(reply), size):
        yield _sse(json.dumps({"text": reply[i:i + size]}, ensure_ascii=False))
        if delay:
            await asyncio.sleep(delay)
    yield "data: [DONE]\n\n"


@router.post("/chat/stream")
@limiter.limit(get_settings().webhook_rate_limit)
async def chat_stream(request: Request):
    """Web 对话：POST {text, source, conversation_id} → SSE 文本流。"""
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return StreamingResponse(iter([_sse(json.dumps({"text": "（空消息）"}, ensure_ascii=False)), "data: [DONE]\n\n"]),
                                 media_type="text/event-stream", headers=_SSE_HEADERS)

    source = body.get("source", "web")
    inbound = InboundMessage(
        channel=source, user_id=source,
        text=text, conversation_id=body.get("conversation_id", "default"), raw=body,
    )
    state = request.app.state
    res = await handle_message_result(
        inbound, state.checkpointer, state.store, tenant_id="default",
    )
    return StreamingResponse(
        _chunk_reply(res.reply, delay=0.008),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
