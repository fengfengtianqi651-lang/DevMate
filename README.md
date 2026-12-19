<div align="center">
  <img src="docs/assets/devmate.svg" width="100%" alt="DevMate · 从 Issue 到经过审查的代码补丁" />

  <h1>DevMate · 多智能体研发助手</h1>

  <p>提交一条 Issue，让智能体在隔离沙箱中改代码、跑测试，再由只读审查员检查改动。</p>

  <p>
    <a href="pyproject.toml"><img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square" /></a>
    <a href="api/app.py"><img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-009688?style=flat-square" /></a>
    <a href="agent/main.py"><img alt="Deep Agents + LangGraph" src="https://img.shields.io/badge/Deep%20Agents-LangGraph-4453A6?style=flat-square" /></a>
    <a href="sandbox/Dockerfile"><img alt="Docker sandbox" src="https://img.shields.io/badge/Sandbox-Docker-1976D2?style=flat-square" /></a>
    <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-217659?style=flat-square" /></a>
  </p>

  <p><a href="#实战示例">实战示例</a> &nbsp;·&nbsp; <a href="#快速开始">快速开始</a> &nbsp;·&nbsp; <a href="#工作原理">工作原理</a> &nbsp;·&nbsp; <a href="#评测结果">评测结果</a> &nbsp;·&nbsp; <a href="docs/reference.md">配置与接口</a></p>
</div>

## 实战示例

> 给订单服务加上会员折扣。一级、二级、三级会员分别打 9.5 折、9 折和 8.5 折。金额用 `Decimal`，补齐类型注解、文档和 pytest 测试。

这是[示例订单服务](scripts/measure/order-service/)中的一条真实任务。下面是 [`iss-03` 的运行记录](scripts/measure/results_routed.json)。

| 阶段 | 结果 |
| :--- | :--- |
| 实现 | 在 `app/pricing.py` 添加 `apply_vip_discount(total, vip_level)` |
| 测试 | 在 `tests/test_pricing.py` 用参数化用例覆盖三个会员等级 |
| 审查 | 首轮通过。审查员确认了金额精度、类型注解和输入校验 |
| 交付 | 两个文件共新增 46 行，生成补丁、PR 标题和正文 |

默认情况下，**是否提交由你决定**。HTTP 接口返回审查结论和改动摘要。调用 [`run_pipeline()`](agent/pipeline.py) 可以直接取得 `result.diff` 和审查通过后生成的 `result.pr`。

## 快速开始

准备好 [uv](https://docs.astral.sh/uv/)、[Docker](https://www.docker.com/) 和一个可用的 DashScope API Key。只想了解代码？先跑第一步的离线测试即可。

### 1. 获取项目并运行测试

```bash
git clone https://github.com/fengfengtianqi651-lang/DevMate.git
cd DevMate
uv sync --locked
SYC_API_KEY=test uv run pytest -q
```

### 2. 准备本地环境

```bash
cp -n .env.example .env
docker run -d --name devmate-pg -p 127.0.0.1:5433:5432 \
  -e POSTGRES_USER=devmate -e POSTGRES_PASSWORD=devmate \
  -e POSTGRES_DB=devmate pgvector/pgvector:pg17
docker run -d --name devmate-redis -p 127.0.0.1:6380:6379 redis:7-alpine
docker build -t devmate-sandbox:latest ./sandbox
```

在 `.env` 里填好 `SYC_API_KEY`。它用于调用模型，和客户端访问 `/issues` 时使用的 `SYC_API_KEYS` 是两套密钥。已有 PostgreSQL 和 Redis 的用户可直接修改[连接配置](.env.example)，跳过对应的容器命令。

> [!NOTE]
> 示例凭据只适合本机试用。请勿提交 `.env`。提交任务会调用模型，可能产生费用。

### 3. 启动服务，提交第一条 Issue

```bash
uv run uvicorn api.app:app --host 127.0.0.1 --port 8000
```

打开 [Web 对话](http://127.0.0.1:8000/) 或 [交互式 API 文档](http://127.0.0.1:8000/docs)。也可以另开终端，对当前仓库的 [报价接口](app/quote.py) 提交任务。

```bash
curl http://127.0.0.1:8000/issues \
  -H 'Content-Type: application/json' \
  -H 'X-API-Key: local-demo' \
  -d '{"issue":"为 app/quote.py 的 quote 函数补充文档和测试，覆盖负数数量，保持现有逻辑。"}'
```

响应中的 `reply` 包含执行摘要，`approved` 表示审查是否通过。下次请求带上相同的 `thread_id` 即可续聊。

## 工作原理

```mermaid
flowchart LR
    I([Issue]) --> R[模型选档]
    R --> S[沙箱内实现与测试]
    S --> V{只读审查}
    V -->|通过| P[补丁与 PR 草稿]
    V -->|还有轮次| S
    V -->|达到上限| F[返回问题清单]
```

- **任务分工**　主智能体按需委派给 [planner、researcher、coder、tester 和 reviewer](subagents/profiles.py)。审查员只有读取权限，提出的问题交回执行团队修改。
- **模型选择**　[路由器](infra/router.py)根据风险、涉及文件和复杂度选择模型。未配置 Jev 时走规则判断，返工时可升档。默认最多执行两轮，含首轮。
- **沙箱隔离**　[Docker 沙箱](sandbox/docker_manager.py)默认禁用网络，使用只读根文件系统和可写临时目录。任务结束后回收容器，也支持 Daytona。
- **服务接入**　[FastAPI](api/app.py) 提供 SSE 对话和任务接口。[飞书回调](channels/webhook.py)使用 Redis 去重，配合 [arq worker](tasks/worker.py) 异步执行。

<details>
<summary><strong>展开查看异步任务、会话与监控</strong></summary>

| 用途 | 入口 |
| :--- | :--- |
| 启动队列消费者 | 在另一个终端运行 `uv run arq tasks.worker.WorkerSettings` |
| 提交与查询 | `POST /jobs` · `GET /jobs/{id}` |
| 恢复会话 | [会话标识](channels/session.py) · [PostgreSQL 持久化](infra/db.py) |
| 观测服务 | `/healthz` · `/readyz` · [Prometheus 指标](obs/metrics.py) · [调用成本](middleware/cost.py) |

</details>

## 评测结果

以下数据来自仓库中保存的本地样本。任务通过数按审查员的结论统计，Agent CI 则按题目评分。

| 评测 | 样本 | 结果 |
| :--- | :--- | :--- |
| [顺序执行](scripts/measure/results_routed.json) | 8 条订单服务 Issue | **8 / 8** 通过审查 |
| [并发执行](scripts/measure/results_concurrency.json) | 同时提交 6 条，沙箱池上限 4 | **4 / 6** 通过，1 条审查未通过，1 条模型调用超时 |
| [Agent CI](eval/baseline.json) | 32 道开放题 + 4 道沙箱编码题 | 综合得分 **0.8778** |

[查看实测报告](docs/实测与评测报告.md) · [复现 Issue 测量](scripts/measure/README.md) · [运行回归评测](docs/reference.md#测试与评测)

---

<div align="center">
  <a href="LICENSE">MIT License</a> &nbsp;·&nbsp;
  <a href="AGENTS.md">开发约定</a> &nbsp;·&nbsp;
  <a href="https://github.com/fengfengtianqi651-lang/DevMate/issues">反馈问题</a>
</div>
