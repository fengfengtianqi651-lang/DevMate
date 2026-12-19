"""tests/test_profiles.py —— 子代理定义：reviewer 只读约束 + 沙箱后端兼容"""
from __future__ import annotations

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from agent.main import build_team_agent
from sandbox.docker_sandbox import DockerSandbox
from subagents.profiles import (
    REVIEWER_READONLY_PERMS,
    REVIEWER_READONLY_TOOLS,
    build_subagents,
)


class _FakeModel(GenericFakeChatModel):
    """不联网的假模型：deepagents 构建图时会调用 bind_tools，直接返回自身。"""

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):  # noqa: ANN001, ANN003
        return self


def _fake_model() -> _FakeModel:
    return _FakeModel(messages=iter([AIMessage(content="ok")]))


def _sandbox_backend() -> DockerSandbox:
    """只构造对象、不调用 docker：DockerSandbox 继承 BaseSandbox（SandboxBackendProtocol）。"""
    return DockerSandbox(container_id="dummy", workdir="/home/agent")


def _patch_models(monkeypatch) -> None:
    monkeypatch.setattr("subagents.profiles.get_model_for_role", lambda role, tier=None: _fake_model())
    monkeypatch.setattr("agent.main.build_model", lambda tier="strong": _fake_model())


def _reviewer(subagents: list[dict]) -> dict:
    return next(s for s in subagents if s["name"] == "reviewer")


def test_reviewer_on_sandbox_backend_uses_tool_whitelist_only(monkeypatch):
    """沙箱后端支持 execute，deepagents 0.7.35 不允许挂 FilesystemPermission —— 不能抛异常。"""
    _patch_models(monkeypatch)
    backend = _sandbox_backend()
    subs = build_subagents("/home/agent", base_tier="standard", backend=backend)
    reviewer = _reviewer(subs)

    assert "permissions" not in reviewer
    mw = reviewer["middleware"][0]
    assert mw.backend is backend                      # 绑定沙箱后端，不是默认 StateBackend
    assert [t.name for t in mw.tools] == REVIEWER_READONLY_TOOLS
    assert not mw._permissions                        # 没有 write_file/edit_file/delete/execute 工具


def test_reviewer_without_sandbox_backend_keeps_write_deny(monkeypatch):
    """非沙箱后端（测试/本地）仍保留 write deny 的第二道闸。"""
    _patch_models(monkeypatch)
    reviewer = _reviewer(build_subagents("/home/agent", base_tier="standard"))
    mw = reviewer["middleware"][0]
    assert mw._permissions == REVIEWER_READONLY_PERMS
    assert [t.name for t in mw.tools] == REVIEWER_READONLY_TOOLS


def test_build_team_agent_with_sandbox_backend(monkeypatch):
    """团队 Agent 能在沙箱后端上构建成功（修复前会抛 NotImplementedError）。"""
    _patch_models(monkeypatch)
    backend = _sandbox_backend()
    agent = build_team_agent(
        "thread-test", backend=backend, workdir="/home/agent",
        user_id="u", channel="cli", base_tier="standard",
    )
    assert agent is not None


def test_team_system_prompt_requires_delegation():
    """团队主 Agent 的 prompt 必须硬性要求委派子代理并拿到 reviewer 的 ReviewResult。"""
    from agent.main import _team_system_prompt

    prompt = _team_system_prompt("/home/agent")
    assert "task()" in prompt and "reviewer" in prompt and "ReviewResult" in prompt
    assert "不得亲自调用 write_file" in prompt
    assert "/home/agent/" in prompt
