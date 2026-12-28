"""WhatsApp integration for مُنجِز.

Three honest tiers:
1. Import: paste a WhatsApp chat export -> parsed messages -> the normal
   meeting analysis -> task drafts a human approves. Works today, no Meta
   account needed.
2. Webhook inbox + Arabic commands («تم»/«أجل»/«مهامي»/«ملخص»): needs a
   WhatsApp Business Platform app pointing at /api/v1/whatsapp/webhook.
   Inbound messages become draft tasks only — never auto-approved.
3. Sending: gated by explicit per-recipient opt-in; free-form text only
   within 24h of the recipient's last inbound message, otherwise an
   approved template (Meta rules). Test mode (default) only logs.

Phone numbers are masked (***1234) in every payload and log line.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from app.commitments import annotate_drafts, merge_or_create
from app.config import Settings
from app.extractor import analyze_transcript, fallback_extract, normalize_priority
from app.intelligence import is_open, normalize_text, token_set
from app.store import Store, normalize_status, parse_date, public_task

GRAPH_API_VERSION = "v21.0"


class WhatsAppError(Exception):
    def __init__(self, status: int, detail: str, message_ar: str,
                 code: str = "WHATSAPP_ERROR") -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail
        self.message_ar, self.code = message_ar, code


# ------------------------------------------------------------------- phones

def normalize_phone(value: Any) -> str:
    """Digits with a leading + when international; '' when unusable."""
    raw = str(value or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    # Canonical international form so «+9665…» (typed) matches «9665…»
    # (Meta's wa_id) for opt-in / 24h-window lookups.
    if raw.startswith("+") or len(digits) >= 11:
        return "+" + digits
    return digits


def mask_phone(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return f"***{digits[-4:]}" if len(digits) >= 4 else "***"


# ------------------------------------------------------------- export parser

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
# [27/12/2026, 5:05 PM] Sender: msg  /  [٢٧/١٢/٢٠٢٦، ٥:٠٥ م] ...
_BRACKET_RE = re.compile(
    r"^\[(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})[،,]\s*(.+?)\]\s*(.*)$")
# 27/12/2026, 5:05 م - Sender: msg
_DASH_RE = re.compile(
    r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})[،,]\s*(.+?)\s*[-–—]\s*(.*)$")
# 2026-12-27, 17:05 - Sender: msg
_ISO_RE = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})[،, ]\s*(.+?)\s*[-–—]\s*(.*)$")
_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*"
    r"(AM|PM|am|pm|ص|م|صباحًا|صباحا|مساءً|مساء)?")
_SYSTEM_PHRASES = (
    "messages and calls are end-to-end encrypted",
    "الرسائل والمكالمات مشفرة", "تم إنشاء المجموعة", "created group",
    "انضم", "غادر", "أضاف", "أزال", "changed the subject",
    "غيّر موضوع", "غيّرت موضوع", "security code changed",
    "تغير رمز الأمان", "you were added", "تمت إضافتك",
)
_MEDIA_PHRASES = (
    "<media omitted>", "media omitted", "<تم استبعاد الوسائط>",
    "تم حذف هذه الرسالة", "this message was deleted",
    "الصورة غير مرفقة", "image omitted", "video omitted",
    "audio omitted", "sticker omitted", "gif omitted",
    "document omitted", "<attached:", "مرفق:",
)


def _parse_time(text: str) -> tuple[int, int, int] | None:
    m = _TIME_RE.search(text)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    second = int(m.group(3) or 0)
    marker = (m.group(4) or "").strip()
    if marker in ("PM", "pm", "م", "مساءً", "مساء") and hour < 12:
        hour += 12
    elif marker in ("AM", "am", "ص", "صباحًا", "صباحا") and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    return hour, minute, second


def _make_timestamp(day: int, month: int, year: int,
                    time_text: str) -> datetime | None:
    if year < 100:
        year += 2000
    # DD/MM by default (Egypt/Saudi exports); swap only when impossible.
    if month > 12 and day <= 12:
        day, month = month, day
    parsed_time = _parse_time(time_text)
    if parsed_time is None:
        return None
    try:
        return datetime(year, month, day, *parsed_time)
    except ValueError:
        return None


def parse_whatsapp_text(text: str) -> dict[str, Any]:
    """Parse a WhatsApp export / pasted chat.

    Returns {messages:[{timestamp,sender,text}], senders, skipped:[...]}.
    System and media-placeholder lines are skipped and flagged in
    ``skipped``; multiline messages keep their continuation lines.
    """
    messages: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip().translate(_ARABIC_DIGITS)
        if not line:
            continue
        stamp: datetime | None = None
        rest = ""
        m = _BRACKET_RE.match(line) or _DASH_RE.match(line)
        if m:
            stamp = _make_timestamp(int(m.group(1)), int(m.group(2)),
                                    int(m.group(3)), m.group(4))
            rest = m.group(5).strip()
        else:
            m = _ISO_RE.match(line)
            if m:
                stamp = _make_timestamp(int(m.group(3)), int(m.group(2)),
                                        int(m.group(1)), m.group(4))
                rest = m.group(5).strip()
        if stamp is None:
            if messages:  # multiline continuation of the previous message
                messages[-1]["text"] += "\n" + raw_line.strip()
            else:
                skipped.append({"line": raw_line.strip()[:200],
                                "kind": "unparsed",
                                "reason_ar": "سطر لا يطابق صيغة تصدير واتساب."})
            continue
        lowered = rest.lower()
        sender_match = re.match(r"^([^:：]{1,60})[:：]\s*(.*)$", rest,
                                flags=re.DOTALL)
        if sender_match is None or any(p in lowered for p in _SYSTEM_PHRASES):
            skipped.append({"line": raw_line.strip()[:200], "kind": "system",
                            "reason_ar": "رسالة نظام من واتساب."})
            continue
        sender, body = sender_match.group(1).strip(), sender_match.group(2).strip()
        if any(p in body.lower() for p in _MEDIA_PHRASES) or not body:
            skipped.append({"line": raw_line.strip()[:200], "kind": "media",
                            "reason_ar": "وسائط/رسالة محذوفة لا نص فيها."})
            continue
        messages.append({"timestamp": stamp.isoformat(timespec="seconds"),
                         "sender": sender, "text": body})
    senders = list(dict.fromkeys(m["sender"] for m in messages))
    return {"messages": messages, "senders": senders, "skipped": skipped}


def _drafts_from_analysis(analysis: dict[str, Any],
                          messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    drafts = []
    for task in analysis.get("tasks") or []:
        title_tokens = token_set(task.get("title", ""))
        sender, snippet = str(task.get("owner") or ""), ""
        best = 0
        for message in messages:
            shared = len(title_tokens & token_set(message["text"]))
            if shared > best:
                best, sender, snippet = shared, message["sender"], message["text"]
        drafts.append({
            "title": task.get("title", ""), "owner": task.get("owner", ""),
            "due_date": task.get("due_date", ""),
            "priority": normalize_priority(task.get("priority")),
            "environment": task.get("environment", ""),
            "source": "واتساب", "sender": sender,
            "snippet": snippet[:300],
            "evidence_text": task.get("evidence_text") or snippet[:500],
            "extracted_at": task.get("extracted_at") or date.today().isoformat(),
            "confidence": task.get("confidence"),
            "approval_status": "قيد المراجعة",
            "is_suggestion": bool(task.get("is_suggestion")),
        })
    return drafts


def parse_and_analyze(settings: Settings, text: str,
                      source_name: str = "",
                      environment: str = "") -> dict[str, Any]:
    parsed = parse_whatsapp_text(text)
    messages = parsed["messages"]
    if not messages:
        raise WhatsAppError(
            422, "No WhatsApp messages could be parsed.",
            "لم أتعرف على أي رسالة بصيغة تصدير واتساب؛ الصق المحادثة كما هي "
            "من «تصدير الدردشة» أو انسخها بسطور «التاريخ، الوقت - الاسم: "
            "الرسالة».", "VALIDATION_ERROR")
    transcript = "\n".join(f"{m['sender']}: {m['text']}" for m in messages)
    first_day = parse_date(messages[0]["timestamp"]) or date.today()
    analysis = analyze_transcript(
        settings, transcript, meeting_date=first_day,
        participants=parsed["senders"], environment=environment,
        source="واتساب")
    return {
        "messages": messages, "senders": parsed["senders"],
        "skipped": parsed["skipped"], "source_name": source_name,
        "analysis": analysis,
        "drafts": _drafts_from_analysis(analysis, messages),
    }


def create_tasks_from_drafts(store: Store,
                             drafts: list[dict[str, Any]]
                             ) -> list[dict[str, Any]]:
    """Create/merge real tasks from approved WhatsApp drafts (human gate).

    Duplicates merge their WhatsApp source into the existing task and
    conflicting owner/deadline values are recorded for human choice;
    an empty deadline stays empty (never invented).
    """
    created: list[dict[str, Any]] = []
    today = date.today()
    for draft in drafts:
        title = str(draft.get("title") or "").strip()
        if not title:
            continue
        description_bits = ["المصدر: واتساب"]
        if str(draft.get("sender") or "").strip():
            description_bits.append(f"المرسل: {draft['sender']}")
        evidence = str(draft.get("evidence_text")
                       or draft.get("snippet") or "").strip()
        if evidence:
            description_bits.append(f"النص: {evidence}")
        parsed_due = parse_date(draft.get("due_date"))
        task = {
            "id": "", "meeting_id": "",
            "title": title,
            "owner": str(draft.get("owner") or "").strip(),
            "due_date": parsed_due.isoformat() if parsed_due else "",
            "priority": normalize_priority(draft.get("priority")),
            "status": "جديدة",
            "environment": str(draft.get("environment") or "").strip(),
            "description": "\n".join(description_bits),
            "calendar_event_id": "",
            "created_at": today.isoformat(),
            "updated_at": today.isoformat(), "completed_at": "",
            "source": "واتساب",
            "evidence_text": evidence,
            "sender": str(draft.get("sender") or "").strip(),
            "extracted_at": str(draft.get("extracted_at")
                                or today.isoformat()),
            "confidence": draft.get("confidence"),
            "approval_status": "معتمد",
            "is_suggestion": bool(draft.get("is_suggestion")),
        }
        result_task, outcome = merge_or_create(store, task)
        if outcome == "created":
            created.append(result_task)
        elif result_task not in created:
            created.append(result_task)
    if created:
        store.push_tasks(created)
    return created


# ------------------------------------------------------------------- digest

def digest_payload(store: Store, owner: str = "",
                   today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    open_tasks = [t for t in store.tasks.values() if is_open(t)
                  and (not owner
                       or str(t.get("owner") or "").strip() == owner)]
    due_today = [t for t in open_tasks
                 if parse_date(t.get("due_date")) == today]
    overdue = [t for t in open_tasks
               if (parse_date(t.get("due_date")) or today) < today]
    high = [t for t in open_tasks
            if normalize_priority(t.get("priority")) == "عالية"
            and t not in due_today and t not in overdue]

    def lines(tasks: list[dict[str, Any]]) -> list[str]:
        if not tasks:
            return ["• لا شيء"]
        out = []
        for task in sorted(tasks, key=lambda t: str(t.get("due_date") or "")):
            who = "" if owner else f" — {task.get('owner') or 'غير مسندة'}"
            out.append(f"• {task.get('title', '')}{who} "
                       f"({task.get('due_date') or 'بلا موعد'})")
        return out

    title = f"*مُنجِز — ملخص {owner}*" if owner else "*مُنجِز — ملخص اليوم*"
    text = "\n".join([
        title, f"_{today.isoformat()}_", "",
        f"*اليوم ({len(due_today)})*", *lines(due_today), "",
        f"*متأخرة ({len(overdue)})*", *lines(overdue), "",
        f"*عالية الأولوية ({len(high)})*", *lines(high), "",
        "رد بـ«تم» لإنجاز أحدث مهمة، أو «أجل» لتأجيلها يومًا، "
        "أو «مهامي» لعرض مهامك.",
    ])
    return {
        "text": text,
        "counts": {"today": len(due_today), "overdue": len(overdue),
                   "high_priority": len(high), "total_open": len(open_tasks)},
        "owner": owner,
    }


def reminders_payload(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    horizon = today + timedelta(days=3)
    owners = sorted({str(t.get("owner") or "").strip()
                     for t in store.tasks.values() if is_open(t)
                     and str(t.get("owner") or "").strip()
                     and (parse_date(t.get("due_date")) or horizon) <= horizon})
    opt_by_name = {str(r.get("name") or ""): r
                   for r in store.whatsapp_opt_ins.values()}
    reminders = []
    for owner in owners:
        digest = digest_payload(store, owner, today)
        record = opt_by_name.get(owner)
        reminders.append({
            "owner": owner,
            "phone_masked": mask_phone(record["phone"]) if record else "",
            "opted_in": bool(record and record.get("opted_in")),
            "counts": digest["counts"],
            "digest_preview": digest["text"],
        })
    return {"reminders": reminders, "count": len(reminders),
            "note_ar": ("قائمة انتظار فقط: لا يُرسل شيء من هنا. الإرسال "
                        "يتطلب موافقة المستلم (opt-in) وقالبًا معتمدًا "
                        "خارج نافذة 24 ساعة.")}


# ------------------------------------------------------------------ commands

_COMMANDS = [
    ("complete", ("تم", "تمت", "انجزت", "أنجزت", "خلصت", "اكتملت")),
    ("snooze", ("اجل", "أجل", "أجّل", "اجلها", "أجلها", "تأجيل", "اجّل")),
    ("my_tasks", ("مهامي", "مهامى", "مهام", "قائمتي")),
    ("digest", ("ملخص", "الملخص", "ملخصي", "اليوم")),
]


def detect_command(text: str) -> str:
    normalized = normalize_text(text)
    first = normalized.split()[0] if normalized.split() else ""
    for command, triggers in _COMMANDS:
        if first in {normalize_text(t) for t in triggers} \
                or normalized in {normalize_text(t) for t in triggers}:
            return command
    return "unknown"


def handle_command(store: Store, *, text: str, sender_name: str = "",
                   phone: str = "", today: date | None = None
                   ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run one Arabic command. Returns (result, changed_tasks)."""
    today = today or date.today()
    command = detect_command(text)
    sender_name = sender_name.strip()
    if not sender_name and phone:
        record = store.whatsapp_opt_ins.get(normalize_phone(phone))
        sender_name = str(record.get("name") or "") if record else ""
    mine = [t for t in store.tasks.values() if is_open(t)
            and sender_name
            and str(t.get("owner") or "").strip() == sender_name]
    mine.sort(key=lambda t: (str(t.get("due_date") or "9999-12-31"),
                             str(t.get("id", ""))))
    changed: list[dict[str, Any]] = []
    note = ""
    if command in ("complete", "snooze") and not mine:
        pool = [t for t in store.tasks.values() if is_open(t)]
        pool.sort(key=lambda t: (str(t.get("created_at") or ""),
                                 str(t.get("id", ""))), reverse=True)
        mine = pool[:1]
        note = (" (لم أتعرف على مهام باسمك، فطبّقت الأمر على أحدث مهمة "
                "مفتوحة في النظام؛ راجعها.)") if mine else ""

    if command == "complete":
        if not mine:
            reply = "لا توجد مهام مفتوحة لإنجازها. أحسنت! ✅"
            tasks: list[dict[str, Any]] = []
        else:
            task = mine[0]
            with store.lock:
                task["status"] = "منجزة"
                task["completed_at"] = today.isoformat()
                task["updated_at"] = today.isoformat()
            changed.append(task)
            reply = f"تم إنجاز: «{task.get('title', '')}» ✅{note}"
            tasks = [public_task(task, today)]
    elif command == "snooze":
        if not mine:
            reply = "لا توجد مهام مفتوحة لتأجيلها."
            tasks = []
        else:
            task = mine[0]
            due = parse_date(task.get("due_date")) or today
            new_due = max(due, today) + timedelta(days=1)
            with store.lock:
                task["due_date"] = new_due.isoformat()
                task["updated_at"] = today.isoformat()
            changed.append(task)
            reply = (f"أُجّلت «{task.get('title', '')}» إلى "
                     f"{new_due.isoformat()}.{note}")
            tasks = [public_task(task, today)]
    elif command == "my_tasks":
        tasks = [public_task(t, today) for t in mine]
        if mine:
            listing = "\n".join(
                f"• {t.get('title', '')} ({t.get('due_date') or 'بلا موعد'})"
                for t in mine[:10])
            reply = f"*مهامك المفتوحة ({len(mine)})*\n{listing}"
        elif sender_name:
            reply = f"لا مهام مفتوحة باسم {sender_name}. 🎉"
        else:
            reply = ("لم أتعرف على اسمك بعد؛ اطلب من الإدارة ربط رقمك "
                     "باسمك في موافقات واتساب.")
    elif command == "digest":
        digest = digest_payload(store, sender_name, today)
        reply = digest["text"]
        tasks = [public_task(t, today) for t in mine]
    else:
        reply = ("لم أفهم الأمر. الأوامر المتاحة: «تم» لإنجاز أحدث مهمة، "
                 "«أجل» لتأجيلها يومًا، «مهامي» لعرض مهامك، «ملخص» "
                 "لملخص اليوم.")
        tasks = []
    if changed:
        store.push_tasks(changed)
    return ({"command": command, "reply_ar": reply, "tasks": tasks},
            changed)


# -------------------------------------------------------------- opt-in/send

def set_opt_in(store: Store, *, phone: str, name: str,
               opted_in: bool) -> dict[str, Any]:
    normalized = normalize_phone(phone)
    if not normalized:
        raise WhatsAppError(422, "Invalid phone number.",
                            "أدخل رقم هاتف صحيحًا بصيغة دولية.",
                            "VALIDATION_ERROR")
    record = {"phone": normalized, "name": name.strip(),
              "opted_in": bool(opted_in),
              "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with store.lock:
        store.whatsapp_opt_ins[normalized] = record
    return record


def opt_ins_payload(store: Store) -> dict[str, Any]:
    items = [{
        "phone": mask_phone(r["phone"]), "phone_masked": mask_phone(r["phone"]),
        "name": r.get("name", ""), "opted_in": bool(r.get("opted_in")),
        "updated_at": r.get("updated_at", ""),
    } for r in sorted(store.whatsapp_opt_ins.values(),
                      key=lambda r: str(r.get("name", "")))]
    return {"opt_ins": items, "count": len(items)}


def _within_24h(store: Store, phone: str) -> bool:
    raw = store.whatsapp_last_inbound.get(normalize_phone(phone), "")
    try:
        last = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - last <= timedelta(hours=24)


def send_whatsapp_message(store: Store, settings: Settings, *, phone: str,
                          text: str = "", template_name: str = "",
                          template_params: list[str] | None = None
                          ) -> dict[str, Any]:
    """The single send gate used by manual sends, reminders and digests."""
    normalized = normalize_phone(phone)
    if not normalized:
        raise WhatsAppError(422, "Invalid phone number.",
                            "أدخل رقم هاتف صحيحًا بصيغة دولية.",
                            "VALIDATION_ERROR")
    record = store.whatsapp_opt_ins.get(normalized)
    if not record or not record.get("opted_in"):
        raise WhatsAppError(
            403, "Recipient has not opted in to WhatsApp messages.",
            "لا يمكن الإرسال: هذا الرقم لم يوافق صراحة على رسائل واتساب "
            "(opt-in). سجّل موافقته أولًا من صفحة واتساب.", "OPT_IN_REQUIRED")
    if settings.WHATSAPP_TEST_MODE or not settings.whatsapp_configured:
        with store.lock:
            store.whatsapp_sent_log.append({
                "phone_masked": mask_phone(normalized),
                "template": template_name or "",
                "text_preview": (text or "")[:120],
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "test_mode": True,
            })
        return {"sent": False, "test_mode": True, "logged": True,
                "phone_masked": mask_phone(normalized),
                "message_ar": ("وضع الاختبار: لم تُرسل رسالة فعلية، سُجلت "
                               "المحاولة فقط. فعّل WHATSAPP_TOKEN و"
                               "WHATSAPP_PHONE_NUMBER_ID وأوقف وضع الاختبار "
                               "للإرسال الحقيقي.")}
    if template_name:
        parameters = [{"type": "text", "text": str(p)}
                      for p in (template_params or [])]
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp", "to": normalized.lstrip("+"),
            "type": "template",
            "template": {"name": template_name,
                         "language": {"code": "ar"},
                         "components": [{"type": "body",
                                         "parameters": parameters}]
                         if parameters else []},
        }
    else:
        if not text.strip():
            raise WhatsAppError(422, "Empty message text.",
                                "نص الرسالة فارغ.", "VALIDATION_ERROR")
        if not _within_24h(store, normalized):
            raise WhatsAppError(
                422, "Outside the 24-hour customer service window.",
                "خارج نافذة 24 ساعة من آخر رسالة واردة من المستلم: لا "
                "يُسمح إلا بقالب معتمد من Meta (template_name).",
                "TEMPLATE_REQUIRED")
        payload = {"messaging_product": "whatsapp",
                   "to": normalized.lstrip("+"), "type": "text",
                   "text": {"body": text}}
    url = (f"https://graph.facebook.com/{GRAPH_API_VERSION}/"
           f"{settings.WHATSAPP_PHONE_NUMBER_ID.strip()}/messages")
    try:
        with httpx.Client(timeout=30.0) as client:
            response = client.post(
                url, json=payload,
                headers={"Authorization":
                         f"Bearer {settings.WHATSAPP_TOKEN.strip()}"})
    except httpx.HTTPError as exc:
        raise WhatsAppError(502, f"WhatsApp Graph API unreachable: {type(exc).__name__}",
                            "تعذر الوصول إلى WhatsApp Graph API؛ حاول لاحقًا.",
                            "WHATSAPP_UPSTREAM") from exc
    if response.status_code >= 400:
        raise WhatsAppError(
            502, f"WhatsApp Graph API error {response.status_code}.",
            "رفض WhatsApp Graph API الإرسال؛ تحقق من القالب والرقم "
            "وصلاحيات التوكن.", "WHATSAPP_UPSTREAM")
    message_id = ""
    try:
        message_id = str(response.json()["messages"][0]["id"])
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    with store.lock:
        store.whatsapp_sent_log.append({
            "phone_masked": mask_phone(normalized),
            "template": template_name or "",
            "text_preview": (text or "")[:120],
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "test_mode": False, "message_id": message_id,
        })
    return {"sent": True, "test_mode": False, "logged": True,
            "phone_masked": mask_phone(normalized), "message_id": message_id,
            "message_ar": "أُرسلت رسالة واتساب."}


# ------------------------------------------------------------------- webhook

def verify_signature(settings: Settings, raw_body: bytes,
                     header: str) -> bool:
    secret = settings.WHATSAPP_APP_SECRET.strip()
    if not secret:
        return True  # not configured: nothing to verify against
    provided = header.strip().removeprefix("sha256=")
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return bool(provided) and hmac.compare_digest(provided, expected)


def _next_inbox_id(store: Store) -> str:
    highest = 0
    for item in store.whatsapp_inbox:
        m = re.fullmatch(r"WA-(\d+)", str(item.get("id", "")))
        if m:
            highest = max(highest, int(m.group(1)))
    return f"WA-{highest + 1:04d}"


def process_webhook_payload(store: Store, settings: Settings,
                            payload: dict[str, Any]
                            ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Queue inbound messages, draft tasks, run commands.

    Returns (summary, changed_tasks) — changed tasks come from commands
    («تم»/«أجل») so the caller can audit them. Drafts are never approved
    automatically.
    """
    received = queued = statuses = 0
    commands: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            contacts = {str(c.get("wa_id") or ""):
                        str((c.get("profile") or {}).get("name") or "")
                        for c in value.get("contacts") or []}
            statuses += len(value.get("statuses") or [])
            for message in value.get("messages") or []:
                received += 1
                phone = normalize_phone(message.get("from")) \
                    or str(message.get("from") or "")
                sender_name = contacts.get(str(message.get("from") or ""), "")
                if not sender_name and phone:
                    record = store.whatsapp_opt_ins.get(phone)
                    sender_name = str(record.get("name") or "") if record else ""
                body = str((message.get("text") or {}).get("body") or "")
                if phone:
                    with store.lock:
                        store.whatsapp_last_inbound[phone] = now
                if detect_command(body) != "unknown":
                    result, cmd_changed = handle_command(
                        store, text=body, sender_name=sender_name, phone=phone)
                    commands.append({"phone_masked": mask_phone(phone),
                                     **result})
                    changed.extend(cmd_changed)
                    item_status, drafts = "أمر", []
                else:
                    item_status = "جديد"
                    drafts = []
                    if body.strip():
                        analysis = fallback_extract(
                            f"{sender_name or 'مرسل واتساب'}: {body}",
                            meeting_date=date.today(),
                            participants=[sender_name] if sender_name else [])
                        drafts = _drafts_from_analysis(
                            analysis,
                            [{"sender": sender_name, "text": body}])
                item = {
                    "id": _next_inbox_id(store),
                    "wa_message_id": str(message.get("id") or ""),
                    "phone": phone, "sender_name": sender_name,
                    "text": body, "type": str(message.get("type") or "text"),
                    "received_at": now, "status": item_status,
                    "drafts": drafts,
                }
                with store.lock:
                    store.whatsapp_inbox.append(item)
                queued += 1
    return ({"received": received, "queued": queued, "statuses": statuses,
             "commands": commands}, changed)


def inbox_payload(store: Store) -> dict[str, Any]:
    items = [{
        "id": item["id"], "phone_masked": mask_phone(item.get("phone")),
        "sender_name": item.get("sender_name", ""),
        "sender": item.get("sender_name", ""),
        "text": str(item.get("text") or "")[:280],
        "snippet": str(item.get("text") or "")[:280],
        "drafts": item.get("drafts") or [],
        "status": item.get("status", "جديد"),
        "received_at": item.get("received_at", ""),
    } for item in reversed(store.whatsapp_inbox)]
    return {"items": items, "count": len(items)}


def status_payload(store: Store, settings: Settings) -> dict[str, Any]:
    return {
        "configured": settings.whatsapp_configured,
        "test_mode": bool(settings.WHATSAPP_TEST_MODE),
        "webhook_path": "/api/v1/whatsapp/webhook",
        "verify_token_set": bool(settings.WHATSAPP_VERIFY_TOKEN.strip()),
        "phone_number_id_set": bool(settings.WHATSAPP_PHONE_NUMBER_ID.strip()),
        "templates": {"reminder": settings.WHATSAPP_TEMPLATE_REMINDER,
                      "digest": settings.WHATSAPP_TEMPLATE_DIGEST},
        "opt_ins": sum(1 for r in store.whatsapp_opt_ins.values()
                       if r.get("opted_in")),
        "inbox": sum(1 for i in store.whatsapp_inbox
                     if i.get("status") == "جديد"),
        "note_ar": ("الاستيراد بلصق المحادثة يعمل فورًا دون حساب Meta. "
                    "الاستقبال الحي والإرسال يحتاجان حساب WhatsApp "
                    "Business Platform ورقمًا مخصصًا وقوالب معتمدة؛ "
                    "الإرسال لمن وافق صراحة فقط، ونص حر داخل 24 ساعة من "
                    "آخر رسالة واردة وإلا قالب معتمد. ردود الأوامر تُحسب "
                    "وتُسجل ولا تُرسل تلقائيًا في هذه النسخة."),
    }
