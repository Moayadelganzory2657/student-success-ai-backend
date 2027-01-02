"""Magic-code login tokens (HS256, JWT-shaped) and role-scope helpers.

Flow: the Apps Script webhook (Code.gs) owns the contacts sheet, stores a
hashed 6-digit code + expiry, emails it, and verifies it. This backend only
proxies request/verify and, on a valid code, issues a signed token:

    base64url(header).base64url(payload).base64url(HMAC-SHA256 signature)

Claims: email, role, student_id, class_name, name, iat, exp (12h).
Signing key: env APP_SECRET. No third-party JWT dependency (hmac/hashlib).

Roles: admin (إدارة) | counselor (مرشد) | teacher (معلم) | parent (ولي أمر).
There is no service role: X-API-Key ships in the browser bundle, so it is
only a friction gate (core/security.py), never an identity.
Scope limits (enforced in api/main.py, helpers here), all fail closed:
- parent: only records/results whose student_id equals the token claim;
  a parent token without student_id sees nothing.
- teacher: only stored records whose class (class_name / الفصل / class)
  exactly equals the token class_name. A teacher token without a class
  claim, and stored records without a class, are out of scope. Caller-
  supplied hypothetical payloads (predict/explain) are checked in
  api/main.py: a payload class that differs from the claim is denied.
- counselor: unrestricted student data + operations, but NOT admin-only
  endpoints (research export, audit log). There is no counselor-assignment
  claim in the token or contacts sheet today, so مرشد scope is all
  students; restricting to assigned students needs a sheet column +
  token claim first (documented gap).
- admin: unrestricted, including admin-only endpoints.
- unknown roles: denied (no token is issued for them; existing tokens
  with an unknown role get 403 in api/main.py).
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

# Contacts-sheet role spellings (English + Arabic) -> canonical role.
_ROLE_ALIASES = {
    "admin": "admin", "administrator": "admin", "manager": "admin",
    "مدير": "admin", "إدارة": "admin", "ادارة": "admin", "مشرف": "admin",
    "counselor": "counselor", "counsellor": "counselor",
    "social_worker": "counselor", "مرشد": "counselor",
    "مرشد طلابي": "counselor", "أخصائي": "counselor", "اخصائي": "counselor",
    "أخصائي اجتماعي": "counselor",
    "teacher": "teacher", "معلم": "teacher", "معلمة": "teacher",
    "parent": "parent", "guardian": "parent",
    "ولي أمر": "parent", "ولي الامر": "parent", "ولي الأمر": "parent",
}

KNOWN_ROLES = ("admin", "counselor", "teacher", "parent")

CLASS_FIELDS = ("class_name", "الفصل", "class", "Class", "الصف")


class TokenError(ValueError):
    """Raised for malformed, tampered, or expired tokens."""


def normalize_email(email: Any) -> str:
    return str(email or "").strip().lower()


def normalize_role(role: Any) -> str:
    raw = str(role or "").strip().lower()
    return _ROLE_ALIASES.get(raw, raw)


def is_admin_email(email: Any, admin_emails: Iterable[str]) -> bool:
    return normalize_email(email) in {normalize_email(e) for e in admin_emails}


def resolve_role(email: Any, webhook_role: Any, admin_emails: Iterable[str]) -> str:
    """ADMIN_EMAILS always win over whatever the contacts sheet says."""
    if is_admin_email(email, admin_emails):
        return "admin"
    return normalize_role(webhook_role)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _sign(secret: str, signing_input: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256
    ).digest()
    return _b64url_encode(digest)


def issue_token(
    secret: str,
    *,
    email: str,
    role: str,
    student_id: str = "",
    class_name: str = "",
    name: str = "",
    ttl_seconds: int = TOKEN_TTL_SECONDS,
    now: float | None = None,
) -> str:
    if not secret:
        raise TokenError("APP_SECRET is not configured.")
    issued = int(time.time() if now is None else now)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": normalize_email(email),
        "email": normalize_email(email),
        "role": normalize_role(role),
        "student_id": str(student_id or "").strip(),
        "class_name": str(class_name or "").strip(),
        "name": str(name or "").strip(),
        "iat": issued,
        "exp": issued + int(ttl_seconds),
    }
    signing_input = ".".join(
        _b64url_encode(json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        for part in (header, payload)
    )
    return f"{signing_input}.{_sign(secret, signing_input)}"


def verify_token(secret: str, token: str, *, now: float | None = None) -> dict[str, Any]:
    """Return claims, or raise TokenError (malformed/tampered/expired)."""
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
    """Authenticated caller. auth_method: bearer | api_key | none.

    ``none`` means APP_SECRET is unset outside production: auth is disabled
    for local development only (unrestricted). In production api/main.py
    fails closed (503) when APP_SECRET is unset.
    """

    email: str = ""
    role: str = "admin"
    student_id: str = ""
    class_name: str = ""
    name: str = ""
    auth_method: str = "none"

    @classmethod
    def from_claims(cls, claims: dict[str, Any]) -> "Principal":
        return cls(
            email=normalize_email(claims.get("email")),
            role=normalize_role(claims.get("role")),
            student_id=str(claims.get("student_id") or "").strip(),
            class_name=str(claims.get("class_name") or "").strip(),
            name=str(claims.get("name") or "").strip(),
            auth_method="bearer",
        )

    @property
    def unrestricted(self) -> bool:
        return self.auth_method == "none" or self.role in ("admin", "counselor")


def record_student_id(record: dict[str, Any]) -> str:
    return str(record.get("student_id") or "").strip()


def record_class_name(record: dict[str, Any]) -> str:
    for field in CLASS_FIELDS:
        value = str(record.get(field) or "").strip()
        if value:
            return value
    return ""


def can_access_record(principal: Principal, record: dict[str, Any]) -> bool:
    """Stored-record scope check, fail closed for teacher and parent."""
    if principal.unrestricted:
        return True
    if principal.role == "teacher":
        return bool(principal.class_name) and \
            record_class_name(record) == principal.class_name
    if principal.role == "parent":
        return bool(principal.student_id) and \
            record_student_id(record) == principal.student_id
    return False  # unknown role


def can_access_student(
    principal: Principal,
    student_id: str,
    record: dict[str, Any] | None = None,
) -> bool:
    if principal.unrestricted:
        return True
    if principal.role == "teacher":
        # Without the stored record the class cannot be verified: deny.
        # Callers that only have a caller-supplied payload use the payload
        # check in api/main.py instead of this stored-record check.
        return record is not None and can_access_record(principal, record)
    if principal.role == "parent":
        return bool(principal.student_id) and \
            str(student_id).strip() == principal.student_id
    return False  # unknown role


def filter_records(
    principal: Principal, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if principal.unrestricted:
        return list(records)
    return [r for r in records if can_access_record(principal, r)]
