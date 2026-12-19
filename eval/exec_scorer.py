"""eval/exec_scorer.py —— 客观评分：沙箱 pytest 通过率 + 规范静态检查

关键修正：Agent 必须在【沙箱后端】上构建（backend=sandbox），
否则 Agent 会改宿主机文件而评分在另一个沙箱里跑（之前 agent 与评分沙箱脱节）。
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Callable

# 编码题沙箱的干净项目骨架（空的 app/ 与 tests/ + AGENTS.md）。
# 不 seed 仓库自身：仓库 tests/ 依赖 deepagents/fastapi 等未装进沙箱的包，
# pytest 收集阶段就会报错，导致任何编码题都拿 0 分。
EVAL_SEED_ROOT = Path(__file__).resolve().parent / "fixtures" / "sandbox_project"


async def score_in_sandbox(
    case: dict,
    agent_builder: Callable[..., Any],
    thread_id: str = "eval",
) -> dict:
    """在沙箱内用沙箱后端构建 Agent 完成题目，写入隐藏测试并跑 pytest 评分。

    agent_builder 需支持 agent_builder(backend=sandbox) 构建一个沙箱后端 Agent。
    """
    from sandbox.docker_manager import create_one_sandbox, destroy_sandbox, seed_project

    sandbox = await create_one_sandbox()
    try:
        await seed_project(sandbox, root=EVAL_SEED_ROOT)
        agent = agent_builder(backend=sandbox)
        await agent.ainvoke(
            {"messages": [{"role": "user", "content": case["issue"]}]},
            config={"configurable": {"thread_id": thread_id}},
        )
        # 写入隐藏测试（覆盖 agent 可能写的同名测试）
        sandbox.upload_files([(case["test_file"], case["test_code"].encode("utf-8"))])
        r = sandbox.execute(
            f"cd {sandbox.workdir} && python -m pytest -q 2>&1 | tail -5"
        )
        passed = (
            "passed" in r.output
            and "failed" not in r.output
            and "error" not in r.output.lower()
        )
        target = case.get("target_file", "")
        code = b""
        if target:
            dl = sandbox.download_files([f"{sandbox.workdir}/{target}"])
            code = dl[0].content if dl and dl[0].content else b""
        static = _static_checks(code)
        return {
            "id": case["id"],
            "category": "exec",
            "score": 1.0 if passed else 0.0,
            "static": static,
            "detail": r.output[-200:],
        }
    finally:
        await destroy_sandbox(sandbox)


def _static_checks(code: bytes) -> dict:
    """AST 静态检查：量化 AGENTS.md 铁律有没有被遵守。

    简化版：出现 float( 调用就算违规（真实项目要更精细判断是否用于金额，
    比如只在金额相关变量/函数里查；这里粗判，作为示意）。
    """
    out = {"no_float_money": True, "has_type_hints": True}
    try:
        tree = ast.parse(code.decode("utf-8", errors="replace"))
    except SyntaxError:
        return {"no_float_money": False, "has_type_hints": False, "parse_error": True}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
            out["no_float_money"] = False
        if isinstance(node, ast.FunctionDef):
            if node.returns is None or any(a.annotation is None for a in node.args.args):
                out["has_type_hints"] = False
    return out
