# Issue→PR 端到端实测脚本

对应 `docs/实测与评测报告.md` 第 1、3、5 节。

- `order-service/`：样例工程。`app/pricing.py` 含 `calc_total` 与带竞态的 `OrderBalance.deduct`，`tests/test_pricing.py`，`AGENTS.md`（团队约定：金额用 Decimal、公开函数带类型注解与 docstring、改动附 pytest 测试）。
- `measure.py`：顺序执行 8 条示例 Issue（`--ids` 可只跑部分），走真实流水线（路由 → Docker 沙箱 → planner / researcher / coder / tester / reviewer → 审查硬门禁 → 返工升档），通过 TokenTracker 回调采集全链路（主 Agent + 子代理）token 与成本。
  - `--policy routed`：使用路由器选档（默认）；
  - `--policy all-strong`：固定 strong 的全强档基线（运行时替换 `agent.pipeline.decide_tier`）。
- `concurrency.py`：6 条 Issue 并发执行，共享进程级沙箱池（上限 `SYC_SANDBOX_POOL_SIZE`，默认 4）与 LLM 并发闸（`SYC_MAX_CONCURRENT_LLM`，默认 8）；给 `middleware.concurrency._llm_sem` 包一层计时信号量，采集墙钟耗时、逐条耗时、沙箱获取排队、LLM 闸门等待与峰值并发。

运行前提：仓库根目录 `.venv` 已安装依赖，`.env` 配置 DashScope Key，Docker 可用。

```bash
.venv/bin/python scripts/measure/measure.py --policy routed --out scripts/measure/results_routed.json
.venv/bin/python scripts/measure/measure.py --policy all-strong --out scripts/measure/results_strong.json
.venv/bin/python scripts/measure/concurrency.py --ids iss-01,iss-02,iss-03,iss-04,iss-05,iss-06
```

2026-12-19 实测结果（结果文件随仓库提交）：

| 文件 | 说明 |
| --- | --- |
| `results_routed.json` | 路由策略，8 条顺序执行 |
| `results_strong.json` | 全强档基线，8 条顺序执行 |
| `results_concurrency.json` | 6 条并发执行 |
