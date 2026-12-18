"""channels/handler.py —— 渠道无关的消息处理核心

所有渠道把消息归一化成 InboundMessage 后，都调 handle_message。
服务主路径走 agent/pipeline.py 的团队流水线（Issue → 审查门禁 → PR 产物）；
settings.team_pipeline_enabled=False 时退回单 Agent（仅本地开发用）。
"""
from __future__ import annotations

from agent.pipeline import PipelineResult, run_pipeline
from channels.base import InboundMessage
from channels.session import thread_id_for
from infra.logging import get_logger
from infra.settings import get_settings

logger = get_logger()


async def handle_message_result(
    msg: InboundMessage,
    checkpointer,
    store,
    tenant_id: str = "default",
    thread_id: str | None = None,
) -> PipelineResult:
    """渠道消息 → 团队流水线，返回结构化结果（status / review / diff / reply）。"""
    tid = thread_id or thread_id_for(msg, tenant_id)
    return await run_pipeline(
        msg.text,
        user_id=msg.user_id,
        channel=msg.channel,
        tenant_id=tenant_id,
        thread_id=tid,
        checkpointer=checkpointer,
        store=store,
    )


async def handle_message(
    msg: InboundMessage, checkpointer, store, tenant_id: str = "default"
) -> str:
    """所有渠道统一入口：返回给用户的文本回复。"""
    if get_settings().team_pipeline_enabled:
        res = await handle_message_result(msg, checkpointer, store, tenant_id=tenant_id)
        return res.reply

    # 兼容：单 Agent 模式（宿主 FilesystemBackend，仅本地开发用）
    from agent.main import build_agent

    thread_id = thread_id_for(msg, tenant_id)
    agent = build_agent(
        checkpointer=checkpointer, store=store, user_id=msg.user_id, channel=msg.channel,
    )
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": msg.text}]},
        config={"configurable": {"thread_id": thread_id}},
    )
    return result["messages"][-1].content if result.get("messages") else ""
