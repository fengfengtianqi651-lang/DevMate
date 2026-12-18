"""infra/llm_router.py —— 多模型路由（统一抽象 + 按档位选 + 动态角色映射）

工程化要点：
- 模型注册表来自配置（settings.model_tiers），增减/调整不改业务代码；
- 业务代码按"逻辑档位"取模型（get_model("strong") / get_model_for_role("coder")），
  不直接写模型名——换模型只改配置；
- 角色 → 档位：
  - 不传 base_tier：用 settings.role_tiers 的静态默认（兼容旧行为）；
  - 传 base_tier（由 infra.router 按任务难度判定）：用 tier_for_role 的动态映射，
    决策逻辑（truth table）写在代码里，可测；
- 缓存已构造的模型对象，避免重复构造。
"""
from __future__ import annotations

from functools import lru_cache

from langchain.chat_models import init_chat_model

from infra.settings import get_settings
from infra.logging import get_logger

logger = get_logger()

TIER_ORDER: tuple[str, ...] = ("cheap", "standard", "strong")

# 角色 → 档位 的默认映射（settings.role_tiers 可覆盖；这里集中管理"谁用什么档"）
ROLE_TO_TIER: dict[str, str] = {
    "main": "strong",
    "planner": "strong",
    "researcher": "cheap",
    "coder": "strong",
    "tester": "standard",
    "reviewer": "strong",
}


@lru_cache(maxsize=None)
def _build(model_name: str):
    """按模型名构造一个 chat model（带缓存）。统一走 OpenAI 兼容接口 + base_url。"""
    s = get_settings()
    logger.info("构造模型：{}", model_name)
    extra: dict = {}
    if s.model_provider == "openai":
        # 百炼 OpenAI 兼容接口默认一轮只返回一个工具调用；打开并行工具调用可少跑几轮。
        # 其它 provider 不一定认这个参数（如 Anthropic 会报错），所以按 provider 判断。
        extra["model_kwargs"] = {"parallel_tool_calls": True}
    return init_chat_model(
        model=model_name,
        model_provider=s.model_provider,
        api_key=s.api_key.get_secret_value(),
        base_url=s.base_url,
        temperature=0,
        max_retries=s.max_retries,
        timeout=s.timeout,
        **extra,
    )


def get_model(tier: str = "strong"):
    """按档位取模型对象。tier ∈ settings.model_tiers（strong/standard/cheap）。"""
    tiers = get_settings().model_tiers
    if tier not in tiers:
        raise KeyError(f"未知模型档位：{tier}，可选：{list(tiers)}")
    return _build(tiers[tier])


def bump_tier(tier: str) -> str:
    """把档位升一级（cheap→standard→strong，strong 封顶）。"""
    if tier not in TIER_ORDER:
        raise ValueError(f"未知模型档位：{tier}")
    idx = min(TIER_ORDER.index(tier) + 1, len(TIER_ORDER) - 1)
    return TIER_ORDER[idx]


def tier_for_role(role: str, base_tier: str) -> str:
    """动态路由：按任务基准档位 base_tier 决定角色用哪档模型（决策在代码里）。

    truth table：
      - researcher 固定 cheap（只读代码 / 查资料，不需要强模型）
      - tester 最高 standard（写测试不需要最强模型）
      - reviewer：基准 strong 时 strong，否则 standard（审查兜底质量）
      - main / planner / coder：跟任务基准档位走
    """
    if base_tier not in TIER_ORDER:
        raise ValueError(f"未知模型档位：{base_tier}")
    if role == "researcher":
        return "cheap"
    if role == "tester":
        return "standard" if base_tier == "strong" else base_tier
    if role == "reviewer":
        return "strong" if base_tier == "strong" else "standard"
    return base_tier


def get_model_for_role(role: str, base_tier: str | None = None):
    """按角色取模型（用于子代理）。

    - base_tier 为 None：用 settings.role_tiers 的静态映射（兼容旧行为）；
    - base_tier 不为 None：用 tier_for_role 的动态映射（按任务难度选档）。
    """
    if base_tier is not None:
        tier = tier_for_role(role, base_tier)
    else:
        tiers = get_settings().role_tiers or ROLE_TO_TIER
        tier = tiers.get(role, "strong")
    return get_model(tier)
