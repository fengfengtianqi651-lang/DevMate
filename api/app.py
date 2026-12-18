"""api/app.py —— FastAPI 入口 + lifespan（建池/持久化/挂资源）

工程化核心：
- 在 lifespan 建一个 AsyncConnectionPool，同时构造 AsyncPostgresSaver + AsyncPostgresStore；
- setup() 建表（首次）；把 checkpointer/store/redis 挂到 app.state 供全局复用；
- 关闭时统一释放——资源生命周期完全归服务所有，绝不在请求里临时建连。
- 网关层：API Key 鉴权（见 gateway/auth.py）、按租户限流（SlowAPI，见 gateway/limiter.py）、
  CORS 白名单（settings.cors_origins，不用 "*"）。
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres import AsyncPostgresStore
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from slowapi.errors import RateLimitExceeded

from api.routes.chat import router as chat_router
from api.routes.issues import router as issues_router
from api.routes.jobs import router as jobs_router
from api.routes.tasks_bg import router as tasks_bg_router
from api.schemas import HealthResponse
from channels.webhook import router as webhook_router
from gateway.limiter import bucket_for, limiter
from infra.db import build_pg_pool
from infra.logging import get_logger
from infra.redis import build_redis
from infra.settings import get_settings
from obs.metrics import RATELIMIT_REJECTED, PrometheusMiddleware
from profiles import register_all_profiles
from tasks.queue import get_arq_redis
from tasks.store import init_task_table

logger = get_logger()
WEB_INDEX = Path(__file__).resolve().parent.parent / "web" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ① 注册 Harness Profile（第 7 章）——在任何 agent 构建前
    register_all_profiles()

    # ② 建并打开 Postgres 连接池（一个池，喂 saver + store）
    pool = build_pg_pool()
    await pool.open()
    logger.info("Postgres 连接池已打开")

    # ③ 用同一个池构造异步 saver / store，并 setup（首次建表）
    checkpointer = AsyncPostgresSaver(pool)
    store = AsyncPostgresStore(pool)
    await checkpointer.setup()
    await store.setup()
    await init_task_table(pool)
    logger.info("AsyncPostgresSaver / AsyncPostgresStore 已 setup")

    # ④ Redis 池 + arq 队列连接
    redis = build_redis()
    arq_redis = await get_arq_redis()

    # ⑤ 挂到 app.state，供所有请求复用
    app.state.pg_pool = pool
    app.state.checkpointer = checkpointer
    app.state.store = store
    app.state.redis = redis
    app.state.arq_redis = arq_redis

    try:
        yield                      # —— 服务运行中 ——
    finally:
        # ⑥ 关闭时统一释放
        await arq_redis.close()
        await redis.aclose()
        await pool.close()
        logger.info("连接池已释放")


app = FastAPI(title="ShanYangClaw DevMate API", lifespan=lifespan)
app.include_router(issues_router)
app.include_router(webhook_router)
app.include_router(chat_router)
app.include_router(tasks_bg_router)
app.include_router(jobs_router)
app.state.limiter = limiter


async def _on_rate_limited(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """限流命中：记指标（按租户/IP 分桶）+ 返回 429。"""
    RATELIMIT_REJECTED.labels(bucket_for(request)).inc()
    return JSONResponse(
        status_code=429,
        content={"detail": f"请求过于频繁，请稍后重试（{exc.detail}）"},
        headers={"Retry-After": "60"},
    )


app.add_exception_handler(RateLimitExceeded, _on_rate_limited)
app.add_middleware(PrometheusMiddleware)

# CORS：只放行配置的白名单（settings.cors_origins，逗号分隔），不再用 "*"
_s = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_s.cors_origin_list,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
)


# 统一异常处理：不把内部堆栈暴露给客户端
@app.exception_handler(Exception)
async def unhandled_exc_handler(request: Request, exc: Exception):
    logger.exception("未处理异常：{}", exc)
    return JSONResponse(status_code=500, content={"detail": "内部错误，请稍后重试"})


# 健康检查：liveness（纯探活）
@app.get("/healthz", response_model=HealthResponse)
async def healthz():
    return HealthResponse(status="ok")


# 健康检查：readiness（依赖就绪才 OK）
@app.get("/readyz", response_model=HealthResponse)
async def readyz(request: Request):
    pool = getattr(request.app.state, "pg_pool", None)
    if pool is None:
        return JSONResponse(status_code=503, content={"status": "not_ready", "detail": "pool 未就绪"})
    return HealthResponse(status="ready")


# Web 前端（同源托管，省去跨域配置；开发期也可用 Vite 等独立端口，见 cors_origins）
@app.get("/")
async def index():
    if WEB_INDEX.is_file():
        return FileResponse(WEB_INDEX)
    return JSONResponse({"name": "ShanYangClaw DevMate API", "docs": "/docs"})


@app.get("/metrics")                              # 普通路由，避开 app.mount 的 307
async def metrics():
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        # 生产多进程（Gunicorn 多 worker）：聚合所有 worker
        from prometheus_client import CollectorRegistry, multiprocess
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        data = generate_latest(registry)
    else:
        data = generate_latest()                  # 本地单进程：默认全局 registry
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)
