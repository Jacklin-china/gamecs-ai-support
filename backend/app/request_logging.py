"""Request metrics and safe logs without credentials, bodies or query strings."""
import logging
import time
import uuid
from threading import Lock

from starlette.middleware.base import BaseHTTPMiddleware

from app.config import settings

log = logging.getLogger("gamecs.requests")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    _lock = Lock()
    _routes = {}
    _slow_requests = 0

    @classmethod
    def _record(cls, route: str, status: int, duration_ms: int) -> None:
        slow = duration_ms >= settings().slow_request_ms
        with cls._lock:
            item = cls._routes.setdefault(route, {"count": 0, "errors": 0, "duration_ms": 0, "max_ms": 0, "slow": 0})
            item["count"] += 1
            item["errors"] += int(status >= 500)
            item["duration_ms"] += duration_ms
            item["max_ms"] = max(item["max_ms"], duration_ms)
            item["slow"] += int(slow)
            cls._slow_requests += int(slow)

    @classmethod
    def snapshot(cls) -> dict:
        with cls._lock:
            routes = {
                route: {
                    **values,
                    "avg_ms": round(values["duration_ms"] / values["count"], 2),
                }
                for route, values in cls._routes.items()
            }
            return {
                "scope": "process-local; reset on restart",
                "total_requests": sum(item["count"] for item in cls._routes.values()),
                "total_errors": sum(item["errors"] for item in cls._routes.values()),
                "slow_requests": cls._slow_requests,
                "slow_threshold_ms": settings().slow_request_ms,
                "routes": routes,
            }

    @classmethod
    def reset_for_tests(cls) -> None:
        with cls._lock:
            cls._routes = {}
            cls._slow_requests = 0

    async def dispatch(self, request, call_next):
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            duration_ms = int((time.monotonic() - started) * 1000)
            self._record(path, 500, duration_ms)
            log.error("request_id=%s method=%s route=%s status=500 duration_ms=%d", request_id, request.method, path, duration_ms)
            raise
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        duration_ms = int((time.monotonic() - started) * 1000)
        self._record(path, response.status_code, duration_ms)
        log.info("request_id=%s method=%s route=%s status=%d duration_ms=%d slow=%d", request_id, request.method, path, response.status_code, duration_ms, int(duration_ms >= settings().slow_request_ms))
        response.headers["X-Request-ID"] = request_id
        return response
