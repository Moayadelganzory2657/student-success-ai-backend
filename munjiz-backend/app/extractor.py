"""Meeting analysis: Gemini structured extraction + deterministic fallback.

Pipeline (plan §10): clean transcript -> structured JSON extraction
(summary / decisions / tasks[title,owner,due_date,priority,environment] /
risks) -> strict schema validation -> human review before approval.
Relative dates («الخميس»، «غدًا»، «خلال أسبوع») resolve against the meeting
date. When GEMINI_API_KEY is unset or Gemini fails, a deterministic Arabic
rule extractor runs instead, so the workflow never stalls (safe fallback).
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.config import Settings

PRIORITIES = ("عالية", "متوسطة", "منخفضة")
_PRIORITY_ALIASES = {
    "عالية": "عالية", "عالي": "عالية", "عاجل": "عالية", "عاجلة": "عالية",
    "high": "عالية", "urgent": "عالية",
    "متوسطة": "متوسطة", "متوسط": "متوسطة", "medium": "متوسطة", "normal": "متوسطة",
    "منخفضة": "منخفضة", "منخفض": "منخفضة", "low": "منخفضة",
}

WEEKDAYS_AR = {  # Python weekday(): Mon=0 .. Sun=6
    "الاثنين": 0, "الإثنين": 0, "الثلاثاء": 1, "الأربعاء": 2, "الاربعاء": 2,
    "الخميس": 3, "الجمعة": 4, "السبت": 5, "الأحد": 6, "الاحد": 6,
}
_NUMBER_WORDS = {"يوم": 1, "يومين": 2, "يومان": 2, "ثلاثة": 3, "ثلاث": 3,
                 "أربعة": 4, "اربعة": 4, "خمسة": 5, "خمس": 5, "ستة": 6,
                 "سبعة": 7, "عشرة": 10, "عشر": 10}


def normalize_priority(value: Any) -> str:
    return _PRIORITY_ALIASES.get(str(value or "").strip().lower(), "متوسطة")


def parse_due_date(text: str, meeting_date: date) -> date | None:
    """Resolve an Arabic/ISO date mention relative to the meeting date."""
    t = str(text or "")
    m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", t)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            pass
    if re.search(r"بعد\s+غد", t):
        return meeting_date + timedelta(days=2)
    if re.search(r"غدًا|غدا|بكرة|بكره", t):
        return meeting_date + timedelta(days=1)
    if re.search(r"\bاليوم\b", t):
        return meeting_date
    m = re.search(r"خلال\s+(\d+)\s*(?:أيام|ايام|يوم)", t)
    if m:
        return meeting_date + timedelta(days=int(m.group(1)))
    m = re.search(r"خلال\s+(\S+)\s+(?:أيام|ايام)", t)
    if m and m.group(1) in _NUMBER_WORDS:
        return meeting_date + timedelta(days=_NUMBER_WORDS[m.group(1)])
    if re.search(r"خلال\s+(?:أسبوع|اسبوع)|بعد\s+(?:أسبوع|اسبوع)", t):
        return meeting_date + timedelta(days=7)
    if re.search(r"خلال\s+يومين|بعد\s+يومين|بيومين", t):
        return meeting_date + timedelta(days=2)
    if re.search(r"نهاية\s+(?:الأسبوع|الاسبوع)", t):
        return _next_weekday(meeting_date, WEEKDAYS_AR["الخميس"])
    if re.search(r"نهاية\s+الشهر", t):
        nxt = (meeting_date.replace(day=28) + timedelta(days=4)).replace(day=1)
        return nxt - timedelta(days=1)
    for name, weekday in WEEKDAYS_AR.items():
        if name in t:
            return _next_weekday(meeting_date, weekday)
    if re.search(r"الاجتماع\s+القادم|الأسبوع\s+القادم|الاسبوع\s+القادم", t):
        return meeting_date + timedelta(days=7)
    return None


def _next_weekday(base: date, weekday: int) -> date:
    """Next occurrence strictly after base (الخميس said on Thursday = +7)."""
    delta = (weekday - base.weekday()) % 7
    return base + timedelta(days=delta or 7)


def _priority_from_text(text: str) -> str:
    if re.search(r"عاجل|فوري|حرج|أولوية\s+قصوى|مهمة?\b|هام", text):
        return "عالية"
    if re.search(r"منخفض|لاحقًا|لاحقا|غير\s+مستعجل", text):
        return "منخفضة"
    return "متوسطة"


_DATE_PHRASES = re.compile(
    r"(قبل|بحلول|في|يوم)?\s*(الخميس|الجمعة|السبت|الأحد|الاحد|الاثنين|الإثنين|"
    r"الثلاثاء|الأربعاء|الاربعاء)(\s+القادم)?|غدًا|غدا|بعد\s+غد|خلال\s+\S+(\s+\S+)?|"
    r"نهاية\s+(الأسبوع|الاسبوع|الشهر)|بتاريخ\s+\S+|\b20\d{2}-\d{1,2}-\d{1,2}\b|"
    r"وهذا\s+عاجل|وهي\s+مهمة|وهو\s+مهم|،?\s*عاجل\b|،?\s*مهمة?\b|بيومين|بعد\s+يومين")


def _clean_title(raw: str) -> str:
    title = str(raw or "").strip(" .،؛:：-")
    title = _DATE_PHRASES.sub(" ", title)
    title = re.sub(r"^(أن|ان|بـ|ب)\s+", "", title.strip())
    title = " ".join(title.split()).strip(" .،؛:：-")
    if title:
        title = title[0].upper() + title[1:] if title[0].isascii() else title
    return title[:180]


def _split_lines(transcript: str) -> list[tuple[str, str]]:
    """[(speaker, text)] — speaker from a leading «الاسم:» prefix if present."""
    out: list[tuple[str, str]] = []
    for raw in str(transcript or "").splitlines():
        line = raw.strip(" -*•\t")
        if not line:
            continue
        m = re.match(r"^([^:：]{2,40})[:：]\s*(.+)$", line)
        if m and not re.search(r"\d", m.group(1)):
            out.append((m.group(1).strip(), m.group(2).strip()))
        else:
            out.append(("", line))
    return out


_DECISION_RE = re.compile(
    r"(?:^|[.،؛]\s*)(?:قرار|تقرر|اتفقنا(?:\s+على)?|تم\s+الاتفاق(?:\s+على)?|"
    r"اعتمدنا|تم\s+اعتماد)\s*[:：]?\s*(?:أن\s+|على\s+أن\s+)?(.+)")
_RISK_RE = re.compile(r"خطر|عائق|قد\s+يتأخر|قد\s+يؤجل|تأخير|نقص|غير\s+مكتمل|"
                      r"ملاحظة\s+رقابية|يعرض\s+الجهة")
_TASK_PATTERNS = [
    # المسؤول: سارة العتيبي عن إرسال ...
    re.compile(r"(?:المسؤول|مسؤول)\s*[:：]\s*(.+?)\s+عن\s+(.+)"),
    # سارة العتيبي مسؤولة عن إرسال ...
    re.compile(r"^(.+?)\s+مسؤول(?:ة)?\s+عن\s+(.+)"),
    # على نورة القحطاني أن تجهز ...
    re.compile(r"^على\s+(.+?)\s+أن\s+(.+)"),
    # يتولى/تتولى خالد الشمري طلب ... (rest split by known-name matching)
    re.compile(r"^(?:يتولى|تتولى|سيتولى|ستتولى)\s+(.+)"),
    # يُكلَّف/تُكلَّف فهد الدوسري بـ...
    re.compile(r"^(?:يُكلَّف|تُكلَّف|يكلف|تكلف|تكليف)\s+(.+)"),
    # المطلوب من عمر الحربي إرسال ...
    re.compile(r"^المطلوب\s+من\s+(.+?)\s+(.+)"),
]
_SELF_RE = re.compile(r"^(?:سأتولى|أتولى|سأقوم\s+بـ?|أقوم\s+بـ?)\s+(.+)")
# Owner captured by يتولى pattern may swallow title words; trim to a known
# name when participants are known, else keep at most 3 words.
def _trim_owner(owner: str, known_names: list[str]) -> tuple[str, str]:
    owner = owner.strip(" .،؛:：")
    for name in sorted(known_names, key=len, reverse=True):
        if owner.startswith(name):
            return name, owner[len(name):].strip()
    words = owner.split()
    if len(words) > 3:
        return " ".join(words[:3]), " ".join(words[3:])
    return owner, ""


def fallback_extract(transcript: str, *, meeting_date: date,
                     participants: list[str] | None = None,
                     environment: str = "") -> dict[str, Any]:
    """Deterministic Arabic extractor (no AI). Returns the analyze shape."""
    known = [p.strip() for p in (participants or []) if str(p).strip()]
    decisions: list[str] = []
    risks: list[str] = []
    tasks: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    for speaker, text in _split_lines(transcript):
        for sentence in re.split(r"(?<=[.。])\s+", text):
            s = sentence.strip(" .")
            if not s:
                continue
            dec = _DECISION_RE.search(s)
            if dec:
                cleaned = _clean_title(dec.group(1))
                if cleaned and cleaned not in decisions:
                    decisions.append(cleaned)
                continue
            if _RISK_RE.search(s):
                risk = _clean_title(re.sub(r"^خطر\s*[:：]\s*", "", s))
                if risk and risk not in risks:
                    risks.append(risk)
                # A risk line can still carry a task; fall through.
            owner, title_raw = "", ""
            self_m = _SELF_RE.match(s)
            if self_m and speaker:
                owner, title_raw = speaker, self_m.group(1)
            else:
                for pattern in _TASK_PATTERNS:
                    m = pattern.match(s)
                    if m:
                        if len(m.groups()) == 1:
                            # «يتولى <الاسم> <المهمة>»: split by known name,
                            # else assume a two-word owner name.
                            rest = m.group(1).strip()
                            owner, title_raw = "", rest
                            for name in sorted(known, key=len, reverse=True):
                                if rest.startswith(name):
                                    owner = name
                                    title_raw = rest[len(name):].strip(" بـ")
                                    break
                            if not owner:
                                words = rest.split()
                                owner = " ".join(words[:2])
                                title_raw = " ".join(words[2:]).strip(" بـ")
                        else:
                            owner, extra = _trim_owner(m.group(1), known)
                            title_raw = (extra + " " + m.group(2)).strip()
                        break
            if not title_raw:
                continue
            title = _clean_title(title_raw)
            if len(title) < 4 or title in seen_titles:
                continue
            seen_titles.add(title)
            due = parse_due_date(s, meeting_date)
            tasks.append({
                "title": title,
                "owner": owner,
                "due_date": (due or (meeting_date + timedelta(days=7))).isoformat(),
                "priority": _priority_from_text(s),
                "environment": environment,
                "needs_completion": not owner or due is None,
            })

    if decisions:
        summary = ("خلص الاجتماع إلى قرارات أبرزها: " + "؛ ".join(decisions[:3])
                   + f". واستُخرجت {len(tasks)} مهمة بمسؤولين ومواعيد للمتابعة.")
    elif tasks:
        summary = (f"ناقش الاجتماع {len(tasks)} مهمة موزعة على المسؤولين "
                   "بمواعيد محددة للمتابعة حتى الإغلاق.")
    else:
        summary = "لم تُستخرج قرارات أو مهام واضحة من النص؛ راجع النص أو أضف المهام يدويًا."
    return {"summary": summary, "decisions": decisions[:20],
            "tasks": tasks[:30], "risks": risks[:20],
            "ai_used": False, "model": "fallback-deterministic"}


# ------------------------------------------------------------------- Gemini

class _GeminiTask(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    owner: str = Field(default="", max_length=120)
    due_date: str = ""
    priority: str = "متوسطة"
    environment: str = ""

    @field_validator("priority", mode="before")
    @classmethod
    def _norm_priority(cls, v: Any) -> str:
        return normalize_priority(v)

    @field_validator("due_date", mode="before")
    @classmethod
    def _norm_due(cls, v: Any) -> str:
        text = str(v or "").strip()
        return text if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", text) else ""


class _GeminiAnalysis(BaseModel):
    summary: str = Field(default="", max_length=4000)
    decisions: list[str] = Field(default_factory=list, max_length=30)
    tasks: list[_GeminiTask] = Field(default_factory=list, max_length=40)
    risks: list[str] = Field(default_factory=list, max_length=30)


def _gemini_prompt(transcript: str, *, meeting_date: date,
                   participants: list[str], environment: str) -> str:
    return (
        "أنت مساعد عمليات إدارية عربي في نظام «مُنجِز». حلّل نص الاجتماع التالي "
        "واستخرج منه JSON فقط دون أي شرح، بالشكل الدقيق:\n"
        '{"summary": "ملخص تنفيذي بالعربية", "decisions": ["قرار"], '
        '"tasks": [{"title": "عنوان المهمة", "owner": "اسم المسؤول", '
        '"due_date": "YYYY-MM-DD", "priority": "عالية|متوسطة|منخفضة", '
        '"environment": "البيئة"}], "risks": ["خطر أو عائق"]}\n'
        f"تاريخ الاجتماع: {meeting_date.isoformat()} — حوّل المواعيد النسبية "
        "(الخميس، غدًا، خلال أسبوع) إلى تواريخ فعلية بهذا التاريخ مرجعًا. "
        f"الحضور: {'، '.join(participants) or 'غير مذكورين'}. "
        f"البيئة: {environment or 'غير محددة'}. "
        "لا تخترع مهام أو أسماء غير موجودة في النص. مهمة بلا مسؤول واضح اترك "
        "owner فارغًا. الأولوية عالية عند عاجل/مهم.\n\nنص الاجتماع:\n"
        + transcript[:24000]
    )


def gemini_extract(settings: Settings, transcript: str, *, meeting_date: date,
                   participants: list[str], environment: str) -> dict[str, Any] | None:
    """Return validated analysis or None (caller falls back). Never raises."""
    api_key = settings.GEMINI_API_KEY.strip()
    if not api_key:
        return None
    model = settings.gemini_model
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent")
    try:
        with httpx.Client(timeout=45.0) as client:
            response = client.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json={
                    "contents": [{"parts": [{"text": _gemini_prompt(
                        transcript, meeting_date=meeting_date,
                        participants=participants, environment=environment)}]}],
                    "generationConfig": {
                        "temperature": 0.2, "maxOutputTokens": 4096,
                        "responseMimeType": "application/json",
                    },
                },
            )
        if response.status_code >= 400:
            return None
        parts = response.json()["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
        parsed = _GeminiAnalysis.model_validate(json.loads(text))
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError,
            ValidationError):
        return None
    tasks = []
    for task in parsed.tasks:
        due = task.due_date or (meeting_date + timedelta(days=7)).isoformat()
        tasks.append({
            "title": _clean_title(task.title), "owner": task.owner.strip(),
            "due_date": due, "priority": task.priority,
            "environment": task.environment.strip() or environment,
            "needs_completion": not task.owner.strip() or not task.due_date,
        })
    return {
        "summary": parsed.summary.strip(),
        "decisions": [d.strip() for d in parsed.decisions if d.strip()][:20],
        "tasks": [t for t in tasks if t["title"]][:30],
        "risks": [r.strip() for r in parsed.risks if r.strip()][:20],
        "ai_used": True, "model": model,
    }


def analyze_transcript(settings: Settings, transcript: str, *, meeting_date: date,
                       participants: list[str] | None = None,
                       environment: str = "") -> dict[str, Any]:
    """Gemini when configured and valid; deterministic fallback otherwise."""
    participants = participants or []
    result = gemini_extract(settings, transcript, meeting_date=meeting_date,
                            participants=participants, environment=environment)
    if result and (result["tasks"] or result["decisions"]):
        return result
    return fallback_extract(transcript, meeting_date=meeting_date,
                            participants=participants, environment=environment)
