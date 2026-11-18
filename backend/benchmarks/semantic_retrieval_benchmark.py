"""Evaluate vector vs hybrid retrieval with a real local Chinese ONNX embedding model."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from fastembed import TextEmbedding

from app.config import settings
from evaluation.offline_regression import evaluate

BACKEND = Path(__file__).resolve().parents[1]


class LocalChineseEmbeddings:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.model = TextEmbedding(model_name=model_name, threads=4)

    def _pad(self, vector) -> list[float]:
        values = np.asarray(vector, dtype=np.float32)
        if values.shape != (512,):
            raise ValueError(f"unexpected embedding shape: {values.shape}")
        # Zero padding preserves cosine ranking while fitting the existing bge-m3 vector contract.
        return np.pad(values, (0, 512)).tolist()

    def embed_documents(self, texts):
        return [self._pad(vector) for vector in self.model.embed(texts, batch_size=16)]

    def embed_query(self, text):
        return self._pad(next(iter(self.model.embed([text]))))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=BACKEND / "evaluation/regression_cases.json")
    parser.add_argument("--model", default="BAAI/bge-small-zh-v1.5")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    raw = args.dataset.read_bytes()
    dataset = json.loads(raw)
    embeddings = LocalChineseEmbeddings(args.model)
    probe = embeddings.embed_query("本地中文语义模型探针")
    vector = evaluate(dataset, "vector", service=embeddings)
    hybrid = evaluate(dataset, "hybrid", service=embeddings)
    report = {
        "contract": "gamecs-local-semantic-retrieval-v1",
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "database": "isolated SQLite in-memory",
            "embedding_model": args.model,
            "embedding_provider": "fastembed / onnxruntime CPU",
            "fastembed_version": importlib.metadata.version("fastembed"),
            "native_dimensions": 512,
            "stored_dimensions": len(probe),
            "normalization": "L2-normalized ONNX output; zero padding to the existing 1024-dimensional contract preserves cosine ranking",
            "vector_candidate_k": settings().vector_candidate_k,
            "hybrid_bm25_weight": settings().hybrid_bm25_weight,
        },
        "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "summary": {
            "vector_source_recall_at_5": vector["source_recall_at_5"],
            "hybrid_source_recall_at_5": hybrid["source_recall_at_5"],
            "vector_negative_empty_source": vector["negative_empty_source"],
            "hybrid_negative_empty_source": hybrid["negative_empty_source"],
            "vector_exact_source_set": vector["exact_source_set"],
            "hybrid_exact_source_set": hybrid["exact_source_set"],
            "errors": {"vector": vector["errors"], "hybrid": hybrid["errors"]},
        },
        "results": {"vector": vector, "hybrid": hybrid},
        "limitations": [
            "Fifty author-labelled synthetic functional cases; not an independent production retrieval benchmark",
            "The local bge-small-zh-v1.5 model is not the configured production bge-m3 model and uses no paid API",
            "Zero padding preserves cosine similarity but the benchmark does not certify Milvus or bge-m3 deployment behavior",
            "Retrieval metrics do not measure answer faithfulness or hallucination",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if vector["errors"] == hybrid["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
