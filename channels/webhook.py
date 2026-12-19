"""channels/webhook.py —— 通用 Webhook 接入（含飞书 challenge 验证 + 签名 token 校验）

三个工程要点：
① 回调校验：校验飞书 verification token（header.token / 旧版顶层 token），不匹配直接 401；
   首次配置回调地址时飞书发 {"type":"url_verification","challenge":"..."}，原样返回 challenge；
② 快速返回 + 幂等：外部平台会重试，用 Redis 事件 id 去重（seen_before），命中计 IDEMPOTENCY_HITS；
③ 异步可靠执行：解析出的消息入 arq 队列（tasks.queue.enqueue_issue），入队即返回；
   arq 不可用时退回 FastAPI BackgroundTasks，保证功能不丢。
"""
from __future__ import annotations

import json
import secrets

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

from channels.base import InboundMessage
from channels.handler import handle_message
from gateway.limiter import limiter
from infra.idempotency import seen_before
from infra.logging import get_logger
from infra.settings import get_settings
from obs.metrics import IDEMPOTENCY_HITS

logger = get_logger()

router = APIRouter(prefix="/webhook", tags=["webhook"])


def verify_feishu_token(body: dict, expected: str) -> bool:
    """校验飞书回调的 verification token（常量时间比较）。

    expected 为空（未配置）时放行并告警——本地开发方便；生产必须配置。
    按 UTF-8 字节比较：secrets.compare_digest 对含非 ASCII 字符的 str 会抛
    TypeError，配置里偶尔混入中文时不能因此让回调 500。
    """
    if not expected:
        return True
    token = (body.get("header") or {}).get("token") or body.get("token") or ""
    return secrets.compare_digest(str(token).encode("utf-8"), expected.encode("utf-8"))


async def _dispatch(
    request: Request,
    background: BackgroundTasks,
    payload: dict,
    *,
    job_id: str | None = None,
    fallback=None,
) -> None:
    """优先入 arq 队列（持久化/重试/重启不丢）；队列不可用时退回 BackgroundTasks。"""
    arq = getattr(request.app.state, "arq_redis", None)
    if arq is not None:
        try:
            from tasks.queue import enqueue_issue

            await enqueue_issue(arq, payload, job_id=job_id)
            return
        except Exception as e:  # noqa: BLE001 入队失败不能让消息丢
            logger.warning("arq 入队失败，退回 BackgroundTasks：{}", e)
    if fallback is not None:
        background.add_task(fallback)


@router.post("/feishu")
@limiter.limit(get_settings().webhook_rate_limit)
async def feishu_webhook(request: Request, background: BackgroundTasks):
    """飞书 Webhook 回调模式入口（与长连接 channels/feishu_ws.py 二选一）。"""
    body = await request.json()
    s = get_settings()

    # ① 校验 verification token（未配置时仅告警）
    if not s.feishu_verification_token:
        logger.warning("未配置 SYC_FEISHU_VERIFICATION_TOKEN，跳过飞书回调 token 校验（生产必须配置）")
    if not verify_feishu_token(body, s.feishu_verification_token):
        logger.warning("飞书回调 verification token 不匹配，已拒绝")
        return JSONResponse(status_code=401, content={"code": 1, "msg": "invalid verification token"})

    # ② challenge 验证：配置回调地址时飞书会先发这个，原样返回 challenge
    if body.get("type") == "url_verification":
        return JSONResponse({"challenge": body.get("challenge", "")})

    # ③ 幂等去重：Redis（跨副本共享、带 TTL、重启不丢、原子无竞态）
    header = body.get("header", {})
    event_id = header.get("event_id")
    redis = getattr(request.app.state, "redis", None)
    if event_id and redis is not None and await seen_before(redis, event_id, ttl_seconds=3600):
        IDEMPOTENCY_HITS.inc()
        return JSONResponse({"code": 0})

    # ④ 解析消息事件 → 归一化（仅处理 im.message.receive_v1 文本）
    if header.get("event_type") == "im.message.receive_v1":
        message = body.get("event", {}).get("message", {})
        text = ""
        try:
            text = json.loads(message.get("content", "{}")).get("text", "").strip()
        except Exception:  # noqa: BLE001 非文本消息忽略
            pass
        chat_id = message.get("chat_id", "")
        open_id = body.get("event", {}).get("sender", {}).get("sender_id", {}).get("open_id", "unknown")

        if text:
            payload = {
                "channel": "feishu", "user_id": open_id, "text": text,
                "conversation_id": chat_id,
            }

            async def _fallback_process() -> None:
                """arq 不可用时的退化路径：后台线程内跑流水线并由 worker 逻辑回发飞书。"""
                from channels.feishu import FeishuChannel

                inbound = InboundMessage(
                    channel="feishu", user_id=open_id, text=text, conversation_id=chat_id, raw=body,
                )
                reply = await handle_message(
                    inbound, request.app.state.checkpointer, request.app.state.store,
                )
                await FeishuChannel().send(chat_id, reply)

            # 入队即返回（job_id=event_id 保证重投也不会重复执行）
            await _dispatch(
                request, background, payload, job_id=event_id, fallback=_fallback_process,
            )

    # ⑤ 立即 200（飞书 3 秒约束）——不等 agent 跑完
    return JSONResponse({"code": 0})


@router.post("/generic")
@limiter.limit(get_settings().webhook_rate_limit)
async def generic_webhook(request: Request):
    """通用 Webhook：任意外部系统 POST {"text": "...", "source": "..."} 触发 DevMate。

    同步等待流水线跑完才返回——适合脚本/CI；Web 前端流式入口见 /chat/stream，
    异步提交见 /issues 或 /jobs。
    """
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"code": 1, "msg": "empty text"})

    inbound = InboundMessage(
        channel="webhook", user_id=body.get("source", "external"),
        text=text, conversation_id=body.get("conversation_id", "default"), raw=body,
    )
    reply = await handle_message(
        inbound, request.app.state.checkpointer, request.app.state.store
    )
    return JSONResponse({"code": 0, "reply": reply})
