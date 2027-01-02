"""Notifications (الإشعارات): real events derived from stored data.

There is no notifications sheet and no new Apps Script action (Code.gs is
deployed separately from this repo). A notification is therefore *derived*
on every read from data that already exists:

- ``high_risk``    students whose stored risk_level is High
- ``intervention`` intervention rows (تدخلات) in the caller's scope
- ``report``       monthly report sections (أقسام التقارير) in scope
- ``task_due``     open tasks overdue / due today / due within 3 days
- ``audit``        audit-log entries — admin only (the audit endpoint is
                   admin-only, so its events must not leak to other roles)

IDs are deterministic (hash of kind + source key), so the same event keeps
the same id across reads/restarts. Read state is the only thing persisted:
marking read appends one intervention row carrying a
``[SANAD_NOTIF_READ_V1]`` JSON receipt {email, ids, read_at} — the same
event-log pattern tasks use (backend/core/tasks.py), durable in the same
Google Sheet with the already-deployed Code.gs. Receipts are per user
(email), so one user reading a notification never marks it read for
another. Receipt rows are filtered out of intervention listings.

RBAC (enforced with helpers here + api/main.py), fail closed:
- admin/counselor: all students/interventions/reports/tasks; audit admin
  only.
- teacher: own class students (+ tasks assigned to them); a teacher
  without a class claim sees only tasks assigned to their email.
- parent: own child only (interventions/reports/tasks/high-risk of that
  child); a parent token without student_id sees nothing.
- unknown roles: nothing (api/main.py already 403s unknown roles).
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Any

from backend.core.arabic import normalize_risk_level, risk_label_ar
from backend.core.auth import (
    Principal,
    can_access_record,
    normalize_email,
    record_class_name,
)
from backend.core.tasks import (
    GENERAL_STUDENT_ID,
    can_view_task,
    fold_task_events,
    is_task_event,
)

READ_MARKER = "[SANAD_NOTIF_READ_V1]"

KIND_AR = {
    "high_risk": "خطورة عالية",
    "intervention": "تدخل",
    "report": "تقرير شهري",
    "task_due": "مهمة مستحقة",
    "audit": "سجل التدقيق",
}
SEVERITY_AR = {"info": "معلومة", "warning": "تنبيه", "critical": "عاجل"}

PERSISTENCE_NOTICE_AR = (
    "الإشعارات مشتقة لحظيًا من البيانات الحقيقية (التدخلات والتقارير "
    "والطلاب عاليي الخطورة والمهام المستحقة وسجل التدقيق للإدارة)، "
    "وحالة «مقروء» محفوظة لكل مستخدم في جدول البيانات نفسه."
)

# Open tasks due within this many days (or overdue) notify.
TASK_DUE_WINDOW_DAYS = 3
# Cap ids stored in one read-all receipt (sheet cell stays sane).
MAX_RECEIPT_IDS = 1000


def notification_id(kind: str, *key_parts: Any) -> str:
    """Deterministic id: same source event -> same id on every read."""
    raw = "|".join([kind, *(str(p or "").strip() for p in key_parts)])
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"NOTIF-{kind}-{digest}"


def _text(row: dict[str, Any], *fields: str) -> str:
    for field in fields:
        value = str(row.get(field) or "").strip()
        if value:
            return value
    return ""


def _created_at(row: dict[str, Any]) -> str | None:
    return _text(
        row, "created_at", "generated_at", "updated_at", "time", "date",
        "الوقت", "التاريخ",
    ) or None


def _notification(
    *,
    kind: str,
    key: tuple[Any, ...],
    title_ar: str,
    body_ar: str,
    severity: str,
    created_at: str | None,
    student_id: str = "",
    class_name: str = "",
    link: str = "",
    source: str = "",
) -> dict[str, Any]:
    return {
        "id": notification_id(kind, *key),
        "kind": kind,
        "kind_ar": KIND_AR[kind],
        "title_ar": title_ar,
        "body_ar": body_ar,
        "severity": severity,
        "severity_ar": SEVERITY_AR[severity],
        "student_id": student_id,
        "class_name": class_name,
        "created_at": created_at,
        "link": link,
        "source": source or kind,
        "read": False,
    }


# --------------------------------------------------------------------------
# Read receipts (persisted via add_intervention, folded on read)
# --------------------------------------------------------------------------

def encode_read_event(
    email: str, notification_ids: list[str], read_at: str
) -> dict[str, Any]:
    """Read receipt -> add_intervention payload (see module docstring)."""
    receipt = {
        "email": normalize_email(email),
        "ids": list(notification_ids)[:MAX_RECEIPT_IDS],
        "read_at": read_at,
    }
    return {
        "student_id": GENERAL_STUDENT_ID,
        "action": "إشعار: تمت القراءة",
        "result": "مقروء",
        "notes": READ_MARKER + json.dumps(
            receipt, ensure_ascii=False, separators=(",", ":")),
        "created_by": receipt["email"],
        "created_by_role": "",
    }


def parse_read_event(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    for field in ("notes", "result", "action"):
        text = str(row.get(field) or "")
        idx = text.find(READ_MARKER)
        if idx < 0:
            continue
        try:
            receipt = json.loads(text[idx + len(READ_MARKER):].strip())
        except (ValueError, TypeError):
            return None
        if not isinstance(receipt, dict):
            return None
        ids = receipt.get("ids")
        return {
            "email": normalize_email(receipt.get("email")),
            "ids": [str(i) for i in ids if str(i).strip()]
            if isinstance(ids, list) else [],
            "read_at": str(receipt.get("read_at") or ""),
        }
    return None


def is_notification_event(row: Any) -> bool:
    return parse_read_event(row) is not None


def read_ids_for(rows: list[Any], email: str) -> set[str]:
    """All notification ids this user has marked read (folded receipts)."""
    wanted = normalize_email(email)
    read: set[str] = set()
    for row in rows:
        receipt = parse_read_event(row)
        if receipt and receipt["email"] == wanted:
            read.update(receipt["ids"])
    return read


# --------------------------------------------------------------------------
# Derivation
# --------------------------------------------------------------------------

def visible_student_ids(
    principal: Principal, students: list[dict[str, Any]]
) -> set[str] | None:
    """Student ids in scope, or None for unrestricted (admin/counselor)."""
    if principal.unrestricted:
        return None
    if principal.role == "parent":
        return {principal.student_id} if principal.student_id else set()
    return {
        str(r.get("student_id") or "").strip()
        for r in students
        if can_access_record(principal, r)
        and str(r.get("student_id") or "").strip()
    }


def derive_notifications(
    principal: Principal,
    *,
    students: list[dict[str, Any]] | None = None,
    intervention_rows: list[dict[str, Any]] | None = None,
    report_sections: list[dict[str, Any]] | None = None,
    audit_entries: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Role-filtered notifications from real stored events, newest first.

    ``students`` must already be the full stored list; scoping happens
    here. ``audit_entries`` are only turned into notifications for admin
    (or auth-disabled local mode) even if the caller fetched them.
    """
    students = [s for s in (students or []) if isinstance(s, dict)]
    rows = [r for r in (intervention_rows or []) if isinstance(r, dict)]
    reports = [r for r in (report_sections or []) if isinstance(r, dict)]
    today = today or date.today()
    allowed = visible_student_ids(principal, students)
    class_by_id = {
        str(s.get("student_id") or "").strip(): record_class_name(s)
        for s in students if str(s.get("student_id") or "").strip()
    }

    def in_scope(student_id: str) -> bool:
        return allowed is None or student_id in allowed

    items: list[dict[str, Any]] = []

    # High-risk students (stored risk level; never invented here).
    for student in students:
        sid = str(student.get("student_id") or "").strip()
        if not sid or not in_scope(sid):
            continue
        if normalize_risk_level(student.get("risk_level")) != "High":
            continue
        try:
            percent: float | None = float(student.get("risk_percent"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            percent = None
        body = f"الطالب {sid} ضمن الخطورة {risk_label_ar('High')}"
        if percent is not None:
            body += f" ({percent:.0f}٪)"
        body += " ويحتاج متابعة."
        items.append(_notification(
            kind="high_risk", key=(sid,),
            title_ar="طالب عالي الخطورة", body_ar=body,
            severity="critical", created_at=_created_at(student),
            student_id=sid, class_name=record_class_name(student),
            link=f"/students/{sid}",
        ))

    # Interventions (real rows only: task snapshots and read receipts are
    # system events, not interventions to notify about).
    for row in rows:
        if is_task_event(row) or is_notification_event(row):
            continue
        sid = str(row.get("student_id") or "").strip()
        if not sid or sid == GENERAL_STUDENT_ID or not in_scope(sid):
            continue
        action = _text(row, "action", "الإجراء")[:200]
        created = _created_at(row)
        items.append(_notification(
            kind="intervention",
            key=(sid, action, created or "", _text(row, "created_by")),
            title_ar="تدخل جديد",
            body_ar=f"{action or 'تم تسجيل تدخل'} — الطالب {sid}.",
            severity="info", created_at=created,
            student_id=sid, class_name=class_by_id.get(sid, ""),
            link=f"/students/{sid}",
        ))

    # Monthly report sections.
    for section in reports:
        sid = str(section.get("student_id") or "").strip()
        if not sid or not in_scope(sid):
            continue
        month = _text(section, "month", "الشهر")[:7]
        level = normalize_risk_level(section.get("risk_level"))
        if level not in ("Low", "Medium", "High"):
            level = ""
        items.append(_notification(
            kind="report", key=(sid, month),
            title_ar="تقرير شهري جاهز",
            body_ar=(
                f"صدر تقرير الطالب {sid}"
                + (f" لشهر {month}" if month else "")
                + (f" — الخطورة {risk_label_ar(level)}." if level else ".")
            ),
            severity="warning" if level == "High" else "info",
            created_at=_created_at(section),
            student_id=sid,
            class_name=_text(section, "class_name", "الفصل")
            or class_by_id.get(sid, ""),
            link=f"/students/{sid}",
        ))

    # Tasks due (overdue / today / within the window), caller's task scope.
    horizon = (today + timedelta(days=TASK_DUE_WINDOW_DAYS)).isoformat()
    for task in fold_task_events(rows):
        if task["status"] == "done" or not task["due_date"]:
            continue
        if task["due_date"] > horizon or not can_view_task(principal, task):
            continue
        overdue = task["due_date"] < today.isoformat()
        due_today = task["due_date"] == today.isoformat()
        when_ar = (
            "متأخرة عن موعدها" if overdue
            else "مستحقة اليوم" if due_today
            else f"مستحقة بتاريخ {task['due_date']}"
        )
        items.append(_notification(
            kind="task_due", key=(task["id"], task["due_date"]),
            title_ar="مهمة متأخرة" if overdue else "مهمة مستحقة قريبًا",
            body_ar=f"«{task['title']}» {when_ar}.",
            severity="critical" if overdue else "warning",
            created_at=task["updated_at"] or task["created_at"],
            student_id=task["student_id"],
            class_name=task["class_name"], link="/tasks",
        ))

    # Audit events: admin only, and never the admin's own actions.
    if principal.auth_method == "none" or principal.role == "admin":
        for entry in audit_entries or []:
            if not isinstance(entry, dict):
                continue
            actor = _text(entry, "actor", "البريد")
            if principal.email and normalize_email(actor) == principal.email:
                continue
            action = _text(entry, "action", "الإجراء")[:200]
            if not action:
                continue
            created = _created_at(entry)
            target = _text(entry, "target", "الهدف")
            items.append(_notification(
                kind="audit", key=(created or "", actor, action, target),
                title_ar="نشاط في النظام",
                body_ar=f"{action}" + (f" — {target}" if target else "") + ".",
                severity="info", created_at=created, link="/audit",
            ))

    # Dedupe by deterministic id (duplicate source rows -> one event),
    # newest first; undated events sort last but stay visible.
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        unique.setdefault(item["id"], item)
    return sorted(
        unique.values(),
        key=lambda n: (n["created_at"] or "", n["id"]),
        reverse=True,
    )
