"""Reproducible synthetic deep-pagination benchmark; never targets business data."""
import argparse
import json
import math
import platform
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.db import Base
from app.models import Category, Knowledge, Ticket, User
from app.pagination import encode_cursor, ticket_cursor_page


def percentile(values, ratio):
    ordered = sorted(values)
    return round(ordered[math.ceil(len(ordered) * ratio) - 1], 3)


def summarize(values):
    return {
        "p50_ms": percentile(values, .50),
        "p95_ms": percentile(values, .95),
        "p99_ms": percentile(values, .99),
        "mean_ms": round(statistics.mean(values), 3),
        "max_ms": round(max(values), 3),
    }


def validate_target(url):
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        return parsed
    if parsed.host not in {"127.0.0.1", "localhost"} or not (parsed.database or "").startswith("gamecs_benchmark_"):
        raise ValueError("Non-SQLite benchmarks require a local database named gamecs_benchmark_*")
    return parsed


def seed(engine, ticket_count, knowledge_count):
    with Session(engine) as db:
        tickets = db.scalar(select(func.count(Ticket.id)))
        knowledge = db.scalar(select(func.count(Knowledge.id)))
        if tickets and db.scalar(select(func.count(Ticket.id)).where(Ticket.ticket_no.like("BM-%"))) != tickets:
            raise ValueError("Refusing to write: tickets table contains non-benchmark rows")
        if tickets not in {0, ticket_count} or knowledge not in {0, knowledge_count}:
            raise ValueError("Benchmark database counts do not match requested sizes; use a fresh benchmark database")
        if tickets == ticket_count and knowledge == knowledge_count:
            return
        if not db.get(User, 1):
            db.add(User(id=1, username="benchmark_user", display_name="Benchmark", password_hash="unused", role="player"))
        for row in (
            Category(id=1, parent_id=0, name="Benchmark game", level=1),
            Category(id=2, parent_id=1, name="Benchmark version", level=2),
            Category(id=3, parent_id=2, name="Benchmark issue", level=3),
        ):
            if not db.get(Category, row.id):
                db.add(row)
        db.commit()
        if tickets == 0:
            start = datetime(2025, 1, 1)
            batch_size = 5000
            for start_index in range(0, ticket_count, batch_size):
                rows = []
                for index in range(start_index, min(start_index + batch_size, ticket_count)):
                    created = start + timedelta(seconds=index)
                    rows.append({
                        "ticket_no": f"BM-{index + 1:09d}", "player_id": 1, "game_id": 1,
                        "category_id": 3, "title": f"Synthetic ticket {index + 1}",
                        "content": "Synthetic benchmark data; not a user ticket", "status": "PENDING",
                        "created_at": created, "updated_at": created,
                    })
                db.bulk_insert_mappings(Ticket, rows)
                db.commit()
        if knowledge == 0:
            batch_size = 1000
            for start_index in range(0, knowledge_count, batch_size):
                db.bulk_insert_mappings(Knowledge, [{
                    "game_id": 1 + index % 6, "title": f"Synthetic knowledge {index + 1}",
                    "content": f"Versioned synthetic answer document {index + 1}", "active": True,
                    "version": f"v{1 + index % 4}", "created_at": datetime(2025, 1, 1),
                } for index in range(start_index, min(start_index + batch_size, knowledge_count))])
                db.commit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", default="sqlite:///benchmarks/pagination-benchmark.db")
    parser.add_argument("--tickets", type=int, default=150000)
    parser.add_argument("--knowledge", type=int, default=4200)
    parser.add_argument("--offset", type=int, default=120000)
    parser.add_argument("--page-size", type=int, default=50)
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if min(args.tickets, args.knowledge, args.page_size, args.repeats) <= 0 or not 0 <= args.offset < args.tickets:
        parser.error("Require positive sizes/repeats and 0 <= offset < tickets")
    parsed = validate_target(args.database_url)
    if parsed.get_backend_name() == "sqlite" and parsed.database:
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(args.database_url, pool_pre_ping=True)
    try:
        Base.metadata.create_all(engine)
        seed(engine, args.tickets, args.knowledge)
        with Session(engine) as db:
            boundary = db.execute(
                select(Ticket.created_at, Ticket.id)
                .order_by(Ticket.created_at.desc(), Ticket.id.desc())
                .offset(max(0, args.offset - 1)).limit(1)
            ).one()
            cursor = encode_cursor(boundary.created_at, boundary.id) if args.offset else None
            indexes = sorted(index["name"] for index in inspect(db.get_bind()).get_indexes("tickets"))

            def offset_page():
                rows = db.scalars(
                    select(Ticket).order_by(Ticket.created_at.desc(), Ticket.id.desc())
                    .offset(args.offset).limit(args.page_size)
                ).all()
                return [{c.name: getattr(row, c.name) for c in Ticket.__table__.columns} for row in rows]

            def cursor_page():
                return ticket_cursor_page(db, select(Ticket), limit=args.page_size, cursor=cursor)["items"]

            assert [row["id"] for row in offset_page()] == [row["id"] for row in cursor_page()]
            for _ in range(3):
                offset_page()
                cursor_page()
            measurements = {"offset": [], "cursor": []}
            for _ in range(args.repeats):
                for name, operation in (("offset", offset_page), ("cursor", cursor_page)):
                    started = time.perf_counter()
                    rows = operation()
                    measurements[name].append(round((time.perf_counter() - started) * 1000, 3))
                    assert len(rows) == min(args.page_size, args.tickets - args.offset)
        report = {
            "benchmark": "ticket-deep-pagination-v1",
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "environment": {
                "python": platform.python_version(), "platform": platform.platform(),
                "database_backend": parsed.get_backend_name(), "mode": "single process, synthetic data",
            },
            "dataset": {"tickets": args.tickets, "knowledge": args.knowledge},
            "query": {"offset": args.offset, "page_size": args.page_size, "repeats": args.repeats, "order": "created_at DESC, id DESC"},
            "indexes": indexes,
            "results": {name: summarize(values) for name, values in measurements.items()},
            "limitations": [
                "Synthetic local benchmark; not production traffic or a 500-concurrency load test",
                "Latency includes SQLAlchemy row mapping; no network, authentication or total count query",
                "Results apply only to this database backend, data distribution and execution environment",
            ],
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report["results"], ensure_ascii=False, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
