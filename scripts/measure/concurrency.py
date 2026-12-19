#!/usr/bin/env python3
"""DevMate Issue→PR 流水线并发实测。

同时提交 N 条 Issue（默认 iss-01..iss-06），共享进程级沙箱池（上限 4）与 LLM 并发闸（上限 8），
采集：墙钟耗时、逐条耗时、沙箱获取排队时间、LLM 并发闸等待/峰值、状态与成本。
结果写入 scripts/measure/results_concurrency.json。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure as M  # noqa: E402  （导入即 chdir 到仓库并设好 sys.path）

from agent.main import build_team_agent  # noqa: E402
from agent.pipeline import run_pipeline  # noqa: E402
from infra.settings import get_settings  # noqa: E402
from sandbox.manager import acquire_sandbox  # noqa: E402
from sandbox.pool import get_sandbox_pool  # noqa: E402

OUT = Path(__file__).resolve().parent / "results_concurrency.json"


class TimedSemaphore:
    """包一层 asyncio.Semaphore，记录每次 acquire 的等待时长与峰值并发。"""

    def __init__(self, inner: asyncio.Semaphore) -> None:
        self._inner = inner
        self.waits: list[float] = []
        self.in_use = 0
        self.peak = 0

    async def __aenter__(self) -> "TimedSemaphore":
        t0 = time.perf_counter()
        await self._inner.acquire()
        self.waits.append(time.perf_counter() - t0)
        self.in_use += 1
        self.peak = max(self.peak, self.in_use)
        return self

    async def __aexit__(self, *exc) -> bool:
        self.in_use -= 1
        self._inner.release()
        return False


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="iss-01,iss-02,iss-03,iss-04,iss-05,iss-06")
    ap.add_argument("--timeout", type=float, default=1500.0)
    args = ap.parse_args()
    wanted = [x.strip() for x in args.ids.split(",") if x.strip()]
    items = [i for i in M.ISSUES if i["id"] in wanted]
    items.sort(key=lambda i: wanted.index(i["id"]))

    import middleware.concurrency as mc

    gate = TimedSemaphore(mc._llm_sem)  # noqa: SLF001
    mc._llm_sem = gate  # type: ignore[assignment]

    settings = get_settings()
    pool = get_sandbox_pool()
    recs: dict[str, dict] = {}
    t_all0 = time.perf_counter()

    async def run_one(item: dict) -> None:
        tid = f"conc-{item['id']}-{int(time.time() * 1000)}"
        rec: dict = {"id": item["id"], "expect": item["expect"], "thread_id": tid,
                     "t_start": time.perf_counter() - t_all0, "acquire_wait": None}
        recs[item["id"]] = rec
        handler = M.TokenTracker()
        states: list[dict] = []

        def builder(**kwargs):
            return M.CapturingAgent(build_team_agent(**kwargs), states, handler)

        async def factory(_tid: str):
            a0 = time.perf_counter()
            bundle = await acquire_sandbox(_tid, project_root=M.SAMPLE_ROOT)
            rec["acquire_wait"] = round(time.perf_counter() - a0, 3)
            return bundle

        t0 = time.perf_counter()
        res = None
        timed_out = False
        try:
            res = await asyncio.wait_for(
                run_pipeline(
                    item["text"], user_id="measure", channel="cli", tenant_id="measure",
                    thread_id=tid, sandbox_factory=factory, agent_builder=builder,
                    host_root=M.SAMPLE_ROOT,
                ),
                timeout=args.timeout,
            )
        except asyncio.TimeoutError:
            timed_out = True
        except Exception as e:  # noqa: BLE001
            rec["error"] = repr(e)[:300]
        rec.update({
            "duration_s": round(time.perf_counter() - t0, 2),
            "end_offset_s": round(time.perf_counter() - t_all0, 2),
            "timed_out": timed_out,
            "status": res.status if res else ("timeout" if timed_out else "error"),
            "tier": res.tier if res else None,
            "source": res.source if res else None,
            "attempts": res.attempts if res else 0,
            "changed_files": res.changed_files if res else [],
            "error": (res.error if res else rec.get("error")),
            "llm_all": handler.summary(),
        })

    await asyncio.gather(*(run_one(i) for i in items))
    wall = time.perf_counter() - t_all0

    out_recs = [recs[i["id"]] for i in items]
    waits = sorted(gate.waits)
    summary = {
        "n_issues": len(items),
        "wall_s": round(wall, 2),
        "sequential_sum_s": round(sum(r["duration_s"] for r in out_recs), 2),
        "speedup": round(sum(r["duration_s"] for r in out_recs) / wall, 2) if wall else 0,
        "sandbox_pool_max": pool.max_size,
        "llm_gate_max": settings.max_concurrent_llm,
        "llm_calls_total": len(gate.waits),
        "llm_peak_inflight": gate.peak,
        "llm_wait_calls_gt_0.05s": sum(1 for w in waits if w > 0.05),
        "llm_wait_max_s": round(waits[-1], 3) if waits else 0.0,
        "llm_wait_p95_s": round(waits[int(len(waits) * 0.95) - 1], 3) if waits else 0.0,
        "total_cost_yuan": str(sum(float(r["llm_all"]["cost_yuan"]) for r in out_recs)),
        "issues": out_recs,
    }
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
