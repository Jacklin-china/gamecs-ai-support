import json
from pathlib import Path

from app import agent


def test_regression_suite_is_frozen_at_fifty_stratified_cases():
    dataset = json.loads((Path(__file__).resolve().parents[1] / "evaluation" / "regression_cases.json").read_text(encoding="utf-8"))
    assert len(dataset["cases"]) == 50
    assert sum(case["kind"] == "answer" for case in dataset["cases"]) == 30
    assert sum(case["kind"] != "answer" for case in dataset["cases"]) == 20
    assert len({case["id"] for case in dataset["cases"]}) == 50


def test_bm25_reranks_keyword_relevant_document():
    candidates = [
        (0.2, {"id": 1, "title": "登录问题", "content": "检查密码和网络"}),
        (0.2, {"id": 2, "title": "充值到账", "content": "保留订单号并等待十分钟"}),
    ]
    ranked = agent.rank_sources("充值订单号", candidates)
    assert ranked[0]["id"] == 2


def test_bm25_empty_documents_are_safe():
    assert agent.bm25_scores("anything", []) == []
    assert agent.bm25_scores("", ["文档"]) == [0.0]
