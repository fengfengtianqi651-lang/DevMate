"""api/routes/issues.py —— 提交 Issue 的业务路由（走团队流水线 + 沙箱）

两个入口都需要 X-API-Key（gateway.auth.require_api_key），租户身份贯穿到会话隔离；
并按租户限流（SlowAPI，settings.issue_rate_limit）。
"""
from __future__ import annotations

from uuid import uuid4

from fastapi import APIRouter, Depends, Request

from api.deps import get_checkpointer, get_store
from api.schemas import IssueRequest, IssueResponse
from channels.base import InboundMessage
from channels.handler import handle_message_result
from gateway.auth import require_api_key
from gateway.limiter import limiter
from infra.settings import get_settings

router = APIRouter(prefix="/issues", tags=["issues"])


@router.post("", response_model=IssueResponse)
@limiter.limit(get_settings().issue_rate_limit)
async def submit_issue(
    request: Request,
    req: IssueRequest,
    checkpointer=Depends(get_checkpointer),
    store=Depends(get_store),
    tenant_id: str = Depends(require_api_key),
) -> IssueResponse:
    """提交一个开发 Issue：走团队流水线（沙箱执行 + 审查门禁），不再直接读写宿主仓库。"""
    thread_id = req.thread_id or uuid4().hex
    inbound = InboundMessage(
        channel=req.channel, user_id=req.user_id, text=req.issue, conversation_id=thread_id,
    )
    res = await handle_message_result(
        inbound, checkpointer, store, tenant_id=tenant_id, thread_id=thread_id,
    )
    return IssueResponse(
        thread_id=thread_id,
        reply=res.reply,
        approved=res.review.approved if res.review else None,
    )


@router.post("/secure")
@limiter.limit(get_settings().issue_rate_limit)
async def submit_issue_secure(
    request: Request,
    req: IssueRequest,
    checkpointer=Depends(get_checkpointer),
    store=Depends(get_store),
    tenant_id: str = Depends(require_api_key),
):
    """兼容旧路径的别名：与 POST /issues 行为一致，额外返回租户与状态字段。"""
    thread_id = req.thread_id or uuid4().hex
    inbound = InboundMessage(
        channel=req.channel, user_id=req.user_id, text=req.issue, conversation_id=thread_id,
    )
    res = await handle_message_result(
        inbound, checkpointer, store, tenant_id=tenant_id, thread_id=thread_id,
    )
    return {
        "thread_id": thread_id,
        "reply": res.reply,
        "tenant": tenant_id,
        "status": res.status,
        "approved": res.review.approved if res.review else None,
    }
