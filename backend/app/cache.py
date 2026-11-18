"""Small JSON cache with fail-open reads and explicit namespace invalidation."""
import json
import logging
from collections import OrderedDict
from threading import Lock
from time import monotonic

from redis import Redis
from redis.exceptions import RedisError

from app.config import settings

log = logging.getLogger("gamecs.cache")
_lock = Lock()
_local = OrderedDict()
_redis = None
_counters = {"hits": 0, "misses": 0, "errors": 0}


def _key(namespace: str, key: str) -> str:
    return f"gamecs:cache:{namespace}:{key}"


def _client() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(
            settings().redis_url, socket_connect_timeout=1, socket_timeout=1,
            decode_responses=True,
        )
    return _redis


def _increment(name: str) -> None:
    with _lock:
        _counters[name] += 1


def get_json(namespace: str, key: str):
    cache_key = _key(namespace, key)
    if settings().local_mode:
        with _lock:
            item = _local.get(cache_key)
            if item and item[1] > monotonic():
                _counters["hits"] += 1
                _local.move_to_end(cache_key)
                return json.loads(item[0])
            if item:
                del _local[cache_key]
            _counters["misses"] += 1
            return None
    try:
        raw = _client().get(cache_key)
    except RedisError:
        _increment("errors")
        log.warning("cache_read_failed namespace=%s", namespace)
        return None
    if raw is None:
        _increment("misses")
        return None
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        _increment("errors")
        log.warning("cache_payload_invalid namespace=%s", namespace)
        return None
    _increment("hits")
    return value


def set_json(namespace: str, key: str, value, ttl: int) -> None:
    cache_key = _key(namespace, key)
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    if settings().local_mode:
        with _lock:
            _local[cache_key] = (raw, monotonic() + ttl)
            _local.move_to_end(cache_key)
            while len(_local) > 1000:
                _local.popitem(last=False)
        return
    try:
        _client().setex(cache_key, ttl, raw)
    except RedisError:
        _increment("errors")
        log.warning("cache_write_failed namespace=%s", namespace)


def invalidate(namespace: str) -> int:
    prefix = _key(namespace, "")
    if settings().local_mode:
        with _lock:
            keys = [key for key in _local if key.startswith(prefix)]
            for key in keys:
                del _local[key]
            return len(keys)
    deleted = 0
    try:
        client = _client()
        batch = []
        for key in client.scan_iter(match=prefix + "*", count=200):
            batch.append(key)
            if len(batch) == 200:
                deleted += client.delete(*batch)
                batch = []
        if batch:
            deleted += client.delete(*batch)
    except RedisError:
        _increment("errors")
        log.warning("cache_invalidation_failed namespace=%s", namespace)
    return deleted


def snapshot() -> dict:
    with _lock:
        values = dict(_counters)
    completed = values["hits"] + values["misses"]
    values["hit_rate"] = round(values["hits"] / completed, 4) if completed else None
    values["scope"] = "process-local counters"
    return values


def reset_for_tests() -> None:
    global _redis
    with _lock:
        _local.clear()
        for key in _counters:
            _counters[key] = 0
    _redis = None
