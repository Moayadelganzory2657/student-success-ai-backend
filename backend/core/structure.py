"""School structure (الهيكل المدرسي): grades / classes / staff, derived.

There is no structure sheet and no new Apps Script action (Code.gs is
deployed separately), so the structure is derived on every read from data
that already exists:

- classes + student counts + high-risk counts from the students sheet
  (``class_name`` / ``الفصل`` / ``class``);
- grades (الصفوف الدراسية) from an explicit grade field when a student
  row carries one (``grade`` / ``grade_level`` / ``الصف_الدراسي`` /
  ``المرحلة``), otherwise inferred from the class name by stripping a
  trailing section (``الصف الأول الابتدائي - أ`` -> grade
  ``الصف الأول الابتدائي``, ``أول متوسط/1`` -> ``أول متوسط``). A class
  name with no recognizable grade part (e.g. ``أ-1``) groups under
  «غير محدد» — the grade is never invented;
- teachers (معلم) linked to their class, counselors (مرشد) and
  supervisors (مشرف = إدارة role in جهات_الاتصال) from the contacts
  sheet. Supervisors/counselors are school-level: the sheet has no
  per-grade link for them, so none is claimed.

A class that only a teacher points at (no students yet) still appears
with ``student_count`` 0 — that is how an admin creates a class through
the contacts upsert (assign a teacher to the new class name).

RBAC (api/main.py): admin/counselor full structure; teacher only their
own class (with that class's teachers); parent 403 (staff structure,
their scope is their child). Admin CRUD for teachers/supervisors goes
through the existing contacts upsert/delete in api/main.py.
"""

from __future__ import annotations

import re
from typing import Any

from backend.core.arabic import ROLE_AR, normalize_risk_level
from backend.core.auth import normalize_email, normalize_role, record_class_name

UNKNOWN_GRADE_AR = "غير محدد"
UNKNOWN_CLASS_AR = "بدون فصل"

GRADE_FIELDS = (
    "grade", "grade_level", "الصف_الدراسي", "المرحلة", "المرحلة_الدراسية",
    "level",
)
# Words that mark the grade part of a class name.
_GRADE_HINT_RE = re.compile(
    r"(الصف|صف|ابتدائي|متوسط|ثانوي|روضة|تمهيدي|grade|level|\d)",
    re.IGNORECASE,
)
# Trailing section: " - أ", "/1", " ب", "(2)" ...
_SECTION_RE = re.compile(
    r"^(.+?)[\s\-/\\_()]+([أ-يA-Za-z0-9]{1,3})\)?$"
)


def infer_grade(class_name: str) -> str:
    """Grade part of a class name, or '' when not recognizable."""
    name = " ".join(str(class_name or "").split())
    if not name:
        return ""
    match = _SECTION_RE.match(name)
    if match:
        grade = match.group(1).strip(" -/\\_()")
        if grade and _GRADE_HINT_RE.search(grade):
            return grade
    # A bare grade-like name ("أول متوسط") is its own grade.
    if _GRADE_HINT_RE.search(name) and not re.fullmatch(
        r"[أ-يA-Za-z]{1,3}[\s\-/]\d{1,3}", name
    ):
        return name
    return ""


def student_grade(student: dict[str, Any]) -> str:
    for field in GRADE_FIELDS:
        value = str(student.get(field) or "").strip()
        if value:
            return value
    return infer_grade(record_class_name(student)) or UNKNOWN_GRADE_AR


def _contact_view(contact: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize one جهات_الاتصال row (English or Arabic keys)."""
    email = normalize_email(
        contact.get("email") or contact.get("البريد_الإلكتروني"))
    if not email:
        return None
    role = normalize_role(contact.get("role") or contact.get("الدور"))
    active_raw = contact.get("active", contact.get("مفعّل", True))
    if isinstance(active_raw, str):
        active = active_raw.strip().lower() in (
            "نعم", "yes", "true", "1", "مفعّل", "مفعل")
    else:
        active = bool(active_raw)
    return {
        "email": email,
        "name": str(contact.get("name") or contact.get("الاسم") or "").strip(),
        "role": role,
        "role_ar": ROLE_AR.get(role, str(
            contact.get("role") or contact.get("الدور") or "").strip()),
        "class_name": str(
            contact.get("class_name") or contact.get("الفصل") or "").strip(),
        "student_id": str(contact.get("student_id") or "").strip(),
        "active": active,
    }


def build_structure(
    students: list[dict[str, Any]],
    contacts: list[dict[str, Any]],
    *,
    only_class: str | None = None,
) -> dict[str, Any]:
    """Grades -> classes (counts, linked teachers) + staff lists.

    ``only_class`` scopes the result to one class (teacher view): other
    classes/grades and school-level staff lists are omitted.
    """
    people = [p for p in (_contact_view(c) for c in contacts
                          if isinstance(c, dict)) if p]
    teachers = [p for p in people if p["role"] == "teacher"]
    counselors = [p for p in people if p["role"] == "counselor"]
    supervisors = [p for p in people if p["role"] == "admin"]

    classes: dict[str, dict[str, Any]] = {}

    def class_entry(name: str) -> dict[str, Any]:
        return classes.setdefault(name, {
            "name": name,
            "grade": infer_grade(name) or UNKNOWN_GRADE_AR,
            "student_count": 0,
            "high_risk_count": 0,
            "medium_risk_count": 0,
            "low_risk_count": 0,
            "teachers": [],
            "teacher_count": 0,
        })

    for student in students:
        if not isinstance(student, dict):
            continue
        name = record_class_name(student) or UNKNOWN_CLASS_AR
        entry = class_entry(name)
        # An explicit grade field on any student of the class wins over
        # the name inference.
        explicit = next(
            (str(student.get(f) or "").strip() for f in GRADE_FIELDS
             if str(student.get(f) or "").strip()), "")
        if explicit:
            entry["grade"] = explicit
        entry["student_count"] += 1
        level = normalize_risk_level(student.get("risk_level"))
        if level == "High":
            entry["high_risk_count"] += 1
        elif level == "Medium":
            entry["medium_risk_count"] += 1
        elif level == "Low":
            entry["low_risk_count"] += 1

    for teacher in teachers:
        if teacher["class_name"]:
            # Teacher-only class (created by assignment, no students yet).
            class_entry(teacher["class_name"])["teachers"].append({
                "email": teacher["email"], "name": teacher["name"],
                "active": teacher["active"],
            })

    if only_class is not None:
        classes = {k: v for k, v in classes.items() if k == only_class}
        teachers = [t for t in teachers if t["class_name"] == only_class]
        counselors, supervisors = [], []

    class_list = sorted(classes.values(), key=lambda c: c["name"])
    for entry in class_list:
        entry["teachers"].sort(key=lambda t: t["email"])
        entry["teacher_count"] = len(entry["teachers"])

    grades: dict[str, dict[str, Any]] = {}
    for entry in class_list:
        grade = grades.setdefault(entry["grade"], {
            "name": entry["grade"], "classes": [],
            "class_count": 0, "student_count": 0, "high_risk_count": 0,
            "teacher_count": 0,
        })
        grade["classes"].append(entry)
        grade["class_count"] += 1
        grade["student_count"] += entry["student_count"]
        grade["high_risk_count"] += entry["high_risk_count"]
        grade["teacher_count"] += entry["teacher_count"]
    grade_list = sorted(
        grades.values(),
        key=lambda g: (g["name"] == UNKNOWN_GRADE_AR, g["name"]),
    )

    def staff_view(person: dict[str, Any]) -> dict[str, Any]:
        return {
            "email": person["email"], "name": person["name"],
            "role": person["role"], "role_ar": person["role_ar"],
            "class_name": person["class_name"], "active": person["active"],
        }

    counts = {
        "grades": len(grade_list),
        "classes": len(class_list),
        "students": sum(c["student_count"] for c in class_list),
        "high_risk_students": sum(c["high_risk_count"] for c in class_list),
        "teachers": len(teachers),
        "counselors": len(counselors),
        "supervisors": len(supervisors),
    }
    return {
        "grades": grade_list,
        "classes": class_list,
        "teachers": [staff_view(t) for t in
                     sorted(teachers, key=lambda t: t["email"])],
        "counselors": [staff_view(c) for c in
                       sorted(counselors, key=lambda c: c["email"])],
        "supervisors": [staff_view(s) for s in
                        sorted(supervisors, key=lambda s: s["email"])],
        "counts": counts,
        "summary_ar": (
            f"الصفوف الدراسية {counts['grades']} — الفصول "
            f"{counts['classes']} — الطلاب {counts['students']} "
            f"(خطورة عالية {counts['high_risk_students']}) — المعلمون "
            f"{counts['teachers']} — المرشدون {counts['counselors']} — "
            f"المشرفون {counts['supervisors']}."
        ),
        "notes_ar": (
            "الهيكل مشتق من بيانات الطلاب وجهات الاتصال الحالية؛ "
            "المشرفون والمرشدون على مستوى المدرسة (لا يوجد ربط بصف "
            "دراسي في جدول البيانات)، والصف الدراسي يُستنتج من اسم "
            "الفصل عند غياب حقل صريح له."
        ),
    }
