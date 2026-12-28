"""Magic-code login tokens (HS256, JWT-shaped, HMAC — no JWT dependency).

Flow mirrors Sanad: the Apps Script webhook owns the people sheet, stores a
hashed 6-digit code + expiry, emails it, and verifies it. This backend only
proxies request/verify and, on a valid code, issues a signed token:
base64url(header).base64url(payload).base64url(HMAC-SHA256).

Roles: admin (إدارة) | member (عضو) | viewer (مراقب, read-only).
ADMIN_EMAILS always win. When APP_SECRET is unset the app runs in demo mode:
``Principal.demo()`` is an open admin and no token is required.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any, Iterable

TOKEN_TTL_SECONDS = 12 * 60 * 60  # 12h

ROLE_AR = {"admin": "إدارة", "member": "عضو", "viewer": "مراقب"}
_ROLE_ALIASES = {
    "admin": "admin", "administrator": "admin", "manager": "admin",
    "إدارة": "admin", "ادارة": "admin", "مدير": "admin", "مشرف": "admin",
    "member": "member", "عضو": "member", "مسؤول مهمة": "member",
    "viewer": "viewer", "مراقب": "viewer", "مشاهد": "viewer",
    "مراقبة": "viewer", "service": "admin",
}


class TokenError(ValueError):
    """Malformed, tampered, or expired token."""


def normalize_email(email: Any) -> str:
    return str(email or "").strip().lower()


# Arabic-Indic (٠-٩) and Eastern Arabic (۰-۹) digits -> ASCII.
_DIGIT_TRANSLATION = {
    **{0x660 + i: str(i) for i in range(10)},
    **{0x6F0 + i: str(i) for i in range(10)},
}


def normalize_login_code(code: Any) -> str:
    """Canonicalize a typed/pasted login code before verification.

    Users paste codes with spaces or dashes (``7 1 8 9 4 9``) or type them
    with Arabic-Indic digits (``٧١٨٩٤٩``); the stored hash is over the plain
    ASCII digits, so normalize first or a correct code looks invalid.
    """
    text = str(code or "").translate(_DIGIT_TRANSLATION)
    return "".join(ch for ch in text if ch not in " \t\r\n-‐‑‒–—")


def normalize_role(role: Any) -> str:
    raw = str(role or "").strip().lower()
    return _ROLE_ALIASES.get(raw, "viewer" if raw else "viewer")


def role_label_ar(role: Any) -> str:
    return ROLE_AR.get(normalize_role(role), "مراقب")


PLACEHOLDER_DOMAINS = {"example.com", "example.org", "example.net"}


def is_placeholder_email(email: Any) -> bool:
    """Seed/demo addresses (@example.com etc.) can never log in."""
    normalized = normalize_email(email)
    return "@" not in normalized or normalized.rsplit("@", 1)[-1] in PLACEHOLDER_DOMAINS


def login_eligibility(email: Any, admin_emails: Iterable[str],
                      people: Iterable[dict[str, Any]] = (),
                      invites: Iterable[dict[str, Any]] = ()) -> str | None:
    """Invite-only gate: admin, people-sheet member (real email), or a
    pending invite. Returns the eligibility source or None."""
    normalized = normalize_email(email)
    if is_placeholder_email(normalized):
        return None
    if is_admin_email(normalized, admin_emails):
        return "admin"
    for person in people:
        if normalize_email(person.get("email")) == normalized:
            return "person"
    for invite in invites:
        if (normalize_email(invite.get("email")) == normalized
                and str(invite.get("status") or "") in ("قيد الانتظار", "pending")):
            return "invite"
    return None


def is_admin_email(email: Any, admin_emails: Iterable[str]) -> bool:
    return normalize_email(email) in {normalize_email(e) for e in admin_emails}


def resolve_role(email: Any, sheet_role: Any, admin_emails: Iterable[str]) -> str:
    if is_admin_email(email, admin_emails):
        return "admin"
    return normalize_role(sheet_role)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode((text + "=" * (-len(text) % 4)).encode("ascii"))


def _sign(secret: str, signing_input: str) -> str:
    digest = hmac.new(secret.encode(), signing_input.encode("ascii"), hashlib.sha256).digest()
    return _b64url_encode(digest)


def issue_token(secret: str, *, email: str, role: str, name: str = "",
                environment: str = "", ttl_seconds: int = TOKEN_TTL_SECONDS,
                now: float | None = None) -> str:
    if not secret:
        raise TokenError("APP_SECRET is not configured.")
    issued = int(time.time() if now is None else now)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": normalize_email(email), "email": normalize_email(email),
        "role": normalize_role(role), "name": str(name or "").strip(),
        "environment": str(environment or "").strip(),
        "iat": issued, "exp": issued + int(ttl_seconds),
    }
    signing_input = ".".join(
        _b64url_encode(json.dumps(p, ensure_ascii=False, separators=(",", ":")).encode())
        for p in (header, payload)
    )
    return f"{signing_input}.{_sign(secret, signing_input)}"


def verify_token(secret: str, token: str, *, now: float | None = None) -> dict[str, Any]:
    if not secret:
        raise TokenError("APP_SECRET is not configured.")
    parts = str(token or "").strip().split(".")
    if len(parts) != 3:
        raise TokenError("Malformed token.")
    signing_input = f"{parts[0]}.{parts[1]}"
    if not hmac.compare_digest(_sign(secret, signing_input), parts[2]):
        raise TokenError("Invalid token signature.")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        payload = json.loads(_b64url_decode(parts[1]))
    except Exception as exc:
        raise TokenError("Malformed token payload.") from exc
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise TokenError("Unsupported token algorithm.")
    if not isinstance(payload, dict) or not payload.get("email"):
        raise TokenError("Malformed token payload.")
    current = time.time() if now is None else now
    try:
        exp = float(payload.get("exp", 0))
    except (TypeError, ValueError) as exc:
        raise TokenError("Malformed token expiry.") from exc
    if current >= exp:
        raise TokenError("Token expired.")
    payload["role"] = normalize_role(payload.get("role"))
    return payload


@dataclass(frozen=True)
class Principal:
    email: str = ""
    name: str = ""
    role: str = "viewer"
    environment: str = ""
    auth_method: str = "bearer"  # bearer | demo | api_key

    @classmethod
    def demo(cls) -> "Principal":
        return cls(email="demo@munjiz.local", name="مستخدم تجريبي",
                   role="admin", auth_method="demo")

    @classmethod
    def from_claims(cls, claims: dict[str, Any]) -> "Principal":
        return cls(
            email=normalize_email(claims.get("email")),
            name=str(claims.get("name") or "").strip(),
            role=normalize_role(claims.get("role")),
            environment=str(claims.get("environment") or "").strip(),
        )

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def can_write(self) -> bool:
        return self.role in ("admin", "member")

    def public_user(self) -> dict[str, Any]:
        return {"email": self.email, "name": self.name, "role": self.role,
                "role_ar": role_label_ar(self.role), "environment": self.environment}
