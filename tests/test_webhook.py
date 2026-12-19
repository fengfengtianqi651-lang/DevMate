"""tests/test_webhook.py —— 飞书 webhook：token 校验、Redis 幂等、arq 入队、worker 回发"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient

import channels.webhook as webhook_mod
import tasks.worker as worker_mod
from channels.webhook import verify_feishu_token
from gateway.limiter import limiter
from infra.settings import get_settings
from obs.metrics import IDEMPOTENCY_HITS


@pytest.fixture(autouse=True)
def _disable_limiter(monkeypatch):
    """测试不连 Redis：关闭 SlowAPI 限流。"""
    monkeypatch.setattr(limiter, "enabled", False)


class FakeRedis:
    """最小 Redis：只实现 seen_before 用到的 SET NX EX。"""

    def __init__(self) -> None:
        self.keys: set[str] = set()

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True


class FakeArq:
    def __init__(self) -> None:
        self.jobs: list[tuple] = []

    async def enqueue_job(self, func_name: str, payload: dict, _job_id: str | None = None):
        self.jobs.append((func_name, payload, _job_id))
        return SimpleNamespace(job_id=_job_id or "job-1")


class BrokenArq:
    async def enqueue_job(self, *args, **kwargs):
        raise ConnectionError("arq down")


def _app_state(arq=None) -> SimpleNamespace:
    return SimpleNamespace(
        redis=FakeRedis(), arq_redis=arq, checkpointer=object(), store=object(),
    )


def _feishu_event(text: str, event_id: str = "evt-1", token: str = "secret-tok") -> dict:
    return {
        "header": {"event_id": event_id, "event_type": "im.message.receive_v1", "token": token},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_1"}},
            "message": {"chat_id": "oc_1", "content": json.dumps({"text": text})},
        },
    }


def _post_feishu(app: FastAPI, body: dict, background: BackgroundTasks | None = None):
    """直接调路由函数（避免 lifespans / 限流 / Redis 真连接）。"""
    from starlette.requests import Request

    raw = json.dumps(body).encode()
    sent = {"done": False}

    async def receive():
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    scope = {
        "type": "http", "method": "POST", "path": "/webhook/feishu",
        "headers": [(b"content-type", b"application/json")],
        "app": app, "query_string": b"", "server": ("test", 80),
        "client": ("127.0.0.1", 0), "scheme": "http", "http_version": "1.1",
    }
    request = Request(scope, receive)
    return asyncio.run(webhook_mod.feishu_webhook(request, background or BackgroundTasks()))


def _webhook_app(state: SimpleNamespace) -> FastAPI:
    app = FastAPI()
    app.state = state
    return app


def test_verify_feishu_token_cases():
    assert verify_feishu_token({"header": {"token": "abc"}}, "abc") is True
    assert verify_feishu_token({"token": "abc"}, "abc") is True      # 旧版顶层 token
    assert verify_feishu_token({"header": {"token": "bad"}}, "abc") is False
    assert verify_feishu_token({}, "abc") is False
    assert verify_feishu_token({}, "") is True                       # 未配置则放行


def test_verify_feishu_token_non_ascii_does_not_raise():
    """配置里混入非 ASCII 字符时 compare_digest 不能抛 TypeError（回归）。"""
    assert verify_feishu_token({"header": {"token": "密钥-abc"}}, "密钥-abc") is True
    assert verify_feishu_token({"header": {"token": "密钥-abc"}}, "密钥-xyz") is False
    assert verify_feishu_token({"header": {"token": "abc"}}, "密钥-abc") is False


def test_feishu_rejects_bad_token(monkeypatch):
    monkeypatch.setattr(get_settings(), "feishu_verification_token", "secret-tok")
    arq = FakeArq()
    resp = _post_feishu(_webhook_app(_app_state(arq)), _feishu_event("hi", token="wrong"))
    assert resp.status_code == 401
    assert arq.jobs == []


def test_feishu_challenge_returns_challenge(monkeypatch):
    monkeypatch.setattr(get_settings(), "feishu_verification_token", "secret-tok")
    resp = _post_feishu(
        _webhook_app(_app_state(FakeArq())),
        {"type": "url_verification", "challenge": "abc123", "token": "secret-tok"},
    )
    assert resp.status_code == 200
    assert json.loads(resp.body) == {"challenge": "abc123"}


def test_feishu_enqueues_to_arq(monkeypatch):
    monkeypatch.setattr(get_settings(), "feishu_verification_token", "secret-tok")
    arq = FakeArq()
    resp = _post_feishu(_webhook_app(_app_state(arq)), _feishu_event("修一下 bug", event_id="evt-9"))
    assert resp.status_code == 200
    assert len(arq.jobs) == 1
    func, payload, job_id = arq.jobs[0]
    assert func == "process_issue"
    assert job_id == "evt-9"
    assert payload["channel"] == "feishu"
    assert payload["text"] == "修一下 bug"
    assert payload["conversation_id"] == "oc_1"
    assert payload["user_id"] == "ou_1"


def test_feishu_duplicate_event_is_ignored(monkeypatch):
    monkeypatch.setattr(get_settings(), "feishu_verification_token", "secret-tok")
    arq = FakeArq()
    app = _webhook_app(_app_state(arq))
    before = IDEMPOTENCY_HITS._value.get()
    _post_feishu(app, _feishu_event("hi", event_id="evt-dup"))
    _post_feishu(app, _feishu_event("hi", event_id="evt-dup"))
    assert len(arq.jobs) == 1
    assert IDEMPOTENCY_HITS._value.get() == before + 1


def test_feishu_falls_back_to_background_tasks_when_arq_down(monkeypatch):
    monkeypatch.setattr(get_settings(), "feishu_verification_token", "secret-tok")
    bg = BackgroundTasks()
    resp = _post_feishu(_webhook_app(_app_state(BrokenArq())), _feishu_event("hi"), background=bg)
    assert resp.status_code == 200
    assert len(bg.tasks) == 1


def test_worker_sends_feishu_reply(monkeypatch):
    sent: list[tuple] = []

    async def fake_handle(inbound, cp, st, tenant_id="default"):
        return "✅ 审查通过"

    async def fake_send(chat_id: str, reply: str) -> None:
        sent.append((chat_id, reply))

    monkeypatch.setattr(worker_mod, "handle_message", fake_handle)
    monkeypatch.setattr(worker_mod, "_send_feishu_reply", fake_send)
    payload = {
        "channel": "feishu", "user_id": "ou_1", "text": "hi",
        "conversation_id": "oc_1", "enqueued_at": None,
    }
    out = asyncio.run(worker_mod.process_issue({"checkpointer": None, "store": None}, payload))
    assert out["reply"] == "✅ 审查通过"
    assert sent == [("oc_1", "✅ 审查通过")]


def test_worker_does_not_send_for_non_feishu(monkeypatch):
    sent: list[tuple] = []

    async def fake_handle(inbound, cp, st, tenant_id="default"):
        return "ok"

    async def fake_send(chat_id: str, reply: str) -> None:
        sent.append((chat_id, reply))

    monkeypatch.setattr(worker_mod, "handle_message", fake_handle)
    monkeypatch.setattr(worker_mod, "_send_feishu_reply", fake_send)
    payload = {"channel": "web", "user_id": "u", "text": "hi", "conversation_id": "c"}
    asyncio.run(worker_mod.process_issue({"checkpointer": None, "store": None}, payload))
    assert sent == []


def test_webhook_routes_registered():
    from api.app import app

    paths = set(app.openapi()["paths"])
    assert "/webhook/feishu" in paths
    assert "/webhook/generic" in paths
