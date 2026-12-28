"""Invite-only login + minimal public health + honest Google status."""
from __future__ import annotations
import os, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")
from fastapi.testclient import TestClient
from app.auth import is_placeholder_email, login_eligibility
from app.config import Settings
from app.main import create_app
from app.store import Store

class SheetWebhook:
    """Mimics Code.gs v5 eligibility: admin/member/pending-invite only."""
    def __init__(self):
        self.calls = []
        self.people = [{"name": "عضو", "email": "member@school.edu.sa",
                        "role": "عضو", "environment": "تعليم"}]
        self.invites = [{"id": "INV-1", "email": "invited@company.com",
                         "role": "عضو", "environment": "مبيعات",
                         "status": "قيد الانتظار"}]
    def _eligibility(self, email, is_admin):
        if is_placeholder_email(email):
            return None
        if is_admin:
            return ("admin", None, None)
        for p in self.people:
            if p["email"] == email:
                return ("person", p, None)
        for i in self.invites:
            if i["email"] == email and i["status"] == "قيد الانتظار":
                return ("invite", None, i)
        return None
    def call(self, action, **payload):
        self.calls.append((action, payload))
        if action == "send_login_code":
            ok = self._eligibility(payload["email"], payload.get("is_admin"))
            return {"ok": True, "sent": True, "_mailed": bool(ok)}
        if action == "verify_login_code":
            found = self._eligibility(payload["email"], payload.get("is_admin"))
            if payload.get("code") != "123456" or not found:
                return {"ok": True, "valid": False}
            source, person, invite = found
            return {"ok": True, "valid": True, "eligibility": source,
                    "person": person or {"name": "", "email": payload["email"],
                                         "role": "", "environment": ""},
                    "invite": invite}
        if action.startswith("get_"):
            return {"ok": True, action[4:]: []}
        return {"ok": True}

def make_client(webhook=None):
    settings = Settings(_env_file=None, APP_SECRET="test-secret",
                        ADMIN_EMAILS="boss@munjiz-team.com", SEED_DEMO=True)
    store = Store(webhook=webhook or SheetWebhook())
    store.seed_demo()
    return TestClient(create_app(settings, store)), store

class TestInviteOnly(unittest.TestCase):
    def test_eligibility_unit(self):
        people = [{"email": "a@school.edu.sa"}]
        invites = [{"email": "b@company.com", "status": "قيد الانتظار"},
                   {"email": "c@company.com", "status": "مقبولة"}]
        self.assertEqual(login_eligibility("boss@munjiz-team.com",
                         ["boss@munjiz-team.com"], people, invites), "admin")
        self.assertEqual(login_eligibility("a@school.edu.sa", [], people, invites), "person")
        self.assertEqual(login_eligibility("b@company.com", [], people, invites), "invite")
        self.assertIsNone(login_eligibility("c@company.com", [], people, invites))
        self.assertIsNone(login_eligibility("stranger@gmail.com", [], people, invites))
        self.assertIsNone(login_eligibility("reham@example.com",
                          ["reham@example.com"], people, invites))

    def test_unknown_and_placeholder_get_generic_no_token(self):
        client, store = make_client()
        for email in ("stranger@gmail.com", "reham@example.com"):
            r = client.post("/api/v1/auth/request-code", json={"email": email})
            self.assertEqual(r.status_code, 200)
            self.assertIn("بالدعوة فقط", r.json()["message_ar"])
            v = client.post("/api/v1/auth/verify-code",
                            json={"email": email, "code": "123456"})
            self.assertEqual(v.status_code, 401, email)
            self.assertNotIn("token", v.json())
            self.assertIsNone(store.find_person_by_email(email)
                              if email == "stranger@gmail.com" else None)

    def test_placeholder_never_reaches_webhook(self):
        webhook = SheetWebhook()
        client, _ = make_client(webhook)
        client.post("/api/v1/auth/request-code",
                    json={"email": "reham@example.com"})
        self.assertFalse(any(a == "send_login_code" for a, _ in webhook.calls))

    def test_invited_member_and_admin_can_login(self):
        client, store = make_client()
        for email, role in (("invited@company.com", "member"),
                            ("member@school.edu.sa", "member"),
                            ("boss@munjiz-team.com", "admin")):
            client.post("/api/v1/auth/request-code", json={"email": email})
            v = client.post("/api/v1/auth/verify-code",
                            json={"email": email, "code": "123456"})
            self.assertEqual(v.status_code, 200, (email, v.text))
            self.assertEqual(v.json()["user"]["role"], role)

    def test_invite_creation_rejects_placeholder(self):
        client, _ = make_client()
        headers = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/verify-code",
            json={"email": "boss@munjiz-team.com", "code": "123456"}
        ).json()["token"]}
        r = client.post("/api/v1/invites", headers=headers,
                        json={"email": "teammate@example.com"})
        self.assertEqual(r.status_code, 422)

    def test_only_admin_can_invite(self):
        client, _ = make_client()
        member = client.post("/api/v1/auth/verify-code", json={
            "email": "member@school.edu.sa", "code": "123456"}).json()["token"]
        r = client.post("/api/v1/invites",
                        headers={"Authorization": f"Bearer {member}"},
                        json={"email": "friend@company.com"})
        self.assertEqual(r.status_code, 403)

    def test_public_health_minimal_status_authenticated(self):
        client, _ = make_client()
        health = client.get("/api/v1/health").json()
        self.assertEqual(set(health), {"ok", "status", "service",
                                       "name_ar", "tagline_ar"})
        self.assertEqual(client.get("/api/v1/system/status").status_code, 401)
        token = client.post("/api/v1/auth/verify-code", json={
            "email": "boss@munjiz-team.com", "code": "123456"}).json()["token"]
        status = client.get("/api/v1/system/status",
                            headers={"Authorization": f"Bearer {token}"}).json()
        self.assertTrue(status["sheet_connected"])
        self.assertTrue(status["invite_only"])
        self.assertIn("last_sync_at", status)

    def test_google_status_honest_flags(self):
        client, _ = make_client()
        token = client.post("/api/v1/auth/verify-code", json={
            "email": "boss@munjiz-team.com", "code": "123456"}).json()["token"]
        st = client.get("/api/v1/google/status",
                        headers={"Authorization": f"Bearer {token}"}).json()
        for key in ("drive_configured", "docs_configured",
                    "tasks_configured", "forms_configured"):
            self.assertTrue(st[key], key)
        self.assertEqual(st["drive_status_ar"], "متصل عبر Apps Script")
        self.assertIn("last_sync_at", st)

if __name__ == "__main__":
    unittest.main()
