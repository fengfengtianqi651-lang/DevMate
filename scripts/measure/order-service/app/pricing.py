"""订单定价逻辑（示例项目，供 DevMate Issue→PR 流水线实测）。"""
from __future__ import annotations

import time
from decimal import Decimal


def calc_total(items: list[dict[str, str]]) -> Decimal:
    """汇总订单金额：items 形如 [{"price": "10.00", "qty": "2"}, ...]。"""
    total = Decimal("0")
    for item in items:
        total += Decimal(item["price"]) * int(item["qty"])
    return total


class OrderBalance:
    """订单余额账户：支持按请求号幂等扣款。"""

    def __init__(self, balance: Decimal) -> None:
        self.balance = balance
        self._done: set[str] = set()

    def deduct(self, request_id: str, amount: Decimal) -> bool:
        """扣减 amount，同一 request_id 只扣一次；余额不足或重复请求返回 False。"""
        if request_id in self._done:
            return False
        if amount > self.balance:
            return False
        time.sleep(0.002)  # 模拟 I/O 延迟
        self.balance -= amount
        self._done.add(request_id)
        return True
