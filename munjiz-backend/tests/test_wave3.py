"""مُنجِز wave-3 tests: Google suite + two-way sheet sync.

All offline: no Gemini key (deterministic insights), Apps Script webhook
is a fake, Google Chat unset = test mode unless httpx is monkeypatched.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.google_wave3 import parse_meet_transcript  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402
from app.webhook import WebhookError  # noqa: E402


class FakeWebhook:
    """Records calls; per-action canned responses / failures."""

    def __init__(self, responses=None, fail_actions=()):
        self.calls = []
        self.responses = responses or {}
        self.fail_actions = set(fail_actions)

    def call(self, action, **payload):
        self.calls.append((action, payload))
        if action in self.fail_actions:
            raise WebhookError(f"Apps Script webhook error: {action}",
                               "فشلت مزامنة جداول البيانات.",
                               error_code="unknown_action")
        if action in self.responses:
            return {"ok": True, **self.responses[action]}
        if action.startswith("get_"):
            return {"ok": True, action.removeprefix("get_"): []}
        return {"ok": True, "inserted": 1, "updated": 0}

    def actions(self):
        return [a for a, _ in self.calls]


def demo_client(settings=None, store=None) -> TestClient:
    return TestClient(create_app(settings or Settings(_env_file=None),
                                 store or Store()))


def webhook_client(webhook, settings=None):
    store = Store(webhook=webhook)
    store.seed_demo()
    client = TestClient(create_app(settings or Settings(_env_file=None),
                                   store))
    return client, store


class TestStatusAndPrompts(unittest.TestCase):
    def test_status_shape_and_env_urls(self):
        settings = Settings(
            _env_file=None, GOOGLE_FORM_URL="https://forms.gle/abc",
            GOOGLE_DRIVE_FOLDER_URL="https://drive.google.com/drive/folders/x",
            GOOGLE_CHAT_WEBHOOK_URL="https://chat.googleapis.com/v1/spaces/s"
                                    "/messages?key=SECRET&token=SECRET")
        data = demo_client(settings).get("/api/v1/google/status").json()
        self.assertFalse(data["gemini_configured"])
        self.assertEqual(data["model"], "gemini-3.5-flash-lite")
        self.assertEqual(data["ai_studio_url"], "https://aistudio.google.com/")
        self.assertEqual(data["notebooklm_url"],
                         "https://notebooklm.google.com/")
        self.assertFalse(data["webhook_configured"])
        self.assertTrue(data["chat_configured"])
        self.assertEqual(data["form_url"], "https://forms.gle/abc")
        self.assertIn("drive.google.com", data["drive_folder_url"])
        # The secret-bearing Chat URL is never returned.
        self.assertNotIn("SECRET", json.dumps(data))

    def test_prompt_library(self):
        data = demo_client().get("/api/v1/google/prompt-library").json()
        self.assertGreaterEqual(data["count"], 6)
        tools = {p["tool"] for p in data["prompts"]}
        self.assertEqual(tools, {"AI Studio", "Gemini", "NotebookLM"})
        for prompt in data["prompts"]:
            for key in ("id", "title_ar", "tool", "prompt", "usage_ar"):
                self.assertTrue(prompt[key], (prompt, key))


class TestInsights(unittest.TestCase):
    def _meeting_id(self, client):
        return client.get("/api/v1/meetings").json()["meetings"][0]["id"]

    def test_fallback_bilingual_both(self):
        client = demo_client()
        res = client.post("/api/v1/google/meeting-insights", json={
            "meeting_id": self._meeting_id(client), "lang": "both"})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertFalse(data["ai_used"])
        self.assertTrue(data["summary_ar"])
        self.assertTrue(data["summary_en"])
        self.assertTrue(data["decisions"])
        self.assertTrue(data["decisions"][0]["text_ar"])
        self.assertTrue(data["next_actions"])
        self.assertIn("label_ar", data["sentiment"])
        self.assertIn("energy_ar", data["sentiment"])
        self.assertEqual(len(data["cards"]), 5)
        if data["risks"]:
            self.assertTrue(data["risks"][0]["explanation_ar"])

    def test_lang_toggle_ar_and_en(self):
        client = demo_client()
        mid = self._meeting_id(client)
        ar = client.post("/api/v1/google/meeting-insights",
                         json={"meeting_id": mid, "lang": "ar"}).json()
        self.assertTrue(ar["summary_ar"])
        self.assertEqual(ar["summary_en"], "")
        self.assertEqual(ar["cards"][0]["body_en"], "")
        en = client.post("/api/v1/google/meeting-insights",
                         json={"meeting_id": mid, "lang": "en"}).json()
        self.assertEqual(en["summary_ar"], "")
        self.assertTrue(en["summary_en"])
        self.assertEqual(en["cards"][0]["body_ar"], "")
        # Decisions stay visible in English mode (original text fallback).
        self.assertTrue(en["decisions"][0]["text_en"])

    def test_insights_validation_and_404(self):
        client = demo_client()
        self.assertEqual(client.post(
            "/api/v1/google/meeting-insights",
            json={"meeting_id": "MTG-9999"}).status_code, 404)
        self.assertEqual(client.post(
            "/api/v1/google/meeting-insights",
            json={"meeting_id": self._meeting_id(client),
                  "lang": "fr"}).status_code, 422)

    def test_gemini_insights_when_key_set(self):
        settings = Settings(_env_file=None, GEMINI_API_KEY="test-key")
        client = demo_client(settings)
        payload = json.dumps({
            "summary_ar": "ملخص Gemini", "summary_en": "Gemini summary",
            "decisions": [{"text_ar": "قرار", "text_en": "Decision"}],
            "risks": [{"title_ar": "خطر", "title_en": "Risk",
                       "explanation_ar": "شرح", "explanation_en": "Why",
                       "severity": "عالية"}],
            "next_actions": [{"title_ar": "خطوة", "title_en": "Step",
                              "owner": "سارة", "due_date": "2026-12-30"}],
            "sentiment": {"label_ar": "إيجابية", "label_en": "positive",
                          "score": 0.5, "energy_ar": "عالية",
                          "energy_en": "high"}})
        with patch("app.google_wave3.gemini_text", return_value=payload):
            data = client.post("/api/v1/google/meeting-insights", json={
                "meeting_id": self._meeting_id(client),
                "lang": "both"}).json()
        self.assertTrue(data["ai_used"])
        self.assertEqual(data["summary_en"], "Gemini summary")
        self.assertEqual(data["risks"][0]["explanation_en"], "Why")


class TestNotebookLmPack(unittest.TestCase):
    def test_zip_contents_and_no_emails(self):
        client = demo_client()
        # Plant an email in a transcript: the pack must redact it.
        created = client.post("/api/v1/meetings", json={
            "title": "اجتماع بريد", "participants": ["سارة"],
            "transcript": "سارة: راسلني على sara.secret@example.com غدًا."})
        self.assertEqual(created.status_code, 201, created.text)
        res = client.get("/api/v1/google/notebooklm-pack")
        self.assertEqual(res.status_code, 200)
        self.assertIn("zip", res.headers["content-type"])
        archive = zipfile.ZipFile(io.BytesIO(res.content))
        self.assertEqual(
            set(archive.namelist()),
            {"README.md", "meetings.md", "decisions.md", "tasks.md",
             "people-summary.md"})
        for name in archive.namelist():
            content = archive.read(name).decode("utf-8")
            self.assertNotIn("@example.com", content, name)
            self.assertNotIn("sara.secret", content, name)
        self.assertIn("القرارات",
                      archive.read("decisions.md").decode("utf-8"))
        self.assertIn("TSK-", archive.read("tasks.md").decode("utf-8"))


class TestDocsFallback(unittest.TestCase):
    def test_minutes_and_weekly_fallback_without_webhook(self):
        client = demo_client()
        mid = client.get("/api/v1/meetings").json()["meetings"][0]["id"]
        res = client.post("/api/v1/google/docs/minutes",
                          json={"meeting_id": mid})
        self.assertEqual(res.status_code, 503, res.text)
        data = res.json()
        self.assertFalse(data["ok"])
        self.assertIn("محضر اجتماع", data["fallback_markdown"])
        self.assertIn("القرارات", data["fallback_markdown"])
        self.assertTrue(data["message_ar"])

        weekly = client.post("/api/v1/google/docs/weekly-report")
        self.assertEqual(weekly.status_code, 503)
        self.assertIn("التقرير الأسبوعي",
                      weekly.json()["fallback_markdown"])

    def test_docs_success_via_webhook(self):
        webhook = FakeWebhook(responses={
            "create_minutes_doc": {
                "doc_url": "https://docs.google.com/document/d/abc"},
            "create_weekly_report_doc": {
                "doc_url": "https://docs.google.com/document/d/xyz"}})
        client, store = webhook_client(webhook)
        mid = next(iter(store.meetings))
        res = client.post("/api/v1/google/docs/minutes",
                          json={"meeting_id": mid})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["ok"])
        self.assertIn("/d/abc", res.json()["doc_url"])
        action, payload = [c for c in webhook.calls
                           if c[0] == "create_minutes_doc"][0]
        self.assertEqual(payload["meeting"]["id"], mid)
        self.assertIn("tasks", payload)
        self.assertIn("decisions", payload)
        weekly = client.post("/api/v1/google/docs/weekly-report")
        self.assertIn("/d/xyz", weekly.json()["doc_url"])

    def test_docs_webhook_failure_still_fallback(self):
        webhook = FakeWebhook(fail_actions={"create_minutes_doc"})
        client, store = webhook_client(webhook)
        res = client.post("/api/v1/google/docs/minutes",
                          json={"meeting_id": next(iter(store.meetings))})
        self.assertEqual(res.status_code, 503)
        self.assertFalse(res.json()["ok"])
        self.assertIn("fallback_markdown", res.json())


class TestDrive(unittest.TestCase):
    def _upload(self, client, **overrides):
        body = {"filename": "report.pdf", "mime_type": "application/pdf",
                "content_base64": base64.b64encode(b"%PDF-fake").decode()}
        body.update(overrides)
        return client.post("/api/v1/google/drive/upload", json=body)

    def test_upload_attach_to_task_and_meeting(self):
        webhook = FakeWebhook(responses={"drive_upload": {
            "file_id": "F1",
            "url": "https://drive.google.com/file/d/F1/view"}})
        client, store = webhook_client(webhook)
        task_id = next(iter(store.tasks))
        res = self._upload(client, task_id=task_id)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["attached_to"], f"task:{task_id}")
        attachments = store.tasks[task_id]["attachments"]
        self.assertEqual(attachments[-1]["url"],
                         "https://drive.google.com/file/d/F1/view")
        self.assertEqual(attachments[-1]["kind"], "Google Drive")
        self.assertIn("upsert_tasks", webhook.actions())

        meeting_id = next(iter(store.meetings))
        res = self._upload(client, meeting_id=meeting_id)
        self.assertEqual(res.json()["attached_to"],
                         f"meeting:{meeting_id}")
        self.assertTrue(store.meetings[meeting_id]["attachments"])

    def test_upload_rejects_mime_size_and_bad_base64(self):
        webhook = FakeWebhook()
        client, _store = webhook_client(webhook)
        self.assertEqual(self._upload(
            client, mime_type="application/x-msdownload").status_code, 422)
        big = base64.b64encode(b"\0" * (5 * 1024 * 1024 + 1)).decode()
        res = self._upload(client, content_base64=big)
        self.assertEqual(res.status_code, 413, res.text[:200])
        self.assertEqual(self._upload(
            client, content_base64="!!!not-base64!!!").status_code, 422)
        self.assertEqual(self._upload(
            client, task_id="TSK-9999").status_code, 404)
        self.assertNotIn("drive_upload", webhook.actions())

    def test_upload_without_webhook_503_and_files_empty_note(self):
        client = demo_client()
        self.assertEqual(self._upload(client).status_code, 503)
        data = client.get("/api/v1/google/drive/files").json()
        self.assertEqual(data["files"], [])
        self.assertFalse(data["configured"])
        self.assertTrue(data["note_ar"])

    def test_drive_files_via_webhook(self):
        webhook = FakeWebhook(responses={"drive_list": {"files": [
            {"id": "F1", "name": "report.pdf",
             "url": "https://drive.google.com/file/d/F1/view"}]}})
        client, _store = webhook_client(webhook)
        data = client.get("/api/v1/google/drive/files").json()
        self.assertTrue(data["configured"])
        self.assertEqual(data["files"][0]["name"], "report.pdf")


class TestFormsAndGoogleTasks(unittest.TestCase):
    def test_forms_create_and_config(self):
        webhook = FakeWebhook(responses={
            "create_intake_form": {
                "form_url": "https://forms.gle/new",
                "edit_url": "https://docs.google.com/forms/d/e/edit"},
            "get_intake_form": {"form_url": "https://forms.gle/existing",
                                "edit_url": ""}})
        client, _store = webhook_client(webhook)
        created = client.post("/api/v1/google/forms/create",
                              json={"title": "إدخال مهمة"})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["form_url"], "https://forms.gle/new")
        self.assertTrue(created.json()["edit_url"])
        config = client.get("/api/v1/google/forms/config").json()
        self.assertEqual(config["source"], "webhook")
        self.assertEqual(config["form_url"], "https://forms.gle/existing")

    def test_forms_config_env_wins_and_none(self):
        settings = Settings(_env_file=None,
                            GOOGLE_FORM_URL="https://forms.gle/env")
        config = demo_client(settings).get(
            "/api/v1/google/forms/config").json()
        self.assertEqual((config["source"], config["form_url"]),
                         ("env", "https://forms.gle/env"))
        none = demo_client().get("/api/v1/google/forms/config").json()
        self.assertFalse(none["configured"])
        self.assertEqual(demo_client().post(
            "/api/v1/google/forms/create", json={}).status_code, 503)

    def test_google_tasks_sync_success_and_enable_step(self):
        webhook = FakeWebhook(responses={
            "sync_google_tasks": {"created": 3, "updated": 1}})
        client, store = webhook_client(webhook)
        res = client.post("/api/v1/google/tasks/sync")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["ok"])
        self.assertEqual(res.json()["created"], 3)
        _action, payload = [c for c in webhook.calls
                            if c[0] == "sync_google_tasks"][0]
        self.assertTrue(payload["tasks"])
        self.assertTrue(all(t["status"] not in ("منجزة", "ملغاة")
                            for t in payload["tasks"]))

        failing = FakeWebhook(fail_actions={"sync_google_tasks"})
        client2, _ = webhook_client(failing)
        res2 = client2.post("/api/v1/google/tasks/sync")
        self.assertEqual(res2.status_code, 502)
        self.assertFalse(res2.json()["ok"])
        self.assertIn("Google Tasks API", res2.json()["enable_step_ar"])

        res3 = demo_client().post("/api/v1/google/tasks/sync")
        self.assertEqual(res3.status_code, 503)
        self.assertIn("enable_step_ar", res3.json())


MEET_TEXT = """اجتماع متابعة أسبوعي
[00:00:12] ريهام مالك: صباح الخير، نراجع جدول الاختبارات اليوم.
سارة العتيبي (00:01:05): الجدول جاهز بعد مراجعة القاعات.
خالد الشمري
00:02:30
صيانة التكييف تحتاج ثلاثة عروض.
ريهام مالك: يتولى خالد الشمري طلب ثلاثة عروض لصيانة التكييف خلال أسبوع.
قرار: اعتماد جدول الاختبارات النهائي قبل الخميس.
John Smith: I will send the updated report tomorrow."""


class TestMeetImport(unittest.TestCase):
    def test_parser_formats(self):
        parsed = parse_meet_transcript(MEET_TEXT)
        self.assertEqual(parsed["speakers"],
                         ["ريهام مالك", "سارة العتيبي", "خالد الشمري",
                          "John Smith"])
        self.assertIn("ريهام مالك: صباح الخير", parsed["transcript"])
        self.assertIn("خالد الشمري: صيانة التكييف", parsed["transcript"])
        stamps = {s["speaker"]: s["timestamp"]
                  for s in parsed["segments"] if s["timestamp"]}
        self.assertEqual(stamps["ريهام مالك"], "00:00:12")
        self.assertEqual(stamps["خالد الشمري"], "00:02:30")

    def test_parser_vtt(self):
        parsed = parse_meet_transcript(
            "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n"
            "<v أحمد علي>نبدأ الاجتماع الآن</v>\n\n"
            "00:00:05.000 --> 00:00:08.000\nسارة: سأتولى التقرير غدًا")
        self.assertEqual(parsed["speakers"], ["أحمد علي", "سارة"])
        self.assertIn("أحمد علي: نبدأ الاجتماع", parsed["transcript"])

    def test_import_saves_draft_not_tasks(self):
        client = demo_client()
        before = len(client.get("/api/v1/tasks").json()["tasks"])
        res = client.post("/api/v1/google/meet/import", json={
            "text": MEET_TEXT, "title": "متابعة أسبوعية",
            "environment": "تعليم"})
        self.assertEqual(res.status_code, 201, res.text)
        data = res.json()
        self.assertTrue(data["saved"])
        self.assertEqual(data["status"], "مسودة")
        self.assertEqual(data["meeting"]["source"], "Google Meet")
        self.assertIn("ريهام مالك", data["speakers"])
        self.assertGreaterEqual(len(data["tasks"]), 1)
        # Draft only: no tasks until the existing approve endpoint runs.
        self.assertEqual(len(client.get("/api/v1/tasks").json()["tasks"]),
                         before)
        approved = client.post(
            f"/api/v1/meetings/{data['meeting_id']}/approve", json={})
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertGreater(len(client.get("/api/v1/tasks").json()["tasks"]),
                           before)


class TestChat(unittest.TestCase):
    def test_chat_test_mode_logged(self):
        store = Store()
        client = demo_client(store=store)
        res = client.post("/api/v1/google/chat/test",
                          json={"text": "اختبار"})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["sent"])
        self.assertTrue(data["test_mode"])
        self.assertTrue(data["logged"])
        self.assertEqual(len(store.chat_log), 1)

    def test_chat_configured_sends_card(self):
        settings = Settings(
            _env_file=None,
            GOOGLE_CHAT_WEBHOOK_URL="https://chat.googleapis.com/v1/x?key=K")
        client = demo_client(settings)

        class _Response:
            status_code = 200

        with patch("app.google_wave3.httpx.post",
                   return_value=_Response()) as post:
            res = client.post("/api/v1/google/chat/test",
                              json={"text": "تنبيه مهمة متأخرة"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["sent"])
        self.assertFalse(res.json()["test_mode"])
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["text"], "تنبيه مهمة متأخرة")
        self.assertIn("cardsV2", payload)
        self.assertNotIn("key=K", res.text)


class TestSheetEditSync(unittest.TestCase):
    def _client(self, **settings_kwargs):
        settings = Settings(_env_file=None, **settings_kwargs)
        store = Store()
        client = demo_client(settings, store)
        task_id = next(iter(store.tasks))
        store.tasks[task_id]["updated_at"] = "2026-12-27T10:00:00+00:00"
        return client, store, task_id

    def test_secret_required_and_fallback_to_sync_token(self):
        client, _store, task_id = self._client(SYNC_TOKEN="sync-secret")
        row = {"id": task_id, "status": "منجزة",
               "updated_at": "2026-12-27T11:00:00+00:00"}
        self.assertEqual(client.post(
            "/api/v1/sync/sheet-edit", json={"rows": [row]}).status_code, 401)
        self.assertEqual(client.post(
            "/api/v1/sync/sheet-edit", json={"rows": [row]},
            headers={"X-Sheet-Secret": "wrong"}).status_code, 401)
        ok = client.post("/api/v1/sync/sheet-edit", json={"rows": [row]},
                         headers={"X-Sheet-Secret": "sync-secret"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["applied"], 1)

    def test_unconfigured_secret_503(self):
        client, _store, task_id = self._client()
        res = client.post("/api/v1/sync/sheet-edit", json={"rows": [
            {"id": task_id, "updated_at": "2026-12-27T11:00:00+00:00"}]},
            headers={"X-Sheet-Secret": "anything"})
        self.assertEqual(res.status_code, 503)

    def test_lww_apply_skip_conflicts_and_audit(self):
        client, store, task_id = self._client(
            SHEET_EDIT_SECRET="sheet-secret")
        headers = {"X-Sheet-Secret": "sheet-secret"}
        # Newer row applies; fields normalized; audit + activity written.
        res = client.post("/api/v1/sync/sheet-edit", headers=headers,
                          json={"rows": [{
                              "id": task_id, "status": "in_progress",
                              "owner": "سارة العتيبي",
                              "due_date": "2027-01-05",
                              "priority": "high", "title": "عنوان محدث",
                              "updated_at": "2026-12-27T12:00:00+00:00",
                              "editor": "editor@example.com"}]})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual((res.json()["applied"], res.json()["skipped"]),
                         (1, 0))
        task = store.tasks[task_id]
        self.assertEqual(task["status"], "قيد التنفيذ")
        self.assertEqual(task["priority"], "عالية")
        self.assertEqual(task["owner"], "سارة العتيبي")
        self.assertEqual(task["updated_at"], "2026-12-27T12:00:00+00:00")
        self.assertTrue(any(e["action"] == "تعديل مهمة من الجدول"
                            and e["target"] == task_id
                            for e in store.audit_entries))
        self.assertTrue(any(a["action"] == "تعديل من Google Sheets"
                            for a in task["activity"]))
        # Replay (equal) and older rows are stale; unknown/missing conflict.
        res2 = client.post("/api/v1/sync/sheet-edit", headers=headers,
                           json={"rows": [
                               {"id": task_id, "status": "منجزة",
                                "updated_at": "2026-12-27T12:00:00+00:00"},
                               {"id": task_id, "status": "منجزة",
                                "updated_at": "2026-12-27T09:00:00+00:00"},
                               {"id": "TSK-9999", "status": "منجزة",
                                "updated_at": "2026-12-27T13:00:00+00:00"},
                               {"id": task_id, "status": "منجزة"}]})
        data = res2.json()
        self.assertEqual((data["applied"], data["skipped"]), (0, 4))
        reasons = [c["reason"] for c in data["conflicts"]]
        self.assertEqual(reasons, ["stale", "stale", "unknown_task",
                                   "missing_updated_at"])
        self.assertEqual(store.tasks[task_id]["status"], "قيد التنفيذ")

    def test_sync_log_and_manual_demo(self):
        client, _store, task_id = self._client(
            SHEET_EDIT_SECRET="sheet-secret")
        client.post("/api/v1/sync/sheet-edit",
                    headers={"X-Sheet-Secret": "sheet-secret"},
                    json={"rows": [{"id": task_id, "status": "منجزة",
                                    "updated_at":
                                        "2026-12-27T12:00:00+00:00"}]})
        manual = client.post("/api/v1/sync/manual")
        self.assertEqual(manual.status_code, 200, manual.text)
        self.assertFalse(manual.json()["synced"])  # demo: no webhook
        log = client.get("/api/v1/sync/log").json()
        kinds = [e["kind"] for e in log["entries"]]
        self.assertEqual(kinds[0], "manual")  # newest first
        self.assertIn("sheet-edit", kinds)

    def test_sync_manual_with_webhook(self):
        webhook = FakeWebhook()
        client, _store = webhook_client(webhook)
        res = client.post("/api/v1/sync/manual")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["synced"])
        self.assertIn("get_meetings", webhook.actions())
        self.assertIn("upsert_tasks", webhook.actions())


if __name__ == "__main__":
    unittest.main()
