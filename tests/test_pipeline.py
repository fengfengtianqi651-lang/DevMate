"""tests/test_pipeline.py —— Issue→PR 流水线：门禁解析、diff、返工与升级、结果格式"""
from __future__ import annotations

import asyncio

from langchain_core.messages import ToolMessage

from agent.pipeline import (
    _rework_prompt,
    collect_diff,
    extract_review_result,
    format_pipeline_reply,
    render_pr_payload,
    run_pipeline,
    unified_diff_text,
    PipelineResult,
)
from infra.jev import JevAnswer
from subagents.schemas import ReviewResult


def _review_json(approved: bool, issues=None, summary="ok") -> str:
    return ReviewResult(
        approved=approved, summary=summary, issues=issues or [], security_notes=[]
    ).model_dump_json()


class FakeJev:
    """固定返回 trivial 判断的假 Jev，避免测试访问网络。"""

    def __init__(self) -> None:
        self.answers = {
            "risky": JevAnswer(type="noul", noul=0.1),
            "multi_file": JevAnswer(type="noul", noul=0.1),
            "complexity": JevAnswer(type="score", score=0.1, probabilities={"0": 0.9, "2": 0.1}),
        }

    async def ask(self, state, questions):
        return self.answers


class _ExecResult:
    def __init__(self, output: str) -> None:
        self.output = output
        self.exit_code = 0
        self.truncated = False


class _DL:
    def __init__(self, path: str, content: bytes | None) -> None:
        self.path = path
        self.content = content


class FakeBackend:
    """假沙箱后端：files 的 key 是相对 workdir 的路径。"""

    def __init__(self, files: dict[str, bytes], workdir: str = "/w") -> None:
        self.files = files
        self.workdir = workdir

    def execute(self, command: str, *, timeout: int | None = None):
        return _ExecResult("\n".join(sorted(self.files)))

    def download_files(self, paths: list[str]):
        out = []
        for p in paths:
            rel = p.removeprefix(f"{self.workdir}/")
            out.append(_DL(p, self.files.get(rel)))
        return out


class _FakeBundle:
    def __init__(self, backend: FakeBackend, workdir: str = "/w") -> None:
        self.backend = backend
        self.workdir = workdir
        self.sandbox = object()
        self.client = None


class _FakeAgent:
    def __init__(self, states: list[dict]) -> None:
        self.states = list(states)
        self.prompts: list[str] = []

    async def ainvoke(self, payload, config=None):
        self.prompts.append(payload["messages"][0]["content"])
        return self.states.pop(0)


def _state(approved: bool, issues=None, summary="ok") -> dict:
    return {
        "messages": [
            ToolMessage(
                content=_review_json(approved, issues=issues, summary=summary),
                tool_call_id="call-1",
            )
        ]
    }


# ---------- 审查结论解析 ----------

def test_extract_review_result_from_tool_message():
    state = {"messages": [{"role": "user", "content": "issue"}, _state(True, summary="通过")["messages"][0]]}
    r = extract_review_result(state)
    assert r is not None and r.approved is True and r.summary == "通过"


def test_extract_review_result_tolerates_wrapped_text():
    msg = ToolMessage(
        content="Reviewer 结论如下：\n" + _review_json(False, ["缺测试"]) + "\n完毕",
        tool_call_id="1",
    )
    r = extract_review_result({"messages": [msg]})
    assert r is not None and r.approved is False and r.issues == ["缺测试"]


def test_extract_review_result_skips_invalid_json():
    bad = ToolMessage(content='{"approved": true}', tool_call_id="1")   # 缺 summary → 校验失败
    good = ToolMessage(content=_review_json(True), tool_call_id="2")
    assert extract_review_result({"messages": [bad, good]}) is not None
    assert extract_review_result({"messages": [bad]}) is None


def test_extract_review_result_none_when_absent():
    assert extract_review_result({"messages": [{"role": "user", "content": "hi"}]}) is None
    assert extract_review_result({}) is None


# ---------- diff ----------

def test_unified_diff_text_new_file():
    d = unified_diff_text("app/new.py", None, b"x = 1\n")
    assert "--- /dev/null" in d and "+++ b/app/new.py" in d and "+x = 1" in d


def test_unified_diff_text_changed_file():
    d = unified_diff_text("app/a.py", b"x = 1\n", b"x = 2\n")
    assert "-x = 1" in d and "+x = 2" in d


def test_collect_diff_detects_changed_and_new(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "a.py").write_bytes(b"x = 1\n")
    backend = FakeBackend({"app/a.py": b"x = 2\n", "app/new.py": b"y = 3\n"})
    diff, changed = collect_diff(backend, "/w", tmp_path)
    assert changed == ["app/a.py", "app/new.py"]
    assert "-x = 1" in diff and "+x = 2" in diff and "+y = 3" in diff


def test_collect_diff_no_changes(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "a.py").write_bytes(b"x = 1\n")
    backend = FakeBackend({"app/a.py": b"x = 1\n"})
    diff, changed = collect_diff(backend, "/w", tmp_path)
    assert diff == "" and changed == []


# ---------- 流水线：门禁 / 返工 / 升级 / 错误 ----------

def _run(tmp_path, states, *, max_rounds=2, rounds_override=None, agent_box=None, built_box=None, released_box=None):
    backend = FakeBackend({"app/a.py": b"x = 2\n"})
    agent = _FakeAgent(states)
    if agent_box is not None:
        agent_box.append(agent)

    async def fake_acquire(tid):
        return _FakeBundle(backend)

    async def fake_release(bundle):
        if released_box is not None:
            released_box.append(bundle)

    def fake_build(**kwargs):
        if built_box is not None:
            built_box.append(kwargs)
        return agent

    return asyncio.run(
        run_pipeline(
            "把 a.py 的 x 改成 2",
            thread_id="t-1",
            jev=FakeJev(),
            sandbox_factory=fake_acquire,
            release_fn=fake_release,
            agent_builder=fake_build,
            host_root=tmp_path,
            max_review_rounds=max_rounds,
        )
    )


def test_run_pipeline_approved_flow(tmp_path):
    built: list = []
    released: list = []
    agents: list = []
    result = _run(
        tmp_path, [_state(True, summary="通过")],
        agent_box=agents, built_box=built, released_box=released,
    )
    assert result.status == "approved"
    assert result.attempts == 1
    assert result.tier == "cheap"
    assert result.review is not None and result.review.approved
    assert result.changed_files == ["app/a.py"]
    assert "审查通过" in result.reply
    assert result.pr is not None and result.pr["title"].startswith("fix:")
    assert built[0]["base_tier"] == "cheap"
    assert len(released) == 1
    assert agents[0].prompts == ["把 a.py 的 x 改成 2"]


def test_run_pipeline_rejected_then_rework_approved(tmp_path):
    built: list = []
    agents: list = []
    result = _run(
        tmp_path,
        [
            _state(False, ["缺少边界测试"], summary="有问题"),
            _state(True, summary="通过"),
        ],
        max_rounds=3, agent_box=agents, built_box=built,
    )
    assert result.status == "approved"
    assert result.attempts == 2
    assert "缺少边界测试" in agents[0].prompts[1]
    # 第一轮 cheap → 返工时升一档到 standard
    assert built[0]["base_tier"] == "cheap"
    assert built[1]["base_tier"] == "standard"


def test_run_pipeline_rejected_exhausts_rounds(tmp_path):
    released: list = []
    result = _run(
        tmp_path,
        [_state(False, ["还不行"]), _state(False, ["还不行"])],
        max_rounds=2, released_box=released,
    )
    assert result.status == "rejected"
    assert result.attempts == 2
    assert result.pr is None
    assert "审查未通过" in result.reply
    assert len(released) == 1


def test_run_pipeline_missing_review_counts_as_rejected(tmp_path):
    result = _run(tmp_path, [{"messages": [{"role": "assistant", "content": "做完了"}]}], max_rounds=1)
    assert result.status == "rejected"
    assert result.review is None
    assert "未返回结构化结论" in result.reply


def test_run_pipeline_error_returns_error_status():
    async def boom(tid):
        raise RuntimeError("docker 不可用")

    result = asyncio.run(
        run_pipeline("x", thread_id="t-3", jev=FakeJev(), sandbox_factory=boom)
    )
    assert result.status == "error"
    assert "docker 不可用" in (result.error or "")
    assert result.reply.startswith("❌")


# ---------- 回复与 PR 载荷 ----------

def test_rework_prompt_none_mentions_review_result():
    assert "ReviewResult" in _rework_prompt(None)


def test_format_pipeline_reply_error():
    r = PipelineResult(thread_id="t", status="error", tier="strong", source="rules", reason="r", error="boom")
    assert "boom" in format_pipeline_reply(r)


def test_render_pr_payload_contains_review_and_files():
    r = PipelineResult(
        thread_id="t", status="approved", tier="standard", source="jev", reason="r",
        attempts=2, review=ReviewResult(approved=True, summary="LGTM", issues=[], security_notes=["无硬编码密钥"]),
        changed_files=["app/a.py"], diff="+x = 2\n",
    )
    payload = render_pr_payload(r, "把 a.py 的 x 改成 2")
    assert payload["title"].startswith("fix: 把 a.py")
    assert "LGTM" in payload["body"]
    assert "app/a.py" in payload["body"]
    assert "无硬编码密钥" in payload["body"]
    assert payload["patch"] == "+x = 2\n"
