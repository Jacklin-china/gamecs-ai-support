"""Real HTTP concurrency and route-level cache benchmarks on an isolated SQLite database."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parents[1]


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * percentile))], 3)


async def _post_many(client: httpx.AsyncClient, url: str, headers: dict, payload: dict | None, count: int):
    async def one():
        started = time.perf_counter()
        try:
            response = await client.post(url, headers=headers, json=payload)
            return {
                "status": response.status_code,
                "milliseconds": (time.perf_counter() - started) * 1000,
                "json": response.json() if response.content else None,
            }
        except Exception as exc:
            return {
                "status": "client_error",
                "milliseconds": (time.perf_counter() - started) * 1000,
                "error": type(exc).__name__,
            }

    return list(await asyncio.gather(*(one() for _ in range(count))))


def _status_counts(rows) -> dict[str, int]:
    return dict(sorted(Counter(str(row["status"]) for row in rows).items()))


def _latency(rows) -> dict:
    values = [row["milliseconds"] for row in rows]
    return {
        "p50_ms": _percentile(values, .50),
        "p95_ms": _percentile(values, .95),
        "p99_ms": _percentile(values, .99),
        "max_ms": round(max(values), 3),
    }


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(port: int, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 60
    with httpx.Client(timeout=1) as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"uvicorn exited with code {process.returncode}")
            try:
                if client.get(f"http://127.0.0.1:{port}/health").status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(.1)
    raise TimeoutError("uvicorn did not become ready within 60 seconds")


def _login(base_url: str) -> dict:
    with httpx.Client(timeout=30) as client:
        response = client.post(
            base_url + "/api/v1/auth/login",
            json={"username": "staff", "password": "password"},
        )
        response.raise_for_status()
        return {"Authorization": "Bearer " + response.json()["access_token"]}


def _cache_benchmark(app, engine, factory, headers, count: int) -> dict:
    from fastapi.testclient import TestClient
    from sqlalchemy import event
    from app import cache

    queries = {"categories": 0}

    def count_categories(_conn, _cursor, statement, _parameters, _context, _many):
        if re.search(r"\bFROM\s+categories\b", statement, re.IGNORECASE) and statement.lstrip().upper().startswith("SELECT"):
            queries["categories"] += 1

    event.listen(engine, "before_cursor_execute", count_categories)
    original_get = cache.get_json
    original_set = cache.set_json
    try:
        with TestClient(app) as client:
            def run_phase(bypass: bool):
                if bypass:
                    cache.get_json = lambda *_args: None
                    cache.set_json = lambda *_args: None
                else:
                    cache.get_json = original_get
                    cache.set_json = original_set
                    cache.reset_for_tests()
                queries["categories"] = 0
                rows = []
                for _ in range(count):
                    started = time.perf_counter()
                    response = client.get("/api/v1/categories", headers=headers)
                    rows.append({
                        "status": response.status_code,
                        "milliseconds": (time.perf_counter() - started) * 1000,
                    })
                return {
                    "requests": count,
                    "status_counts": _status_counts(rows),
                    "category_select_queries": queries["categories"],
                    "latency": _latency(rows),
                    "cache": cache.snapshot() if not bypass else None,
                }

            baseline = run_phase(True)
            cached = run_phase(False)
    finally:
        cache.get_json = original_get
        cache.set_json = original_set
        event.remove(engine, "before_cursor_execute", count_categories)
        cache.reset_for_tests()
    reduction = round(100 * (1 - cached["category_select_queries"] / baseline["category_select_queries"]), 2)
    return {
        "baseline_without_cache": baseline,
        "local_ttl_cache": cached,
        "category_query_reduction_percent": reduction,
        "passed": (
            all(row["status_counts"] == {"200": count} for row in (baseline, cached))
            and baseline["category_select_queries"] == count
            and cached["category_select_queries"] == 1
            and cached["cache"]["hits"] == count - 1
            and cached["cache"]["misses"] == 1
        ),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, default=500)
    parser.add_argument("--duplicate-messages", type=int, default=200)
    parser.add_argument("--cache-requests", type=int, default=1000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if min(args.concurrency, args.duplicate_messages, args.cache_requests) <= 0:
        parser.error("all benchmark sizes must be positive")

    with tempfile.TemporaryDirectory(prefix="gamecs-api-reliability-") as directory:
        root = Path(directory)
        database = root / "api.db"
        server_log = root / "uvicorn.log"
        os.environ.update({
            "DATABASE_URL": f"sqlite:///{database}",
            "DATABASE_POOL_SIZE": "40",
            "DATABASE_MAX_OVERFLOW": "0",
            "DATABASE_POOL_TIMEOUT_SECONDS": "30",
            "SQLITE_BUSY_TIMEOUT_SECONDS": "30",
            "JWT_SECRET": "benchmark-secret-at-least-32-characters-long",
            "LOCAL_MODE": "true",
            "LOCAL_AUTO_TASKS": "false",
            "RATE_LIMIT_ENABLED": "false",
            "CACHE_TTL_SECONDS": "60",
        })
        sys.path.insert(0, str(BACKEND))
        from app.auth import hash_password
        from app.db import Base, SessionLocal, engine
        from app.main import app
        from app.models import AuditEvent, Category, Ticket, TicketEvent, TicketMessage, User

        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        with SessionLocal() as db:
            db.add_all([
                Category(id=1, parent_id=0, name="Benchmark Game", level=1),
                Category(id=2, parent_id=1, name="Version", level=2),
                Category(id=3, parent_id=2, name="Issue", level=3),
                User(id=1, username="staff", display_name="Staff", password_hash=hash_password("password"), role="staff"),
                User(id=2, username="player", display_name="Player", password_hash="not-used", role="player"),
                Ticket(id=1, ticket_no="BENCHMARK-0001", player_id=2, game_id=1, version_id=2, category_id=3, title="Concurrent claim", content="isolated benchmark"),
            ])
            db.commit()

        port = _free_port()
        base_url = f"http://127.0.0.1:{port}"
        with server_log.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1", "--port", str(port), "--no-access-log",
                ],
                cwd=BACKEND,
                env=os.environ.copy(),
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        try:
            _wait_ready(port, process)
            headers = _login(base_url)

            async def http_phases():
                limits = httpx.Limits(
                    max_connections=args.concurrency,
                    max_keepalive_connections=args.concurrency,
                )
                async with httpx.AsyncClient(timeout=180, limits=limits) as client:
                    assign_rows = await _post_many(
                        client, base_url + "/api/v1/tickets/1/assign", headers, None, args.concurrency
                    )
                    message_rows = await _post_many(
                        client,
                        base_url + "/api/v1/tickets/1/messages",
                        headers,
                        {"content": "same logical request", "request_id": "benchmark-duplicate-001"},
                        args.duplicate_messages,
                    )
                return assign_rows, message_rows

            assign_rows, message_rows = asyncio.run(http_phases())
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

        with SessionLocal() as db:
            ticket = db.get(Ticket, 1)
            assign_events = db.query(TicketEvent).filter_by(ticket_id=1, to_status="ASSIGNED").count()
            assign_audits = db.query(AuditEvent).filter_by(action="ticket.assign", target_id=1).count()
            messages = db.query(TicketMessage).filter_by(ticket_id=1, request_id="benchmark-duplicate-001").all()

        successful_assigns = [row for row in assign_rows if row["status"] == 200]
        assign = {
            "in_flight_http_requests": args.concurrency,
            "status_counts": _status_counts(assign_rows),
            "latency": _latency(assign_rows),
            "successful_assignments": len(successful_assigns),
            "expected_conflicts": sum(row["status"] == 409 for row in assign_rows),
            "final_ticket": {"status": ticket.status, "handler_id": ticket.handler_id},
            "assignment_events": assign_events,
            "assignment_audit_events": assign_audits,
            "passed": (
                len(assign_rows) == args.concurrency
                and len(successful_assigns) == 1
                and sum(row["status"] == 409 for row in assign_rows) == args.concurrency - 1
                and ticket.status == "ASSIGNED"
                and ticket.handler_id == 1
                and assign_events == 1
                and assign_audits == 1
            ),
        }
        returned_message_ids = {
            row["json"].get("id") for row in message_rows
            if row["status"] == 201 and isinstance(row.get("json"), dict)
        }
        idempotency = {
            "concurrent_same_request_id_messages": args.duplicate_messages,
            "status_counts": _status_counts(message_rows),
            "latency": _latency(message_rows),
            "unique_returned_message_ids": len(returned_message_ids),
            "persisted_message_rows": len(messages),
            "passed": (
                len(message_rows) == args.duplicate_messages
                and all(row["status"] == 201 for row in message_rows)
                and len(returned_message_ids) == 1
                and len(messages) == 1
            ),
        }
        cache_report = _cache_benchmark(app, engine, SessionLocal, headers, args.cache_requests)
        report = {
            "contract": "gamecs-api-reliability-v1",
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "environment": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "server": "one uvicorn process; real loopback HTTP; sync FastAPI worker pool",
                "database": "isolated file-backed SQLite WAL; no MySQL or Redis service",
                "database_pool_size": int(os.environ["DATABASE_POOL_SIZE"]),
                "database_max_overflow": int(os.environ["DATABASE_MAX_OVERFLOW"]),
                "sqlite_busy_timeout_seconds": float(os.environ["SQLITE_BUSY_TIMEOUT_SECONDS"]),
                "cache": "process-local TTL cache for the cache phase",
            },
            "implementation_sha256": {
                "backend/app/routers/tickets.py": hashlib.sha256((BACKEND / "app/routers/tickets.py").read_bytes()).hexdigest(),
                "backend/app/auth.py": hashlib.sha256((BACKEND / "app/auth.py").read_bytes()).hexdigest(),
                "backend/app/main.py": hashlib.sha256((BACKEND / "app/main.py").read_bytes()).hexdigest(),
                "backend/app/cache.py": hashlib.sha256((BACKEND / "app/cache.py").read_bytes()).hexdigest(),
                "backend/benchmarks/api_reliability_benchmark.py": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            },
            "summary": {
                "concurrent_assignment_passed": assign["passed"],
                "duplicate_message_idempotency_passed": idempotency["passed"],
                "cache_benchmark_passed": cache_report["passed"],
                "passed": assign["passed"] and idempotency["passed"] and cache_report["passed"],
            },
            "concurrent_assignment": assign,
            "duplicate_message_idempotency": idempotency,
            "cache": cache_report,
            "uvicorn_log_tail": server_log.read_text(encoding="utf-8", errors="replace")[-8000:],
            "limitations": [
                "Five hundred requests are launched concurrently; one uvicorn process schedules its own bounded sync worker pool",
                "Expected assignment conflicts are correctness outcomes, not five hundred successful business operations or production load certification",
                "SQLite WAL does not represent MySQL throughput or multi-instance Redis behavior",
                "The repeated category-catalog workload has one hot key; its hit rate is not a production traffic estimate",
            ],
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "summary": report["summary"],
        "assignment": assign,
        "idempotency": idempotency,
        "cache": cache_report,
    }, ensure_ascii=False, indent=2))
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
