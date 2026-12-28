"""P0 tests: evidence, smart approval, dedup/conflict, commitment graph,
integrations hub, 100-case evaluation, identity."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")

from fastapi.testclient import TestClient  # noqa: E402

from app.commitments import (annotate_drafts, build_eval_cases,  # noqa: E402
                             classify_draft, commitment_graph,
                             extended_evaluation, fingerprint,
                             integrations_hub, merge_or_create)
from app.config import Settings  # noqa: E402
from app.extractor import fallback_extract  # noqa: E402
from app.main import create_app  # noqa: E402
from app.seed_data import build_seed  # noqa: E402
from app.store import Store  # noqa: E402

BASE = date(2026, 12, 28)  # Monday


def demo_client() -> TestClient:
    return TestClient(create_app(Settings(APP_SECRET="", SEED_DEMO=True),
                                 store=Store()))


class TestEvidenceAndSmartApproval(unittest.TestCase):
    def test_extractor_carries_evidence_and_never_invents(self):
        result = fallback_extract(
            "ريهام مالك: المسؤول: سارة العتيبي عن إرسال الجدول إلى الأقسام.\n"
            "ريهام مالك: المطلوب تجهيز تقرير الحضور قبل الخميس.",
            meeting_date=BASE, participants=["سارة العتيبي"])
        self.assertEqual(len(result["tasks"]), 2)
        first, second = result["tasks"]
        self.assertEqual(first["due_date"], "")  # not invented
        self.assertTrue(first["needs_completion"])
        self.assertIn("إرسال الجدول", first["evidence_text"])
        self.assertEqual(first["sender"], "ريهام مالك")
        self.assertEqual(first["source"], "اجتماع")
        self.assertGreater(first["confidence"], 0)
        self.assertEqual(first["approval_status"], "قيد المراجعة")
        self.assertEqual(second["owner"], "")  # not invented
        self.assertEqual(second["due_date"], "2026-12-31")

    def test_classification_classes(self):
        existing = [{"id": "TSK-1", "title": "إرسال العرض", "owner": "عمر",
                     "due_date": "2026-12-31", "status": "جديدة"}]
        self.assertEqual(classify_draft(
            {"title": "مهمة جديدة", "owner": "عمر",
             "due_date": "2026-12-31"})["approval_class"], "confirmed")
        self.assertEqual(classify_draft(
            {"title": "مهمة", "owner": "", "due_date": "2026-12-31"}
        )["approval_class"], "no_owner")
        self.assertEqual(classify_draft(
            {"title": "مهمة", "owner": "عمر", "due_date": ""}
        )["approval_class"], "no_deadline")
        self.assertEqual(classify_draft(
            {"title": "مهمة", "owner": "عمر", "due_date": "2026-12-31",
             "evidence_text": "أقترح أن يتولى عمر المهمة"}
        )["approval_class"], "suggestion")
        dup = classify_draft({"title": "إرسال العرض", "owner": "عمر",
                              "due_date": "2026-12-31"}, existing)
        self.assertEqual(dup["approval_class"], "duplicate")
        self.assertEqual(dup["duplicate_of"], "TSK-1")
        conflict = classify_draft({"title": "إرسال العرض", "owner": "عمر",
                                   "due_date": "2026-12-29"}, existing)
        self.assertEqual(conflict["approval_class"], "conflict")
        self.assertEqual(conflict["conflict_fields"], ["due_date"])

    def test_suggestion_and_cancelled_extraction(self):
        result = fallback_extract(
            "أقترح أن يتولى عمر الحربي إرسال العرض خلال أسبوع.\n"
            "تم إلغاء مهمة حجز القاعة التي كانت على عمر الحربي.\n"
            "شكرًا لكم، كان اجتماعًا مفيدًا.",
            meeting_date=BASE, participants=["عمر الحربي"])
        self.assertEqual(len(result["tasks"]), 1)
        self.assertTrue(result["tasks"][0]["is_suggestion"])

    def test_colloquial_extraction(self):
        result = fallback_extract(
            "يا عمر الحربي ابعت عرض السعر إلى العميل بكرة",
            meeting_date=BASE, participants=["عمر الحربي"])
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(result["tasks"][0]["owner"], "عمر الحربي")
        self.assertEqual(result["tasks"][0]["due_date"], "2026-12-29")

    def test_seed_tasks_have_evidence(self):
        seed = build_seed(BASE)
        for task in seed["tasks"]:
            self.assertTrue(task["evidence_text"], task["id"])
            self.assertTrue(task["sender"], task["id"])
            self.assertEqual(task["approval_status"], "معتمد")
            self.assertTrue(task["sources"])


class TestDedupConflict(unittest.TestCase):
    def _store_with_task(self) -> Store:
        store = Store()
        store.tasks["TSK-0001"] = {
            "id": "TSK-0001", "title": "إرسال عرض السعر", "owner": "عمر الحربي",
            "due_date": "2026-12-31", "status": "جديدة", "source": "اجتماع",
            "evidence_text": "المسؤول: عمر عن إرسال عرض السعر قبل الخميس",
            "sender": "محمد", "confidence": 0.9}
        return store

    def test_fingerprint_normalizes_arabic(self):
        self.assertEqual(fingerprint("إرسال العرض!", "عمر الحربي"),
                         fingerprint("ارسال العرض", "عمر الحربي"))

    def test_duplicate_merges_sources(self):
        store = self._store_with_task()
        task, outcome = merge_or_create(store, {
            "title": "إرسال عرض السعر", "owner": "عمر الحربي",
            "due_date": "2026-12-31", "status": "جديدة", "source": "واتساب",
            "evidence_text": "ابعت عرض السعر قبل الخميس", "sender": "محمد"})
        self.assertEqual(outcome, "merged")
        self.assertEqual(len(store.tasks), 1)
        sources = [s["source"] for s in task["sources"]]
        self.assertIn("اجتماع", sources)
        self.assertIn("واتساب", sources)

    def test_conflicting_deadline_flagged_not_overwritten(self):
        store = self._store_with_task()
        task, outcome = merge_or_create(store, {
            "title": "إرسال عرض السعر", "owner": "عمر الحربي",
            "due_date": "2026-12-29", "status": "جديدة", "source": "بريد",
            "evidence_text": "إرسال عرض السعر غدًا", "sender": "العميل"})
        self.assertEqual(outcome, "conflict")
        self.assertEqual(task["due_date"], "2026-12-31")  # kept
        self.assertEqual(len(store.tasks), 1)
        self.assertEqual(task["conflicts"][0]["field"], "due_date")
        self.assertEqual(task["conflicts"][0]["status"],
                         "بانتظار اختيار بشري")

    def test_conflicting_owner_flagged(self):
        store = self._store_with_task()
        task, outcome = merge_or_create(store, {
            "title": "إرسال عرض السعر", "owner": "ليلى منصور",
            "due_date": "2026-12-31", "status": "جديدة", "source": "بريد",
            "evidence_text": "ليلى ترسل عرض السعر", "sender": "محمد"})
        self.assertEqual(outcome, "conflict")
        self.assertEqual(task["owner"], "عمر الحربي")

    def test_api_create_duplicate_merges(self):
        client = demo_client()
        before = len(client.get("/api/v1/tasks").json()["tasks"])
        body = {"title": "إرسال عرض السعر المعدل إلى العميل",
                "owner": "عمر الحربي", "source": "واتساب",
                "evidence_text": "ابعت العرض المعدل"}
        resp = client.post("/api/v1/tasks", json=body)
        self.assertEqual(resp.status_code, 201)
        self.assertIn(resp.json().get("dedup_outcome"),
                      ("merged", "conflict"))
        after = len(client.get("/api/v1/tasks").json()["tasks"])
        self.assertEqual(after, before)

    def test_api_create_empty_due_stays_empty(self):
        client = demo_client()
        resp = client.post("/api/v1/tasks",
                           json={"title": "مهمة بلا موعد إطلاقًا"})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["due_date"], "")
        self.assertTrue(resp.json()["evidence_text"])


class TestGraphHubEvaluation(unittest.TestCase):
    def test_commitment_graph_chains(self):
        store = Store()
        store.seed_demo()
        graph = commitment_graph(store)
        self.assertGreaterEqual(graph["counts"]["chains"], 10)
        kinds = [n["kind"] for c in graph["chains"] for n in c["nodes"]]
        self.assertIn("request", kinds)
        self.assertIn("decision", kinds)
        self.assertIn("task", kinds)
        self.assertIn("follow_up", kinds)
        # The sales chain: request -> decision -> task -> follow-up.
        sales = [c for c in graph["chains"]
                 if any(n["id"] == "TSK-0007" for n in c["nodes"])]
        self.assertEqual(len(sales), 1)
        self.assertEqual([n["kind"] for n in sales[0]["nodes"]],
                         ["request", "decision", "task", "follow_up"])

    def test_integrations_hub_lists_all(self):
        store = Store()
        store.seed_demo()
        hub = integrations_hub(store, Settings())
        keys = {i["key"] for i in hub["integrations"]}
        self.assertEqual(keys, {
            "sheets", "calendar", "gmail", "docs", "drive", "forms",
            "google_tasks", "meet", "notebooklm", "whatsapp", "notion",
            "make_n8n", "fireflies_avoma", "gamma_canva"})
        for item in hub["integrations"]:
            self.assertIn(item["status"],
                          ("متصل", "جاهز للتفعيل", "استيراد-تصدير"))
            self.assertTrue(item["scope_ar"])
            self.assertTrue(item["disconnect_ar"])

    def test_extended_evaluation_100_cases(self):
        cases = build_eval_cases()
        self.assertEqual(len(cases), 100)
        self.assertEqual(len({c["category"] for c in cases}), 10)
        result = extended_evaluation()
        metrics = result["metrics"]
        for key in ("precision", "recall", "f1", "assignee_accuracy",
                    "deadline_accuracy", "duplicate_rate",
                    "hallucination_rate"):
            self.assertIn(key, metrics)
        self.assertIsNone(metrics["human_correction_rate"])
        self.assertEqual(metrics["conflicts_detected"], 10)
        self.assertEqual(len(result["categories"]), 10)

    def test_api_graph_hub_evaluation_identity(self):
        client = demo_client()
        graph = client.get("/api/v1/commitments/graph").json()
        self.assertGreater(graph["counts"]["chains"], 0)
        hub = client.get("/api/v1/integrations/hub").json()
        self.assertEqual(hub["counts"]["total"], 14)
        evaluation = client.get("/api/v1/evaluation").json()
        self.assertEqual(evaluation["extended"]["cases"], 100)
        health = client.get("/api/v1/health").json()
        self.assertEqual(health["tagline_ar"],
                         "نظام إدارة الالتزامات والقرارات")

    def test_analyze_annotates_classification(self):
        client = demo_client()
        meeting = client.post("/api/v1/meetings", json={
            "title": "اجتماع اختبار التصنيف", "date": "2026-12-28",
            "environment": "عام", "participants": ["سارة العتيبي"],
            "transcript": "المسؤول: سارة العتيبي عن إرسال التقرير.\n"
                          "المطلوب حجز القاعة قبل الخميس."}).json()
        analysis = client.post(
            f"/api/v1/meetings/{meeting['id']}/analyze", json={}).json()
        classes = {t["approval_class"] for t in analysis["tasks"]}
        self.assertIn("no_deadline", classes)
        self.assertIn("no_owner", classes)
        self.assertIn("classification_summary", analysis)
        for task in analysis["tasks"]:
            self.assertTrue(task["evidence_text"])


if __name__ == "__main__":
    unittest.main()
