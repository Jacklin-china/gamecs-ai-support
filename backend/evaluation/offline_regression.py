"""Deterministic 50-case retrieval regression with no paid or network services."""
import argparse
import hashlib
import json
import math
import os
import platform
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

os.environ["LOCAL_MODE"] = "true"
os.environ["LOCAL_AUTO_TASKS"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import agent
from app.config import settings
from app.db import Base
from app.models import Category, Knowledge, KnowledgeVector


class HashEmbeddings:
    """Stable lexical hashing for functional tests, explicitly not a quality model."""

    def _embed(self, text):
        vector = [0.0] * 1024
        for token, count in Counter(agent.lexical_tokens(text)).items():
            digest = hashlib.sha256(token.encode()).digest()
            index = int.from_bytes(digest[:4], "big") % len(vector)
            sign = 1.0 if digest[4] % 2 else -1.0
            vector[index] += sign * (1 + math.log(count))
        return vector

    def embed_documents(self, texts):
        return [self._embed(text) for text in texts]

    def embed_query(self, text):
        return self._embed(text)


def ratio(passed, total):
    return {"passed": passed, "total": total, "percent": round(100 * passed / total, 1) if total else None}


def evaluate(dataset, mode, service=None):
    service = service or HashEmbeddings()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    records = []
    settings().rag_hybrid_enabled = mode == "hybrid"
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add_all([Category(id=game["id"], parent_id=0, name=game["name"], level=1) for game in dataset["games"]])
            entries = dataset["knowledge"]
            items = [Knowledge(**{key: value for key, value in entry.items() if key != "stale_index"}) for entry in entries]
            db.add_all(items)
            db.flush()
            active = [(entry, item) for entry, item in zip(entries, items) if item.active]
            vectors = service.embed_documents([item.content for _, item in active])
            for (entry, item), vector in zip(active, vectors):
                db.add(KnowledgeVector(
                    knowledge_id=item.id, model=settings().embedding_model,
                    content_hash="deliberately-stale" if entry.get("stale_index") else agent.document_hash(item),
                    embedding=vector,
                ))
            db.commit()
            original_embeddings = agent.embeddings
            agent.embeddings = lambda: service
            try:
                for case in dataset["cases"]:
                    started = time.perf_counter()
                    try:
                        sources = agent.retrieve(db, case["game_id"], case["question"])
                        ids = [source["id"] for source in sources]
                        records.append({
                            **case, "retrieved_ids": ids,
                            "expected_found": set(case["expected_ids"]).issubset(ids) if case["expected_ids"] else None,
                            "exact_match": set(ids) == set(case["expected_ids"]),
                            "milliseconds": round((time.perf_counter() - started) * 1000, 3),
                        })
                    except Exception as exc:
                        db.rollback()
                        records.append({**case, "error": type(exc).__name__, "milliseconds": round((time.perf_counter() - started) * 1000, 3)})
            finally:
                agent.embeddings = original_embeddings
    finally:
        engine.dispose()
    positive = [row for row in records if row["kind"] == "answer"]
    negative = [row for row in records if row["kind"] != "answer"]
    kinds = {}
    for kind in sorted({row["kind"] for row in records}):
        rows = [row for row in records if row["kind"] == kind]
        if kind == "answer":
            kinds[kind] = ratio(sum(row.get("expected_found") is True for row in rows), len(rows))
        else:
            kinds[kind] = ratio(sum(row.get("retrieved_ids") == [] for row in rows), len(rows))
    return {
        "source_recall_at_5": ratio(sum(row.get("expected_found") is True for row in positive), len(positive)),
        "query_success_at_5": ratio(sum(row.get("expected_found") is True for row in positive), len(positive)),
        "negative_empty_source": ratio(sum(row.get("retrieved_ids") == [] for row in negative), len(negative)),
        "exact_source_set": ratio(sum(row.get("exact_match") is True for row in records), len(records)),
        "errors": sum("error" in row for row in records),
        "by_kind": kinds,
        "cases": records,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("regression_cases.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raw = args.dataset.read_bytes()
    dataset = json.loads(raw)
    if len(dataset["cases"]) != 50:
        raise ValueError("The frozen regression suite must contain exactly 50 cases")
    results = {mode: evaluate(dataset, mode) for mode in ("vector", "hybrid")}
    report = {
        "dataset": dataset["dataset"],
        "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {"python": platform.python_version(), "platform": platform.platform(), "database": "isolated SQLite in-memory", "embedding": "deterministic lexical hashing; no network"},
        "limitations": [
            "Functional regression only; hash embeddings are not a semantic model and cannot support production model-quality claims",
            "Fifty author-labelled synthetic cases; no independent annotation, real users or production traffic",
            "No answer faithfulness or hallucination score is inferred from retrieval results",
        ],
        "results": results,
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({mode: {key: value for key, value in result.items() if key != "cases"} for mode, result in results.items()}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
