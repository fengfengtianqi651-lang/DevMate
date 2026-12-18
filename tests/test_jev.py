"""tests/test_jev.py —— Jev 客户端解析与 HTTP 行为测试（httpx.MockTransport）"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from infra.jev import JevAnswer, JevClient, JevError, parse_answers


def test_parse_answers_noul_score_choice():
    data = {
        "model": "jev-latest",
        "answers": {
            "risky": {"type": "noul", "noul": 0.92},
            "complexity": {
                "type": "score", "score": 1.7, "confidence": 0.8,
                "legend": {"0": "a", "1": "b", "2": "c"},
                "probabilities": {"0": 0.1, "1": 0.1, "2": 0.8},
            },
            "tone": {
                "type": "choice", "choice": "calm", "confidence": 0.9,
                "probabilities": {"angry": 0.1, "calm": 0.9},
            },
        },
    }
    ans = parse_answers(data)
    assert ans["risky"] == JevAnswer(type="noul", noul=0.92)
    assert ans["complexity"].score == 1.7
    assert ans["complexity"].probabilities["2"] == 0.8
    assert ans["tone"].choice == "calm"
    assert ans["tone"].confidence == 0.9


def test_parse_answers_missing_raises():
    with pytest.raises(JevError):
        parse_answers({})
    with pytest.raises(JevError):
        parse_answers({"answers": {"x": "not-a-dict"}})


def _make_client(handler):
    transport = httpx.MockTransport(handler)
    return JevClient(
        "test-key", base_url="https://api.typesafe.ai", model="jev-latest",
        timeout=5, transport=transport,
    )


def test_client_ask_sends_bearer_and_parses():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "jev-latest",
                "answers": {"risky": {"type": "noul", "noul": 0.8}},
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        )

    client = _make_client(handler)
    ans = asyncio.run(
        client.ask({"issue": "改并发锁"}, {"risky": {"type": "noul", "instructions": "?"}})
    )
    assert captured["url"].endswith("/v1/systemone")
    assert captured["auth"] == "Bearer test-key"
    assert captured["body"]["model"] == "jev-latest"
    assert captured["body"]["state"] == {"issue": "改并发锁"}
    assert ans["risky"].noul == 0.8


def test_client_ask_non_200_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    client = _make_client(handler)
    with pytest.raises(JevError):
        asyncio.run(client.ask("x", {"q": {"type": "noul"}}))


def test_client_ask_network_error_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    client = _make_client(handler)
    with pytest.raises(JevError):
        asyncio.run(client.ask("x", {"q": {"type": "noul"}}))
