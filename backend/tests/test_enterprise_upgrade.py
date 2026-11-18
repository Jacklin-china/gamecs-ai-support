import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET"] = "test-secret-at-least-32-characters-long"

from datetime import datetime

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import cache, rate_limit
from app.auth import hash_password
from app.config import settings
from app.db import Base, get_db
from app.main import app
from app.models import Category, Ticket, User
from app.request_logging import RequestLoggingMiddleware


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add_all([
            Category(id=1, parent_id=0, name="Game", level=1),
            Category(id=2, parent_id=1, name="Version", level=2),
            Category(id=3, parent_id=2, name="Issue", level=3),
            User(username="staff", display_name="Staff", password_hash=hash_password("password"), role="staff"),
            User(username="admin", display_name="Admin", password_hash=hash_password("password"), role="admin"),
        ])
        db.commit()

    def override():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = override
    with TestClient(app) as client:
        yield client, factory
    app.dependency_overrides.clear()
    cache.reset_for_tests()
    rate_limit._windows.clear()
    engine.dispose()


def login(client, username, password="password"):
    response = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def test_cursor_pagination_is_stable_with_identical_timestamps(env):
    client, factory = env
    assert client.post("/api/v1/auth/register", json={"username": "player", "password": "password"}).status_code == 201
    headers = login(client, "player")
    payload = {"game_id": 1, "version_id": 2, "category_id": 3, "content": "synthetic"}
    for index in range(12):
        response = client.post("/api/v1/tickets", headers=headers, json={**payload, "title": f"Ticket {index}"})
        assert response.status_code == 201
    with factory() as db:
        db.execute(update(Ticket).values(created_at=datetime(2026, 1, 1, 12, 0, 0)))
        db.commit()

    pages = []
    cursor = None
    for _ in range(3):
        params = {"limit": 5}
        if cursor:
            params["cursor"] = cursor
        response = client.get("/api/v1/tickets/cursor", headers=headers, params=params)
        assert response.status_code == 200, response.text
        pages.append(response.json())
        cursor = response.json()["next_cursor"]
    ids = [item["id"] for page in pages for item in page["items"]]
    assert [page["has_more"] for page in pages] == [True, True, False]
    assert len(ids) == len(set(ids)) == 12
    assert ids == sorted(ids, reverse=True)
    assert pages[-1]["next_cursor"] is None
    assert "total" not in pages[0]
    assert client.get("/api/v1/tickets/cursor", headers=headers, params={"cursor": "not-a-cursor"}).status_code == 400
    assert len(client.get("/api/v1/tickets", headers=headers).json()) == 12

    assert client.post("/api/v1/auth/register", json={"username": "other", "password": "password"}).status_code == 201
    other = login(client, "other")
    assert client.get("/api/v1/tickets/cursor", headers=other).json()["items"] == []


def test_cursor_migration_indexes_are_declared():
    indexes = {tuple(index.columns.keys()) for index in Ticket.__table__.indexes}
    assert ("created_at", "id") in indexes
    assert ("status", "created_at", "id") in indexes


def test_local_token_bucket_refills_and_isolates_identities(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(settings(), "local_mode", True)
    monkeypatch.setattr(rate_limit, "monotonic", lambda: clock[0])
    rate_limit._windows.clear()
    for _ in range(2):
        rate_limit.check_limit("login", "one", 2)
    with pytest.raises(HTTPException) as exc:
        rate_limit.check_limit("login", "one", 2)
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "30"
    clock[0] += 29
    with pytest.raises(HTTPException):
        rate_limit.check_limit("login", "one", 2)
    clock[0] += 1
    rate_limit.check_limit("login", "one", 2)
    with pytest.raises(HTTPException):
        rate_limit.check_limit("login", "one", 2)
    rate_limit.check_limit("login", "two", 2)
    rate_limit.check_limit("agent", "one", 2)


def test_redis_token_bucket_uses_server_result_and_retry_after(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.args = None

        def eval(self, script, keys, key, limit, window):
            self.args = (key, limit, window)
            assert "HMGET" in script and "PEXPIRE" in script and "TIME" in script
            return [0, 0, 7000]

    fake = FakeRedis()
    monkeypatch.setattr(settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(settings(), "local_mode", False)
    monkeypatch.setattr(rate_limit, "_redis", fake)
    with pytest.raises(HTTPException) as exc:
        rate_limit.check_limit("login", "redis-user", 10)
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "7"
    assert fake.args[1:] == (10, 60)


def test_category_cache_invalidation_and_operational_metrics(env, monkeypatch):
    client, factory = env
    monkeypatch.setattr(settings(), "local_mode", True)
    monkeypatch.setattr(settings(), "cache_ttl_seconds", 60)
    cache.reset_for_tests()
    RequestLoggingMiddleware.reset_for_tests()
    staff = login(client, "staff")
    admin = login(client, "admin")
    assert client.get("/api/v1/categories", headers=staff).status_code == 200
    assert client.get("/api/v1/categories", headers=staff).status_code == 200
    assert cache.snapshot()["hits"] == 1
    assert cache.snapshot()["misses"] == 1

    with factory() as db:
        db.add(Category(id=10, parent_id=0, name="New game", level=1))
        db.commit()
    assert len(client.get("/api/v1/categories", headers=staff).json()) == 3
    assert client.post("/api/v1/ops/cache/categories/invalidate", headers=staff).status_code == 403
    assert client.post("/api/v1/ops/cache/categories/invalidate", headers=admin).json()["invalidated"] == 1
    assert len(client.get("/api/v1/categories", headers=staff).json()) == 4

    metrics = client.get("/api/v1/ops/metrics", headers=admin)
    assert metrics.status_code == 200
    body = metrics.json()
    assert body["requests"]["total_requests"] > 0
    assert body["cache"]["hits"] >= 2
    assert "analysis" in body["jobs"] and "knowledge_index" in body["jobs"]


def test_redis_cache_failure_falls_back_without_raising(monkeypatch):
    class BrokenRedis:
        def get(self, key):
            raise RedisError("synthetic outage")

        def setex(self, key, ttl, value):
            raise RedisError("synthetic outage")

    monkeypatch.setattr(settings(), "local_mode", False)
    monkeypatch.setattr(cache, "_redis", BrokenRedis())
    cache._counters.update({"hits": 0, "misses": 0, "errors": 0})
    assert cache.get_json("categories", "active-v1") is None
    cache.set_json("categories", "active-v1", [], 60)
    assert cache.snapshot()["errors"] == 2


def test_redis_corrupt_payload_is_a_cache_miss_not_an_api_error(monkeypatch):
    class CorruptRedis:
        def get(self, key):
            return "{not-valid-json"

    monkeypatch.setattr(settings(), "local_mode", False)
    monkeypatch.setattr(cache, "_redis", CorruptRedis())
    cache._counters.update({"hits": 0, "misses": 0, "errors": 0})
    assert cache.get_json("categories", "active-v1") is None
    assert cache.snapshot()["errors"] == 1
    assert cache.snapshot()["hits"] == 0
