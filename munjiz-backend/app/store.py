"""In-memory store with Apps Script webhook persistence (write-through).

The store is the runtime source of truth; when APPS_SCRIPT_WEBHOOK_URL +
SYNC_TOKEN are set it loads from the sheet on startup/sync and writes every
change through to the sheet (best-effort: a webhook failure never fails the
user request, it is recorded in ``last_sync_error`` for /health). Without a
webhook it is a graceful offline demo seeded with the three scenarios.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timezone
from typing import Any

from app.auth import normalize_email, normalize_role, role_label_ar
from app.extractor import normalize_priority
from app.seed_data import build_seed
from app.webhook import WebhookClient

TASK_STATUSES = ("جديدة", "قيد التنفيذ", "منجزة", "متأخرة", "ملغاة")
_STATUS_ALIASES = {
    "جديدة": "جديدة", "جديد": "جديدة", "new": "جديدة", "todo": "جديدة",
    "قيد التنفيذ": "قيد التنفيذ", "قيد_التنفيذ": "قيد التنفيذ",
    "in_progress": "قيد التنفيذ", "in progress": "قيد التنفيذ",
    "منجزة": "منجزة", "منجز": "منجزة", "مكتملة": "منجزة", "done": "منجزة",
    "completed": "منجزة", "متأخرة": "متأخرة", "متأخر": "متأخرة",
    "overdue": "متأخرة", "ملغاة": "ملغاة", "ملغية": "ملغاة",
    "cancelled": "ملغاة", "canceled": "ملغاة",
}
MEETING_STATUSES = ("مسودة", "معتمد")

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(code|otp|token|password|passwd|secret|api[_-]?key|"
               r"authorization)\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])"
               r"[A-Za-z0-9_\-]{48,}\b"),
    re.compile(r"(رمز الدخول|كلمة المرور|التوكن)\s*[:：]?\s*\S+"),
)


def normalize_status(value: Any) -> str:
    return _STATUS_ALIASES.get(str(value or "").strip().lower(), "جديدة")


def sanitize_audit_text(value: Any, max_len: int = 1000) -> str:
    text = " ".join(str(value or "").split())
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[محذوف]", text)
    return text[:max_len]


def _today() -> date:
    return date.today()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_date(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def is_overdue(task: dict[str, Any], today: date | None = None) -> bool:
    if normalize_status(task.get("status")) in ("منجزة", "ملغاة"):
        return False
    due = parse_date(task.get("due_date"))
    return bool(due and due < (today or _today()))


def effective_status(task: dict[str, Any], today: date | None = None) -> str:
    if is_overdue(task, today):
        return "متأخرة"
    status = normalize_status(task.get("status"))
    return "قيد التنفيذ" if status == "متأخرة" else status


RECURRENCES = ("", "يومي", "أسبوعي", "شهري")
_RECURRENCE_ALIASES = {
    "": "", "none": "", "لا": "", "بدون": "",
    "يومي": "يومي", "يوميًا": "يومي", "daily": "يومي",
    "أسبوعي": "أسبوعي", "اسبوعي": "أسبوعي", "أسبوعيًا": "أسبوعي",
    "weekly": "أسبوعي", "شهري": "شهري", "شهريًا": "شهري", "monthly": "شهري",
}


def normalize_recurrence(value: Any) -> str:
    return _RECURRENCE_ALIASES.get(str(value or "").strip().lower(), "")


def _as_json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


def _as_id_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in re.split(r"[,،؛;\s]+", str(value or ""))
            if p.strip()]


def _as_focus_block(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict) and value.get("date"):
        return {"date": str(value.get("date", "")),
                "start": str(value.get("start", "")),
                "end": str(value.get("end", ""))}
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            return _as_focus_block(json.loads(value))
        except ValueError:
            return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})-(\d{2}:\d{2})",
                 str(value or "").strip())
    if m:
        return {"date": m.group(1), "start": m.group(2), "end": m.group(3)}
    return None


def public_task(task: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    today = today or _today()
    return {
        "id": task.get("id", ""), "meeting_id": task.get("meeting_id", ""),
        "title": task.get("title", ""), "owner": task.get("owner", ""),
        "due_date": task.get("due_date", ""),
        "priority": normalize_priority(task.get("priority")),
        "status": normalize_status(task.get("status")),
        "effective_status": effective_status(task, today),
        "is_overdue": is_overdue(task, today),
        "environment": task.get("environment", ""),
        "description": task.get("description", ""),
        "calendar_event_id": task.get("calendar_event_id", ""),
        "created_at": task.get("created_at", ""),
        "updated_at": task.get("updated_at", ""),
        "completed_at": task.get("completed_at", ""),
        # Wave 2 (additive): recurrence / dependencies / subtasks / focus.
        "recurrence": normalize_recurrence(task.get("recurrence")),
        "blocked_by": _as_id_list(task.get("blocked_by")),
        "parent_task_id": task.get("parent_task_id", ""),
        "focus_block": _as_focus_block(task.get("focus_block")),
        "source": task.get("source", ""),
        "attachments": _as_json_list(task.get("attachments")),
        "comments": _as_json_list(task.get("comments")),
        "activity": _as_json_list(task.get("activity")),
        "next_occurrence_id": task.get("next_occurrence_id", ""),
        # P0 evidence / smart-approval / commitment-graph fields.
        "evidence_text": task.get("evidence_text", "") or task.get("snippet", ""),
        "sender": task.get("sender", ""),
        "extracted_at": task.get("extracted_at", ""),
        "confidence": task.get("confidence"),
        "approval_status": task.get("approval_status", "") or "معتمد",
        "approval_class": task.get("approval_class", ""),
        "approval_class_ar": task.get("approval_class_ar", ""),
        "flags": _as_json_list(task.get("flags")) if not isinstance(
            task.get("flags"), list) else list(task.get("flags") or []),
        "fingerprint": task.get("fingerprint", ""),
        "sources": _as_json_list(task.get("sources")),
        "conflicts": _as_json_list(task.get("conflicts")),
        "decision_id": task.get("decision_id", ""),
        "request_text": task.get("request_text", ""),
        "follow_up_task_id": task.get("follow_up_task_id", ""),
        "follow_up_of": task.get("follow_up_of", ""),
        "is_suggestion": bool(task.get("is_suggestion")),
    }


def public_meeting(meeting: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": meeting.get("id", ""), "title": meeting.get("title", ""),
        "date": meeting.get("date", ""), "environment": meeting.get("environment", ""),
        "participants": list(meeting.get("participants") or []),
        "transcript": meeting.get("transcript", ""),
        "summary": meeting.get("summary", ""),
        "decisions": list(meeting.get("decisions") or []),
        "risks": list(meeting.get("risks") or []),
        "status": meeting.get("status") if meeting.get("status") in MEETING_STATUSES else "مسودة",
        "ai_used": bool(meeting.get("ai_used")),
        "model": meeting.get("model", ""),
        "proposed_tasks": list(meeting.get("proposed_tasks") or []),
        "created_at": meeting.get("created_at", ""),
        "updated_at": meeting.get("updated_at", ""),
        "approved_at": meeting.get("approved_at", ""),
        # Wave 2 (additive).
        "source": meeting.get("source", ""),
        "calendar_event_id": meeting.get("calendar_event_id", ""),
        "attachments": _as_json_list(meeting.get("attachments")),
    }


def public_person(person: dict[str, Any]) -> dict[str, Any]:
    role = normalize_role(person.get("role"))
    return {"name": person.get("name", ""), "email": normalize_email(person.get("email")),
            "role": role, "role_ar": role_label_ar(role),
            "environment": person.get("environment", "")}


def public_decision(decision: dict[str, Any]) -> dict[str, Any]:
    return {"id": decision.get("id", ""), "meeting_id": decision.get("meeting_id", ""),
            "text": decision.get("text", ""), "status": decision.get("status", "معتمد"),
            "created_at": decision.get("created_at", "")}


class Store:
    def __init__(self, webhook: WebhookClient | None = None) -> None:
        self.webhook = webhook
        self.lock = threading.RLock()
        self.meetings: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.people: dict[str, dict[str, Any]] = {}  # key: email or name
        self.decisions: dict[str, dict[str, Any]] = {}
        self.audit_entries: list[dict[str, Any]] = []
        # WhatsApp runtime state (in-memory; numbers masked on output).
        self.whatsapp_inbox: list[dict[str, Any]] = []
        self.whatsapp_opt_ins: dict[str, dict[str, Any]] = {}  # key: phone
        self.whatsapp_last_inbound: dict[str, str] = {}  # phone -> iso dt
        self.whatsapp_sent_log: list[dict[str, Any]] = []
        # Wave 2 runtime state.
        self.invites: dict[str, dict[str, Any]] = {}  # key: invite id
        self.onboarding: dict[str, dict[str, bool]] = {}  # email -> item->done
        self.outbound_log: list[dict[str, Any]] = []
        self.outbound_overdue_notified: set[str] = set()  # "task_id|due_date"
        self.ingest_drafts: dict[str, dict[str, Any]] = {}  # draft_id -> draft
        # Wave 3 runtime state (in-memory; newest last, capped by writers).
        self.sync_log: list[dict[str, Any]] = []
        self.chat_log: list[dict[str, Any]] = []
        self.last_sync_at: str = ""
        self.last_sync_error: str = ""

    # ------------------------------------------------------------- basics
    @property
    def is_empty(self) -> bool:
        return not self.meetings and not self.tasks and not self.people

    def _next_id(self, prefix: str, existing: dict[str, Any]) -> str:
        highest = 0
        for key in existing:
            m = re.fullmatch(rf"{prefix}-(\d+)", str(key))
            if m:
                highest = max(highest, int(m.group(1)))
        return f"{prefix}-{highest + 1:04d}"

    def next_meeting_id(self) -> str:
        return self._next_id("MTG", self.meetings)

    def next_task_id(self) -> str:
        return self._next_id("TSK", self.tasks)

    def next_decision_id(self) -> str:
        return self._next_id("DEC", self.decisions)

    def next_invite_id(self) -> str:
        return self._next_id("INV", self.invites)

    def log_activity(self, task: dict[str, Any], action: str,
                     actor: str = "", details: str = "") -> None:
        """Append to a task's activity timeline (capped, sanitized)."""
        entry = {"time": _now_iso(), "action": sanitize_audit_text(action, 200),
                 "actor": sanitize_audit_text(actor, 160),
                 "details": sanitize_audit_text(details, 500)}
        with self.lock:
            activity = _as_json_list(task.get("activity"))
            activity.append(entry)
            task["activity"] = activity[-200:]

    def seed_demo(self, *, force: bool = False) -> dict[str, int]:
        with self.lock:
            if not self.is_empty and not force:
                return {"meetings": 0, "tasks": 0, "people": 0, "decisions": 0}
            data = build_seed()
            if force:
                self.meetings, self.tasks = {}, {}
                self.people, self.decisions = {}, {}
                self.invites, self.ingest_drafts = {}, {}
                self.outbound_overdue_notified = set()
            for person in data["people"]:
                self._put_person(person)
            for meeting in data["meetings"]:
                self.meetings[meeting["id"]] = dict(meeting)
            for task in data["tasks"]:
                self.tasks[task["id"]] = dict(task)
            for decision in data["decisions"]:
                self.decisions[decision["id"]] = dict(decision)
            return {k: len(v) for k, v in data.items()}

    def _put_person(self, person: dict[str, Any]) -> dict[str, Any]:
        record = public_person(person)
        record.pop("role_ar", None)
        key = record["email"] or record["name"]
        self.people[key] = record
        return record

    def add_person(self, person: dict[str, Any], *, write_through: bool = True) -> dict[str, Any]:
        with self.lock:
            record = self._put_person(person)
        if write_through:
            self.push_people([record])
        return record

    def find_person_by_email(self, email: str) -> dict[str, Any] | None:
        return self.people.get(normalize_email(email))

    def find_person_by_name(self, name: str) -> dict[str, Any] | None:
        name = str(name or "").strip()
        for person in self.people.values():
            if person.get("name") == name:
                return person
        return None

    # --------------------------------------------------------------- audit
    def audit(self, *, actor: str = "", role: str = "", action: str,
              target: str = "", details: str = "") -> None:
        """Append locally + fire-and-forget webhook write. Never raises,
        never records secrets (sanitized)."""
        entry = {
            "time": _now_iso(),
            "actor": sanitize_audit_text(actor, 254) or "النظام",
            "role": sanitize_audit_text(role_label_ar(role) if role else "", 64),
            "action": sanitize_audit_text(action, 200),
            "target": sanitize_audit_text(target, 300),
            "details": sanitize_audit_text(details, 1000),
        }
        with self.lock:
            self.audit_entries.append(entry)
            self.audit_entries = self.audit_entries[-1000:]
        if self.webhook is not None:
            thread = threading.Thread(target=self._audit_webhook, args=(entry,),
                                      name="munjiz-audit", daemon=True)
            thread.start()

    def _audit_webhook(self, entry: dict[str, Any]) -> None:
        try:
            assert self.webhook is not None
            self.webhook.call("append_audit", entry=entry)
        except Exception:
            pass  # auditing never fails the request it describes

    # ----------------------------------------------------- webhook syncing
    def _push(self, action: str, **payload: Any) -> bool:
        if self.webhook is None:
            return False
        try:
            self.webhook.call(action, **payload)
            self.last_sync_at = _now_iso()
            self.last_sync_error = ""
            return True
        except Exception as exc:  # best-effort write-through
            self.last_sync_error = sanitize_audit_text(
                getattr(exc, "message_ar", "") or type(exc).__name__, 300)
            return False

    def push_meetings(self, meetings: list[dict[str, Any]]) -> bool:
        return self._push("upsert_meetings",
                          meetings=[public_meeting(m) for m in meetings])

    def push_tasks(self, tasks: list[dict[str, Any]]) -> bool:
        return self._push("upsert_tasks", tasks=[public_task(t) for t in tasks])

    def push_people(self, people: list[dict[str, Any]]) -> bool:
        return self._push("upsert_people",
                          people=[public_person(p) for p in people])

    def push_decisions(self, decisions: list[dict[str, Any]]) -> bool:
        return self._push("upsert_decisions",
                          decisions=[public_decision(d) for d in decisions])

    def push_all(self) -> dict[str, bool]:
        with self.lock:
            return {
                "meetings": self.push_meetings(list(self.meetings.values())),
                "tasks": self.push_tasks(list(self.tasks.values())),
                "people": self.push_people(list(self.people.values())),
                "decisions": self.push_decisions(list(self.decisions.values())),
            }

    def pull_all(self) -> dict[str, int]:
        """Merge sheet records in (sheet wins when its updated_at is newer
        or the record is unknown locally). Raises on webhook failure."""
        if self.webhook is None:
            return {"meetings": 0, "tasks": 0, "people": 0, "decisions": 0,
                    "audit": 0}
        counts = {"meetings": 0, "tasks": 0, "people": 0, "decisions": 0,
                  "audit": 0}
        meetings = self.webhook.call("get_meetings").get("meetings") or []
        tasks = self.webhook.call("get_tasks").get("tasks") or []
        people = self.webhook.call("get_people").get("people") or []
        try:
            decisions = self.webhook.call("get_decisions").get("decisions") or []
        except Exception:
            decisions = []
        with self.lock:
            for raw in meetings:
                if not isinstance(raw, dict) or not raw.get("id"):
                    continue
                local = self.meetings.get(raw["id"])
                if local is None or str(raw.get("updated_at", "")) >= str(local.get("updated_at", "")):
                    self.meetings[raw["id"]] = _normalize_meeting(raw)
                    counts["meetings"] += 1
            for raw in tasks:
                if not isinstance(raw, dict) or not raw.get("id"):
                    continue
                local = self.tasks.get(raw["id"])
                if local is None or str(raw.get("updated_at", "")) >= str(local.get("updated_at", "")):
                    self.tasks[raw["id"]] = _normalize_task(raw)
                    counts["tasks"] += 1
            for raw in people:
                if isinstance(raw, dict) and (raw.get("email") or raw.get("name")):
                    self._put_person(raw)
                    counts["people"] += 1
            for raw in decisions:
                if isinstance(raw, dict) and raw.get("id"):
                    self.decisions[raw["id"]] = public_decision(raw)
                    counts["decisions"] += 1
        self.last_sync_at = _now_iso()
        self.last_sync_error = ""
        return counts


def _as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [p.strip() for p in re.split(r"[؛;\n]", value) if p.strip()]
    return []


def _normalize_meeting(raw: dict[str, Any]) -> dict[str, Any]:
    meeting = public_meeting({**raw,
                              "participants": _as_list(raw.get("participants")),
                              "decisions": _as_list(raw.get("decisions")),
                              "risks": _as_list(raw.get("risks"))})
    return meeting


def _normalize_task(raw: dict[str, Any]) -> dict[str, Any]:
    task = public_task(raw)
    task.pop("effective_status", None)
    task.pop("is_overdue", None)
    return task
