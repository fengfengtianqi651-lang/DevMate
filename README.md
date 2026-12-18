# ShanYangClaw · DevMate

面向软件研发场景的多 Agent 编程协作平台：**Issue → 团队协作 → 审查门禁 → PR 产物**。
基于 DeepAgents / LangGraph，运行在加固沙箱中；带动态模型路由（Jev 意图判断 + 规则兜底）、
多租户网关、异步任务队列、审计与成本观测，以及内置的 Agent CI 回归评测。

## 核心能力

### 多代理编排
- 主 Agent 负责协调，按需 `task()` 委派给 5 个子代理：planner / researcher / coder / tester / reviewer。
- `SerialTaskMiddleware` 在 Harness 层强制"一轮最多委派一个子代理"，保证下游依赖顺序，不靠提示词自觉。
- `agent/pipeline.py` 的 `run_pipeline()` 跑完整流水线：
  `Issue → 难度判定 → 沙箱 → 团队执行 → 评审结论 → (不通过则返工) → diff / PR 载荷`。

### 安全执行
- 代码只在沙箱里改：docker（加固参数：`--network none`、`--read-only`、`--cap-drop ALL`、非 root、内存/PID/CPU 限制）
  或 Daytona 托管沙箱；沙箱池 `sandbox/pool.py` 控制并发上限、用完即弃。
- reviewer 子代理只读：`FilesystemPermission(write=deny)` + 只读工具白名单，在代码层强制。
- 审查角色输出结构化 `ReviewResult`（approved / summary / issues / security_notes），作为通过前的硬门禁。
- 网关：`/issues` 需 `X-API-Key` 鉴权并按租户限流（SlowAPI + Redis）；飞书 webhook 校验 `verification_token`；
  CORS 只放行白名单（`SYC_CORS_ORIGINS`）；API Key / 密钥只从 `.env` 读取，不入库、不进沙箱。

### 动态模型路由
- `infra/router.py` 判定任务难度档位（cheap / standard / strong）：
  - 优先调用 TypeSafe Jev（`infra/jev.py`）做三个原子判断：`risky`（高风险改动）、`multi_file`（跨文件）、`complexity`（0–2 分）；
  - 真值表做决策：高风险 / 高复杂度 → strong；多文件 / 中等分 → standard；否则 cheap；置信度落在不确定带（0.3–0.7）时升一档；
  - Jev 不可用或未配置 key 时自动回退到关键词 / 路径规则，流水线不中断。
- `infra/llm_router.py` 把基准档位映射到各角色（researcher 降到 cheap、reviewer 最低 standard 等），
  返工失败时 `bump_tier` 升级一档重试（cascade）。

### 异步任务
- 飞书 webhook 收到事件后做 Redis 幂等去重（`SET NX EX`），然后入 **arq** 队列立即返回；
  worker 执行完后由飞书渠道回发消息。arq 不可用时退回 FastAPI `BackgroundTasks`。
- 另有 `/tasks`（BackgroundTasks + Postgres 任务表）与 `/jobs`（arq 队列）两种异步提交接口。

### 会话管理与持久化
- LangGraph `AsyncPostgresSaver` / `AsyncPostgresStore` 持久化会话与记忆，按 `tenant_id + 渠道 + 会话 id` 绑定 `thread_id`。
- lifespan 中统一建池 / 建表 / 释放，资源生命周期归服务管理。

### 审计与成本观测
- `ToolAuditMiddleware` 记录每次工具调用；`CostMeterMiddleware` 统计 token 与费用（**Decimal 计费**，团队铁律）。
- Prometheus 指标：HTTP RED、LLM token/费用/耗时、工具调用、队列等待、沙箱数量、限流拒绝、幂等命中。

### 内置 Agent CI / 回归评测
- `eval/agent_ci.py`：对 QA 套件（LLM-as-judge）与编码套件（沙箱内跑隐藏 pytest）重复采样、按类别聚合，
  与基线对比，退化超过噪声带（默认 0.05）返回非零退出码，可直接接入 CI。
- `eval/exec_scorer.py`：agent 直接在评分沙箱内完成题目并跑隐藏测试，agent 与评分环境一致。

## 目录结构

```
agent/        pipeline.py（Issue→PR 流水线）、main.py（Agent 构建）、dispatcher.py
api/          app.py（FastAPI 入口）、routes/{issues,chat,webhook 相关}.py
channels/     handler.py（渠道无关核心）、webhook.py（飞书回调）、feishu.py、feishu_ws.py
infra/        settings.py、llm_router.py、router.py、jev.py、persistence/redis/db、idempotency
middleware/   audit / concurrency / context / cost / serial_task
subagents/    profiles.py（5 个子代理配置）、schemas.py
sandbox/      docker_manager.py（加固容器）、manager.py、pool.py
tasks/        worker.py（arq worker）、queue.py、store.py
gateway/      auth.py（API Key 鉴权）、limiter.py（按租户限流）
eval/         agent_ci.py、exec_scorer.py、judge.py、run_eval.py
obs/          metrics.py（Prometheus）
web/          index.html（Web 前端，支持 SSE 流式）
tests/        pytest 测试
```

## 快速开始

```bash
uv sync

# 配置 .env（至少需要 SYC_API_KEY；其余见下方）
cp .env.example .env    # 若无 example，按下方变量表手动填写

# 启动 API（含 Web 前端 /、SSE /chat/stream、Prometheus /metrics）
uv run uvicorn api.app:app --host 0.0.0.0 --port 8000

# 启动 arq worker（异步任务）
uv run arq tasks.worker.WorkerSettings
```

## 关键环境变量（前缀 `SYC_`）

| 变量 | 说明 | 默认 |
|---|---|---|
| `SYC_API_KEY` | 模型 API Key（必填） | — |
| `SYC_API_KEYS` | 多租户 API Key 映射 JSON：`{"key":"tenant"}` | `{}` |
| `SYC_TYPESAFE_API_KEY` | TypeSafe Jev key（不配则路由走规则） | 空 |
| `SYC_ROUTER_USE_JEV` | 是否启用 Jev 判定难度 | `true` |
| `SYC_TEAM_PIPELINE_ENABLED` | 主路径是否走团队流水线 | `true` |
| `SYC_REVIEW_MAX_ROUNDS` | 审查不通过最多返工轮数 | `2` |
| `SYC_PIPELINE_OPEN_PR` | 是否自动执行 `gh pr create` | `false` |
| `SYC_CORS_ORIGINS` | CORS 白名单（逗号分隔） | 本地 8000/3000/5173 |
| `SYC_ISSUE_RATE_LIMIT` / `SYC_WEBHOOK_RATE_LIMIT` | 限流阈值 | `30/minute` / `120/minute` |
| `SYC_MAX_CONCURRENT_LLM` | 进程级 LLM 并发闸 | `8` |
| `SYC_SANDBOX_PROVIDER` | `docker` / `daytona` | `docker` |
| `SYC_SANDBOX_POOL_SIZE` | docker 沙箱并发上限 | `4` |
| `SYC_FEISHU_VERIFICATION_TOKEN` | 飞书回调校验 token（生产必配） | 空 |
| `SYC_MCP_SERVERS` | MCP server 配置 JSON | `{}` |
| `SYC_DATABASE_URL` / `SYC_REDIS_URL` | Postgres / Redis 连接串 | 本地默认 |

## 主要接口

| 接口 | 说明 |
|---|---|
| `POST /issues` | 提交 Issue（`X-API-Key` 必填，按租户限流）；走团队流水线 |
| `POST /chat/stream` | Web 对话 SSE 流（`data: {"text": ...}` … `data: [DONE]`） |
| `POST /webhook/feishu` | 飞书回调（校验 token → 幂等去重 → arq 入队即返回） |
| `POST /webhook/generic` | 通用同步 Webhook |
| `POST /jobs`、`GET /jobs/{id}` | arq 异步提交与结果查询 |
| `POST /tasks`、`GET /tasks/{id}` | BackgroundTasks 异步提交与 Postgres 结果查询 |
| `GET /healthz`、`GET /readyz`、`GET /metrics` | 探活、就绪、Prometheus 指标 |

## 测试与评测

```bash
uv run pytest -q

# Agent CI：跑评测并与基线对比（退化超过噪声带则非零退出）
uv run python -m eval.agent_ci run --suite all --repeats 1 --baseline eval/baseline.json
uv run python -m eval.agent_ci run --suite qa --update-baseline
```

## 规范

- 金额一律用 `Decimal` 计算，禁止 float 做货币运算。
- 公开函数带类型注解与 docstring。
- 代码改动附带对应 pytest 测试。
