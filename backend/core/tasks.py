"""Task board (لوحة المهام / Kanban) persistence + RBAC scope helpers.

Persistence reuses the interventions pattern: there is no separate tasks
sheet and no new Apps Script action. Every create/update/delete appends
one intervention row (``add_intervention``) whose action reads
«مهمة: <title>», whose result is the Arabic status, and whose notes carry
the human description followed by a ``[SANAD_TASK_V1]`` JSON snapshot of
the full task. Listing reads ``list_interventions("")`` and folds the
event log back into current state: per task id the highest ``version``
wins (``updated_at`` breaks ties), and a ``deleted`` snapshot is a
tombstone. This keeps tasks durable in the same Google Sheet as
interventions with the already-deployed Code.gs, at the cost of one
intervention row per task change (visible in the student archive as a
«مهمة» entry, which is intentional traceability).

RBAC (enforced in api/main.py, helpers here), fail closed:
- admin / counselor: all tasks.
- teacher: tasks in their own class OR assigned to their email.
- parent: read-only, only tasks whose student_id is their child.
- unknown roles: nothing.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from typing import Any

from backend.core.arabic import ROLE_AR
from backend.core.auth import Principal, normalize_email, normalize_role

TASK_MARKER = "[SANAD_TASK_V1]"
GENERAL_STUDENT_ID = "GENERAL"  # sheet column value for student-less tasks

TASK_STATUSES = ("new", "in_progress", "waiting", "done")
STATUS_AR = {
    "new": "جديدة",
    "in_progress": "قيد التنفيذ",
    "waiting": "بانتظار",
    "done": "منجزة",
}
_STATUS_ALIASES = {
    "new": "new", "جديد": "new", "جديدة": "new", "todo": "new",
    "to_do": "new", "open": "new", "مفتوحة": "new",
    "in_progress": "in_progress", "in progress": "in_progress",
    "قيد التنفيذ": "in_progress", "جارية": "in_progress",
    "جاري": "in_progress", "doing": "in_progress",
    "waiting": "waiting", "بانتظار": "waiting", "منتظرة": "waiting",
    "انتظار": "waiting", "pending": "waiting", "on_hold": "waiting",
    "معلقة": "waiting", "معلّقة": "waiting",
    "done": "done", "منجزة": "done", "منجز": "done", "مكتملة": "done",
    "اكتملت": "done", "completed": "done", "complete": "done",
    "closed": "done", "مغلقة": "done",
}

TASK_PRIORITIES = ("low", "medium", "high", "urgent")
PRIORITY_AR = {
    "low": "منخفضة", "medium": "متوسطة", "high": "عالية", "urgent": "عاجلة",
}
_PRIORITY_ALIASES = {
    "low": "low", "منخفضة": "low", "منخفض": "low",
    "medium": "medium", "متوسطة": "medium", "متوسط": "medium",
    "normal": "medium", "عادية": "medium",
    "high": "high", "عالية": "high", "عالي": "high", "مرتفعة": "high",
    "urgent": "urgent", "عاجلة": "urgent", "عاجل": "urgent",
    "critical": "urgent", "حرجة": "urgent",
}
PRIORITY_ORDER = {"urgent": 0, "high": 1, "medium": 2, "low": 3}

# Fields stored in the snapshot (and returned by the API). Anything else
# in a stored snapshot is dropped on read.
TASK_FIELDS = (
    "id", "title", "description", "status", "priority", "due_date",
    "student_id", "assignee_email", "assignee_role", "class_name",
    "created_by", "created_by_role", "updated_by", "updated_by_role",
    "created_at", "updated_at", "completed_at", "version", "deleted",
)


def normalize_status(value: Any) -> str:
    """Canonical status or '' when unknown (caller decides the error)."""
    return _STATUS_ALIASES.get(str(value or "").strip().lower(), "")


def normalize_priority(value: Any) -> str:
    """Canonical priority or '' when unknown."""
    return _PRIORITY_ALIASES.get(str(value or "").strip().lower(), "")


def normalize_assignee_role(value: Any) -> str:
    """Canonical known role or '' (empty/unknown both become '')."""
    role = normalize_role(value)
    return role if role in ROLE_AR else ""


def normalize_due_date(value: Any) -> str | None:
    """'YYYY-MM-DD' (ISO datetimes keep their date part), None if empty.

    Raises ValueError for a non-empty value that is not a real date.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:10]
    parsed = datetime.strptime(candidate, "%Y-%m-%d")  # ValueError if bad
    if len(text) > 10 and text[10] not in ("T", " "):
        raise ValueError(f"Invalid due_date: {value!r}")
    return parsed.date().isoformat()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_task_id() -> str:
    return "TASK-" + uuid.uuid4().hex[:12].upper()


def clean_task(raw: dict[str, Any]) -> dict[str, Any]:
    """Whitelist + normalize a stored/merged task dict."""
    task = {field: raw.get(field) for field in TASK_FIELDS}
    task["id"] = str(task["id"] or "").strip()
    task["title"] = str(task["title"] or "").strip()[:200]
    task["description"] = str(task["description"] or "").strip()[:1000]
    task["status"] = normalize_status(task["status"]) or "new"
    task["priority"] = normalize_priority(task["priority"]) or "medium"
    try:
        task["due_date"] = normalize_due_date(task["due_date"])
    except ValueError:
        task["due_date"] = None
    task["student_id"] = str(task["student_id"] or "").strip()
    if task["student_id"] == GENERAL_STUDENT_ID:
        task["student_id"] = ""
    task["assignee_email"] = normalize_email(task["assignee_email"])
    task["assignee_role"] = normalize_assignee_role(task["assignee_role"])
    task["class_name"] = str(task["class_name"] or "").strip()[:64]
    for field in ("created_by", "updated_by"):
        task[field] = normalize_email(task[field])
    for field in ("created_by_role", "updated_by_role"):
        task[field] = normalize_assignee_role(task[field])
    for field in ("created_at", "updated_at", "completed_at"):
        task[field] = str(task[field] or "").strip() or None
    try:
        task["version"] = max(1, int(task["version"] or 1))
    except (TypeError, ValueError):
        task["version"] = 1
    task["deleted"] = task["deleted"] is True
    return task


def present_task(task: dict[str, Any], *, today: date | None = None) -> dict[str, Any]:
    """API view: stored fields (minus tombstone flag) + Arabic labels."""
    view = {k: v for k, v in clean_task(task).items() if k != "deleted"}
    view["status_ar"] = STATUS_AR[view["status"]]
    view["priority_ar"] = PRIORITY_AR[view["priority"]]
    view["assignee_role_ar"] = ROLE_AR.get(view["assignee_role"], "")
    due = view["due_date"]
    view["is_overdue"] = bool(
        due and view["status"] != "done"
        and due < (today or datetime.now(timezone.utc).date()).isoformat()
    )
    view["audit"] = {
        "created_by": view["created_by"],
        "created_by_role": view["created_by_role"],
        "created_at": view["created_at"],
        "updated_by": view["updated_by"],
        "updated_by_role": view["updated_by_role"],
        "updated_at": view["updated_at"],
        "version": view["version"],
    }
    return view


def encode_task_event(task: dict[str, Any]) -> dict[str, Any]:
    """Task snapshot -> add_intervention payload (see module docstring)."""
    snapshot = clean_task(task)
    notes = snapshot["description"]
    marker = TASK_MARKER + json.dumps(
        snapshot, ensure_ascii=False, separators=(",", ":"))
    notes = f"{notes}\n\n{marker}" if notes else marker
    return {
        "student_id": snapshot["student_id"] or GENERAL_STUDENT_ID,
        "action": f"مهمة: {snapshot['title']}"[:300],
        "result": "محذوفة" if snapshot["deleted"] else STATUS_AR[snapshot["status"]],
        "notes": notes,
        "created_by": snapshot["updated_by"] or snapshot["created_by"],
        "created_by_role": snapshot["updated_by_role"] or snapshot["created_by_role"],
    }


def parse_task_event(row: Any) -> dict[str, Any] | None:
    """Intervention row -> task snapshot, or None for non-task rows."""
    if not isinstance(row, dict):
        return None
    for field in ("notes", "result", "action"):
        text = str(row.get(field) or "")
        idx = text.find(TASK_MARKER)
        if idx < 0:
            continue
        try:
            snapshot = json.loads(text[idx + len(TASK_MARKER):].strip())
        except (ValueError, TypeError):
            return None
        if not isinstance(snapshot, dict) or not str(snapshot.get("id") or "").strip():
            return None
        task = clean_task(snapshot)
        # The sheet row's student column is authoritative when the
        # snapshot lost it (defense against hand-edited rows).
        row_sid = str(row.get("student_id") or "").strip()
        if not task["student_id"] and row_sid and row_sid != GENERAL_STUDENT_ID:
            task["student_id"] = row_sid
        return task
    return None


def is_task_event(row: Any) -> bool:
    return parse_task_event(row) is not None


def fold_task_events(rows: list[Any]) -> list[dict[str, Any]]:
    """Event log -> current tasks (tombstones removed), newest first."""
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        task = parse_task_event(row)
        if task is None:
            continue
        current = latest.get(task["id"])
        if current is None or (task["version"], task["updated_at"] or "") >= (
            current["version"], current["updated_at"] or ""
        ):
            latest[task["id"]] = task
    tasks = [t for t in latest.values() if not t["deleted"]]
    tasks.sort(key=lambda t: t["updated_at"] or "", reverse=True)
    return tasks


def can_view_task(principal: Principal, task: dict[str, Any]) -> bool:
    """Read scope: admin/counselor all; teacher own class or assigned;
    parent own child only; unknown roles nothing (fail closed)."""
    if principal.unrestricted:
        return True
    if principal.role == "teacher":
        if principal.class_name and task.get("class_name") == principal.class_name:
            return True
        return bool(principal.email) and \
            normalize_email(task.get("assignee_email")) == principal.email
    if principal.role == "parent":
        return bool(principal.student_id) and \
            str(task.get("student_id") or "").strip() == principal.student_id
    return False


def can_write_task(principal: Principal, task: dict[str, Any]) -> bool:
    """Write scope: parent is read-only even for their child's tasks."""
    if principal.role == "parent":
        return False
    return can_view_task(principal, task)
