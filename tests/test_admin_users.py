"""Admin user management tests (إدارة المستخدمين / جهات_الاتصال).

Fabricated tokens + in-memory mock Apps Script transport only — no real
emails, codes, or sheet data. Covers GET/POST/PATCH/DELETE
/api/v1/admin/users: admin ok, counselor/teacher/parent 403,
unauthenticated 401, validation, ambiguity, self-lockout / last-admin
guards, best-effort sync_contacts_access, and audit logging.

Run: python -m pytest tests/test_admin_users.py -q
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

SETTINGS = main.get_settings()
SECRET = SETTINGS.APP_SECRET
assert SECRET, "APP_SECRET must be set for admin-users tests"

BOSS = "boss@example.test"          # sole ADMIN_EMAILS admin (fixture)
ADMIN = "admin@example.test"        # إدارة contact, not in ADMIN_EMAILS
TEACHER = "teacher@example.test"
PARENT = "parent@example.test"


def _contact(email, role, access, *, name="", class_name="",
             student_id="", active=True):
    return {"name": name, "role": role, "email": email,
            "student_id": student_id, "class_name": class_name,
            "access": access, "active": active}


def _seed() -> list[dict]:
    return [
        _contact(BOSS, "إدارة", "الكل", name="المدير"),
        _contact(ADMIN, "إدارة", "الكل", name="إداري"),
        _contact("counselor@example.test", "مرشد", "الكل", name="المرشد"),
        _contact(TEACHER, "معلم", "فصل", name="المعلم", class_name="أ-1"),
        _contact(PARENT, "ولي أمر", "طالب", name="ولي الأمر",
                 student_id="STU-1001"),
    ]


class FakeTransport:
    """In-memory Apps Script stand-in keyed email|student_id|role,
    mirroring upsert_contacts / list_contacts / delete_contact."""

    def __init__(self) -> None:
        self.contacts = _seed()
        self.sync_calls = 0
        self.sync_fails = False
        self.audit_entries: list[dict] = []

    def list_contacts(self):
        return [dict(c) for c in self.contacts]

    def upsert_contacts(self, contacts):
        inserted = updated = 0
        for contact in contacts:
            key = (contact["email"], contact["student_id"], contact["role"])
            for i, existing in enumerate(self.contacts):
                if (existing["email"], existing["student_id"],
                        existing["role"]) == key:
                    self.contacts[i] = dict(contact)
                    updated += 1
                    break
            else:
                self.contacts.append(dict(contact))
                inserted += 1
        return {"inserted": inserted, "updated": updated, "rejected": []}

    def delete_contact(self, email, role="", student_id=""):
        matches = [c for c in self.contacts
                   if c["email"] == email and c["role"] == role
                   and c["student_id"] == student_id]
        if len(matches) != 1:
            return {"deleted": 0}
        self.contacts.remove(matches[0])
        return {"deleted": 1, "email": email, "role": role,
                "student_id": student_id}

    def sync_contacts_access(self):
        self.sync_calls += 1
        if self.sync_fails:
            raise GoogleSheetsError("sync boom", "فشلت المزامنة",
                                    status_code=502)
        return {"granted": 1, "revoked": 0, "skipped": []}

    def append_audit(self, entry):
        self.audit_entries.append(dict(entry))
        return {"ok": True}


client = TestClient(main.app)
_ip_counter = itertools.count(1)


def headers(role: str, email: str | None = None, **claims) -> dict:
    token = issue_token(SECRET, email=email or f"{role}@example.test",
                        role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.1.0.{next(_ip_counter) % 250 + 1}"}


ADMIN_H = lambda: headers("admin", email=ADMIN)  # noqa: E731
BOSS_H = lambda: headers("admin", email=BOSS)  # noqa: E731


@pytest.fixture()
def fake(monkeypatch):
    transport = FakeTransport()
    monkeypatch.setattr(
        main.AppsScriptTransport, "from_settings",
        classmethod(lambda cls: transport))
    monkeypatch.setattr(SETTINGS, "ADMIN_EMAILS", BOSS)
    audits: list[dict] = []
    monkeypatch.setattr(
        main, "audit_log",
        lambda **kwargs: audits.append(kwargs))
    transport.audits = audits
    return transport


# --- auth gate: unauth 401, non-admin 403, on every method ----------------

@pytest.mark.parametrize("method,path,body", [
    ("get", "/api/v1/admin/users", None),
    ("post", "/api/v1/admin/users",
     {"email": "new@example.test", "role": "مرشد"}),
    ("patch", f"/api/v1/admin/users/{TEACHER}", {"name": "جديد"}),
    ("delete", f"/api/v1/admin/users/{TEACHER}", None),
])
def test_unauthenticated_401(fake, method, path, body):
    assert client.request(method, path, json=body).status_code == 401


@pytest.mark.parametrize("role,claims", [
    ("counselor", {}),
    ("teacher", {"class_name": "أ-1"}),
    ("parent", {"student_id": "STU-1001"}),
])
@pytest.mark.parametrize("method,path,body", [
    ("get", "/api/v1/admin/users", None),
    ("post", "/api/v1/admin/users",
     {"email": "new@example.test", "role": "مرشد"}),
    ("patch", f"/api/v1/admin/users/{TEACHER}", {"name": "جديد"}),
    ("delete", f"/api/v1/admin/users/{TEACHER}", None),
])
def test_non_admin_403(fake, role, claims, method, path, body):
    r = client.request(
        method, path, json=body, headers=headers(role, **claims))
    assert r.status_code == 403
    assert fake.sync_calls == 0  # nothing written


# --- GET -------------------------------------------------------------------

def test_admin_list_users(fake):
    r = client.get("/api/v1/admin/users", headers=ADMIN_H())
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 5
    by_email = {u["email"]: u for u in data["users"]}
    assert by_email[BOSS]["role"] == "إدارة"
    assert by_email[BOSS]["is_admin_email"] is True
    assert by_email[TEACHER]["scope"] == "فصل"
    assert by_email[TEACHER]["class_name"] == "أ-1"
    assert by_email[PARENT]["student_id"] == "STU-1001"
    assert by_email[PARENT]["role_en"] == "parent"
    assert [a["action"] for a in fake.audits] == ["عرض قائمة المستخدمين"]


# --- POST ------------------------------------------------------------------

def test_admin_create_teacher_and_parent(fake):
    r = client.post("/api/v1/admin/users", headers=ADMIN_H(), json={
        "email": "New.Teacher@Example.Test", "name": "معلمة جديدة",
        "role": "معلم", "class_name": "ب-2"})
    assert r.status_code == 201
    user = r.json()["user"]
    assert user["email"] == "new.teacher@example.test"
    assert user["scope"] == "فصل" and user["active"] is True
    assert r.json()["sync_access"]["ok"] is True
    assert fake.sync_calls == 1

    r = client.post("/api/v1/admin/users", headers=ADMIN_H(), json={
        "email": "mum@example.test", "role": "parent",  # English alias
        "scope": "student", "student_id": "STU-2002", "active": "نعم"})
    assert r.status_code == 201
    assert r.json()["user"]["role"] == "ولي أمر"
    assert r.json()["user"]["scope"] == "طالب"
    assert [a["action"] for a in fake.audits] == [
        "إضافة مستخدم", "إضافة مستخدم"]


@pytest.mark.parametrize("body", [
    {"email": "not-an-email", "role": "مرشد"},
    {"email": "x@example.test", "role": "طالب"},                # bad role
    {"email": "x@example.test", "role": "مرشد", "scope": "مدرسة"},
    {"email": "x@example.test", "role": "معلم", "scope": "الكل",
     "class_name": "أ-1"},                                      # scope≠role
    {"email": "x@example.test", "role": "معلم"},                # no class
    {"email": "x@example.test", "role": "ولي أمر"},             # no student
    {"email": "x@example.test", "role": "ولي أمر",
     "student_id": "bad id!"},                                  # bad student
])
def test_create_validation_422(fake, body):
    r = client.post("/api/v1/admin/users", headers=ADMIN_H(), json=body)
    assert r.status_code == 422
    assert r.json()["message_ar"]
    assert fake.sync_calls == 0


def test_create_duplicate_409(fake):
    r = client.post("/api/v1/admin/users", headers=ADMIN_H(), json={
        "email": TEACHER, "role": "معلم", "class_name": "أ-1"})
    assert r.status_code == 409
    assert r.json()["error_code"] == "USER_EXISTS"


def test_create_sync_failure_is_best_effort(fake):
    fake.sync_fails = True
    r = client.post("/api/v1/admin/users", headers=ADMIN_H(), json={
        "email": "new@example.test", "role": "مرشد"})
    assert r.status_code == 201
    assert r.json()["sync_access"]["ok"] is False
    assert any(c["email"] == "new@example.test" for c in fake.contacts)


# --- PATCH -----------------------------------------------------------------

def test_patch_name_and_active(fake):
    r = client.patch(f"/api/v1/admin/users/{TEACHER}", headers=ADMIN_H(),
                     json={"name": "اسم محدث", "active": False})
    assert r.status_code == 200
    user = r.json()["user"]
    assert user["name"] == "اسم محدث" and user["active"] is False
    assert user["class_name"] == "أ-1"  # untouched fields kept
    assert fake.sync_calls == 1
    assert fake.audits[-1]["action"] == "تعديل مستخدم"


def test_patch_role_change_moves_row_and_clears_class(fake):
    r = client.patch(f"/api/v1/admin/users/{TEACHER}", headers=ADMIN_H(),
                     json={"role": "مرشد"})
    assert r.status_code == 200
    user = r.json()["user"]
    assert user["role"] == "مرشد" and user["scope"] == "الكل"
    assert user["class_name"] == ""
    rows = [c for c in fake.contacts if c["email"] == TEACHER]
    assert len(rows) == 1 and rows[0]["role"] == "مرشد"  # old row deleted


def test_patch_parent_student_change(fake):
    r = client.patch(f"/api/v1/admin/users/{PARENT}", headers=ADMIN_H(),
                     json={"student_id": "STU-9999"})
    assert r.status_code == 200
    rows = [c for c in fake.contacts if c["email"] == PARENT]
    assert [row["student_id"] for row in rows] == ["STU-9999"]


def test_patch_not_found_404_and_bad_email_422(fake):
    r = client.patch("/api/v1/admin/users/ghost@example.test",
                     headers=ADMIN_H(), json={"name": "x"})
    assert r.status_code == 404
    r = client.patch("/api/v1/admin/users/not-an-email",
                     headers=ADMIN_H(), json={"name": "x"})
    assert r.status_code == 422


def test_patch_ambiguous_email_needs_selector(fake):
    fake.contacts.append(_contact(
        PARENT, "ولي أمر", "طالب", name="ولي الأمر",
        student_id="STU-2002"))
    r = client.patch(f"/api/v1/admin/users/{PARENT}", headers=ADMIN_H(),
                     json={"active": False})
    assert r.status_code == 409
    assert r.json()["error_code"] == "USER_AMBIGUOUS"
    r = client.patch(
        f"/api/v1/admin/users/{PARENT}?student_id=STU-2002",
        headers=ADMIN_H(), json={"active": False})
    assert r.status_code == 200
    rows = {c["student_id"]: c for c in fake.contacts
            if c["email"] == PARENT}
    assert rows["STU-2002"]["active"] is False
    assert rows["STU-1001"]["active"] is True


def test_patch_teacher_without_class_422(fake):
    r = client.patch(f"/api/v1/admin/users/{TEACHER}", headers=ADMIN_H(),
                     json={"class_name": ""})
    assert r.status_code == 422


# --- DELETE ----------------------------------------------------------------

def test_delete_user(fake):
    r = client.delete(f"/api/v1/admin/users/{TEACHER}", headers=ADMIN_H())
    assert r.status_code == 200
    assert r.json()["deleted"] is True
    assert r.json()["sync_access"]["ok"] is True
    assert not any(c["email"] == TEACHER for c in fake.contacts)
    assert fake.audits[-1]["action"] == "حذف مستخدم"


def test_delete_not_found_404(fake):
    r = client.delete("/api/v1/admin/users/ghost@example.test",
                      headers=ADMIN_H())
    assert r.status_code == 404


def test_delete_ambiguous_then_selector(fake):
    fake.contacts.append(_contact(
        PARENT, "ولي أمر", "طالب", student_id="STU-2002"))
    r = client.delete(f"/api/v1/admin/users/{PARENT}", headers=ADMIN_H())
    assert r.status_code == 409
    r = client.delete(
        f"/api/v1/admin/users/{PARENT}?role=ولي أمر&student_id=STU-1001",
        headers=ADMIN_H())
    assert r.status_code == 200
    rows = [c for c in fake.contacts if c["email"] == PARENT]
    assert [row["student_id"] for row in rows] == ["STU-2002"]


# --- self-lockout / last-admin guards ---------------------------------------

def test_self_delete_deactivate_demote_blocked(fake):
    assert client.delete(f"/api/v1/admin/users/{ADMIN}",
                         headers=ADMIN_H()).status_code == 409
    r = client.patch(f"/api/v1/admin/users/{ADMIN}", headers=ADMIN_H(),
                     json={"active": False})
    assert r.status_code == 409
    assert r.json()["error_code"] == "SELF_LOCKOUT"
    r = client.patch(f"/api/v1/admin/users/{ADMIN}", headers=ADMIN_H(),
                     json={"role": "مرشد"})
    assert r.status_code == 409
    # Renaming yourself is fine.
    r = client.patch(f"/api/v1/admin/users/{ADMIN}", headers=ADMIN_H(),
                     json={"name": "أنا"})
    assert r.status_code == 200


def test_last_admin_emails_admin_protected(fake):
    # BOSS is the sole ADMIN_EMAILS admin; another admin cannot remove,
    # deactivate, or demote that row.
    assert client.delete(f"/api/v1/admin/users/{BOSS}",
                         headers=ADMIN_H()).status_code == 409
    r = client.patch(f"/api/v1/admin/users/{BOSS}", headers=ADMIN_H(),
                     json={"active": False})
    assert r.status_code == 409
    assert r.json()["error_code"] == "LAST_ADMIN"
    assert client.patch(f"/api/v1/admin/users/{BOSS}", headers=ADMIN_H(),
                        json={"role": "معلم",
                              "class_name": "أ-1"}).status_code == 409
    assert any(c["email"] == BOSS and c["active"] for c in fake.contacts)


def test_last_active_admin_protected_without_env_admins(fake, monkeypatch):
    monkeypatch.setattr(SETTINGS, "ADMIN_EMAILS", "")
    fake.contacts = [c for c in fake.contacts if c["email"] != ADMIN]
    # BOSS is now the only active إدارة contact; ADMIN_H is a different
    # admin token, so only the last-admin guard can block this.
    r = client.delete(f"/api/v1/admin/users/{BOSS}", headers=ADMIN_H())
    assert r.status_code == 409
    assert r.json()["error_code"] == "LAST_ADMIN"
    r = client.patch(f"/api/v1/admin/users/{BOSS}", headers=ADMIN_H(),
                     json={"active": False})
    assert r.status_code == 409


def test_other_admin_can_be_removed_when_admins_remain(fake):
    # ADMIN (إدارة contact) removed by BOSS: BOSS remains, so allowed.
    r = client.delete(f"/api/v1/admin/users/{ADMIN}", headers=BOSS_H())
    assert r.status_code == 200
    assert not any(c["email"] == ADMIN for c in fake.contacts)
