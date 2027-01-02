"""Tasks CRUD (Kanban) + dashboard summary + profile tests for سند.

Fabricated tokens, anonymized fake students, in-memory Apps Script
transport (tasks persist as intervention-event snapshots, exactly like
production). No real codes/passwords/data.

Run: python -m pytest tests/test_tasks_dashboard_profile.py -q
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
from backend.core.google_sheets import GoogleSheetsError  # noqa: E402
from backend.core.ml_engine import load_default_data  # noqa: E402
from backend.core.tasks import TASK_MARKER  # noqa: E402

SETTINGS = main.get_settings()
SECRET = SETTINGS.APP_SECRET
assert SECRET, "APP_SECRET must be set for task tests"

OWN_ID, OTHER_ID, NOCLASS_ID = "STU-1001", "STU-2002", "STU-3003"
OWN_CLASS, OTHER_CLASS = "أ-1", "ب-2"
TEACHER_EMAIL = "teacher@example.test"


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


class FakeTransport:
    """In-memory webhook: interventions list is the task event log."""

    def __init__(self) -> None:
        self.students = [dict(s) for s in STUDENTS]
        self.interventions: list[dict] = [
            {"student_id": OWN_ID, "action": "متابعة حضور",
             "result": "تم التواصل", "notes": "ملاحظة عادية",
             "created_by": "counselor@example.test"},
            {"student_id": OTHER_ID, "action": "متابعة درجات",
             "result": "", "notes": "", "created_by": "admin@example.test"},
        ]
        self.audit_calls: list[dict] = []
        self.fail_students = False
        self.fail_reports = False

    def read_records(self, sheet_id, worksheet_name):
        if self.fail_students:
            raise GoogleSheetsError("boom", "تعذر قراءة الطلاب.", 502)
        return [dict(s) for s in self.students]

    def add_intervention(self, payload):
        self.interventions.append(dict(payload))
        return {"ok": True}

    def list_interventions(self, student_id=""):
        items = [dict(i) for i in self.interventions]
        if student_id:
            items = [i for i in items if i.get("student_id") == student_id]
        return {"interventions": items}

    def get_all_report_sections(self):
        if self.fail_reports:
            raise GoogleSheetsError("boom", "تعذر قراءة التقارير.", 502)
        return [
            {"student_id": OWN_ID, "month": "2026-12",
             "risk_level": "High", "risk_percent": 70.0,
             "generated_at": "2027-01-01T00:00:00+00:00"},
            {"student_id": OTHER_ID, "month": "2026-12",
             "risk_level": "Low", "risk_percent": 10.0,
             "generated_at": "2027-01-01T00:00:00+00:00"},
        ]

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


def headers(role: str, email: str | None = None, **claims) -> dict:
    token = issue_token(
        SECRET, email=email or f"{role}@example.test", role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.1.0.{next(_ip_counter) % 250 + 1}"}


ADMIN = lambda: headers("admin")  # noqa: E731
COUNSELOR = lambda: headers("counselor")  # noqa: E731
TEACHER = lambda: headers("teacher", email=TEACHER_EMAIL,  # noqa: E731
                          class_name=OWN_CLASS)
TEACHER_NOCLASS = lambda: headers("teacher", email=TEACHER_EMAIL)  # noqa: E731
PARENT = lambda: headers("parent", student_id=OWN_ID)  # noqa: E731
PARENT_NOID = lambda: headers("parent")  # noqa: E731


def create(headers_fn, **overrides):
    payload = {"title": "متابعة الطالب", "student_id": OWN_ID}
    payload.update(overrides)
    return client.post("/api/v1/tasks", json=payload, headers=headers_fn())


# --- authentication + profile ---------------------------------------------

def test_unauthenticated_401(fake):
    assert client.get("/api/v1/tasks").status_code == 401
    assert client.post("/api/v1/tasks", json={"title": "x"}).status_code == 401
    assert client.get("/api/v1/dashboard/summary").status_code == 401
    assert client.get("/api/v1/me/profile").status_code == 401


def test_profile_per_role(fake):
    r = client.get("/api/v1/me/profile", headers=ADMIN())
    assert r.status_code == 200
    body = r.json()
    assert body["role"] == "admin" and body["role_ar"] == "إدارة"
    assert body["scope"]["type"] == "all" and body["read_only"] is False
    assert "users:manage" in body["permissions"]
    assert body["profile"]["email"] == "admin@example.test"

    body = client.get("/api/v1/me/profile", headers=TEACHER()).json()
    assert body["role_ar"] == "معلم" and body["class_name"] == OWN_CLASS
    assert body["scope"] == {"type": "class", "type_ar": "فصل",
                             "class_name": OWN_CLASS, "student_id": ""}

    body = client.get("/api/v1/me/profile", headers=PARENT()).json()
    assert body["role_ar"] == "ولي أمر" and body["read_only"] is True
    assert body["scope"]["type"] == "student"
    assert body["student_id"] == OWN_ID
    assert "tasks:read_own_child" in body["permissions"]


# --- CRUD + persistence + audit --------------------------------------------

def test_admin_task_crud_persistence_and_audit(fake):
    r = create(ADMIN, title="اتصال بولي الأمر", priority="high",
               due_date="2020-01-01", assignee_email="counselor@example.test",
               assignee_role="مرشد")
    assert r.status_code == 201, r.text
    task = r.json()["task"]
    assert task["id"].startswith("TASK-")
    assert task["status"] == "new" and task["status_ar"] == "جديدة"
    assert task["priority"] == "high" and task["priority_ar"] == "عالية"
    assert task["class_name"] == OWN_CLASS  # inferred from the student
    assert task["assignee_role"] == "counselor"
    assert task["is_overdue"] is True
    assert task["created_by"] == "admin@example.test" and task["version"] == 1
    assert task["audit"]["created_by"] == "admin@example.test"
    # Persisted as an intervention event carrying the JSON snapshot.
    assert TASK_MARKER in fake.interventions[-1]["notes"]
    assert fake.interventions[-1]["action"].startswith("مهمة:")

    task_id = task["id"]
    r = client.get(f"/api/v1/tasks/{task_id}", headers=COUNSELOR())
    assert r.status_code == 200 and r.json()["id"] == task_id

    r = client.patch(f"/api/v1/tasks/{task_id}",
                     json={"status": "قيد التنفيذ"}, headers=COUNSELOR())
    assert r.status_code == 200
    assert r.json()["status"] == "in_progress" and r.json()["version"] == 2
    assert r.json()["completed_at"] is None

    r = client.patch(f"/api/v1/tasks/{task_id}",
                     json={"status": "done"}, headers=ADMIN())
    assert r.json()["status_ar"] == "منجزة"
    assert r.json()["completed_at"] and r.json()["is_overdue"] is False

    r = client.patch(f"/api/v1/tasks/{task_id}",
                     json={"status": "waiting", "due_date": None},
                     headers=ADMIN())
    assert r.json()["completed_at"] is None and r.json()["due_date"] is None

    r = client.delete(f"/api/v1/tasks/{task_id}", headers=ADMIN())
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert client.get(f"/api/v1/tasks/{task_id}",
                      headers=ADMIN()).status_code == 404
    listed = client.get("/api/v1/tasks", headers=ADMIN()).json()
    assert listed["total"] == 0 and listed["tasks"] == []
    actions = [c["action"] for c in fake.audit_calls]
    assert actions == ["إنشاء مهمة", "تحديث مهمة", "تحديث مهمة",
                       "تحديث مهمة", "حذف مهمة"]


def test_task_list_filters_columns_counts(fake):
    create(ADMIN, title="أولى", status="new", priority="low")
    create(ADMIN, title="ثانية", status="in_progress", priority="urgent",
           student_id=OTHER_ID)
    create(ADMIN, title="عامة", student_id="", status="waiting")
    body = client.get("/api/v1/tasks", headers=ADMIN()).json()
    assert body["total"] == 3 and body["count"] == 3
    assert body["counts_by_status"] == {
        "new": 1, "in_progress": 1, "waiting": 1, "done": 0}
    assert [t["title"] for t in body["columns"]["waiting"]] == ["عامة"]
    general = body["columns"]["waiting"][0]
    assert general["student_id"] == "" and general["class_name"] == ""

    body = client.get("/api/v1/tasks?status=جديدة", headers=ADMIN()).json()
    assert [t["title"] for t in body["tasks"]] == ["أولى"]
    assert body["counts_by_status"]["in_progress"] == 1  # full scope counts
    body = client.get(f"/api/v1/tasks?student_id={OTHER_ID}",
                      headers=ADMIN()).json()
    assert [t["title"] for t in body["tasks"]] == ["ثانية"]
    assert body["tasks"][0]["class_name"] == OTHER_CLASS
    body = client.get("/api/v1/tasks?priority=عاجلة&search=ثان",
                      headers=ADMIN()).json()
    assert body["total"] == 1
    body = client.get("/api/v1/tasks?limit=2&offset=2", headers=ADMIN()).json()
    assert body["count"] == 1 and body["total"] == 3


def test_task_validation_arabic_422(fake):
    for payload in (
        {"title": "  "},
        {"title": "x", "status": "bogus"},
        {"title": "x", "priority": "bogus"},
        {"title": "x", "due_date": "2027-13-40"},
        {"title": "x", "student_id": "bad id!"},
        {"title": "x", "assignee_email": "not-an-email"},
        {"title": "x", "assignee_role": "bogus"},
    ):
        r = client.post("/api/v1/tasks", json=payload, headers=ADMIN())
        assert r.status_code == 422, payload
        assert r.json()["message_ar"]
    assert client.get("/api/v1/tasks?status=bogus",
                      headers=ADMIN()).status_code == 422


# --- RBAC: teacher / parent -------------------------------------------------

def test_teacher_scope_own_class_or_assigned(fake):
    # Own-class student (assigned to counselor: class visibility only)
    # + general self-assigned: allowed.
    assert create(TEACHER, title="فصلي",
                  assignee_email="counselor@example.test",
                  assignee_role="counselor").status_code == 201
    r = client.post("/api/v1/tasks", json={"title": "عامة لي"},
                    headers=TEACHER())
    assert r.status_code == 201
    assert r.json()["assignee_email"] == TEACHER_EMAIL
    # Other-class student is denied even when self-assigned.
    assert create(TEACHER, title="غيري", student_id=OTHER_ID,
                  assignee_email=TEACHER_EMAIL).status_code == 403
    # General task for another class / another assignee: denied.
    assert client.post(
        "/api/v1/tasks",
        json={"title": "لغيري", "class_name": OTHER_CLASS,
              "assignee_email": "counselor@example.test"},
        headers=TEACHER()).status_code == 403
    # Admin assigns a cross-class task to the teacher: visible + writable.
    assigned = create(ADMIN, title="مسندة لي", student_id=OTHER_ID,
                      assignee_email=TEACHER_EMAIL,
                      assignee_role="teacher").json()["task"]
    hidden = create(ADMIN, title="مخفية", student_id=OTHER_ID).json()["task"]
    titles = [t["title"] for t in
              client.get("/api/v1/tasks", headers=TEACHER()).json()["tasks"]]
    assert set(titles) == {"فصلي", "عامة لي", "مسندة لي"}
    r = client.patch(f"/api/v1/tasks/{assigned['id']}",
                     json={"status": "in_progress"}, headers=TEACHER())
    assert r.status_code == 200
    # ...but the teacher cannot re-link it to another student or move class.
    assert client.patch(
        f"/api/v1/tasks/{assigned['id']}",
        json={"student_id": NOCLASS_ID}, headers=TEACHER()).status_code == 403
    assert client.get(f"/api/v1/tasks/{hidden['id']}",
                      headers=TEACHER()).status_code == 403
    assert client.patch(f"/api/v1/tasks/{hidden['id']}",
                        json={"status": "done"},
                        headers=TEACHER()).status_code == 403
    assert client.delete(f"/api/v1/tasks/{hidden['id']}",
                         headers=TEACHER()).status_code == 403
    # Teacher without a class claim sees only assigned tasks.
    titles = [t["title"] for t in client.get(
        "/api/v1/tasks", headers=TEACHER_NOCLASS()).json()["tasks"]]
    assert set(titles) == {"عامة لي", "مسندة لي"}
    assert create(TEACHER_NOCLASS, title="بلا فصل").status_code == 403


def test_parent_read_only_own_child(fake):
    own = create(ADMIN, title="لطفلي").json()["task"]
    other = create(ADMIN, title="لغيري", student_id=OTHER_ID).json()["task"]
    create(ADMIN, title="عامة", student_id="")
    body = client.get("/api/v1/tasks", headers=PARENT()).json()
    assert [t["title"] for t in body["tasks"]] == ["لطفلي"]
    assert client.get(f"/api/v1/tasks/{own['id']}",
                      headers=PARENT()).status_code == 200
    assert client.get(f"/api/v1/tasks/{other['id']}",
                      headers=PARENT()).status_code == 403
    assert client.get(f"/api/v1/tasks?student_id={OTHER_ID}",
                      headers=PARENT()).status_code == 403
    assert create(PARENT, title="من ولي الأمر").status_code == 403
    assert client.patch(f"/api/v1/tasks/{own['id']}",
                        json={"status": "done"},
                        headers=PARENT()).status_code == 403
    assert client.delete(f"/api/v1/tasks/{own['id']}",
                         headers=PARENT()).status_code == 403
    body = client.get("/api/v1/tasks", headers=PARENT_NOID()).json()
    assert body["tasks"] == [] and body["total"] == 0  # fail closed


def test_counselor_sees_and_manages_all(fake):
    task = create(ADMIN, title="للمرشد", student_id=OTHER_ID).json()["task"]
    body = client.get("/api/v1/tasks", headers=COUNSELOR()).json()
    assert body["total"] == 1
    r = client.patch(f"/api/v1/tasks/{task['id']}",
                     json={"assignee_email": "counselor@example.test",
                           "assignee_role": "counselor"},
                     headers=COUNSELOR())
    assert r.status_code == 200
    assert client.delete(f"/api/v1/tasks/{task['id']}",
                         headers=COUNSELOR()).status_code == 200


# --- dashboard summary -------------------------------------------------------

def test_dashboard_admin_counts_and_recent(fake):
    create(ADMIN, title="متأخرة", due_date="2020-01-01")
    create(ADMIN, title="منجزة", status="done", student_id=OTHER_ID)
    r = client.get("/api/v1/dashboard/summary", headers=ADMIN())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["generated_at"] and body["errors"] == {}
    counts = body["counts"]
    assert counts["students"] == 3 and counts["classes"] == 2
    assert counts["high_risk"] + counts["medium_risk"] \
        + counts["low_risk"] == 3
    assert counts["tasks"] == 2 and counts["tasks_open"] == 1
    assert counts["tasks_done"] == 1 and counts["tasks_overdue"] == 1
    assert counts["interventions"] == 2  # task events are not interventions
    assert counts["report_sections"] == 2
    assert counts["pending_approvals"] == 0
    assert body["tasks_by_status"]["done"] == 1
    assert {t["title"] for t in body["recent_tasks"]} == {"متأخرة", "منجزة"}
    assert len(body["recent"]["interventions"]) == 2
    assert len(body["recent_reports"]) == 2
    assert "الطلاب 3" in body["summary_ar"]


def test_dashboard_teacher_and_parent_scoped(fake):
    create(ADMIN, title="فصل المعلم")
    create(ADMIN, title="مسندة للمعلم", student_id=OTHER_ID,
           assignee_email=TEACHER_EMAIL, assignee_role="teacher")
    create(ADMIN, title="مخفية", student_id=OTHER_ID)

    body = client.get("/api/v1/dashboard/summary", headers=TEACHER()).json()
    assert body["counts"]["students"] == 1
    assert body["counts"]["tasks"] == 2
    assert body["counts"]["interventions"] == 1
    assert body["counts"]["report_sections"] == 1
    assert body["counts"]["pending_approvals"] is None
    assert body["scope"]["class_name"] == OWN_CLASS

    body = client.get("/api/v1/dashboard/summary", headers=PARENT()).json()
    assert body["counts"]["students"] == 1
    assert body["counts"]["tasks"] == 1
    assert body["recent_tasks"][0]["title"] == "فصل المعلم"
    assert body["counts"]["interventions"] == 1
    assert body["scope"]["read_only"] is True


def test_dashboard_graceful_without_transport(fake, monkeypatch):
    monkeypatch.setattr(main.AppsScriptTransport, "from_settings",
                        classmethod(lambda cls: None))
    r = client.get("/api/v1/dashboard/summary", headers=ADMIN())
    assert r.status_code == 200
    body = r.json()
    assert body["generated_at"] and body["errors"]["sheets"]
    assert body["counts"]["students"] == 0 and body["counts"]["tasks"] == 0
    assert body["recent_tasks"] == [] and body["recent_reports"] == []


def test_dashboard_graceful_partial_failures(fake):
    create(ADMIN, title="تبقى ظاهرة")
    fake.fail_students = True
    fake.fail_reports = True
    r = client.get("/api/v1/dashboard/summary", headers=ADMIN())
    assert r.status_code == 200
    body = r.json()
    assert body["counts"]["students"] == 0 and "students" in body["errors"]
    assert "report_sections" in body["errors"]
    # Tasks source still works and is reported honestly.
    assert body["counts"]["tasks"] == 1
    assert body["recent_tasks"][0]["title"] == "تبقى ظاهرة"
