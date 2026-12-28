"""مُنجِز backend tests — unittest style (runs under pytest or unittest).

Covers: fallback extractor on the 3 seed transcripts, auth token issue/
verify + tamper, dashboard math, mocked-webhook write-through/sync/login,
approve flow, PDF rendering, viewer read-only, API-key gate.
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")

from fastapi.testclient import TestClient  # noqa: E402

from app.auth import (TokenError, issue_token, normalize_login_code,  # noqa: E402
                      verify_token)
from app.config import Settings  # noqa: E402
from app.extractor import fallback_extract, parse_due_date  # noqa: E402
from app.main import create_app, dashboard_payload  # noqa: E402
from app.pdf_reports import logo_png, minutes_pdf, weekly_pdf  # noqa: E402
from app.seed_data import build_seed  # noqa: E402
from app.store import Store  # noqa: E402
from app.webhook import (INVALID_CODE_MESSAGE_AR, AppsScriptWebhook,  # noqa: E402
                         WebhookError)


def demo_client() -> TestClient:
    return TestClient(create_app(Settings(_env_file=None), Store()))


class FakeWebhook:
    """In-memory Apps Script stand-in recording every action."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.sheet: dict[str, list[dict]] = {
            "meetings": [], "tasks": [], "people": [], "decisions": []}

    def call(self, action, **payload):
        self.calls.append((action, payload))
        if action.startswith("upsert_"):
            key = action.removeprefix("upsert_")
            rows = payload.get(key) or []
            by_id = {r.get("id") or r.get("email"): r for r in self.sheet[key]}
            for row in rows:
                by_id[row.get("id") or row.get("email")] = row
            self.sheet[key] = list(by_id.values())
            return {"ok": True, "inserted": len(rows), "updated": 0}
        if action.startswith("get_"):
            key = action.removeprefix("get_")
            return {"ok": True, key: list(self.sheet.get(key, []))}
        if action == "send_login_code":
            return {"ok": True, "sent": True}
        if action == "verify_login_code":
            if payload.get("code") == "123456":
                return {"ok": True, "valid": True, "person": {
                    "name": "ريهام مالك", "email": payload["email"],
                    "role": "عضو", "environment": "تعليم"}}
            return {"ok": True, "valid": False}
        if action == "create_calendar_events":
            return {"ok": True, "created": len(payload.get("tasks") or [])}
        if action == "send_reminders":
            return {"ok": True, "sent": 1}
        if action in ("append_audit", "delete_task"):
            return {"ok": True}
        return {"ok": True}


class TestExtractor(unittest.TestCase):
    def test_three_seed_transcripts(self):
        seed = build_seed()
        self.assertEqual(len(seed["meetings"]), 3)
        for meeting in seed["meetings"]:
            result = fallback_extract(
                meeting["transcript"],
                meeting_date=date.fromisoformat(meeting["date"]),
                participants=meeting["participants"],
                environment=meeting["environment"])
            self.assertGreaterEqual(len(result["tasks"]), 3, meeting["id"])
            self.assertGreaterEqual(len(result["decisions"]), 2, meeting["id"])
            for task in result["tasks"]:
                self.assertTrue(task["title"])
                self.assertTrue(task["owner"], task)
                date.fromisoformat(task["due_date"])  # valid ISO date
                self.assertIn(task["priority"], ("عالية", "متوسطة", "منخفضة"))
            self.assertFalse(result["ai_used"])

    def test_relative_dates(self):
        base = date(2026, 12, 27)  # Sunday
        self.assertEqual(parse_due_date("قبل الخميس", base), date(2026, 12, 31))
        self.assertEqual(parse_due_date("غدًا", base), base + timedelta(days=1))
        self.assertEqual(parse_due_date("خلال أسبوع", base),
                         base + timedelta(days=7))
        self.assertEqual(parse_due_date("بتاريخ 2027-01-15", base),
                         date(2027, 1, 15))
        self.assertEqual(parse_due_date("خلال ثلاثة أيام", base),
                         base + timedelta(days=3))


class TestAuth(unittest.TestCase):
    def test_token_roundtrip_and_tamper(self):
        token = issue_token("secret", email="A@Example.com", role="عضو",
                            name="ريهام")
        claims = verify_token("secret", token)
        self.assertEqual(claims["email"], "a@example.com")
        self.assertEqual(claims["role"], "member")
        with self.assertRaises(TokenError):
            verify_token("other-secret", token)
        with self.assertRaises(TokenError):
            verify_token("secret", token[:-2] + "xx")
        expired = issue_token("secret", email="a@example.com", role="admin",
                              ttl_seconds=-1)
        with self.assertRaises(TokenError):
            verify_token("secret", expired)

    def test_demo_mode_open_admin(self):
        client = demo_client()
        health = client.get("/api/v1/health").json()
        self.assertEqual(set(health), {"ok", "status", "service",
                                       "name_ar", "tagline_ar"})
        status = client.get("/api/v1/system/status").json()
        self.assertFalse(status["auth_enabled"])
        self.assertTrue(status["demo_mode"])
        self.assertEqual(client.get("/api/v1/dashboard").status_code, 200)
        verify = client.post("/api/v1/auth/verify-code",
                             json={"email": "x@example.com", "code": "000000"})
        self.assertEqual(verify.json()["user"]["role"], "admin")

    def test_magic_code_flow_and_viewer_readonly(self):
        webhook = FakeWebhook()
        settings = Settings(_env_file=None, APP_SECRET="test-secret",
                            ADMIN_EMAILS="boss@munjiz-team.com", SEED_DEMO=True)
        store = Store(webhook=webhook)
        store.seed_demo()
        client = TestClient(create_app(settings, store))
        # No token -> 401 with Arabic message.
        denied = client.get("/api/v1/dashboard")
        self.assertEqual(denied.status_code, 401)
        self.assertIn("message_ar", denied.json())
        # Request + verify (member from people sheet).
        sent = client.post("/api/v1/auth/request-code",
                           json={"email": "reham@school.edu.sa"})
        self.assertTrue(sent.json()["sent"])
        bad = client.post("/api/v1/auth/verify-code",
                          json={"email": "reham@school.edu.sa", "code": "999999"})
        self.assertEqual(bad.status_code, 401)
        ok = client.post("/api/v1/auth/verify-code",
                         json={"email": "reham@school.edu.sa", "code": "123456"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["user"]["role"], "member")
        self.assertEqual(ok.json()["user"]["role_ar"], "عضو")
        headers = {"Authorization": f"Bearer {ok.json()['token']}"}
        self.assertEqual(client.get("/api/v1/dashboard", headers=headers)
                         .status_code, 200)
        # Member cannot delete (admin only).
        self.assertEqual(client.delete("/api/v1/tasks/TSK-0001", headers=headers)
                         .status_code, 403)
        # ADMIN_EMAILS always wins over the sheet role.
        admin = client.post("/api/v1/auth/verify-code",
                            json={"email": "boss@munjiz-team.com", "code": "123456"})
        self.assertEqual(admin.json()["user"]["role"], "admin")
        # Viewer token is read-only.
        viewer_token = issue_token("test-secret", email="v@example.com",
                                   role="viewer")
        vheaders = {"Authorization": f"Bearer {viewer_token}"}
        self.assertEqual(client.post("/api/v1/tasks", headers=vheaders, json={
            "title": "مهمة", "owner": "سارة"}).status_code, 403)


    def test_login_code_normalization(self):
        self.assertEqual(normalize_login_code("7 1 8 9 4 9"), "718949")
        self.assertEqual(normalize_login_code("718-949"), "718949")
        self.assertEqual(normalize_login_code("٧١٨٩٤٩"), "718949")
        self.assertEqual(normalize_login_code(" ٧١٨ ٩٤٩ "), "718949")
        self.assertEqual(normalize_login_code(""), "")
        self.assertEqual(normalize_login_code(None), "")

    def test_spaced_and_arabic_digit_codes_verify(self):
        webhook = FakeWebhook()  # accepts code "123456"
        settings = Settings(_env_file=None, APP_SECRET="test-secret",
                            ADMIN_EMAILS="boss@munjiz-team.com", SEED_DEMO=True)
        store = Store(webhook=webhook)
        store.seed_demo()
        client = TestClient(create_app(settings, store))
        for typed in ("1 2 3 4 5 6", "123-456", "١٢٣٤٥٦"):
            ok = client.post("/api/v1/auth/verify-code",
                             json={"email": "reham@school.edu.sa", "code": typed})
            self.assertEqual(ok.status_code, 200, typed)
        sent_codes = [p["code"] for a, p in webhook.calls
                      if a == "verify_login_code"]
        self.assertEqual(sent_codes, ["123456"] * 3)

    def test_webhook_invalid_code_returns_arabic_401(self):
        class RejectingWebhook(FakeWebhook):
            def call(self, action, **payload):
                if action == "verify_login_code":
                    raise WebhookError(
                        "Apps Script webhook error: invalid_code",
                        INVALID_CODE_MESSAGE_AR, status_code=401,
                        error_code="invalid_code")
                return super().call(action, **payload)

        settings = Settings(_env_file=None, APP_SECRET="test-secret",
                            ADMIN_EMAILS="boss@munjiz-team.com", SEED_DEMO=True)
        store = Store(webhook=RejectingWebhook())
        store.seed_demo()
        client = TestClient(create_app(settings, store),
                            raise_server_exceptions=False)
        bad = client.post("/api/v1/auth/verify-code",
                          json={"email": "reham@school.edu.sa", "code": "000000"})
        self.assertEqual(bad.status_code, 401)
        body = bad.json()
        self.assertEqual(body["message_ar"], INVALID_CODE_MESSAGE_AR)
        self.assertNotIn("invalid_code", body["message_ar"])
        self.assertEqual(body["error_code"], "INVALID_CODE")

    def test_webhook_client_maps_invalid_code_to_arabic_401(self):
        from unittest.mock import MagicMock, patch

        for error in ("invalid_code", "code_expired"):
            response = MagicMock(status_code=200)
            response.json.return_value = {"ok": False, "error": error}
            client_cm = MagicMock()
            client_cm.__enter__.return_value.post.return_value = response
            webhook = AppsScriptWebhook("https://example.invalid/exec", "tok")
            with patch("app.webhook.httpx.Client", return_value=client_cm):
                with self.assertRaises(WebhookError) as ctx:
                    webhook.call("verify_login_code",
                                 email="a@example.com", code="000000")
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertEqual(ctx.exception.message_ar, INVALID_CODE_MESSAGE_AR)
            self.assertEqual(ctx.exception.error_code, error)


class TestDashboardAndFlow(unittest.TestCase):
    def test_dashboard_math(self):
        store = Store()
        store.seed_demo()
        dash = dashboard_payload(store)
        kpis = dash["kpis"]
        self.assertEqual(kpis["total"], 18)
        self.assertEqual(kpis["done"], 3)
        self.assertEqual(kpis["overdue"], 3)
        self.assertEqual(kpis["today"], 3)
        self.assertAlmostEqual(kpis["completion_rate"], 16.7)
        self.assertEqual(sum(dash["by_status"].values()), 18)
        self.assertEqual({r["environment"] for r in dash["by_environment"]},
                         {"تعليم", "مبيعات", "حكومي"})
        self.assertTrue(all(t["is_overdue"] for t in dash["overdue_tasks"]))

    def test_meeting_analyze_approve_flow(self):
        client = demo_client()
        created = client.post("/api/v1/meetings", json={
            "title": "اجتماع اختبار", "date": date.today().isoformat(),
            "environment": "تعليم", "participants": ["ريهام مالك", "سارة العتيبي"],
            "transcript": "ريهام مالك: قرار: اعتماد الخطة.\n"
                          "ريهام مالك: المسؤول: سارة العتيبي عن إرسال الخطة غدًا، وهذا عاجل.\n"
                          "سارة العتيبي: خطر: تأخر الميزانية قد يؤجل التنفيذ."})
        self.assertEqual(created.status_code, 201)
        meeting_id = created.json()["id"]
        self.assertTrue(meeting_id.startswith("MTG-"))
        self.assertEqual(created.json()["status"], "مسودة")
        analysis = client.post(f"/api/v1/meetings/{meeting_id}/analyze").json()
        self.assertGreaterEqual(len(analysis["tasks"]), 1)
        self.assertEqual(analysis["tasks"][0]["owner"], "سارة العتيبي")
        self.assertEqual(analysis["tasks"][0]["priority"], "عالية")
        approved = client.post(f"/api/v1/meetings/{meeting_id}/approve", json={
            "summary": analysis["summary"], "decisions": analysis["decisions"],
            "tasks": analysis["tasks"], "risks": analysis["risks"]}).json()
        self.assertEqual(approved["status"], "معتمد")
        self.assertEqual(len(approved["tasks"]), 1)
        tasks = client.get("/api/v1/tasks", params={"q": "إرسال الخطة"}).json()
        self.assertEqual(len(tasks["tasks"]), 1)
        task_id = tasks["tasks"][0]["id"]
        patched = client.patch(f"/api/v1/tasks/{task_id}",
                               json={"status": "منجزة"}).json()
        self.assertEqual(patched["status"], "منجزة")
        self.assertTrue(patched["completed_at"])
        audit = client.get("/api/v1/audit").json()["entries"]
        actions = [e["action"] for e in audit]
        self.assertIn("اعتماد اجتماع", actions)
        self.assertIn("تغيير حالة مهمة", actions)

    def test_people_and_weekly(self):
        client = demo_client()
        people = client.get("/api/v1/people").json()["people"]
        self.assertGreaterEqual(len(people), 11)
        reham = next(p for p in people if p["name"] == "ريهام مالك")
        self.assertEqual(reham["role_ar"], "إدارة")
        weekly = client.get("/api/v1/reports/weekly").json()
        self.assertIn("week_label", weekly)
        self.assertTrue(weekly["highlights_ar"])
        self.assertEqual(len(weekly["overdue"]), 3)


class TestWebhookSync(unittest.TestCase):
    def test_write_through_and_sync(self):
        webhook = FakeWebhook()
        settings = Settings(_env_file=None, SEED_DEMO=False)
        store = Store(webhook=webhook)
        client = TestClient(create_app(settings, store))
        client.post("/api/v1/tasks", json={"title": "مهمة مزامنة",
                                           "owner": "سارة العتيبي"})
        actions = [a for a, _ in webhook.calls]
        self.assertIn("upsert_tasks", actions)
        self.assertEqual(len(webhook.sheet["tasks"]), 1)
        # A sheet-side record is pulled in on sync.
        webhook.sheet["tasks"].append({
            "id": "TSK-0099", "meeting_id": "", "title": "من الشيت",
            "owner": "خالد الشمري", "due_date": "2027-01-01",
            "priority": "عالية", "status": "جديدة", "environment": "تعليم",
            "updated_at": "2027-01-01"})
        result = client.post("/api/v1/sync").json()
        self.assertTrue(result["synced"])
        titles = [t["title"] for t in
                  client.get("/api/v1/tasks").json()["tasks"]]
        self.assertIn("من الشيت", titles)


class TestPdf(unittest.TestCase):
    def test_pdfs_render(self):
        client = demo_client()
        minutes = client.get("/api/v1/meetings/MTG-0001/minutes.pdf")
        self.assertEqual(minutes.status_code, 200)
        self.assertTrue(minutes.content.startswith(b"%PDF"))
        self.assertTrue(minutes.headers["x-report-number"].startswith("MNJ-"))
        weekly = client.get("/api/v1/reports/weekly.pdf")
        self.assertTrue(weekly.content.startswith(b"%PDF"))
        self.assertGreater(len(weekly.content), 10_000)

    def test_logo_and_direct_render(self):
        self.assertTrue(logo_png(64).startswith(b"\x89PNG"))
        seed = build_seed()
        pdf, number = minutes_pdf(seed["meetings"][0], [])
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertRegex(number, r"^MNJ-\d{8}-\d{4}$")
        pdf2, _ = weekly_pdf({"week_label": "أسبوع اختبار", "kpis": {},
                              "overdue": [], "by_person": [],
                              "by_environment": [], "decisions_recent": [],
                              "highlights_ar": ["نقطة"]})
        self.assertTrue(pdf2.startswith(b"%PDF"))


class TestSecurityGate(unittest.TestCase):
    def test_api_key_gate(self):
        settings = Settings(_env_file=None, APP_API_KEY="gate-key")
        client = TestClient(create_app(settings, Store()))
        denied = client.post("/api/v1/tasks", json={"title": "مهمة"})
        self.assertEqual(denied.status_code, 401)
        allowed = client.post("/api/v1/tasks", json={"title": "مهمة"},
                              headers={"X-API-Key": "gate-key"})
        self.assertEqual(allowed.status_code, 201)
        # Reads stay open in demo mode.
        self.assertEqual(client.get("/api/v1/dashboard").status_code, 200)


if __name__ == "__main__":
    unittest.main()
