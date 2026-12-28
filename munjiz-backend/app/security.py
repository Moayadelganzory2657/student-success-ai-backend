"""HTTP security layer: API-key gate, rate limiting, body cap, headers.

Adapted from the Sanad backend pattern. APP_API_KEY is optional-but-enforced
when set: writes need X-API-Key, unless magic-code auth is enabled and a
Bearer token is present (the auth dependency then verifies it). Login-code
endpoints are exempt (reachable before any token) but still rate-limited.
"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import Settings

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}

_EXEMPT_WRITE_PATHS = {
    "/api/v1/health",
    "/api/v1/auth/request-code",
    "/api/v1/auth/verify-code",
    "/api/v1/auth/logout",
    # Meta calls the WhatsApp webhook without our API key; it is guarded
    # by the verify token (GET) and X-Hub-Signature-256 HMAC (POST).
    "/api/v1/whatsapp/webhook",
    # Apps Script onEdit trigger calls sheet-edit without our API key; it
    # is guarded by the X-Sheet-Secret header check in google_wave3.
    "/api/v1/sync/sheet-edit",
}

# Audio transcription accepts up to 15 MB decoded (~20 MB base64 + JSON).
_TRANSCRIBE_PATH = "/api/v1/meetings/transcribe-audio"
_TRANSCRIBE_MAX_BODY = 22 * 1024 * 1024


def error_response(status: int, detail: str, code: str, message_ar: str) -> JSONResponse:
    response = JSONResponse(status_code=status, content={
        "detail": detail, "error_code": code, "message_ar": message_ar})
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


class _RateLimiter:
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
        if len(self._hits) > 10000:
            for stale in [k for k, v in self._hits.items() if not v]:
                del self._hits[stale]
        return True


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


class SecurityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: Any, settings: Settings) -> None:
        super().__init__(app)
        self._settings = settings
        self._limiter = _RateLimiter(settings.RATE_LIMIT_PER_MINUTE)
        self._max_body = max(1024, settings.MAX_BODY_BYTES)

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        path = request.url.path
        if path.startswith("/api/v1/") and not self._limiter.allow(_client_ip(request)):
            return error_response(429, "Rate limit exceeded. Try again in a minute.",
                                  "RATE_LIMITED",
                                  "تم تجاوز حد الطلبات المسموح؛ حاول بعد دقيقة.")
        is_write = (request.method in ("POST", "PUT", "PATCH", "DELETE")
                    and path.startswith("/api/v1/")
                    and path not in _EXEMPT_WRITE_PATHS)
        if is_write:
            content_length = request.headers.get("content-length")
            if content_length is not None:
                limit = (_TRANSCRIBE_MAX_BODY if path == _TRANSCRIBE_PATH
                         else self._max_body)
                try:
                    if int(content_length) > limit:
                        return error_response(413, "Request body too large.",
                                              "PAYLOAD_TOO_LARGE",
                                              "حجم الطلب أكبر من الحد المسموح.")
                except ValueError:
                    return error_response(400, "Invalid Content-Length.",
                                          "BAD_REQUEST", "طلب غير صالح.")
            api_key = self._settings.APP_API_KEY.strip()
            if api_key:
                provided = request.headers.get("x-api-key", "")
                bearer = request.headers.get("authorization", "")
                has_bearer = (self._settings.auth_enabled
                              and ((bearer.lower().startswith("bearer ")
                                    and bool(bearer[7:].strip()))
                                   or bool(request.cookies.get(
                                       "munjiz_session", "").strip())))
                if not has_bearer and (not provided
                                       or not hmac.compare_digest(provided, api_key)):
                    return error_response(401, "Missing or invalid X-API-Key header.",
                                          "UNAUTHORIZED",
                                          "مفتاح API مفقود أو غير صحيح.")
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if self._settings.APP_ENV == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response
