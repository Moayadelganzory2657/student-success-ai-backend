"""مُنجِز wave-2 tests: ingestion, integrations, task depth, coach.

All offline: no Gemini key (deterministic fallback), Notion/outbound in
test mode unless a fake transport is monkeypatched in.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402
from app.wave2 import (next_recurrence_date, normalize_transcript,  # noqa: E402
                       parse_eml, parse_pasted_email, polish_fallback,
                       validate_attachment_url)


def demo_client(settings: Settings | None = None,
                store: Store | None = None) -> TestClient:
    return TestClient(create_app(settings or Settings(_env_file=None),
                                 store or Store()))


class FakeWebhook:
    def __init__(self, events=None):
        self.calls = []
        self.events = events or []

    def call(self, action, **payload):
        self.calls.append((action, payload))
        if action == "get_calendar_events":
            return {"ok": True, "events": list(self.events)}
        if action.startswith("get_"):
            return {"ok": True, action.removeprefix("get_"): []}
        return {"ok": True, "inserted": 1, "updated": 0, "sent": 1,
                "created": 0}


EML = (b"From: Sara <sara@example.com>\r\n"
       b"Subject: =?utf-8?b?2KrZitiv2YrYqQ==?=\r\n"
       b"Date: Sun, 27 Dec 2026 10:00:00 +0200\r\n"
       b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
       + "يتولى محمد فathy إعداد التقرير قبل الخميس.\n"
         "قررنا اعتماد خطة الإطلاق.\n-- \nسارة".encode("utf-8"))


class TestEmailIngest(unittest.TestCase):
    def test_parse_eml(self):
        parsed = parse_eml(EML)
        self.assertEqual(parsed["from_email"], "sara@example.com")
        self.assertEqual(parsed["date"], "2026-12-27")
        self.assertIn("إعداد التقرير", parsed["body"])
        self.assertNotIn("سارة\n", parsed["body"].split("--")[0][-10:])

    def test_parse_pasted_forwarded(self):
        parsed = parse_pasted_email(
            "---------- Forwarded message ---------\n"
            "From: أحمد <a@example.com>\nالموضوع: متابعة\n"
            "التاريخ: 2026-12-26\n\nيتولى خالد مراجعة العقد غدًا.")
        self.assertEqual(parsed["subject"], "متابعة")
        self.assertEqual(parsed["date"], "2026-12-26")
        self.assertIn("مراجعة العقد", parsed["body"])

    def test_ingest_and_approve_creates_tasks_source_email(self):
        client = demo_client()
        before = len(client.get("/api/v1/tasks").json()["tasks"])
        res = client.post("/api/v1/ingest/email", json={
            "eml_base64": base64.b64encode(EML).decode(),
            "environment": "تعليم"})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["source"], "بريد")
        self.assertGreaterEqual(len(data["tasks"]), 1)
        self.assertEqual(data["tasks"][0]["source"], "بريد")
        # draft only: nothing created before approve
        self.assertEqual(len(client.get("/api/v1/tasks").json()["tasks"]),
                         before)
        approved = client.post("/api/v1/ingest/email/approve",
                               json={"draft_id": data["draft_id"]})
        self.assertEqual(approved.status_code, 201, approved.text)
        created = approved.json()["created"]
        self.assertGreaterEqual(len(created), 1)
        self.assertEqual(created[0]["source"], "بريد")
        self.assertEqual(created[0]["environment"], "تعليم")

    def test_ingest_raw_text_and_validation(self):
        client = demo_client()
        res = client.post("/api/v1/ingest/email", json={
            "raw_text": "Subject: خطة\n\nيتولى عمر تجهيز العرض خلال أسبوع."})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertGreaterEqual(len(res.json()["tasks"]), 1)
        self.assertEqual(client.post("/api/v1/ingest/email",
                                     json={}).status_code, 422)
        self.assertEqual(client.post(
            "/api/v1/ingest/email",
            json={"eml_base64": "!!!not-base64!!!"}).status_code, 422)


class TestTranscriptIngest(unittest.TestCase):
    def test_fireflies_avoma_plain_detection(self):
        ff = normalize_transcript({"title": "اجتماع", "sentences": [
            {"speaker_name": "سارة", "text": "نبدأ الآن", "start_time": 0},
            {"speaker_name": "أحمد", "text": "سأتولى التقرير غدًا"}]})
        self.assertEqual(ff["format"], "fireflies")
        self.assertEqual(ff["speakers"], ["سارة", "أحمد"])
        av = normalize_transcript({"transcript": [
            {"speaker": {"name": "ليلى"}, "text": "قررنا الإطلاق"}]})
        self.assertEqual(av["format"], "avoma")
        self.assertEqual(av["speakers"], ["ليلى"])
        plain = normalize_transcript("سارة: مرحبًا\nأحمد: يتولى خالد العرض غدًا")
        self.assertEqual(plain["format"], "plain")
        self.assertEqual(plain["speakers"], ["سارة", "أحمد"])

    def test_ingest_transcript_endpoint_and_approve(self):
        client = demo_client()
        res = client.post("/api/v1/ingest/transcript", json={"content": {
            "sentences": [{"speaker_name": "سارة",
                           "text": "يتولى أحمد إعداد التقرير قبل الخميس."}]},
            "environment": "مبيعات"})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["format"], "fireflies")
        self.assertIn("سارة:", data["transcript"])
        approved = client.post("/api/v1/ingest/transcript/approve", json={
            "draft_id": data["draft_id"],
            "meeting_title": "اجتماع مستورد"})
        self.assertEqual(approved.status_code, 201, approved.text)
        self.assertTrue(approved.json()["meeting_id"])
        self.assertEqual(approved.json()["created"][0]["source"],
                         "تفريغ اجتماع")


class TestNotionAndDeck(unittest.TestCase):
    def test_notion_csv_json_push_test_mode(self):
        client = demo_client()
        csv_res = client.get("/api/v1/export/notion.csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("الاسم,الحالة,المسؤول", csv_res.text)
        json_res = client.get("/api/v1/export/notion.json").json()
        self.assertGreater(json_res["count"], 0)
        self.assertIn("الاسم", json_res["tasks"][0])
        push = client.post("/api/v1/integrations/notion/push").json()
        self.assertTrue(push["test_mode"])
        self.assertEqual(push["pushed"], 0)

    def test_notion_push_never_leaks_token(self):
        settings = Settings(_env_file=None, NOTION_TOKEN="secret-token-xyz",
                            NOTION_DATABASE_ID="db123")
        client = demo_client(settings)

        class Resp:
            status_code = 200

        with patch("app.wave2.httpx.post", return_value=Resp()) as mocked:
            push = client.post("/api/v1/integrations/notion/push")
        self.assertEqual(push.status_code, 200)
        self.assertGreater(push.json()["pushed"], 0)
        self.assertNotIn("secret-token-xyz", push.text)
        self.assertEqual(
            mocked.call_args.kwargs["headers"]["Authorization"],
            "Bearer secret-token-xyz")

    def test_deck_md_slides_html_pptx(self):
        client = demo_client()
        deck = client.get("/api/v1/export/deck.md")
        self.assertEqual(deck.status_code, 200)
        self.assertIn("# مُنجِز", deck.text)
        self.assertIn("\n---\n", deck.text)
        slides = client.get("/api/v1/export/slides.html")
        self.assertIn('dir="rtl"', slides.text)
        self.assertIn("@media print", slides.text)
        pptx = client.get("/api/v1/export/deck.pptx")
        self.assertEqual(pptx.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(pptx.content)) as zf:
            names = zf.namelist()
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("ppt/presentation.xml", names)
            slide_names = [n for n in names
                           if n.startswith("ppt/slides/slide")]
            self.assertGreaterEqual(len(slide_names), 4)
            for name in names:
                if name.endswith(".xml") or name.endswith(".rels"):
                    ElementTree.fromstring(zf.read(name))  # well-formed


class TestPolish(unittest.TestCase):
    def test_fallback_tones(self):
        formal = polish_fallback("أرسل التقرير .", "رسمي")
        self.assertIn("تحية طيبة وبعد", formal["polished"])
        self.assertFalse(formal["ai_used"])
        brief = polish_fallback("يعني أرسل التقرير بصراحة اليوم.", "مختصر")
        self.assertNotIn("يعني", brief["polished"])
        firm = polish_fallback("أرسل التقرير", "حازم")
        self.assertIn("تأكيد الاستلام", firm["polished"])

    def test_polish_endpoint(self):
        client = demo_client()
        res = client.post("/api/v1/ai/polish",
                          json={"text": "مرحبا  بالفريق .", "tone": "ودي"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn("changes", res.json())


class TestCalendarImport(unittest.TestCase):
    def test_demo_mode_without_webhook(self):
        res = demo_client().post("/api/v1/calendar/import", json={}).json()
        self.assertTrue(res["demo"])
        self.assertEqual(res["imported"], 0)

    def test_import_dedupes(self):
        events = [{"id": "ev1", "title": "اجتماع أسبوعي",
                   "start": "2026-12-28T09:00:00+02:00",
                   "end": "2026-12-28T10:00:00+02:00",
                   "attendees_count": 4},
                  {"id": "ev1", "title": "اجتماع أسبوعي",
                   "start": "2026-12-28T09:00:00+02:00",
                   "end": "2026-12-28T10:00:00+02:00",
                   "attendees_count": 4}]
        store = Store(webhook=FakeWebhook(events))
        client = demo_client(store=store)
        res = client.post("/api/v1/calendar/import",
                          json={"days": 14}).json()
        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["meetings"][0]["source"], "تقويم")
        self.assertEqual(res["meetings"][0]["status"], "مسودة")
        again = client.post("/api/v1/calendar/import", json={}).json()
        self.assertEqual(again["imported"], 0)


class TestOutboundWebhook(unittest.TestCase):
    def test_test_mode_log_and_events(self):
        client = demo_client()
        task = client.post("/api/v1/tasks",
                           json={"title": "مهمة ويب هوك"}).json()
        client.patch(f"/api/v1/tasks/{task['id']}",
                     json={"status": "منجزة"})
        test = client.post("/api/v1/integrations/webhook/test").json()
        self.assertTrue(test["test_mode"])
        log = client.get("/api/v1/integrations/webhook/log").json()
        events = [e["event"] for e in log["entries"]]
        self.assertIn("task.created", events)
        self.assertIn("task.completed", events)
        self.assertIn("webhook.test", events)
        self.assertFalse(log["configured"])

    def test_overdue_scan_dedupes(self):
        client = demo_client()
        first = client.post(
            "/api/v1/integrations/webhook/scan-overdue").json()
        self.assertGreaterEqual(first["emitted"], 1)
        second = client.post(
            "/api/v1/integrations/webhook/scan-overdue").json()
        self.assertEqual(second["emitted"], 0)

    def test_real_delivery_payload(self):
        settings = Settings(
            _env_file=None,
            OUTBOUND_WEBHOOK_URL="https://hook.example.com/catch")
        client = demo_client(settings)

        class Resp:
            status_code = 200

        with patch("app.wave2.httpx.post", return_value=Resp()) as mocked:
            client.post("/api/v1/tasks", json={"title": "مهمة مرسلة"})
        payload = mocked.call_args.kwargs["json"]
        self.assertEqual(payload["event"], "task.created")
        self.assertEqual(payload["task"]["title"], "مهمة مرسلة")
        self.assertNotIn("comments", payload["task"])


class TestTaskDepth(unittest.TestCase):
    def test_recurrence_dates(self):
        self.assertEqual(next_recurrence_date(date(2026, 1, 31), "شهري"),
                         date(2026, 2, 28))
        self.assertEqual(next_recurrence_date(date(2026, 12, 27), "أسبوعي"),
                         date(2027, 1, 3))
        self.assertEqual(next_recurrence_date(date(2026, 12, 27), "يومي"),
                         date(2026, 12, 28))

    def test_blocked_complete_arabic_error_then_recurring_spawn(self):
        client = demo_client()
        blocker = client.post("/api/v1/tasks",
                              json={"title": "المهمة الحاجبة"}).json()
        due = (date.today() + timedelta(days=3)).isoformat()
        task = client.post("/api/v1/tasks", json={
            "title": "مهمة أسبوعية محجوبة", "due_date": due,
            "recurrence": "أسبوعي", "blocked_by": [blocker["id"]]}).json()
        blocked = client.patch(f"/api/v1/tasks/{task['id']}",
                               json={"status": "منجزة"})
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("الحاجبة", blocked.json()["message_ar"])
        detail = client.get(f"/api/v1/tasks/{task['id']}").json()
        self.assertTrue(detail["is_blocked"])
        client.patch(f"/api/v1/tasks/{blocker['id']}",
                     json={"status": "منجزة"})
        done = client.patch(f"/api/v1/tasks/{task['id']}",
                            json={"status": "منجزة"})
        self.assertEqual(done.status_code, 200, done.text)
        nxt = done.json()["next_occurrence"]
        self.assertEqual(nxt["status"], "جديدة")
        self.assertEqual(nxt["recurrence"], "أسبوعي")
        self.assertEqual(
            nxt["due_date"],
            (date.today() + timedelta(days=10)).isoformat())

    def test_dependency_validation_and_cycle(self):
        client = demo_client()
        a = client.post("/api/v1/tasks", json={"title": "مهمة أ"}).json()
        b = client.post("/api/v1/tasks", json={
            "title": "مهمة ب", "blocked_by": [a["id"]]}).json()
        cycle = client.patch(f"/api/v1/tasks/{a['id']}",
                             json={"blocked_by": [b["id"]]})
        self.assertEqual(cycle.status_code, 422)
        unknown = client.post("/api/v1/tasks", json={
            "title": "مهمة ج", "blocked_by": ["TSK-9999"]})
        self.assertEqual(unknown.status_code, 422)

    def test_comments_subtasks_activity_attachments(self):
        client = demo_client()
        task = client.post("/api/v1/tasks",
                           json={"title": "مهمة أم"}).json()
        comment = client.post(f"/api/v1/tasks/{task['id']}/comments",
                              json={"text": "بدأ التنفيذ"})
        self.assertEqual(comment.status_code, 201)
        comments = client.get(f"/api/v1/tasks/{task['id']}/comments").json()
        self.assertEqual(len(comments["comments"]), 1)
        sub = client.post(f"/api/v1/tasks/{task['id']}/subtasks",
                          json={"title": "مهمة فرعية"})
        self.assertEqual(sub.status_code, 201, sub.text)
        self.assertEqual(sub.json()["parent_task_id"], task["id"])
        subs = client.get(f"/api/v1/tasks/{task['id']}/subtasks").json()
        self.assertEqual(subs["total"], 1)
        activity = client.get(f"/api/v1/tasks/{task['id']}/activity").json()
        actions = [a["action"] for a in activity["activity"]]
        self.assertIn("تعليق", actions)
        self.assertIn("إضافة مهمة فرعية", actions)
        bad = client.post(f"/api/v1/tasks/{task['id']}/attachments",
                          json={"url": "http://example.com/file"})
        self.assertEqual(bad.status_code, 422)
        good = client.post(
            f"/api/v1/tasks/{task['id']}/attachments",
            json={"url": "https://drive.google.com/file/d/abc",
                  "label": "المستند"})
        self.assertEqual(good.status_code, 201, good.text)
        self.assertEqual(good.json()["attachment"]["kind"], "Google Drive")
        meetings = client.get("/api/v1/meetings").json()["meetings"]
        m_attach = client.post(
            f"/api/v1/meetings/{meetings[0]['id']}/attachments",
            json={"url": "https://example.com/minutes.pdf"})
        self.assertEqual(m_attach.status_code, 201, m_attach.text)

    def test_validate_attachment_url(self):
        self.assertIsNone(validate_attachment_url("javascript:alert(1)"))
        self.assertIsNone(validate_attachment_url("http://x.example/a"))
        self.assertEqual(
            validate_attachment_url("https://docs.google.com/d/1")["kind"],
            "Google Drive")


class TestInvitesOnboarding(unittest.TestCase):
    def test_invite_lifecycle_accept_on_login(self):
        client = demo_client()
        invite = client.post("/api/v1/invites", json={
            "email": "New@Company.com", "role": "member",
            "environment": "تعليم"})
        self.assertEqual(invite.status_code, 201, invite.text)
        self.assertEqual(invite.json()["status"], "قيد الانتظار")
        dup = client.post("/api/v1/invites",
                          json={"email": "new@company.com"})
        self.assertTrue(dup.json()["duplicate"])
        pending = client.get("/api/v1/invites").json()
        self.assertEqual(pending["pending"], 1)
        # demo verify-code hook accepts the matching invite
        client.post("/api/v1/auth/verify-code",
                    json={"email": "new@company.com", "code": "123456"})
        after = client.get("/api/v1/invites").json()
        self.assertEqual(after["pending"], 0)
        self.assertEqual(after["invites"][0]["status"], "مقبولة")
        people = client.get("/api/v1/people").json()["people"]
        self.assertTrue(any(p["email"] == "new@company.com"
                            and p["environment"] == "تعليم"
                            for p in people))

    def test_onboarding_checklist(self):
        client = demo_client()
        board = client.get("/api/v1/onboarding").json()
        self.assertEqual(board["total"], 6)
        done = client.post(
            "/api/v1/onboarding/review_dashboard/complete").json()
        item = [i for i in done["items"]
                if i["key"] == "review_dashboard"][0]
        self.assertTrue(item["done"])
        self.assertEqual(client.post(
            "/api/v1/onboarding/nope/complete").status_code, 404)


class TestReportsCoachSchedule(unittest.TestCase):
    def test_advanced_report(self):
        data = demo_client().get("/api/v1/reports/advanced").json()
        self.assertIn("by_environment", data)
        self.assertIn("by_person", data)
        self.assertIn("by_month", data)
        self.assertIn("month_comparison", data)
        self.assertGreater(data["totals"]["tasks"], 0)
        env = data["by_environment"][0]
        self.assertIn("completion_rate", env)
        self.assertIn("avg_cycle_days", env)

    def test_agenda_effectiveness_follow_up(self):
        client = demo_client()
        agenda = client.post("/api/v1/ai/agenda", json={
            "topic": "إطلاق المنتج", "attendees": ["سارة", "أحمد"],
            "duration": 60}).json()
        self.assertFalse(agenda["ai_used"])
        self.assertEqual(sum(i["minutes"] for i in agenda["items"]), 60)
        meeting = client.get("/api/v1/meetings").json()["meetings"][0]
        eff = client.get(
            f"/api/v1/meetings/{meeting['id']}/effectiveness").json()
        self.assertGreaterEqual(eff["score"], 0)
        self.assertLessEqual(eff["score"], 100)
        self.assertIn("checks", eff)
        follow = client.post(
            f"/api/v1/meetings/{meeting['id']}/follow-up-email",
            json={"tone": "رسمي"}).json()
        self.assertIn("محضر ومتابعة", follow["subject"])
        self.assertIn("المهام", follow["body"])

    def test_schedule_apply_explicit_and_suggested(self):
        client = demo_client()
        task = client.post("/api/v1/tasks",
                           json={"title": "مهمة تركيز"}).json()
        applied = client.post("/api/v1/schedule/apply", json={
            "suggestions": [{"task_id": task["id"], "date": "2026-12-28",
                             "start": "09:00", "end": "10:30"},
                            {"task_id": "TSK-9999", "date": "2026-12-28",
                             "start": "09:00", "end": "10:30"}]}).json()
        self.assertEqual(applied["count"], 1)
        self.assertEqual(applied["skipped"], ["TSK-9999"])
        detail = client.get(f"/api/v1/tasks/{task['id']}").json()
        self.assertEqual(detail["focus_block"]["date"], "2026-12-28")
        suggested = client.post("/api/v1/schedule/apply", json={}).json()
        self.assertGreaterEqual(suggested["count"], 1)

    def test_health_flags_no_secrets(self):
        settings = Settings(_env_file=None, NOTION_TOKEN="t",
                            NOTION_DATABASE_ID="d",
                            OUTBOUND_WEBHOOK_URL="https://h.example/x")
        client = demo_client(settings)
        health = client.get("/api/v1/health").json()
        self.assertNotIn("notion_configured", health)  # public = minimal
        status = client.get("/api/v1/system/status").json()
        self.assertTrue(status["notion_configured"])
        self.assertTrue(status["outbound_webhook_configured"])
        self.assertNotIn("h.example", json.dumps(status))


if __name__ == "__main__":
    unittest.main()
