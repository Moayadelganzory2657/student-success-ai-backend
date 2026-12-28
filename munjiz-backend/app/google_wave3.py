"""مُنجِز wave 3 — Google suite (Gemini/AI Studio/NotebookLM/Docs/Drive/
Forms/Tasks/Meet/Chat) + two-way sheet sync.

Additive only. Docs/Drive/Forms/Google-Tasks go through the existing
Apps Script webhook (new actions the Code.gs side implements:
create_minutes_doc, create_weekly_report_doc, drive_upload, drive_list,
create_intake_form, get_intake_form, sync_google_tasks); when the webhook
is unset or fails, Docs routes return 503 with fallback markdown so the
user can paste it into a Doc manually. Google Chat is a direct incoming
webhook (GOOGLE_CHAT_WEBHOOK_URL, secret-bearing, never returned);
unset = test-mode logging only. Meet import saves a *draft* meeting —
tasks are created only by the existing approve endpoint. Sheet-edit is
the one non-Bearer route: Apps Script's onEdit trigger authenticates
with X-Sheet-Secret (SHEET_EDIT_SECRET, fallback SYNC_TOKEN) and rows
apply last-writer-wins on updated_at.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import io
import json
import re
import zipfile
from datetime import date, datetime, timezone
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from app.auth import Principal, role_label_ar
from app.config import Settings
from app.extractor import analyze_transcript, normalize_priority
from app.store import (Store, _as_json_list, is_overdue, normalize_status,
                       parse_date, public_decision, public_meeting,
                       public_task)
from app.wave2 import gemini_text
from app.webhook import WebhookError

AI_STUDIO_URL = "https://aistudio.google.com/"
NOTEBOOKLM_URL = "https://notebooklm.google.com/"

DRIVE_MAX_BYTES = 5 * 1024 * 1024
DRIVE_MIME_ALLOWLIST = {
    "application/pdf", "image/png", "image/jpeg", "image/gif",
    "image/webp", "text/plain", "text/csv", "text/markdown",
    "application/zip",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/msword", "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
}

GOOGLE_TASKS_ENABLE_AR = (
    "لتفعيل مزامنة Google Tasks: افتح محرر Apps Script ← «الخدمات» (+) "
    "← أضف «Google Tasks API» ثم أعد نشر تطبيق الويب. بدون هذه الخطوة "
    "يرفض Apps Script إنشاء المهام.")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> date:
    return date.today()


def redact_emails(text: Any) -> str:
    """NotebookLM pack / exports never carry email addresses."""
    return _EMAIL_RE.sub("[بريد محذوف]", str(text or ""))


# ------------------------------------------------------------ prompt library

PROMPT_LIBRARY: list[dict[str, str]] = [
    {
        "id": "meeting-summary-ar",
        "title_ar": "تلخيص اجتماع عربي",
        "tool": "Gemini",
        "prompt": (
            "لخّص نص الاجتماع التالي بالعربية في خمسة أسطر كحد أقصى، ثم "
            "استخرج: القرارات، والمهام (العنوان، المسؤول، الموعد)، "
            "والمخاطر. لا تضف أي معلومة غير موجودة في النص.\n\n"
            "النص:\n{transcript}"),
        "usage_ar": "الصق نص الاجتماع مكان {transcript} في Gemini ثم راجع الناتج قبل اعتماده في مُنجِز.",
    },
    {
        "id": "meeting-insights-bilingual",
        "title_ar": "رؤى اجتماع ثنائية اللغة",
        "tool": "AI Studio",
        "prompt": (
            "حلّل محضر الاجتماع التالي وأعد JSON فقط بالمفاتيح: "
            "summary_ar, summary_en, decisions (قائمة نصوص), risks "
            "(قائمة {title, explanation}), next_actions (قائمة "
            "{title, owner, due_date}), sentiment {label, score}. "
            "score بين -1 و1.\n\nالمحضر:\n{transcript}"),
        "usage_ar": "في Google AI Studio اختر نموذج Gemini والصق المحضر؛ الناتج JSON جاهز للمقارنة مع بطاقات الرؤى في مُنجِز.",
    },
    {
        "id": "risk-scan",
        "title_ar": "مسح مخاطر المهام المتأخرة",
        "tool": "Gemini",
        "prompt": (
            "هذه قائمة مهام متأخرة أو معرضة للتأخر. رتّبها حسب الخطورة "
            "واشرح لكل مهمة سبب الخطر وخطوة تصعيد عملية واحدة:\n\n"
            "{tasks}"),
        "usage_ar": "انسخ المهام المتأخرة من لوحة مُنجِز والصقها مكان {tasks}.",
    },
    {
        "id": "weekly-report-draft",
        "title_ar": "مسودة تقرير أسبوعي للإدارة",
        "tool": "Gemini",
        "prompt": (
            "اكتب مسودة تقرير أسبوعي رسمي بالعربية من البيانات التالية: "
            "أبرز الإنجازات، المهام المتأخرة وأسبابها، القرارات، وخطة "
            "الأسبوع القادم. أسلوب موجز ومهني دون مبالغة.\n\n{weekly}"),
        "usage_ar": "الصق ملخص التقرير الأسبوعي من مُنجِز مكان {weekly} ثم عدّل قبل الإرسال.",
    },
    {
        "id": "notebooklm-qa",
        "title_ar": "أسئلة على مصادر NotebookLM",
        "tool": "NotebookLM",
        "prompt": (
            "بناءً على المصادر المرفوعة فقط: ما القرارات التي لم تُنفذ "
            "بعد؟ ومن المسؤول عن كل مهمة متأخرة؟ اذكر اسم الاجتماع "
            "والتاريخ لكل إجابة، وقل صراحة إذا لم توجد المعلومة في "
            "المصادر."),
        "usage_ar": "ارفع حزمة NotebookLM من مُنجِز كمصادر ثم اسأل هذا السؤال داخل NotebookLM.",
    },
    {
        "id": "notebooklm-audio-brief",
        "title_ar": "موجز صوتي تنفيذي",
        "tool": "NotebookLM",
        "prompt": (
            "ركّز الموجز الصوتي على: أهم ثلاثة قرارات هذا الأسبوع، "
            "المهام المتأخرة الحرجة، وما يحتاج قرارًا من الإدارة. "
            "تجنّب قراءة القوائم الطويلة حرفيًا."),
        "usage_ar": "استخدمه كتوجيه مخصص عند توليد Audio Overview في NotebookLM بعد رفع الحزمة.",
    },
    {
        "id": "followup-email",
        "title_ar": "بريد متابعة مهذب وحازم",
        "tool": "Gemini",
        "prompt": (
            "اكتب بريد متابعة قصيرًا بالعربية إلى {owner} عن المهمة "
            "«{task}» المستحقة في {due_date}: تذكير بالموعد، طلب تحديث "
            "الحالة، وعرض المساعدة إن وجد عائق. دون لوم أو تهديد."),
        "usage_ar": "املأ اسم المسؤول والمهمة والموعد ثم راجع النص قبل الإرسال.",
    },
    {
        "id": "agenda-builder",
        "title_ar": "بناء جدول أعمال اجتماع",
        "tool": "AI Studio",
        "prompt": (
            "من المهام المفتوحة والقرارات السابقة التالية، ابنِ جدول "
            "أعمال لاجتماع متابعة مدته 30 دقيقة: بنود مرتبة بالأولوية، "
            "الوقت المقترح لكل بند، ومن يقدمه.\n\n{open_items}"),
        "usage_ar": "الصق المهام المفتوحة والقرارات من مُنجِز مكان {open_items} في AI Studio.",
    },
]


# ------------------------------------------------------------ markdown docs

def _meeting_tasks(store: Store, meeting_id: str) -> list[dict[str, Any]]:
    return [public_task(t) for t in sorted(
        (t for t in store.tasks.values() if t.get("meeting_id") == meeting_id),
        key=lambda t: str(t.get("id", "")))]


def _meeting_decisions(store: Store, meeting_id: str) -> list[dict[str, Any]]:
    return [public_decision(d) for d in sorted(
        (d for d in store.decisions.values()
         if d.get("meeting_id") == meeting_id),
        key=lambda d: str(d.get("id", "")))]


def minutes_markdown(store: Store, meeting: dict[str, Any]) -> str:
    pub = public_meeting(meeting)
    tasks = _meeting_tasks(store, str(pub["id"]))
    decisions = _meeting_decisions(store, str(pub["id"]))
    lines = [f"# محضر اجتماع: {pub['title']}", "",
             f"- التاريخ: {pub['date'] or '—'}",
             f"- البيئة: {pub['environment'] or '—'}",
             f"- الحالة: {pub['status']}",
             f"- المشاركون: {'، '.join(pub['participants']) or '—'}", ""]
    if pub["summary"]:
        lines += ["## الملخص", "", str(pub["summary"]), ""]
    decision_texts = [d["text"] for d in decisions] or list(pub["decisions"])
    lines += ["## القرارات", ""]
    lines += [f"- {text}" for text in decision_texts] or ["- لا قرارات مسجلة."]
    lines += ["", "## المهام", ""]
    if tasks:
        lines += ["| المهمة | المسؤول | الموعد | الأولوية | الحالة |",
                  "|---|---|---|---|---|"]
        lines += [f"| {t['title']} | {t['owner'] or '—'} | "
                  f"{t['due_date'] or '—'} | {t['priority']} | "
                  f"{t['effective_status']} |" for t in tasks]
    elif pub["proposed_tasks"]:
        lines += [f"- (مسودة) {t.get('title', '')} — "
                  f"{t.get('owner', '') or '—'} — {t.get('due_date', '') or '—'}"
                  for t in pub["proposed_tasks"]]
    else:
        lines.append("- لا مهام مسجلة.")
    lines += ["", "## المخاطر", ""]
    lines += [f"- {r}" for r in pub["risks"]] or ["- لا مخاطر مسجلة."]
    lines += ["", "---", "أُنشئ بواسطة مُنجِز."]
    return redact_emails("\n".join(lines))


def weekly_markdown(weekly: dict[str, Any]) -> str:
    kpis = weekly.get("kpis") or {}
    lines = [f"# التقرير الأسبوعي — {weekly.get('week_label', '')}", "",
             "## المؤشرات", "",
             f"- إجمالي المهام: {kpis.get('total', 0)}",
             f"- المنجزة: {kpis.get('done', 0)} "
             f"({kpis.get('completion_rate', 0)}%)",
             f"- قيد التنفيذ: {kpis.get('in_progress', 0)}",
             f"- المتأخرة: {kpis.get('overdue', 0)}",
             f"- المستحقة اليوم: {kpis.get('today', 0)}", "",
             "## أبرز النقاط", ""]
    lines += [f"- {h}" for h in weekly.get("highlights_ar") or []]
    lines += ["", "## المهام المتأخرة", ""]
    overdue = weekly.get("overdue") or []
    lines += [f"- {t.get('title', '')} — {t.get('owner', '') or '—'} — "
              f"الموعد {t.get('due_date', '') or '—'}" for t in overdue] \
        or ["- لا مهام متأخرة."]
    lines += ["", "## أحدث القرارات", ""]
    decisions = weekly.get("decisions_recent") or []
    lines += [f"- {d.get('text', '')}" for d in decisions] \
        or ["- لا قرارات حديثة."]
    lines += ["", "## الأداء حسب الشخص", "",
              "| الشخص | الإجمالي | المنجز | المتأخر |", "|---|---|---|---|"]
    lines += [f"| {r.get('name', '')} | {r.get('total', 0)} | "
              f"{r.get('done', 0)} | {r.get('overdue', 0)} |"
              for r in weekly.get("by_person") or []]
    lines += ["", "---", "أُنشئ بواسطة مُنجِز."]
    return redact_emails("\n".join(lines))


def notebooklm_pack(store: Store) -> bytes:
    """Zip of markdown sources for NotebookLM. Emails are redacted from
    every file and the people summary carries names/roles/counts only."""
    meetings = sorted(store.meetings.values(),
                      key=lambda m: str(m.get("date", "")), reverse=True)
    meeting_lines = ["# الاجتماعات", ""]
    for meeting in meetings:
        pub = public_meeting(meeting)
        meeting_lines += [f"## {pub['title']} ({pub['date'] or '—'})", "",
                          f"- البيئة: {pub['environment'] or '—'}",
                          f"- الحالة: {pub['status']}",
                          f"- المشاركون: "
                          f"{'، '.join(pub['participants']) or '—'}", ""]
        if pub["summary"]:
            meeting_lines += ["### الملخص", "", str(pub["summary"]), ""]
        if pub["decisions"]:
            meeting_lines += ["### القرارات", ""]
            meeting_lines += [f"- {d}" for d in pub["decisions"]] + [""]
        if pub["risks"]:
            meeting_lines += ["### المخاطر", ""]
            meeting_lines += [f"- {r}" for r in pub["risks"]] + [""]
        if pub["transcript"]:
            meeting_lines += ["### النص", "", str(pub["transcript"]), ""]

    decision_lines = ["# القرارات", ""]
    for decision in sorted(store.decisions.values(),
                           key=lambda d: str(d.get("created_at", "")),
                           reverse=True):
        pub = public_decision(decision)
        decision_lines.append(
            f"- {pub['text']} (اجتماع {pub['meeting_id'] or '—'}، "
            f"{pub['created_at'] or '—'}، {pub['status']})")
    if len(decision_lines) == 2:
        decision_lines.append("- لا قرارات مسجلة.")

    task_lines = ["# المهام", "",
                  "| المعرف | المهمة | المسؤول | الموعد | الأولوية | الحالة | البيئة |",
                  "|---|---|---|---|---|---|---|"]
    for task in sorted(store.tasks.values(),
                       key=lambda t: (str(t.get("due_date") or "9999"),
                                      str(t.get("id", "")))):
        pub = public_task(task)
        task_lines.append(
            f"| {pub['id']} | {pub['title']} | {pub['owner'] or '—'} | "
            f"{pub['due_date'] or '—'} | {pub['priority']} | "
            f"{pub['effective_status']} | {pub['environment'] or '—'} |")

    people_lines = ["# ملخص الأشخاص", "",
                    "| الاسم | الدور | البيئة | مهام | منجزة | متأخرة |",
                    "|---|---|---|---|---|---|"]
    today = _today()
    for person in sorted(store.people.values(),
                         key=lambda p: str(p.get("name", ""))):
        owned = [t for t in store.tasks.values()
                 if str(t.get("owner") or "") == str(person.get("name") or "")]
        done = sum(1 for t in owned
                   if normalize_status(t.get("status")) == "منجزة")
        overdue = sum(1 for t in owned if is_overdue(t, today))
        people_lines.append(
            f"| {person.get('name', '')} | "
            f"{role_label_ar(person.get('role'))} | "
            f"{person.get('environment', '') or '—'} | {len(owned)} | "
            f"{done} | {overdue} |")

    readme = "\n".join([
        "# حزمة مُنجِز لـ NotebookLM", "",
        f"أُنشئت في {_now_iso()}. ارفع هذه الملفات كمصادر في NotebookLM:",
        "",
        "- `meetings.md` — الاجتماعات وملخصاتها وقراراتها ونصوصها.",
        "- `decisions.md` — كل القرارات المعتمدة.",
        "- `tasks.md` — كل المهام بحالاتها ومواعيدها.",
        "- `people-summary.md` — ملخص الأشخاص وأعبائهم (دون بريد إلكتروني).",
        "",
        "ملاحظة خصوصية: لا تحتوي الحزمة على عناوين بريد إلكتروني.",
    ])
    files = {
        "README.md": readme,
        "meetings.md": "\n".join(meeting_lines),
        "decisions.md": "\n".join(decision_lines),
        "tasks.md": "\n".join(task_lines),
        "people-summary.md": "\n".join(people_lines),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, redact_emails(content))
    return buffer.getvalue()


# ------------------------------------------------------------ Meet parsing

_TIMESTAMP = r"\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?"
_TS_RANGE_RE = re.compile(rf"^{_TIMESTAMP}\s*-->\s*{_TIMESTAMP}")
_TS_ONLY_RE = re.compile(rf"^\[?({_TIMESTAMP})\]?$")
_TS_SPEAKER_RE = re.compile(
    rf"^\[?({_TIMESTAMP})\]?\s+([^:：]{{2,60}})[:：]\s*(.+)$")
_SPEAKER_TS_RE = re.compile(
    rf"^([^:：()]{{2,60}}?)\s*\(\[?({_TIMESTAMP})\]?\)[:：]?\s*(.+)$")
_SPEAKER_RE = re.compile(r"^([^:：]{2,60})[:：]\s*(.+)$")
_VTT_VOICE_RE = re.compile(r"^<v\s+([^>]+)>(.*?)</v>\s*$")
_HEADER_WORDS = {
    "transcript", "meeting transcript", "النص", "تفريغ الاجتماع",
    "محضر الاجتماع", "date", "time", "التاريخ", "الوقت", "participants",
    "المشاركون", "attendees", "الحضور",
}
# «قرار: …» / «خطر: …» are content markers, not speakers; keep them as
# standalone lines so the extractor still sees the decision/risk.
_MARKER_WORDS = {"قرار", "خطر", "المسؤول", "مسؤول", "ملاحظة", "تنبيه",
                 "decision", "risk", "action", "note", "owner"}


def _looks_like_speaker(name: str) -> bool:
    name = name.strip()
    if not name or len(name.split()) > 5 or len(name) > 60:
        return False
    if re.search(r"\d{2}:\d{2}|https?://|@", name):
        return False
    if name.lower() in _HEADER_WORDS:
        return False
    return not name.endswith((".", "؟", "?", "!", "،", ","))


def parse_meet_transcript(text: str) -> dict[str, Any]:
    """Parse Google Meet / Docs transcript exports (Arabic or English).

    Handles ``[00:01:23] Speaker: …``, ``Speaker (00:01:23): …``,
    ``Speaker: …``, the Docs layout (bare speaker line, timestamp line,
    then speech), VTT cue ranges and ``<v Speaker>`` voice tags.
    Continuation lines append to the current segment.
    """
    segments: list[dict[str, str]] = []
    pending_speaker = ""
    pending_ts = ""

    def push(speaker: str, timestamp: str, speech: str) -> None:
        speech = speech.strip()
        if not speech:
            return
        if speaker and segments and segments[-1]["speaker"] == speaker \
                and not timestamp:
            segments[-1]["text"] += " " + speech
        else:
            segments.append({"speaker": speaker, "timestamp": timestamp,
                             "text": speech})

    lines = [ln.strip() for ln in str(text or "").replace("\r\n", "\n")
             .split("\n")]
    for index, line in enumerate(lines):
        if not line or line.upper() == "WEBVTT" or _TS_RANGE_RE.match(line):
            continue
        voice = _VTT_VOICE_RE.match(line)
        if voice and _looks_like_speaker(voice.group(1)):
            push(voice.group(1).strip(), pending_ts, voice.group(2))
            pending_speaker = pending_ts = ""
            continue
        ts_speaker = _TS_SPEAKER_RE.match(line)
        if ts_speaker and _looks_like_speaker(ts_speaker.group(2)):
            push(ts_speaker.group(2).strip(), ts_speaker.group(1),
                 ts_speaker.group(3))
            pending_speaker = pending_ts = ""
            continue
        speaker_ts = _SPEAKER_TS_RE.match(line)
        if speaker_ts and _looks_like_speaker(speaker_ts.group(1)):
            push(speaker_ts.group(1).strip(), speaker_ts.group(2),
                 speaker_ts.group(3))
            pending_speaker = pending_ts = ""
            continue
        ts_only = _TS_ONLY_RE.match(line)
        if ts_only:
            pending_ts = ts_only.group(1)
            continue
        speaker = _SPEAKER_RE.match(line)
        if speaker and speaker.group(1).strip().lower() in _MARKER_WORDS:
            push("", pending_ts, line)
            pending_speaker = pending_ts = ""
            continue
        if speaker and _looks_like_speaker(speaker.group(1)):
            push(speaker.group(1).strip(), pending_ts, speaker.group(2))
            pending_speaker = pending_ts = ""
            continue
        # Docs layout: bare speaker line followed by a timestamp line.
        nxt = lines[index + 1] if index + 1 < len(lines) else ""
        if _looks_like_speaker(line) and _TS_ONLY_RE.match(nxt):
            pending_speaker = line
            continue
        if pending_speaker:
            push(pending_speaker, pending_ts, line)
            pending_speaker = pending_ts = ""
            continue
        if segments:
            segments[-1]["text"] += " " + line
        else:
            push("", pending_ts, line)
            pending_ts = ""

    speakers: list[str] = []
    for segment in segments:
        if segment["speaker"] and segment["speaker"] not in speakers:
            speakers.append(segment["speaker"])
    transcript = "\n".join(
        f"{s['speaker']}: {s['text']}" if s["speaker"] else s["text"]
        for s in segments)
    return {"segments": segments, "speakers": speakers,
            "transcript": transcript}


# ------------------------------------------------------------ insights

_POSITIVE_WORDS = ("ممتاز", "رائع", "شكرًا", "شكرا", "أحسنت", "جيد", "ناجح",
                   "great", "excellent", "thanks", "good", "success")
_NEGATIVE_WORDS = ("تأخير", "متأخر", "مشكلة", "خطر", "عائق", "رفض", "فشل",
                   "delay", "problem", "risk", "blocked", "failed")


def _sentiment(transcript: str, segments_hint: int = 0) -> dict[str, Any]:
    text = str(transcript or "").lower()
    pos = sum(text.count(w) for w in _POSITIVE_WORDS)
    neg = sum(text.count(w) for w in _NEGATIVE_WORDS)
    total = pos + neg
    score = round((pos - neg) / total, 2) if total else 0.0
    if score > 0.2:
        label_ar, label_en = "إيجابية", "positive"
    elif score < -0.2:
        label_ar, label_en = "متوترة", "tense"
    else:
        label_ar, label_en = "محايدة", "neutral"
    turns = segments_hint or text.count("\n") + 1
    energy_ar = "عالية" if turns >= 12 else "متوسطة" if turns >= 5 else "هادئة"
    energy_en = {"عالية": "high", "متوسطة": "medium", "هادئة": "calm"}[energy_ar]
    return {"label_ar": label_ar, "label_en": label_en, "score": score,
            "energy_ar": energy_ar, "energy_en": energy_en,
            "positive_signals": pos, "negative_signals": neg}


def deterministic_insights(store: Store, meeting: dict[str, Any]
                           ) -> dict[str, Any]:
    pub = public_meeting(meeting)
    tasks = _meeting_tasks(store, str(pub["id"]))
    open_tasks = [t for t in tasks
                  if t["status"] not in ("منجزة", "ملغاة")]
    overdue = [t for t in open_tasks if t["is_overdue"]]
    decisions = [d["text"] for d in _meeting_decisions(store, str(pub["id"]))]
    for text in pub["decisions"]:
        if text not in decisions:
            decisions.append(text)
    summary_ar = str(pub["summary"] or "").strip() or (
        f"اجتماع «{pub['title']}» بتاريخ {pub['date'] or '—'}: "
        f"{len(decisions)} قرار، {len(tasks)} مهمة "
        f"({len(open_tasks)} مفتوحة، {len(overdue)} متأخرة)، "
        f"{len(pub['risks'])} خطر مسجل.")
    summary_en = (
        f"Meeting \"{pub['title']}\" on {pub['date'] or '—'}: "
        f"{len(decisions)} decision(s), {len(tasks)} task(s) "
        f"({len(open_tasks)} open, {len(overdue)} overdue), "
        f"{len(pub['risks'])} recorded risk(s).")
    risks = []
    for risk in pub["risks"]:
        risks.append({
            "title_ar": str(risk), "title_en": str(risk),
            "explanation_ar": (
                "خطر مسجل في محضر الاجتماع؛ يحتاج متابعة حتى لا يتحول "
                "إلى تأخير فعلي"
                + (f"، وتوجد {len(overdue)} مهمة متأخرة مرتبطة بالاجتماع."
                   if overdue else ".")),
            "explanation_en": (
                "Risk recorded in the meeting minutes; needs follow-up "
                "before it turns into an actual delay"
                + (f"; {len(overdue)} related task(s) are already overdue."
                   if overdue else ".")),
            "severity": "عالية" if overdue else "متوسطة",
        })
    if not risks and overdue:
        risks.append({
            "title_ar": f"{len(overdue)} مهمة متأخرة من هذا الاجتماع",
            "title_en": f"{len(overdue)} overdue task(s) from this meeting",
            "explanation_ar": "تجاوزت مهام من الاجتماع مواعيدها دون إنجاز؛ "
                              "يلزم تصعيد أو إعادة جدولة.",
            "explanation_en": "Tasks from this meeting passed their due "
                              "dates unfinished; escalate or reschedule.",
            "severity": "عالية",
        })
    priority_rank = {"عالية": 0, "متوسطة": 1, "منخفضة": 2}
    next_actions = [{
        "title_ar": t["title"], "title_en": t["title"],
        "owner": t["owner"], "due_date": t["due_date"],
        "priority": t["priority"], "status": t["effective_status"],
        "task_id": t["id"],
    } for t in sorted(open_tasks,
                      key=lambda t: (not t["is_overdue"],
                                     priority_rank.get(t["priority"], 1),
                                     t["due_date"] or "9999-12-31"))[:5]]
    return {
        "summary_ar": summary_ar, "summary_en": summary_en,
        "decisions": [{"text_ar": d, "text_en": d} for d in decisions],
        "risks": risks, "next_actions": next_actions,
        "sentiment": _sentiment(str(pub["transcript"] or "")),
    }


def _gemini_insights(settings: Settings, store: Store,
                     meeting: dict[str, Any]) -> dict[str, Any] | None:
    pub = public_meeting(meeting)
    tasks = _meeting_tasks(store, str(pub["id"]))
    prompt = (
        "حلّل اجتماع العمل التالي وأعد JSON فقط دون أي شرح، بالمفاتيح: "
        "summary_ar (ملخص عربي)، summary_en (English summary), "
        "decisions (قائمة {text_ar, text_en})، risks (قائمة {title_ar, "
        "title_en, explanation_ar, explanation_en, severity})، "
        "next_actions (قائمة {title_ar, title_en, owner, due_date})، "
        "sentiment ({label_ar, label_en, score بين -1 و1, energy_ar, "
        "energy_en}). لا تخترع معلومات غير موجودة.\n\n"
        f"العنوان: {pub['title']}\nالتاريخ: {pub['date']}\n"
        f"الملخص الحالي: {pub['summary']}\n"
        f"القرارات: {json.dumps(pub['decisions'], ensure_ascii=False)}\n"
        f"المخاطر: {json.dumps(pub['risks'], ensure_ascii=False)}\n"
        f"المهام: {json.dumps(tasks, ensure_ascii=False)[:4000]}\n"
        f"النص:\n{str(pub['transcript'] or '')[:12000]}")
    text = gemini_text(settings, prompt, timeout=45.0)
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(),
                     flags=re.MULTILINE).strip()
    try:
        data = json.loads(cleaned)
    except ValueError:
        return None
    if not isinstance(data, dict) or not (
            str(data.get("summary_ar") or "").strip()
            or str(data.get("summary_en") or "").strip()):
        return None

    def _dict_list(value: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
        out = []
        for item in value if isinstance(value, list) else []:
            if isinstance(item, dict):
                out.append({k: str(item.get(k) or "") for k in keys})
            elif str(item).strip():
                out.append({keys[0]: str(item), **{k: "" for k in keys[1:]}})
        return out

    sentiment = data.get("sentiment") if isinstance(
        data.get("sentiment"), dict) else {}
    try:
        score = max(-1.0, min(1.0, float(sentiment.get("score", 0))))
    except (TypeError, ValueError):
        score = 0.0
    return {
        "summary_ar": str(data.get("summary_ar") or ""),
        "summary_en": str(data.get("summary_en") or ""),
        "decisions": _dict_list(data.get("decisions"),
                                ("text_ar", "text_en")),
        "risks": _dict_list(data.get("risks"),
                            ("title_ar", "title_en", "explanation_ar",
                             "explanation_en", "severity")),
        "next_actions": _dict_list(data.get("next_actions"),
                                   ("title_ar", "title_en", "owner",
                                    "due_date")),
        "sentiment": {
            "label_ar": str(sentiment.get("label_ar") or "محايدة"),
            "label_en": str(sentiment.get("label_en") or "neutral"),
            "score": round(score, 2),
            "energy_ar": str(sentiment.get("energy_ar") or "متوسطة"),
            "energy_en": str(sentiment.get("energy_en") or "medium"),
        },
    }


def meeting_insights(settings: Settings, store: Store,
                     meeting: dict[str, Any], lang: str) -> dict[str, Any]:
    """Insight cards; Gemini when a key is set, deterministic otherwise.
    ``lang`` (ar|en|both) blanks the other language's fields."""
    data = _gemini_insights(settings, store, meeting) \
        if settings.GEMINI_API_KEY.strip() else None
    ai_used = data is not None
    if data is None:
        data = deterministic_insights(store, meeting)
    if lang == "ar":
        data["summary_en"] = ""
        for group in ("decisions", "risks", "next_actions"):
            for item in data[group]:
                for key in list(item):
                    if key.endswith("_en"):
                        item[key] = ""
        data["sentiment"]["label_en"] = ""
        data["sentiment"]["energy_en"] = ""
    elif lang == "en":
        data["summary_ar"] = ""
        for group in ("decisions", "risks", "next_actions"):
            for item in data[group]:
                for key in list(item):
                    if key.endswith("_ar"):
                        # Keep the original text visible if no English
                        # version exists (deterministic fallback).
                        if not item.get(key[:-3] + "_en"):
                            item[key[:-3] + "_en"] = item[key]
                        item[key] = ""
        data["sentiment"]["label_ar"] = ""
        data["sentiment"]["energy_ar"] = ""
    cards = [
        {"type": "summary", "title_ar": "الملخص", "title_en": "Summary",
         "body_ar": data["summary_ar"], "body_en": data["summary_en"]},
        {"type": "decisions", "title_ar": "القرارات",
         "title_en": "Decisions",
         "body_ar": "\n".join(d["text_ar"] for d in data["decisions"]),
         "body_en": "\n".join(d["text_en"] for d in data["decisions"])},
        {"type": "risks", "title_ar": "المخاطر", "title_en": "Risks",
         "body_ar": "\n".join(
             f"{r['title_ar']} — {r['explanation_ar']}".strip(" —")
             for r in data["risks"]),
         "body_en": "\n".join(
             f"{r['title_en']} — {r['explanation_en']}".strip(" —")
             for r in data["risks"])},
        {"type": "next_actions", "title_ar": "الخطوات التالية",
         "title_en": "Next actions",
         "body_ar": "\n".join(a["title_ar"] for a in data["next_actions"]),
         "body_en": "\n".join(a["title_en"] for a in data["next_actions"])},
        {"type": "sentiment", "title_ar": "الأجواء والطاقة",
         "title_en": "Sentiment & energy",
         "body_ar": f"{data['sentiment']['label_ar']} / "
                    f"{data['sentiment']['energy_ar']}",
         "body_en": f"{data['sentiment']['label_en']} / "
                    f"{data['sentiment']['energy_en']}"},
    ]
    if lang == "ar":
        for card in cards:
            card["title_en"] = card["body_en"] = ""
    elif lang == "en":
        for card in cards:
            card["title_ar"] = card["body_ar"] = ""
    return {"meeting_id": str(meeting.get("id", "")), "lang": lang,
            "ai_used": ai_used,
            "model": settings.gemini_model if ai_used else "",
            **data, "cards": cards,
            "message_ar": ("رؤى مولّدة بـ Gemini." if ai_used else
                           "رؤى حتمية من بيانات الاجتماع والمهام "
                           "(لا مفتاح Gemini مهيأ أو تعذر الوصول إليه).")}


# ------------------------------------------------------------ Google Chat

def notify_chat(settings: Settings, text: str,
                store: Store | None = None) -> dict[str, Any]:
    """Send a card+text to the Google Chat incoming webhook. Unset URL =
    test mode: logged only, nothing sent. Never raises, never returns
    the webhook URL (it embeds a key)."""
    text = str(text or "").strip()[:3500] or "رسالة اختبار من مُنجِز."
    entry: dict[str, Any] = {"time": _now_iso(), "text": text[:500],
                             "test_mode": not settings.chat_configured,
                             "sent": False, "status_code": None,
                             "error": ""}
    if settings.chat_configured:
        payload = {
            "text": text,
            "cardsV2": [{
                "cardId": "munjiz-notify",
                "card": {
                    "header": {"title": "مُنجِز",
                               "subtitle": "نظام إدارة الالتزامات والقرارات"},
                    "sections": [{"widgets": [
                        {"textParagraph": {"text": text}}]}],
                },
            }],
        }
        try:
            response = httpx.post(settings.GOOGLE_CHAT_WEBHOOK_URL.strip(),
                                  json=payload, timeout=10.0)
            entry["status_code"] = response.status_code
            entry["sent"] = response.status_code < 400
            if not entry["sent"]:
                entry["error"] = f"HTTP {response.status_code}"
        except Exception as exc:  # log, never fail the caller
            entry["error"] = type(exc).__name__
    if store is not None:
        with store.lock:
            store.chat_log.append(entry)
            store.chat_log = store.chat_log[-200:]
    return {"ok": entry["sent"] or entry["test_mode"],
            "sent": entry["sent"], "test_mode": entry["test_mode"],
            "logged": store is not None,
            "status_code": entry["status_code"], "error": entry["error"],
            "message_ar": (
                "وضع الاختبار: لم يُرسل شيء؛ سُجلت الرسالة فقط. عيّن "
                "GOOGLE_CHAT_WEBHOOK_URL للإرسال الفعلي."
                if entry["test_mode"] else
                "أُرسلت الرسالة إلى Google Chat." if entry["sent"] else
                "فشل الإرسال إلى Google Chat؛ تحقق من رابط الويب هوك.")}


# ------------------------------------------------------------ sheet sync

def add_sync_log(store: Store, kind: str,
                 details: dict[str, Any]) -> dict[str, Any]:
    entry = {"time": _now_iso(), "kind": kind, **details}
    with store.lock:
        store.sync_log.append(entry)
        store.sync_log = store.sync_log[-200:]
    return entry


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed_date = parse_date(text)
        if parsed_date is None:
            return None
        parsed = datetime(parsed_date.year, parsed_date.month,
                          parsed_date.day)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def apply_sheet_edits(store: Store, rows: list[dict[str, Any]]
                      ) -> dict[str, Any]:
    """Last-writer-wins: a row applies only when its updated_at is
    strictly newer than the task's. Every applied row is audited."""
    applied_ids: list[str] = []
    conflicts: list[dict[str, Any]] = []
    skipped = 0
    for row in rows:
        task_id = str(row.get("id") or "").strip()
        editor = str(row.get("editor") or "").strip() or "Google Sheets"
        task = store.tasks.get(task_id)
        if task is None:
            skipped += 1
            conflicts.append({"id": task_id, "reason": "unknown_task",
                              "message_ar": "مهمة غير موجودة في مُنجِز."})
            continue
        row_ts = _parse_timestamp(row.get("updated_at"))
        if row_ts is None:
            skipped += 1
            conflicts.append({"id": task_id,
                              "reason": "missing_updated_at",
                              "message_ar": "لا يوجد updated_at صالح في الصف؛ "
                                            "تُركت المهمة كما هي."})
            continue
        task_ts = _parse_timestamp(task.get("updated_at"))
        if task_ts is not None and row_ts <= task_ts:
            skipped += 1
            conflicts.append({
                "id": task_id, "reason": "stale",
                "row_updated_at": str(row.get("updated_at")),
                "task_updated_at": str(task.get("updated_at") or ""),
                "message_ar": "نسخة مُنجِز أحدث أو مساوية؛ لم يُطبق التعديل."})
            continue
        changes: dict[str, Any] = {}
        invalid = ""
        if row.get("title") is not None and str(row["title"]).strip():
            changes["title"] = str(row["title"]).strip()[:300]
        if row.get("owner") is not None:
            changes["owner"] = str(row["owner"]).strip()[:160]
        if row.get("status") is not None and str(row["status"]).strip():
            changes["status"] = normalize_status(row["status"])
        if row.get("priority") is not None and str(row["priority"]).strip():
            changes["priority"] = normalize_priority(row["priority"])
        if row.get("due_date") is not None:
            due = str(row["due_date"]).strip()
            parsed_due = parse_date(due)
            if due and parsed_due is None:
                invalid = "due_date"
            else:
                changes["due_date"] = parsed_due.isoformat() if parsed_due else ""
        if invalid:
            skipped += 1
            conflicts.append({"id": task_id, "reason": f"invalid_{invalid}",
                              "message_ar": "تاريخ استحقاق غير صالح في الصف."})
            continue
        with store.lock:
            task.update(changes)
            if changes.get("status") == "منجزة":
                task["completed_at"] = task.get("completed_at") or \
                    _today().isoformat()
            elif "status" in changes:
                task["completed_at"] = ""
            # Preserve the sheet timestamp so replays compare stale.
            task["updated_at"] = str(row["updated_at"]).strip()
        applied_ids.append(task_id)
        store.log_activity(task, "تعديل من Google Sheets", editor,
                           "، ".join(sorted(changes)) or "دون تغييرات")
        store.audit(actor=editor, role="", action="تعديل مهمة من الجدول",
                    target=task_id,
                    details="الحقول: " + ("، ".join(sorted(changes))
                                           or "لا شيء"))
    result = {"applied": len(applied_ids), "skipped": skipped,
              "conflicts": conflicts, "applied_ids": applied_ids}
    add_sync_log(store, "sheet-edit",
                 {"applied": result["applied"], "skipped": skipped,
                  "conflicts": len(conflicts)})
    return result


# ------------------------------------------------------------------ schemas

class InsightsIn(BaseModel):
    meeting_id: str = Field(min_length=1, max_length=64)
    lang: str = Field(default="both", max_length=8)


class MinutesDocIn(BaseModel):
    meeting_id: str = Field(min_length=1, max_length=64)


class DriveUploadIn(BaseModel):
    filename: str = Field(min_length=1, max_length=300)
    mime_type: str = Field(min_length=3, max_length=160)
    # 5 MB decoded ≈ 6.7 MB base64; route enforces the decoded cap.
    content_base64: str = Field(min_length=1, max_length=7_200_000)
    meeting_id: str = Field(default="", max_length=64)
    task_id: str = Field(default="", max_length=64)


class FormCreateIn(BaseModel):
    title: str = Field(default="", max_length=200)


class MeetImportIn(BaseModel):
    text: str = Field(min_length=1, max_length=500_000)
    title: str = Field(default="", max_length=300)
    environment: str = Field(default="", max_length=120)
    date: str = ""


class ChatTestIn(BaseModel):
    text: str = Field(default="", max_length=3500)


class SheetEditRowIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    status: str | None = Field(default=None, max_length=80)
    owner: str | None = Field(default=None, max_length=160)
    due_date: str | None = Field(default=None, max_length=40)
    priority: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, max_length=300)
    updated_at: str = Field(default="", max_length=64)
    editor: str = Field(default="", max_length=254)


class SheetEditIn(BaseModel):
    rows: list[SheetEditRowIn] = Field(default_factory=list, max_length=500)


# ------------------------------------------------------------------- routes

def register_wave3(app: FastAPI, *, settings: Settings, store: Store,
                   principal, writer, admin, audit, api_error, not_found,
                   weekly_payload) -> None:
    """Attach all wave-3 routes. Dependencies injected from main to keep
    the existing auth/audit/error contracts identical (sheet-edit is the
    exception: X-Sheet-Secret instead of Bearer)."""

    def meeting_or_404(meeting_id: str) -> dict[str, Any]:
        meeting = store.meetings.get(meeting_id)
        if meeting is None:
            raise not_found("الاجتماع")
        return meeting

    def webhook_or_503(action_ar: str) -> Any:
        if store.webhook is None:
            raise api_error(
                503, "Apps Script webhook is not configured.",
                f"{action_ar} غير متاح: اربط Apps Script أولًا "
                "(APPS_SCRIPT_WEBHOOK_URL + SYNC_TOKEN).",
                "WEBHOOK_NOT_CONFIGURED")
        return store.webhook

    def doc_result(result: dict[str, Any], message_ar: str) -> dict[str, Any]:
        doc_url = str(result.get("doc_url") or result.get("url")
                      or result.get("document_url") or "")
        return {"ok": True, "doc_url": doc_url, "url": doc_url,
                "document_id": str(result.get("document_id")
                                   or result.get("id") or ""),
                "message_ar": str(result.get("message_ar") or message_ar)}

    def doc_fallback(markdown: str, message_ar: str) -> JSONResponse:
        return JSONResponse(status_code=503, content={
            "ok": False, "error_code": "WEBHOOK_NOT_CONFIGURED",
            "detail": "Apps Script webhook unavailable; "
                      "fallback markdown returned.",
            "message_ar": message_ar, "fallback_markdown": markdown})

    # ---------------------------------------------------------- status
    @app.get("/api/v1/google/status")
    async def google_status(user: Principal = Depends(principal)
                            ) -> dict[str, Any]:
        webhook = store.webhook is not None
        via = "متصل عبر Apps Script" if webhook else "جاهز للتفعيل"
        return {
            "gemini_configured": bool(settings.GEMINI_API_KEY.strip()),
            "model": settings.gemini_model,
            "ai_studio_url": AI_STUDIO_URL,
            "notebooklm_url": NOTEBOOKLM_URL,
            "webhook_configured": webhook,
            "sheet_connected": webhook,
            # Drive/Docs/Tasks/Forms all run through the same Apps Script
            # webhook (owner account) — report that honestly, never
            # "unknown" while the webhook is configured.
            "drive_configured": webhook,
            "docs_configured": webhook,
            "tasks_configured": webhook,
            "google_tasks_configured": webhook,
            "forms_configured": webhook or bool(settings.GOOGLE_FORM_URL.strip()),
            "form_configured": webhook or bool(settings.GOOGLE_FORM_URL.strip()),
            "drive_status_ar": via, "docs_status_ar": via,
            "tasks_status_ar": via,
            "forms_status_ar": ("النموذج جاهز" if settings.GOOGLE_FORM_URL.strip()
                                else "جاهز للإنشاء عبر Apps Script" if webhook
                                else "جاهز للتفعيل"),
            "chat_configured": settings.chat_configured,
            "form_url": settings.GOOGLE_FORM_URL.strip(),
            "drive_folder_url": settings.GOOGLE_DRIVE_FOLDER_URL.strip(),
            "sheet_edit_configured": bool(settings.sheet_edit_secret),
            "last_sync_at": store.last_sync_at,
            "last_sync_error": store.last_sync_error,
            "message_ar": "حالة تكاملات Google.",
        }

    # ---------------------------------------------------------- insights
    @app.post("/api/v1/google/meeting-insights")
    async def google_meeting_insights(body: InsightsIn,
                                      user: Principal = Depends(writer)
                                      ) -> dict[str, Any]:
        lang = body.lang.strip().lower() or "both"
        if lang not in ("ar", "en", "both"):
            raise api_error(422, "lang must be ar, en or both.",
                            "اللغة يجب أن تكون ar أو en أو both.",
                            "VALIDATION_ERROR")
        meeting = meeting_or_404(body.meeting_id.strip())
        result = meeting_insights(settings, store, meeting, lang)
        audit(user, "رؤى اجتماع Google", body.meeting_id,
              f"اللغة: {lang}، ذكاء اصطناعي: "
              f"{'نعم' if result['ai_used'] else 'حتمي'}")
        return result

    # --------------------------------------------------- prompt library
    @app.get("/api/v1/google/prompt-library")
    async def google_prompt_library(user: Principal = Depends(principal)
                                    ) -> dict[str, Any]:
        return {"prompts": PROMPT_LIBRARY, "count": len(PROMPT_LIBRARY)}

    # --------------------------------------------------- NotebookLM pack
    @app.get("/api/v1/google/notebooklm-pack")
    async def google_notebooklm_pack(user: Principal = Depends(principal)
                                     ) -> Response:
        pack = notebooklm_pack(store)
        audit(user, "حزمة NotebookLM", "",
              f"اجتماعات: {len(store.meetings)}، مهام: {len(store.tasks)}")
        return Response(content=pack, media_type="application/zip",
                        headers={"Content-Disposition":
                                 'attachment; filename='
                                 '"munjiz-notebooklm-pack.zip"'})

    # ------------------------------------------------------------- Docs
    @app.post("/api/v1/google/docs/minutes")
    async def google_docs_minutes(body: MinutesDocIn,
                                  user: Principal = Depends(writer)
                                  ) -> Any:
        meeting = meeting_or_404(body.meeting_id.strip())
        markdown = minutes_markdown(store, meeting)
        if store.webhook is None:
            return doc_fallback(
                markdown,
                "إنشاء مستند Google Docs غير متاح دون ربط Apps Script؛ "
                "انسخ نص المحضر البديل والصقه في مستند جديد.")
        try:
            result = store.webhook.call(
                "create_minutes_doc", meeting=public_meeting(meeting),
                tasks=_meeting_tasks(store, str(meeting["id"])),
                decisions=_meeting_decisions(store, str(meeting["id"])),
                markdown=markdown)
        except WebhookError as exc:
            return doc_fallback(markdown, exc.message_ar)
        audit(user, "محضر Google Docs", body.meeting_id,
              str(result.get("doc_url") or result.get("url") or ""))
        return doc_result(result, "أُنشئ محضر الاجتماع في Google Docs.")

    @app.post("/api/v1/google/docs/weekly-report")
    async def google_docs_weekly(user: Principal = Depends(writer)
                                 ) -> Any:
        weekly = weekly_payload(store)
        markdown = weekly_markdown(weekly)
        if store.webhook is None:
            return doc_fallback(
                markdown,
                "إنشاء مستند Google Docs غير متاح دون ربط Apps Script؛ "
                "انسخ نص التقرير البديل والصقه في مستند جديد.")
        try:
            result = store.webhook.call(
                "create_weekly_report_doc", report=weekly,
                markdown=markdown)
        except WebhookError as exc:
            return doc_fallback(markdown, exc.message_ar)
        audit(user, "تقرير أسبوعي Google Docs", "",
              str(result.get("doc_url") or result.get("url") or ""))
        return doc_result(result, "أُنشئ التقرير الأسبوعي في Google Docs.")

    # ------------------------------------------------------------ Drive
    @app.post("/api/v1/google/drive/upload")
    async def google_drive_upload(body: DriveUploadIn,
                                  user: Principal = Depends(writer)
                                  ) -> dict[str, Any]:
        mime = body.mime_type.strip().lower().split(";")[0].strip()
        if mime not in DRIVE_MIME_ALLOWLIST:
            raise api_error(422, "Mime type not allowed.",
                            "نوع الملف غير مسموح به للرفع إلى Drive.",
                            "VALIDATION_ERROR")
        filename = re.sub(r"[\\/:*?\"<>|]+", "_",
                          body.filename.strip().split("/")[-1]
                          .split("\\")[-1])[:200] or "munjiz-file"
        meeting = meeting_or_404(body.meeting_id.strip()) \
            if body.meeting_id.strip() else None
        task = None
        if body.task_id.strip():
            task = store.tasks.get(body.task_id.strip())
            if task is None:
                raise not_found("المهمة")
        encoded = body.content_base64.strip()
        if encoded.startswith("data:") and "," in encoded:
            encoded = encoded.split(",", 1)[1]
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise api_error(422, "Invalid base64 content.",
                            "بيانات الملف غير صالحة (base64).",
                            "VALIDATION_ERROR") from exc
        if not content:
            raise api_error(422, "Empty file.", "الملف فارغ.",
                            "VALIDATION_ERROR")
        if len(content) > DRIVE_MAX_BYTES:
            raise api_error(413, "File exceeds 5 MB.",
                            "حجم الملف أكبر من 5 ميغابايت؛ اضغطه أو "
                            "ارفعه مباشرة إلى Drive وشارك رابطه.",
                            "PAYLOAD_TOO_LARGE")
        webhook = webhook_or_503("الرفع إلى Google Drive")
        result = webhook.call(
            "drive_upload", filename=filename, mime_type=mime,
            content_base64=base64.b64encode(content).decode(),
            size=len(content), meeting_id=body.meeting_id.strip(),
            task_id=body.task_id.strip())
        file_url = str(result.get("url") or result.get("file_url")
                       or result.get("webViewLink") or "")
        file_id = str(result.get("file_id") or result.get("id") or "")
        attachment = {"url": file_url, "label": filename,
                      "kind": "Google Drive", "host": "drive.google.com",
                      "file_id": file_id}
        attached_to = ""
        if file_url and (meeting is not None or task is not None):
            target = task if task is not None else meeting
            assert target is not None
            with store.lock:
                attachments = _as_json_list(target.get("attachments"))
                attachments.append(attachment)
                target["attachments"] = attachments
                target["updated_at"] = _now_iso()
            if task is not None:
                store.push_tasks([task])
                attached_to = f"task:{task['id']}"
            else:
                assert meeting is not None
                store.push_meetings([meeting])
                attached_to = f"meeting:{meeting['id']}"
        audit(user, "رفع ملف Drive", filename,
              f"الحجم: {len(content)} بايت، أُرفق بـ: {attached_to or '—'}")
        return {"ok": True, "filename": filename, "mime_type": mime,
                "size": len(content), "file_id": file_id, "url": file_url,
                "attached_to": attached_to,
                "message_ar": "رُفع الملف إلى Google Drive."
                + (" وأُرفق رابطه." if attached_to else "")}

    @app.get("/api/v1/google/drive/files")
    async def google_drive_files(user: Principal = Depends(principal)
                                 ) -> dict[str, Any]:
        if store.webhook is None:
            return {"files": [], "configured": False,
                    "drive_folder_url":
                        settings.GOOGLE_DRIVE_FOLDER_URL.strip(),
                    "note_ar": "اربط Apps Script لعرض ملفات Drive هنا."}
        try:
            result = store.webhook.call("drive_list")
        except WebhookError as exc:
            return {"files": [], "configured": True, "error": True,
                    "drive_folder_url":
                        settings.GOOGLE_DRIVE_FOLDER_URL.strip(),
                    "note_ar": exc.message_ar}
        files = result.get("files") if isinstance(
            result.get("files"), list) else []
        return {"files": files, "configured": True,
                "drive_folder_url": settings.GOOGLE_DRIVE_FOLDER_URL.strip(),
                "note_ar": ""}

    # ------------------------------------------------------------ Forms
    @app.post("/api/v1/google/forms/create")
    async def google_forms_create(body: FormCreateIn | None = None,
                                  user: Principal = Depends(writer)
                                  ) -> dict[str, Any]:
        webhook = webhook_or_503("إنشاء نموذج Google Forms")
        result = webhook.call(
            "create_intake_form",
            title=(body.title.strip() if body else "")
            or "مُنجِز — إدخال مهمة / طلب")
        form_url = str(result.get("form_url") or result.get("url")
                       or result.get("published_url") or "")
        edit_url = str(result.get("edit_url") or "")
        audit(user, "إنشاء نموذج Forms", form_url)
        return {"ok": True, "form_url": form_url, "edit_url": edit_url,
                "message_ar": "أُنشئ نموذج الإدخال في Google Forms."}

    @app.get("/api/v1/google/forms/config")
    async def google_forms_config(user: Principal = Depends(principal)
                                  ) -> dict[str, Any]:
        env_url = settings.GOOGLE_FORM_URL.strip()
        if env_url:
            return {"form_url": env_url, "edit_url": "",
                    "configured": True, "source": "env", "note_ar": ""}
        if store.webhook is not None:
            try:
                result = store.webhook.call("get_intake_form")
                form_url = str(result.get("form_url")
                               or result.get("url") or "")
                return {"form_url": form_url,
                        "edit_url": str(result.get("edit_url") or ""),
                        "configured": bool(form_url), "source": "webhook",
                        "note_ar": "" if form_url else
                        "لا نموذج إدخال بعد؛ أنشئه من زر «إنشاء نموذج»."}
            except WebhookError as exc:
                return {"form_url": "", "edit_url": "",
                        "configured": False, "source": "webhook",
                        "note_ar": exc.message_ar}
        return {"form_url": "", "edit_url": "", "configured": False,
                "source": "none",
                "note_ar": "عيّن GOOGLE_FORM_URL أو اربط Apps Script "
                           "لإنشاء نموذج الإدخال."}

    # ------------------------------------------------------ Google Tasks
    @app.post("/api/v1/google/tasks/sync")
    async def google_tasks_sync(user: Principal = Depends(writer)
                                ) -> Any:
        open_tasks = [public_task(t) for t in store.tasks.values()
                      if normalize_status(t.get("status"))
                      not in ("منجزة", "ملغاة")]
        if store.webhook is None:
            return JSONResponse(status_code=503, content={
                "ok": False, "error_code": "WEBHOOK_NOT_CONFIGURED",
                "detail": "Apps Script webhook is not configured.",
                "message_ar": "مزامنة Google Tasks غير متاحة دون ربط "
                              "Apps Script.",
                "enable_step_ar": GOOGLE_TASKS_ENABLE_AR,
                "tasks_considered": len(open_tasks)})
        try:
            result = store.webhook.call("sync_google_tasks",
                                        tasks=open_tasks)
        except WebhookError as exc:
            return JSONResponse(status_code=502, content={
                "ok": False, "error_code": "WEBHOOK_ERROR",
                "detail": exc.message, "message_ar": exc.message_ar,
                "enable_step_ar": GOOGLE_TASKS_ENABLE_AR,
                "tasks_considered": len(open_tasks)})
        audit(user, "مزامنة Google Tasks", "",
              f"مهام مفتوحة: {len(open_tasks)}، "
              f"أُنشئ: {result.get('created', '—')}")
        return {"ok": True, "tasks_considered": len(open_tasks),
                **{k: v for k, v in result.items() if k != "ok"},
                "message_ar": str(result.get("message_ar")
                                  or "زُومنت المهام المفتوحة مع Google Tasks.")}

    # ------------------------------------------------------ Meet import
    @app.post("/api/v1/google/meet/import", status_code=201)
    async def google_meet_import(body: MeetImportIn,
                                 user: Principal = Depends(writer)
                                 ) -> dict[str, Any]:
        parsed = parse_meet_transcript(body.text)
        if not parsed["transcript"].strip():
            raise api_error(422, "Meet transcript is empty.",
                            "نص تفريغ Meet فارغ بعد التحليل؛ الصق النص "
                            "كاملًا من مستند التفريغ.",
                            "VALIDATION_ERROR")
        meeting_date = parse_date(body.date) or _today()
        participants = list(parsed["speakers"]) + [
            p["name"] for p in store.people.values()
            if p.get("name") and p["name"] not in parsed["speakers"]]
        result = analyze_transcript(
            settings, parsed["transcript"], meeting_date=meeting_date,
            participants=participants,
            environment=body.environment.strip())
        title = body.title.strip() or \
            f"اجتماع Google Meet — {meeting_date.isoformat()}"
        with store.lock:
            meeting = {
                "id": store.next_meeting_id(), "title": title,
                "date": meeting_date.isoformat(),
                "environment": body.environment.strip(),
                "participants": list(parsed["speakers"]),
                "transcript": parsed["transcript"],
                "summary": result["summary"],
                "decisions": result["decisions"],
                "risks": result["risks"], "status": "مسودة",
                "ai_used": result["ai_used"], "model": result["model"],
                "proposed_tasks": result["tasks"],
                "created_at": _today().isoformat(),
                "updated_at": _today().isoformat(), "approved_at": "",
                "source": "Google Meet", "calendar_event_id": "",
                "attachments": [],
            }
            store.meetings[meeting["id"]] = meeting
        store.push_meetings([meeting])
        audit(user, "استيراد تفريغ Meet", meeting["id"],
              f"متحدثون: {len(parsed['speakers'])}، "
              f"مسودات مهام: {len(result['tasks'])}")
        return {"meeting": public_meeting(meeting),
                "meeting_id": meeting["id"], "saved": True,
                "status": "مسودة", "transcript": parsed["transcript"],
                "speakers": parsed["speakers"],
                "segments": parsed["segments"],
                "summary": result["summary"],
                "decisions": result["decisions"],
                "risks": result["risks"], "tasks": result["tasks"],
                "ai_used": result["ai_used"], "model": result["model"],
                "message_ar": "حُفظ الاجتماع مسودة؛ راجع المهام المقترحة "
                              "ثم اعتمدها لإنشاء المهام."}

    # ------------------------------------------------------------- Chat
    @app.post("/api/v1/google/chat/test")
    async def google_chat_test(body: ChatTestIn | None = None,
                               user: Principal = Depends(writer)
                               ) -> Any:
        text = (body.text.strip() if body else "") or \
            "رسالة اختبار من مُنجِز: تكامل Google Chat يعمل."
        result = notify_chat(settings, text, store)
        audit(user, "اختبار Google Chat", "",
              f"أُرسل: {result['sent']}، اختبار: {result['test_mode']}")
        if not result["ok"]:
            return JSONResponse(status_code=502, content=result)
        return result

    # ------------------------------------------------------------- sync
    @app.post("/api/v1/sync/sheet-edit")
    async def sync_sheet_edit(body: SheetEditIn, request: Request
                              ) -> dict[str, Any]:
        expected = settings.sheet_edit_secret
        if not expected:
            raise api_error(
                503, "Sheet-edit secret is not configured.",
                "مزامنة تعديلات الجدول غير مهيأة: عيّن SHEET_EDIT_SECRET "
                "(أو SYNC_TOKEN) في الخادم وفي Apps Script.",
                "SHEET_EDIT_NOT_CONFIGURED")
        provided = request.headers.get("x-sheet-secret", "")
        if not provided or not hmac.compare_digest(provided, expected):
            raise api_error(401, "Invalid X-Sheet-Secret header.",
                            "سر مزامنة الجدول غير صحيح؛ رُفض التعديل.",
                            "UNAUTHORIZED")
        result = apply_sheet_edits(
            store, [row.model_dump() for row in body.rows])
        return {**result,
                "message_ar": f"طُبق {result['applied']} تعديل، "
                              f"وتُخطي {result['skipped']}."}

    @app.get("/api/v1/sync/log")
    async def sync_log(limit: int = 100,
                       user: Principal = Depends(principal)
                       ) -> dict[str, Any]:
        entries = list(reversed(store.sync_log))[:max(1, min(limit, 500))]
        return {"entries": entries, "count": len(entries),
                "last_sync_at": store.last_sync_at,
                "last_sync_error": store.last_sync_error}

    @app.post("/api/v1/sync/manual")
    async def sync_manual(user: Principal = Depends(admin)
                          ) -> dict[str, Any]:
        if store.webhook is None:
            entry = add_sync_log(store, "manual",
                                 {"synced": False, "demo": True})
            return {"synced": False, "demo": True, "log": entry,
                    "message_ar": "لا مزامنة في الوضع التجريبي؛ اربط "
                                  "Apps Script للمزامنة مع Google Sheets."}
        pulled = store.pull_all()
        pushed = store.push_all()
        entry = add_sync_log(store, "manual",
                             {"synced": True, "pulled": pulled,
                              "pushed": pushed})
        audit(user, "مزامنة يدوية", "", f"سحب: {pulled}، دفع: {pushed}")
        return {"synced": True, "pulled": pulled, "pushed": pushed,
                "log": entry,
                "message_ar": "اكتملت المزامنة مع Google Sheets."}
