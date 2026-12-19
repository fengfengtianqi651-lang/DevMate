"""eval/code_cases.py —— 带隐藏测试的编码用例（客观评分，沙箱内 pytest 0/1）

每条用例在独立的干净沙箱里执行：seed 只放 eval/fixtures/sandbox_project（空的 app/ 与
tests/ 骨架 + AGENTS.md），agent 写完代码后由评分器写入隐藏测试并跑 pytest。
"""
CODE_EVAL_CASES = [
    {
        "id": "exec-01",
        "category": "exec",
        "issue": "在 /home/agent/app/calc.py 实现 calc_total(items)，"
                 "items 形如 [{'price':'10.00','qty':2}]，金额用 Decimal，返回总价字符串。",
        "target_file": "app/calc.py",                # 相对 workdir，用于静态检查取回
        "test_file": "/home/agent/tests/test_calc.py",
        "test_code": (
            "from decimal import Decimal\n"
            "from app.calc import calc_total\n"
            "def test_basic():\n"
            "    assert calc_total([{'price':'10.00','qty':2}]) == '20.00'\n"
            "def test_multi():\n"
            "    assert calc_total([{'price':'1.50','qty':3},{'price':'2.00','qty':1}]) == '6.50'\n"
        ),
    },
    {
        "id": "exec-02",
        "category": "exec",
        "issue": "在 /home/agent/app/textutil.py 实现 is_palindrome(s: str) -> bool 函数："
                 "判断字符串是否为回文（忽略大小写），带类型注解和 docstring。",
        "target_file": "app/textutil.py",
        "test_file": "/home/agent/tests/test_textutil.py",
        "test_code": (
            "from app.textutil import is_palindrome\n"
            "def test_basic():\n"
            "    assert is_palindrome('racecar') is True\n"
            "    assert is_palindrome('Hello') is False\n"
            "def test_case_insensitive():\n"
            "    assert is_palindrome('AbBa') is True\n"
            "def test_empty():\n"
            "    assert is_palindrome('') is True\n"
        ),
    },
    {
        "id": "exec-03",
        "category": "exec",
        "issue": "在 /home/agent/app/money.py 实现 format_yuan(cents: int) -> str："
                 "把整数分格式化为保留两位小数的元字符串（如 1250 → '12.50'），"
                 "用 Decimal 避免浮点误差，带类型注解和 docstring。",
        "target_file": "app/money.py",
        "test_file": "/home/agent/tests/test_money.py",
        "test_code": (
            "from app.money import format_yuan\n"
            "def test_basic():\n"
            "    assert format_yuan(1250) == '12.50'\n"
            "    assert format_yuan(100) == '1.00'\n"
            "def test_zero_and_negative():\n"
            "    assert format_yuan(0) == '0.00'\n"
            "    assert format_yuan(-5) == '-0.05'\n"
        ),
    },
    {
        "id": "exec-04",
        "category": "exec",
        "issue": "在 /home/agent/app/orders.py 实现 merge_orders(orders: list[dict]) -> dict[str, str]："
                 "每条订单形如 {'user_id': 'u1', 'amount': '1.10'}，按 user_id 合并金额"
                 "（用 Decimal 相加），返回 {user_id: 总金额字符串}，金额保留两位小数，"
                 "带类型注解和 docstring。",
        "target_file": "app/orders.py",
        "test_file": "/home/agent/tests/test_orders.py",
        "test_code": (
            "from app.orders import merge_orders\n"
            "def test_basic():\n"
            "    orders = [{'user_id': 'u1', 'amount': '1.10'}, {'user_id': 'u1', 'amount': '2.20'}]\n"
            "    assert merge_orders(orders) == {'u1': '3.30'}\n"
            "def test_multi():\n"
            "    orders = [{'user_id': 'u1', 'amount': '1.00'}, {'user_id': 'u2', 'amount': '0.50'},\n"
            "              {'user_id': 'u2', 'amount': '0.50'}]\n"
            "    assert merge_orders(orders) == {'u1': '1.00', 'u2': '1.00'}\n"
            "def test_empty():\n"
            "    assert merge_orders([]) == {}\n"
        ),
    },
]
