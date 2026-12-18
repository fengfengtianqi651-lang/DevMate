"""tests/test_handler.py —— handle_message 走团队流水线（mock 掉 run_pipeline）"""
from __future__ import annotations

import asyncio

import channels.handler as handler_mod
from agent.pipeline import PipelineResult
from channels.base import InboundMessage
from channels.handler import handle_message, handle_message_result
from subagents.schemas import ReviewResult


def test_handle_message_result_uses_stable_thread_id(monkeypatch):
    captured: dict = {}

    async def fake_run_pipeline(issue, **kwargs):
        captured["issue"] = issue
        captured.update(kwargs)
        return PipelineResult(
            thread_id=kwargs["thread_id"], status="approved", tier="standard",
            source="rules", reason="r", attempts=1,
            review=ReviewResult(approved=True, summary="ok"),
            reply="✅ 审查通过",
        )

    monkeypatch.setattr(handler_mod, "run_pipeline", fake_run_pipeline)
    msg = InboundMessage(channel="feishu", user_id="u1", text="改代码", conversation_id="chat-1")
    res = asyncio.run(handle_message_result(msg, None, None, tenant_id="t1"))
    assert res.status == "approved"
    assert captured["tenant_id"] == "t1"
    assert captured["user_id"] == "u1"
    assert captured["channel"] == "feishu"
    assert len(captured["thread_id"]) == 32


def test_handle_message_returns_reply_from_pipeline(monkeypatch):
    async def fake_run_pipeline(issue, **kwargs):
        return PipelineResult(
            thread_id=kwargs["thread_id"], status="rejected", tier="cheap",
            source="rules", reason="r", attempts=1, reply="❌ 审查未通过",
        )

    monkeypatch.setattr(handler_mod, "run_pipeline", fake_run_pipeline)
    msg = InboundMessage(channel="web", user_id="u1", text="x", conversation_id="c1")
    out = asyncio.run(handle_message(msg, None, None))
    assert out == "❌ 审查未通过"
