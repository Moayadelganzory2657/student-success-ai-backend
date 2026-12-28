"""Intelligence layer for مُنجِز: evaluation, workload, risk, scheduling,
notifications, data quality, search, backup and abstract helpers.

Everything here is transparent and rule-based (no invented statistics):
- Evaluation runs the real extractors live against a small hand-labelled
  gold set derived from the three seed transcripts (tasks actually
  assigned in the dialogue + the decisions stated in it).
- Workload / risk scores are documented weighted sums; every risk point
  is attributed to a named driver so the UI can explain the score.
- Scheduling / notifications / data-quality are deterministic rules.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.commitments import extended_evaluation
from app.config import Settings
from app.extractor import fallback_extract, gemini_extract, normalize_priority
from app.seed_data import EDU_TRANSCRIPT, GOV_TRANSCRIPT, SALES_TRANSCRIPT
from app.store import (Store, is_overdue, normalize_status, parse_date,
                       public_decision, public_meeting, public_person,
                       public_task)

OPEN_STATUSES = ("جديدة", "قيد التنفيذ", "متأخرة")
WEEKDAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة",
               "السبت", "الأحد"]  # Python weekday(): Mon=0 .. Sun=6


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_open(task: dict[str, Any]) -> bool:
    return normalize_status(task.get("status")) in OPEN_STATUSES


# ------------------------------------------------------------ text matching

_DIACRITICS = re.compile(r"[ً-ٰٟـ]")
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_CHAR_MAP = str.maketrans({
    "إ": "ا", "أ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
    "ؤ": "و", "ئ": "ي", "ء": "",
})
_STOPWORDS = {"في", "من", "الي", "إلى", "على", "عن", "ان", "أن", "ما", "لا",
              "هو", "هي", "مع", "بعد", "قبل", "عند", "لدى", "ذو", "ذات",
              "كل", "اي", "أي", "تم", "يتم", "كون", "بين", "لدى"}


def normalize_text(text: Any) -> str:
    """Arabic-aware normalization: strip diacritics/tatweel/punctuation,
    fold hamza/taa-marbuta/alef-maqsura variants, lowercase latin."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _DIACRITICS.sub("", t).translate(_CHAR_MAP)
    t = _PUNCT.sub(" ", t)
    return " ".join(t.lower().split())


def token_set(text: Any) -> set[str]:
    return {w for w in normalize_text(text).split()
            if len(w) >= 2 and w not in _STOPWORDS}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ---------------------------------------------------------------- evaluation

# Gold set: tasks actually assigned in each seed transcript (title keywords
# + owner) and the decisions stated verbatim in the dialogue. The two seed
# tasks that describe already-finished work mentioned in passing
# («جهزت عرضًا تقديميًا…», «جهزت قائمة…») are NOT gold tasks: nobody was
# assigned them in the meeting.
GOLD: list[dict[str, Any]] = [
    {
        "environment": "تعليم", "transcript": EDU_TRANSCRIPT,
        "participants": ["ريهام مالك", "سارة العتيبي", "خالد الشمري", "نورة القحطاني"],
        "tasks": [
            ("إرسال جدول الاختبارات المعتمد إلى الأقسام", "سارة العتيبي"),
            ("طلب ثلاثة عروض لصيانة التكييف ومقارنتها", "خالد الشمري"),
            ("تجهيز خطة القبول وقوائم الانتظار", "نورة القحطاني"),
            ("تحديث دليل أولياء الأمور بمواعيد الاختبارات", "سارة العتيبي"),
            ("حجز قاعة فعالية أولياء الأمور وتجهيز الدعوات", "نورة القحطاني"),
            ("فحص أنظمة السلامة في المبنى", "خالد الشمري"),
        ],
        "decisions": [
            "اعتماد جدول الاختبارات النهائي وإرساله إلى جميع الأقسام قبل الخميس",
            "عقد فعالية أولياء الأمور في القاعة الكبرى بعد اعتماد الميزانية",
            "تصعيد أي مهمة متأخرة عن موعدها إلى الإدارة في التقرير الأسبوعي",
        ],
    },
    {
        "environment": "مبيعات", "transcript": SALES_TRANSCRIPT,
        "participants": ["محمد فتحي رضوان", "عمر الحربي", "ليلى منصور"],
        "tasks": [
            ("إرسال عرض السعر المعدل إلى العميل", "عمر الحربي"),
            ("إرسال العينة إلى العميل وتأكيد الاستلام", "ليلى منصور"),
            ("تثبيت شروط الدفع في العقد وإرسالها للمراجعة", "عمر الحربي"),
            ("متابعة العميل هاتفيًا بعد إرسال العرض", "ليلى منصور"),
            ("اعتماد جدول التسليم مع العمليات", "محمد فتحي رضوان"),
        ],
        "decisions": [
            "اعتماد خصم إضافي محدود مقابل توقيع العقد هذا الأسبوع",
            "أن يكون موعد التسليم الأول بعد عشرة أيام من التوقيع",
            "متابعة العميل أسبوعيًا حتى إغلاق الصفقة وتوثيق كل تواصل",
        ],
    },
    {
        "environment": "حكومي", "transcript": GOV_TRANSCRIPT,
        "participants": ["حمد محمد الوهيب", "فهد الدوسري", "مريم الزهراني"],
        "tasks": [
            ("دراسة المعاملة الواردة وإعداد مشروع الرد", "فهد الدوسري"),
            ("جمع بيانات التقرير الدوري وتدقيقها", "مريم الزهراني"),
            ("استكمال مستندات التكليف السابق ورفعها", "فهد الدوسري"),
            ("تحديث سجل التكليفات ومراجعة المواعيد النظامية", "مريم الزهراني"),
            ("إرسال محضر اللجنة المعتمد إلى الأعضاء", "مريم الزهراني"),
        ],
        "decisions": [
            "إحالة المعاملة الواردة إلى الإدارة المختصة مع تحديد موعد نظامي للرد",
            "اعتماد محضر اللجنة وإرساله إلى الأعضاء بعد الاجتماع مباشرة",
            "تصعيد المعاملات المتأخرة إلى رئيس اللجنة أسبوعيًا",
        ],
    },
]


def _metrics(tp: int, fp: int, fn: int) -> dict[str, Any]:
    precision = 100.0 * tp / (tp + fp) if (tp + fp) else 0.0
    recall = 100.0 * tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)
          if (precision + recall) else 0.0)
    return {"precision": round(precision, 1), "recall": round(recall, 1),
            "f1": round(f1, 1), "tp": tp, "fp": fp, "fn": fn}


def _match(expected: list[dict[str, Any]], predicted: list[dict[str, Any]],
           *, use_owner: bool) -> tuple[list[dict[str, Any]], list[int]]:
    """Greedy 1-1 matching by descending normalized-token Jaccard.

    A pair matches when Jaccard >= 0.35, or (tasks only) the owner is the
    same person and at least two content tokens are shared with
    Jaccard >= 0.20. Returns (rows per expected, unmatched predicted idx).
    """
    candidates: list[tuple[float, int, int]] = []
    exp_tokens = [token_set(e["title"]) for e in expected]
    pred_tokens = [token_set(p["title"]) for p in predicted]
    for i, exp in enumerate(expected):
        for j, pred in enumerate(predicted):
            score = jaccard(exp_tokens[i], pred_tokens[j])
            shared = len(exp_tokens[i] & pred_tokens[j])
            owner_match = bool(use_owner and exp.get("owner")
                               and normalize_text(exp["owner"])
                               == normalize_text(pred.get("owner")))
            if score >= 0.35 or (owner_match and shared >= 2 and score >= 0.20):
                candidates.append((score, i, j))
    candidates.sort(reverse=True)
    used_exp: set[int] = set()
    used_pred: set[int] = set()
    chosen: dict[int, tuple[int, float]] = {}
    for score, i, j in candidates:
        if i in used_exp or j in used_pred:
            continue
        used_exp.add(i)
        used_pred.add(j)
        chosen[i] = (j, score)
    rows = []
    for i, exp in enumerate(expected):
        if i in chosen:
            j, score = chosen[i]
            rows.append({**exp, "matched": True,
                         "predicted_title": predicted[j]["title"],
                         "predicted_owner": predicted[j].get("owner", ""),
                         "score": round(score, 3)})
        else:
            rows.append({**exp, "matched": False, "predicted_title": "",
                         "predicted_owner": "", "score": 0.0})
    unmatched = [j for j in range(len(predicted)) if j not in used_pred]
    return rows, unmatched


def _score_extractor(extract_fn) -> dict[str, Any]:
    """Run one extractor over the 3 gold transcripts and score it."""
    today = date.today()
    all_rows: list[dict[str, Any]] = []
    false_positives: list[str] = []
    by_environment: list[dict[str, Any]] = []
    dec_tp = dec_fp = dec_fn = 0
    for gold in GOLD:
        result = extract_fn(gold, today)
        expected = [{"environment": gold["environment"], "title": t,
                     "owner": o} for t, o in gold["tasks"]]
        predicted = [{"title": t.get("title", ""), "owner": t.get("owner", "")}
                     for t in result.get("tasks") or []]
        rows, unmatched = _match(expected, predicted, use_owner=True)
        tp = sum(1 for r in rows if r["matched"])
        fp, fn = len(unmatched), len(rows) - tp
        by_environment.append({
            "environment": gold["environment"], **_metrics(tp, fp, fn),
            "expected": len(expected), "predicted": len(predicted)})
        all_rows.extend({
            "environment": r["environment"], "expected_title": r["title"],
            "expected_owner": r["owner"], "matched": r["matched"],
            "predicted_title": r["predicted_title"],
            "predicted_owner": r["predicted_owner"], "score": r["score"],
        } for r in rows)
        false_positives.extend(predicted[j]["title"] for j in unmatched)
        exp_dec = [{"title": d, "owner": ""} for d in gold["decisions"]]
        pred_dec = [{"title": d, "owner": ""}
                    for d in result.get("decisions") or []]
        dec_rows, dec_unmatched = _match(exp_dec, pred_dec, use_owner=False)
        dec_tp += sum(1 for r in dec_rows if r["matched"])
        dec_fp += len(dec_unmatched)
        dec_fn += len(dec_rows) - sum(1 for r in dec_rows if r["matched"])
    tp = sum(1 for r in all_rows if r["matched"])
    overall = _metrics(tp, len(false_positives), len(all_rows) - tp)
    return {
        "overall": overall,
        "decisions": _metrics(dec_tp, dec_fp, dec_fn),
        "by_environment": by_environment,
        "rows": all_rows,
        "false_positives": false_positives,
    }


def evaluation_payload(settings: Settings, *,
                       include_gemini: bool = True) -> dict[str, Any]:
    """Live evaluation of fallback (always) and Gemini (when configured)."""
    fallback = _score_extractor(lambda gold, today: fallback_extract(
        gold["transcript"], meeting_date=today,
        participants=gold["participants"], environment=gold["environment"]))

    gemini: dict[str, Any] | None = None
    if not settings.GEMINI_API_KEY.strip():
        gemini_note = ("Gemini غير مهيأ (لا يوجد GEMINI_API_KEY)؛ المعروض هو "
                       "أداء المستخرج الحتمي البديل فقط، وهو ما يعمل فعليًا "
                       "في الوضع التجريبي دون مفتاح.")
    elif not include_gemini:
        gemini_note = "لم يُشغَّل Gemini في هذا التصدير لتجنب استهلاك الحصة."
    else:
        failures: list[str] = []

        def _gemini(gold: dict[str, Any], today: date) -> dict[str, Any]:
            result = gemini_extract(
                settings, gold["transcript"], meeting_date=today,
                participants=gold["participants"],
                environment=gold["environment"])
            if result is None:
                failures.append(gold["environment"])
                return {"tasks": [], "decisions": []}
            return result

        gemini = _score_extractor(_gemini)
        gemini_note = (f"شُغّل Gemini ({settings.gemini_model}) حيًّا على "
                       "النصوص الثلاثة نفسها وقورن بالمجموعة الذهبية ذاتها.")
        if failures:
            gemini_note += (" تعذّر الاستخراج في بيئة: "
                            + "، ".join(failures) + " (حُسبت صفرًا).")

    return {
        "generated_at": now_iso(),
        "extended": extended_evaluation(),
        "dataset": {
            "meetings": len(GOLD),
            "expected_tasks": sum(len(g["tasks"]) for g in GOLD),
            "expected_decisions": sum(len(g["decisions"]) for g in GOLD),
            "note_ar": ("مجموعة ذهبية صغيرة مُعلَّمة يدويًا من نصوص المحاكاة "
                        "الثلاثة (تعليم/مبيعات/حكومي): المهام المسندة فعليًا "
                        "في الحوار بعناوينها ومسؤوليها، والقرارات المنصوص "
                        "عليها. ليست بيانات جهات حقيقية."),
        },
        "fallback": fallback,
        "gemini": gemini,
        "gemini_note_ar": gemini_note,
        "methodology_ar": [
            "يُشغَّل المستخرج حيًّا على كل نص من النصوص الثلاثة عند كل طلب، "
            "ولا تُستخدم أرقام محفوظة مسبقًا.",
            "تطبيع عربي قبل المقارنة: إزالة التشكيل والتطويل وعلامات الترقيم، "
            "وتوحيد الهمزات والتاء المربوطة والألف المقصورة.",
            "مطابقة جشعة واحد-لواحد بأعلى تشابه جاكارد للكلمات أولًا؛ تُقبل "
            "المطابقة عند تشابه ≥ 0.35، أو عند تطابق المسؤول مع كلمتين "
            "مشتركتين على الأقل وتشابه ≥ 0.20.",
            "الدقة = الصحيحة ÷ المستخرجة، والاستدعاء = الصحيحة ÷ المتوقعة، "
            "وF1 متوسطهما التوافقي؛ النسب مئوية مقرّبة لمنزلة عشرية.",
            "القرارات تُقيَّم بالمنهجية نفسها دون شرط المسؤول.",
        ],
        "limitations_ar": [
            "العينة صغيرة جدًا (3 اجتماعات محاكاة)؛ الأرقام مؤشر إثبات مفهوم "
            "لا تقدير أداء عام على اجتماعات حقيقية.",
            "نصوص المحاكاة صريحة الصياغة («المسؤول: … عن …»)، لذا قد يبدو "
            "أداء المستخرج الحتمي أعلى مما يكون عليه في حوار طبيعي متداخل.",
            "المطابقة بالكلمات لا تتحقق من صحة تاريخ الاستحقاق أو الأولوية؛ "
            "تلك تُراجع بشريًا في خطوة الاعتماد قبل إنشاء المهام.",
            "لا تُقاس جودة الملخص أو المخاطر كميًا في هذه النسخة.",
        ],
    }


# ------------------------------------------------------------------ workload

def load_score(open_count: int, overdue: int, due_today: int,
               high_priority: int) -> int:
    """Documented weighted load, 0-100 (see methodology in the payload)."""
    return min(100, open_count * 12 + overdue * 15 + due_today * 8
               + high_priority * 6)


def load_level(score: int) -> str:
    if score >= 75:
        return "مُنهك"
    if score >= 50:
        return "مرتفع"
    return "متوازن"


def _person_rows(store: Store, today: date,
                 tasks_override: list[dict[str, Any]] | None = None
                 ) -> list[dict[str, Any]]:
    tasks = tasks_override if tasks_override is not None \
        else list(store.tasks.values())
    env_by_name = {str(p.get("name") or ""): str(p.get("environment") or "")
                   for p in store.people.values() if p.get("name")}
    names: dict[str, str] = dict(env_by_name)
    for task in tasks:
        owner = str(task.get("owner") or "").strip()
        if owner and owner not in names:
            names[owner] = str(task.get("environment") or "")
    rows = []
    for name, environment in names.items():
        mine = [t for t in tasks if str(t.get("owner") or "").strip() == name]
        open_tasks = [t for t in mine if is_open(t)]
        overdue = sum(1 for t in open_tasks if is_overdue(t, today))
        due_today = sum(1 for t in open_tasks
                        if parse_date(t.get("due_date")) == today)
        high = sum(1 for t in open_tasks
                   if normalize_priority(t.get("priority")) == "عالية")
        done = sum(1 for t in mine
                   if normalize_status(t.get("status")) == "منجزة")
        score = load_score(len(open_tasks), overdue, due_today, high)
        flags: list[str] = []
        if overdue:
            flags.append(f"{overdue} مهمة متأخرة تحتاج تصعيدًا أو إعادة إسناد")
        if due_today >= 2:
            flags.append(f"{due_today} مهام مستحقة اليوم")
        if high >= 2:
            flags.append(f"{high} مهام عالية الأولوية مفتوحة")
        if score >= 75:
            flags.append("عبء مُنهك: خفّف عنه قبل إسناد مهام جديدة")
        elif score >= 50:
            flags.append("عبء مرتفع مقارنة ببقية الفريق")
        if not open_tasks:
            flags.append("لا مهام مفتوحة حاليًا")
        rows.append({
            "name": name, "environment": environment,
            "open": len(open_tasks), "overdue": overdue,
            "due_today": due_today, "high_priority": high, "done": done,
            "load_score": score, "level": load_level(score), "flags": flags,
        })
    rows.sort(key=lambda r: (-r["load_score"], r["name"]))
    return rows


def workload_payload(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    people = _person_rows(store, today)
    average = round(sum(p["load_score"] for p in people) / len(people), 1) \
        if people else 0.0
    overloaded = [p["name"] for p in people if p["load_score"] >= 50]

    # Rule-based rebalancing: move overdue/high tasks from overloaded
    # people to the least-loaded colleague in the SAME environment when
    # the simulated gap justifies it; simulated loads update as we go so
    # several suggestions stay balanced. Nothing is persisted here.
    simulated = {p["name"]: p["load_score"] for p in people}
    env_of = {p["name"]: p["environment"] for p in people}
    suggestions: list[dict[str, Any]] = []
    suggested_ids: set[str] = set()
    candidates = [t for t in store.tasks.values() if is_open(t)
                  and str(t.get("owner") or "").strip() in overloaded
                  and (is_overdue(t, today)
                       or normalize_priority(t.get("priority")) == "عالية")]
    candidates.sort(key=lambda t: (not is_overdue(t, today),
                                   str(t.get("due_date") or "9999-12-31"),
                                   str(t.get("id", ""))))
    for task in candidates:
        if len(suggestions) >= 5 or task.get("id") in suggested_ids:
            continue
        owner = str(task.get("owner") or "").strip()
        peers = [p for p in people
                 if p["name"] != owner
                 and p["environment"] == env_of.get(owner, "")]
        if not peers:
            continue
        target = min(peers, key=lambda p: simulated[p["name"]])
        if simulated[owner] - simulated[target["name"]] < 20:
            continue
        before = simulated[owner]
        # Approximate the relief: one open task (-12) plus overdue/high
        # weights it carried; the receiver gains the same weights.
        weight = 12 + (15 if is_overdue(task, today) else 0) \
            + (8 if parse_date(task.get("due_date")) == today else 0) \
            + (6 if normalize_priority(task.get("priority")) == "عالية" else 0)
        after = max(0, before - weight)
        simulated[owner] = after
        simulated[target["name"]] = min(100, simulated[target["name"]] + weight)
        suggested_ids.add(str(task.get("id", "")))
        reason_bits = []
        if is_overdue(task, today):
            reason_bits.append("مهمة متأخرة")
        if normalize_priority(task.get("priority")) == "عالية":
            reason_bits.append("عالية الأولوية")
        suggestions.append({
            "task_id": task.get("id", ""), "task_title": task.get("title", ""),
            "from_owner": owner, "to_owner": target["name"],
            "reason_ar": (f"{' و'.join(reason_bits) or 'مهمة مفتوحة'} لدى "
                          f"{owner} (عبء {before})، و{target['name']} الأقل "
                          f"عبئًا في بيئة {env_of.get(owner, '')} "
                          f"({simulated[target['name']] - weight})."),
            "load_before": before, "load_after": after,
        })
    return {
        "people": people, "average_load": average,
        "overloaded": overloaded, "suggestions": suggestions,
        "methodology_ar": ("درجة العبء = 12×المهام المفتوحة + 15×المتأخرة + "
                           "8×المستحقة اليوم + 6×عالية الأولوية، بحد أقصى "
                           "100. متوازن < 50، مرتفع 50–74، مُنهك ≥ 75. "
                           "اقتراحات إعادة التوزيع تنقل المهام المتأخرة/"
                           "عالية الأولوية من المُثقلين إلى الأقل عبئًا في "
                           "البيئة نفسها، ولا تُطبَّق إلا باعتماد بشري."),
    }


def simulate_workload(store: Store, task_id: str, new_owner: str = "",
                      new_due_date: str = "",
                      today: date | None = None) -> dict[str, Any] | None:
    """What-if for reassigning / rescheduling one task. Never persists.

    Returns None when the task does not exist; raises ValueError with an
    Arabic message for an invalid date.
    """
    today = today or date.today()
    task = store.tasks.get(task_id)
    if task is None:
        return None
    new_due = parse_date(new_due_date) if new_due_date.strip() else None
    if new_due_date.strip() and new_due is None:
        raise ValueError("تاريخ الاستحقاق الجديد غير صالح (YYYY-MM-DD).")
    owner_before = str(task.get("owner") or "").strip()
    owner_after = new_owner.strip() or owner_before

    def snapshot(tasks: list[dict[str, Any]], owner: str,
                 task_copy: dict[str, Any]) -> dict[str, Any]:
        rows = {r["name"]: r for r in _person_rows(store, today, tasks)}
        row = rows.get(owner, {"load_score": 0, "overdue": 0})
        risk = task_risk(task_copy, store, today, tasks_override=tasks)
        return {"owner": owner, "load_score": row["load_score"],
                "overdue": row["overdue"], "risk_score": risk["risk_score"]}

    before = snapshot(list(store.tasks.values()), owner_before, task)
    modified = [dict(t) for t in store.tasks.values()]
    for copy in modified:
        if copy.get("id") == task_id:
            copy["owner"] = owner_after
            if new_due is not None:
                copy["due_date"] = new_due.isoformat()
            task_after = copy
    after = snapshot(modified, owner_after, task_after)
    delta = {"load": after["load_score"] - before["load_score"],
             "risk": after["risk_score"] - before["risk_score"]}
    bits = []
    if owner_after != owner_before:
        bits.append(f"نقل «{task.get('title', '')}» من "
                    f"{owner_before or 'غير مسندة'} إلى {owner_after}")
    if new_due is not None:
        bits.append(f"تأجيل الاستحقاق إلى {new_due.isoformat()}")
    if not bits:
        bits.append("لا تغيير مقترح")
    message = ("محاكاة فقط (لم يُحفظ شيء): " + " و".join(bits)
               + f". عبء المسؤول {before['load_score']} ← "
                 f"{after['load_score']}، ومخاطرة المهمة "
                 f"{before['risk_score']} ← {after['risk_score']}.")
    return {"before": before, "after": after, "delta": delta,
            "message_ar": message, "saved": False}


# ---------------------------------------------------------------------- risk

ENVIRONMENT_POINTS = {"حكومي": 8, "مبيعات": 5, "تعليم": 5}
PRIORITY_POINTS = {"عالية": 18, "متوسطة": 8, "منخفضة": 2}

RISK_METHODOLOGY_AR = (
    "درجة مخاطرة شفافة من 0 إلى 100 بجمع نقاط موثقة لكل عامل: التأخر "
    "(20 + 5 عن كل يوم تأخر، بحد 40)، أو قرب الاستحقاق (اليوم 18، غدًا "
    "14، خلال 3 أيام 10، خلال أسبوع 5، بلا موعد 12)، الأولوية (عالية 18، "
    "متوسطة 8، منخفضة 2)، عبء المسؤول (≥75: 15، ≥50: 12، ≥30: 6) أو "
    "غياب المسؤول (15)، عمر المهمة المفتوحة منذ إنشائها (≥14 يومًا: 10، "
    "≥7: 6، ≥3: 3)، وعامل البيئة (حكومي 8 لارتباطه بمواعيد نظامية، "
    "مبيعات/تعليم 5، غيرها 2). المستويات: منخفضة <30، متوسطة 30–54، "
    "عالية 55–74، حرجة ≥75."
)


def risk_level(score: int) -> str:
    if score >= 75:
        return "حرجة"
    if score >= 55:
        return "عالية"
    if score >= 30:
        return "متوسطة"
    return "منخفضة"


def task_risk(task: dict[str, Any], store: Store, today: date | None = None,
              *, tasks_override: list[dict[str, Any]] | None = None,
              load_by_owner: dict[str, int] | None = None) -> dict[str, Any]:
    today = today or date.today()
    drivers: list[dict[str, Any]] = []

    def add(label: str, points: int) -> None:
        if points:
            drivers.append({"label_ar": label, "points": points})

    due = parse_date(task.get("due_date"))
    days_to_due = (due - today).days if due else None
    if not is_open(task):
        return {"risk_score": 0, "level": "منخفضة",
                "days_to_due": days_to_due, "drivers": []}
    if due is None:
        add("بلا تاريخ استحقاق", 12)
    elif days_to_due is not None and days_to_due < 0:
        add(f"متأخرة منذ {-days_to_due} يوم", min(40, 20 + 5 * -days_to_due))
    elif days_to_due == 0:
        add("مستحقة اليوم", 18)
    elif days_to_due == 1:
        add("مستحقة غدًا", 14)
    elif days_to_due is not None and days_to_due <= 3:
        add(f"مستحقة خلال {days_to_due} أيام", 10)
    elif days_to_due is not None and days_to_due <= 7:
        add("مستحقة خلال أسبوع", 5)

    priority = normalize_priority(task.get("priority"))
    add(f"أولوية {priority}", PRIORITY_POINTS[priority])

    owner = str(task.get("owner") or "").strip()
    if not owner:
        add("غير مسندة إلى مسؤول", 15)
    else:
        if load_by_owner is None:
            load_by_owner = {r["name"]: r["load_score"]
                             for r in _person_rows(store, today,
                                                   tasks_override)}
        load = load_by_owner.get(owner, 0)
        if load >= 75:
            add(f"مسؤول مُنهك (عبء {load})", 15)
        elif load >= 50:
            add(f"عبء مسؤول مرتفع ({load})", 12)
        elif load >= 30:
            add(f"عبء مسؤول متوسط ({load})", 6)

    created = parse_date(task.get("created_at"))
    if created is not None:
        age = (today - created).days
        status = normalize_status(task.get("status"))
        if age >= 14:
            add(f"مفتوحة منذ {age} يومًا ({status})", 10)
        elif age >= 7:
            add(f"مفتوحة منذ {age} أيام ({status})", 6)
        elif age >= 3:
            add(f"مفتوحة منذ {age} أيام ({status})", 3)

    environment = str(task.get("environment") or "").strip()
    add(f"بيئة {environment or 'غير محددة'}",
        ENVIRONMENT_POINTS.get(environment, 2))

    score = min(100, sum(d["points"] for d in drivers))
    drivers.sort(key=lambda d: -d["points"])
    return {"risk_score": score, "level": risk_level(score),
            "days_to_due": days_to_due, "drivers": drivers}


def risk_payload(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    load_by_owner = {r["name"]: r["load_score"]
                     for r in _person_rows(store, today)}
    tasks = []
    for task in store.tasks.values():
        if not is_open(task):
            continue
        risk = task_risk(task, store, today, load_by_owner=load_by_owner)
        tasks.append({
            "id": task.get("id", ""), "title": task.get("title", ""),
            "owner": task.get("owner", ""), "due_date": task.get("due_date", ""),
            "priority": normalize_priority(task.get("priority")),
            "status": normalize_status(task.get("status")),
            "environment": task.get("environment", ""),
            "risk_score": risk["risk_score"], "level": risk["level"],
            "days_to_due": risk["days_to_due"], "drivers": risk["drivers"],
        })
    tasks.sort(key=lambda t: (-t["risk_score"],
                              t["due_date"] or "9999-12-31", t["id"]))
    summary = {
        "critical": sum(1 for t in tasks if t["level"] == "حرجة"),
        "high": sum(1 for t in tasks if t["level"] == "عالية"),
        "medium": sum(1 for t in tasks if t["level"] == "متوسطة"),
        "low": sum(1 for t in tasks if t["level"] == "منخفضة"),
    }
    return {"tasks": tasks, "summary": summary,
            "methodology_ar": RISK_METHODOLOGY_AR}


def risk_map(store: Store, today: date | None = None) -> dict[str, dict[str, Any]]:
    """task_id -> {risk_score, risk_level} for additive list enrichment."""
    today = today or date.today()
    load_by_owner = {r["name"]: r["load_score"]
                     for r in _person_rows(store, today)}
    out = {}
    for task in store.tasks.values():
        risk = task_risk(task, store, today, load_by_owner=load_by_owner)
        out[str(task.get("id", ""))] = {"risk_score": risk["risk_score"],
                                        "risk_level": risk["level"]}
    return out


# ------------------------------------------------------------------ schedule

def schedule_week_payload(store: Store,
                          today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    risks = risk_map(store, today)
    days = []
    due_counts: Counter[tuple[str, str]] = Counter()  # (owner, date)
    for offset in range(7):
        day = today + timedelta(days=offset)
        day_tasks = []
        for task in store.tasks.values():
            if is_open(task) and parse_date(task.get("due_date")) == day:
                pub = public_task(task, today)
                pub.update(risks.get(str(task.get("id", "")),
                                     {"risk_score": 0, "risk_level": "منخفضة"}))
                day_tasks.append(pub)
                due_counts[(str(task.get("owner") or ""), day.isoformat())] += 1
        day_tasks.sort(key=lambda t: (-t["risk_score"], t["id"]))
        days.append({"date": day.isoformat(),
                     "weekday_ar": WEEKDAYS_AR[day.weekday()],
                     "tasks": day_tasks})

    # Focus blocks: highest-risk open tasks due within the week (or
    # overdue), placed on the latest workable day on/before the due date.
    # Friday is skipped (Saudi weekend), Saturday is light (1/person),
    # a person with >=3 tasks due that day gets no block, cap 2/person/day.
    horizon = today + timedelta(days=6)
    load_by_owner = {r["name"]: r["load_score"]
                     for r in _person_rows(store, today)}
    open_tasks = [t for t in store.tasks.values() if is_open(t)
                  and str(t.get("owner") or "").strip()
                  and (parse_date(t.get("due_date")) is None
                       or parse_date(t.get("due_date")) <= horizon)]
    scored = sorted(
        ((task_risk(t, store, today, load_by_owner=load_by_owner)["risk_score"], t)
         for t in open_tasks),
        key=lambda pair: (-pair[0], str(pair[1].get("due_date") or "9999"),
                          str(pair[1].get("id", ""))))
    slots = [("09:00", "10:30"), ("11:00", "12:30")]
    blocks_per: Counter[tuple[str, str]] = Counter()
    focus_blocks: list[dict[str, Any]] = []
    for score, task in scored:
        if len(focus_blocks) >= 20:
            break
        owner = str(task.get("owner") or "").strip()
        due = parse_date(task.get("due_date"))
        last_day = min(due, horizon) if due else horizon
        if last_day < today:  # overdue: earliest workable day
            candidate_days = [today + timedelta(days=i) for i in range(7)]
        else:
            candidate_days = [last_day - timedelta(days=i)
                              for i in range((last_day - today).days + 1)]
        placed = None
        for day in candidate_days:
            if day.weekday() == 4:  # Friday
                continue
            cap = 1 if day.weekday() == 5 else 2  # Saturday light
            if blocks_per[(owner, day.isoformat())] >= cap:
                continue
            if due_counts[(owner, day.isoformat())] >= 3:
                continue
            placed = day
            break
        if placed is None:
            continue
        start, end = slots[blocks_per[(owner, placed.isoformat())]]
        blocks_per[(owner, placed.isoformat())] += 1
        priority = normalize_priority(task.get("priority"))
        reason = (f"مخاطرة {score} ({risk_level(score)}) وأولوية {priority}"
                  + (f"، مستحقة {due.isoformat()}" if due else "، بلا موعد")
                  + " — كتلة تركيز قبل الاستحقاق.")
        focus_blocks.append({
            "person": owner, "date": placed.isoformat(),
            "start": start, "end": end, "task_id": task.get("id", ""),
            "task_title": task.get("title", ""), "reason_ar": reason,
        })
    focus_blocks.sort(key=lambda b: (b["date"], b["start"], b["person"]))
    return {
        "days": days, "focus_blocks": focus_blocks,
        "note_ar": ("الأيام السبعة القادمة من اليوم. كتل التركيز (ساعة ونصف) "
                    "لأعلى المهام مخاطرة، بحد أقصى كتلتين للشخص يوميًا، ولا "
                    "تُجدول يوم الجمعة (عطلة نهاية الأسبوع السعودية) وتكون "
                    "خفيفة السبت (كتلة واحدة)، وتُتجنب الأيام التي لدى "
                    "الشخص فيها 3 مهام مستحقة أو أكثر."),
    }


def _ics_escape(text: Any) -> str:
    return (str(text or "").replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n"))


def _ics_fold(line: str) -> list[str]:
    """Fold to <=75 octets without splitting a UTF-8 character (RFC 5545)."""
    if len(line.encode("utf-8")) <= 75:
        return [line]
    out, current = [], ""
    for char in line:
        if len((current + char).encode("utf-8")) > 74:
            out.append(current)
            current = " " + char
        else:
            current += char
    out.append(current)
    return out


def calendar_ics(store: Store, *, focus: bool = False,
                 today: date | None = None) -> str:
    today = today or date.today()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0",
             "PRODID:-//MUNJIZ//Task Calendar//AR",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             "X-WR-CALNAME:" + _ics_escape("مُنجِز — المهام")]
    priority_map = {"عالية": "1", "متوسطة": "5", "منخفضة": "9"}
    tasks = sorted((t for t in store.tasks.values()
                    if is_open(t) and parse_date(t.get("due_date"))),
                   key=lambda t: (str(t.get("due_date")), str(t.get("id", ""))))
    for task in tasks:
        due = parse_date(task.get("due_date"))
        assert due is not None
        description = (f"المسؤول: {task.get('owner') or 'غير مسندة'} | "
                       f"الأولوية: {normalize_priority(task.get('priority'))} | "
                       f"الحالة: {normalize_status(task.get('status'))} | "
                       f"البيئة: {task.get('environment') or 'غير محددة'}")
        lines += [
            "BEGIN:VEVENT",
            f"UID:{task.get('id', '')}@munjiz",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{due:%Y%m%d}",
            f"DTEND;VALUE=DATE:{due + timedelta(days=1):%Y%m%d}",
            "SUMMARY:" + _ics_escape(
                f"[{task.get('id', '')}] {task.get('title', '')}"),
            "DESCRIPTION:" + _ics_escape(description),
            f"PRIORITY:{priority_map[normalize_priority(task.get('priority'))]}",
            "STATUS:CONFIRMED",
            "END:VEVENT",
        ]
    if focus:
        for block in schedule_week_payload(store, today)["focus_blocks"]:
            day = parse_date(block["date"])
            assert day is not None
            start = block["start"].replace(":", "") + "00"
            end = block["end"].replace(":", "") + "00"
            lines += [
                "BEGIN:VEVENT",
                f"UID:focus-{block['task_id']}-{block['date']}@munjiz",
                f"DTSTAMP:{stamp}",
                f"DTSTART:{day:%Y%m%d}T{start}",
                f"DTEND:{day:%Y%m%d}T{end}",
                "SUMMARY:" + _ics_escape(
                    f"تركيز: {block['task_title']} ({block['person']})"),
                "DESCRIPTION:" + _ics_escape(block["reason_ar"]),
                "STATUS:CONFIRMED",
                "END:VEVENT",
            ]
    lines.append("END:VCALENDAR")
    folded: list[str] = []
    for line in lines:
        folded.extend(_ics_fold(line))
    return "\r\n".join(folded) + "\r\n"


# -------------------------------------------------------------- notifications

_SEVERITY_RANK = {"حرجة": 0, "عالية": 1, "متوسطة": 2, "منخفضة": 3}


def notifications_payload(store: Store,
                          today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    items: list[dict[str, Any]] = []
    for task in store.tasks.values():
        if not is_open(task):
            continue
        due = parse_date(task.get("due_date"))
        owner = str(task.get("owner") or "").strip()
        priority = normalize_priority(task.get("priority"))
        kind = severity = message = None
        if due is not None and due < today:
            kind, severity = "overdue", "حرجة"
            message = (f"مهمة متأخرة منذ {(today - due).days} يوم: "
                       f"«{task.get('title', '')}»"
                       + (f" لدى {owner}." if owner else " وبلا مسؤول!"))
        elif due == today:
            kind = "due_today"
            severity = "عالية" if priority == "عالية" else "متوسطة"
            message = (f"مستحقة اليوم: «{task.get('title', '')}»"
                       + (f" لدى {owner}." if owner else " وبلا مسؤول!"))
        elif not owner:
            kind, severity = "unassigned", "عالية"
            message = f"مهمة بلا مسؤول: «{task.get('title', '')}» — أسندها اليوم."
        elif priority == "عالية" and (due is None
                                       or due <= today + timedelta(days=7)):
            kind, severity = "high_priority", "عالية"
            message = (f"أولوية عالية قريبة الاستحقاق: "
                       f"«{task.get('title', '')}» لدى {owner}"
                       + (f" ({due.isoformat()})." if due else "."))
        elif due is not None and due <= today + timedelta(days=2):
            kind, severity = "due_soon", "منخفضة"
            message = (f"تستحق قريبًا ({due.isoformat()}): "
                       f"«{task.get('title', '')}» لدى {owner}.")
        if kind is None:
            continue
        items.append({
            "kind": kind, "task_id": task.get("id", ""),
            "title": task.get("title", ""), "owner": owner,
            "due_date": task.get("due_date", ""), "priority": priority,
            "message_ar": message, "severity": severity,
        })
    items.sort(key=lambda i: (_SEVERITY_RANK[i["severity"]],
                              i["due_date"] or "9999-12-31", i["task_id"]))
    return {"count": len(items), "items": items}


# -------------------------------------------------------------- data quality

def _duplicate_extras(store: Store) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for task in store.tasks.values():
        if is_open(task):
            key = (normalize_text(task.get("title")),
                   normalize_text(task.get("owner")))
            if key[0]:
                groups[key].append(task)
    extras = []
    for group in groups.values():
        if len(group) > 1:
            extras.extend(sorted(group, key=lambda t: str(t.get("id", "")))[1:])
    return sorted(extras, key=lambda t: str(t.get("id", "")))


def data_quality_payload(store: Store,
                         today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    open_tasks = [t for t in store.tasks.values() if is_open(t)]

    def item(task: dict[str, Any]) -> dict[str, Any]:
        return {"id": task.get("id", ""), "title": task.get("title", ""),
                "owner": task.get("owner", "")}

    unassigned = [t for t in open_tasks if not str(t.get("owner") or "").strip()]
    no_due = [t for t in open_tasks if parse_date(t.get("due_date")) is None]
    duplicates = _duplicate_extras(store)
    overdue_no_owner = [t for t in unassigned if is_overdue(t, today)]
    example_people = [p for p in store.people.values()
                      if str(p.get("email") or "").lower().endswith("@example.com")]
    issues = [
        {"kind": "unassigned", "count": len(unassigned),
         "items": [item(t) for t in unassigned],
         "fix_ar": "أسند كل مهمة إلى مسؤول؛ الإصلاح التلقائي يختار الأقل "
                   "عبئًا في البيئة نفسها."},
        {"kind": "no_due_date", "count": len(no_due),
         "items": [item(t) for t in no_due],
         "fix_ar": "حدّد تاريخ استحقاق؛ الإصلاح التلقائي يضع بعد 7 أيام "
                   "من اليوم كموعد مبدئي يُراجع بشريًا."},
        {"kind": "duplicate", "count": len(duplicates),
         "items": [item(t) for t in duplicates],
         "fix_ar": "مهام مكررة بالعنوان والمسؤول نفسيهما؛ الإصلاح التلقائي "
                   "يُلغي النسخ الزائدة ويبقي الأقدم."},
        {"kind": "overdue_no_owner", "count": len(overdue_no_owner),
         "items": [item(t) for t in overdue_no_owner],
         "fix_ar": "متأخرة وبلا مسؤول: أخطر فجوة متابعة؛ أسندها فورًا "
                   "(إصلاح «غير المسندة» يشملها)."},
        {"kind": "example_email", "count": len(example_people),
         "items": [{"id": p.get("email", ""), "title": p.get("name", ""),
                    "owner": p.get("name", "")} for p in example_people],
         "fix_ar": "بريد تجريبي @example.com: استبدله بالبريد الحقيقي في "
                   "صفحة الأشخاص قبل تفعيل التذكيرات؛ لا إصلاح تلقائيًا."},
    ]
    penalty = (len(unassigned) * 5 + len(no_due) * 4 + len(duplicates) * 6
               + len(overdue_no_owner) * 8 + len(example_people) * 1)
    return {
        "issues": issues,
        "score": max(0, 100 - penalty),
        "note_ar": ("الدرجة = 100 ناقص: 5 عن كل غير مسندة، 4 عن كل بلا موعد، "
                    "6 عن كل مكررة، 8 عن كل متأخرة بلا مسؤول، 1 عن كل بريد "
                    "تجريبي (بحد أدنى صفر)."),
    }


def fix_data_quality(store: Store, kind: str,
                     today: date | None = None) -> dict[str, Any]:
    """Apply one safe fix. Returns {kind, fixed, changed_tasks, message_ar}.

    Raises ValueError (Arabic) for an unknown kind. changed_tasks are the
    mutated store records so the caller can push + audit them.
    """
    today = today or date.today()
    changed: list[dict[str, Any]] = []
    with store.lock:
        if kind == "duplicate":
            for task in _duplicate_extras(store):
                task["status"] = "ملغاة"
                task["updated_at"] = today.isoformat()
                changed.append(task)
            message = (f"أُلغيت {len(changed)} نسخة مكررة وبقيت الأقدم من كل "
                       "مجموعة." if changed else "لا مهام مكررة.")
        elif kind == "no_due_date":
            for task in store.tasks.values():
                if is_open(task) and parse_date(task.get("due_date")) is None:
                    task["due_date"] = (today + timedelta(days=7)).isoformat()
                    task["updated_at"] = today.isoformat()
                    changed.append(task)
            message = (f"حُدد موعد مبدئي (+7 أيام) لـ{len(changed)} مهمة؛ "
                       "راجعه بشريًا." if changed else "لا مهام بلا موعد.")
        elif kind in ("unassigned", "overdue_no_owner"):
            targets = [t for t in store.tasks.values() if is_open(t)
                       and not str(t.get("owner") or "").strip()
                       and (kind == "unassigned" or is_overdue(t, today))]
            for task in targets:
                rows = _person_rows(store, today)
                if not rows:
                    break
                environment = str(task.get("environment") or "")
                peers = [r for r in rows if r["environment"] == environment] \
                    or rows
                chosen = min(peers, key=lambda r: r["load_score"])
                task["owner"] = chosen["name"]
                task["updated_at"] = today.isoformat()
                changed.append(task)
            message = (f"أُسندت {len(changed)} مهمة إلى الأقل عبئًا في "
                       "بيئتها." if changed else "لا مهام بلا مسؤول.")
        elif kind == "example_email":
            message = ("البريد التجريبي لا يُصلح تلقائيًا: استبدله بالبريد "
                       "الحقيقي يدويًا في صفحة الأشخاص.")
        else:
            raise ValueError("نوع مشكلة غير معروف.")
    return {"kind": kind, "fixed": len(changed),
            "changed_tasks": changed, "message_ar": message}


# --------------------------------------------------------------------- search

PAGES: list[dict[str, str]] = [
    {"path": "/", "label_ar": "لوحة القيادة"},
    {"path": "/meetings", "label_ar": "الاجتماعات"},
    {"path": "/tasks", "label_ar": "المهام"},
    {"path": "/people", "label_ar": "الأشخاص"},
    {"path": "/reports", "label_ar": "التقارير الأسبوعية"},
    {"path": "/evaluation", "label_ar": "تقييم جودة الاستخراج"},
    {"path": "/workload", "label_ar": "عبء العمل وإعادة التوزيع"},
    {"path": "/risk", "label_ar": "مخاطر المهام"},
    {"path": "/schedule", "label_ar": "الجدولة الأسبوعية وكتل التركيز"},
    {"path": "/notifications", "label_ar": "الإشعارات والتنبيهات"},
    {"path": "/data-quality", "label_ar": "جودة البيانات"},
    {"path": "/whatsapp", "label_ar": "واتساب: الاستيراد والتذكيرات"},
    {"path": "/settings", "label_ar": "الإعدادات والمزامنة"},
    {"path": "/manual", "label_ar": "دليل الاستخدام"},
]


def search_payload(store: Store, query: str) -> dict[str, Any]:
    q = normalize_text(query)
    today = date.today()

    def hit(*fields: Any) -> bool:
        if not q:
            return True
        haystack = normalize_text(" ".join(str(f or "") for f in fields))
        return all(word in haystack for word in q.split())

    meetings = [{"id": m.get("id", ""), "title": m.get("title", ""),
                 "environment": m.get("environment", ""),
                 "date": m.get("date", "")}
                for m in sorted(store.meetings.values(),
                                key=lambda m: str(m.get("date", "")),
                                reverse=True)
                if hit(m.get("title"), m.get("environment"), m.get("id"),
                       " ".join(m.get("participants") or []))][:10]
    tasks = [public_task(t, today) for t in
             sorted(store.tasks.values(),
                    key=lambda t: (str(t.get("due_date") or "9999-12-31"),
                                   str(t.get("id", ""))))
             if hit(t.get("title"), t.get("owner"), t.get("id"),
                    t.get("environment"))][:10]
    people = [{"name": p.get("name", ""), "email": p.get("email", ""),
               "environment": p.get("environment", "")}
              for p in sorted(store.people.values(),
                              key=lambda p: str(p.get("name", "")))
              if hit(p.get("name"), p.get("email"), p.get("environment"))][:10]
    pages = [page for page in PAGES
             if hit(page["label_ar"], page["path"])][:14]
    return {"meetings": meetings, "tasks": tasks, "people": people,
            "pages": pages}


# --------------------------------------------------------------------- backup

BACKUP_VERSION = 1


def backup_export(store: Store) -> dict[str, Any]:
    return {
        "version": BACKUP_VERSION, "exported_at": now_iso(),
        "meetings": [public_meeting(m) for m in store.meetings.values()],
        "tasks": [{k: v for k, v in public_task(t).items()
                   if k not in ("effective_status", "is_overdue")}
                  for t in store.tasks.values()],
        "people": [{k: v for k, v in public_person(p).items()
                    if k != "role_ar"} for p in store.people.values()],
        "decisions": [public_decision(d) for d in store.decisions.values()],
    }


def validate_backup(payload: Any) -> dict[str, list[dict[str, Any]]]:
    """Validate an import payload; raise ValueError (Arabic) on any flaw."""
    if not isinstance(payload, dict):
        raise ValueError("ملف النسخة الاحتياطية يجب أن يكون كائن JSON.")
    version = payload.get("version", BACKUP_VERSION)
    if version != BACKUP_VERSION:
        raise ValueError(f"إصدار النسخة غير مدعوم: {version}.")
    cleaned: dict[str, list[dict[str, Any]]] = {}
    required = {"meetings": ("id", "title"), "tasks": ("id", "title"),
                "people": (), "decisions": ("id", "text")}
    for key, fields in required.items():
        rows = payload.get(key)
        if not isinstance(rows, list):
            raise ValueError(f"الحقل «{key}» يجب أن يكون قائمة.")
        seen_ids: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"كل عنصر في «{key}» يجب أن يكون كائنًا.")
            for field in fields:
                if not str(row.get(field) or "").strip():
                    raise ValueError(
                        f"عنصر في «{key}» ينقصه الحقل الإلزامي «{field}».")
            if key == "people" and not (str(row.get("name") or "").strip()
                                        or str(row.get("email") or "").strip()):
                raise ValueError("كل شخص يحتاج اسمًا أو بريدًا على الأقل.")
            row_id = str(row.get("id") or "")
            if row_id:
                if row_id in seen_ids:
                    raise ValueError(f"معرّف مكرر في «{key}»: {row_id}.")
                seen_ids.add(row_id)
        cleaned[key] = rows
    return cleaned


def backup_import(store: Store, payload: Any) -> dict[str, int]:
    """Replace the whole store from a validated backup. Caller pushes."""
    data = validate_backup(payload)
    with store.lock:
        store.meetings = {}
        store.tasks = {}
        store.people = {}
        store.decisions = {}
        for person in data["people"]:
            store._put_person(person)
        for raw in data["meetings"]:
            meeting = public_meeting({
                **raw,
                "participants": raw.get("participants") or [],
                "decisions": raw.get("decisions") or [],
                "risks": raw.get("risks") or [],
                "proposed_tasks": raw.get("proposed_tasks") or [],
            })
            store.meetings[meeting["id"]] = meeting
        for raw in data["tasks"]:
            task = {k: v for k, v in public_task(raw).items()
                    if k not in ("effective_status", "is_overdue")}
            store.tasks[task["id"]] = task
        for raw in data["decisions"]:
            decision = public_decision(raw)
            store.decisions[decision["id"]] = decision
    return {"meetings": len(store.meetings), "tasks": len(store.tasks),
            "people": len(store.people), "decisions": len(store.decisions)}
