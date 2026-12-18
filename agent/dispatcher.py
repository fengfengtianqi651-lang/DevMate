"""agent/dispatcher.py —— 团队任务编排入口（脚本 / 兼容入口）

干的事：取沙箱 → 构建团队 agent → 异步跑一个 Issue → 无论成败都回收沙箱。
服务主路径走 agent/pipeline.py（带审查门禁、返工、diff/PR）；
这里保留 run_issue 供 scripts/ 下的演示脚本使用。
"""
from __future__ import annotations

from langchain_core.utils.uuid import uuid7   # uuid7 = 带时间戳、可排序的 UUID

from agent.main import build_team_agent
from infra.logging import get_logger
from sandbox.manager import acquire_sandbox, download_from_sandbox, release_sandbox

logger = get_logger()


async def run_issue(
    issue: str,
    user_id: str = "anonymous",
    channel: str = "cli",
    fetch_paths: list[str] | None = None,
    max_model_calls: int | None = None,
    base_tier: str | None = None,
) -> dict:
    """跑一个 Issue：取沙箱 → 构建团队 → 委派子代理协作 →（可选）取回产物 → 最后回收沙箱。

    参数：
      - issue           用户的需求/任务描述（会作为第一条 user 消息喂给 agent）；
      - user_id         请求方标识，透传给中间件做上下文/审计；
      - channel         来源渠道（cli / web 等），同样透传给中间件；
      - fetch_paths     可选，一组沙箱内文件路径；传了就在【回收沙箱前】把它们下载回来，
                        放进返回值的 "artifacts" 键；
      - max_model_calls 可选，主 Agent 的模型调用上限，默认不限制；
      - base_tier       可选，任务基准档位（infra.router 判定），默认 None（静态角色映射）。

    返回：agent 的最终状态 dict（含 messages / todos 等）；
          若传了 fetch_paths，还会多出一个 "artifacts" 键。
    """
    # 每个 Issue 用一个全新的 thread_id → 对应一个【独立沙箱】，会话之间互不干扰。
    thread_id = str(uuid7())
    bundle = await acquire_sandbox(thread_id)
    try:
        agent = build_team_agent(
            thread_id,
            backend=bundle.backend,
            workdir=bundle.workdir,
            user_id=user_id,
            channel=channel,
            max_model_calls=max_model_calls,
            base_tier=base_tier,
        )
        # 真正跑 agent：把 issue 作为第一条 user 消息，按 thread_id 关联这次会话的状态
        result = await agent.ainvoke(
            {"messages": [{"role": "user", "content": issue}]},
            config={"configurable": {"thread_id": thread_id}},
        )
        logger.info("Issue 处理完成：thread_id={}", thread_id)

        # 在回收沙箱【之前】把产物取回来——沙箱一旦销毁，里面的文件就拿不到了。
        if fetch_paths:
            result["artifacts"] = download_from_sandbox(bundle, fetch_paths)
        return result
    finally:
        # ★ 关键：无论成功还是抛异常，都要回收沙箱，避免资源泄漏 / 持续计费。
        await release_sandbox(bundle)
