"""Apps Script webhook client (integration/Code.gs).

Contract: POST JSON {"action": ..., "token": ..., "source": "munjiz_backend"}
to the /exec URL; Apps Script answers via a redirect, so follow redirects.
The token travels in the body because Apps Script cannot read headers.
Errors are sanitized: callers get an Arabic message, never the token/URL.
"""

from __future__ import annotations

from typing import Any, Protocol

import httpx

from app.config import Settings


INVALID_CODE_MESSAGE_AR = (
    "رمز التحقق غير صحيح أو منتهي الصلاحية. "
    "اطلب رمزًا جديدًا وأدخل أحدث رمز فقط.")


class WebhookError(RuntimeError):
    def __init__(self, message: str, message_ar: str, status_code: int = 502,
                 error_code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.message_ar = message_ar
        self.status_code = status_code
        self.error_code = error_code


class WebhookClient(Protocol):
    def call(self, action: str, **payload: Any) -> dict[str, Any]: ...


class AppsScriptWebhook:
    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self._url = url.strip()
        self._token = token.strip()
        self._timeout = timeout

    @classmethod
    def from_settings(cls, settings: Settings) -> "AppsScriptWebhook | None":
        if settings.webhook_configured:
            return cls(settings.APPS_SCRIPT_WEBHOOK_URL, settings.sync_token)
        return None

    def call(self, action: str, **payload: Any) -> dict[str, Any]:
        body = {"action": action, "token": self._token,
                "source": "munjiz_backend", **payload}
        try:
            with httpx.Client(follow_redirects=True, timeout=self._timeout) as client:
                response = client.post(self._url, json=body)
        except httpx.HTTPError as exc:
            raise WebhookError(
                f"Apps Script webhook unreachable: {type(exc).__name__}",
                "تعذر الوصول إلى رابط مزامنة Google Sheets (Apps Script). "
                "تحقق من الرابط والاتصال.") from exc
        if response.status_code >= 400:
            raise WebhookError(
                f"Apps Script webhook HTTP {response.status_code}",
                "رفض خادم مزامنة Google Sheets الطلب. تحقق من نشر تطبيق الويب وصلاحياته.")
        try:
            data = response.json()
        except ValueError as exc:
            raise WebhookError(
                "Apps Script webhook returned a non-JSON response.",
                "أعاد رابط المزامنة ردًا غير صالح؛ تأكد أن تطبيق الويب منشور "
                "بوصول «أي شخص لديه الرابط».") from exc
        if not isinstance(data, dict) or data.get("ok") is not True:
            error = str(data.get("error", "unknown_error")) if isinstance(data, dict) else "unknown_error"
            message_ar = str(data.get("message_ar") or "") if isinstance(data, dict) else ""
            if "invalid_code" in error or "expired" in error:
                # Login-code failure is a user error, not a sync failure:
                # surface the Arabic guidance with 401, never the raw code.
                raise WebhookError(f"Apps Script webhook error: {error}",
                                   INVALID_CODE_MESSAGE_AR,
                                   status_code=401, error_code=error)
            status = 401 if "unauthorized" in error else 502
            raise WebhookError(f"Apps Script webhook error: {error}",
                               message_ar or "فشلت مزامنة جداول البيانات.",
                               status_code=status, error_code=error)
        return data
