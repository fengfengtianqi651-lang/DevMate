"""tests/test_router.py —— 动态模型路由测试（规则兜底 + Jev 真值表 + 角色映射）"""
from __future__ import annotations

import asyncio

import pytest

from infra.jev import JevAnswer, JevError
from infra.llm_router import bump_tier, tier_for_role
from infra.router import (
    ROUTER_QUESTIONS,
    _rules_decide,
    decide_tier,
    decide_tier_from_signals,
)


class FakeJev:
    """假的 Jev 客户端：直接返回预设答案。"""

    def __init__(self, answers=None, error: Exception | None = None) -> None:
        self.answers = answers or {}
        self.error = error
        self.calls: list[tuple] = []

    async def ask(self, state, questions):
        self.calls.append((state, questions))
        if self.error is not None:
            raise self.error
        return self.answers


def _jev_answers(risky: float, multi: float, complex_prob: float, score: float):
    return {
        "risky": JevAnswer(type="noul", noul=risky),
        "multi_file": JevAnswer(type="noul", noul=multi),
        "complexity": JevAnswer(
            type="score",
            score=score,
            probabilities={"0": max(0.0, 1 - complex_prob), "2": complex_prob},
        ),
    }


# ---------- 规则兜底 ----------

def test_rules_risky_keyword_is_strong():
    d = _rules_decide("给订单扣库存加分布式锁，避免并发超卖")
    assert d.tier == "strong"
    assert d.source == "rules"


def test_rules_trivial_is_cheap():
    d = _rules_decide("把 README 里的错别字改一下")
    assert d.tier == "cheap"


def test_rules_multiple_files_is_standard():
    d = _rules_decide("修改 app/pricing.py 和 tests/test_pricing.py 两个文件")
    assert d.tier == "standard"


def test_rules_default_is_standard():
    d = _rules_decide("在 app/pricing.py 增加 calc_discounted_total 并写 pytest")
    assert d.tier == "standard"


def test_rules_short_question_is_cheap():
    d = _rules_decide("订单金额为什么不能用 float？")
    assert d.tier == "cheap"


# ---------- Jev 真值表 ----------

def test_signals_risky_is_strong():
    tier, uncertain = decide_tier_from_signals(0.9, 0.1, 0.1, 0.2)
    assert tier == "strong" and uncertain is False


def test_signals_trivial_is_cheap():
    tier, uncertain = decide_tier_from_signals(0.1, 0.1, 0.1, 0.2)
    assert tier == "cheap" and uncertain is False


def test_signals_multi_file_is_standard():
    tier, _ = decide_tier_from_signals(0.1, 0.9, 0.1, 0.5)
    assert tier == "standard"


def test_signals_high_score_is_standard():
    tier, _ = decide_tier_from_signals(0.1, 0.1, 0.1, 1.5)
    assert tier == "standard"


def test_signals_uncertain_band_bumps_one_tier():
    tier, uncertain = decide_tier_from_signals(0.5, 0.1, 0.1, 0.2)
    assert tier == "standard" and uncertain is True


def test_signals_uncertain_band_never_downgrades():
    tier, uncertain = decide_tier_from_signals(0.9, 0.5, 0.1, 0.2)
    assert tier == "strong" and uncertain is True


# ---------- decide_tier（Jev / 回退） ----------

def test_decide_tier_uses_jev():
    jev = FakeJev(_jev_answers(risky=0.95, multi=0.2, complex_prob=0.2, score=0.3))
    d = asyncio.run(decide_tier("加个并发锁", jev=jev))
    assert d.source == "jev"
    assert d.tier == "strong"
    assert d.signals["risky"] == 0.95
    assert len(jev.calls) == 1
    state, questions = jev.calls[0]
    assert state == {"issue": "加个并发锁"}
    assert set(questions) == set(ROUTER_QUESTIONS)


def test_decide_tier_jev_error_falls_back_to_rules():
    jev = FakeJev(error=JevError("boom"))
    d = asyncio.run(decide_tier("给订单扣库存加分布式锁", jev=jev))
    assert d.source == "rules_fallback"
    assert d.tier == "strong"
    assert "Jev 不可用" in d.reason


def test_decide_tier_use_jev_false_uses_rules():
    jev = FakeJev(_jev_answers(0.1, 0.1, 0.1, 0.1))
    d = asyncio.run(decide_tier("把 README 里的错别字改一下", jev=jev, use_jev=False))
    assert d.source == "rules"
    assert d.tier == "cheap"
    assert jev.calls == []


# ---------- 角色档位映射 ----------

@pytest.mark.parametrize(
    ("role", "base", "expected"),
    [
        ("main", "cheap", "cheap"),
        ("planner", "standard", "standard"),
        ("coder", "strong", "strong"),
        ("researcher", "strong", "cheap"),
        ("tester", "strong", "standard"),
        ("tester", "standard", "standard"),
        ("tester", "cheap", "cheap"),
        ("reviewer", "strong", "strong"),
        ("reviewer", "standard", "standard"),
        ("reviewer", "cheap", "standard"),
    ],
)
def test_tier_for_role_mapping(role, base, expected):
    assert tier_for_role(role, base) == expected


def test_tier_for_role_rejects_unknown_base():
    with pytest.raises(ValueError):
        tier_for_role("coder", "ultra")


def test_bump_tier():
    assert bump_tier("cheap") == "standard"
    assert bump_tier("standard") == "strong"
    assert bump_tier("strong") == "strong"
    with pytest.raises(ValueError):
        bump_tier("nope")


def test_router_questions_are_well_formed():
    assert ROUTER_QUESTIONS["complexity"]["type"] == "score"
    assert len(ROUTER_QUESTIONS["complexity"]["criteria"]) == 3
    assert ROUTER_QUESTIONS["risky"]["type"] == "noul"
    assert ROUTER_QUESTIONS["multi_file"]["type"] == "noul"
