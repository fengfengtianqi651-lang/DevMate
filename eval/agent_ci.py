"""eval/agent_ci.py —— 内置 Agent CI / 回归评测

用法：
    uv run python -m eval.agent_ci run                    # 跑全量并对比 eval/baseline.json
    uv run python -m eval.agent_ci run --update-baseline  # 跑完覆盖基线
    uv run python -m eval.agent_ci run --suite qa         # 只跑开放题（qa / code / all）
    uv run python -m eval.agent_ci run --repeats 3 --noise 0.05 --json-out eval/report.json

判定：当前维度均值 < 基线均值 − max(noise, 基线 std) → 该维度退化，退出码 1。
首次运行且无基线 → 自动保存为基线。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from infra.logging import get_logger

logger = get_logger()

BASELINE_PATH = Path("eval/baseline.json")
DEFAULT_NOISE_FLOOR = 0.05

AnswerFn = Callable[[dict, int], Awaitable[str]]
JudgeFn = Callable[[dict, str], Awaitable[dict]]
CodeScoreFn = Callable[[dict, int], Awaitable[dict]]


@dataclass
class CaseResult:
    """单条用例的结果。"""

    id: str
    category: str
    score: float
    detail: str = ""


@dataclass
class SuiteReport:
    """一次评测的报告（按维度聚合 + 每条明细）。"""

    results: list[CaseResult] = field(default_factory=list)
    category_means: dict[str, float] = field(default_factory=dict)
    category_stds: dict[str, float] = field(default_factory=dict)
    category_counts: dict[str, int] = field(default_factory=dict)
    overall: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的 dict（用于存基线 / 报告）。"""
        return {
            "overall": self.overall,
            "categories": self.category_means,
            "category_stds": self.category_stds,
            "category_counts": self.category_counts,
            "cases": {r.id: r.score for r in self.results},
        }


@dataclass
class RegressionVerdict:
    """与基线的对比结论。"""

    passed: bool
    regressions: list[str] = field(default_factory=list)
    deltas: dict[str, float] = field(default_factory=dict)
    overall_delta: float = 0.0


def aggregate(results: list[CaseResult]) -> SuiteReport:
    """把多条 CaseResult 聚合成按维度均值/标准差和总体均值。"""
    by_cat: dict[str, list[float]] = {}
    for r in results:
        by_cat.setdefault(r.category, []).append(r.score)
    means = {c: round(sum(v) / len(v), 4) for c, v in by_cat.items()}
    stds = {
        c: round(statistics.pstdev(v) if len(v) > 1 else 0.0, 4) for c, v in by_cat.items()
    }
    counts = {c: len(v) for c, v in by_cat.items()}
    overall = round(sum(r.score for r in results) / len(results), 4) if results else 0.0
    return SuiteReport(
        results=list(results),
        category_means=means,
        category_stds=stds,
        category_counts=counts,
        overall=overall,
    )


def compare_with_baseline(
    report: SuiteReport, baseline: dict[str, Any], noise_floor: float = DEFAULT_NOISE_FLOOR
) -> RegressionVerdict:
    """对比基线：某维度低于 基线均值 − max(噪声带, 基线std) 判为退化。"""
    base_cats = baseline.get("categories", {}) or {}
    base_stds = baseline.get("category_stds", {}) or {}
    regressions: list[str] = []
    deltas: dict[str, float] = {}
    for cat, mean in report.category_means.items():
        if cat not in base_cats:
            continue
        noise = max(float(base_stds.get(cat, 0.0) or 0.0), noise_floor)
        delta = round(mean - float(base_cats[cat]), 4)
        deltas[cat] = delta
        if mean < float(base_cats[cat]) - noise:
            regressions.append(cat)
    base_overall = baseline.get("overall")
    overall_delta = (
        round(report.overall - float(base_overall), 4) if base_overall is not None else 0.0
    )
    return RegressionVerdict(
        passed=not regressions, regressions=regressions, deltas=deltas, overall_delta=overall_delta
    )


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, Any] | None:
    """读基线；文件不存在返回 None。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_baseline(report: SuiteReport, path: Path = BASELINE_PATH) -> None:
    """把报告写成基线 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report.to_dict(), f, ensure_ascii=False, indent=2)


async def run_qa_suite(
    cases: list[dict],
    *,
    answer_fn: AnswerFn,
    judge_fn: JudgeFn,
    repeats: int = 1,
    concurrency: int = 2,
) -> SuiteReport:
    """跑开放题（LLM 裁判打分 0-1），每条重复 repeats 次取均值。"""
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(case: dict) -> CaseResult:
        scores: list[float] = []
        detail = ""
        for i in range(max(1, repeats)):
            async with sem:
                answer = await answer_fn(case, i)
                verdict = await judge_fn(case, answer)
                scores.append(float(verdict.get("score", 0.0)))
                detail = str(verdict.get("reason", ""))
        return CaseResult(
            id=case["id"],
            category=case.get("category", "qa"),
            score=round(sum(scores) / len(scores), 4),
            detail=detail,
        )

    results = await asyncio.gather(*(one(c) for c in cases))
    return aggregate(list(results))


async def run_code_suite(
    cases: list[dict],
    *,
    score_fn: CodeScoreFn,
    repeats: int = 1,
    concurrency: int = 2,
) -> SuiteReport:
    """跑编码题（沙箱 exec 客观评分 0/1），每条重复 repeats 次取均值。"""
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(case: dict) -> CaseResult:
        scores: list[float] = []
        detail = ""
        for i in range(max(1, repeats)):
            async with sem:
                r = await score_fn(case, i)
                scores.append(float(r.get("score", 0.0)))
                detail = str(r.get("detail", ""))
        return CaseResult(
            id=case["id"],
            category=case.get("category", "exec"),
            score=round(sum(scores) / len(scores), 4),
            detail=detail,
        )

    results = await asyncio.gather(*(one(c) for c in cases))
    return aggregate(list(results))


def merge_reports(*reports: SuiteReport) -> SuiteReport:
    """合并多个 SuiteReport 的结果并重新聚合。"""
    return aggregate([r for rep in reports for r in rep.results])


async def _default_answer(case: dict, idx: int) -> str:
    """用当前单 Agent 配置回答开放题。"""
    from agent.main import build_agent

    agent = build_agent()
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": case["input"]}]},
        config={"configurable": {"thread_id": f"ci-{case['id']}-{idx}"}},
    )
    return result["messages"][-1].content if result.get("messages") else ""


async def _default_judge(case: dict, answer: str) -> dict:
    """开放题用 LLM 裁判打分。"""
    from eval.judge import judge_answer

    return await judge_answer(case["input"], case["criteria"], answer)


async def _default_code_score(case: dict, idx: int) -> dict:
    """编码题在沙箱内用沙箱后端构建 Agent 实现，再跑隐藏测试评分。"""
    from agent.main import build_agent
    from eval.exec_scorer import score_in_sandbox

    return await score_in_sandbox(case, build_agent, thread_id=f"ci-{case['id']}-{idx}")


def _print_report(report: SuiteReport) -> None:
    """打印报告（终端可读）。"""
    for r in report.results:
        print(f"  [{r.id:10s}] {r.score * 10:.1f}/10  {r.detail[:60]}")
    print("\n=== 分维度均值 ===")
    for cat, mean in sorted(report.category_means.items()):
        n = report.category_counts.get(cat, 0)
        print(f"  {cat:8s}: {mean:.3f}  (±{report.category_stds.get(cat, 0.0):.3f}, n={n})")
    print(f"\n总体均值：{report.overall:.3f}（共 {len(report.results)} 条）")


async def _cmd_run(args: argparse.Namespace) -> int:
    """run 子命令：跑评测 → 对比基线 → 退出码。"""
    from eval.code_cases import CODE_EVAL_CASES
    from eval.dataset import EVAL_CASES

    reports: list[SuiteReport] = []
    if args.suite in ("qa", "all"):
        reports.append(
            await run_qa_suite(
                EVAL_CASES,
                answer_fn=_default_answer,
                judge_fn=_default_judge,
                repeats=args.repeats,
                concurrency=args.concurrency,
            )
        )
    if args.suite in ("code", "all"):
        reports.append(
            await run_code_suite(
                CODE_EVAL_CASES,
                score_fn=_default_code_score,
                repeats=args.repeats,
                concurrency=args.concurrency,
            )
        )
    report = merge_reports(*reports)
    _print_report(report)

    baseline_path = Path(args.baseline)
    baseline = load_baseline(baseline_path)
    if baseline is None or args.update_baseline:
        save_baseline(report, baseline_path)
        print(f"\n已保存基线 → {baseline_path}")
        return 0

    verdict = compare_with_baseline(report, baseline, noise_floor=args.noise)
    print("\n=== 对比基线 ===")
    for cat, delta in sorted(verdict.deltas.items()):
        flag = "❌ 退化" if cat in verdict.regressions else "✅"
        print(f"  {cat:8s}: {delta:+.3f}  {flag}")
    print(f"总体变化：{verdict.overall_delta:+.3f}")
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if verdict.passed:
        print("\n✅ 未检测到退化")
        return 0
    print(f"\n❌ 检测到退化维度：{verdict.regressions}")
    return 1


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(prog="eval.agent_ci", description="Agent CI 回归评测")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="跑评测并与基线对比")
    run.add_argument("--suite", choices=["qa", "code", "all"], default="all")
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--concurrency", type=int, default=2)
    run.add_argument("--baseline", default=str(BASELINE_PATH))
    run.add_argument("--update-baseline", action="store_true")
    run.add_argument("--noise", type=float, default=DEFAULT_NOISE_FLOOR)
    run.add_argument("--json-out", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：返回进程退出码。"""
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return asyncio.run(_cmd_run(args))
    return 2


if __name__ == "__main__":
    sys.exit(main())
