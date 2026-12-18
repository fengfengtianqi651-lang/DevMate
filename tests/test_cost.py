"""tests/test_cost.py —— 成本计量必须用 Decimal（团队铁律：禁止 float 做货币运算）"""
from __future__ import annotations

from decimal import Decimal

from obs.metrics import compute_llm_cost, record_llm_cost


def test_compute_llm_cost_is_exact_decimal():
    # qwen-max 示例价：input 0.0024 元/1K，output 0.0096 元/1K
    cost = compute_llm_cost("strong", 1000, 1000)
    assert isinstance(cost, Decimal)
    assert cost == Decimal("0.0120")


def test_compute_llm_cost_avoids_float_drift():
    cost = compute_llm_cost("cheap", 1000, 0)
    assert cost == Decimal("0.0003")
    # float 会算出 0.00030000000000000003 这类值；Decimal 必须精确
    assert str(cost) == "0.0003"


def test_compute_llm_cost_fractional_tokens():
    cost = compute_llm_cost("standard", 1, 1)   # 0.0008/1000 + 0.0020/1000
    assert cost == Decimal("0.0008") / Decimal(1000) + Decimal("0.0020") / Decimal(1000)


def test_unknown_tier_falls_back_to_standard():
    assert compute_llm_cost("mystery", 1000, 0) == compute_llm_cost("standard", 1000, 0)


def test_record_llm_cost_returns_decimal():
    cost = record_llm_cost("strong", 2000, 500)
    assert isinstance(cost, Decimal)
    assert cost == Decimal("0.0048") + Decimal("0.0048")
