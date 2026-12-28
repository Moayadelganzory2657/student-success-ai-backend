"""P0 commitment layer for مُنجِز — نظام إدارة الالتزامات والقرارات.

Adds, without breaking existing contracts:
1. Task Evidence: every task carries evidence text, source, sender,
   extraction date, confidence and approval status (+ a sources list that
   grows when the same commitment arrives from another channel).
2. Smart Approval classification: confirmed / suggestion / no-owner /
   no-deadline / duplicate / conflict. Owner and deadline are NEVER
   invented: empty stays empty and is flagged for the human reviewer.
3. Dedup & conflict: fingerprint = normalized title + owner. A duplicate
   merges its source into the existing task instead of creating a new one;
   a conflicting deadline/owner is recorded for a human choice and the
   existing value is kept (never silently overwritten).
4. Commitment Graph: request -> decision -> task -> follow-up chains.
5. Unified Integrations Hub payload (status/scope/last sync/counts/errors).
6. Expanded quality evaluation: 100 synthetic Arabic cases across 10
   categories, scored live against the deterministic extractor with
   precision/recall/F1, assignee & deadline accuracy, duplicate and
   hallucination rates. Human-correction rate is a placeholder (null):
   it can only be measured from real reviewer edits, never invented.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Any

from app.extractor import fallback_extract, normalize_priority

# ------------------------------------------------------------ normalization

_DIACRITICS = re.compile(r"[ً-ٰٟـ]")
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_CHAR_MAP = str.maketrans({
    "إ": "ا", "أ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
    "ؤ": "و", "ئ": "ي", "ء": "",
})
_STOPWORDS = {"في", "من", "الي", "على", "عن", "ان", "ما", "لا", "هو", "هي",
              "مع", "بعد", "قبل", "عند", "لدى", "كل", "اي", "تم", "يتم",
              "بين", "الى", "إلى", "أن", "أي"}


def normalize_text(text: Any) -> str:
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _DIACRITICS.sub("", t).translate(_CHAR_MAP)
    t = _PUNCT.sub(" ", t)
    return " ".join(t.lower().split())


def token_set(text: Any) -> set[str]:
    return {w for w in normalize_text(text).split()
            if len(w) >= 2 and w not in _STOPWORDS}


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def title_fingerprint(title: Any) -> str:
    return _hash(normalize_text(title))


def fingerprint(title: Any, owner: Any) -> str:
    """Dedup fingerprint: normalized title + normalized owner."""
    return _hash(f"{normalize_text(title)}|{normalize_text(owner)}")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return date.today().isoformat()


# ------------------------------------------------------------- evidence

def source_entry(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": str(task.get("source") or ""),
        "sender": str(task.get("sender") or ""),
        "evidence_text": str(task.get("evidence_text")
                             or task.get("snippet") or ""),
        "extracted_at": str(task.get("extracted_at") or _today()),
        "confidence": task.get("confidence"),
    }


def ensure_evidence(task: dict[str, Any], *, default_source: str = "",
                    default_sender: str = "") -> dict[str, Any]:
    """Fill evidence fields in place (idempotent, never invents owner/due)."""
    if not str(task.get("source") or "").strip():
        task["source"] = default_source
    if not str(task.get("sender") or "").strip() and default_sender:
        task["sender"] = default_sender
    if not str(task.get("evidence_text") or "").strip():
        task["evidence_text"] = str(task.get("snippet")
                                    or task.get("description") or "")
    if not str(task.get("extracted_at") or "").strip():
        task["extracted_at"] = str(task.get("created_at") or _today())[:10]
    if task.get("confidence") is None:
        task["confidence"] = 1.0 if task.get("source") == "يدوي" else 0.8
    try:
        task["confidence"] = max(0.0, min(1.0, float(task["confidence"])))
    except (TypeError, ValueError):
        task["confidence"] = 0.8
    if not str(task.get("approval_status") or "").strip():
        task["approval_status"] = "معتمد"
    sources = task.get("sources")
    if not isinstance(sources, list) or not sources:
        entry = source_entry(task)
        task["sources"] = [entry] if (entry["source"] or entry["evidence_text"]) else []
    if not isinstance(task.get("conflicts"), list):
        task["conflicts"] = []
    task["fingerprint"] = fingerprint(task.get("title"), task.get("owner"))
    return task


# ------------------------------------------------------- smart approval

APPROVAL_CLASSES = {
    "confirmed": "مؤكدة",
    "suggestion": "اقتراح يحتاج مراجعة",
    "no_owner": "بلا مسؤول",
    "no_deadline": "بلا موعد",
    "duplicate": "مكررة — ستُدمج",
    "conflict": "متعارضة — اختيار بشري",
}
_SUGGESTION_RE = re.compile(
    r"أقترح|اقترح|اقتراح|يُقترح|يقترح|ربما|يمكننا|لو\s+أمكن|من\s+الممكن|"
    r"فكرة\s*[:：]|نقترح")


def is_suggestion(draft: dict[str, Any]) -> bool:
    if draft.get("is_suggestion"):
        return True
    text = f"{draft.get('evidence_text', '')} {draft.get('snippet', '')}"
    return bool(_SUGGESTION_RE.search(text))


def _open_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [t for t in tasks
            if str(t.get("status") or "") not in ("ملغاة", "منجزة")]


def find_match(draft: dict[str, Any],
               existing: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Existing open task with the same normalized title, if any."""
    tfp = title_fingerprint(draft.get("title"))
    for task in _open_tasks(existing):
        if title_fingerprint(task.get("title")) == tfp:
            return task
    return None


def conflict_fields(draft: dict[str, Any],
                    existing_task: dict[str, Any]) -> list[str]:
    """Fields where draft and existing task genuinely disagree."""
    fields = []
    d_owner = normalize_text(draft.get("owner"))
    e_owner = normalize_text(existing_task.get("owner"))
    if d_owner and e_owner and d_owner != e_owner:
        fields.append("owner")
    d_due = str(draft.get("due_date") or "")[:10]
    e_due = str(existing_task.get("due_date") or "")[:10]
    if d_due and e_due and d_due != e_due:
        fields.append("due_date")
    return fields


def classify_draft(draft: dict[str, Any],
                   existing: list[dict[str, Any]] | None = None
                   ) -> dict[str, Any]:
    """Smart-approval classification for one extracted draft.

    Returns primary class + all flags. Empty owner/deadline stay empty —
    they are flagged, never filled by invention.
    """
    flags: list[str] = []
    match = find_match(draft, existing or [])
    conflicts = conflict_fields(draft, match) if match else []
    if conflicts:
        flags.append("conflict")
    elif match:
        flags.append("duplicate")
    if not str(draft.get("owner") or "").strip():
        flags.append("no_owner")
    if not str(draft.get("due_date") or "").strip():
        flags.append("no_deadline")
    if is_suggestion(draft):
        flags.append("suggestion")
    primary = flags[0] if flags else "confirmed"
    return {
        "approval_class": primary,
        "approval_class_ar": APPROVAL_CLASSES[primary],
        "flags": flags,
        "flags_ar": [APPROVAL_CLASSES[f] for f in flags],
        "duplicate_of": str(match.get("id", "")) if match and not conflicts else "",
        "conflict_with": str(match.get("id", "")) if match and conflicts else "",
        "conflict_fields": conflicts,
    }


def annotate_drafts(drafts: list[dict[str, Any]],
                    existing: list[dict[str, Any]] | None = None
                    ) -> list[dict[str, Any]]:
    """Annotate drafts in place; later drafts also match earlier ones."""
    pool = list(existing or [])
    for draft in drafts:
        draft.update(classify_draft(draft, pool))
        draft.setdefault("approval_status", "قيد المراجعة")
        draft["fingerprint"] = fingerprint(draft.get("title"),
                                           draft.get("owner"))
        pool.append(draft)
    return drafts


def classification_summary(drafts: list[dict[str, Any]]) -> dict[str, int]:
    summary = {key: 0 for key in APPROVAL_CLASSES}
    for draft in drafts:
        cls = draft.get("approval_class") or "confirmed"
        summary[cls] = summary.get(cls, 0) + 1
    return summary


# ---------------------------------------------------------- dedup / merge

def merge_or_create(store: Any, task: dict[str, Any]
                    ) -> tuple[dict[str, Any], str]:
    """Insert ``task`` or merge it into its duplicate.

    Returns (task, outcome) with outcome in {created, merged, conflict}.
    On conflict the existing owner/deadline are kept, the incoming source
    and a conflict record (awaiting human choice) are appended, and no
    second task is created.
    """
    ensure_evidence(task)
    task["priority"] = normalize_priority(task.get("priority"))
    with store.lock:
        match = find_match(task, list(store.tasks.values()))
        if match is None:
            if not task.get("id"):
                task["id"] = store.next_task_id()
            store.tasks[task["id"]] = task
            return task, "created"
        ensure_evidence(match)
        conflicts = conflict_fields(task, match)
        entry = source_entry(task)
        known = {(s.get("source"), s.get("evidence_text"))
                 for s in match.get("sources") or []}
        if (entry["source"], entry["evidence_text"]) not in known:
            match.setdefault("sources", []).append(entry)
        # Fill only empty fields from the duplicate — never overwrite.
        for field in ("owner", "due_date", "environment", "description",
                      "meeting_id", "decision_id", "request_text"):
            if not str(match.get(field) or "").strip() \
                    and str(task.get(field) or "").strip():
                match[field] = task[field]
        if task.get("confidence") is not None:
            match["confidence"] = max(float(match.get("confidence") or 0),
                                      float(task["confidence"]))
        match["updated_at"] = _today()
        match["fingerprint"] = fingerprint(match.get("title"),
                                           match.get("owner"))
        if conflicts:
            for field in conflicts:
                record = {
                    "field": field,
                    "field_ar": "المسؤول" if field == "owner" else "الموعد النهائي",
                    "existing_value": str(match.get(field) or ""),
                    "incoming_value": str(task.get(field) or ""),
                    "source": entry["source"], "sender": entry["sender"],
                    "evidence_text": entry["evidence_text"],
                    "detected_at": now_iso(),
                    "status": "بانتظار اختيار بشري",
                }
                if record not in match.setdefault("conflicts", []):
                    match["conflicts"].append(record)
            return match, "conflict"
        return match, "merged"


# ------------------------------------------------------- commitment graph

_NODE_KINDS = {"request": "طلب", "decision": "قرار", "task": "مهمة",
               "follow_up": "متابعة"}


def _node(kind: str, node_id: str, title: str, *, subtitle: str = "",
          status: str = "", owner: str = "", due_date: str = "",
          path: str = "") -> dict[str, Any]:
    return {"kind": kind, "kind_ar": _NODE_KINDS[kind], "id": node_id,
            "title": title, "subtitle": subtitle, "status": status,
            "owner": owner, "due_date": due_date, "path": path}


def commitment_graph(store: Any) -> dict[str, Any]:
    """Request -> decision -> task -> follow-up chains from live data."""
    tasks = [ensure_evidence(dict(t)) for t in store.tasks.values()]
    by_id = {str(t.get("id")): t for t in tasks}
    decisions = list(store.decisions.values())
    meetings = store.meetings

    def follow_ups(task: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        fid = str(task.get("follow_up_task_id") or "")
        if fid and fid in by_id:
            out.append(by_id[fid])
        for other in tasks:
            if str(other.get("follow_up_of") or "") == str(task.get("id")) \
                    and other not in out:
                out.append(other)
        return out

    def task_node(task: dict[str, Any], kind: str = "task") -> dict[str, Any]:
        return _node(kind, str(task.get("id", "")), str(task.get("title", "")),
                     subtitle=str(task.get("evidence_text") or "")[:160],
                     status=str(task.get("status") or ""),
                     owner=str(task.get("owner") or ""),
                     due_date=str(task.get("due_date") or ""),
                     path=f"/tasks?q={task.get('title', '')}")

    def chain_for(task: dict[str, Any],
                  decision: dict[str, Any] | None) -> dict[str, Any]:
        meeting = meetings.get(str(task.get("meeting_id") or "")) or {}
        request_text = str(task.get("request_text") or "").strip()
        if not request_text:
            sender = str(task.get("sender") or "").strip()
            request_text = (f"طلب من {sender}" if sender else
                            f"طلب في «{meeting.get('title', 'مصدر خارجي')}»")
        nodes = [_node("request", f"REQ-{task.get('id', '')}", request_text,
                       subtitle=str(task.get("evidence_text") or "")[:160],
                       path=(f"/meetings/{task['meeting_id']}"
                             if task.get("meeting_id") else "/tasks"))]
        if decision is not None:
            nodes.append(_node(
                "decision", str(decision.get("id", "")),
                str(decision.get("text", "")),
                status=str(decision.get("status") or "معتمد"),
                path=(f"/meetings/{decision['meeting_id']}"
                      if decision.get("meeting_id") else "/tasks")))
        nodes.append(task_node(task))
        for follow in follow_ups(task):
            nodes.append(task_node(follow, "follow_up"))
        return {"id": f"CH-{task.get('id', '')}",
                "environment": str(task.get("environment") or ""),
                "nodes": nodes}

    follow_up_ids = {str(t.get("id")) for t in tasks
                     if t.get("follow_up_of")}
    follow_up_ids |= {str(t.get("follow_up_task_id")) for t in tasks
                      if t.get("follow_up_task_id")}
    chains: list[dict[str, Any]] = []
    chained: set[str] = set()
    for decision in decisions:
        linked = [t for t in tasks
                  if str(t.get("decision_id") or "") == str(decision.get("id"))]
        if not linked:  # infer by shared meeting + token overlap
            dec_tokens = token_set(decision.get("text"))
            linked = [t for t in tasks
                      if str(t.get("meeting_id") or "")
                      == str(decision.get("meeting_id") or "")
                      and not t.get("decision_id")
                      and len(dec_tokens & token_set(t.get("title"))) >= 2]
        for task in linked:
            if str(task.get("id")) in chained \
                    or str(task.get("id")) in follow_up_ids:
                continue
            chains.append(chain_for(task, decision))
            chained.add(str(task.get("id")))
    for task in tasks:
        if str(task.get("id")) in chained \
                or str(task.get("id")) in follow_up_ids:
            continue
        chains.append(chain_for(task, None))
        chained.add(str(task.get("id")))
    return {
        "chains": chains,
        "counts": {"chains": len(chains), "decisions": len(decisions),
                   "tasks": len(tasks),
                   "follow_ups": len(follow_up_ids & set(by_id))},
        "methodology_ar": [
            "كل سلسلة: طلب موثق بدليله ← قرار معتمد ← مهمة بمسؤول وموعد "
            "← مهمة متابعة مرتبطة صراحة.",
            "الربط صريح بحقلَي decision_id وfollow_up_task_id عند توفرهما، "
            "وإلا يُستنتج القرار من اجتماع مشترك وتقاطع كلمات، ويُعرض "
            "لمراجعة الإنسان لا كحقيقة نهائية.",
        ],
        "limitations_ar": [
            "المهام القديمة بلا دليل أو قرار مرتبط تظهر سلسلة طلب ← مهمة "
            "فقط؛ لا تُخترع علاقات غير موثقة.",
        ],
    }


# ---------------------------------------------------- integrations hub

def integrations_hub(store: Any, settings: Any) -> dict[str, Any]:
    """One honest status table for every integration."""
    webhook = store.webhook is not None
    tasks = list(store.tasks.values())
    meetings = list(store.meetings.values())

    def count_source(*names: str) -> int:
        return sum(1 for t in tasks if str(t.get("source") or "") in names)

    def entry(key: str, name: str, status: str, scope: str, *,
              last_sync: str = "", imported: int | None = None,
              errors: str = "", disconnect: str = "",
              activation: str = "", path: str = "/integrations"
              ) -> dict[str, Any]:
        return {"key": key, "name_ar": name, "status": status,
                "status_ar": status, "scope_ar": scope,
                "last_sync": last_sync, "imported_count": imported,
                "errors": errors, "disconnect_ar": disconnect,
                "activation_ar": activation, "path": path}

    google_scope = "عبر Apps Script بحساب المالك؛ لا تُقرأ بيانات خارج ما يجلبه الويب هوك"
    google_disconnect = "إيقاف نشر الويب هوك أو حذف APPS_SCRIPT_WEBHOOK_URL من الخادم"
    outbound_errors = "; ".join(
        str(e.get("error") or "") for e in store.outbound_log
        if e.get("error"))[:300]
    items = [
        entry("sheets", "Google Sheets",
              "متصل" if webhook else "جاهز للتفعيل",
              "قراءة وكتابة مصنف مُنجِز (اجتماعات/مهام/أشخاص/قرارات) ومزامنة ثنائية",
              last_sync=store.last_sync_at,
              imported=len(tasks) + len(meetings),
              errors=store.last_sync_error,
              disconnect=google_disconnect,
              activation="نشر Code.gs كتطبيق ويب وضبط رابط الويب هوك والرمز",
              path="/google"),
        entry("calendar", "Google Calendar",
              "متصل" if webhook else "جاهز للتفعيل", google_scope,
              last_sync=store.last_sync_at,
              imported=sum(1 for t in tasks if t.get("calendar_event_id")),
              disconnect=google_disconnect, path="/google"),
        entry("gmail", "Gmail",
              "متصل" if webhook else "جاهز للتفعيل",
              "إرسال رموز الدخول والتذكيرات عبر MailApp؛ استيراد البريد باللصق/.eml",
              imported=count_source("بريد"),
              disconnect=google_disconnect, path="/integrations"),
        entry("docs", "Google Docs",
              "متصل" if webhook else "جاهز للتفعيل",
              "إنشاء محاضر وتقارير أسبوعية في Drive بصيغة عربية منسقة",
              imported=len(meetings), disconnect=google_disconnect,
              path="/google"),
        entry("drive", "Google Drive",
              "متصل" if webhook else "جاهز للتفعيل",
              "رفع مرفقات <5MB وربطها بمهمة أو اجتماع",
              imported=sum(len(t.get("attachments") or []) for t in tasks),
              disconnect=google_disconnect, path="/google"),
        entry("forms", "Google Forms",
              "متصل" if (webhook or settings.GOOGLE_FORM_URL.strip())
              else "جاهز للتفعيل",
              "نموذج إرسال مهمة/اجتماع؛ الردود مسودات للمراجعة لا مهام تلقائية",
              imported=len(store.ingest_drafts),
              disconnect="إيقاف قبول ردود النموذج من إعداداته", path="/google"),
        entry("google_tasks", "Google Tasks",
              "متصل" if webhook else "جاهز للتفعيل",
              "مزامنة المهام المفتوحة إنشاءً وتحديثًا بالعنوان",
              imported=sum(1 for t in tasks
                           if str(t.get("status") or "") != "منجزة"),
              disconnect=google_disconnect, path="/google"),
        entry("meet", "Google Meet",
              "استيراد-تصدير",
              "استيراد نص/‏VTT اجتماع Meet كمسودة اجتماع للمراجعة",
              imported=sum(1 for m in meetings
                           if "meet" in str(m.get("source") or "").lower()),
              disconnect="لا اتصال دائم — استيراد يدوي فقط", path="/google"),
        entry("notebooklm", "NotebookLM", "استيراد-تصدير",
              "حزمة مصادر Markdown (اجتماعات/قرارات/مهام/أشخاص) بلا بريد إلكتروني",
              imported=len(meetings) + len(tasks),
              disconnect="لا اتصال دائم — تنزيل حزمة فقط", path="/google"),
        entry("whatsapp", "WhatsApp",
              "متصل" if (settings.whatsapp_configured
                         and not settings.WHATSAPP_TEST_MODE)
              else "جاهز للتفعيل",
              "لصق/تصدير محادثة الآن؛ Cloud API الرسمي برقم أعمال وopt-in عند التفعيل",
              imported=len(store.whatsapp_inbox) + count_source("واتساب"),
              disconnect="إلغاء opt-in لكل مستلم أو حذف بيانات Cloud API من الخادم",
              activation="رقم WhatsApp Business + تطبيق Meta + قالب معتمد + opt-in",
              path="/whatsapp"),
        entry("notion", "Notion",
              "متصل" if settings.notion_configured else "استيراد-تصدير",
              "تصدير CSV/JSON الآن؛ دفع API لقاعدة بيانات عند ضبط الرمز",
              imported=len(tasks),
              disconnect="حذف NOTION_TOKEN من الخادم أو إلغاء تكامل Notion",
              activation="ضبط NOTION_TOKEN وNOTION_DATABASE_ID",
              path="/integrations"),
        entry("make_n8n", "Make / n8n",
              "متصل" if settings.outbound_webhook_configured
              else "جاهز للتفعيل",
              "ويب هوك صادر لأحداث إنشاء/إنجاز/تأخر المهام",
              imported=len(store.outbound_log), errors=outbound_errors,
              disconnect="حذف OUTBOUND_WEBHOOK_URL من الخادم",
              activation="ضبط رابط Catch Hook في Make أو n8n",
              path="/integrations"),
        entry("fireflies_avoma", "Fireflies / Avoma", "استيراد-تصدير",
              "استيراد JSON/نص تفريغ مع كشف المتحدثين كمسودات للمراجعة",
              imported=count_source("تفريغ اجتماع"),
              disconnect="لا اتصال دائم — استيراد يدوي فقط",
              path="/integrations"),
        entry("gamma_canva", "Gamma / Canva", "استيراد-تصدير",
              "تصدير عرض Markdown وشرائح HTML وPPTX للصق في Gamma/Canva",
              imported=len(meetings),
              disconnect="لا اتصال دائم — تصدير ملفات فقط",
              path="/integrations"),
    ]
    return {
        "integrations": items,
        "counts": {
            "connected": sum(1 for i in items if i["status"] == "متصل"),
            "ready": sum(1 for i in items if i["status"] == "جاهز للتفعيل"),
            "import_export": sum(1 for i in items
                                 if i["status"] == "استيراد-تصدير"),
            "total": len(items),
        },
        "note_ar": ("الحالة صادقة كما هي على الخادم الآن: «متصل» يعني "
                    "مهيأ فعليًا، و«جاهز للتفعيل» يحتاج خطوة تفعيل، "
                    "و«استيراد-تصدير» تبادل ملفات بمراجعة بشرية."),
    }


# ------------------------------------------- expanded quality evaluation

_EVAL_BASE = date(2026, 12, 28)  # Monday; الخميس = +3, غدًا = +1, أسبوع = +7
_EVAL_NAMES = ["سارة العتيبي", "عمر الحربي", "نورة القحطاني", "خالد الشمري",
               "ليلى منصور", "فهد الدوسري", "مريم الزهراني", "ريم فرحات",
               "يوسف ناصر", "هند عادل"]
_EVAL_TITLES = ["إرسال جدول الاختبارات إلى الأقسام", "تجهيز تقرير الحضور الشهري",
                "مراجعة عرض السعر المعدل", "حجز قاعة الاجتماع الكبرى",
                "جمع بيانات التقرير الدوري", "تحديث سجل التكليفات الرسمي",
                "إعداد خطة القبول الجديدة", "فحص أنظمة السلامة في المبنى",
                "إرسال محضر اللجنة إلى الأعضاء", "تجهيز عروض صيانة التكييف"]
_EVAL_CATEGORIES = {
    "clear": "مهمة واضحة بمسؤول وموعد",
    "no_deadline": "بلا موعد",
    "no_owner": "بلا مسؤول",
    "suggestion": "اقتراح لا قرار",
    "cancelled": "ملغاة",
    "duplicate": "مكررة من مصدرين",
    "conflicting_deadline": "موعد متعارض",
    "no_task": "رسالة بلا مهمة",
    "colloquial": "صياغة عامية",
    "multiple": "التزامات متعددة",
}


def build_eval_cases() -> list[dict[str, Any]]:
    """100 synthetic Arabic cases (10 per category), hand-labelled."""
    cases: list[dict[str, Any]] = []

    def add(category: str, text: str, expected: list[dict[str, Any]],
            participants: list[str] | None = None) -> None:
        cases.append({"id": f"E{len(cases) + 1:03d}", "category": category,
                      "category_ar": _EVAL_CATEGORIES[category],
                      "text": text, "participants": participants or _EVAL_NAMES,
                      "expected": expected})

    for i in range(10):
        name, title = _EVAL_NAMES[i], _EVAL_TITLES[i]
        variant = i % 3
        if variant == 0:
            text = f"المسؤول: {name} عن {title} قبل الخميس، وهذا عاجل."
        elif variant == 1:
            text = f"يتولى {name} {title} خلال أسبوع."
        else:
            text = f"على {name} أن {title} غدًا، وهي مهمة."
        due = [3, 7, 1][variant]
        add("clear", text, [{"title": title, "owner": name, "due_offset": due}])
    for i in range(10):
        name, title = _EVAL_NAMES[i], _EVAL_TITLES[i]
        add("no_deadline", f"المسؤول: {name} عن {title}.",
            [{"title": title, "owner": name, "due_offset": None}])
    for i in range(10):
        title = _EVAL_TITLES[i]
        if i % 2:
            text = f"المطلوب {title} قبل الخميس."
            due = 3
        else:
            text = f"يجب {title} غدًا."
            due = 1
        add("no_owner", text, [{"title": title, "owner": "", "due_offset": due}])
    for i in range(10):
        name, title = _EVAL_NAMES[i], _EVAL_TITLES[i]
        add("suggestion", f"أقترح أن يتولى {name} {title} خلال أسبوع.",
            [{"title": title, "owner": name, "due_offset": 7,
              "suggestion": True}])
    for i in range(10):
        name, title = _EVAL_NAMES[i], _EVAL_TITLES[i]
        if i % 2:
            text = f"تم إلغاء مهمة {title} التي كانت على {name}."
        else:
            text = f"أُلغي تكليف {name} بـ{title} ولا داعي لمتابعتها."
        add("cancelled", text, [])
    for i in range(10):
        name, title = _EVAL_NAMES[i], _EVAL_TITLES[i]
        text = (f"المسؤول: {name} عن {title} قبل الخميس.\n"
                f"تأكيد أخير: المسؤول: {name} عن {title} قبل الخميس.")
        add("duplicate", text,
            [{"title": title, "owner": name, "due_offset": 3}])
    for i in range(10):
        name, title = _EVAL_NAMES[i], _EVAL_TITLES[i]
        text = (f"المسؤول: {name} عن {title} قبل الخميس.\n"
                f"المسؤول: {name} عن {title} غدًا.")
        add("conflicting_deadline", text,
            [{"title": title, "owner": name, "due_offset": 3,
              "conflict": True}])
    chatter = ["شكرًا لكم جميعًا، كان اجتماعًا مفيدًا ومثمرًا.",
               "صباح الخير، أتمنى لكم يومًا سعيدًا.",
               "الحضور اليوم كان ممتازًا في القاعة الكبرى.",
               "أعجبني عرض الفريق في الاجتماع الماضي كثيرًا.",
               "الطقس اليوم جميل ومناسب للفعالية الخارجية.",
               "تهانينا للفريق على نجاح الفعالية الأخيرة.",
               "القهوة في الاستراحة كانت ممتازة اليوم.",
               "سعدنا بلقاء الزملاء الجدد في الإدارة.",
               "الأجواء العامة في المكتب إيجابية هذا الأسبوع.",
               "شكرًا لحسن الاستقبال والضيافة الكريمة."]
    for text in chatter:
        add("no_task", text, [])
    colloquial = [
        ("يا عمر الحربي ابعت عرض السعر المعدل إلى العميل بكرة",
         "ابعت عرض السعر المعدل إلى العميل", "عمر الحربي"),
        ("يا سارة العتيبي جهزي جدول الاختبارات قبل الخميس",
         "جهزي جدول الاختبارات", "سارة العتيبي"),
        ("لازم نورة القحطاني تجهز خطة القبول خلال أسبوع",
         "تجهز خطة القبول", "نورة القحطاني"),
        ("المفروض خالد الشمري يراجع عروض الصيانة غدًا",
         "يراجع عروض الصيانة", "خالد الشمري"),
        ("يا ليلى منصور تابعي العميل هاتفيًا بكرة",
         "تابعي العميل هاتفيًا", "ليلى منصور"),
        ("لازم فهد الدوسري يرفع مشروع الرد قبل الخميس",
         "يرفع مشروع الرد", "فهد الدوسري"),
        ("يا مريم الزهراني ابعتي محضر اللجنة إلى الأعضاء بكرة",
         "ابعتي محضر اللجنة إلى الأعضاء", "مريم الزهراني"),
        ("المفروض ريم فرحات تحدث سجل التكليفات خلال أسبوع",
         "تحدث سجل التكليفات", "ريم فرحات"),
        ("يا يوسف ناصر احجز قاعة الاجتماع الكبرى غدًا",
         "احجز قاعة الاجتماع الكبرى", "يوسف ناصر"),
        ("لازم هند عادل تجمع بيانات التقرير الدوري قبل الخميس",
         "تجمع بيانات التقرير الدوري", "هند عادل"),
    ]
    colloquial_due = [1, 3, 7, 1, 1, 3, 1, 7, 1, 3]
    for (text, title, owner), due in zip(colloquial, colloquial_due):
        add("colloquial", text,
            [{"title": title, "owner": owner, "due_offset": due}])
    for i in range(10):
        n1, n2 = _EVAL_NAMES[i], _EVAL_NAMES[(i + 1) % 10]
        t1, t2 = _EVAL_TITLES[i], _EVAL_TITLES[(i + 1) % 10]
        text = (f"المسؤول: {n1} عن {t1} قبل الخميس.\n"
                f"المسؤول: {n2} عن {t2} غدًا.")
        add("multiple", text, [
            {"title": t1, "owner": n1, "due_offset": 3},
            {"title": t2, "owner": n2, "due_offset": 1}])
    return cases


def _pct(num: float, den: float) -> float:
    return round(100.0 * num / den, 1) if den else 0.0


def extended_evaluation() -> dict[str, Any]:
    """Score the deterministic extractor on the 100-case Arabic set.

    Predicted drafts pass through the real dedup/classification layer, so
    duplicate and conflicting cases measure the shipped behaviour, not a
    toy path. All numbers are computed live; nothing is hard-coded.
    """
    from datetime import timedelta

    cases = build_eval_cases()
    tp = fp = fn = 0
    raw_predicted = unique_predicted = duplicates_merged = 0
    conflicts_detected = conflicts_expected = 0
    owner_ok = owner_total = due_ok = due_total = 0
    suggestion_ok = suggestion_total = 0
    by_category: dict[str, dict[str, int]] = {}
    failures: list[dict[str, Any]] = []
    for case in cases:
        result = fallback_extract(case["text"], meeting_date=_EVAL_BASE,
                                  participants=case["participants"])
        drafts = annotate_drafts([dict(t) for t in result["tasks"]])
        raw_predicted += len(drafts)
        # Simulate approval-time dedup: merge duplicates/conflicts.
        unique: list[dict[str, Any]] = []
        for draft in drafts:
            match = find_match(draft, unique)
            if match is None:
                unique.append(draft)
            else:
                duplicates_merged += 1
                if conflict_fields(draft, match):
                    conflicts_detected += 1
        unique_predicted += len(unique)
        expected = case["expected"]
        conflicts_expected += sum(1 for e in expected if e.get("conflict"))
        # Greedy matching by token overlap.
        used: set[int] = set()
        case_tp = 0
        for exp in expected:
            exp_tokens = token_set(exp["title"])
            best, best_score = -1, 0.0
            for j, pred in enumerate(unique):
                if j in used:
                    continue
                pred_tokens = token_set(pred.get("title"))
                union = exp_tokens | pred_tokens
                score = len(exp_tokens & pred_tokens) / len(union) if union else 0
                if score > best_score:
                    best, best_score = j, score
            if best >= 0 and best_score >= 0.35:
                used.add(best)
                case_tp += 1
                pred = unique[best]
                if exp.get("owner"):
                    owner_total += 1
                    owner_ok += int(normalize_text(pred.get("owner"))
                                    == normalize_text(exp["owner"]))
                due_total += 1
                expected_due = ("" if exp.get("due_offset") is None else
                                (_EVAL_BASE + timedelta(
                                    days=exp["due_offset"])).isoformat())
                due_ok += int(str(pred.get("due_date") or "")[:10]
                              == expected_due)
                if exp.get("suggestion"):
                    suggestion_total += 1
                    suggestion_ok += int("suggestion" in (pred.get("flags") or []))
            else:
                failures.append({"case_id": case["id"],
                                 "category_ar": case["category_ar"],
                                 "expected_title": exp["title"],
                                 "text": case["text"][:160]})
        case_fp = len(unique) - len(used)
        case_fn = len(expected) - case_tp
        tp += case_tp
        fp += case_fp
        fn += case_fn
        row = by_category.setdefault(case["category"], {
            "cases": 0, "tp": 0, "fp": 0, "fn": 0})
        row["cases"] += 1
        row["tp"] += case_tp
        row["fp"] += case_fp
        row["fn"] += case_fn
    precision = _pct(tp, tp + fp)
    recall = _pct(tp, tp + fn)
    f1 = round(2 * precision * recall / (precision + recall), 1) \
        if (precision + recall) else 0.0
    return {
        "cases": len(cases),
        "categories": [{"key": k, "label_ar": _EVAL_CATEGORIES[k],
                        **v,
                        "precision": (_pct(v["tp"], v["tp"] + v["fp"])
                                      if v["tp"] + v["fp"] else None),
                        "recall": (_pct(v["tp"], v["tp"] + v["fn"])
                                   if v["tp"] + v["fn"] else None)}
                       for k, v in by_category.items()],
        "metrics": {
            "precision": precision, "recall": recall, "f1": f1,
            "tp": tp, "fp": fp, "fn": fn,
            "assignee_accuracy": _pct(owner_ok, owner_total),
            "deadline_accuracy": _pct(due_ok, due_total),
            "duplicate_rate": _pct(duplicates_merged, raw_predicted),
            "duplicates_merged": duplicates_merged,
            "hallucination_rate": _pct(fp, unique_predicted),
            "conflicts_detected": conflicts_detected,
            "conflicts_expected": conflicts_expected,
            "suggestion_flag_accuracy": _pct(suggestion_ok, suggestion_total),
            "human_correction_rate": None,
            "human_correction_note_ar": (
                "غير مقاس بعد: يحتاج تتبع تعديلات المراجعين الحقيقيين في "
                "الاستخدام الفعلي؛ لا يُخترع رقم قبل وجود بيانات."),
        },
        "failures": failures[:20],
        "methodology_ar": [
            "100 حالة عربية اصطناعية مُعلَّمة يدويًا: 10 فئات × 10 حالات "
            "(واضحة، بلا موعد، بلا مسؤول، اقتراح، ملغاة، مكررة، موعد "
            "متعارض، بلا مهمة، عامية، التزامات متعددة).",
            "يُشغَّل المستخرج الحتمي حيًّا على كل حالة، ثم تمر المسودات "
            "بطبقة التصنيف والدمج الحقيقية قبل المطابقة مع المتوقع.",
            "دقة المسؤول والموعد تُحسب على المهام المطابقة فقط؛ الموعد "
            "الفارغ المتوقع يُحسب صحيحًا فقط إذا بقي فارغًا (لا اختراع).",
            "معدل التكرار = المدموجة ÷ المستخرجة الخام، ومعدل الهلوسة = "
            "الزائدة ÷ المستخرجة بعد الدمج.",
        ],
        "limitations_ar": [
            "حالات اصطناعية قصيرة وصريحة الصياغة قريبة من قوالب "
            "المستخرج نفسه، لذا قد تبلغ الأرقام 100٪ هنا دون أن تعني "
            "أداءً عامًا؛ الأداء على حوار حقيقي "
            "متداخل وطويل سيكون أقل، والأرقام مؤشر إثبات مفهوم لا وعد عام.",
            "المستخرج الحتمي قواعد عربية مكتوبة يدويًا؛ صياغات خارج "
            "قوالبه قد تفوته، وهنا يأتي دور Gemini مع المراجعة البشرية.",
            "معدل تصحيح الإنسان غير مقاس حتى تتوفر بيانات مراجعة حقيقية.",
        ],
    }
