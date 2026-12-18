"""agent/pipeline.py —— Issue → PR 团队流水线（服务主路径）

流程：
  1. 动态路由：infra.router.decide_tier（Jev 判难度 + 代码真值表，失败回退规则）；
  2. 取一个干净沙箱并 seed 项目（docker / daytona 由 settings.sandbox_provider 决定）；
  3. 构建五角色团队 Agent（主模型 = 路由档位；子代理按 tier_for_role 映射）；
  4. 跑主 Agent：委派 planner → researcher → coder → tester → reviewer；
  5. 审查硬门禁：解析 reviewer 的 ReviewResult；approved=false → 带问题清单返工，
     最多 review_max_rounds 轮；返工时档位不够则升一档（cascade）；
  6. 通过后导出 diff（宿主机原文件 vs 沙箱文件），生成 PR 标题/正文/补丁；
     settings.pipeline_open_pr=True 时在宿主机执行 gh pr create（默认关闭，需人工审批后开启）；
  7. 无论成败回收沙箱。
"""
from __future__ import annotations

import asyncio
import difflib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from langchain_core.utils.uuid import uuid7

from agent.main import PROJECT_ROOT, build_team_agent
from infra.llm_router import bump_tier
from infra.logging import get_logger
from infra.router import RoutingDecision, decide_tier
from infra.settings import get_settings
from sandbox.manager import acquire_sandbox, release_sandbox
from subagents.schemas import ReviewResult

logger = get_logger()

SandboxFactory = Callable[[str], Awaitable[Any]]
ReleaseFn = Callable[[Any], Awaitable[None]]
AgentBuilder = Callable[..., Any]


@dataclass
class PipelineResult:
    """一次 Issue → PR 流水线的结果。"""

    thread_id: str
    status: str                                   # approved / rejected / error
    tier: str
    source: str                                   # jev / rules / rules_fallback
    reason: str
    attempts: int = 0
    review: ReviewResult | None = None
    changed_files: list[str] = field(default_factory=list)
    diff: str = ""
    reply: str = ""
    error: str | None = None
    pr: dict[str, str] | None = None


def _message_text(message: Any) -> str:
    """把 LangChain 消息的 content（str 或多模态 block 列表）转成纯文本。"""
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return str(content or "")


def extract_review_result(state: dict[str, Any]) -> ReviewResult | None:
    """从主 Agent 的最终状态里解析 reviewer 的【最后一次】结构化结论。

    子代理用 response_format 后，结论以 JSON 形式作为 ToolMessage 返回给主 Agent；
    倒序扫描、容忍 JSON 前后夹杂文字。
    """
    for m in reversed(state.get("messages", []) or []):
        text = _message_text(m)
        if "approved" not in text:
            continue
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            continue
        try:
            return ReviewResult.model_validate_json(text[start: end + 1])
        except ValueError:
            continue
    return None


def unified_diff_text(rel: str, old: bytes | None, new: bytes | None) -> str:
    """生成单个文件的 unified diff（新增文件 fromfile=/dev/null）。"""
    old_lines = (old or b"").decode("utf-8", "replace").splitlines(keepends=True)
    new_lines = (new or b"").decode("utf-8", "replace").splitlines(keepends=True)
    fromfile = f"a/{rel}" if old is not None else "/dev/null"
    return "".join(
        difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=f"b/{rel}")
    )


def collect_diff(backend: Any, workdir: str, host_root: Path) -> tuple[str, list[str]]:
    """对比沙箱工作目录与宿主机原文件，返回 (unified diff, 改动文件列表)。

    在沙箱里 find app/ tests/ 下的文件 → download_files 取回字节 → 与宿主机同名文件比较。
    同步函数；调用方用 asyncio.to_thread 包一下避免阻塞事件循环。
    """
    cmd = (
        f"cd {workdir} && find app tests -type f "
        "-not -path '*/__pycache__/*' -not -name '*.pyc' 2>/dev/null | sort"
    )
    result = backend.execute(cmd)
    rels = [
        ln.strip()
        for ln in (getattr(result, "output", "") or "").splitlines()
        if ln.strip()
    ]
    if not rels:
        return "", []
    downloaded = backend.download_files([f"{workdir}/{rel}" for rel in rels])
    diff_parts: list[str] = []
    changed: list[str] = []
    for rel, item in zip(rels, downloaded):
        content = getattr(item, "content", None)
        if content is None:
            continue
        host_file = host_root / rel
        old = host_file.read_bytes() if host_file.is_file() else None
        if old != content:
            changed.append(rel)
            diff_parts.append(unified_diff_text(rel, old, content))
    return "".join(diff_parts), changed


def _rework_prompt(review: ReviewResult | None) -> str:
    """审查未通过时，给主 Agent 的返工指令（把问题清单带回去）。"""
    if review is None:
        return (
            "上一轮没有拿到审查者的结构化结论（ReviewResult）。"
            "请让 reviewer 按约定返回 JSON 结论后再结束。"
        )
    lines = ["上一轮审查未通过。请让 coder 按下面的问题修复，再由 tester 重新测试，并再次请 reviewer 审查："]
    lines += [f"- {i}" for i in (review.issues or [review.summary])]
    if review.security_notes:
        lines.append("安全自查发现：")
        lines += [f"- {s}" for s in review.security_notes]
    return "\n".join(lines)


def format_pipeline_reply(result: PipelineResult) -> str:
    """把流水线结果整理成给用户 / 渠道的文本回复。"""
    if result.status == "error":
        return f"❌ 任务执行失败：{result.error}"
    header = "✅ 审查通过" if result.status == "approved" else "❌ 审查未通过"
    lines = [f"{header}（模型档位：{result.tier}，共 {result.attempts} 轮）"]
    if result.review is not None:
        lines.append(f"结论：{result.review.summary}")
        lines += [f"- 问题：{i}" for i in result.review.issues]
        lines += [f"- 安全：{s}" for s in result.review.security_notes]
    else:
        lines.append("审查者未返回结构化结论（ReviewResult）。")
    if result.changed_files:
        lines.append("改动文件：" + "、".join(result.changed_files))
    if result.status == "approved":
        lines.append("已生成 PR 描述与补丁，待人工审批后提交。")
    return "\n".join(lines)


def render_pr_payload(result: PipelineResult, issue: str) -> dict[str, str]:
    """生成 PR 标题 / 正文 / 补丁（不直接调 gh）。"""
    first_line = issue.strip().splitlines()[0] if issue.strip() else "DevMate change"
    title = f"fix: {first_line[:60]}"
    body_lines = [
        "## DevMate 自动生成的改动",
        "",
        f"- 模型档位：{result.tier}（来源：{result.source}）",
        f"- 审查轮次：{result.attempts}",
        f"- 改动文件：{', '.join(result.changed_files) or '（无）'}",
    ]
    if result.review is not None:
        body_lines += ["", f"**审查结论**：{result.review.summary}"]
        if result.review.issues:
            body_lines += ["", "**问题清单**："] + [f"- {i}" for i in result.review.issues]
        if result.review.security_notes:
            body_lines += ["", "**安全自查**："] + [f"- {s}" for s in result.review.security_notes]
    return {"title": title, "body": "\n".join(body_lines), "patch": result.diff}


async def open_pr_via_gh(payload: dict[str, str]) -> str | None:
    """在宿主机执行 gh pr create（仅在 settings.pipeline_open_pr=True 时由流水线调用）。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "pr", "create", "--title", payload["title"], "--body", payload["body"],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return out.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else None
    except Exception as e:  # noqa: BLE001
        logger.warning("gh pr create 失败：{}", e)
        return None


async def run_pipeline(
    issue: str,
    *,
    user_id: str = "anonymous",
    channel: str = "cli",
    tenant_id: str = "default",
    thread_id: str | None = None,
    checkpointer: Any = None,
    store: Any = None,
    max_review_rounds: int | None = None,
    jev: Any = None,
    sandbox_factory: SandboxFactory | None = None,
    release_fn: ReleaseFn | None = None,
    agent_builder: AgentBuilder | None = None,
    host_root: Path | None = None,
) -> PipelineResult:
    """跑一次完整的 Issue → PR 流水线。"""
    tid = thread_id or str(uuid7())
    routing: RoutingDecision = await decide_tier(issue, jev=jev)
    tier = routing.tier
    rounds = max_review_rounds if max_review_rounds is not None else get_settings().review_max_rounds
    rounds = max(1, rounds)
    acquire = sandbox_factory or acquire_sandbox
    release = release_fn or release_sandbox
    build = agent_builder or build_team_agent
    root = host_root or PROJECT_ROOT
    mcp_tools: list = []
    if agent_builder is None and get_settings().mcp_enabled:
        # 配置了 MCP server：由流水线异步取工具（单 server 失败已被 MCPManager 容错掉）
        try:
            from tools.mcp import MCPManager

            mcp_tools = await MCPManager.from_settings().get_tools()
        except Exception as e:  # noqa: BLE001 MCP 故障不影响流水线主流程
            logger.warning("MCP 工具加载失败，跳过：{}", e)

    bundle = None
    attempts = 0
    review: ReviewResult | None = None
    try:
        bundle = await acquire(tid)
        for attempt in range(1, rounds + 1):
            attempts = attempt
            if attempt > 1 and tier != "strong":
                tier = bump_tier(tier)      # 失败升级（cascade）
            agent = build(
                thread_id=tid, backend=bundle.backend, workdir=bundle.workdir,
                user_id=user_id, channel=channel, base_tier=tier, checkpointer=checkpointer,
                mcp_tools=mcp_tools,
            )
            prompt = issue if attempt == 1 else _rework_prompt(review)
            state = await agent.ainvoke(
                {"messages": [{"role": "user", "content": prompt}]},
                config={"configurable": {"thread_id": tid}},
            )
            review = extract_review_result(state)
            if review is not None and review.approved:
                break

        diff, changed = await asyncio.to_thread(collect_diff, bundle.backend, bundle.workdir, root)
        approved = bool(review is not None and review.approved)
        result = PipelineResult(
            thread_id=tid,
            status="approved" if approved else "rejected",
            tier=tier,
            source=routing.source,
            reason=routing.reason,
            attempts=attempts,
            review=review,
            changed_files=changed,
            diff=diff,
        )
        result.reply = format_pipeline_reply(result)
        if approved:
            result.pr = render_pr_payload(result, issue)
            if get_settings().pipeline_open_pr:
                url = await open_pr_via_gh(result.pr)
                if url:
                    result.pr["url"] = url
        return result
    except Exception as e:  # noqa: BLE001
        logger.exception("流水线执行失败：{}", e)
        result = PipelineResult(
            thread_id=tid, status="error", tier=tier, source=routing.source,
            reason=routing.reason, attempts=attempts, error=str(e),
        )
        result.reply = format_pipeline_reply(result)
        return result
    finally:
        if bundle is not None:
            await release(bundle)
