"""calc_total 的基础测试。"""
from decimal import Decimal

from app.pricing import calc_total


def test_calc_total_basic():
    items = [{"price": "10.00", "qty": "2"}, {"price": "5.50", "qty": "1"}]
    assert calc_total(items) == Decimal("25.50")


def test_calc_total_empty():
    assert calc_total([]) == Decimal("0")
