"""Atomic token-bucket limits; Redis coordinates limits outside local mode."""
import math
from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from time import monotonic

from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError

from app.config import settings

_lock = Lock()
_windows = OrderedDict()
_redis = None
_lua = """
local values = redis.call('HMGET', KEYS[1], 'tokens', 'updated_ms')
local capacity = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2]) * 1000
local now = redis.call('TIME')
local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
local tokens = tonumber(values[1]) or capacity
local updated_ms = tonumber(values[2]) or now_ms
tokens = math.min(capacity, tokens + (now_ms - updated_ms) * capacity / window_ms)
local allowed = 0
local retry_ms = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry_ms = math.ceil((1 - tokens) * window_ms / capacity)
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated_ms', now_ms)
redis.call('PEXPIRE', KEYS[1], math.max(window_ms * 2, 1000))
return {allowed, math.floor(tokens), retry_ms}
"""


def _retry_headers(retry_ms: int) -> dict[str, str]:
    return {"Retry-After": str(max(1, math.ceil(retry_ms / 1000)))}


def check_limit(kind: str, identity: str, limit: int, window: int = 60) -> None:
    cfg = settings()
    if not cfg.rate_limit_enabled:
        return
    if limit <= 0 or window <= 0:
        raise ValueError("limit and window must be positive")
    key = f"gamecs:rate:{kind}:{sha256(identity.encode()).hexdigest()}"
    if cfg.local_mode:
        now = monotonic()
        with _lock:
            for old_key, (_, updated) in list(_windows.items()):
                if now - updated > window * 2:
                    del _windows[old_key]
            tokens, updated = _windows.get(key, (float(limit), now))
            tokens = min(float(limit), tokens + (now - updated) * limit / window)
            allowed = tokens >= 1
            if allowed:
                tokens -= 1
                retry_ms = 0
            else:
                retry_ms = math.ceil((1 - tokens) * window * 1000 / limit)
            _windows[key] = (tokens, now)
            _windows.move_to_end(key)
            if len(_windows) > 10000:
                _windows.popitem(last=False)
    else:
        global _redis
        try:
            if _redis is None:
                _redis = Redis.from_url(
                    cfg.redis_url, socket_connect_timeout=1, socket_timeout=1
                )
            allowed, _, retry_ms = _redis.eval(_lua, 1, key, limit, window)
            allowed = bool(allowed)
        except RedisError as exc:
            raise HTTPException(503, "请求限制服务暂不可用") from exc
    if not allowed:
        raise HTTPException(
            429, "请求过于频繁，请稍后再试", headers=_retry_headers(retry_ms)
        )
