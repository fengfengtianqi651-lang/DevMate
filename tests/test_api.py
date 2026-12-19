"""tests/test_api.py —— 网关安全与接口：/issues 鉴权、CORS 白名单、/chat/stream SSE"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.routes.chat as chat_mod
import api.routes.issues as issues_mod
from agent.pipeline import PipelineResult
from gateway.limiter import bucket_for, limiter
from infra.settings import get_settings
from subagents.schemas import ReviewResult


@pytest.fixture(autouse=True)
def _disable_limiter(monkeypatch):
    """测试不连 Redis：关闭 SlowAPI 限流。"""
    monkeypatch.setattr(limiter, "enabled", False)


def _fake_pipeline_result(thread_id, **kwargs) -> PipelineResult:
    return PipelineResult(
        thread_id=thread_id, status="approved", tier="standard", source="rules",
        reason="r", attempts=1,
        review=ReviewResult(approved=True, summary="ok"),
        reply="✅ 完成",
    )


def _issues_app() -> FastAPI:
    app = FastAPI()
    app.include_router(issues_mod.router)
    app.state.checkpointer = object()
    app.state.store = object()
    return app


# ---------- /issues 鉴权 ----------

def test_issues_requires_api_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "api_keys", {"k1": "t1"})
    app = _issues_app()
    client = TestClient(app)
    resp = client.post("/issues", json={"issue": "改个 bug"})
    assert resp.status_code == 401


def test_issues_rejects_wrong_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "api_keys", {"k1": "t1"})
    client = TestClient(_issues_app())
    resp = client.post("/issues", json={"issue": "x"}, headers={"X-API-Key": "wrong"})
    assert resp.status_code == 401


def test_issues_accepts_valid_key_and_passes_tenant(monkeypatch):
    monkeypatch.setattr(get_settings(), "api_keys", {"k1": "t1"})
    captured: dict = {}

    async def fake_handle(inbound, cp, st, tenant_id="default", thread_id=None):
        captured["tenant_id"] = tenant_id
        captured["thread_id"] = thread_id
        captured["text"] = inbound.text
        return _fake_pipeline_result(thread_id)

    monkeypatch.setattr(issues_mod, "handle_message_result", fake_handle)
    client = TestClient(_issues_app())
    resp = client.post("/issues", json={"issue": "改个 bug", "thread_id": "abc"},
                       headers={"X-API-Key": "k1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["thread_id"] == "abc"
    assert data["approved"] is True
    assert captured == {"tenant_id": "t1", "thread_id": "abc", "text": "改个 bug"}


def test_issues_secure_alias_requires_key_and_returns_tenant(monkeypatch):
    monkeypatch.setattr(get_settings(), "api_keys", {"k1": "t1"})

    async def fake_handle(inbound, cp, st, tenant_id="default", thread_id=None):
        return _fake_pipeline_result(thread_id)

    monkeypatch.setattr(issues_mod, "handle_message_result", fake_handle)
    client = TestClient(_issues_app())
    assert client.post("/issues/secure", json={"issue": "x"}).status_code == 401
    resp = client.post("/issues/secure", json={"issue": "x"}, headers={"X-API-Key": "k1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["tenant"] == "t1"
    assert body["status"] == "approved"


# ---------- CORS ----------

def test_cors_origins_not_wildcard():
    origins = get_settings().cors_origin_list
    assert origins, "cors_origins 默认不应为空"
    assert "*" not in origins


def test_cors_origin_list_parses_comma_separated(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "cors_origins", "http://a.test, http://b.test ,")
    assert s.cors_origin_list == ["http://a.test", "http://b.test"]


def test_app_cors_allows_whitelisted_origin_only():
    from api.app import app

    client = TestClient(app)
    allowed = get_settings().cors_origin_list[0]
    ok = client.options("/healthz", headers={
        "Origin": allowed, "Access-Control-Request-Method": "POST",
    })
    assert ok.headers.get("access-control-allow-origin") == allowed
    bad = client.options("/healthz", headers={
        "Origin": "http://evil.example", "Access-Control-Request-Method": "POST",
    })
    assert bad.headers.get("access-control-allow-origin") is None


def test_app_routes_registered():
    from api.app import app

    paths = set(app.openapi()["paths"])
    assert "/chat/stream" in paths
    assert "/issues" in paths
    assert "/webhook/feishu" in paths


# ---------- 限流分桶 ----------

def test_bucket_for_tenant_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "api_keys", {"k1": "t1"})
    req = SimpleNamespace(headers={"X-API-Key": "k1"}, client=SimpleNamespace(host="1.2.3.4"))
    assert bucket_for(req) == "tenant:t1"


def test_bucket_for_falls_back_to_ip():
    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="1.2.3.4"))
    assert bucket_for(req) == "1.2.3.4"


# ---------- /chat/stream SSE ----------

def _chat_app() -> FastAPI:
    app = FastAPI()
    app.include_router(chat_mod.router)
    app.state.checkpointer = object()
    app.state.store = object()
    return app


def test_chat_stream_emits_sse_chunks_and_done(monkeypatch):
    async def fake_handle(inbound, cp, st, tenant_id="default", thread_id=None):
        assert inbound.text == "你好"
        return PipelineResult(
            thread_id="t", status="approved", tier="cheap", source="rules",
            reason="r", attempts=1, reply="你好，我是 DevMate。",
        )

    monkeypatch.setattr(chat_mod, "handle_message_result", fake_handle)
    client = TestClient(_chat_app())
    resp = client.post("/chat/stream", json={"text": "你好", "source": "web", "conversation_id": "c1"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    body = resp.text
    assert "data: [DONE]" in body
    # 还原各帧文本
    import json as _json
    pieces = [
        _json.loads(line[len("data: "):])["text"]
        for line in body.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert "".join(pieces) == "你好，我是 DevMate。"


def test_chat_stream_empty_text(monkeypatch):
    client = TestClient(_chat_app())
    resp = client.post("/chat/stream", json={"text": "   "})
    assert resp.status_code == 200
    assert "data: [DONE]" in resp.text


def test_devmate_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Web、OpenAPI 和缺少前端文件时的服务信息使用同一项目名。"""
    import api.app as service

    client = TestClient(service.app)
    assert client.get("/openapi.json").json()["info"]["title"] == "DevMate API"
    assert "<title>DevMate</title>" in client.get("/").text
    monkeypatch.setattr(service, "WEB_INDEX", tmp_path / "missing.html")
    assert client.get("/").json() == {"name": "DevMate API", "docs": "/docs"}
