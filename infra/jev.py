"""infra/jev.py —— TypeSafe Jev（System One / Decision Model）客户端

Jev 回答关于 state 的类型化问题（noul / choice / score / box），返回带概率的答案。
接口：POST {base_url}/v1/systemone，Authorization: Bearer <key>。
原则（来自 TypeSafe 官方 skill）：Jev 做判断，代码做决策——这里只负责发问和解析，
阈值与真值表写在 infra/router.py。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from infra.logging import get_logger
from infra.settings import get_settings

logger = get_logger()


class JevError(RuntimeError):
    """Jev 调用或响应解析失败。"""


@dataclass(frozen=True)
class JevAnswer:
    """Jev 对单个问题的回答（按 type 取对应字段）。"""

    type: str
    noul: float | None = None
    choice: str | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    score: float | None = None


def _opt_float(v: Any) -> float | None:
    """把可选数值转成 float；None / 非法值返回 None。"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_answers(data: dict[str, Any]) -> dict[str, JevAnswer]:
    """解析 /v1/systemone 响应里的 answers 字段。"""
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise JevError("Jev 响应缺少 answers")
    out: dict[str, JevAnswer] = {}
    for name, a in answers.items():
        if not isinstance(a, dict):
            raise JevError(f"Jev 答案格式错误：{name}")
        probs_raw = a.get("probabilities") or {}
        probs: dict[str, float] = {}
        if isinstance(probs_raw, dict):
            for k, v in probs_raw.items():
                fv = _opt_float(v)
                if fv is not None:
                    probs[str(k)] = fv
        choice = a.get("choice")
        out[str(name)] = JevAnswer(
            type=str(a.get("type", "")),
            noul=_opt_float(a.get("noul")),
            choice=choice if isinstance(choice, str) else None,
            confidence=_opt_float(a.get("confidence")),
            probabilities=probs,
            score=_opt_float(a.get("score")),
        )
    return out


class JevClient:
    """TypeSafe Jev 的异步 HTTP 客户端。"""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        s = get_settings()
        self.api_key = api_key
        self.base_url = (base_url or s.typesafe_base_url).rstrip("/")
        self.model = model or s.typesafe_model
        self.timeout = timeout or s.typesafe_timeout
        self._transport = transport

    @classmethod
    def from_settings(cls) -> "JevClient | None":
        """有 key 时返回客户端，没有则返回 None（路由自动回退规则）。"""
        s = get_settings()
        key = s.typesafe_api_key.get_secret_value()
        if not key:
            return None
        return cls(key)

    async def ask(self, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, JevAnswer]:
        """一次请求里打包多个问题（共享 state），返回 {问题名: JevAnswer}。"""
        payload = {"model": self.model, "state": state, "questions": questions}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout, transport=self._transport
            ) as client:
                resp = await client.post("/v1/systemone", json=payload, headers=headers)
        except httpx.HTTPError as e:
            raise JevError(f"Jev 请求失败：{e}") from e
        if resp.status_code != 200:
            raise JevError(f"Jev 返回 HTTP {resp.status_code}：{resp.text[:200]}")
        try:
            data = resp.json()
        except ValueError as e:
            raise JevError(f"Jev 响应不是合法 JSON：{e}") from e
        if not isinstance(data, dict):
            raise JevError("Jev 响应格式错误")
        return parse_answers(data)
