"""tests/test_exec_scorer.py —— 编码题评分器：干净沙箱骨架 + 评分流程"""
from __future__ import annotations

import asyncio

import sandbox.docker_manager as dm
from eval.exec_scorer import EVAL_SEED_ROOT, score_in_sandbox


def test_eval_seed_root_is_clean_fixture():
    """编码题沙箱只 seed 干净骨架，不带仓库自身依赖外部包的测试。"""
    assert EVAL_SEED_ROOT.is_dir()
    files = dm._iter_seed_files(EVAL_SEED_ROOT, ("app", "tests", "skills"), ("AGENTS.md",))
    rel = {name for name, _ in files}
    assert {"app/__init__.py", "tests/__init__.py", "AGENTS.md"} <= rel
    assert all(not name.startswith("tests/test_") for name in rel)


class _FakeResult:
    output = "3 passed in 0.05s"


class _FakeDownload:
    def __init__(self, content: bytes) -> None:
        self.content = content


class _FakeSandbox:
    """记录 seed / upload / execute 调用的假沙箱。"""

    def __init__(self) -> None:
        self.workdir = "/home/agent"
        self.uploaded: list[tuple[str, bytes]] = []
        self.commands: list[str] = []

    def upload_files(self, files: list[tuple[str, bytes]]) -> None:
        self.uploaded.extend(files)

    def execute(self, command: str) -> _FakeResult:
        self.commands.append(command)
        return _FakeResult()

    def download_files(self, paths: list[str]) -> list[_FakeDownload]:
        return [_FakeDownload(b"def calc_total(items: list[dict]) -> str:\n    return '0.00'\n")]


def test_score_in_sandbox_seeds_fixture_and_scores(monkeypatch):
    sandbox = _FakeSandbox()
    seeded: dict = {}

    async def fake_create() -> _FakeSandbox:
        return sandbox

    async def fake_destroy(_sandbox) -> None:
        return None

    async def fake_seed(_sandbox, root=None, **kwargs) -> None:
        seeded["root"] = root

    monkeypatch.setattr(dm, "create_one_sandbox", fake_create)
    monkeypatch.setattr(dm, "destroy_sandbox", fake_destroy)
    monkeypatch.setattr(dm, "seed_project", fake_seed)

    class _FakeAgent:
        async def ainvoke(self, payload, config=None):
            return {"messages": []}

    case = {
        "id": "exec-xx",
        "category": "exec",
        "issue": "写 calc_total",
        "target_file": "app/calc.py",
        "test_file": "/home/agent/tests/test_calc.py",
        "test_code": "def test_x():\n    pass\n",
    }
    out = asyncio.run(
        score_in_sandbox(case, lambda **kwargs: _FakeAgent(), thread_id="t")
    )
    assert seeded["root"] == EVAL_SEED_ROOT
    assert sandbox.uploaded[0][0] == "/home/agent/tests/test_calc.py"
    assert out["score"] == 1.0
    assert out["static"]["has_type_hints"] is True
