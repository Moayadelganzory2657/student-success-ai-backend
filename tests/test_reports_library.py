"""Reports library tests (مكتبة التقارير) for سند backend.

Fabricated tokens only (issue_token with a test secret), anonymized fake
students, mocked Apps Script transport — no real codes/passwords/data.
Covers GET /api/v1/reports/library: join with الطلاب records, dedupe
latest per student+month, summary counts, and RBAC scope (admin/counselor
all, teacher own class only / fail-closed without a class, parent own
child only, unauthenticated 401).

Run: python -m pytest tests/test_reports_library.py -q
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
assert SECRET, "APP_SECRET must be set for reports library tests"

OWN_ID, SAME_CLASS_ID = "STU-1001", "STU-1002"
OTHER_ID, NOCLASS_ID, GHOST_ID = "STU-2002", "STU-3003", "STU-9999"
OWN_CLASS, OTHER_CLASS = "أ-1", "ب-2"
DRIVE_FOLDER_URL = (
    "https://drive.google.com/drive/folders/1R-9w3_QyLf9kbcHeP-tNY9dwNQdlPhFR"
)
LIBRARY = "/api/v1/reports/library"


class FakeTransport:
    """In-memory Apps Script webhook stand-in (anonymized fixtures)."""

    def __init__(self) -> None:
        self.students = [
            {"student_id": OWN_ID, "الاسم": "طالب أ", "الفصل": OWN_CLASS,
             "تقرير_PDF": "https://example.test/own.pdf"},
            {"student_id": SAME_CLASS_ID, "name": "طالب د",
             "class_name": OWN_CLASS},
            {"student_id": OTHER_ID, "الاسم": "طالب ب", "الفصل": OTHER_CLASS,
             "pdf_report_url": "https://example.test/other.pdf"},
            {"student_id": NOCLASS_ID, "الاسم": "طالب ج"},
        ]
        self.read_calls: list[tuple] = []
        self.fail = False

    def read_records(self, sheet_id, worksheet_name):
        self.read_calls.append((sheet_id, worksheet_name))
        if self.fail:
            raise GoogleSheetsError("students boom", "فشل قراءة الطلاب",
                                    status_code=502)
        return [dict(s) for s in self.students]

    def get_all_report_sections(self):
        if self.fail:
            raise GoogleSheetsError("sections boom", "فشل تحميل التقارير",
                                    status_code=502)
        return [
            # Latest OWN/2026-12 section, listed first on purpose: dedupe
            # must pick it by generated_at, not by list position.
            {"student_id": OWN_ID, "month": "2026-12",
             "generated_at": "2026-12-31T10:00:00+00:00",
             "risk_level": "Medium", "risk_percent": 40,
             "plan_status": "In Progress",
             "meta": json.dumps(
                 {"pdf_url": "https://example.test/own-dec.pdf"})},
            # Older duplicate for the same student+month (month carries a
            # day suffix): must lose the dedupe.
            {"student_id": OWN_ID, "month": "2026-12-01",
             "generated_at": "2026-12-15T10:00:00+00:00",
             "risk_level": "High", "risk_percent": 99,
             "plan_status": "Completed"},
            # No section PDF: falls back to the student record's تقرير_PDF.
            {"student_id": OWN_ID, "month": "2026-11",
             "generated_at": "2026-11-30T10:00:00+00:00",
             "risk_level": "High", "risk_percent": "70.5",
             "plan_status": "قيد التنفيذ"},
            {"student_id": SAME_CLASS_ID, "month": "2026-12",
             "risk_level": "Low", "risk_percent": 10},
            {"student_id": OTHER_ID, "month": "2026-12",
             "risk_level": "Medium", "risk_percent": 50,
             "plan_status": "Completed",
             "pdf_url": "https://example.test/other-dec.pdf"},
            {"student_id": NOCLASS_ID, "month": "2026-12",
             "risk_level": "Low", "risk_percent": 5},
            # Section for a student missing from الطلاب: name/class come
            # from the section itself.
            {"student_id": GHOST_ID, "student_name": "طالب شبح",
             "class_name": OTHER_CLASS, "month": "2026-12",
             "risk_level": "Low", "risk_percent": 1},
            # Unkeyed rows are skipped, never crash the library.
            {"student_id": OWN_ID, "month": "", "risk_level": "Low"},
            {"student_id": "", "month": "2026-12", "risk_level": "Low"},
        ]


@pytest.fixture()
def fake(monkeypatch):
    transport = FakeTransport()
    monkeypatch.setattr(
        main.AppsScriptTransport, "from_settings",
        classmethod(lambda cls: transport))
    return transport


client = TestClient(main.app)
_ip_counter = itertools.count(1)


def headers(role: str, **claims) -> dict:
    token = issue_token(SECRET, email=f"{role}@example.test", role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.3.0.{next(_ip_counter) % 250 + 1}"}


ADMIN = lambda: headers("admin")  # noqa: E731
COUNSELOR = lambda: headers("counselor")  # noqa: E731
TEACHER = lambda: headers("teacher", class_name=OWN_CLASS)  # noqa: E731
TEACHER_NOCLASS = lambda: headers("teacher")  # noqa: E731
PARENT = lambda: headers("parent", student_id=OWN_ID)  # noqa: E731
PARENT_NOID = lambda: headers("parent")  # noqa: E731

EMPTY_SUMMARY = {"total": 0, "with_pdf": 0, "months": 0,
                 "classes": 0, "students": 0}


def _by_key(items):
    return {(i["student_id"], i["month"]): i for i in items}


# --- authentication gate -----------------------------------------------------

def test_library_unauthenticated_401(fake):
    assert client.get(LIBRARY).status_code == 401


# --- admin / counselor: everything, joined + deduped + summary ---------------

def test_admin_library_join_dedupe_and_summary(fake):
    r = client.get(LIBRARY, headers=ADMIN())
    assert r.status_code == 200
    data = r.json()
    assert fake.read_calls == [("", "الطلاب")]
    assert data["drive_folder_url"] == DRIVE_FOLDER_URL
    items = data["items"]
    # 9 sections -> 6 items (1 duplicate month, 2 unkeyed rows dropped).
    assert data["summary"] == {"total": 6, "with_pdf": 3, "months": 2,
                               "classes": 2, "students": 5}
    # Newest month first.
    assert [i["month"] for i in items] == ["2026-12"] * 5 + ["2026-11"]

    by_key = _by_key(items)
    own_dec = by_key[(OWN_ID, "2026-12")]
    # Latest generated_at wins over the older High/99 duplicate.
    assert own_dec == {
        "student_id": OWN_ID,
        "student_name": "طالب أ",
        "class_name": OWN_CLASS,
        "month": "2026-12",
        "risk_level": "Medium",
        "risk_level_ar": "متوسطة",
        "risk_percent": 40.0,
        "plan_status": "قيد التنفيذ",
        "pdf_url": "https://example.test/own-dec.pdf",
        "pdf_name": f"تقرير-{OWN_ID}-2026-12.pdf",
        "drive_folder_url": DRIVE_FOLDER_URL,
    }
    own_nov = by_key[(OWN_ID, "2026-11")]
    assert own_nov["risk_level_ar"] == "عالية"
    assert own_nov["risk_percent"] == 70.5
    # PDF link falls back to the student record's تقرير_PDF.
    assert own_nov["pdf_url"] == "https://example.test/own.pdf"
    assert own_nov["pdf_name"] == f"تقرير-{OWN_ID}-2026-11.pdf"

    same = by_key[(SAME_CLASS_ID, "2026-12")]
    assert same["student_name"] == "طالب د"  # name/class_name spellings
    assert same["pdf_url"] == "" and same["plan_status"] == ""

    ghost = by_key[(GHOST_ID, "2026-12")]
    assert ghost["student_name"] == "طالب شبح"
    assert ghost["class_name"] == OTHER_CLASS

    assert by_key[(NOCLASS_ID, "2026-12")]["class_name"] == ""


def test_counselor_library_sees_all(fake):
    r = client.get(LIBRARY, headers=COUNSELOR())
    assert r.status_code == 200
    assert r.json()["summary"]["total"] == 6


# --- teacher scope -------------------------------------------------------------

def test_teacher_library_own_class_only(fake):
    r = client.get(LIBRARY, headers=TEACHER())
    assert r.status_code == 200
    data = r.json()
    assert {i["student_id"] for i in data["items"]} == {OWN_ID, SAME_CLASS_ID}
    assert all(i["class_name"] == OWN_CLASS for i in data["items"])
    # Summary describes the scoped items only (no cohort leak).
    assert data["summary"] == {"total": 3, "with_pdf": 2, "months": 2,
                               "classes": 1, "students": 2}


def test_teacher_library_no_class_fails_closed(fake):
    r = client.get(LIBRARY, headers=TEACHER_NOCLASS())
    assert r.status_code == 200
    assert r.json()["items"] == []
    assert r.json()["summary"] == EMPTY_SUMMARY


# --- parent scope ----------------------------------------------------------------

def test_parent_library_own_child_only(fake):
    r = client.get(LIBRARY, headers=PARENT())
    assert r.status_code == 200
    data = r.json()
    assert {i["student_id"] for i in data["items"]} == {OWN_ID}
    assert [i["month"] for i in data["items"]] == ["2026-12", "2026-11"]
    assert data["summary"] == {"total": 2, "with_pdf": 2, "months": 2,
                               "classes": 1, "students": 1}


def test_parent_library_no_student_claim_fails_closed(fake):
    r = client.get(LIBRARY, headers=PARENT_NOID())
    assert r.status_code == 200
    assert r.json()["items"] == []
    assert r.json()["summary"] == EMPTY_SUMMARY


# --- source failure --------------------------------------------------------------

def test_library_sheets_failure_is_502_not_empty(fake):
    fake.fail = True
    r = client.get(LIBRARY, headers=ADMIN())
    assert r.status_code == 502
