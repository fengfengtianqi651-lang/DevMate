"""infra/settings.py —— ShanYangClaw 的配置中枢

- 所有 API Key / Base URL / 连接串统一从这里取，不散落在业务代码里
- Pydantic Settings 做类型校验，缺失关键项时给清晰报错
- 字段前缀 SYC_（ShanYangClaw 缩写），避免与系统其他环境变量撞名
- 单例：模块级 _settings 与 get_settings() 返回同一个实例
"""
from __future__ import annotations

import os

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# 角色 → 档位 的静态默认（settings.role_tiers 可覆盖；动态路由时由 infra.router 按任务难度覆盖）
DEFAULT_ROLE_TIERS: dict[str, str] = {
    "main": "strong",
    "planner": "strong",
    "researcher": "cheap",
    "coder": "strong",
    "tester": "standard",
    "reviewer": "strong",
}


class Settings(BaseSettings):
    """全局配置（环境变量前缀 SYC_，同时读取 .env）。"""

    model_config = SettingsConfigDict(
        env_prefix="SYC_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ===== 模型 =====
    model_name: str = "qwen-max"
    model_provider: str = "openai"
    api_key: SecretStr                    # 用 SecretStr，避免密钥被 print/log 泄露
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model_tiers: dict[str, str] = {
        "strong": "qwen-max",        # 难任务：规划、写代码、审查
        "standard": "qwen-plus",     # 中等任务：测试
        "cheap": "qwen-turbo",       # 简单任务：读代码、总结
    }
    role_tiers: dict[str, str] = dict(DEFAULT_ROLE_TIERS)

    # ===== 连接弹性 =====
    max_retries: int = 12
    timeout: int = 60

    # ===== 持久化底座 =====
    database_url: str = "postgresql://syc:syc@localhost:5433/shanyang"
    pg_pool_min: int = 2
    pg_pool_max: int = 20
    redis_url: str = "redis://localhost:6380/0"
    redis_pool_max: int = 20

    # ===== 运行 =====
    log_level: str = "INFO"
    mcp_servers: dict[str, dict] = {}

    # ===== 飞书（凭据只从 .env 读，不写默认值）=====
    feishu_app_id: str = ""
    feishu_app_secret: SecretStr = SecretStr("")
    feishu_encrypt_key: str = ""
    feishu_verification_token: str = ""

    # ===== 网关多租户：{api_key: tenant_id}（用 SYC_API_KEYS JSON 配置）=====
    api_keys: dict[str, str] = {}

    # ===== 沙箱 =====
    sandbox_provider: str = "docker"        # docker（自托管）/ daytona（外部托管）
    sandbox_runtime: str = "runc"           # runc(加固容器) / runsc(gVisor) / kata(microVM)
    sandbox_image: str = "shanyang-sandbox:latest"
    sandbox_workdir: str = "/home/agent"    # 容器内工作目录（tmpfs，可写）
    sandbox_mem_limit: str = "512m"
    sandbox_pids_limit: int = 256
    sandbox_cpus: str = "1.0"
    sandbox_pool_size: int = 4

    # ===== 团队流水线（Issue → 审查门禁 → PR）=====
    team_pipeline_enabled: bool = True      # 服务主路径走五角色团队流水线
    review_max_rounds: int = 2              # 审查不通过最多返工几轮
    pipeline_open_pr: bool = False          # 默认关闭：人工审批通过后才允许 gh pr create

    # ===== 动态模型路由（Jev 判难度 + 规则兜底）=====
    router_use_jev: bool = True             # 配了 typesafe_api_key 才真正调 Jev
    typesafe_api_key: SecretStr = SecretStr("")
    typesafe_base_url: str = "https://api.typesafe.ai"
    typesafe_model: str = "jev-latest"
    typesafe_timeout: float = 10.0

    # ===== 网关：CORS 与限流 =====
    cors_origins: str = (                    # 逗号分隔；不要用 "*"（带凭据时浏览器会拒绝，也等于没设防）
        "http://localhost:8000,http://127.0.0.1:8000,"
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:5173,http://127.0.0.1:5173"
    )
    issue_rate_limit: str = "30/minute"      # /issues 端点每个租户的限流
    webhook_rate_limit: str = "120/minute"   # /webhook 端点每个来源 IP 的限流

    # ===== 并发与限流 =====
    max_concurrent_llm: int = 8              # 进程级 LLM 并发闸（LLMConcurrencyMiddleware）
    ratelimit_enabled: bool = True

    # ===== 可观测 =====
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr = SecretStr("")
    langsmith_project: str = "shanyang-claw"
    langsmith_endpoint: str = "https://api.smith.langchain.com"

    @property
    def cors_origin_list(self) -> list[str]:
        """把逗号分隔的 cors_origins 拆成列表（供 CORSMiddleware 使用）。"""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def mcp_enabled(self) -> bool:
        """是否配置了至少一个 MCP server。"""
        return bool(self.mcp_servers)


def _export_langsmith_env(s: Settings) -> None:
    """把 LangSmith 变量写回 os.environ（LangSmith 库只读环境变量，不读 Settings 对象）。"""
    if not s.langsmith_tracing:
        return
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_API_KEY"] = s.langsmith_api_key.get_secret_value()
    os.environ["LANGSMITH_PROJECT"] = s.langsmith_project
    os.environ["LANGSMITH_ENDPOINT"] = s.langsmith_endpoint


_settings = Settings()
_export_langsmith_env(_settings)


def get_settings() -> Settings:
    """全进程单例。业务代码统一通过它拿配置。"""
    return _settings
