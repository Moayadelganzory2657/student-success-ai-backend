"""مُنجِز intelligence + WhatsApp tests (unittest style).

Covers: live evaluation metrics, workload + no-save simulation, risk
drivers, schedule/ICS, notifications, manual PDF, manual XLSX writer,
abstract numbers, backup roundtrip, data-quality fixes, transcribe
no-key 503, search, WhatsApp export parser (Arabic formats), commands,
webhook verify + signature, opt-in send gate, digest format.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import sys
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.intelligence import task_risk  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402
from app.whatsapp import detect_command, parse_whatsapp_text  # noqa: E402


def demo_client(**overrides) -> TestClient:
    return TestClient(create_app(Settings(_env_file=None, **overrides), Store()))


class TestEvaluation(unittest.TestCase):
    def test_fallback_metrics_sane(self):
        payload = demo_client().get("/api/v1/evaluation").json()
        self.assertEqual(payload["dataset"]["meetings"], 3)
        self.assertEqual(payload["dataset"]["expected_tasks"], 16)
        self.assertEqual(payload["dataset"]["expected_decisions"], 9)
        overall = payload["fallback"]["overall"]
        self.assertGreaterEqual(overall["recall"], 50)
        self.assertGreaterEqual(overall["precision"], 50)
        self.assertEqual(overall["tp"] + overall["fn"], 16)
        self.assertEqual(len(payload["fallback"]["rows"]), 16)
        self.assertEqual(
            {r["environment"] for r in payload["fallback"]["by_environment"]},
            {"تعليم", "مبيعات", "حكومي"})
        self.assertIsNone(payload["gemini"])  # no key in tests
        self.assertIn("GEMINI_API_KEY", payload["gemini_note_ar"])
        self.assertTrue(payload["methodology_ar"])
        self.assertTrue(payload["limitations_ar"])


class TestWorkloadAndRisk(unittest.TestCase):
    def test_workload_shape_and_suggestions(self):
        payload = demo_client().get("/api/v1/workload").json()
        self.assertGreaterEqual(len(payload["people"]), 11)
        for person in payload["people"]:
            self.assertIn(person["level"], ("متوازن", "مرتفع", "مُنهك"))
            self.assertTrue(0 <= person["load_score"] <= 100)
        self.assertTrue(payload["overloaded"])
        for suggestion in payload["suggestions"]:
            self.assertNotEqual(suggestion["from_owner"],
                                suggestion["to_owner"])
            self.assertLessEqual(suggestion["load_after"],
                                 suggestion["load_before"])

    def test_simulate_does_not_save(self):
        client = demo_client()
        before = client.get("/api/v1/tasks").json()["tasks"]
        target = next(t for t in before if t["id"] == "TSK-0009")
        result = client.post("/api/v1/workload/simulate", json={
            "task_id": "TSK-0009", "new_owner": "ليلى منصور",
            "new_due_date": (date.today() + timedelta(days=10)).isoformat(),
        }).json()
        self.assertFalse(result["saved"])
        self.assertEqual(result["before"]["owner"], "عمر الحربي")
        self.assertEqual(result["after"]["owner"], "ليلى منصور")
        self.assertLess(result["after"]["risk_score"],
                        result["before"]["risk_score"])
        after = client.get("/api/v1/tasks").json()["tasks"]
        unchanged = next(t for t in after if t["id"] == "TSK-0009")
        self.assertEqual(unchanged["owner"], target["owner"])
        self.assertEqual(unchanged["due_date"], target["due_date"])
        missing = client.post("/api/v1/workload/simulate",
                              json={"task_id": "TSK-9999"})
        self.assertEqual(missing.status_code, 404)

    def test_risk_drivers_sum_and_overdue_critical(self):
        payload = demo_client().get("/api/v1/tasks/risk").json()
        self.assertTrue(payload["tasks"])
        for task in payload["tasks"]:
            self.assertAlmostEqual(
                sum(d["points"] for d in task["drivers"]),
                task["risk_score"], delta=1)
            self.assertIn(task["level"],
                          ("منخفضة", "متوسطة", "عالية", "حرجة"))
        scores = [t["risk_score"] for t in payload["tasks"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(sum(payload["summary"].values()),
                         len(payload["tasks"]))
        # A long-overdue, high-priority, unassigned, old gov task is critical.
        store = Store()
        store.seed_demo()
        today = date.today()
        nasty = {"id": "TSK-9999", "title": "معاملة حرجة", "owner": "",
                 "due_date": (today - timedelta(days=20)).isoformat(),
                 "priority": "عالية", "status": "جديدة",
                 "environment": "حكومي",
                 "created_at": (today - timedelta(days=30)).isoformat()}
        risk = task_risk(nasty, store, today)
        self.assertEqual(risk["level"], "حرجة")
        self.assertGreaterEqual(risk["risk_score"], 75)
        self.assertEqual(risk["days_to_due"], -20)

    def test_list_tasks_additive_risk_fields(self):
        tasks = demo_client().get("/api/v1/tasks").json()["tasks"]
        self.assertTrue(all("risk_score" in t and "risk_level" in t
                            for t in tasks))
        self.assertTrue(all("effective_status" in t for t in tasks))


class TestScheduleNotificationsSearch(unittest.TestCase):
    def test_week_and_focus_blocks(self):
        payload = demo_client().get("/api/v1/schedule/week").json()
        self.assertEqual(len(payload["days"]), 7)
        for day in payload["days"]:
            self.assertTrue(day["weekday_ar"])
        for block in payload["focus_blocks"]:
            weekday = date.fromisoformat(block["date"]).weekday()
            self.assertNotEqual(weekday, 4)  # never Friday
            self.assertEqual(block["start"] < block["end"], True)
        per_person_day = {}
        for block in payload["focus_blocks"]:
            key = (block["person"], block["date"])
            per_person_day[key] = per_person_day.get(key, 0) + 1
            self.assertLessEqual(per_person_day[key], 2)

    def test_ics_valid_vevents(self):
        client = demo_client()
        response = client.get("/api/v1/schedule/calendar.ics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/calendar", response.headers["content-type"])
        body = response.content.decode("utf-8")
        self.assertIn("BEGIN:VCALENDAR", body)
        self.assertIn("END:VCALENDAR", body)
        self.assertGreaterEqual(body.count("BEGIN:VEVENT"), 10)
        self.assertIn("UID:TSK-", body)
        self.assertIn("DTSTART;VALUE=DATE:", body)
        self.assertIn("\r\n", body)
        with_focus = client.get("/api/v1/schedule/calendar.ics",
                                params={"focus": 1}).content.decode("utf-8")
        self.assertGreater(with_focus.count("BEGIN:VEVENT"),
                           body.count("BEGIN:VEVENT"))
        self.assertIn("تركيز:", with_focus)

    def test_notifications_sorted(self):
        payload = demo_client().get("/api/v1/notifications").json()
        self.assertGreater(payload["count"], 0)
        self.assertEqual(payload["count"], len(payload["items"]))
        kinds = {i["kind"] for i in payload["items"]}
        self.assertIn("overdue", kinds)
        self.assertIn("due_today", kinds)
        rank = {"حرجة": 0, "عالية": 1, "متوسطة": 2, "منخفضة": 3}
        severities = [rank[i["severity"]] for i in payload["items"]]
        self.assertEqual(severities, sorted(severities))

    def test_search_command_palette(self):
        client = demo_client()
        payload = client.get("/api/v1/search", params={"q": "سارة"}).json()
        self.assertTrue(payload["tasks"])
        self.assertTrue(any(p["name"] == "سارة العتيبي"
                            for p in payload["people"]))
        pages = client.get("/api/v1/search",
                           params={"q": "عبء"}).json()["pages"]
        self.assertTrue(any(p["path"] == "/workload" for p in pages))
        everything = client.get("/api/v1/search").json()
        self.assertGreaterEqual(len(everything["pages"]), 10)


class TestExportsAndDocs(unittest.TestCase):
    def test_manual_pdf_pages(self):
        response = demo_client().get("/api/v1/docs/user-manual.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        pages = len(re.findall(rb"/Type\s*/Page[^s]", response.content))
        self.assertGreaterEqual(pages, 6)

    def test_publication_xlsx_sheets(self):
        response = demo_client().get("/api/v1/export/publication.xlsx")
        self.assertEqual(response.status_code, 200)
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        names = archive.namelist()
        self.assertIn("xl/workbook.xml", names)
        workbook = archive.read("xl/workbook.xml").decode("utf-8")
        for sheet in ("ملخص", "المهام", "الاجتماعات", "جودة_الاستخراج",
                      "عبء_العمل", "المخاطر"):
            self.assertIn(sheet, workbook)
        sheet1 = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertIn('rightToLeft="1"', sheet1)
        shared = archive.read("xl/sharedStrings.xml").decode("utf-8")
        self.assertIn("إرسال جدول الاختبارات", shared)

    def test_abstract_contains_real_numbers(self):
        client = demo_client()
        payload = client.post("/api/v1/export/abstract", json={}).json()
        evaluation = client.get("/api/v1/evaluation").json()
        recall = str(evaluation["fallback"]["overall"]["recall"])
        self.assertIn(recall, payload["abstract_ar"])
        self.assertIn("18", payload["abstract_ar"])  # seed task count
        self.assertIn("Munjiz", payload["abstract_en"])
        self.assertTrue(payload["keywords_ar"])
        self.assertTrue(payload["keywords_en"])


class TestAdminData(unittest.TestCase):
    def test_backup_roundtrip_and_validation(self):
        client = demo_client()
        backup = client.get("/api/v1/backup/export").json()
        self.assertEqual(backup["version"], 1)
        self.assertEqual(len(backup["tasks"]), 18)
        # Mutate, then restore from the backup.
        client.post("/api/v1/tasks", json={"title": "مهمة مؤقتة"})
        self.assertEqual(
            len(client.get("/api/v1/tasks").json()["tasks"]), 19)
        imported = client.post("/api/v1/backup/import", json=backup)
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.json()["counts"]["tasks"], 18)
        self.assertEqual(
            len(client.get("/api/v1/tasks").json()["tasks"]), 18)
        bad = client.post("/api/v1/backup/import",
                          json={"version": 1, "tasks": []})
        self.assertEqual(bad.status_code, 422)
        self.assertIn("message_ar", bad.json())

    def test_demo_reset(self):
        client = demo_client()
        client.post("/api/v1/tasks", json={"title": "مهمة زائدة"})
        reset = client.post("/api/v1/demo/reset").json()
        self.assertTrue(reset["reset"])
        self.assertEqual(reset["counts"]["tasks"], 18)
        self.assertEqual(
            len(client.get("/api/v1/tasks").json()["tasks"]), 18)

    def test_data_quality_and_fixes(self):
        client = demo_client()
        payload = client.get("/api/v1/data-quality").json()
        kinds = {i["kind"]: i["count"] for i in payload["issues"]}
        self.assertEqual(kinds["example_email"], 11)
        self.assertTrue(0 <= payload["score"] <= 100)
        # Create one of each fixable problem directly in a fresh store app.
        store = Store()
        store.seed_demo()
        today = date.today()
        base = dict(store.tasks["TSK-0001"])
        store.tasks["TSK-9001"] = {**base, "id": "TSK-9001", "owner": "",
                                   "due_date": "", "status": "جديدة",
                                   "title": "مهمة يتيمة"}
        store.tasks["TSK-9002"] = {**base, "id": "TSK-9002"}  # duplicate
        client2 = TestClient(create_app(Settings(_env_file=None), store))
        quality = client2.get("/api/v1/data-quality").json()
        kinds2 = {i["kind"]: i["count"] for i in quality["issues"]}
        self.assertEqual(kinds2["unassigned"], 1)
        self.assertEqual(kinds2["no_due_date"], 1)
        self.assertEqual(kinds2["duplicate"], 1)
        fixed = client2.post("/api/v1/data-quality/fix",
                             json={"kind": "duplicate"}).json()
        self.assertEqual(fixed["fixed"], 1)
        self.assertEqual(store.tasks["TSK-9002"]["status"], "ملغاة")
        fixed = client2.post("/api/v1/data-quality/fix",
                             json={"kind": "no_due_date"}).json()
        self.assertEqual(fixed["fixed"], 1)
        self.assertEqual(store.tasks["TSK-9001"]["due_date"],
                         (today + timedelta(days=7)).isoformat())
        fixed = client2.post("/api/v1/data-quality/fix",
                             json={"kind": "unassigned"}).json()
        self.assertEqual(fixed["fixed"], 1)
        self.assertTrue(store.tasks["TSK-9001"]["owner"])
        manual = client2.post("/api/v1/data-quality/fix",
                              json={"kind": "example_email"}).json()
        self.assertEqual(manual["fixed"], 0)
        unknown = client2.post("/api/v1/data-quality/fix",
                               json={"kind": "nope"})
        self.assertEqual(unknown.status_code, 422)

    def test_transcribe_no_key_503(self):
        response = demo_client().post("/api/v1/meetings/transcribe-audio", json={
            "filename": "meeting.mp3", "mime_type": "audio/mpeg",
            "audio_base64": base64.b64encode(b"fake-audio").decode()})
        self.assertEqual(response.status_code, 503)
        self.assertIn("الصق نص الاجتماع", response.json()["message_ar"])


class TestWhatsAppParser(unittest.TestCase):
    def test_arabic_and_english_export_formats(self):
        text = (
            "[27/12/2026, 5:05 PM] ريهام مالك: المسؤول: سارة العتيبي عن "
            "إرسال جدول الاختبارات غدًا، وهذا عاجل.\n"
            "27/12/2026, 5:06 م - سارة العتيبي: حاضر، سأرسله\n"
            "بعد مراجعة الأقسام\n"
            "27/12/2026, 5:07 م - ريهام مالك: <Media omitted>\n"
            "[٢٧/١٢/٢٠٢٦، ٥:٠٨ م] خالد الشمري: سأتولى فحص أنظمة السلامة "
            "قبل الخميس.\n"
            "27/12/2026, 5:09 م - Messages and calls are end-to-end "
            "encrypted. No one outside of this chat can read them."
        )
        parsed = parse_whatsapp_text(text)
        self.assertEqual(len(parsed["messages"]), 3)
        self.assertEqual(parsed["messages"][0]["timestamp"],
                         "2026-12-27T17:05:00")
        self.assertIn("بعد مراجعة الأقسام", parsed["messages"][1]["text"])
        self.assertEqual(parsed["senders"],
                         ["ريهام مالك", "سارة العتيبي", "خالد الشمري"])
        skipped_kinds = {s["kind"] for s in parsed["skipped"]}
        self.assertIn("media", skipped_kinds)
        self.assertIn("system", skipped_kinds)

    def test_parse_endpoint_and_approve(self):
        client = demo_client()
        text = ("[27/12/2026, 5:05 PM] ريهام مالك: المسؤول: سارة العتيبي "
                "عن إرسال جدول الاختبارات غدًا، وهذا عاجل.\n"
                "[27/12/2026, 5:06 PM] سارة العتيبي: حاضر")
        payload = client.post("/api/v1/whatsapp/parse",
                              json={"text": text,
                                    "source_name": "مجموعة الإدارة"}).json()
        self.assertEqual(len(payload["messages"]), 2)
        self.assertEqual(len(payload["drafts"]), 1)
        draft = payload["drafts"][0]
        self.assertEqual(draft["source"], "واتساب")
        self.assertEqual(draft["sender"], "ريهام مالك")
        self.assertIn("جدول الاختبارات", draft["snippet"])
        created = client.post("/api/v1/whatsapp/approve",
                              json={"tasks": payload["drafts"]})
        self.assertEqual(created.status_code, 201)
        task = created.json()["created"][0]
        self.assertIn("المصدر: واتساب", task["description"])
        self.assertIn("المرسل: ريهام مالك", task["description"])


class TestWhatsAppCommandsDigest(unittest.TestCase):
    def test_command_detection(self):
        self.assertEqual(detect_command("تم"), "complete")
        self.assertEqual(detect_command("أجل"), "snooze")
        self.assertEqual(detect_command("مهامي"), "my_tasks")
        self.assertEqual(detect_command("ملخص"), "digest")
        self.assertEqual(detect_command("مرحبًا"), "unknown")

    def test_commands_apply_changes(self):
        client = demo_client()
        mine = client.post("/api/v1/whatsapp/command", json={
            "sender_name": "سارة العتيبي", "text": "مهامي"}).json()
        self.assertEqual(mine["command"], "my_tasks")
        self.assertEqual(len(mine["tasks"]), 2)
        done = client.post("/api/v1/whatsapp/command", json={
            "sender_name": "سارة العتيبي", "text": "تم"}).json()
        self.assertEqual(done["command"], "complete")
        self.assertEqual(done["tasks"][0]["status"], "منجزة")
        snoozed = client.post("/api/v1/whatsapp/command", json={
            "sender_name": "سارة العتيبي", "text": "أجل"}).json()
        self.assertEqual(snoozed["command"], "snooze")
        self.assertEqual(
            snoozed["tasks"][0]["due_date"],
            (date.today() + timedelta(days=1)).isoformat())
        unknown = client.post("/api/v1/whatsapp/command", json={
            "sender_name": "سارة العتيبي", "text": "سلام"}).json()
        self.assertEqual(unknown["command"], "unknown")
        self.assertIn("مهامي", unknown["reply_ar"])

    def test_digest_format(self):
        payload = demo_client().get("/api/v1/whatsapp/digest").json()
        self.assertIn("*مُنجِز", payload["text"])
        self.assertIn("*اليوم", payload["text"])
        self.assertIn("*متأخرة", payload["text"])
        self.assertIn("*عالية الأولوية", payload["text"])
        self.assertEqual(payload["counts"]["overdue"], 3)
        self.assertEqual(payload["counts"]["today"], 3)


class TestWhatsAppWebhookAndSend(unittest.TestCase):
    def client(self) -> TestClient:
        return demo_client(WHATSAPP_VERIFY_TOKEN="verify-me",
                           WHATSAPP_APP_SECRET="app-secret")

    def test_webhook_verify_ok_and_fail(self):
        client = self.client()
        ok = client.get("/api/v1/whatsapp/webhook", params={
            "hub.mode": "subscribe", "hub.verify_token": "verify-me",
            "hub.challenge": "challenge-123"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.text, "challenge-123")
        bad = client.get("/api/v1/whatsapp/webhook", params={
            "hub.mode": "subscribe", "hub.verify_token": "wrong",
            "hub.challenge": "challenge-123"})
        self.assertEqual(bad.status_code, 403)

    def _signed_post(self, client: TestClient, payload: dict,
                     secret: str = "app-secret"):
        raw = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(
            secret.encode(), raw, hashlib.sha256).hexdigest()
        return client.post("/api/v1/whatsapp/webhook", content=raw, headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": signature})

    def test_webhook_inbox_drafts_and_signature(self):
        client = self.client()
        payload = {"entry": [{"changes": [{"value": {
            "contacts": [{"wa_id": "966512345678",
                          "profile": {"name": "سارة العتيبي"}}],
            "messages": [{"from": "966512345678", "id": "wamid.1",
                          "type": "text",
                          "text": {"body": "المسؤول: سارة العتيبي عن تجهيز "
                                           "تقرير الحضور غدًا"}}],
            "statuses": [{"id": "wamid.0", "status": "delivered"}],
        }}]}]}
        bad = self._signed_post(client, payload, secret="wrong-secret")
        self.assertEqual(bad.status_code, 403)
        ok = self._signed_post(client, payload)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["received"], 1)
        self.assertEqual(ok.json()["queued"], 1)
        inbox = client.get("/api/v1/whatsapp/inbox").json()
        self.assertEqual(inbox["count"], 1)
        item = inbox["items"][0]
        self.assertEqual(item["phone_masked"], "***5678")
        self.assertNotIn("966512345678", json.dumps(inbox))
        self.assertEqual(len(item["drafts"]), 1)
        # Drafts are not tasks until a human approves the inbox item.
        titles = [t["title"] for t in
                  client.get("/api/v1/tasks").json()["tasks"]]
        self.assertNotIn("تجهيز تقرير الحضور", titles)
        approved = client.post(f"/api/v1/whatsapp/inbox/{item['id']}/approve")
        self.assertEqual(approved.status_code, 201)
        self.assertEqual(approved.json()["count"], 1)
        again = client.post(f"/api/v1/whatsapp/inbox/{item['id']}/approve")
        self.assertEqual(again.status_code, 409)

    def test_webhook_command_message(self):
        client = self.client()
        payload = {"entry": [{"changes": [{"value": {
            "contacts": [{"wa_id": "966512345678",
                          "profile": {"name": "سارة العتيبي"}}],
            "messages": [{"from": "966512345678", "id": "wamid.2",
                          "type": "text", "text": {"body": "مهامي"}}],
        }}]}]}
        result = self._signed_post(client, payload).json()
        self.assertEqual(len(result["commands"]), 1)
        self.assertEqual(result["commands"][0]["command"], "my_tasks")
        self.assertEqual(result["commands"][0]["phone_masked"], "***5678")

    def test_opt_in_gate_blocks_send(self):
        client = self.client()
        blocked = client.post("/api/v1/whatsapp/send", json={
            "phone": "+966512345678", "text": "تذكير بمهمتك"})
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("opt-in", blocked.json()["message_ar"])
        opt = client.post("/api/v1/whatsapp/opt-in", json={
            "phone": "+966512345678", "name": "سارة العتيبي",
            "opted_in": True})
        self.assertEqual(opt.status_code, 200)
        self.assertEqual(opt.json()["phone_masked"], "***5678")
        sent = client.post("/api/v1/whatsapp/send", json={
            "phone": "966512345678", "text": "تذكير بمهمتك"}).json()
        self.assertFalse(sent["sent"])       # test mode: logged only
        self.assertTrue(sent["test_mode"])
        self.assertTrue(sent["logged"])
        opt_ins = client.get("/api/v1/whatsapp/opt-ins").json()
        self.assertEqual(opt_ins["count"], 1)
        self.assertNotIn("966512345678", json.dumps(opt_ins))
        status = client.get("/api/v1/whatsapp/status").json()
        self.assertEqual(status["webhook_path"], "/api/v1/whatsapp/webhook")
        self.assertTrue(status["verify_token_set"])
        self.assertEqual(status["opt_ins"], 1)
        self.assertEqual(status["templates"]["reminder"], "munjiz_reminder")


if __name__ == "__main__":
    unittest.main()
