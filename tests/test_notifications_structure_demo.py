"""Notifications + school structure + demo-seed tests for سند.

Fabricated tokens, anonymized fake students/contacts, in-memory Apps
Script transport (read receipts persist as intervention-event rows,
exactly like production). No real codes/passwords/data, no prod writes:
the demo seed is exercised dry-run / against the fake transport only.

Run: python -m pytest tests/test_notifications_structure_demo.py -q
"""

from __future__ import annotations

import itertools
import os
import sys
from datetime import date, timedelta

os.environ.setdefault("APP_SECRET", "test-secret-for-rbac-audit")
os.environ.setdefault("APP_API_KEY", "test-api-key-for-rbac")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")
os.environ.setdefault("ADMIN_EMAILS", "boss@example.test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.core.auth import issue_token  # noqa: E402
from backend.core.notifications import (  # noqa: E402
    READ_MARKER,
    derive_notifications,
    encode_read_event,
    notification_id,
    read_ids_for,
)
from backend.core.structure import build_structure, infer_grade  # noqa: E402
from backend.core.tasks import encode_task_event  # noqa: E402
from scripts.seed_demo_data import (  # noqa: E402
    apply_seed,
    build_demo_cohort,
    dry_run_report,
    plan_cleanup,
)

SECRET = main.get_settings().APP_SECRET
assert SECRET, "APP_SECRET must be set for notification tests"

OWN_ID, OTHER_ID = "STU-1001", "STU-2002"
OWN_CLASS, OTHER_CLASS = "أول متوسط أ", "أول متوسط ب"
TEACHER_EMAIL = "teacher@example.test"
TODAY = date.today()


def _task(task_id, *, student_id="", class_name="", due_days=0,
          assignee="", status="new", title="مهمة متابعة"):
    return encode_task_event({
        "id": task_id, "title": title, "description": "", "status": status,
        "priority": "high",
        "due_date": (TODAY + timedelta(days=due_days)).isoformat(),
        "student_id": student_id, "assignee_email": assignee,
        "assignee_role": "", "class_name": class_name,
        "created_by": "admin@example.test", "created_by_role": "admin",
        "updated_by": "admin@example.test", "updated_by_role": "admin",
        "created_at": "2027-01-01T09:00:00+00:00",
        "updated_at": "2027-01-01T09:00:00+00:00",
        "completed_at": None, "version": 1, "deleted": False,
    })


class FakeTransport:
    """In-memory webhook: students/contacts/interventions/reports/audit."""

    def __init__(self) -> None:
        self.students = [
            {"student_id": OWN_ID, "الفصل": OWN_CLASS,
             "risk_level": "High", "risk_percent": 82.0,
             "updated_at": "2027-01-01T08:00:00+00:00"},
            {"student_id": OTHER_ID, "الفصل": OTHER_CLASS,
             "risk_level": "High", "risk_percent": 77.0,
             "updated_at": "2027-01-01T08:00:00+00:00"},
            {"student_id": "STU-1002", "الفصل": OWN_CLASS,
             "risk_level": "Low", "risk_percent": 12.0},
        ]
        self.contacts = [
            {"name": "معلم أ", "role": "معلم", "email": TEACHER_EMAIL,
             "student_id": "", "class_name": OWN_CLASS,
             "access": "فصل", "active": True},
            {"name": "معلم ب", "role": "معلم",
             "email": "teacher2@example.test", "student_id": "",
             "class_name": OTHER_CLASS, "access": "فصل", "active": True},
            {"name": "مشرف", "role": "إدارة",
             "email": "boss@example.test", "student_id": "",
             "class_name": "", "access": "الكل", "active": True},
            {"name": "مرشد", "role": "مرشد",
             "email": "counselor@example.test", "student_id": "",
             "class_name": "", "access": "الكل", "active": True},
        ]
        self.interventions = [
            {"student_id": OWN_ID, "action": "متابعة حضور",
             "result": "تم التواصل", "notes": "",
             "created_by": "counselor@example.test",
             "created_at": "2027-01-01T10:00:00+00:00"},
            {"student_id": OTHER_ID, "action": "متابعة درجات",
             "result": "", "notes": "",
             "created_by": "admin@example.test",
             "created_at": "2027-01-01T11:00:00+00:00"},
            _task("TASK-OWN", student_id=OWN_ID, class_name=OWN_CLASS,
                  due_days=-1, title="اتصال بولي الأمر"),
            _task("TASK-OTHER", student_id=OTHER_ID,
                  class_name=OTHER_CLASS, due_days=0),
            _task("TASK-FAR", student_id=OWN_ID, class_name=OWN_CLASS,
                  due_days=30),
            _task("TASK-DONE", student_id=OWN_ID, class_name=OWN_CLASS,
                  due_days=-2, status="done"),
        ]
        self.audit_calls: list[dict] = []

    def read_records(self, sheet_id, worksheet_name):
        return [dict(s) for s in self.students]

    def write_records(self, sheet_id, worksheet_name, rows, plans=None):
        self.students.extend(dict(r) for r in rows)
        return len(rows)

    def add_intervention(self, payload):
        self.interventions.append(dict(payload))
        return {"ok": True}

    def list_interventions(self, student_id=""):
        items = [dict(i) for i in self.interventions]
        if student_id:
            items = [i for i in items if i.get("student_id") == student_id]
        return {"interventions": items}

    def get_all_report_sections(self):
        return [
            {"student_id": OWN_ID, "month": "2026-12",
             "risk_level": "High", "risk_percent": 82.0,
             "generated_at": "2026-12-28T09:00:00+00:00"},
            {"student_id": OTHER_ID, "month": "2026-12",
             "risk_level": "Low", "risk_percent": 20.0,
             "generated_at": "2026-12-28T09:00:00+00:00"},
        ]

    def get_audit(self, limit=200):
        return [
            {"time": "2027-01-01T12:00:00+00:00",
             "actor": "counselor@example.test", "role": "مرشد",
             "action": "إضافة تدخل", "target": OWN_ID, "details": ""},
            {"time": "2027-01-01T12:30:00+00:00",
             "actor": "admin@example.test", "role": "إدارة",
             "action": "عرض قائمة المستخدمين", "target": "", "details": ""},
        ][:limit]

    def list_contacts(self):
        return [dict(c) for c in self.contacts]

    def upsert_contacts(self, contacts):
        for contact in contacts:
            key = (contact["email"], contact["role"],
                   contact.get("student_id", ""))
            self.contacts = [
                c for c in self.contacts
                if (c["email"], c["role"], c.get("student_id", "")) != key
            ]
            self.contacts.append(dict(contact))
        return {"ok": True, "rejected": []}

    def delete_contact(self, email, role="", student_id=""):
        before = len(self.contacts)
        self.contacts = [
            c for c in self.contacts
            if not (c["email"] == email and c["role"] == role
                    and c.get("student_id", "") == student_id)
        ]
        return {"ok": True, "deleted": before - len(self.contacts)}

    def sync_contacts_access(self):
        return {"ok": True, "granted": 0, "revoked": 0, "skipped": []}

    def upsert_subject_grade(self, grade):
        return {"ok": True}

    def save_report_section(self, section):
        return {"ok": True}

    def append_audit(self, entry):
        return {"ok": True}


@pytest.fixture()
def fake(monkeypatch):
    transport = FakeTransport()
    monkeypatch.setattr(
        main.AppsScriptTransport, "from_settings",
        classmethod(lambda cls: transport))
    monkeypatch.setattr(
        main, "audit_log",
        lambda **kwargs: transport.audit_calls.append(kwargs))
    return transport


client = TestClient(main.app)
_ip_counter = itertools.count(1)


def headers(role, email=None, **claims):
    token = issue_token(
        SECRET, email=email or f"{role}@example.test", role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.2.0.{next(_ip_counter) % 250 + 1}"}


ADMIN = lambda: headers("admin")  # noqa: E731
COUNSELOR = lambda: headers("counselor")  # noqa: E731
TEACHER = lambda: headers("teacher", email=TEACHER_EMAIL,  # noqa: E731
                          class_name=OWN_CLASS)
TEACHER_NOCLASS = lambda: headers("teacher", email=TEACHER_EMAIL)  # noqa: E731
PARENT = lambda: headers("parent", student_id=OWN_ID)  # noqa: E731
PARENT_NOID = lambda: headers("parent")  # noqa: E731


def kinds(body):
    return [n["kind"] for n in body["notifications"]]


# --- notifications: auth + RBAC scope -------------------------------------

def test_notifications_unauthenticated_401(fake):
    assert client.get("/api/v1/notifications").status_code == 401
    assert client.post(
        "/api/v1/notifications/read-all").status_code == 401
    assert client.post(
        "/api/v1/notifications/NOTIF-x/read").status_code == 401
    assert client.get("/api/v1/structure").status_code == 401


def test_admin_notifications_all_sources(fake):
    r = client.get("/api/v1/notifications?limit=100", headers=ADMIN())
    assert r.status_code == 200, r.text
    body = r.json()
    # 2 high-risk + 2 interventions + 2 reports + 2 tasks due + 1 audit
    # (the admin's own audit entry is excluded).
    assert body["total"] == 9
    assert body["unread_count"] == 9
    assert sorted(set(kinds(body))) == [
        "audit", "high_risk", "intervention", "report", "task_due"]
    assert all(n["read"] is False for n in body["notifications"])
    assert all(n["title_ar"] and n["body_ar"] for n in body["notifications"])
    # Far-future and done tasks never notify.
    titles = " ".join(n["body_ar"] for n in body["notifications"])
    assert "اتصال بولي الأمر" in titles


def test_counselor_gets_no_audit_notifications(fake):
    body = client.get("/api/v1/notifications?limit=100",
                      headers=COUNSELOR()).json()
    assert "audit" not in kinds(body)
    assert body["total"] == 8


def test_teacher_notifications_own_class_only(fake):
    body = client.get("/api/v1/notifications?limit=100",
                      headers=TEACHER()).json()
    # Own class: 1 high-risk + 1 intervention + 1 report + 1 overdue task.
    assert body["total"] == 4
    assert {n["student_id"] for n in body["notifications"]} == {OWN_ID}
    assert "audit" not in kinds(body)


def test_teacher_without_class_sees_only_assigned_tasks(fake):
    fake.interventions.append(_task(
        "TASK-MINE", due_days=1, assignee=TEACHER_EMAIL,
        title="مهمة مسندة إليّ"))
    body = client.get("/api/v1/notifications?limit=100",
                      headers=TEACHER_NOCLASS()).json()
    assert body["total"] == 1
    assert body["notifications"][0]["kind"] == "task_due"


def test_parent_notifications_own_child_only(fake):
    body = client.get("/api/v1/notifications?limit=100",
                      headers=PARENT()).json()
    assert body["total"] == 4
    assert {n["student_id"] for n in body["notifications"]} == {OWN_ID}
    assert "audit" not in kinds(body)


def test_parent_without_student_id_sees_nothing(fake):
    body = client.get("/api/v1/notifications", headers=PARENT_NOID()).json()
    assert body["total"] == 0 and body["unread_count"] == 0


def test_notification_ids_deterministic_and_kind_filter(fake):
    first = client.get("/api/v1/notifications?limit=100",
                       headers=ADMIN()).json()
    second = client.get("/api/v1/notifications?limit=100",
                        headers=ADMIN()).json()
    assert [n["id"] for n in first["notifications"]] == \
        [n["id"] for n in second["notifications"]]
    body = client.get("/api/v1/notifications?kind=high_risk",
                      headers=ADMIN()).json()
    assert body["total"] == 2
    assert set(kinds(body)) == {"high_risk"}
    assert client.get("/api/v1/notifications?kind=bogus",
                      headers=ADMIN()).status_code == 422


# --- notifications: read / read-all persistence ---------------------------

def test_mark_read_persists_per_user(fake):
    body = client.get("/api/v1/notifications?limit=100",
                      headers=TEACHER()).json()
    target = body["notifications"][0]
    r = client.post(f"/api/v1/notifications/{target['id']}/read",
                    headers=TEACHER())
    assert r.status_code == 200, r.text
    assert r.json()["read"] is True
    assert r.json()["already_read"] is False
    assert r.json()["unread_count"] == body["unread_count"] - 1
    # Receipt persisted as an intervention event row.
    assert READ_MARKER in fake.interventions[-1]["notes"]
    # Still read on the next fetch; idempotent second mark.
    again = client.get("/api/v1/notifications?limit=100",
                       headers=TEACHER()).json()
    read_flags = {n["id"]: n["read"] for n in again["notifications"]}
    assert read_flags[target["id"]] is True
    assert again["unread_count"] == body["unread_count"] - 1
    r = client.post(f"/api/v1/notifications/{target['id']}/read",
                    headers=TEACHER())
    assert r.json()["already_read"] is True
    # Another user is unaffected.
    admin = client.get("/api/v1/notifications?limit=100",
                       headers=ADMIN()).json()
    assert {n["id"]: n["read"] for n in admin["notifications"]}[
        target["id"]] is False
    # Unread-only filter.
    unread = client.get("/api/v1/notifications?unread_only=true&limit=100",
                        headers=TEACHER()).json()
    assert target["id"] not in {n["id"] for n in unread["notifications"]}


def test_mark_read_invisible_notification_404(fake):
    # Other class's high-risk event: teacher cannot probe/mark it.
    other_id = notification_id("high_risk", OTHER_ID)
    r = client.post(f"/api/v1/notifications/{other_id}/read",
                    headers=TEACHER())
    assert r.status_code == 404
    r = client.post("/api/v1/notifications/NOTIF-nope/read",
                    headers=ADMIN())
    assert r.status_code == 404


def test_read_all_marks_only_callers_visible(fake):
    r = client.post("/api/v1/notifications/read-all", headers=PARENT())
    assert r.status_code == 200, r.text
    assert r.json()["marked_read"] == 4
    assert r.json()["unread_count"] == 0
    body = client.get("/api/v1/notifications", headers=PARENT()).json()
    assert body["unread_count"] == 0
    # Admin still has everything unread.
    admin = client.get("/api/v1/notifications", headers=ADMIN()).json()
    assert admin["unread_count"] == 9
    # Second read-all is a no-op.
    r = client.post("/api/v1/notifications/read-all", headers=PARENT())
    assert r.json()["marked_read"] == 0


def test_read_receipts_hidden_from_interventions_and_dashboard(fake):
    client.post("/api/v1/notifications/read-all", headers=ADMIN())
    body = client.get("/api/v1/interventions", headers=ADMIN()).json()
    assert all(READ_MARKER not in str(i.get("notes") or "")
               for i in body["interventions"])
    dash = client.get("/api/v1/dashboard/summary", headers=ADMIN()).json()
    assert dash["counts"]["interventions"] == 2


def test_read_event_fold_unit():
    rows = [
        encode_read_event("A@Example.test", ["N1", "N2"], "2027-01-01"),
        encode_read_event("b@example.test", ["N3"], "2027-01-01"),
        {"student_id": OWN_ID, "action": "تدخل", "notes": "عادي"},
    ]
    assert read_ids_for(rows, "a@example.test") == {"N1", "N2"}
    assert read_ids_for(rows, "b@example.test") == {"N3"}
    assert read_ids_for(rows, "c@example.test") == set()


# --- structure -------------------------------------------------------------

def test_structure_admin_full(fake):
    r = client.get("/api/v1/structure", headers=ADMIN())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["counts"] == {
        "grades": 1, "classes": 2, "students": 3,
        "high_risk_students": 2, "teachers": 2,
        "counselors": 1, "supervisors": 1,
    }
    grade = body["grades"][0]
    assert grade["name"] == "أول متوسط"
    assert grade["student_count"] == 3 and grade["class_count"] == 2
    own = next(c for c in body["classes"] if c["name"] == OWN_CLASS)
    assert own["student_count"] == 2 and own["high_risk_count"] == 1
    assert own["teachers"][0]["email"] == TEACHER_EMAIL
    assert body["supervisors"][0]["email"] == "boss@example.test"
    assert body["counselors"][0]["role_ar"] == "مرشد"


def test_structure_teacher_own_class_parent_403(fake):
    body = client.get("/api/v1/structure", headers=TEACHER()).json()
    assert [c["name"] for c in body["classes"]] == [OWN_CLASS]
    assert body["counts"]["students"] == 2
    assert body["supervisors"] == [] and body["counselors"] == []
    assert [t["email"] for t in body["teachers"]] == [TEACHER_EMAIL]
    assert client.get("/api/v1/structure",
                      headers=TEACHER_NOCLASS()).status_code == 403
    assert client.get("/api/v1/structure", headers=PARENT()).status_code == 403
    assert client.get("/api/v1/structure",
                      headers=COUNSELOR()).status_code == 200


def test_infer_grade_unit():
    assert infer_grade("الصف الأول الابتدائي - أ") == "الصف الأول الابتدائي"
    assert infer_grade("أول متوسط/1") == "أول متوسط"
    assert infer_grade("أول متوسط أ") == "أول متوسط"
    assert infer_grade("أ-1") == ""
    assert infer_grade("") == ""
    structure = build_structure(
        [{"student_id": "S1", "الفصل": "أ-1", "grade": "ثالث متوسط"}],
        [])
    assert structure["grades"][0]["name"] == "ثالث متوسط"


def test_structure_teacher_crud_admin_only(fake):
    payload = {"email": "new-teacher@example.test", "name": "معلم جديد",
               "class_name": "ثاني متوسط أ"}
    assert client.post("/api/v1/structure/teachers", json=payload,
                       headers=COUNSELOR()).status_code == 403
    assert client.post("/api/v1/structure/teachers", json=payload,
                       headers=TEACHER()).status_code == 403
    r = client.post("/api/v1/structure/teachers", json=payload,
                    headers=ADMIN())
    assert r.status_code == 201, r.text
    # Duplicate create conflicts; teacher-only class appears in structure.
    assert client.post("/api/v1/structure/teachers", json=payload,
                       headers=ADMIN()).status_code == 409
    body = client.get("/api/v1/structure", headers=ADMIN()).json()
    new_class = next(c for c in body["classes"]
                     if c["name"] == "ثاني متوسط أ")
    assert new_class["student_count"] == 0
    assert new_class["teacher_count"] == 1
    # Move to another class, then delete.
    r = client.patch(
        "/api/v1/structure/teachers/new-teacher@example.test",
        json={"class_name": OWN_CLASS}, headers=ADMIN())
    assert r.status_code == 200
    assert r.json()["user"]["class_name"] == OWN_CLASS
    r = client.delete(
        "/api/v1/structure/teachers/new-teacher@example.test",
        headers=ADMIN())
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert client.delete(
        "/api/v1/structure/teachers/new-teacher@example.test",
        headers=ADMIN()).status_code == 404
    assert any("معلم" in str(c.get("action")) for c in fake.audit_calls)


def test_structure_supervisor_crud_and_lockout_guard(fake):
    payload = {"email": "sup2@example.test", "name": "مشرف ثانٍ"}
    assert client.post("/api/v1/structure/supervisors", json=payload,
                       headers=PARENT()).status_code == 403
    r = client.post("/api/v1/structure/supervisors", json=payload,
                    headers=ADMIN())
    assert r.status_code == 201, r.text
    assert r.json()["user"]["role"] == "إدارة"
    # The sole ADMIN_EMAILS supervisor cannot be deleted/deactivated.
    assert client.delete("/api/v1/structure/supervisors/boss@example.test",
                         headers=ADMIN()).status_code == 409
    assert client.patch("/api/v1/structure/supervisors/boss@example.test",
                        json={"active": False},
                        headers=ADMIN()).status_code == 409
    r = client.delete("/api/v1/structure/supervisors/sup2@example.test",
                      headers=ADMIN())
    assert r.status_code == 200 and r.json()["deleted"] is True


def test_structure_create_class_by_teacher_assignment(fake):
    payload = {"name": "ثالث متوسط ب",
               "teacher_email": "class-teacher@example.test",
               "teacher_name": "معلم الفصل"}
    assert client.post("/api/v1/structure/classes", json=payload,
                       headers=TEACHER()).status_code == 403
    r = client.post("/api/v1/structure/classes", json=payload,
                    headers=ADMIN())
    assert r.status_code == 201, r.text
    assert r.json()["class"]["name"] == "ثالث متوسط ب"
    assert r.json()["class"]["grade"] == "ثالث متوسط"
    body = client.get("/api/v1/structure", headers=ADMIN()).json()
    assert "ثالث متوسط ب" in {c["name"] for c in body["classes"]}
    grades = {g["name"] for g in body["grades"]}
    assert "ثالث متوسط" in grades


# --- demo seed (dry-run / fake transport only) -----------------------------

def test_demo_cohort_labeled_deterministic_realistic():
    cohort = build_demo_cohort(36, month="2026-12")
    again = build_demo_cohort(36, month="2026-12")
    assert cohort["students"] == again["students"]  # deterministic
    students = cohort["students"]
    assert len(students) == 36
    assert all(s["student_id"].startswith("DEMO-STU-") for s in students)
    assert all("تجريبي" in s["الاسم"] for s in students)
    assert all(s["class_name"].startswith("تجريبي") for s in students)
    assert all(s["demo"].startswith("نعم") for s in students)
    levels = {s["risk_level"] for s in students}
    assert levels <= {"Low", "Medium", "High"} and len(levels) >= 2
    assert len(cohort["subject_grades"]) == 36 * 4 * 2
    assert len(cohort["report_sections"]) == 36 * 2
    assert cohort["interventions"]
    assert all(c["email"].endswith("@example.test")
               for c in cohort["contacts"])


def test_demo_dry_run_writes_nothing_and_plans_cleanup():
    cohort = build_demo_cohort(12, month="2026-12")
    existing = [
        {"student_id": "STU-1"}, {"student_id": "STU-1"},
        {"student_id": "TEST-99"}, {"student_id": ""},
        {"student_id": "DEMO-STU-001"},
    ]
    contacts = [
        {"email": "a@example.test", "role": "معلم", "student_id": ""},
        {"email": "a@example.test", "role": "معلم", "student_id": ""},
    ]
    report = dry_run_report(cohort, existing, contacts)
    assert report["mode"] == "dry-run" and report["writes"] == 0
    plan = report["cleanup_plan"]
    assert plan["duplicate_student_ids"] == ["STU-1"]
    assert plan["junk_student_ids"] == ["TEST-99"]
    assert plan["students_missing_id"] == 1
    assert plan["duplicate_contacts"][0]["delete_rows"] == 1
    # plan_cleanup alone never mutates its inputs.
    assert plan_cleanup(existing, contacts) == plan


def test_demo_apply_against_fake_transport_only(fake):
    cohort = build_demo_cohort(6, month="2026-12")
    result = apply_seed(fake, cohort)
    assert result["students_synced"] == 6
    assert result["subject_grades"] == 6 * 4 * 2
    assert result["report_sections"] == 6 * 2
    demo_ids = {s["student_id"] for s in fake.students
                if s["student_id"].startswith("DEMO-STU-")}
    assert len(demo_ids) == 6
    # Demo classes show up in the derived structure, labeled demo.
    body = client.get("/api/v1/structure", headers=ADMIN()).json()
    assert any(c["name"].startswith("تجريبي") for c in body["classes"])


def test_derive_notifications_unit_scope():
    from backend.core.auth import Principal

    parent = Principal(email="p@example.test", role="parent",
                       student_id=OTHER_ID, auth_method="bearer")
    items = derive_notifications(
        parent,
        students=[{"student_id": OWN_ID, "risk_level": "High"},
                  {"student_id": OTHER_ID, "risk_level": "عالية"}],
        audit_entries=[{"actor": "x@example.test", "action": "حذف"}],
        today=TODAY,
    )
    assert len(items) == 1
    assert items[0]["student_id"] == OTHER_ID
    assert items[0]["kind"] == "high_risk"
