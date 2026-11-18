"""Evaluate the real local Chinese ONNX embedding model on the frozen 50-case suite.

No paid API is called. The dataset remains author-labelled and synthetic; this is a
local model A/B, not a production recall certification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

os.environ.update({
    "LOCAL_MODE": "true",
    "LOCAL_AUTO_TASKS": "false",
    "EMBEDDING_MODEL": "BAAI/bge-small-zh-v1.5",
    "EMBEDDING_DIMENSIONS": "512",
})

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastembed import TextEmbedding

from app.config import settings
from evaluation.offline_regression import evaluate

MODEL = "BAAI/bge-small-zh-v1.5"
CACHE = Path(os.environ.get("FASTEMBED_CACHE_PATH", Path.home() / ".cache" / "fastembed"))


class LocalOnnxEmbeddings:
    def __init__(self, cache_dir: Path):
        self.model = TextEmbedding(
            model_name=MODEL,
            cache_dir=str(cache_dir),
            threads=2,
            providers=["CPUExecutionProvider"],
        )

    @staticmethod
    def _rows(vectors):
        return [[float(value) for value in vector] for vector in vectors]

    def embed_documents(self, texts):
        return self._rows(self.model.embed(texts))

    def embed_query(self, text):
        return self._rows(self.model.query_embed(text))[0]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache-dir", type=Path, default=CACHE)
    parser.add_argument("--output", type=Path, default=ROOT / "evaluation/results/local-semantic-retrieval.json")
    args = parser.parse_args()
    dataset_path = Path(__file__).with_name("regression_cases.json")
    raw = dataset_path.read_bytes()
    dataset = json.loads(raw)
    if len(dataset["cases"]) != 50:
        raise ValueError("The frozen regression suite must contain exactly 50 cases")
    settings().embedding_model = MODEL
    settings().embedding_dimensions = 512
    service = LocalOnnxEmbeddings(args.cache_dir)
    probe = service.embed_query("本地中文模型维度探针")
    if len(probe) != 512:
        raise ValueError(f"Expected 512 dimensions, got {len(probe)}")
    started = time.perf_counter()
    results = {mode: evaluate(dataset, mode, service=service) for mode in ("vector", "hybrid")}
    snapshots = sorted(args.cache_dir.glob("models--Qdrant--bge-small-zh-v1.5/snapshots/*"))
    if len(snapshots) != 1:
        raise RuntimeError(f"Expected one local model snapshot, found {len(snapshots)}")
    snapshot = snapshots[0]
    model_files = {
        path.name: {"bytes": path.stat().st_size, "sha256": sha256(path)}
        for path in sorted(snapshot.iterdir()) if path.is_file()
    }
    summary = {
        mode: {
            key: value for key, value in result.items() if key != "cases"
        }
        for mode, result in results.items()
    }
    report = {
        "contract": "gamecs-local-onnx-retrieval-ab-v1",
        "dataset": dataset["dataset"],
        "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "database": "isolated SQLite in-memory",
            "embedding": MODEL,
            "runtime": "FastEmbed 0.9.1 / ONNX Runtime CPUExecutionProvider; no embedding API",
            "snapshot": snapshot.name,
            "dimensions": len(probe),
            "rag_vector_weight": settings().rag_vector_weight,
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        },
        "implementation_sha256": {
            str(path.relative_to(ROOT)): sha256(path)
            for path in [Path(__file__), ROOT / "evaluation/offline_regression.py", ROOT / "app/agent.py", ROOT / "app/config.py"]
        },
        "model_files": model_files,
        "summary": summary,
        "results": results,
        "limitations": [
            "Fifty author-labelled synthetic cases; no independent annotation, real users or production traffic",
            "The model runs locally through ONNX Runtime; no paid embedding or chat API was called",
            "Vector-only and hybrid modes use the same frozen data and model, with game/active/content-hash filters retained",
            "Retrieval metrics do not measure answer faithfulness, hallucination rate or production Recall",
        ],
    }
    output = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), "environment": report["environment"], "summary": summary}, ensure_ascii=False, indent=2))
    return 0 if all(result["errors"] == 0 for result in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
