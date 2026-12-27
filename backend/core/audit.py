"""Audit log (سجل_التدقيق): fire-and-forget writes via the Apps Script webhook.

Rules (hard):
- Auditing must NEVER block or fail the user request: writes run on a
  daemon thread and every exception is swallowed.
- Never log secrets: login codes, tokens, passwords, API keys. Callers pass
  only actor email / role / Arabic action / target id / safe counts, and
  ``sanitize_audit_text`` additionally scrubs anything that still looks
  like a credential before it leaves the process.
- When the webhook is not configured the audit write is a silent no-op
  (the sheet simply has no سجل_التدقيق rows yet).
"""

from __future__ import annotations

import re
import threading
from typing import Any

from backend.core.arabic import ROLE_AR

# key=value / key: value credential shapes, bearer tokens, long opaque blobs.
_SECRET_PATTERNS = (
    re.compile(
        r"(?i)\b(code|otp|token|password|passwd|secret|api[_-]?key|authorization)"
        r"\s*[:=]\s*\S+"
    ),
    re.compile(r"(?i)\bbearer\s+\S+"),
    # Long opaque token-like strings (keeps filenames/report numbers intact).
    re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])"
               r"[A-Za-z0-9_\-]{48,}\b"),
    re.compile(r"(رمز الدخول|كلمة المرور|التوكن)\s*[:：]?\s*\S+"),
)

_MAX_LEN = {"actor": 254, "role": 64, "action": 200, "target": 300, "details": 1000}


def sanitize_audit_text(value: Any, max_len: int = 1000) -> str:
    """Collapse whitespace, scrub credential-looking fragments, truncate."""
    text = " ".join(str(value or "").split())
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[محذوف]", text)
    return text[:max_len]


def role_label_ar(role: Any) -> str:
    text = str(role or "").strip()
    if text in ("service", "none", ""):
        return "النظام"
    return ROLE_AR.get(text, text)


def build_audit_entry(
    *,
    actor: Any = "",
    role: Any = "",
    action: Any = "",
    target: Any = "",
    details: Any = "",
) -> dict[str, str]:
    return {
        "actor": sanitize_audit_text(actor, _MAX_LEN["actor"]) or "النظام",
        "role": sanitize_audit_text(role_label_ar(role), _MAX_LEN["role"]),
        "action": sanitize_audit_text(action, _MAX_LEN["action"]),
        "target": sanitize_audit_text(target, _MAX_LEN["target"]),
        "details": sanitize_audit_text(details, _MAX_LEN["details"]),
    }


def _send(entry: dict[str, str], transport: Any) -> None:
    try:
        if transport is None:
            from backend.core.google_sheets import AppsScriptTransport

            transport = AppsScriptTransport.from_settings()
        if transport is None:
            return
        transport.append_audit(entry)
    except Exception:
        pass  # auditing never fails the request it describes


def audit_log(
    *,
    actor: Any = "",
    role: Any = "",
    action: str,
    target: Any = "",
    details: Any = "",
    principal: Any = None,
    transport: Any = None,
    sync: bool = False,
) -> None:
    """Record one audit entry. Fire-and-forget unless ``sync=True`` (tests).

    ``principal`` (backend.core.auth.Principal) supplies actor/role when
    they are not given explicitly. Login events pass the email directly —
    the code itself is never passed here.
    """
    if principal is not None:
        if not actor:
            actor = getattr(principal, "email", "") or ""
        if not role:
            role = getattr(principal, "role", "") or ""
    entry = build_audit_entry(
        actor=actor, role=role, action=action, target=target, details=details
    )
    if sync:
        _send(entry, transport)
        return
    thread = threading.Thread(
        target=_send, args=(entry, transport), name="sanad-audit", daemon=True
    )
    thread.start()
