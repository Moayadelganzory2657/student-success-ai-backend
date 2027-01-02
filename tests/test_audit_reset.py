"""Audit-log reset tests (تصفير سجل النشاط) for سند backend.

Fabricated tokens only, mocked Apps Script transport — no real data.
Covers POST /api/v1/audit/reset: admin only (401 unauth, 403 other
roles), backup counts before, exact cleared count, verified empty
after, and no audit entry written by the reset itself.

Run: python -m pytest tests/test_audit_reset.py -q
"""

from __future__ import annotations

import itertools
import os
import sys

os.environ.setdefault("APP_SECRET", "test-secret-for-rbac-audit")
os.environ.setdefault("APP_API_KEY", "test-api-key-for-rbac")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")
os.environ.setdefault("ADMIN_EMAILS", "boss@example.test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.core.auth import issue_token  # noqa: E402

SECRET = main.get_settings().APP_SECRET
assert SECRET, "APP_SECRET must be set for audit reset tests"
RESET = "/api/v1/audit/reset"


class FakeTransport:
    def __init__(self) -> None:
        self.entries = [
            {"time": "2027-01-02", "actor": "a@example.test", "role": "admin",
             "action": "اختبار", "target": "", "details": ""}
            for _ in range(7)
        ]
        self.appended: list[dict] = []

    def get_audit(self, limit=200):
        return [dict(e) for e in self.entries[:limit]]

    def clear_audit(self):
        cleared = len(self.entries)
        self.entries = []
        return {"cleared": cleared, "remaining": 0}

    def append_audit(self, entry):
        self.appended.append(dict(entry))
        return {"ok": True}


FAKE = FakeTransport()
main.AppsScriptTransport.from_settings = classmethod(lambda cls: FAKE)  # type: ignore[method-assign]
client = TestClient(main.app)
_ip = itertools.count(1)


def headers(role: str) -> dict:
    token = issue_token(SECRET, email=f"{role}@example.test", role=role)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.9.0.{next(_ip) % 250 + 1}"}


def test_reset_requires_admin():
    assert client.post(RESET).status_code == 401
    for role in ("counselor", "teacher", "parent"):
        assert client.post(RESET, headers=headers(role)).status_code == 403
    assert len(FAKE.entries) == 7  # nothing cleared by non-admins


def test_admin_reset_clears_and_verifies_empty():
    r = client.post(RESET, headers=headers("admin"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["backup_counts"]["entries_before_visible"] == 7
    assert body["cleared"] == 7
    assert body["entries_after"] == 0
    assert body["verified_empty"] is True
    assert FAKE.entries == []
    assert FAKE.appended == []  # reset writes no audit entry: stays zero
    # Idempotent: a second reset clears nothing and stays empty.
    r2 = client.post(RESET, headers=headers("admin"))
    assert r2.status_code == 200
    assert r2.json()["cleared"] == 0
    assert r2.json()["verified_empty"] is True
