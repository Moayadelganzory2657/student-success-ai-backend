"""RBAC audit tests for سند backend (إدارة/مرشد/معلم/ولي أمر).

Fabricated tokens only (issue_token with a test secret), anonymized fake
students, mocked Apps Script transport — no real codes/passwords/data.

Run: python -m pytest tests/test_rbac.py -q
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

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.core.auth import issue_token  # noqa: E402
from backend.core.ml_engine import load_default_data  # noqa: E402

SETTINGS = main.get_settings()
SECRET = SETTINGS.APP_SECRET
API_KEY = SETTINGS.APP_API_KEY
assert SECRET, "APP_SECRET must be set for RBAC tests"

OWN_ID, OTHER_ID, NOCLASS_ID = "STU-1001", "STU-2002", "STU-3003"
OWN_CLASS, OTHER_CLASS = "أ-1", "ب-2"


def _record(row: dict, sid: str, class_name: str | None) -> dict:
    rec = {k: (int(v) if hasattr(v, "item") and not isinstance(v, str) else v)
           for k, v in row.items()}
    rec["student_id"] = sid
    rec["الاسم"] = f"طالب {sid}"
    if class_name:
        rec["الفصل"] = class_name
    return rec


_rows = load_default_data().head(3).to_dict(orient="records")
STUDENTS = [
    _record(_rows[0], OWN_ID, OWN_CLASS),
    _record(_rows[1], OTHER_ID, OTHER_CLASS),
    _record(_rows[2], NOCLASS_ID, None),
]
PAYLOAD_OWN = {k: v for k, v in STUDENTS[0].items() if k not in ("الاسم", "at_risk", "G3")}
PAYLOAD_OTHER = {k: v for k, v in STUDENTS[1].items() if k not in ("الاسم", "at_risk", "G3")}


class FakeTransport:
    """In-memory Apps Script webhook stand-in (anonymized fixtures)."""

    def __init__(self) -> None:
        self.students = [dict(s) for s in STUDENTS]
        self.audit_entries: list[dict] = []
        self.login_role = "parent"
        self.created_interventions: list[dict] = []
        self.created_grades: list[dict] = []

    def read_records(self, sheet_id, worksheet_name):
        return [dict(s) for s in self.students]

    def write_records(self, sheet_id, worksheet_name, rows, plans=None):
        self.exported_rows = list(rows)
        return len(rows)

    def append_audit(self, entry):
        self.audit_entries.append(dict(entry))
        return {"ok": True}

    def sync_contacts_access(self):
        return {"granted": 0, "revoked": 0, "skipped": []}

    def send_monthly_emails(self, month, test_mode, test_emails):
        return {"sent": 0}

    def create_followup_events(self, items):
        return {"created": len(items), "skipped": 0}

    def send_login_code(self, email, is_admin=False):
        return {"ok": True}

    def verify_login_code(self, email, code, is_admin=False):
        return {"valid": True, "role": self.login_role,
                "student_id": OWN_ID, "class_name": OWN_CLASS, "name": "اختبار"}

    def verify_report(self, number):
        return {"valid": False, "status": "not_found"}

    def add_intervention(self, payload):
        self.created_interventions.append(dict(payload))
        return {"ok": True, "id": "INT-1"}

    def list_interventions(self, student_id=""):
        items = [{"student_id": s["student_id"], "action": "متابعة"}
                 for s in self.students]
        if student_id:
            items = [i for i in items if i["student_id"] == student_id]
        return {"interventions": items}

    def upsert_subject_grade(self, payload):
        self.created_grades.append(dict(payload))
        return {"ok": True}

    def get_subject_grades(self, student_id="", month=""):
        grades = [{"student_id": s["student_id"], "month": "2026-12",
                   "subject": "رياضيات", "grade_percent": 80}
                  for s in self.students]
        if student_id:
            grades = [g for g in grades if g["student_id"] == student_id]
        return {"grades": grades}

    def get_all_report_sections(self):
        return [
            {"student_id": s["student_id"], "month": m,
             "risk_percent": 70 if m == "2026-11" else 40,
             "risk_level": "High" if m == "2026-11" else "Medium"}
            for s in self.students for m in ("2026-11", "2026-12")
        ]

    def get_audit(self, limit=200):
        return [{"time": "2026-12-01", "actor": "x@example.test",
                 "role": "admin", "action": "اختبار", "target": "", "details": ""}]


FAKE = FakeTransport()
main.AppsScriptTransport.from_settings = classmethod(lambda cls: FAKE)  # type: ignore[method-assign]
# Avoid PDF/AI generation in RBAC tests; scoping happens before this stub.
main._build_student_pdf = lambda transport, student, month, horizon: {  # type: ignore[method-assign]
    "report_number": f"SND-202612-{student['student_id']}-0001",
    "student_id": student["student_id"], "month": month, "pdf_url": "",
    "months_included": [month], "ai_used": False, "risk_level": "Low",
    "risk_level_ar": "منخفضة", "risk_percent": 10.0,
}

client = TestClient(main.app)
_ip_counter = itertools.count(1)


def headers(role: str, **claims) -> dict:
    token = issue_token(SECRET, email=f"{role}@example.test", role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.0.0.{next(_ip_counter) % 250 + 1}"}


ADMIN = lambda: headers("admin")  # noqa: E731
COUNSELOR = lambda: headers("counselor")  # noqa: E731
TEACHER = lambda: headers("teacher", class_name=OWN_CLASS)  # noqa: E731
TEACHER_NOCLASS = lambda: headers("teacher")  # noqa: E731
PARENT = lambda: headers("parent", student_id=OWN_ID)  # noqa: E731
PARENT_NOID = lambda: headers("parent")  # noqa: E731
ALL_ROLES = [ADMIN, COUNSELOR, TEACHER, PARENT]


# --- authentication gate -------------------------------------------------

def test_public_endpoints():
    assert client.get("/").status_code == 200
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/reports/ai-status").status_code == 200
    r = client.get("/api/v1/reports/verify/not-a-report")
    assert r.status_code == 200 and r.json()["valid"] is False


@pytest.mark.parametrize("path", ["/api/v1/metrics", "/api/v1/students/sample",
                                  "/api/v1/auth/me", "/api/v1/audit",
                                  "/api/v1/interventions"])
def test_unauthenticated_401(path):
    assert client.get(path).status_code == 401


def test_api_key_alone_is_not_authentication():
    """X-API-Key ships in the browser bundle; it must not grant service/admin."""
    h = {"X-API-Key": API_KEY, "X-Forwarded-For": "10.9.9.9"}
    assert client.get("/api/v1/students/sample", headers=h).status_code == 401
    assert client.get("/api/v1/audit", headers=h).status_code == 401
    assert client.post("/api/v1/reports/monthly-run", json={},
                       headers=h).status_code == 401


def test_tampered_and_expired_tokens_401():
    good = issue_token(SECRET, email="a@example.test", role="admin")
    tampered = good[:-2] + ("aa" if not good.endswith("aa") else "bb")
    assert client.get("/api/v1/auth/me", headers={
        "Authorization": f"Bearer {tampered}"}).status_code == 401
    expired = issue_token(SECRET, email="a@example.test", role="admin",
                          ttl_seconds=-10)
    assert client.get("/api/v1/auth/me", headers={
        "Authorization": f"Bearer {expired}"}).status_code == 401


@pytest.mark.parametrize("role", ["service", "student", "unknown-role"])
def test_unknown_or_service_role_token_403(role):
    assert client.get("/api/v1/metrics", headers=headers(role)).status_code == 403
    assert client.get("/api/v1/auth/me", headers=headers(role)).status_code == 403


def test_production_without_secret_fails_closed(monkeypatch):
    monkeypatch.setattr(SETTINGS, "APP_SECRET", "")
    monkeypatch.setattr(SETTINGS, "APP_ENV", "production")
    assert client.get("/api/v1/metrics").status_code == 503
    assert client.get("/api/v1/health").status_code == 200


def test_auth_me_per_role():
    for make, role in [(ADMIN, "admin"), (COUNSELOR, "counselor"),
                       (TEACHER, "teacher"), (PARENT, "parent")]:
        r = client.get("/api/v1/auth/me", headers=make())
        assert r.status_code == 200 and r.json()["role"] == role


def test_verify_code_rejects_service_and_unknown_roles():
    for role in ("service", "student", ""):
        FAKE.login_role = role
        r = client.post("/api/v1/auth/verify-code",
                        json={"email": "x@example.test", "code": "000000"})
        assert r.status_code == 401, role
    FAKE.login_role = "ولي أمر"
    r = client.post("/api/v1/auth/verify-code",
                    json={"email": "x@example.test", "code": "000000"})
    assert r.status_code == 200 and r.json()["role"] == "parent"
    FAKE.login_role = "parent"


def test_verify_code_admin_email_override(monkeypatch):
    monkeypatch.setattr(SETTINGS, "ADMIN_EMAILS", "boss@example.test")
    FAKE.login_role = "parent"
    r = client.post("/api/v1/auth/verify-code",
                    json={"email": "boss@example.test", "code": "000000"})
    assert r.status_code == 200 and r.json()["role"] == "admin"


# --- reference / sample cohort -------------------------------------------

def test_sample_cohort_staff_only():
    assert client.get("/api/v1/students/sample", headers=PARENT()).status_code == 403
    assert client.get("/api/v1/students/sample",
                      headers=PARENT_NOID()).status_code == 403
    for make in (ADMIN, COUNSELOR, TEACHER):
        assert client.get("/api/v1/students/sample?limit=2",
                          headers=make()).status_code == 200
    assert client.get(f"/api/v1/students/sample/{OTHER_ID}",
                      headers=PARENT()).status_code == 403


@pytest.mark.parametrize("path", ["/api/v1/metrics", "/api/v1/presets",
                                  "/api/v1/sources", "/api/v1/course-alignment",
                                  "/api/v1/sheets/status"])
def test_reference_endpoints_any_known_role(path):
    for make in ALL_ROLES:
        assert client.get(path, headers=make()).status_code == 200, path


# --- predict / explain (caller-supplied payloads) -------------------------

def test_predict_single_scoping():
    ok = {"student": PAYLOAD_OWN, "horizon": "early"}
    other = {"student": PAYLOAD_OTHER, "horizon": "early"}
    assert client.post("/api/v1/predict/single", json=ok,
                       headers=PARENT()).status_code == 200
    assert client.post("/api/v1/predict/single", json=other,
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/predict/single", json=other,
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/predict/single", json=ok,
                       headers=TEACHER()).status_code == 200
    hypothetical = {"student": {k: v for k, v in PAYLOAD_OWN.items()
                                if k not in ("student_id", "الفصل")},
                    "horizon": "early"}
    assert client.post("/api/v1/predict/single", json=hypothetical,
                       headers=PARENT()).status_code == 200


def test_predict_batch_scoping_and_kpis():
    body = {"students": [PAYLOAD_OWN, PAYLOAD_OTHER], "horizon": "early"}
    r = client.post("/api/v1/predict/batch", json=body, headers=PARENT())
    assert r.status_code == 200
    data = r.json()
    assert [x["student_id"] for x in data["results"]] == [OWN_ID]
    assert data["summary_kpis"]["total_students"] == 1
    assert data["validation"]["n_rows"] == 1
    r = client.post("/api/v1/predict/batch", json=body, headers=TEACHER())
    assert [x["student_id"] for x in r.json()["results"]] == [OWN_ID]
    r = client.post("/api/v1/predict/batch", json=body, headers=COUNSELOR())
    assert r.json()["summary_kpis"]["total_students"] == 2


def test_explain_scoping():
    assert client.post("/api/v1/predict/explain",
                       json={"student": PAYLOAD_OTHER},
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/predict/explain",
                       json={"student": PAYLOAD_OWN},
                       headers=PARENT()).status_code == 200


# --- reports/generate ------------------------------------------------------

def test_reports_generate_scoping():
    # Parent: no target = default cohort -> forbidden; other id -> forbidden.
    assert client.post("/api/v1/reports/generate", json={},
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/reports/generate",
                       json={"student_ids": [OTHER_ID]},
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/reports/generate",
                       json={"student_ids": [OWN_ID]},
                       headers=PARENT()).status_code == 403  # ids resolve vs UCI sample
    r = client.post("/api/v1/reports/generate",
                    json={"student_payload": PAYLOAD_OWN,
                          "audience": "student_plan"}, headers=PARENT())
    assert r.status_code == 200
    assert [p["student_id"] for p in r.json()["student_plans"]] == [OWN_ID]
    # Teacher: other-class payload / student_ids / no target -> forbidden.
    assert client.post("/api/v1/reports/generate",
                       json={"students": [PAYLOAD_OTHER]},
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/reports/generate",
                       json={"student_ids": [OWN_ID]},
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/reports/generate", json={},
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/reports/generate",
                       json={"students": [PAYLOAD_OWN]},
                       headers=TEACHER()).status_code == 200
    # Admin/counselor unrestricted.
    for make in (ADMIN, COUNSELOR):
        assert client.post("/api/v1/reports/generate", json={},
                           headers=make()).status_code == 200


# --- student PDF -----------------------------------------------------------

def test_student_pdf_scoping():
    body = lambda sid: {"student_id": sid, "month": "2026-12"}  # noqa: E731
    assert client.post("/api/v1/reports/student-pdf", json=body(OWN_ID),
                       headers=PARENT()).status_code == 200
    assert client.post("/api/v1/reports/student-pdf", json=body(OTHER_ID),
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/reports/student-pdf", json=body(OTHER_ID),
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/reports/student-pdf", json=body(NOCLASS_ID),
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/reports/student-pdf", json=body(OWN_ID),
                       headers=TEACHER_NOCLASS()).status_code == 403
    assert client.post("/api/v1/reports/student-pdf", json=body(OTHER_ID),
                       headers=COUNSELOR()).status_code == 200


def test_student_pdf_batch_scoping():
    body = {"month": "2026-12", "limit": 50, "offset": 0}
    r = client.post("/api/v1/reports/student-pdf/batch", json=body, headers=PARENT())
    assert [x["student_id"] for x in r.json()["reports"]] == [OWN_ID]
    r = client.post("/api/v1/reports/student-pdf/batch", json=body, headers=TEACHER())
    assert [x["student_id"] for x in r.json()["reports"]] == [OWN_ID]
    assert client.post("/api/v1/reports/student-pdf/batch", json=body,
                       headers=TEACHER_NOCLASS()).status_code == 403
    r = client.post("/api/v1/reports/student-pdf/batch", json=body,
                    headers=PARENT_NOID())
    assert r.json()["generated"] == 0


# --- admin/counselor operations -------------------------------------------

@pytest.mark.parametrize("path,body", [
    ("/api/v1/contacts/sync-access", None),
    ("/api/v1/reports/send-monthly-emails", {"month": "2026-12", "test_mode": False}),
    ("/api/v1/reports/data-quality", {}),
    ("/api/v1/reports/followup-events", {"limit": 5}),
    ("/api/v1/reports/monthly-run",
     {"month": "2026-12", "send_emails": False, "create_followups": False}),
])
def test_admin_counselor_operations(path, body):
    for make in (TEACHER, PARENT):
        assert client.post(path, json=body, headers=make()).status_code == 403, path
    for make in (ADMIN, COUNSELOR):
        assert client.post(path, json=body, headers=make()).status_code == 200, path


# --- class aggregates --------------------------------------------------------

@pytest.mark.parametrize("path,body", [
    ("/api/v1/reports/class-summary", {"month": "2026-12", "class_name": OTHER_CLASS}),
    ("/api/v1/reports/class-summary/structured",
     {"month": "2026-12", "class_name": OTHER_CLASS}),
    ("/api/v1/reports/ask", {"question": "كم عدد الطلاب؟", "class_name": OTHER_CLASS}),
])
def test_class_aggregates_teacher_forced_own_class(path, body):
    assert client.post(path, json=body, headers=PARENT()).status_code == 403
    assert client.post(path, json=body,
                       headers=TEACHER_NOCLASS()).status_code == 403
    r = client.post(path, json=body, headers=TEACHER())
    assert r.status_code == 200
    assert r.json()["stats"]["total_students"] == 1  # own class only
    r = client.post(path, json={"month": "2026-12"} if "ask" not in path
                    else {"question": "كم عدد الطلاب؟"}, headers=COUNSELOR())
    assert r.json()["stats"]["total_students"] == 3  # counselor: all (documented)


# --- sheets import/export ----------------------------------------------------

def test_sheets_import_scoping():
    r = client.post("/api/v1/sheets/import", json={}, headers=PARENT())
    assert [x["student_id"] for x in r.json()["records"]] == [OWN_ID]
    assert r.json()["validation"]["n_rows"] == 1
    r = client.post("/api/v1/sheets/import", json={}, headers=PARENT_NOID())
    assert r.json()["records"] == []
    r = client.post("/api/v1/sheets/import", json={}, headers=TEACHER())
    assert [x["student_id"] for x in r.json()["records"]] == [OWN_ID]
    r = client.post("/api/v1/sheets/import", json={}, headers=TEACHER_NOCLASS())
    assert r.json()["records"] == []
    r = client.post("/api/v1/sheets/import", json={}, headers=COUNSELOR())
    assert len(r.json()["records"]) == 3


def test_sheets_export_scoping():
    assert client.post("/api/v1/sheets/export", json={},
                       headers=PARENT()).status_code == 403
    # Teacher with no payload would export the default cohort -> forbidden.
    assert client.post("/api/v1/sheets/export", json={},
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/sheets/export",
                       json={"student_ids": [OWN_ID]},
                       headers=TEACHER()).status_code == 403
    r = client.post("/api/v1/sheets/export",
                    json={"students": [PAYLOAD_OWN, PAYLOAD_OTHER],
                          "allow_fallback": True}, headers=TEACHER())
    assert r.status_code == 200 and r.json()["rows_synced"] == 1
    # Unknown ids must not fall back to top-25 other students.
    r = client.post("/api/v1/sheets/export",
                    json={"student_ids": ["STU-9999"]}, headers=ADMIN())
    assert r.status_code in (404, 422)


# --- interventions + subject grades -----------------------------------------

def test_interventions_scoping():
    create = lambda sid: {"student_id": sid, "action": "متابعة"}  # noqa: E731
    assert client.post("/api/v1/interventions", json=create(OWN_ID),
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/interventions", json=create(OTHER_ID),
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/interventions", json=create(NOCLASS_ID),
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/interventions", json=create(OWN_ID),
                       headers=TEACHER_NOCLASS()).status_code == 403
    assert client.post("/api/v1/interventions", json=create(OWN_ID),
                       headers=TEACHER()).status_code == 200
    assert client.post("/api/v1/interventions", json=create(OTHER_ID),
                       headers=COUNSELOR()).status_code == 200

    r = client.get("/api/v1/interventions", headers=PARENT())
    assert [i["student_id"] for i in r.json()["interventions"]] == [OWN_ID]
    r = client.get("/api/v1/interventions", headers=PARENT_NOID())
    assert r.json()["interventions"] == []  # fail closed, never all
    assert client.get(f"/api/v1/interventions?student_id={OTHER_ID}",
                      headers=PARENT()).status_code == 403
    r = client.get("/api/v1/interventions", headers=TEACHER())
    assert [i["student_id"] for i in r.json()["interventions"]] == [OWN_ID]
    assert client.get(f"/api/v1/interventions?student_id={OTHER_ID}",
                      headers=TEACHER()).status_code == 403
    r = client.get("/api/v1/interventions", headers=TEACHER_NOCLASS())
    assert r.json()["interventions"] == []
    r = client.get("/api/v1/interventions", headers=COUNSELOR())
    assert len(r.json()["interventions"]) == 3


def test_subject_grades_scoping():
    create = lambda sid: {"student_id": sid, "month": "2026-12",  # noqa: E731
                          "subject": "علوم", "grade_percent": 80,
                          "source_reference": "كشف درجات اختبار",
                          "confirmed": True}
    assert client.post("/api/v1/subject-grades", json=create(OWN_ID),
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/subject-grades", json=create(OTHER_ID),
                       headers=TEACHER()).status_code == 403
    assert client.post("/api/v1/subject-grades", json=create(OWN_ID),
                       headers=TEACHER()).status_code == 200

    r = client.get("/api/v1/subject-grades", headers=PARENT())
    assert [g["student_id"] for g in r.json()["grades"]] == [OWN_ID]
    r = client.get("/api/v1/subject-grades", headers=PARENT_NOID())
    assert r.json()["grades"] == []
    assert client.get(f"/api/v1/subject-grades?student_id={OTHER_ID}",
                      headers=PARENT()).status_code == 403
    r = client.get("/api/v1/subject-grades", headers=TEACHER())
    assert [g["student_id"] for g in r.json()["grades"]] == [OWN_ID]
    assert client.get(f"/api/v1/subject-grades?student_id={OTHER_ID}",
                      headers=TEACHER()).status_code == 403


# --- academic quality / exports ----------------------------------------------

def test_staff_only_academic_endpoints():
    assert client.get("/api/v1/model/evaluation",
                      headers=PARENT()).status_code == 403
    assert client.get("/api/v1/model/evaluation",
                      headers=TEACHER()).status_code == 200
    assert client.post("/api/v1/model/fairness", json={},
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/model/fairness", json={},
                       headers=TEACHER()).status_code == 200
    assert client.get("/api/v1/model/drift", headers=PARENT()).status_code == 403
    assert client.get("/api/v1/model/drift",
                      headers=TEACHER_NOCLASS()).status_code == 403
    assert client.get("/api/v1/model/drift", headers=TEACHER()).status_code == 200
    assert client.get("/api/v1/docs/user-manual.pdf",
                      headers=PARENT()).status_code == 403
    assert client.post("/api/v1/export/publication", json={},
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/export/abstract", json={},
                       headers=PARENT()).status_code == 403
    assert client.post("/api/v1/export/abstract", json={},
                       headers=TEACHER()).status_code == 200


def test_intervention_impact_teacher_scoped_by_class_lookup():
    body = {"month_a": "2026-11", "month_b": "2026-12"}
    assert client.post("/api/v1/reports/intervention-impact", json=body,
                       headers=PARENT()).status_code == 403
    r = client.post("/api/v1/reports/intervention-impact", json=body,
                    headers=TEACHER())
    assert r.status_code == 200
    text = str(r.json())
    assert OTHER_ID not in text and NOCLASS_ID not in text
    r = client.post("/api/v1/reports/intervention-impact", json=body,
                    headers=TEACHER_NOCLASS())
    assert r.status_code == 403


def test_admin_only_research_and_audit():
    for make in (COUNSELOR, TEACHER, PARENT):
        assert client.post("/api/v1/export/research", json={},
                           headers=make()).status_code == 403
        assert client.get("/api/v1/audit", headers=make()).status_code == 403
    assert client.post("/api/v1/export/research", json={},
                       headers=ADMIN()).status_code == 200
    assert client.get("/api/v1/audit", headers=ADMIN()).status_code == 200


def test_predict_upload_scoping():
    import csv
    import io
    buf = io.StringIO()
    rows = [PAYLOAD_OWN, PAYLOAD_OTHER]
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    files = {"file": ("students.csv", buf.getvalue().encode("utf-8"), "text/csv")}
    r = client.post("/api/v1/predict/upload", files=files,
                    data={"horizon": "early"}, headers=PARENT())
    assert r.status_code == 200
    assert [x["student_id"] for x in r.json()["results"]] == [OWN_ID]
    assert r.json()["validation"]["n_rows"] == 1


def test_request_code_generic_and_verify_public():
    r = client.post("/api/v1/auth/request-code",
                    json={"email": "nobody@example.test"})
    assert r.status_code == 200 and r.json()["sent"] is True
    r = client.get("/api/v1/reports/verify/SND-202612-STU1001-1234")
    assert r.status_code == 200 and r.json()["valid"] is False
    assert OWN_ID not in str(r.json())  # no student data in public verify


def test_teacher_publication_and_manual_allowed():
    assert client.get("/api/v1/docs/user-manual.pdf",
                      headers=TEACHER()).status_code == 200
    assert client.post("/api/v1/export/publication", json={},
                       headers=TEACHER()).status_code == 200
