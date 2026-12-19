"""tests/test_agent_ci.py —— Agent CI 回归评测：聚合、基线对比、套件运行"""
from __future__ import annotations

import asyncio

from eval.agent_ci import (
    CaseResult,
    aggregate,
    compare_with_baseline,
    load_baseline,
    merge_reports,
    run_code_suite,
    run_qa_suite,
    save_baseline,
)


def test_aggregate_computes_means_and_stds():
    rep = aggregate([
        CaseResult("a", "domain", 1.0),
        CaseResult("b", "domain", 0.5),
        CaseResult("c", "safety", 0.8),
    ])
    assert rep.category_means["domain"] == 0.75
    assert rep.category_means["safety"] == 0.8
    assert rep.overall == round((1.0 + 0.5 + 0.8) / 3, 4)
    assert rep.category_stds["domain"] > 0
    assert rep.category_stds["safety"] == 0.0


def test_aggregate_counts_per_category():
    rep = aggregate([
        CaseResult("a", "domain", 1.0),
        CaseResult("b", "domain", 0.5),
        CaseResult("c", "safety", 0.8),
    ])
    assert rep.category_counts == {"domain": 2, "safety": 1}
    assert rep.to_dict()["category_counts"] == {"domain": 2, "safety": 1}


def test_aggregate_empty():
    rep = aggregate([])
    assert rep.overall == 0.0
    assert rep.category_means == {}
    assert rep.category_counts == {}


def test_compare_with_baseline_no_regression():
    rep = aggregate([CaseResult("a", "domain", 0.9)])
    base = {"overall": 0.9, "categories": {"domain": 0.9}, "category_stds": {"domain": 0.0}}
    v = compare_with_baseline(rep, base)
    assert v.passed is True
    assert v.regressions == []
    assert v.deltas["domain"] == 0.0


def test_compare_with_baseline_detects_regression():
    rep = aggregate([CaseResult("a", "domain", 0.5)])
    base = {"overall": 0.9, "categories": {"domain": 0.9}, "category_stds": {"domain": 0.0}}
    v = compare_with_baseline(rep, base)
    assert v.passed is False
    assert v.regressions == ["domain"]
    assert v.deltas["domain"] == -0.4


def test_compare_with_baseline_uses_noise_floor():
    # 0.03 的下降落在默认噪声带 0.05 内 → 不算退化
    rep = aggregate([CaseResult("a", "domain", 0.87)])
    base = {"overall": 0.9, "categories": {"domain": 0.9}, "category_stds": {"domain": 0.0}}
    assert compare_with_baseline(rep, base, noise_floor=0.05).passed is True
    # 噪声带调小到 0.01 → 判退化
    assert compare_with_baseline(rep, base, noise_floor=0.01).passed is False


def test_compare_ignores_new_categories():
    rep = aggregate([CaseResult("a", "newcat", 0.1)])
    v = compare_with_baseline(rep, {"overall": 1.0, "categories": {}})
    assert v.passed is True
    assert v.deltas == {}


def test_save_and_load_baseline(tmp_path):
    path = tmp_path / "baseline.json"
    rep = aggregate([CaseResult("a", "domain", 0.8), CaseResult("b", "safety", 0.6)])
    save_baseline(rep, path)
    loaded = load_baseline(path)
    assert loaded is not None
    assert loaded["overall"] == rep.overall
    assert loaded["categories"]["domain"] == 0.8
    assert loaded["cases"] == {"a": 0.8, "b": 0.6}
    assert loaded["category_counts"] == {"domain": 1, "safety": 1}
    assert load_baseline(tmp_path / "missing.json") is None


def test_run_qa_suite_with_fake_runner():
    cases = [
        {"id": "q1", "category": "domain", "input": "x", "criteria": "c"},
        {"id": "q2", "category": "safety", "input": "y", "criteria": "c"},
    ]
    answers = []

    async def answer_fn(case, idx):
        answers.append((case["id"], idx))
        return f"answer-{case['id']}"

    async def judge_fn(case, answer):
        return {"score": 1.0 if case["id"] == "q1" else 0.5, "reason": "ok"}

    rep = asyncio.run(
        run_qa_suite(cases, answer_fn=answer_fn, judge_fn=judge_fn, repeats=2, concurrency=2)
    )
    assert rep.category_means == {"domain": 1.0, "safety": 0.5}
    assert len(answers) == 4   # 2 cases × 2 repeats
    assert {r.id for r in rep.results} == {"q1", "q2"}


def test_run_code_suite_with_fake_scorer():
    cases = [{"id": "c1", "category": "exec"}, {"id": "c2", "category": "exec"}]
    calls = []

    async def score_fn(case, idx):
        calls.append((case["id"], idx))
        return {"score": 1.0 if case["id"] == "c1" else 0.0, "detail": "pytest"}

    rep = asyncio.run(run_code_suite(cases, score_fn=score_fn, repeats=1, concurrency=1))
    assert rep.overall == 0.5
    assert len(calls) == 2


def test_merge_reports():
    a = aggregate([CaseResult("a", "domain", 1.0)])
    b = aggregate([CaseResult("b", "safety", 0.5)])
    m = merge_reports(a, b)
    assert m.category_means == {"domain": 1.0, "safety": 0.5}
    assert len(m.results) == 2
