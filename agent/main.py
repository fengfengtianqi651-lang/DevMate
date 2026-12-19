"""agent/main.py —— DevMate 主 Agent 与团队 Agent 的构建

- build_model(tier)：统一走 infra.llm_router（按档位取模型，换模型只改配置）
- build_agent(...)：单 Agent 版（评测 / 轻量问答用；默认 FilesystemBackend，仅本地开发）
- build_team_agent(...)：五角色团队版（沙箱后端由调用方创建并负责生命周期）

⚠️ 安全：build_agent 的默认 FilesystemBackend 仅适用于本地开发/教学；
   服务主路径走 agent/pipeline.py → build_team_agent（沙箱后端）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from langchain.agents.middleware import ModelCallLimitMiddleware
from langgraph.checkpoint.memory import MemorySaver

from infra.fallback import build_fallback_middleware
from infra.llm_router import get_model
from infra.logging import get_logger
from middleware.audit import ToolAuditMiddleware
from middleware.concurrency import LLMConcurrencyMiddleware
from middleware.context import RequestContextMiddleware
from middleware.cost import CostMeterMiddleware
from middleware.serial_task import SerialTaskMiddleware
from subagents.profiles import build_subagents
from tools.mcp import MCPManager
from tools.registry import get_tools

logger = get_logger()

PROJECT_ROOT = Path(__file__).resolve().parent.parent  # shanyang-claw/

SKILLS_SOURCES = ["/skills/"]
MEMORY_SOURCES = ["/AGENTS.md"]

DEVMATE_SYSTEM_PROMPT = """你是 DevMate，一个严谨的研发助手，服务于一个 Python / FastAPI 订单微服务团队。

工作准则：
- 动手前先用 write_todos 写出清晰的任务清单，并随进展更新它。
- 写代码遵循团队规范（见你已加载的 skills 与 AGENTS.md），不臆测，信息不足先读相关文件。
- 每次改动后，用一两句话说明"改了什么、为什么这么改"。
"""


def build_model(tier: str = "strong"):
    """按档位构建主模型（统一走 infra.llm_router，换模型只改 .env / model_tiers）。"""
    return get_model(tier)


def build_agent(
    checkpointer=None,
    store=None,
    user_id: str = "anonymous",
    channel: str = "cli",
    backend: Any = None,
):
    """构建单 Agent（评测 / 轻量问答用）。backend 为空时用宿主 FilesystemBackend（仅本地开发）。"""
    if backend is None:
        backend = FilesystemBackend(root_dir=str(PROJECT_ROOT), virtual_mode=True)
    agent = create_deep_agent(
        model=build_model(),
        system_prompt=DEVMATE_SYSTEM_PROMPT,
        backend=backend,
        skills=[str(PROJECT_ROOT / "skills")],
        memory=[str(PROJECT_ROOT / "AGENTS.md")],
        tools=get_tools("search", "test"),   # 不挂宿主 git 工具（git_commit 会改宿主仓库）
        middleware=[
            RequestContextMiddleware(user_id=user_id, channel=channel),
            LLMConcurrencyMiddleware(),      # 进程级 LLM 并发闸（别超过厂商并发配额）
            ToolAuditMiddleware(),
            CostMeterMiddleware(),
        ],
        checkpointer=checkpointer,
        store=store,
    )
    logger.info("DevMate 单 Agent 构建完成")
    return agent


async def build_agent_with_mcp(user_id: str = "anonymous", channel: str = "cli"):
    """带 MCP 工具的构建版本。MCP 工具需 await 获取，故本函数是 async。"""
    mcp_tools = await MCPManager.from_settings().get_tools()   # 容错地取回 MCP 工具
    backend = FilesystemBackend(root_dir=str(PROJECT_ROOT), virtual_mode=True)
    agent = create_deep_agent(
        model=build_model(),
        system_prompt=DEVMATE_SYSTEM_PROMPT,
        backend=backend,
        skills=[str(PROJECT_ROOT / "skills")],
        memory=[str(PROJECT_ROOT / "AGENTS.md")],
        tools=get_tools("search", "test") + mcp_tools,   # 自定义工具 + MCP 工具
        middleware=[
            RequestContextMiddleware(user_id=user_id, channel=channel),
            LLMConcurrencyMiddleware(),
            ToolAuditMiddleware(),
            CostMeterMiddleware(),
        ],
        checkpointer=MemorySaver(),
    )
    logger.info("DevMate（含 MCP）构建完成：MCP 工具 {} 个", len(mcp_tools))
    return agent


def _team_system_prompt(workdir: str) -> str:
    """团队主 Agent 的 system prompt（含沙箱绝对路径规则）。"""
    return DEVMATE_SYSTEM_PROMPT + (
        f"\n\n【执行环境与路径规则——必须严格遵守】"
        f"\n你运行在一个沙箱里，项目代码已位于 `{workdir}/` 下（含 `{workdir}/app/`、`{workdir}/tests/`）。"
        f"\n⚠️ 所有文件操作（write_file/edit_file/read_file）和命令（execute）都【必须】使用以 `{workdir}/` 开头的【绝对路径】。"
        f"\n✅ 正确：写测试到 `{workdir}/tests/test_pricing.py`、改代码 `{workdir}/app/pricing.py`、"
        f"跑测试 `cd {workdir} && python -m pytest -q`。"
        f"\n❌ 错误（会因权限被拒绝，绝不要这样）：`/test_pricing.py`、`test_pricing.py`、`/app/pricing.py` 这类根路径或相对路径。"
        f"\n如果你不确定某文件在哪，先用 `ls {workdir}` 查看，再用绝对路径操作。"
        "\n\n【团队协作规则——必须严格遵守】"
        "\n你是团队负责人，只做协调，不亲自改代码："
        "\n- 任何代码或测试改动都必须通过 task() 委派完成，顺序：planner（复杂任务先规划）→ researcher（需要调研时）→ coder（写/改代码）→ tester（写测试并运行 pytest）→ reviewer（审查）；"
        "\n- 主 Agent 不得亲自调用 write_file / edit_file 修改项目代码，也不得亲自调用 execute 运行测试；"
        "\n- 结束前必须委派 reviewer 审查改动并拿到其结构化 ReviewResult；没有拿到审查结论前不要结束。"
        "\n委派时，把上面的【绝对路径规则】一并转达给子代理。"
    )


def build_team_agent(
    thread_id: str,
    *,
    backend: Any,
    workdir: str,
    user_id: str = "anonymous",
    channel: str = "cli",
    max_model_calls: int | None = None,
    base_tier: str | None = None,
    checkpointer: Any = None,
    mcp_tools: list | None = None,
):
    """构建五角色团队 Agent（沙箱后端由调用方创建，生命周期也由调用方管理）。

    - backend / workdir：来自 sandbox.manager.acquire_sandbox 的 SandboxBundle；
    - base_tier：任务基准档位（infra.router 判定）；None 时子代理走静态角色映射；
    - 主模型档位 = base_tier（None 时 strong）；
    - SerialTaskMiddleware 保证一轮最多委派一个子代理（依赖顺序不靠提示词）；
    - reviewer 只读由子代理工具白名单在代码层强制（沙箱后端不挂 FilesystemPermission）；
    - mcp_tools：settings.mcp_servers 配置的 MCP 工具（由流水线异步取好后传入）；
    - 密钥（API key）只在主进程里用，绝不传进沙箱。
    """
    tier = base_tier or "strong"
    subagents = build_subagents(workdir, base_tier=base_tier, backend=backend)
    # 子代理不继承中间件。补挂无状态的审计中间件，让子代理内部的工具调用也出现在日志里。
    # 只挂审计，不挂 CostMeter：CostMeter 有自己的状态字段，子代理结束时会覆盖回主 Agent 的状态。
    for sa in subagents:
        sa.setdefault("middleware", []).append(ToolAuditMiddleware())

    middleware = [
        RequestContextMiddleware(user_id=user_id, channel=channel),
        LLMConcurrencyMiddleware(),      # 进程级 LLM 并发闸（含子代理的模型调用）
        ToolAuditMiddleware(),
        CostMeterMiddleware(tier=tier),
        SerialTaskMiddleware(),         # ← 委派串行化（放在 CostMeter 之后 = 更内层，直接拿到模型原始输出）
        build_fallback_middleware(),
    ]
    if max_model_calls:   # 可选封顶：主 Agent 单次运行的模型调用上限，到上限平稳结束
        middleware.append(ModelCallLimitMiddleware(run_limit=max_model_calls, exit_behavior="end"))

    agent = create_deep_agent(
        model=build_model(tier),
        system_prompt=_team_system_prompt(workdir),
        backend=backend,
        subagents=subagents,
        skills=[f"{workdir}/skills"],
        memory=[f"{workdir}/AGENTS.md"],
        tools=list(mcp_tools) if mcp_tools else None,   # 主路径接入 MCP 工具（未配置时 None）
        middleware=middleware,
        checkpointer=checkpointer or MemorySaver(),
    )
    logger.info("DevMate 团队版构建完成：5 子代理 + 沙箱后端（workdir={}，tier={}）", workdir, tier)
    return agent
