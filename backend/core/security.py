"""HTTP security layer: API-key gate, rate limiting, body-size cap, headers.

Design notes (see integration/SECURITY_AUDIT.md):
- APP_API_KEY is optional-but-enforced-when-set: when configured, every
  write /api/v1/* (except public auth/health) must carry a matching
  X-API-Key header OR a Bearer token. The frontend key (VITE_API_KEY) is
  necessarily visible in the browser bundle, so it is only a friction/
  abuse barrier, never an identity: api/main.py require_auth accepts a
  valid Bearer token with a known role only, and X-API-Key alone gets 401.
  Per-IP rate limit + strict CORS + body caps are compensating controls.
- Rate limiting is in-memory per process (single Railway instance today).
  Behind a proxy we trust the first X-Forwarded-For hop only for bucketing.
"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from backend.core.config import get_settings

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}

# Login-code endpoints must be reachable before a caller has any token/key;
# they are rate-limited above and return generic responses (no enumeration).
_EXEMPT_POST_PATHS = {
    "/api/v1/health",
    "/api/v1/auth/request-code",
    "/api/v1/auth/verify-code",
}


class _RateLimiter:
    """Sliding-window per-IP limiter (in-memory)."""

    def __init__(self, limit_per_minute: int) -> None:
        self.limit = max(1, limit_per_minute)
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        bucket = self._hits[key]
        while bucket and now - bucket[0] > 60.0:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(now)
        # Opportunistic cleanup so the dict cannot grow unbounded.
        if len(self._hits) > 10000:
            for stale in [k for k, v in self._hits.items() if not v]:
                del self._hits[stale]
        return True


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def _error(status: int, detail: str, code: str, message_ar: str) -> JSONResponse:
    response = JSONResponse(
        status_code=status,
        content={"detail": detail, "error_code": code, "message_ar": message_ar},
    )
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


class SecurityMiddleware(BaseHTTPMiddleware):
    """API-key gate + rate limit + body-size cap + security headers."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        settings = get_settings()
        self._api_key = settings.APP_API_KEY.strip()
        self._max_body = max(1024, settings.MAX_BODY_BYTES)
        self._limiter = _RateLimiter(settings.RATE_LIMIT_PER_MINUTE)

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        path = request.url.path
        is_api_write = (
            request.method in ("POST", "PUT", "PATCH", "DELETE")
            and path.startswith("/api/v1/")
            and path not in _EXEMPT_POST_PATHS
        )

        if path.startswith("/api/v1/") and not self._limiter.allow(_client_ip(request)):
            return _error(
                429,
                "Rate limit exceeded. Try again in a minute.",
                "RATE_LIMITED",
                "تم تجاوز حد الطلبات المسموح؛ حاول بعد دقيقة.",
            )

        if is_api_write:
            # Result-sheet extraction accepts a 10 MB file (enforced exactly
            # in the endpoint); allow multipart overhead above the generic
            # body cap for that one path only.
            max_body = self._max_body
            if path == "/api/v1/entry/extract-result":
                max_body = max(max_body, 10 * 1024 * 1024 + 1024 * 1024)
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > max_body:
                        return _error(
                            413,
                            "Request body too large.",
                            "PAYLOAD_TOO_LARGE",
                            "حجم الطلب أكبر من الحد المسموح.",
                        )
                except ValueError:
                    return _error(400, "Invalid Content-Length.", "BAD_REQUEST",
                                  "طلب غير صالح.")
            if self._api_key:
                provided = request.headers.get("x-api-key", "")
                # A Bearer token bypasses this friction gate only: the auth
                # dependency in api/main.py verifies it (invalid -> 401).
                bearer = request.headers.get("authorization", "")
                has_bearer = (
                    bool(get_settings().APP_SECRET.strip())
                    and bearer.lower().startswith("bearer ")
                    and bool(bearer[7:].strip())
                )
                if not has_bearer and (
                    not provided or not hmac.compare_digest(provided, self._api_key)
                ):
                    return _error(
                        401,
                        "Missing or invalid X-API-Key header.",
                        "UNAUTHORIZED",
                        "مفتاح API مفقود أو غير صحيح.",
                    )

        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if get_settings().APP_ENV == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response
