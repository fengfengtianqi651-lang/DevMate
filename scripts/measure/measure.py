#!/usr/bin/env python3
"""DevMate Issue→PR 团队流水线端到端实测脚本。

对每个 Issue：run_pipeline（路由 → 沙箱 → 五角色团队 → 审查门禁 → 返工 → diff/PR 载荷），
采集：端到端耗时、状态、轮次、改动文件、全链路 token/成本（callback，含子代理）、
主 Agent 计量（CostMeter state / Prometheus）、沙箱冷启动、工具调用次数。
结果增量写入 scripts/measure/results.json。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SAMPLE_ROOT = Path(__file__).resolve().parent / "order-service"
OUT = Path(__file__).resolve().parent / "results.json"

os.chdir(REPO)
sys.path.insert(0, str(REPO))

from langchain_core.callbacks import BaseCallbackHandler  # noqa: E402
from prometheus_client import REGISTRY  # noqa: E402

from agent.main import build_team_agent  # noqa: E402
from agent.pipeline import run_pipeline  # noqa: E402
from infra.settings import get_settings  # noqa: E402
from obs.metrics import compute_llm_cost  # noqa: E402
from sandbox.manager import acquire_sandbox  # noqa: E402

TIERS = ("strong", "standard", "cheap")

ISSUES: list[dict[str, str]] = [
    {
        "id": "iss-01",
        "expect": "cheap",
        "text": (
            "把 app/pricing.py 中 calc_total 函数的 docstring 补充完整，说明参数和返回值，"
            "不要改变现有逻辑。按团队流程完成。"
        ),
    },
    {
        "id": "iss-02",
        "expect": "standard",
        "text": (
            "在 app/pricing.py 新增 calc_discounted_total(items, coupon) 函数："
            "coupon 支持满减 {'type': 'amount', 'value': '5.00'} 和百分比折扣 "
            "{'type': 'percent', 'value': '10'}，金额一律用 Decimal；"
            "并在 tests/test_pricing.py 补充 pytest 用例，覆盖正常、边界与无效优惠券。按团队流程完成。"
        ),
    },
    {
        "id": "iss-03",
        "expect": "strong",
        "text": (
            "修复 app/pricing.py 中并发扣款导致的竞态问题：多个请求同时扣减同一订单金额时可能超卖，"
            "需要加锁并保证幂等，同时在 tests/test_pricing.py 补充并发测试。按团队流程完成。"
        ),
    },
    {
        "id": "iss-04",
        "expect": "standard",
        "text": (
            "在 app/pricing.py 增加 apply_vip_discount(total, vip_level) 函数：vip_level 为 1/2/3 时"
            "分别打 9.5/9/8.5 折，金额用 Decimal，带类型注解和 docstring，并补充 pytest 测试。按团队流程完成。"
        ),
    },
    {
        "id": "iss-05",
        "expect": "standard",
        "text": (
            "在 app/pricing.py 中新增 format_yuan(amount: Decimal) -> str 函数：把金额格式化为保留两位小数的"
            "字符串（如 Decimal('12.5') 返回 '12.50'），带类型注解，并在 tests/test_pricing.py 补充 pytest 用例。"
            "按团队流程完成。"
        ),
    },
    {
        "id": "iss-06",
        "expect": "cheap",
        "text": (
            "把 app/pricing.py 里 calc_total 的注释写清楚一些，说明 items 的格式，不要改逻辑。按团队流程完成。"
        ),
    },
    {
        "id": "iss-07",
        "expect": "strong",
        "text": (
            "修复 app/pricing.py 中 OrderBalance.deduct 的线程安全问题：并发重复请求会重复扣款，"
            "需要加锁并保证幂等，同时校验 amount 必须为正数；在 tests/test_pricing.py 补充并发测试。按团队流程完成。"
        ),
    },
    {
        "id": "iss-08",
        "expect": "standard",
        "text": (
            "在 app/pricing.py 中新增 validate_coupon(coupon: dict) -> bool 函数：校验优惠券格式"
            "（amount 类型的 value 必须是正数字符串，percent 类型的 value 必须在 0 到 100 之间），无效返回 False；"
            "并在 tests/test_pricing.py 补充测试。按团队流程完成。"
        ),
    },
]


class TokenTracker(BaseCallbackHandler):
    """记录全链路（主 Agent + 子代理）每次模型调用的 token。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._models: dict[str, str] = {}

    def _remember(self, run_id, kwargs) -> None:
        params = kwargs.get("invocation_params") or {}
        model = params.get("model") or params.get("model_name") or "unknown"
        if run_id is not None:
            self._models[str(run_id)] = model

    def on_chat_model_start(self, serialized, messages, *, run_id=None, **kwargs):  # noqa: ANN001, ANN002
        self._remember(run_id, kwargs)

    def on_llm_start(self, serialized, prompts, *, run_id=None, **kwargs):  # noqa: ANN001, ANN002
        self._remember(run_id, kwargs)

    def on_llm_end(self, response, *, run_id=None, **kwargs):  # noqa: ANN001, ANN002
        model = self._models.pop(str(run_id), None) if run_id is not None else None
        usage: dict = {}
        try:
            msg = response.generations[0][0].message
            usage = getattr(msg, "usage_metadata", None) or {}
            if not model:
                model = (getattr(msg, "response_metadata", None) or {}).get("model_name")
        except Exception:  # noqa: BLE001
            pass
        self.calls.append({
            "model": model or "unknown",
            "input": int(usage.get("input_tokens", 0)),
            "output": int(usage.get("output_tokens", 0)),
        })

    def summary(self) -> dict:
        by_model: dict[str, dict[str, int]] = {}
        for c in self.calls:
            m = by_model.setdefault(c["model"], {"calls": 0, "input": 0, "output": 0})
            m["calls"] += 1
            m["input"] += c["input"]
            m["output"] += c["output"]
        tiers = {v: k for k, v in get_settings().model_tiers.items()}
        total_in = sum(c["input"] for c in self.calls)
        total_out = sum(c["output"] for c in self.calls)
        cost = 0
        for model, agg in by_model.items():
            tier = tiers.get(model, "standard")
            cost += compute_llm_cost(tier, agg["input"], agg["output"])
        return {
            "calls": len(self.calls),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cost_yuan": str(cost),
            "by_model": by_model,
        }


class CapturingAgent:
    """包一层：注入 token 回调 + 保存每轮最终 state（读 CostMeter 的主 Agent 计量）。"""

    def __init__(self, inner, sink: list, handler: TokenTracker) -> None:
        self._inner = inner
        self._sink = sink
        self._handler = handler

    async def ainvoke(self, payload, config=None):
        cfg = dict(config or {})
        cfg["callbacks"] = [*list(cfg.get("callbacks") or []), self._handler]
        state = await self._inner.ainvoke(payload, config=cfg)
        self._sink.append(state)
        return state


def _val(name: str, labels: dict | None = None) -> float:
    v = REGISTRY.get_sample_value(name, labels or {})
    return float(v) if v is not None else 0.0


def _tool_counts() -> dict[str, float]:
    out: dict[str, float] = {}
    for fam in REGISTRY.collect():
        if fam.name == "agent_tool_calls":
            for s in fam.samples:
                if s.name == "agent_tool_calls_total":
                    out[f"{s.labels.get('tool')}/{s.labels.get('status')}"] = float(s.value)
    return out


def snapshot() -> dict:
    snap = {
        "sandbox_create_sum": _val("sandbox_create_duration_seconds_sum"),
        "sandbox_create_count": _val("sandbox_create_duration_seconds_count"),
        "llm_calls": {},
        "tokens": {},
        "cost": {},
        "tool_calls": _tool_counts(),
    }
    for tier in TIERS:
        for status in ("ok", "error"):
            snap["llm_calls"][f"{tier}/{status}"] = _val(
                "agent_llm_calls_total", {"tier": tier, "status": status}
            )
        for direction in ("input", "output"):
            snap["tokens"][f"{tier}/{direction}"] = _val(
                "agent_llm_tokens_total", {"tier": tier, "direction": direction}
            )
        snap["cost"][tier] = _val("agent_llm_cost_yuan_total", {"tier": tier})
    return snap


def _diff_stats(diff: str) -> tuple[int, int]:
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _delta(before: dict, after: dict, key: str) -> dict:
    return {
        k: round(after[key].get(k, 0.0) - before[key].get(k, 0.0), 6)
        for k in set(before[key]) | set(after[key])
    }


async def run_one(item: dict, timeout_s: float) -> dict:
    handler = TokenTracker()
    states: list[dict] = []

    def builder(**kwargs):
        return CapturingAgent(build_team_agent(**kwargs), states, handler)

    async def factory(tid: str):
        return await acquire_sandbox(tid, project_root=SAMPLE_ROOT)

    before = snapshot()
    t0 = time.perf_counter()
    timed_out = False
    res = None
    try:
        res = await asyncio.wait_for(
            run_pipeline(
                item["text"],
                user_id="measure",
                channel="cli",
                tenant_id="measure",
                sandbox_factory=factory,
                agent_builder=builder,
                host_root=SAMPLE_ROOT,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        timed_out = True
    elapsed = time.perf_counter() - t0
    after = snapshot()

    last_state = states[-1] if states else {}
    added, removed = _diff_stats(res.diff) if res else (0, 0)
    rec = {
        "id": item["id"],
        "expect_tier": item.get("expect"),
        "text": item["text"],
        "duration_s": round(elapsed, 2),
        "timed_out": timed_out,
        "status": res.status if res else "timeout",
        "approved": bool(res and res.status == "approved"),
        "tier": res.tier if res else None,
        "source": res.source if res else None,
        "reason": res.reason if res else None,
        "attempts": res.attempts if res else 0,
        "changed_files": res.changed_files if res else [],
        "diff_added_lines": added,
        "diff_removed_lines": removed,
        "review_summary": (res.review.summary if res and res.review else None),
        "review_issues": (res.review.issues if res and res.review else []),
        "error": (res.error if res else ("timeout" if timed_out else None)),
        "sandbox_create_s": round(
            after["sandbox_create_sum"] - before["sandbox_create_sum"], 3
        ),
        "sandbox_create_count": int(
            after["sandbox_create_count"] - before["sandbox_create_count"]
        ),
        "llm_all": handler.summary(),
        "prom_llm_calls": _delta(before, after, "llm_calls"),
        "prom_tokens": _delta(before, after, "tokens"),
        "prom_cost_yuan": _delta(before, after, "cost"),
        "tool_calls": _delta(before, after, "tool_calls"),
        "main_state_tokens": {
            "input": int(last_state.get("total_input_tokens") or 0),
            "output": int(last_state.get("total_output_tokens") or 0),
            "attempts_captured": len(states),
        },
        "thread_id": res.thread_id if res else None,
        "reply": (res.reply[:1200] if res else ""),
    }
    return rec


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="", help="逗号分隔的 issue id；空=全部")
    ap.add_argument("--timeout", type=float, default=900.0, help="单个 Issue 超时秒数")
    ap.add_argument("--policy", choices=["routed", "all-strong"], default="routed",
                    help="routed=按路由档位；all-strong=固定 strong 的基线")
    ap.add_argument("--out", default=str(OUT), help="结果文件路径")
    args = ap.parse_args()

    out_path = Path(args.out)
    if args.policy == "all-strong":
        # 固定 strong 基线：绕开路由器，直接给流水线一个 strong 决策
        import agent.pipeline as ap_mod
        from infra.router import RoutingDecision

        async def _forced(issue: str, *, jev=None, use_jev=None) -> RoutingDecision:
            return RoutingDecision(tier="strong", source="baseline", reason="全强档基线（固定 strong）")

        ap_mod.decide_tier = _forced  # type: ignore[assignment]

    wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
    items = [i for i in ISSUES if not wanted or i["id"] in wanted]
    results: list[dict] = []
    if out_path.exists():
        try:
            results = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            results = []

    for item in items:
        print(f"\n=== {item['id']} (expect={item.get('expect')}, policy={args.policy}) start ===", flush=True)
        rec = await run_one(item, args.timeout)
        rec["policy"] = args.policy
        print(json.dumps(rec, ensure_ascii=False, indent=2), flush=True)
        results = [r for r in results if r.get("id") != rec["id"]] + [rec]
        out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"=== {item['id']} done: status={rec['status']} tier={rec['tier']} "
              f"attempts={rec['attempts']} duration={rec['duration_s']}s ===", flush=True)

    print("\nALL DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
