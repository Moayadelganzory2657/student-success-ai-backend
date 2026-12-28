"""مُنجِز wave 2 — ingestion, integrations, task depth, coach, reports.

Additive only: every route here is new; existing contracts are untouched
(public_task/public_meeting merely gained fields). Human-in-the-loop holds:
ingestion returns *drafts*; only an explicit approve creates tasks.
Secrets (NOTION_TOKEN, webhook secret) are read from settings and never
returned, logged, or embedded in error messages.
"""

from __future__ import annotations

import base64
import binascii
import calendar as _calendar
import csv
import email
import email.policy
import email.utils
import html as _html
import io
import json
import re
import secrets
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape as _xml_escape

import httpx
from fastapi import Body, Depends, FastAPI
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.auth import (Principal, is_placeholder_email, normalize_email,
                      normalize_role, role_label_ar)
from app.commitments import annotate_drafts, merge_or_create
from app.config import BRAND_COLORS, Settings
from app.extractor import analyze_transcript, normalize_priority
from app.intelligence import schedule_week_payload
from app.store import (Store, _as_id_list, _as_json_list, is_overdue,
                       normalize_recurrence, normalize_status, parse_date,
                       public_decision, public_meeting, public_person,
                       public_task)

# ------------------------------------------------------------------ helpers


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> date:
    return date.today()


def gemini_text(settings: Settings, prompt: str,
                timeout: float = 30.0) -> str | None:
    """One-shot Gemini text call; None on any failure (caller falls back)."""
    key = settings.GEMINI_API_KEY.strip()
    if not key:
        return None
    try:
        response = httpx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{settings.gemini_model}:generateContent",
            headers={"x-goog-api-key": key,
                     "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": 0.3,
                                       "maxOutputTokens": 4096}},
            timeout=timeout)
        if response.status_code >= 400:
            return None
        parts = response.json()["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        return text or None
    except Exception:
        return None


# ------------------------------------------------------- outbound webhook


def emit_outbound(store: Store, settings: Settings, event: str,
                  task: dict[str, Any] | None = None,
                  extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Emit task.* event to OUTBOUND_WEBHOOK_URL (Make/n8n). Test-mode log
    when unset. Never raises; every attempt is recorded in store log."""
    payload: dict[str, Any] = {
        "event": event, "source": "munjiz", "sent_at": _now_iso(),
        "task": public_task(task) if task else None,
    }
    if extra:
        payload.update(extra)
    # Comments/activity can be bulky; Make/n8n only need the task core.
    if payload["task"]:
        payload["task"] = {k: v for k, v in payload["task"].items()
                           if k not in ("comments", "activity")}
    entry: dict[str, Any] = {
        "time": _now_iso(), "event": event,
        "task_id": str((task or {}).get("id", "")),
        "test_mode": not settings.outbound_webhook_configured,
        "delivered": False, "status_code": None, "error": "",
    }
    if settings.outbound_webhook_configured:
        headers = {"Content-Type": "application/json"}
        if settings.OUTBOUND_WEBHOOK_SECRET.strip():
            headers["X-Munjiz-Secret"] = settings.OUTBOUND_WEBHOOK_SECRET.strip()
        try:
            response = httpx.post(settings.OUTBOUND_WEBHOOK_URL.strip(),
                                  json=payload, headers=headers, timeout=5.0)
            entry["status_code"] = response.status_code
            entry["delivered"] = response.status_code < 400
            if not entry["delivered"]:
                entry["error"] = f"HTTP {response.status_code}"
        except Exception as exc:  # timeout/DNS/etc — log, never fail request
            entry["error"] = type(exc).__name__
    with store.lock:
        store.outbound_log.append(entry)
        store.outbound_log = store.outbound_log[-500:]
    if store.webhook is not None:
        try:
            store.webhook.call("append_webhook_log", entry=entry)
        except Exception:
            pass  # older Code.gs without the action must not break emission
    return entry


def scan_overdue_events(store: Store, settings: Settings,
                        today: date | None = None) -> list[dict[str, Any]]:
    """Emit task.overdue once per (task, due_date) — deduped in store."""
    today = today or _today()
    emitted = []
    for task in list(store.tasks.values()):
        if not is_overdue(task, today):
            continue
        marker = f"{task.get('id', '')}|{task.get('due_date', '')}"
        with store.lock:
            if marker in store.outbound_overdue_notified:
                continue
            store.outbound_overdue_notified.add(marker)
        emitted.append(emit_outbound(store, settings, "task.overdue", task))
    return emitted


# ------------------------------------------------------------- attachments

_DRIVE_HOSTS = {"drive.google.com", "docs.google.com"}


def validate_attachment_url(url: str) -> dict[str, Any] | None:
    """HTTPS-only attachment link; Drive/Docs links labelled as such."""
    url = str(url or "").strip()
    if len(url) > 2000:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    host = parsed.netloc.lower().split(":")[0]
    kind = "Google Drive" if host in _DRIVE_HOSTS else "رابط"
    return {"url": url, "kind": kind, "host": host}


# ------------------------------------------------------------ email ingest

_FORWARD_MARKERS = re.compile(
    r"^(-{2,}.*(original message|forwarded message|رسالة أصلية|رسالة معاد).*"
    r"|begin forwarded message.*|_{10,}.*)$", re.IGNORECASE | re.MULTILINE)
_HEADER_RE = re.compile(
    r"^(from|sender|من|المرسل|subject|الموضوع|date|sent|التاريخ|إلى|to|cc)"
    r"\s*[:：]\s*(.+)$", re.IGNORECASE)


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return _html.unescape(text)


def _clean_email_body(body: str) -> str:
    lines = []
    for line in body.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if stripped == "--" or stripped.startswith("-- "):
            break  # signature delimiter
        if stripped.startswith(">"):
            stripped = stripped.lstrip("> ").strip()
            if not stripped:
                continue
        lines.append(stripped)
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_eml(raw: bytes) -> dict[str, Any]:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    subject = str(msg.get("Subject", "") or "").strip()
    sender = str(msg.get("From", "") or "").strip()
    date_header = str(msg.get("Date", "") or "").strip()
    parsed_date = ""
    try:
        dt = email.utils.parsedate_to_datetime(date_header)
        if dt:
            parsed_date = dt.date().isoformat()
    except (TypeError, ValueError):
        parsed_date = ""
    body = ""
    if msg.is_multipart():
        plain, rich = "", ""
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            try:
                content = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True) or b""
                content = payload.decode("utf-8", "replace")
            if ctype == "text/plain" and not plain:
                plain = str(content)
            elif ctype == "text/html" and not rich:
                rich = str(content)
        body = plain or _strip_html(rich)
    else:
        try:
            content = msg.get_content()
        except Exception:
            payload = msg.get_payload(decode=True) or b""
            content = payload.decode("utf-8", "replace")
        body = _strip_html(str(content)) \
            if msg.get_content_type() == "text/html" else str(content)
    name, addr = email.utils.parseaddr(sender)
    return {"subject": subject, "from": sender, "from_name": name.strip(),
            "from_email": normalize_email(addr), "date": parsed_date,
            "body": _clean_email_body(body)}


def parse_pasted_email(text: str) -> dict[str, Any]:
    """Heuristics for a pasted / forwarded email (Arabic or English)."""
    subject = sender = date_text = ""
    body_lines: list[str] = []
    header_zone = True
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if _FORWARD_MARKERS.match(stripped):
            header_zone = True
            continue
        m = _HEADER_RE.match(stripped)
        if m and header_zone:
            key, value = m.group(1).lower(), m.group(2).strip()
            if key in ("subject", "الموضوع") and not subject:
                subject = re.sub(r"^(re|fw|fwd|رد|إعادة توجيه)\s*:\s*", "",
                                 value, flags=re.IGNORECASE)
            elif key in ("from", "sender", "من", "المرسل") and not sender:
                sender = value
            elif key in ("date", "sent", "التاريخ") and not date_text:
                date_text = value
            continue
        if stripped:
            header_zone = False
        body_lines.append(line)
    parsed_date = ""
    iso = re.search(r"\d{4}-\d{2}-\d{2}", date_text)
    if iso:
        parsed_date = iso.group(0)
    else:
        try:
            dt = email.utils.parsedate_to_datetime(date_text)
            if dt:
                parsed_date = dt.date().isoformat()
        except (TypeError, ValueError):
            parsed_date = ""
    name, addr = email.utils.parseaddr(sender)
    return {"subject": subject, "from": sender,
            "from_name": (name or sender).strip(),
            "from_email": normalize_email(addr), "date": parsed_date,
            "body": _clean_email_body("\n".join(body_lines))}


# -------------------------------------------------------- transcript ingest

_SPEAKER_LINE_RE = re.compile(r"^([^:：\d][^:：]{1,60})[:：]\s*(.+)$")


def _segments_to_transcript(segments: list[tuple[str, str]]) -> dict[str, Any]:
    speakers: list[str] = []
    lines = []
    for speaker, text in segments:
        speaker = str(speaker or "متحدث").strip() or "متحدث"
        text = str(text or "").strip()
        if not text:
            continue
        if speaker not in speakers:
            speakers.append(speaker)
        lines.append(f"{speaker}: {text}")
    return {"transcript": "\n".join(lines), "speakers": speakers}


def normalize_transcript(content: Any) -> dict[str, Any]:
    """Auto-detect Fireflies JSON / Avoma JSON / plain 'Speaker: text'."""
    data: Any = content
    if isinstance(content, str):
        stripped = content.strip()
        if stripped[:1] in "{[":
            try:
                data = json.loads(stripped)
            except ValueError:
                data = content
    if isinstance(data, dict):
        # Fireflies: {"sentences": [{speaker_name, text, start_time}], ...}
        sentences = data.get("sentences")
        if isinstance(sentences, list) and sentences:
            result = _segments_to_transcript([
                (s.get("speaker_name") or s.get("speaker") or "",
                 s.get("text") or s.get("raw_text") or "")
                for s in sentences if isinstance(s, dict)])
            return {**result, "format": "fireflies",
                    "title": str(data.get("title") or "")}
        # Avoma variants: transcript/utterances/segments lists of
        # {speaker: {name}|str, text|transcript|content}.
        for key in ("transcript", "utterances", "segments", "turns"):
            items = data.get(key)
            if isinstance(items, list) and items and \
                    isinstance(items[0], dict):
                segments = []
                for item in items:
                    speaker = item.get("speaker") or item.get("speaker_name") \
                        or item.get("name") or ""
                    if isinstance(speaker, dict):
                        speaker = speaker.get("name") or ""
                    segments.append((str(speaker),
                                     item.get("text") or item.get("transcript")
                                     or item.get("content") or ""))
                result = _segments_to_transcript(segments)
                if result["transcript"]:
                    return {**result, "format": "avoma",
                            "title": str(data.get("title")
                                         or data.get("meeting_title") or "")}
        if isinstance(data.get("transcript"), str):
            data = data["transcript"]
        elif isinstance(data.get("text"), str):
            data = data["text"]
    if isinstance(data, list) and data and isinstance(data[0], dict):
        segments = []
        for item in data:
            speaker = item.get("speaker_name") or item.get("speaker") or ""
            if isinstance(speaker, dict):
                speaker = speaker.get("name") or ""
            segments.append((str(speaker), item.get("text") or ""))
        result = _segments_to_transcript(segments)
        if result["transcript"]:
            return {**result, "format": "json", "title": ""}
    text = str(data or "").strip()
    segments, current = [], None
    for line in text.splitlines():
        m = _SPEAKER_LINE_RE.match(line.strip())
        if m and not re.search(r"\d{1,2}:\d{2}", m.group(1)):
            current = [m.group(1).strip(), m.group(2).strip()]
            segments.append(current)
        elif line.strip() and current is not None:
            current[1] += " " + line.strip()
        elif line.strip():
            segments.append(["", line.strip()])
            current = segments[-1]
    if segments and any(s[0] for s in segments):
        result = _segments_to_transcript(
            [(s[0] or "متحدث", s[1]) for s in segments])
        return {**result, "format": "plain", "title": ""}
    return {"transcript": text, "speakers": [], "format": "plain", "title": ""}


# ------------------------------------------------------------- task depth


def next_recurrence_date(due: date, recurrence: str) -> date:
    if recurrence == "يومي":
        return due + timedelta(days=1)
    if recurrence == "أسبوعي":
        return due + timedelta(days=7)
    if recurrence == "شهري":
        year = due.year + (1 if due.month == 12 else 0)
        month = 1 if due.month == 12 else due.month + 1
        day = min(due.day, _calendar.monthrange(year, month)[1])
        return date(year, month, day)
    return due


def open_blockers(store: Store, task: dict[str, Any]) -> list[dict[str, Any]]:
    blockers = []
    for blocker_id in _as_id_list(task.get("blocked_by")):
        blocker = store.tasks.get(blocker_id)
        if blocker is not None and normalize_status(
                blocker.get("status")) not in ("منجزة", "ملغاة"):
            blockers.append(blocker)
    return blockers


def blocked_error_message(blockers: list[dict[str, Any]]) -> str:
    names = "، ".join(f"{b.get('title', '')} ({b.get('id', '')})"
                       for b in blockers)
    return (f"لا يمكن إنجاز هذه المهمة قبل إغلاق المهام الحاجبة: {names}.")


def has_dependency_cycle(store: Store, task_id: str,
                         blocked_by: list[str]) -> bool:
    seen, stack = set(), list(blocked_by)
    while stack:
        current = stack.pop()
        if current == task_id:
            return True
        if current in seen:
            continue
        seen.add(current)
        blocker = store.tasks.get(current)
        if blocker is not None:
            stack.extend(_as_id_list(blocker.get("blocked_by")))
    return False


def spawn_next_occurrence(store: Store, settings: Settings,
                          task: dict[str, Any]) -> dict[str, Any] | None:
    """On completing a recurring task, create its next occurrence."""
    recurrence = normalize_recurrence(task.get("recurrence"))
    if not recurrence:
        return None
    due = parse_date(task.get("due_date")) or _today()
    next_due = next_recurrence_date(due, recurrence)
    if next_due <= _today() and recurrence != "يومي":
        # Long-overdue recurring task: schedule from today, not the past.
        next_due = next_recurrence_date(_today(), recurrence)
    with store.lock:
        clone = {
            "id": store.next_task_id(),
            "meeting_id": task.get("meeting_id", ""),
            "title": task.get("title", ""), "owner": task.get("owner", ""),
            "due_date": next_due.isoformat(),
            "priority": normalize_priority(task.get("priority")),
            "status": "جديدة", "environment": task.get("environment", ""),
            "description": task.get("description", ""),
            "calendar_event_id": "", "created_at": _today().isoformat(),
            "updated_at": _today().isoformat(), "completed_at": "",
            "recurrence": recurrence,
            "blocked_by": _as_id_list(task.get("blocked_by")),
            "parent_task_id": task.get("parent_task_id", ""),
            "focus_block": None, "source": task.get("source", ""),
            "attachments": _as_json_list(task.get("attachments")),
            "comments": [], "activity": [], "next_occurrence_id": "",
        }
        store.tasks[clone["id"]] = clone
        task["next_occurrence_id"] = clone["id"]
    store.log_activity(clone, "إنشاء تكرار", "",
                       f"تكرار {recurrence} من {task.get('id', '')}")
    store.push_tasks([clone])
    emit_outbound(store, settings, "task.created", clone,
                  {"recurrence_of": task.get("id", "")})
    return clone


# ------------------------------------------------------------------ polish

_TONES = ("رسمي", "ودي", "مختصر", "حازم")
_FILLERS = ("يعني ", "بصراحة ", "في الحقيقة ", "طبعًا ", "أكيد ", "جدًا جدًا ")


def polish_fallback(text: str, tone: str) -> dict[str, Any]:
    changes: list[str] = []
    polished = re.sub(r"[ \t]+", " ", text.strip())
    polished = re.sub(r"\s+([،.؟!:؛])", r"\1", polished)
    polished = re.sub(r"([،.؟!])(\S)", r"\1 \2", polished)
    polished = re.sub(r"\n{3,}", "\n\n", polished)
    if polished != text.strip():
        changes.append("ضبط المسافات وعلامات الترقيم.")
    if tone == "مختصر":
        before = polished
        for filler in _FILLERS:
            polished = polished.replace(filler, "")
        polished = re.sub(r"^(السلام عليكم ورحمة الله وبركاته|تحية طيبة وبعد|"
                          r"مرحبًا بالجميع|أهلًا وسهلًا)[،,]?\s*", "", polished)
        polished = re.sub(r"\s*(مع خالص الشكر والتقدير|شكرًا لكم|"
                          r"وتفضلوا بقبول فائق الاحترام)[.،]?\s*$", "", polished)
        if polished != before:
            changes.append("حذف الحشو والمقدمات/الخواتم الزائدة للاختصار.")
    greetings = {"رسمي": "تحية طيبة وبعد،", "ودي": "مرحبًا،",
                 "حازم": "تحية طيبة،"}
    closings = {"رسمي": "وتفضلوا بقبول فائق الاحترام والتقدير.",
                "ودي": "شكرًا لتعاونكم، وأتطلع لردكم.",
                "حازم": "يرجى الالتزام بالموعد المحدد وتأكيد الاستلام."}
    if tone in greetings and not re.match(
            r"^(تحية|مرحبًا|السلام|أهلًا|صباح|مساء)", polished):
        polished = greetings[tone] + "\n\n" + polished
        changes.append(f"إضافة تحية افتتاحية بنبرة {tone}.")
    if tone in closings and closings[tone][:12] not in polished:
        polished = polished.rstrip() + "\n\n" + closings[tone]
        changes.append(f"إضافة خاتمة بنبرة {tone}.")
    if tone == "حازم":
        changes.append("نبرة حازمة: صياغة مباشرة مع طلب تأكيد الاستلام.")
    if not changes:
        changes.append("النص سليم؛ لم تُجرَ تعديلات جوهرية.")
    return {"polished": polished, "changes": changes, "ai_used": False,
            "tone": tone}


def polish_text(settings: Settings, text: str, tone: str) -> dict[str, Any]:
    tone = tone if tone in _TONES else "رسمي"
    ai = gemini_text(settings,
                     "أعد صياغة النص التالي بالعربية الفصحى بنبرة "
                     f"«{tone}» مع الحفاظ الكامل على المعنى والحقائق "
                     "والأسماء والتواريخ. أعد النص المصقول فقط دون شرح:\n\n"
                     + text)
    if ai:
        return {"polished": ai, "ai_used": True, "tone": tone,
                "changes": [f"صياغة بالذكاء الاصطناعي بنبرة {tone} مع "
                            "الحفاظ على المعنى والحقائق."]}
    return polish_fallback(text, tone)


# ------------------------------------------------------------------ notion

NOTION_COLUMNS = ["الاسم", "الحالة", "المسؤول", "الموعد النهائي", "الأولوية",
                  "البيئة", "الوصف", "المصدر", "المعرف"]


def notion_rows(store: Store) -> list[dict[str, Any]]:
    rows = []
    for task in sorted(store.tasks.values(),
                       key=lambda t: (str(t.get("due_date") or "9999"),
                                      str(t.get("id", "")))):
        pub = public_task(task)
        rows.append({
            "الاسم": pub["title"], "الحالة": pub["effective_status"],
            "المسؤول": pub["owner"], "الموعد النهائي": pub["due_date"],
            "الأولوية": pub["priority"], "البيئة": pub["environment"],
            "الوصف": pub["description"], "المصدر": pub["source"],
            "المعرف": pub["id"],
        })
    return rows


def notion_csv(store: Store) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=NOTION_COLUMNS)
    writer.writeheader()
    writer.writerows(notion_rows(store))
    return "﻿" + buffer.getvalue()  # BOM so Excel/Notion read Arabic


def notion_push(store: Store, settings: Settings,
                limit: int = 100) -> dict[str, Any]:
    """Push tasks as Notion pages. Test-mode (log only) when env unset.
    Assumes a database with title property «الاسم» (or Name fallback is
    Notion-side); other properties sent only when non-empty. The token is
    used in the Authorization header only — never returned or logged."""
    rows = notion_rows(store)[:max(1, min(limit, 200))]
    if not settings.notion_configured:
        entry = {"time": _now_iso(), "event": "notion.push", "task_id": "",
                 "test_mode": True, "delivered": False, "status_code": None,
                 "error": "", "count": len(rows)}
        with store.lock:
            store.outbound_log.append(entry)
            store.outbound_log = store.outbound_log[-500:]
        return {"pushed": 0, "test_mode": True, "considered": len(rows),
                "message_ar": "وضع الاختبار: NOTION_TOKEN و"
                              "NOTION_DATABASE_ID غير مهيأين؛ سُجلت العملية "
                              "دون إرسال. صدّر CSV/JSON للاستيراد اليدوي."}
    pushed, failed = 0, 0
    headers = {"Authorization": f"Bearer {settings.NOTION_TOKEN.strip()}",
               "Notion-Version": "2022-06-28",
               "Content-Type": "application/json"}
    for row in rows:
        properties: dict[str, Any] = {
            "الاسم": {"title": [{"text": {"content": row["الاسم"][:200]}}]},
            "الحالة": {"select": {"name": row["الحالة"]}},
            "الأولوية": {"select": {"name": row["الأولوية"]}},
        }
        if row["الموعد النهائي"]:
            properties["الموعد النهائي"] = {
                "date": {"start": row["الموعد النهائي"]}}
        for key in ("المسؤول", "البيئة", "الوصف", "المصدر", "المعرف"):
            if row[key]:
                properties[key] = {"rich_text": [
                    {"text": {"content": str(row[key])[:500]}}]}
        try:
            response = httpx.post(
                "https://api.notion.com/v1/pages", headers=headers,
                json={"parent": {"database_id":
                                 settings.NOTION_DATABASE_ID.strip()},
                      "properties": properties}, timeout=10.0)
            if response.status_code < 400:
                pushed += 1
            else:
                failed += 1
        except Exception:
            failed += 1
    entry = {"time": _now_iso(), "event": "notion.push", "task_id": "",
             "test_mode": False, "delivered": pushed > 0,
             "status_code": None, "error": "" if not failed else
             f"failed={failed}", "count": pushed}
    with store.lock:
        store.outbound_log.append(entry)
        store.outbound_log = store.outbound_log[-500:]
    return {"pushed": pushed, "failed": failed, "test_mode": False,
            "considered": len(rows),
            "message_ar": f"دُفعت {pushed} مهمة إلى Notion"
                          + (f" وفشلت {failed}." if failed else ".")}


# ------------------------------------------------------- deck / slides

def _deck_data(store: Store, weekly: dict[str, Any]) -> list[dict[str, Any]]:
    kpis = weekly["kpis"]
    slides: list[dict[str, Any]] = [
        {"title": "مُنجِز — التقرير الأسبوعي التنفيذي",
         "subtitle": weekly["week_label"],
         "bullets": ["نظام إدارة الالتزامات والقرارات"]},
        {"title": "المؤشرات الرئيسية", "bullets": [
            f"إجمالي المهام: {kpis['total']}",
            f"منجزة: {kpis['done']} (نسبة الإنجاز {kpis['completion_rate']}%)",
            f"قيد التنفيذ: {kpis['in_progress']}",
            f"متأخرة: {kpis['overdue']} — مستحقة اليوم: {kpis['today']}"]},
        {"title": "أبرز النقاط", "bullets": list(weekly["highlights_ar"])},
    ]
    if weekly["overdue"]:
        slides.append({"title": "مهام متأخرة تحتاج تصعيدًا", "bullets": [
            f"{t['title']} — {t['owner'] or 'بلا مسؤول'} "
            f"(الموعد {t['due_date']})" for t in weekly["overdue"][:8]]})
    if weekly["by_environment"]:
        slides.append({"title": "حسب البيئة", "bullets": [
            f"{r['environment']}: {r['done']}/{r['total']} منجزة، "
            f"{r['overdue']} متأخرة" for r in weekly["by_environment"]]})
    if weekly["by_person"]:
        slides.append({"title": "حسب المسؤول", "bullets": [
            f"{r['name']}: {r['done']}/{r['total']} منجزة، "
            f"{r['overdue']} متأخرة" for r in weekly["by_person"][:10]]})
    if weekly["decisions_recent"]:
        slides.append({"title": "قرارات حديثة", "bullets": [
            str(d.get("text", "")) for d in weekly["decisions_recent"][:8]]})
    slides.append({"title": "الخطوة التالية", "bullets": [
        "إغلاق المهام المتأخرة أو إعادة جدولتها بمواعيد واقعية.",
        "تأكيد مسؤول وموعد لكل مهمة بلا مالك.",
        "مراجعة كتل التركيز المقترحة في مُنجِز وتثبيتها."]})
    return slides


def deck_markdown(store: Store, weekly: dict[str, Any]) -> str:
    """Gamma-ready markdown: one slide per --- block, # title, bullets."""
    parts = []
    for slide in _deck_data(store, weekly):
        lines = [f"# {slide['title']}"]
        if slide.get("subtitle"):
            lines.append(f"## {slide['subtitle']}")
        lines += [f"- {b}" for b in slide["bullets"]]
        parts.append("\n".join(lines))
    return "\n\n---\n\n".join(parts) + "\n"


def slides_html(store: Store, weekly: dict[str, Any]) -> str:
    c = BRAND_COLORS
    sections = []
    for slide in _deck_data(store, weekly):
        subtitle = (f"<p class='sub'>{_html.escape(slide['subtitle'])}</p>"
                    if slide.get("subtitle") else "")
        bullets = "".join(f"<li>{_html.escape(str(b))}</li>"
                          for b in slide["bullets"])
        sections.append(
            f"<section class='slide'><h1>{_html.escape(slide['title'])}</h1>"
            f"{subtitle}<ul>{bullets}</ul>"
            "<footer>مُنجِز — نظام إدارة الالتزامات والقرارات</footer>"
            "</section>")
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>مُنجِز — التقرير الأسبوعي</title>
<style>
body{{font-family:'IBM Plex Sans Arabic',Tahoma,Arial,sans-serif;
background:{c['cloud']};color:{c['ink']};margin:0}}
.slide{{background:#fff;margin:24px auto;max-width:960px;min-height:520px;
padding:48px 56px;border-top:10px solid {c['deep_teal']};
border-bottom:6px solid {c['gold']};border-radius:14px;
box-shadow:0 8px 30px rgba(11,59,57,.12);position:relative}}
h1{{color:{c['deep_teal']};font-size:40px;margin:0 0 18px}}
.sub{{color:{c['teal']};font-size:22px}}
li{{font-size:24px;line-height:1.9}}
footer{{position:absolute;bottom:20px;inset-inline-start:56px;
color:{c['teal']};font-size:15px}}
@media print{{body{{background:#fff}}.slide{{box-shadow:none;margin:0;
max-width:none;page-break-after:always;min-height:92vh}}}}
@page{{size:A4 landscape;margin:10mm}}
</style></head><body>{''.join(sections)}</body></html>"""


def _pptx_slide_xml(title: str, bullets: list[str]) -> str:
    def textbox(shape_id: int, x: int, y: int, cx: int, cy: int,
                paragraphs: list[str], size: int, bold: bool,
                color: str) -> str:
        paras = "".join(
            f'<a:p><a:pPr rtl="1" algn="r"/><a:r>'
            f'<a:rPr lang="ar-SA" sz="{size}" b="{1 if bold else 0}">'
            f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
            f'<a:latin typeface="Tahoma"/><a:cs typeface="Tahoma"/></a:rPr>'
            f'<a:t>{_xml_escape(p)}</a:t></a:r></a:p>' for p in paragraphs)
        return (f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" '
                f'name="TextBox {shape_id}"/><p:cNvSpPr txBox="1"/>'
                f'<p:nvPr/></p:nvSpPr><p:spPr><a:xfrm>'
                f'<a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/>'
                f'</a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
                f'</p:spPr><p:txBody><a:bodyPr wrap="square"/>'
                f'<a:lstStyle/>{paras}</p:txBody></p:sp>')
    shapes = textbox(2, 457200, 365760, 11277600, 914400, [title], 3200,
                     True, "0B3B39")
    shapes += textbox(3, 457200, 1463040, 11277600, 4572000,
                      [f"• {b}" for b in bullets] or [""], 2000, False,
                      "10201F")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/'
            '2006/main" xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/'
            '2006/main"><p:cSld><p:bg><p:bgPr><a:solidFill>'
            '<a:srgbClr val="F4F8F7"/></a:solidFill><a:effectLst/>'
            f'</p:bgPr></p:bg><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" '
            'name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
            f'{shapes}</p:spTree></p:cSld><p:clrMapOvr>'
            '<a:masterClrMapping/></p:clrMapOvr></p:sld>')


def deck_pptx(store: Store, weekly: dict[str, Any]) -> bytes:
    """Minimal valid PPTX via stdlib zip (python-pptx not required)."""
    slides = _deck_data(store, weekly)
    ns_p = "http://schemas.openxmlformats.org/presentationml/2006/main"
    ns_r = ("http://schemas.openxmlformats.org/officeDocument/2006/"
            "relationships")
    rel_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    slide_ids = "".join(
        f'<p:sldId id="{256 + i}" r:id="rId{i + 2}"/>'
        for i in range(len(slides)))
    presentation = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<p:presentation xmlns:a="http://schemas.openxmlformats.org/'
        f'drawingml/2006/main" xmlns:r="{ns_r}" xmlns:p="{ns_p}">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/>'
        f'</p:sldMasterIdLst><p:sldIdLst>{slide_ids}</p:sldIdLst>'
        '<p:sldSz cx="12192000" cy="6858000" type="screen16x9"/>'
        '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>')
    pres_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                 f'<Relationships xmlns="http://schemas.openxmlformats.org/'
                 'package/2006/relationships">'
                 f'<Relationship Id="rId1" Type="{rel_type}/slideMaster" '
                 'Target="slideMasters/slideMaster1.xml"/>'
                 + "".join(
                     f'<Relationship Id="rId{i + 2}" Type="{rel_type}/slide" '
                     f'Target="slides/slide{i + 1}.xml"/>'
                     for i in range(len(slides)))
                 + f'<Relationship Id="rId{len(slides) + 2}" '
                   f'Type="{rel_type}/theme" Target="theme/theme1.xml"/>'
                   '</Relationships>')
    master = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/'
        f'drawingml/2006/main" xmlns:r="{ns_r}" xmlns:p="{ns_p}">'
        '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/>'
        '<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:spTree>'
        '</p:cSld><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" '
        'accent1="accent1" accent2="accent2" accent3="accent3" '
        'accent4="accent4" accent5="accent5" accent6="accent6" '
        'hlink="hlink" folHlink="folHlink"/>'
        '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/>'
        '</p:sldLayoutIdLst><p:txStyles><p:titleStyle/><p:bodyStyle/>'
        '<p:otherStyle/></p:txStyles></p:sldMaster>')
    master_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        '2006/relationships">'
        f'<Relationship Id="rId1" Type="{rel_type}/slideLayout" '
        'Target="../slideLayouts/slideLayout1.xml"/>'
        f'<Relationship Id="rId2" Type="{rel_type}/theme" '
        'Target="../theme/theme1.xml"/></Relationships>')
    layout = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/'
        f'drawingml/2006/main" xmlns:r="{ns_r}" xmlns:p="{ns_p}" '
        'type="blank"><p:cSld name="Blank"><p:spTree><p:nvGrpSpPr>'
        '<p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr/></p:spTree></p:cSld><p:clrMapOvr>'
        '<a:masterClrMapping/></p:clrMapOvr></p:sldLayout>')
    layout_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        '2006/relationships">'
        f'<Relationship Id="rId1" Type="{rel_type}/slideMaster" '
        'Target="../slideMasters/slideMaster1.xml"/></Relationships>')
    slide_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        '2006/relationships">'
        f'<Relationship Id="rId1" Type="{rel_type}/slideLayout" '
        'Target="../slideLayouts/slideLayout1.xml"/></Relationships>')
    theme = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/'
        '2006/main" name="Munjiz"><a:themeElements><a:clrScheme '
        'name="Munjiz"><a:dk1><a:srgbClr val="10201F"/></a:dk1>'
        '<a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
        '<a:dk2><a:srgbClr val="0B3B39"/></a:dk2>'
        '<a:lt2><a:srgbClr val="F4F8F7"/></a:lt2>'
        '<a:accent1><a:srgbClr val="14919B"/></a:accent1>'
        '<a:accent2><a:srgbClr val="E9B44C"/></a:accent2>'
        '<a:accent3><a:srgbClr val="0B3B39"/></a:accent3>'
        '<a:accent4><a:srgbClr val="14919B"/></a:accent4>'
        '<a:accent5><a:srgbClr val="E9B44C"/></a:accent5>'
        '<a:accent6><a:srgbClr val="10201F"/></a:accent6>'
        '<a:hlink><a:srgbClr val="14919B"/></a:hlink>'
        '<a:folHlink><a:srgbClr val="0B3B39"/></a:folHlink></a:clrScheme>'
        '<a:fontScheme name="Munjiz"><a:majorFont>'
        '<a:latin typeface="Tahoma"/><a:cs typeface="Tahoma"/></a:majorFont>'
        '<a:minorFont><a:latin typeface="Tahoma"/>'
        '<a:cs typeface="Tahoma"/></a:minorFont></a:fontScheme>'
        '<a:fmtScheme name="Munjiz"><a:fillStyleLst>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '</a:fillStyleLst><a:lnStyleLst>'
        '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/>'
        '</a:solidFill></a:ln><a:ln w="9525"><a:solidFill>'
        '<a:schemeClr val="phClr"/></a:solidFill></a:ln>'
        '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/>'
        '</a:solidFill></a:ln></a:lnStyleLst><a:effectStyleLst>'
        '<a:effectStyle><a:effectLst/></a:effectStyle>'
        '<a:effectStyle><a:effectLst/></a:effectStyle>'
        '<a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
        '<a:bgFillStyleLst>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
        '</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>')
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
        'content-types">'
        '<Default Extension="rels" ContentType="application/vnd.'
        'openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/ppt/presentation.xml" ContentType='
        '"application/vnd.openxmlformats-officedocument.presentationml.'
        'presentation.main+xml"/>'
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.'
        'presentationml.slideMaster+xml"/>'
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.'
        'presentationml.slideLayout+xml"/>'
        '<Override PartName="/ppt/theme/theme1.xml" ContentType='
        '"application/vnd.openxmlformats-officedocument.theme+xml"/>'
        + "".join(
            f'<Override PartName="/ppt/slides/slide{i + 1}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'presentationml.slide+xml"/>'
            for i in range(len(slides))) + '</Types>')
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        '2006/relationships">'
        f'<Relationship Id="rId1" Type="{rel_type}/officeDocument" '
        'Target="ppt/presentation.xml"/></Relationships>')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("ppt/presentation.xml", presentation)
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels)
        zf.writestr("ppt/slideMasters/slideMaster1.xml", master)
        zf.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels",
                    master_rels)
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", layout)
        zf.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels",
                    layout_rels)
        zf.writestr("ppt/theme/theme1.xml", theme)
        for i, slide in enumerate(slides):
            bullets = ([slide["subtitle"]] if slide.get("subtitle") else []) \
                + [str(b) for b in slide["bullets"]]
            zf.writestr(f"ppt/slides/slide{i + 1}.xml",
                        _pptx_slide_xml(slide["title"], bullets))
            zf.writestr(f"ppt/slides/_rels/slide{i + 1}.xml.rels", slide_rels)
    return buffer.getvalue()


# -------------------------------------------------------- advanced reports

def _group_stats(tasks: list[dict[str, Any]], key: str,
                 label: str, today: date) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for task in tasks:
        groups[str(task.get(key) or "").strip() or "غير محدد"].append(task)
    rows = []
    for name, items in groups.items():
        done = [t for t in items if normalize_status(t.get("status")) == "منجزة"]
        overdue = [t for t in items if is_overdue(t, today)]
        cycles = []
        for t in done:
            created, completed = parse_date(t.get("created_at")), \
                parse_date(t.get("completed_at"))
            if created and completed and completed >= created:
                cycles.append((completed - created).days)
        rows.append({
            label: name, "total": len(items), "done": len(done),
            "open": len(items) - len(done), "overdue": len(overdue),
            "completion_rate": round(100 * len(done) / len(items), 1)
            if items else 0.0,
            "avg_cycle_days": round(sum(cycles) / len(cycles), 1)
            if cycles else None,
            "by_priority": dict(Counter(
                normalize_priority(t.get("priority")) for t in items)),
        })
    return sorted(rows, key=lambda r: (-r["overdue"], -r["total"]))


def advanced_report(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or _today()
    tasks = [t for t in store.tasks.values()
             if normalize_status(t.get("status")) != "ملغاة"]
    months: dict[str, dict[str, int]] = defaultdict(
        lambda: {"created": 0, "completed": 0, "due": 0})
    for task in tasks:
        for field, bucket in (("created_at", "created"),
                              ("completed_at", "completed"),
                              ("due_date", "due")):
            parsed = parse_date(task.get(field))
            if parsed:
                months[parsed.strftime("%Y-%m")][bucket] += 1
    month_rows = [{"month": m, **months[m]} for m in sorted(months)]
    current_key = today.strftime("%Y-%m")
    prev = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    cur, old = months.get(current_key, {}), months.get(prev, {})

    def delta(key: str) -> dict[str, Any]:
        now_v, prev_v = cur.get(key, 0), old.get(key, 0)
        change = None if not prev_v else round(
            100 * (now_v - prev_v) / prev_v, 1)
        return {"current": now_v, "previous": prev_v, "change_pct": change}

    return {
        "generated_at": _now_iso(),
        "totals": {"tasks": len(tasks),
                   "meetings": len(store.meetings),
                   "decisions": len(store.decisions),
                   "people": len(store.people),
                   "overdue": sum(1 for t in tasks if is_overdue(t, today)),
                   "done": sum(1 for t in tasks if normalize_status(
                       t.get("status")) == "منجزة")},
        "by_environment": _group_stats(tasks, "environment", "environment",
                                       today),
        "by_person": _group_stats(tasks, "owner", "name", today),
        "by_source": _group_stats(tasks, "source", "source", today),
        "by_month": month_rows,
        "month_comparison": {
            "current_month": current_key, "previous_month": prev,
            "created": delta("created"), "completed": delta("completed"),
            "due": delta("due")},
        "by_status": dict(Counter(
            public_task(t, today)["effective_status"] for t in tasks)),
    }


# ------------------------------------------------------------------- coach

def agenda_payload(settings: Settings, topic: str, attendees: list[str],
                   duration: int) -> dict[str, Any]:
    duration = max(15, min(duration or 60, 480))
    ai = gemini_text(settings,
                     f"اكتب جدول أعمال اجتماع عربيًا موجزًا لموضوع «{topic}» "
                     f"بحضور {('، '.join(attendees) or 'الفريق')} ومدة "
                     f"{duration} دقيقة. بنود مرقمة مع زمن لكل بند ومخرج "
                     "متوقع، دون مقدمات.")
    if ai:
        return {"topic": topic, "attendees": attendees,
                "duration_minutes": duration, "agenda_ar": ai,
                "ai_used": True}
    blocks = [("افتتاح وهدف الاجتماع", 0.1, "اتفاق على المخرج المطلوب"),
              (f"عرض الوضع الحالي: {topic}", 0.3, "صورة موحدة للحقائق"),
              ("مناقشة الخيارات والمخاطر", 0.3, "قرار أو بدائل واضحة"),
              ("القرارات والمهام والمسؤولون والمواعيد", 0.2,
               "مهام بمالك وموعد لكل مهمة"),
              ("إغلاق وموعد المتابعة", 0.1, "موعد مراجعة محدد")]
    items, elapsed = [], 0
    for title, share, outcome in blocks:
        minutes = max(5, round(duration * share))
        items.append({"title": title, "minutes": minutes,
                      "start_offset": elapsed, "expected_outcome_ar": outcome})
        elapsed += minutes
    agenda = "\n".join(
        f"{i + 1}. {item['title']} ({item['minutes']} دقيقة) — "
        f"المخرج: {item['expected_outcome_ar']}"
        for i, item in enumerate(items))
    return {"topic": topic, "attendees": attendees,
            "duration_minutes": duration, "items": items,
            "agenda_ar": agenda, "ai_used": False,
            "tips_ar": ["أرسل جدول الأعمال قبل الاجتماع بيوم.",
                        "اختم بتسمية مسؤول وموعد لكل مهمة.",
                        "وثّق القرارات في مُنجِز فور الانتهاء."]}


def effectiveness_payload(store: Store,
                          meeting: dict[str, Any]) -> dict[str, Any]:
    tasks = [t for t in store.tasks.values()
             if t.get("meeting_id") == meeting.get("id")]
    proposed = list(meeting.get("proposed_tasks") or [])
    decisions = list(meeting.get("decisions") or []) or [
        d.get("text", "") for d in store.decisions.values()
        if d.get("meeting_id") == meeting.get("id")]
    pool = tasks or proposed
    with_owner = sum(1 for t in pool if str(t.get("owner") or "").strip())
    with_date = sum(1 for t in pool if parse_date(t.get("due_date")))
    checks = {
        "has_summary": bool(str(meeting.get("summary") or "").strip()),
        "has_decisions": bool(decisions),
        "has_tasks": bool(pool),
        "owners_complete": bool(pool) and with_owner == len(pool),
        "dates_complete": bool(pool) and with_date == len(pool),
        "has_participants": bool(meeting.get("participants")),
        "approved": meeting.get("status") == "معتمد",
    }
    weights = {"has_summary": 15, "has_decisions": 20, "has_tasks": 20,
               "owners_complete": 15, "dates_complete": 15,
               "has_participants": 5, "approved": 10}
    score = sum(weights[k] for k, v in checks.items() if v)
    if pool and not checks["owners_complete"]:
        score += round(15 * with_owner / len(pool))  # partial credit
    if pool and not checks["dates_complete"]:
        score += round(15 * with_date / len(pool))
    level = "ممتاز" if score >= 85 else "جيد" if score >= 65 else \
        "يحتاج تحسينًا" if score >= 40 else "ضعيف"
    advice = []
    if not checks["has_decisions"]:
        advice.append("وثّق قرارًا واحدًا على الأقل بصياغة صريحة.")
    if not checks["has_tasks"]:
        advice.append("حوّل النقاش إلى مهام بمسؤولين ومواعيد.")
    if pool and with_owner < len(pool):
        advice.append(f"{len(pool) - with_owner} مهمة بلا مسؤول.")
    if pool and with_date < len(pool):
        advice.append(f"{len(pool) - with_date} مهمة بلا موعد نهائي.")
    if not checks["approved"]:
        advice.append("اعتمد المحضر في مُنجِز لتفعيل المتابعة والتذكيرات.")
    return {"meeting_id": meeting.get("id", ""), "score": min(score, 100),
            "level_ar": level, "checks": checks,
            "counts": {"decisions": len(decisions), "tasks": len(pool),
                       "tasks_with_owner": with_owner,
                       "tasks_with_date": with_date},
            "advice_ar": advice or ["اجتماع مكتمل التوثيق؛ واصل المتابعة."]}


def follow_up_email(store: Store, meeting: dict[str, Any],
                    tone: str = "رسمي") -> dict[str, Any]:
    pub = public_meeting(meeting)
    tasks = [public_task(t) for t in store.tasks.values()
             if t.get("meeting_id") == meeting.get("id")]
    if not tasks:
        tasks = [{**t, "id": "—"} for t in pub["proposed_tasks"]]
    lines = [f"تحية طيبة،", "",
             f"شكرًا لحضوركم اجتماع «{pub['title']}» بتاريخ {pub['date']}."]
    if pub["summary"]:
        lines += ["", "الملخص:", pub["summary"]]
    if pub["decisions"]:
        lines += ["", "القرارات:"] + [f"- {d}" for d in pub["decisions"]]
    if tasks:
        lines += ["", "المهام والمسؤولون والمواعيد:"] + [
            f"- {t.get('title', '')} — {t.get('owner') or 'يُحدد لاحقًا'}"
            f" — {t.get('due_date') or 'بلا موعد'}" for t in tasks]
    if pub["risks"]:
        lines += ["", "مخاطر للمتابعة:"] + [f"- {r}" for r in pub["risks"]]
    lines += ["", "يرجى تأكيد الاستلام وتحديث حالة المهام في مُنجِز حتى "
                  "الإغلاق.", "", "مع الشكر،", "فريق مُنجِز"]
    body = "\n".join(lines)
    if tone in _TONES and tone != "رسمي":
        body = polish_fallback(body, tone)["polished"]
    return {"subject": f"محضر ومتابعة: {pub['title']} ({pub['date']})",
            "body": body, "tone": tone,
            "recipients_hint": list(pub["participants"]),
            "note_ar": "مسودة للمراجعة؛ لا يُرسل شيء تلقائيًا."}


# ------------------------------------------------------- invites/onboarding

ONBOARDING_ITEMS = [
    ("profile", "إكمال الملف الشخصي (الاسم والبيئة)"),
    ("first_meeting", "إنشاء أول اجتماع أو استيراد نص"),
    ("first_task", "إنشاء أول مهمة بمسؤول وموعد"),
    ("invite_team", "دعوة عضو من الفريق"),
    ("review_dashboard", "مراجعة لوحة المؤشرات والمهام المتأخرة"),
    ("connect_sheet", "ربط Google Sheets عبر Apps Script"),
]


def public_invite(invite: dict[str, Any]) -> dict[str, Any]:
    role = normalize_role(invite.get("role"))
    return {"id": invite.get("id", ""), "email": invite.get("email", ""),
            "role": role, "role_ar": role_label_ar(role),
            "environment": invite.get("environment", ""),
            "status": invite.get("status", "قيد الانتظار"),
            "created_at": invite.get("created_at", ""),
            "accepted_at": invite.get("accepted_at", "")}


def accept_invites_for(store: Store, email: str) -> dict[str, Any] | None:
    """Hook for login verify: pending invite matching the email is accepted
    and its role/environment seed the person record."""
    email = normalize_email(email)
    accepted = None
    with store.lock:
        for invite in store.invites.values():
            if invite.get("email") == email and \
                    invite.get("status") == "قيد الانتظار":
                invite["status"] = "مقبولة"
                invite["accepted_at"] = _today().isoformat()
                accepted = invite
    if accepted is not None:
        existing = store.find_person_by_email(email)
        store.add_person({
            "name": (existing or {}).get("name") or email.split("@")[0],
            "email": email, "role": accepted.get("role", "member"),
            "environment": accepted.get("environment", "")})
        if store.webhook is not None:
            try:
                store.webhook.call("upsert_invites",
                                   invites=[public_invite(accepted)])
            except Exception:
                pass
    return accepted


def onboarding_payload(store: Store, settings: Settings,
                       user: Principal) -> dict[str, Any]:
    email = normalize_email(user.email)
    manual = store.onboarding.get(email, {})
    person = store.find_person_by_email(email)
    auto = {
        "profile": bool(person and person.get("name")
                        and person.get("environment")) or bool(user.name),
        "first_meeting": bool(store.meetings),
        "first_task": bool(store.tasks),
        "invite_team": bool(store.invites) or len(store.people) > 1,
        "review_dashboard": False,
        "connect_sheet": store.webhook is not None,
    }
    items = [{"key": key, "label_ar": label,
              "done": bool(manual.get(key) or auto.get(key))}
             for key, label in ONBOARDING_ITEMS]
    done = sum(1 for i in items if i["done"])
    return {"email": email, "items": items, "done": done,
            "total": len(items),
            "completion_rate": round(100 * done / len(items), 1)}


# ------------------------------------------------------------------- routes

class EmailIngestIn(BaseModel):
    raw_text: str = Field(default="", max_length=500_000)
    eml_base64: str = Field(default="", max_length=14_000_000)
    environment: str = Field(default="", max_length=120)


class DraftTaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    owner: str = Field(default="", max_length=160)
    due_date: str = ""
    priority: str = "متوسطة"
    environment: str = Field(default="", max_length=120)
    recurrence: str = ""
    evidence_text: str = Field(default="", max_length=1000)
    sender: str = Field(default="", max_length=160)
    extracted_at: str = ""
    confidence: float | None = None
    is_suggestion: bool = False


class IngestApproveIn(BaseModel):
    draft_id: str = Field(default="", max_length=64)
    tasks: list[DraftTaskIn] = Field(default_factory=list, max_length=100)
    decisions: list[str] = Field(default_factory=list, max_length=50)
    environment: str = Field(default="", max_length=120)
    meeting_title: str = Field(default="", max_length=300)


class TranscriptIngestIn(BaseModel):
    content: Any = None
    text: str = Field(default="", max_length=500_000)
    environment: str = Field(default="", max_length=120)
    title: str = Field(default="", max_length=300)


class PolishIn(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    tone: str = "رسمي"


class AgendaIn(BaseModel):
    topic: str = Field(min_length=2, max_length=300)
    attendees: list[str] = Field(default_factory=list, max_length=100)
    duration: int = Field(default=60, ge=5, le=480)


class CommentIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class SubtaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    owner: str = Field(default="", max_length=160)
    due_date: str = ""
    priority: str = "متوسطة"


class AttachmentIn(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    label: str = Field(default="", max_length=200)


class InviteIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: str = "member"
    environment: str = Field(default="", max_length=120)


class CalendarImportIn(BaseModel):
    days: int = Field(default=14, ge=1, le=31)
    environment: str = Field(default="", max_length=120)


class ScheduleApplyIn(BaseModel):
    suggestions: list[dict[str, Any]] = Field(default_factory=list,
                                              max_length=100)


class FollowUpIn(BaseModel):
    tone: str = "رسمي"


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _create_draft_tasks(store: Store, settings: Settings,
                        drafts: list[dict[str, Any]], *, source: str,
                        meeting_id: str = "",
                        environment: str = "") -> list[dict[str, Any]]:
    """Approve drafts through dedup: duplicates merge sources, conflicts
    are recorded for human choice, empty deadline stays empty."""
    created = []
    for draft in drafts:
        title = str(draft.get("title") or "").strip()
        if not title:
            continue
        parsed_due = parse_date(draft.get("due_date"))
        task = {
            "id": "", "meeting_id": meeting_id,
            "title": title,
            "owner": str(draft.get("owner") or "").strip(),
            "due_date": parsed_due.isoformat() if parsed_due else "",
            "priority": normalize_priority(draft.get("priority")),
            "status": "جديدة",
            "environment": str(draft.get("environment") or "").strip()
            or environment,
            "description": str(draft.get("description") or ""),
            "calendar_event_id": "", "created_at": _today().isoformat(),
            "updated_at": _today().isoformat(), "completed_at": "",
            "recurrence": normalize_recurrence(draft.get("recurrence")),
            "blocked_by": _as_id_list(draft.get("blocked_by")),
            "parent_task_id": "", "focus_block": None, "source": source,
            "evidence_text": str(draft.get("evidence_text")
                                 or draft.get("snippet") or ""),
            "sender": str(draft.get("sender") or ""),
            "extracted_at": str(draft.get("extracted_at")
                                or _today().isoformat()),
            "confidence": draft.get("confidence"),
            "approval_status": "معتمد",
            "is_suggestion": bool(draft.get("is_suggestion")),
            "attachments": [], "comments": [], "activity": [],
            "next_occurrence_id": "",
        }
        result_task, outcome = merge_or_create(store, task)
        if outcome == "created":
            created.append(result_task)
    for task in created:
        store.log_activity(task, "إنشاء مهمة", "", f"المصدر: {source}")
    if created:
        store.push_tasks(created)
        for task in created:
            emit_outbound(store, settings, "task.created", task)
    return created


def register_wave2(app: FastAPI, *, settings: Settings, store: Store,
                   principal, writer, admin, audit, api_error, not_found,
                   weekly_payload) -> None:
    """Attach all wave-2 routes. Dependencies injected from main to keep
    the existing auth/audit/error contracts identical."""

    def task_or_404(task_id: str) -> dict[str, Any]:
        task = store.tasks.get(task_id)
        if task is None:
            raise not_found("المهمة")
        return task

    def meeting_or_404(meeting_id: str) -> dict[str, Any]:
        meeting = store.meetings.get(meeting_id)
        if meeting is None:
            raise not_found("الاجتماع")
        return meeting

    def draft_extraction(text: str, *, source: str, environment: str,
                         participants: list[str],
                         base_date: date | None = None) -> dict[str, Any]:
        result = analyze_transcript(
            settings, text, meeting_date=base_date or _today(),
            participants=participants, environment=environment,
            source=source)
        annotate_drafts(result["tasks"], list(store.tasks.values()))
        draft_id = "DRF-" + secrets.token_hex(4).upper()
        drafts = [{**t, "source": source} for t in result["tasks"]]
        with store.lock:
            store.ingest_drafts[draft_id] = {
                "id": draft_id, "source": source, "tasks": drafts,
                "decisions": result["decisions"],
                "summary": result["summary"], "environment": environment,
                "created_at": _now_iso()}
            # keep the draft cache bounded
            while len(store.ingest_drafts) > 100:
                store.ingest_drafts.pop(next(iter(store.ingest_drafts)))
        return {"draft_id": draft_id, "source": source,
                "summary": result["summary"],
                "decisions": result["decisions"], "risks": result["risks"],
                "tasks": drafts, "ai_used": result["ai_used"],
                "model": result["model"],
                "message_ar": "مسودات للمراجعة؛ لن تُنشأ مهام إلا بالاعتماد."}

    def approve_ingest(body: IngestApproveIn, user: Principal,
                       source: str) -> dict[str, Any]:
        stored = store.ingest_drafts.get(body.draft_id) if body.draft_id \
            else None
        if body.draft_id and stored is None and not body.tasks:
            raise not_found("المسودة")
        drafts = [t.model_dump() for t in body.tasks] or \
            list((stored or {}).get("tasks") or [])
        decisions = [d.strip() for d in body.decisions if d.strip()] or \
            list((stored or {}).get("decisions") or [])
        environment = body.environment.strip() or \
            str((stored or {}).get("environment") or "")
        meeting_id = ""
        if body.meeting_title.strip():
            with store.lock:
                meeting = {
                    "id": store.next_meeting_id(),
                    "title": body.meeting_title.strip(),
                    "date": _today().isoformat(), "environment": environment,
                    "participants": [], "transcript": "",
                    "summary": str((stored or {}).get("summary") or ""),
                    "decisions": decisions, "risks": [], "status": "معتمد",
                    "ai_used": False, "model": "", "proposed_tasks": [],
                    "created_at": _today().isoformat(),
                    "updated_at": _today().isoformat(),
                    "approved_at": _today().isoformat(), "source": source,
                    "calendar_event_id": "", "attachments": []}
                store.meetings[meeting["id"]] = meeting
                meeting_id = meeting["id"]
            store.push_meetings([meeting])
        created = _create_draft_tasks(store, settings, drafts, source=source,
                                      meeting_id=meeting_id,
                                      environment=environment)
        created_decisions = []
        with store.lock:
            existing = {d.get("text") for d in store.decisions.values()
                        if d.get("meeting_id") == meeting_id}
            for text in decisions:
                if text in existing:
                    continue
                decision = {"id": store.next_decision_id(),
                            "meeting_id": meeting_id, "text": text,
                            "status": "معتمد",
                            "created_at": _today().isoformat()}
                store.decisions[decision["id"]] = decision
                created_decisions.append(decision)
        if created_decisions:
            store.push_decisions(created_decisions)
        if body.draft_id:
            with store.lock:
                store.ingest_drafts.pop(body.draft_id, None)
        audit(user, f"اعتماد مسودات {source}", meeting_id,
              f"مهام: {len(created)}، قرارات: {len(created_decisions)}")
        return {"created": [public_task(t) for t in created],
                "count": len(created), "meeting_id": meeting_id,
                "decisions_created": [public_decision(d)
                                      for d in created_decisions],
                "message_ar": f"أُنشئت {len(created)} مهمة من {source}."}

    # ------------------------------------------------------ 1) email ingest
    @app.post("/api/v1/ingest/email")
    async def ingest_email(body: EmailIngestIn,
                           user: Principal = Depends(writer)) -> dict[str, Any]:
        if body.eml_base64.strip():
            encoded = body.eml_base64.strip()
            if encoded.startswith("data:") and "," in encoded:
                encoded = encoded.split(",", 1)[1]
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise api_error(422, "Invalid base64 .eml.",
                                "بيانات ملف البريد غير صالحة (base64).",
                                "VALIDATION_ERROR") from exc
            if len(raw) > 10 * 1024 * 1024:
                raise api_error(413, ".eml exceeds 10 MB.",
                                "حجم ملف البريد أكبر من 10 ميغابايت.",
                                "PAYLOAD_TOO_LARGE")
            parsed = parse_eml(raw)
        elif body.raw_text.strip():
            parsed = parse_pasted_email(body.raw_text)
        else:
            raise api_error(422, "raw_text or eml_base64 required.",
                            "الصق نص البريد أو ارفع ملف .eml.",
                            "VALIDATION_ERROR")
        if not parsed["body"].strip():
            raise api_error(422, "Email body is empty.",
                            "جسم البريد فارغ؛ تحقق من النص الملصق.",
                            "VALIDATION_ERROR")
        participants = [p["name"] for p in store.people.values()
                        if p.get("name")]
        if parsed["from_name"] and parsed["from_name"] not in participants:
            participants.append(parsed["from_name"])
        text = (f"{parsed['subject']}\n{parsed['body']}"
                if parsed["subject"] else parsed["body"])
        result = draft_extraction(
            text, source="بريد", environment=body.environment.strip(),
            participants=participants,
            base_date=parse_date(parsed["date"]) or _today())
        audit(user, "استيراد بريد", parsed["from_email"],
              f"الموضوع: {parsed['subject'][:120]}، "
              f"مسودات: {len(result['tasks'])}")
        return {"email": {k: parsed[k] for k in
                          ("subject", "from", "from_name", "from_email",
                           "date")},
                "body_preview": parsed["body"][:1000], **result}

    @app.post("/api/v1/ingest/email/approve", status_code=201)
    async def ingest_email_approve(body: IngestApproveIn,
                                   user: Principal = Depends(writer)
                                   ) -> dict[str, Any]:
        return approve_ingest(body, user, "بريد")

    # ------------------------------------------- 3) transcript ingest
    @app.post("/api/v1/ingest/transcript")
    async def ingest_transcript(body: TranscriptIngestIn,
                                user: Principal = Depends(writer)
                                ) -> dict[str, Any]:
        content = body.content if body.content is not None else body.text
        if content in (None, "", {}, []):
            raise api_error(422, "Transcript content required.",
                            "الصق نص التفريغ أو JSON من Fireflies/Avoma.",
                            "VALIDATION_ERROR")
        normalized = normalize_transcript(content)
        if not normalized["transcript"].strip():
            raise api_error(422, "Transcript is empty.",
                            "نص التفريغ فارغ بعد التطبيع.",
                            "VALIDATION_ERROR")
        participants = list(normalized["speakers"]) + [
            p["name"] for p in store.people.values()
            if p.get("name") and p["name"] not in normalized["speakers"]]
        result = draft_extraction(
            normalized["transcript"], source="تفريغ اجتماع",
            environment=body.environment.strip(), participants=participants)
        audit(user, "استيراد تفريغ اجتماع", normalized["format"],
              f"متحدثون: {len(normalized['speakers'])}، "
              f"مسودات: {len(result['tasks'])}")
        return {"format": normalized["format"],
                "title": body.title.strip() or normalized["title"],
                "speakers": normalized["speakers"],
                "transcript": normalized["transcript"], **result}

    @app.post("/api/v1/ingest/transcript/approve", status_code=201)
    async def ingest_transcript_approve(body: IngestApproveIn,
                                        user: Principal = Depends(writer)
                                        ) -> dict[str, Any]:
        return approve_ingest(body, user, "تفريغ اجتماع")

    # ------------------------------------------------------ 2) Notion
    @app.get("/api/v1/export/notion.csv")
    async def export_notion_csv(user: Principal = Depends(principal)
                                ) -> Response:
        return Response(content=notion_csv(store).encode("utf-8"),
                        media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":
                                 'attachment; filename="munjiz-notion.csv"'})

    @app.get("/api/v1/export/notion.json")
    async def export_notion_json(user: Principal = Depends(principal)
                                 ) -> dict[str, Any]:
        rows = notion_rows(store)
        return {"columns": NOTION_COLUMNS, "tasks": rows,
                "count": len(rows),
                "note_ar": "استورد CSV في Notion أو ادفع مباشرة عبر "
                           "POST /api/v1/integrations/notion/push."}

    @app.post("/api/v1/integrations/notion/push")
    async def push_notion(user: Principal = Depends(writer)
                          ) -> dict[str, Any]:
        result = notion_push(store, settings)
        audit(user, "دفع إلى Notion", "",
              f"دُفع: {result['pushed']}، اختبار: {result['test_mode']}")
        return result

    # ------------------------------------------- 4) presentation export
    @app.get("/api/v1/export/deck.md")
    async def export_deck_md(user: Principal = Depends(principal)
                             ) -> PlainTextResponse:
        return PlainTextResponse(
            deck_markdown(store, weekly_payload(store)),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition":
                     'attachment; filename="munjiz-deck.md"'})

    @app.get("/api/v1/export/slides.html")
    async def export_slides_html(user: Principal = Depends(principal)
                                 ) -> Response:
        return Response(content=slides_html(store, weekly_payload(store)),
                        media_type="text/html; charset=utf-8",
                        headers={"Content-Disposition":
                                 'attachment; filename="munjiz-slides.html"'})

    @app.get("/api/v1/export/deck.pptx")
    async def export_deck_pptx(user: Principal = Depends(principal)
                               ) -> Response:
        return Response(
            content=deck_pptx(store, weekly_payload(store)),
            media_type=("application/vnd.openxmlformats-officedocument."
                        "presentationml.presentation"),
            headers={"Content-Disposition":
                     'attachment; filename="munjiz-deck.pptx"'})

    # ------------------------------------------------------ 5) polish
    @app.post("/api/v1/ai/polish")
    async def ai_polish(body: PolishIn,
                        user: Principal = Depends(writer)) -> dict[str, Any]:
        return polish_text(settings, body.text, body.tone.strip())

    # ------------------------------------------- 6) calendar import
    @app.post("/api/v1/calendar/import")
    async def calendar_import(body: CalendarImportIn,
                              user: Principal = Depends(writer)
                              ) -> dict[str, Any]:
        if store.webhook is None:
            return {"imported": 0, "skipped": 0, "demo": True, "events": [],
                    "message_ar": "استيراد التقويم يحتاج ربط Apps Script "
                                  "(get_calendar_events)؛ لا تقويم في "
                                  "الوضع التجريبي."}
        result = store.webhook.call("get_calendar_events", days=body.days)
        events = result.get("events") or []
        imported, skipped, created = 0, 0, []
        with store.lock:
            existing_ids = {m.get("calendar_event_id")
                            for m in store.meetings.values()
                            if m.get("calendar_event_id")}
            existing_keys = {(m.get("title"), m.get("date"))
                             for m in store.meetings.values()}
            for event in events:
                if not isinstance(event, dict):
                    continue
                title = str(event.get("title") or "").strip() or "اجتماع"
                start = str(event.get("start") or "")
                day = (parse_date(start) or _today()).isoformat()
                event_id = str(event.get("id") or event.get("event_id")
                               or "")
                if (event_id and event_id in existing_ids) or \
                        (title, day) in existing_keys:
                    skipped += 1
                    continue
                attendees = event.get("attendees") or []
                participants = [str(a) for a in attendees
                                if isinstance(a, str) and a.strip()] \
                    if isinstance(attendees, list) else []
                count = event.get("attendees_count")
                meeting = {
                    "id": store.next_meeting_id(), "title": title,
                    "date": day,
                    "environment": body.environment.strip(),
                    "participants": participants,
                    "transcript": "", "summary": "", "decisions": [],
                    "risks": [], "status": "مسودة", "ai_used": False,
                    "model": "", "proposed_tasks": [],
                    "created_at": _today().isoformat(),
                    "updated_at": _today().isoformat(), "approved_at": "",
                    "source": "تقويم", "calendar_event_id": event_id,
                    "attachments": [],
                    "calendar_start": start,
                    "calendar_end": str(event.get("end") or ""),
                    "attendees_count": count if isinstance(count, int)
                    else len(participants),
                }
                store.meetings[meeting["id"]] = meeting
                created.append(meeting)
                existing_ids.add(event_id)
                existing_keys.add((title, day))
                imported += 1
        if created:
            store.push_meetings(created)
        audit(user, "استيراد تقويم", "",
              f"أحداث: {len(events)}، مستورد: {imported}، مكرر: {skipped}")
        return {"imported": imported, "skipped": skipped, "demo": False,
                "meetings": [public_meeting(m) for m in created],
                "message_ar": f"استُورد {imported} اجتماعًا كمسودات من "
                              f"التقويم (تُخطي {skipped} مكررًا)."}

    # ------------------------------------------- 7) outbound webhook
    @app.post("/api/v1/integrations/webhook/test")
    async def webhook_test(user: Principal = Depends(writer)
                           ) -> dict[str, Any]:
        entry = emit_outbound(store, settings, "webhook.test", None,
                              {"message_ar": "حدث اختبار من مُنجِز"})
        audit(user, "اختبار ويب هوك صادر", "",
              f"اختبار: {entry['test_mode']}، سُلّم: {entry['delivered']}")
        return {**entry, "configured": settings.outbound_webhook_configured,
                "message_ar": "وضع الاختبار: OUTBOUND_WEBHOOK_URL غير "
                              "مهيأ؛ سُجل الحدث دون إرسال."
                if entry["test_mode"] else
                "أُرسل حدث الاختبار إلى Make/n8n."}

    @app.get("/api/v1/integrations/webhook/log")
    async def webhook_log(limit: int = 100,
                          user: Principal = Depends(principal)
                          ) -> dict[str, Any]:
        entries = list(reversed(store.outbound_log))[:max(1, min(limit, 500))]
        return {"configured": settings.outbound_webhook_configured,
                "notion_configured": settings.notion_configured,
                "entries": entries}

    @app.post("/api/v1/integrations/webhook/scan-overdue")
    async def webhook_scan_overdue(user: Principal = Depends(writer)
                                   ) -> dict[str, Any]:
        emitted = scan_overdue_events(store, settings)
        return {"emitted": len(emitted), "entries": emitted,
                "message_ar": f"أُصدر {len(emitted)} حدث task.overdue "
                              "(مرة واحدة لكل مهمة وموعد)."}

    # ------------------------------------------- 8) task depth
    @app.get("/api/v1/tasks/{task_id}")
    async def get_task(task_id: str,
                       user: Principal = Depends(principal)) -> dict[str, Any]:
        task = task_or_404(task_id)
        pub = public_task(task)
        pub["blockers"] = [public_task(b) for b in open_blockers(store, task)]
        pub["is_blocked"] = bool(pub["blockers"])
        children = [t for t in store.tasks.values()
                    if t.get("parent_task_id") == task_id]
        pub["subtasks_count"] = len(children)
        pub["subtasks_done"] = sum(
            1 for t in children
            if normalize_status(t.get("status")) == "منجزة")
        return pub

    @app.get("/api/v1/tasks/{task_id}/comments")
    async def list_comments(task_id: str,
                            user: Principal = Depends(principal)
                            ) -> dict[str, Any]:
        task = task_or_404(task_id)
        return {"task_id": task_id,
                "comments": _as_json_list(task.get("comments"))}

    @app.post("/api/v1/tasks/{task_id}/comments", status_code=201)
    async def add_comment(task_id: str, body: CommentIn,
                          user: Principal = Depends(writer)
                          ) -> dict[str, Any]:
        task = task_or_404(task_id)
        comment = {"id": "CMT-" + secrets.token_hex(3).upper(),
                   "author": user.name or user.email, "email": user.email,
                   "text": body.text.strip(), "time": _now_iso()}
        with store.lock:
            comments = _as_json_list(task.get("comments"))
            comments.append(comment)
            task["comments"] = comments[-200:]
            task["updated_at"] = _today().isoformat()
        store.log_activity(task, "تعليق", comment["author"],
                           body.text.strip()[:200])
        store.push_tasks([task])
        audit(user, "تعليق على مهمة", task_id, body.text.strip()[:200])
        return comment

    @app.get("/api/v1/tasks/{task_id}/subtasks")
    async def list_subtasks(task_id: str,
                            user: Principal = Depends(principal)
                            ) -> dict[str, Any]:
        task_or_404(task_id)
        children = sorted(
            (t for t in store.tasks.values()
             if t.get("parent_task_id") == task_id),
            key=lambda t: str(t.get("id", "")))
        done = sum(1 for t in children
                   if normalize_status(t.get("status")) == "منجزة")
        return {"task_id": task_id,
                "subtasks": [public_task(t) for t in children],
                "done": done, "total": len(children),
                "progress_pct": round(100 * done / len(children), 1)
                if children else 0.0}

    @app.post("/api/v1/tasks/{task_id}/subtasks", status_code=201)
    async def add_subtask(task_id: str, body: SubtaskIn,
                          user: Principal = Depends(writer)
                          ) -> dict[str, Any]:
        parent = task_or_404(task_id)
        with store.lock:
            child = {
                "id": store.next_task_id(),
                "meeting_id": parent.get("meeting_id", ""),
                "title": body.title.strip(),
                "owner": body.owner.strip() or parent.get("owner", ""),
                "due_date": (parse_date(body.due_date)
                             or parse_date(parent.get("due_date"))
                             or _today() + timedelta(days=7)).isoformat(),
                "priority": normalize_priority(body.priority),
                "status": "جديدة",
                "environment": parent.get("environment", ""),
                "description": "", "calendar_event_id": "",
                "created_at": _today().isoformat(),
                "updated_at": _today().isoformat(), "completed_at": "",
                "recurrence": "", "blocked_by": [],
                "parent_task_id": task_id, "focus_block": None,
                "source": parent.get("source", ""), "attachments": [],
                "comments": [], "activity": [], "next_occurrence_id": "",
            }
            store.tasks[child["id"]] = child
        store.log_activity(child, "إنشاء مهمة فرعية", user.name or user.email,
                           f"الأم: {task_id}")
        store.log_activity(parent, "إضافة مهمة فرعية",
                           user.name or user.email, child["title"])
        store.push_tasks([child, parent])
        emit_outbound(store, settings, "task.created", child)
        audit(user, "إضافة مهمة فرعية", task_id, child["title"])
        return public_task(child)

    @app.get("/api/v1/tasks/{task_id}/activity")
    async def task_activity(task_id: str,
                            user: Principal = Depends(principal)
                            ) -> dict[str, Any]:
        task = task_or_404(task_id)
        return {"task_id": task_id,
                "activity": list(reversed(
                    _as_json_list(task.get("activity"))))}

    def add_attachment(record: dict[str, Any], body: AttachmentIn,
                       user: Principal, kind_ar: str) -> dict[str, Any]:
        validated = validate_attachment_url(body.url)
        if validated is None:
            raise api_error(422, "Attachment URL must be HTTPS.",
                            "رابط المرفق يجب أن يكون HTTPS صالحًا "
                            "(Google Drive أو رابط آمن).",
                            "VALIDATION_ERROR")
        attachment = {**validated, "label": body.label.strip()
                      or validated["kind"], "added_by": user.name or user.email,
                      "added_at": _now_iso()}
        with store.lock:
            attachments = _as_json_list(record.get("attachments"))
            if any(a.get("url") == attachment["url"]
                   for a in attachments if isinstance(a, dict)):
                return {"attachment": attachment, "duplicate": True,
                        "attachments": attachments,
                        "message_ar": "المرفق موجود مسبقًا."}
            attachments.append(attachment)
            record["attachments"] = attachments[-50:]
            record["updated_at"] = _today().isoformat()
        return {"attachment": attachment, "duplicate": False,
                "attachments": attachments,
                "message_ar": f"أُضيف المرفق إلى {kind_ar}."}

    @app.get("/api/v1/tasks/{task_id}/attachments")
    async def list_task_attachments(task_id: str,
                                    user: Principal = Depends(principal)
                                    ) -> dict[str, Any]:
        task = task_or_404(task_id)
        return {"task_id": task_id,
                "attachments": _as_json_list(task.get("attachments"))}

    @app.post("/api/v1/tasks/{task_id}/attachments", status_code=201)
    async def add_task_attachment(task_id: str, body: AttachmentIn,
                                  user: Principal = Depends(writer)
                                  ) -> dict[str, Any]:
        task = task_or_404(task_id)
        result = add_attachment(task, body, user, "المهمة")
        store.log_activity(task, "إضافة مرفق", user.name or user.email,
                           result["attachment"]["label"])
        store.push_tasks([task])
        audit(user, "إضافة مرفق مهمة", task_id, result["attachment"]["host"])
        return result

    @app.get("/api/v1/meetings/{meeting_id}/attachments")
    async def list_meeting_attachments(meeting_id: str,
                                       user: Principal = Depends(principal)
                                       ) -> dict[str, Any]:
        meeting = meeting_or_404(meeting_id)
        return {"meeting_id": meeting_id,
                "attachments": _as_json_list(meeting.get("attachments"))}

    @app.post("/api/v1/meetings/{meeting_id}/attachments", status_code=201)
    async def add_meeting_attachment(meeting_id: str, body: AttachmentIn,
                                     user: Principal = Depends(writer)
                                     ) -> dict[str, Any]:
        meeting = meeting_or_404(meeting_id)
        result = add_attachment(meeting, body, user, "الاجتماع")
        store.push_meetings([meeting])
        audit(user, "إضافة مرفق اجتماع", meeting_id,
              result["attachment"]["host"])
        return result

    # ------------------------------------------- 9) invites + onboarding
    @app.post("/api/v1/invites", status_code=201)
    async def create_invite(body: InviteIn,
                            user: Principal = Depends(admin)
                            ) -> dict[str, Any]:
        email = normalize_email(body.email)
        if not _EMAIL_RE.match(email) or is_placeholder_email(email):
            raise api_error(422, "Invalid email.",
                            "أدخل بريدًا حقيقيًا — عناوين example.com "
                            "التجريبية لا تستطيع تسجيل الدخول.",
                            "VALIDATION_ERROR")
        with store.lock:
            for invite in store.invites.values():
                if invite.get("email") == email and \
                        invite.get("status") == "قيد الانتظار":
                    return {**public_invite(invite), "duplicate": True,
                            "message_ar": "توجد دعوة معلقة لهذا البريد."}
            invite = {"id": store.next_invite_id(), "email": email,
                      "role": normalize_role(body.role),
                      "environment": body.environment.strip(),
                      "status": "قيد الانتظار",
                      "created_at": _today().isoformat(), "accepted_at": "",
                      "invited_by": user.email}
            store.invites[invite["id"]] = invite
        if store.webhook is not None:
            try:
                store.webhook.call("upsert_invites",
                                   invites=[public_invite(invite)])
            except Exception:
                pass  # older Code.gs: invite still works in-memory
        audit(user, "دعوة عضو", email,
              f"الدور: {role_label_ar(invite['role'])}")
        return {**public_invite(invite), "duplicate": False,
                "message_ar": "أُنشئت الدعوة؛ تُقبل تلقائيًا عند أول تسجيل "
                              "دخول بنفس البريد."}

    @app.get("/api/v1/invites")
    async def list_invites(status: str = "",
                           user: Principal = Depends(principal)
                           ) -> dict[str, Any]:
        invites = [public_invite(i) for i in store.invites.values()
                   if not status or i.get("status") == status]
        invites.sort(key=lambda i: (i["status"] != "قيد الانتظار",
                                    i["created_at"], i["id"]))
        return {"invites": invites,
                "pending": sum(1 for i in invites
                               if i["status"] == "قيد الانتظار")}

    @app.get("/api/v1/onboarding")
    async def onboarding(user: Principal = Depends(principal)
                         ) -> dict[str, Any]:
        return onboarding_payload(store, settings, user)

    @app.post("/api/v1/onboarding/{item_key}/complete")
    async def onboarding_complete(item_key: str,
                                  user: Principal = Depends(writer)
                                  ) -> dict[str, Any]:
        if item_key not in {k for k, _ in ONBOARDING_ITEMS}:
            raise not_found("بند التهيئة")
        email = normalize_email(user.email)
        with store.lock:
            store.onboarding.setdefault(email, {})[item_key] = True
        return onboarding_payload(store, settings, user)

    # ------------------------------------------- 10) advanced reports
    @app.get("/api/v1/reports/advanced")
    async def reports_advanced(user: Principal = Depends(principal)
                               ) -> dict[str, Any]:
        return advanced_report(store)

    # ------------------------------------------- 11) AI meeting coach
    @app.post("/api/v1/ai/agenda")
    async def ai_agenda(body: AgendaIn,
                        user: Principal = Depends(writer)) -> dict[str, Any]:
        return agenda_payload(settings, body.topic.strip(),
                              [a.strip() for a in body.attendees if a.strip()],
                              body.duration)

    @app.get("/api/v1/meetings/{meeting_id}/effectiveness")
    async def meeting_effectiveness(meeting_id: str,
                                    user: Principal = Depends(principal)
                                    ) -> dict[str, Any]:
        return effectiveness_payload(store, meeting_or_404(meeting_id))

    @app.post("/api/v1/meetings/{meeting_id}/follow-up-email")
    async def meeting_follow_up(meeting_id: str,
                                body: FollowUpIn = Body(default=FollowUpIn()),
                                user: Principal = Depends(writer)
                                ) -> dict[str, Any]:
        return follow_up_email(store, meeting_or_404(meeting_id),
                               body.tone.strip() or "رسمي")

    # ------------------------------------------- 12) schedule apply
    @app.post("/api/v1/schedule/apply")
    async def schedule_apply(body: ScheduleApplyIn,
                             user: Principal = Depends(writer)
                             ) -> dict[str, Any]:
        suggestions = body.suggestions or \
            schedule_week_payload(store)["focus_blocks"]
        applied, skipped, changed = [], [], []
        with store.lock:
            for suggestion in suggestions:
                if not isinstance(suggestion, dict):
                    continue
                task = store.tasks.get(str(suggestion.get("task_id") or ""))
                day = parse_date(suggestion.get("date"))
                start = str(suggestion.get("start") or "").strip()
                end = str(suggestion.get("end") or "").strip()
                if task is None or day is None or not re.fullmatch(
                        r"\d{2}:\d{2}", start) or not re.fullmatch(
                        r"\d{2}:\d{2}", end) or end <= start:
                    skipped.append(str(suggestion.get("task_id") or ""))
                    continue
                task["focus_block"] = {"date": day.isoformat(),
                                       "start": start, "end": end}
                task["updated_at"] = _today().isoformat()
                changed.append(task)
                applied.append({"task_id": task["id"],
                                "focus_block": task["focus_block"]})
        for task in changed:
            store.log_activity(task, "تثبيت كتلة تركيز",
                               user.name or user.email,
                               f"{task['focus_block']['date']} "
                               f"{task['focus_block']['start']}-"
                               f"{task['focus_block']['end']}")
        if changed:
            store.push_tasks(changed)
        audit(user, "تطبيق كتل التركيز", "", f"طُبق: {len(applied)}")
        return {"applied": applied, "count": len(applied),
                "skipped": skipped,
                "message_ar": f"ثُبتت {len(applied)} كتلة تركيز على المهام."}
