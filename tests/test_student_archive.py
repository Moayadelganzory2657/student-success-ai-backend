"""Student archive tests (أرشيف الطالب) for سند backend.

Fabricated tokens only (issue_token with a test secret), anonymized fake
students, mocked Apps Script transport — no real codes/passwords/data.
Covers GET /api/v1/students/{id}/archive (parent own/other, teacher
own/other class, staff-only audit, partial-source failures) and
POST /api/v1/students/{id}/notes (staff only, teacher own class,
validation, audit without note text).

Run: python -m pytest tests/test_student_archive.py -q
"""

from __future__ import annotations

import itertools
import json
import os
import sys

os.environ.setdefault("APP_SECRET", "test-secret-for-rbac-audit")
os.environ.setdefault("APP_API_KEY", "test-api-key-for-rbac")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")
os.environ.setdefault("ADMIN_EMAILS", "boss@example.test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.core.auth import issue_token  # noqa: E402
from backend.core.google_sheets import GoogleSheetsError  # noqa: E402

SETTINGS = main.get_settings()
SECRET = SETTINGS.APP_SECRET
assert SECRET, "APP_SECRET must be set for archive tests"

OWN_ID, OTHER_ID, NOCLASS_ID = "STU-1001", "STU-2002", "STU-3003"
OWN_CLASS, OTHER_CLASS = "أ-1", "ب-2"


class FakeTransport:
    """In-memory Apps Script webhook stand-in (anonymized fixtures)."""

    def __init__(self) -> None:
        self.students = [
            {"student_id": OWN_ID, "الاسم": "طالب أ", "الفصل": OWN_CLASS},
            {"student_id": OTHER_ID, "الاسم": "طالب ب", "الفصل": OTHER_CLASS},
            {"student_id": NOCLASS_ID, "الاسم": "طالب ج"},
        ]
        self.created_interventions: list[dict] = []
        self.audit_calls = 0
        self.grade_months: list[str] = []
        self.fail_sections = False
        self.fail_grades = False
        self.audits: list[dict] = []

    def read_records(self, sheet_id, worksheet_name):
        return [dict(s) for s in self.students]

    def append_audit(self, entry):
        return {"ok": True}

    def get_report_sections(self, student_id):
        if self.fail_sections:
            raise GoogleSheetsError("sections boom", "فشل تحميل التقارير",
                                    status_code=502)
        sections = [
            {"student_id": student_id, "month": "2026-12",
             "generated_at": "2026-12-31T10:00:00+00:00",
             "risk_level": "Medium", "risk_percent": 40,
             "report_text": "تقرير ديسمبر",
             "meta": json.dumps({"pdf_url": "https://example.test/dec.pdf",
                                 "absences": 2})},
            {"student_id": student_id, "month": "2026-11-01",
             "generated_at": "2026-11-30T10:00:00+00:00",
             "risk_level": "High", "risk_percent": "70.5",
             "text": "تقرير نوفمبر",
             "pdf_report_url": "https://example.test/nov.pdf",
             "meta": {"absences": 5}},
        ]
        if student_id == OWN_ID:  # stray other-student row must be dropped
            sections.append({"student_id": OTHER_ID, "month": "2026-12",
                             "risk_level": "Low", "risk_percent": 5,
                             "report_text": "تقرير طالب آخر", "meta": {}})
        return sections

    def list_interventions(self, student_id=""):
        items = [
            {"student_id": student_id, "action": "متابعة أسبوعية",
             "notes": "تمت المتابعة", "created_by": "teacher@example.test"},
            {"student_id": student_id, "action": "ملاحظة",
             "notes": "يحتاج دعمًا في الرياضيات",
             "created_by": "teacher@example.test"},
            {"student_id": student_id, "action": "ملاحظة متابعة ولي أمر",
             "notes": "اتصال هاتفي", "created_by": "counselor@example.test"},
        ]
        if student_id == OWN_ID:
            items.append({"student_id": OTHER_ID, "action": "ملاحظة",
                          "notes": "ملاحظة طالب آخر"})
        items.extend(
            i for i in self.created_interventions
            if i["student_id"] == student_id
        )
        return {"interventions": items}

    def add_intervention(self, payload):
        self.created_interventions.append(dict(payload))
        return {"ok": True, "id": "INT-9"}

    def get_subject_grades(self, student_id="", month=""):
        self.grade_months.append(month)
        if self.fail_grades:
            raise GoogleSheetsError("grades boom", "فشل تحميل الدرجات",
                                    status_code=502)
        grades = [
            {"student_id": student_id, "month": "2026-12",
             "subject": "رياضيات", "grade_percent": 80},
            {"student_id": student_id, "month": "2026-11",
             "subject": "رياضيات", "grade_percent": 65},
            {"student_id": student_id, "month": "2026-12",
             "subject": "علوم", "grade_percent": 90},
        ]
        if student_id == OWN_ID:
            grades.append({"student_id": OTHER_ID, "month": "2026-12",
                           "subject": "رياضيات", "grade_percent": 10})
        return {"grades": grades}

    def get_audit(self, limit=200):
        self.audit_calls += 1
        return [
            {"time": "2026-12-02", "actor": "teacher@example.test",
             "role": "teacher", "action": "إضافة ملاحظة على طالب",
             "target": OWN_ID, "details": "طول الملاحظة: 10 حرف"},
            {"time": "2026-12-01", "actor": "admin@example.test",
             "role": "admin", "action": "إنشاء تقرير PDF شهري",
             "target": "تقرير", "details": f"الطالب {OWN_ID} — الشهر: 2026-12"},
            {"time": "2026-11-30", "actor": "admin@example.test",
             "role": "admin", "action": "إضافة ملاحظة على طالب",
             "target": OTHER_ID, "details": "طول الملاحظة: 3 حرف"},
            {"time": "2026-11-29", "actor": "admin@example.test",
             "role": "admin", "action": "مزامنة", "target": "",
             "details": "بدون طالب"},
        ]


@pytest.fixture()
def fake(monkeypatch):
    transport = FakeTransport()
    monkeypatch.setattr(
        main.AppsScriptTransport, "from_settings",
        classmethod(lambda cls: transport))
    audits: list[dict] = []
    monkeypatch.setattr(main, "audit_log",
                        lambda **kwargs: audits.append(kwargs))
    transport.audits = audits
    return transport


client = TestClient(main.app)
_ip_counter = itertools.count(1)


def headers(role: str, **claims) -> dict:
    token = issue_token(SECRET, email=f"{role}@example.test", role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.2.0.{next(_ip_counter) % 250 + 1}"}


ADMIN = lambda: headers("admin")  # noqa: E731
COUNSELOR = lambda: headers("counselor")  # noqa: E731
TEACHER = lambda: headers("teacher", class_name=OWN_CLASS)  # noqa: E731
TEACHER_NOCLASS = lambda: headers("teacher")  # noqa: E731
PARENT = lambda: headers("parent", student_id=OWN_ID)  # noqa: E731
PARENT_NOID = lambda: headers("parent")  # noqa: E731

ARCHIVE = "/api/v1/students/{}/archive"
NOTES = "/api/v1/students/{}/notes"


# --- authentication gate ---------------------------------------------------

def test_archive_and_notes_unauthenticated_401(fake):
    assert client.get(ARCHIVE.format(OWN_ID)).status_code == 401
    assert client.post(NOTES.format(OWN_ID),
                       json={"text": "ملاحظة"}).status_code == 401


# --- archive RBAC ------------------------------------------------------------

def test_parent_own_child_archive_ok_without_audit(fake):
    r = client.get(ARCHIVE.format(OWN_ID), headers=PARENT())
    assert r.status_code == 200
    data = r.json()
    assert data["student_id"] == OWN_ID
    assert data["errors"] == {}
    # Sections sorted by month, other-student row dropped, pdf urls kept.
    assert [s["month"] for s in data["report_sections"]] == ["2026-11", "2026-12"]
    nov, dec = data["report_sections"]
    assert nov["report_text"] == "تقرير نوفمبر"
    assert nov["pdf_url"] == "https://example.test/nov.pdf"
    assert nov["meta"]["pdf_url"] == "https://example.test/nov.pdf"
    assert dec["meta"]["pdf_url"] == "https://example.test/dec.pdf"
    assert dec["generated_at"] == "2026-12-31T10:00:00+00:00"
    # Risk history derived from sections, sorted by month.
    assert [(h["month"], h["risk_level"], h["risk_percent"])
            for h in data["risk_history"]] == [
        ("2026-11", "High", 70.5), ("2026-12", "Medium", 40.0)]
    # Notes = interventions whose action contains ملاحظة (own student only).
    assert len(data["interventions"]) == 3
    assert [n["notes"] for n in data["notes"]] == [
        "يحتاج دعمًا في الرياضيات", "اتصال هاتفي"]
    # Subject grades: all months in one fetch, other-student row dropped.
    assert fake.grade_months == [""]
    assert {g["month"] for g in data["subject_grades"]} == {"2026-11", "2026-12"}
    assert len(data["subject_grades"]) == 3
    # Parent never sees (or even triggers a read of) staff audit entries.
    assert data["audit_entries"] == [] and data["audit"] == []
    assert fake.audit_calls == 0
    assert data["counts"] == {
        "report_sections": 2, "interventions": 3, "notes": 2,
        "subject_grades": 3, "audit_entries": 0, "months": 2}


def test_parent_other_child_archive_403(fake):
    assert client.get(ARCHIVE.format(OTHER_ID),
                      headers=PARENT()).status_code == 403
    assert client.get(ARCHIVE.format(OWN_ID),
                      headers=PARENT_NOID()).status_code == 403


def test_teacher_own_class_archive_ok_with_audit(fake):
    r = client.get(ARCHIVE.format(OWN_ID), headers=TEACHER())
    assert r.status_code == 200
    data = r.json()
    # Only entries whose target/details mention this student.
    assert len(data["audit_entries"]) == 2
    assert {e["actor"] for e in data["audit_entries"]} == {
        "teacher@example.test", "admin@example.test"}
    assert data["counts"]["audit_entries"] == 2
    assert fake.audit_calls == 1


def test_teacher_other_class_archive_403(fake):
    assert client.get(ARCHIVE.format(OTHER_ID),
                      headers=TEACHER()).status_code == 403
    # Student without a class on record: fail closed.
    assert client.get(ARCHIVE.format(NOCLASS_ID),
                      headers=TEACHER()).status_code == 403
    # Teacher without a class claim: fail closed.
    assert client.get(ARCHIVE.format(OWN_ID),
                      headers=TEACHER_NOCLASS()).status_code == 403


def test_admin_and_counselor_archive_any_student(fake):
    for make in (ADMIN, COUNSELOR):
        r = client.get(ARCHIVE.format(OTHER_ID), headers=make())
        assert r.status_code == 200
        assert r.json()["counts"]["report_sections"] == 2


# --- archive partial failures ------------------------------------------------

def test_archive_partial_failure_grades(fake):
    fake.fail_grades = True
    r = client.get(ARCHIVE.format(OWN_ID), headers=TEACHER())
    assert r.status_code == 200  # not a whole-archive 502
    data = r.json()
    assert data["subject_grades"] == []
    assert "subject_grades" in data["errors"]
    assert data["counts"]["report_sections"] == 2
    assert data["counts"]["notes"] == 2


def test_archive_partial_failure_sections(fake):
    fake.fail_sections = True
    r = client.get(ARCHIVE.format(OWN_ID), headers=PARENT())
    assert r.status_code == 200
    data = r.json()
    assert data["report_sections"] == [] and data["risk_history"] == []
    assert "report_sections" in data["errors"]
    assert data["counts"]["interventions"] == 3


def test_archive_rbac_failure_still_403_when_source_down(fake):
    fake.fail_sections = True
    fake.fail_grades = True
    assert client.get(ARCHIVE.format(OTHER_ID),
                      headers=PARENT()).status_code == 403
    assert client.get(ARCHIVE.format(OTHER_ID),
                      headers=TEACHER()).status_code == 403


# --- notes -------------------------------------------------------------------

def test_teacher_adds_note_own_class(fake):
    r = client.post(NOTES.format(OWN_ID),
                    json={"text": "  تحسّن ملحوظ في الواجبات  "},
                    headers=TEACHER())
    assert r.status_code == 200
    data = r.json()
    assert data["student_id"] == OWN_ID
    assert data["note"]["text"] == "تحسّن ملحوظ في الواجبات"
    assert fake.created_interventions == [{
        "student_id": OWN_ID, "action": "ملاحظة", "result": "",
        "notes": "تحسّن ملحوظ في الواجبات",
        "created_by": "teacher@example.test", "created_by_role": "teacher"}]
    # Audit-logged by target/length only — never the note text.
    assert len(fake.audits) == 1
    assert fake.audits[0]["target"] == OWN_ID
    assert "تحسّن" not in str(fake.audits[0].get("details", ""))
    # The new note shows up in the archive's notes.
    archive = client.get(ARCHIVE.format(OWN_ID), headers=TEACHER()).json()
    assert "تحسّن ملحوظ في الواجبات" in [n["notes"] for n in archive["notes"]]


def test_parent_cannot_add_note(fake):
    assert client.post(NOTES.format(OWN_ID), json={"text": "ملاحظة ولي أمر"},
                       headers=PARENT()).status_code == 403
    assert fake.created_interventions == []


def test_teacher_note_other_class_403(fake):
    assert client.post(NOTES.format(OTHER_ID), json={"text": "ملاحظة"},
                       headers=TEACHER()).status_code == 403
    assert client.post(NOTES.format(OWN_ID), json={"text": "ملاحظة"},
                       headers=TEACHER_NOCLASS()).status_code == 403
    assert fake.created_interventions == []


def test_admin_and_counselor_add_notes(fake):
    for make in (ADMIN, COUNSELOR):
        r = client.post(NOTES.format(OTHER_ID), json={"text": "ملاحظة إشرافية"},
                        headers=make())
        assert r.status_code == 200
    assert len(fake.created_interventions) == 2


def test_note_validation(fake):
    for body in ({"text": ""}, {"text": "   "}, {"text": "أ" * 2001}, {}):
        r = client.post(NOTES.format(OWN_ID), json=body, headers=TEACHER())
        assert r.status_code == 422, body
    assert fake.created_interventions == []
    r = client.post(NOTES.format(OWN_ID), json={"text": "أ" * 2000},
                    headers=TEACHER())
    assert r.status_code == 200
