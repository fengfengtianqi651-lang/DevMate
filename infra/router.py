"""infra/router.py —— 任务难度路由（Jev 做判断，代码做决策，规则兜底）

设计（按 TypeSafe 官方 skill 的原则）：
- 不让 Jev 直接回答"该用哪个模型"；只问原子判断（复杂度 Score / 是否多文件 / 是否高风险）；
- 阈值与真值表写在代码里（decide_tier_from_signals），可见、可测；
- Jev 没配 key / 调用失败 → 自动回退到确定性规则（_rules_decide），任务不失败。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from infra.jev import JevClient, JevError
from infra.llm_router import bump_tier
from infra.logging import get_logger
from infra.settings import get_settings

logger = get_logger()

YES_THRESHOLD = 0.7
NO_THRESHOLD = 0.3

# 按 skill 的写法：写平实、一个问题一个判断、选项名具体、false 写具体情形
ROUTER_QUESTIONS: dict[str, dict] = {
    "complexity": {
        "type": "score",
        "instructions": "How complex is the code change this issue asks for?",
        "criteria": [
            "A trivial edit: wording, a comment, documentation, or a single-line change",
            "A moderate change: a focused change in one file, with tests",
            "A complex change: multiple files, an algorithm, concurrency, a database schema, security, or a data migration",
        ],
    },
    "multi_file": {
        "type": "noul",
        "instructions": "Does this issue require modifying more than one source file?",
        "criteria": {
            "true": "The change touches two or more source files",
            "false": "The change touches one source file or none",
        },
    },
    "risky": {
        "type": "noul",
        "instructions": "Does this issue involve concurrency, a database schema change, security, or a data migration?",
        "criteria": {
            "true": "The issue involves concurrency, locking, a schema or data migration, security, authentication, or permissions",
            "false": "The issue is ordinary business logic, tests, or documentation",
        },
    },
}

RISK_KEYWORDS: tuple[str, ...] = (
    "concurren", "race condition", "deadlock", "lock", "thread", "schema", "migration",
    "security", "auth", "token", "encrypt", "permission", "transaction", "index",
    "cache", "distributed", "idempoten", "retry",
    "并发", "锁", "竞态", "迁移", "安全", "鉴权", "权限", "事务", "分布式", "幂等",
)
COMPLEX_KEYWORDS: tuple[str, ...] = (
    "refactor", "algorithm", "architecture", "redesign", "rewrite",
    "重构", "算法", "架构", "重写", "设计",
)
TRIVIAL_KEYWORDS: tuple[str, ...] = (
    "typo", "rename", "comment", "docstring", "readme", "文案", "注释", "改名", "错别字",
)
_FILE_PATH_RE = re.compile(
    r"[\w/\-]+\.(?:py|ts|tsx|js|java|go|rs|sql|ya?ml)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class RoutingDecision:
    """一次路由决策：最终档位 + 来源 + 原因 + 信号值。"""

    tier: str
    source: str                       # jev / rules / rules_fallback
    reason: str
    signals: dict[str, float] = field(default_factory=dict)


def decide_tier_from_signals(
    risky: float, multi_file: float, complex_prob: float, score: float
) -> tuple[str, bool]:
    """真值表：把 Jev 的判断映射成模型档位。返回 (tier, 是否处于不确定带)。

    规则：
      - 高风险（risky≥0.7）或 复杂度最高级概率≥0.7 → strong
      - 多文件（≥0.7）或 复杂度期望值≥1.0 → standard
      - 否则 → cheap
      - 任一概率落在 (0.3, 0.7) 不确定带 → 升一档（宁可多花一点，也别让弱模型硬扛）
    """
    if risky >= YES_THRESHOLD or complex_prob >= YES_THRESHOLD:
        tier = "strong"
    elif multi_file >= YES_THRESHOLD or score >= 1.0:
        tier = "standard"
    else:
        tier = "cheap"
    uncertain = any(NO_THRESHOLD < p < YES_THRESHOLD for p in (risky, multi_file, complex_prob))
    if uncertain:
        tier = bump_tier(tier)
    return tier, uncertain


def _rules_decide(issue: str) -> RoutingDecision:
    """确定性规则兜底：关键词 + 文件路径数量 + 简短问答。"""
    text = issue.lower()
    for kw in RISK_KEYWORDS:
        if kw in text:
            return RoutingDecision("strong", "rules", f"命中高风险关键词：{kw}")
    for kw in COMPLEX_KEYWORDS:
        if kw in text:
            return RoutingDecision("strong", "rules", f"命中复杂变更关键词：{kw}")
    paths = set(_FILE_PATH_RE.findall(text))
    if len(paths) >= 2:
        return RoutingDecision("standard", "rules", f"涉及多个文件：{sorted(paths)}")
    if any(kw in text for kw in TRIVIAL_KEYWORDS) and len(issue) < 400:
        return RoutingDecision("cheap", "rules", "命中简单改动关键词")
    if len(issue) <= 120 and ("?" in issue or "？" in issue):
        return RoutingDecision("cheap", "rules", "简短问答")
    return RoutingDecision("standard", "rules", "默认档位")


async def _jev_decide(issue: str, jev: JevClient) -> RoutingDecision:
    """用 Jev 的原子判断 + 代码真值表得出档位。"""
    answers = await jev.ask({"issue": issue}, ROUTER_QUESTIONS)
    try:
        risky_a = answers["risky"]
        multi_a = answers["multi_file"]
        comp_a = answers["complexity"]
        risky = float(risky_a.noul) if risky_a.noul is not None else 0.0
        multi = float(multi_a.noul) if multi_a.noul is not None else 0.0
        complex_prob = float(comp_a.probabilities.get("2", 0.0))
        score = float(comp_a.score) if comp_a.score is not None else 0.0
    except (KeyError, TypeError, ValueError) as e:
        raise JevError(f"Jev 路由响应缺少字段：{e}") from e
    tier, uncertain = decide_tier_from_signals(risky, multi, complex_prob, score)
    signals = {
        "risky": risky,
        "multi_file": multi,
        "complex_prob": complex_prob,
        "complexity_score": score,
    }
    reason = (
        f"Jev 判断：risky={risky:.2f} multi_file={multi:.2f} "
        f"complex={complex_prob:.2f} score={score:.2f}"
    )
    if uncertain:
        reason += "（存在不确定带，升一档）"
    return RoutingDecision(tier=tier, source="jev", reason=reason, signals=signals)


async def decide_tier(
    issue: str, *, jev: JevClient | None = None, use_jev: bool | None = None
) -> RoutingDecision:
    """决定一个 Issue 的模型基准档位。

    - use_jev=None 时：settings.router_use_jev 为真且（传入了 jev 或配了 typesafe key）才用 Jev；
    - Jev 调用失败 → 自动回退规则（source=rules_fallback），不让任务失败。
    """
    s = get_settings()
    if use_jev is None:
        use_jev = s.router_use_jev and (
            jev is not None or bool(s.typesafe_api_key.get_secret_value())
        )
    if use_jev:
        client = jev or JevClient.from_settings()
        if client is not None:
            try:
                return await _jev_decide(issue, client)
            except JevError as e:
                logger.warning("Jev 路由失败，回退规则：{}", e)
                d = _rules_decide(issue)
                return RoutingDecision(
                    d.tier, "rules_fallback", f"Jev 不可用（{e}）；{d.reason}", d.signals
                )
    return _rules_decide(issue)
