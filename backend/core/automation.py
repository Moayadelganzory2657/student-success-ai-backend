"""Automation pipelines for سند (SANAD): definitions, intervention
suggestions, human-approval queue, and run log.

Design (Moayad's directive: full AI automation instead of manual work,
secure and organized, with a human confirming sensitive actions):

- Pipelines are *definitions* (what runs, on what schedule, whether the
  result is sensitive). This module contains no scheduler and starts no
  threads: an external scheduler (host cron / scheduled job) is expected
  to call ``POST /api/v1/automation/run`` per the cron expressions in
  ``PIPELINES``. ``build_status`` discloses that honestly
  (``scheduler.active`` is False) instead of pretending jobs run alone.
- Safe, reversible work (access sync, data-quality scan, risk scan)
  executes directly. Sensitive work never auto-applies: intervention
  suggestions and the monthly report/email cycle only create items in
  the approvals queue; a human admin/counselor approves or rejects each
  item (see api/main.py ``/automation/approvals``).
- The approvals queue and run log are IN-MEMORY and thread-safe, capped,
  and therefore EPHEMERAL: they are lost on process restart/redeploy and
  are not shared between instances. Every status/approvals response
  carries ``EPHEMERAL_NOTICE_AR`` saying so. Durable history lives in the
  audit log (سجل_التدقيق): queue add/decide events are written through
  the existing ``backend.core.audit.audit_log`` (fire-and-forget, secret-
  scrubbing), and api/main.py audits every pipeline run and apply result.
- Privacy: approval payloads are sanitized on the way in — names, emails,
  phones and credential-looking keys are stripped, so the queue only ever
  holds anonymized student IDs, risk levels and suggested actions.
"""

from __future__ import annotations

import copy
import threading
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from backend.core.audit import audit_log

# --------------------------------------------------------------------------
# Pipeline + schedule definitions
# --------------------------------------------------------------------------

EPHEMERAL_NOTICE_AR = (
    "قائمة الاعتمادات وسجل التشغيلات محفوظة في ذاكرة الخادم فقط "
    "(مؤقتة: تُفقد عند إعادة تشغيل الخادم أو إعادة النشر، ولا تُشارك بين النسخ). "
    "السجل الدائم هو سجل التدقيق."
)
EPHEMERAL_NOTICE_EN = (
    "Approvals queue and run log are in-memory only (ephemeral: lost on "
    "restart/redeploy, not shared across instances). The durable record "
    "is the audit log."
)

SCHEDULER_NOTE_AR = (
    "الجداول التالية تعريفات فقط: لا يوجد مجدول يعمل داخل الخادم حاليًا، "
    "ويلزم مجدول خارجي (cron) يستدعي POST /api/v1/automation/run في المواعيد المحددة."
)

# cron: standard 5-field expression (minute hour day-of-month month
# day-of-week; 0=Sunday), evaluated in the school's local timezone by the
# external scheduler. None = on demand only (a human uploads the file).
PIPELINES: dict[str, dict[str, Any]] = {
    "ai_ingestion": {
        "id": "ai_ingestion",
        "name_ar": "استيعاب النتائج بالذكاء الاصطناعي",
        "description_ar": (
            "استخراج درجات كشف النتيجة (PDF/صورة) بالذكاء الاصطناعي لتعبئة "
            "نموذج الإدخال؛ لا يُحفظ شيء قبل تأكيد بشري وفحص التحقق من الدرجات."
        ),
        "schedule": {"cron": None, "label_ar": "عند الطلب — عند رفع كشف نتيجة"},
        "sensitive": True,
        "requires_approval": True,  # human confirms extracted grades before save
        "requires_gemini": True,
        "requires_sheets": False,
        "extract_endpoint": "/api/v1/entry/extract-result",
    },
    "risk_scan": {
        "id": "risk_scan",
        "name_ar": "مسح الخطورة الأسبوعي",
        "description_ar": (
            "تقييم خطورة جميع الطلاب بمحرك التنبؤ وإنشاء مقترحات تدخل "
            "للخطورة العالية والمتوسطة بانتظار اعتماد بشري — لا تُطبق تلقائيًا."
        ),
        "schedule": {"cron": "0 7 * * 0", "label_ar": "أسبوعيًا — الأحد 07:00"},
        "sensitive": False,
        "requires_approval": True,  # its intervention suggestions do
        "requires_gemini": False,
        "requires_sheets": False,  # sample-cohort fallback, disclosed in result
    },
    "intervention_suggestions": {
        "id": "intervention_suggestions",
        "name_ar": "مقترحات التدخل",
        "description_ar": (
            "توليد مقترحات تدخل عربية مرتبة بالأولوية والمهلة من مستوى "
            "الخطورة وعواملها، وإضافتها لقائمة الاعتماد دون تكرار المعلّق منها."
        ),
        "schedule": {"cron": "30 7 * * 0", "label_ar": "أسبوعيًا — الأحد 07:30 (بعد مسح الخطورة)"},
        "sensitive": False,
        "requires_approval": True,
        "requires_gemini": False,
        "requires_sheets": False,
    },
    "monthly_reports": {
        "id": "monthly_reports",
        "name_ar": "التقارير الشهرية والإيميلات",
        "description_ar": (
            "إنشاء تقارير PDF الشهرية وإرسالها لأولياء الأمور. حساس: التشغيل "
            "ينشئ طلب اعتماد فقط، ولا يُرسل أي إيميل قبل موافقة بشرية."
        ),
        "schedule": {"cron": "0 8 1 * *", "label_ar": "شهريًا — اليوم الأول 08:00"},
        "sensitive": True,
        "requires_approval": True,
        "requires_gemini": False,  # template fallback exists without Gemini
        "requires_sheets": True,
    },
    "access_sync": {
        "id": "access_sync",
        "name_ar": "مزامنة صلاحيات الوصول",
        "description_ar": (
            "مزامنة صلاحيات ملفات/مجلدات التقارير في Drive وفق جهات الاتصال "
            "(ولي الأمر: ملف طالبه، المعلم/الإدارة: المجلد)."
        ),
        "schedule": {"cron": "0 6 * * *", "label_ar": "يوميًا — 06:00"},
        "sensitive": False,
        "requires_approval": False,
        "requires_gemini": False,
        "requires_sheets": True,
    },
    "demo_seed": {
        "id": "demo_seed",
        "name_ar": "البيانات التجريبية الواقعية",
        "description_ar": "تطبيق فوج تجريبي موسوم (36 طالبًا) لإظهار قوة النظام. للإدارة فقط وبطلب صريح.",
        "schedule": {"cron": "", "label_ar": "يدوي — عند الطلب فقط"},
        "sensitive": True,
        "requires_approval": False,
        "requires_gemini": False,
        "requires_sheets": True,
    },
    "data_quality": {
        "id": "data_quality",
        "name_ar": "فحص جودة البيانات",
        "description_ar": (
            "فحص سجلات الطلاب: حقول مفقودة وتكرار وتعارض وقيم خارج النطاق، "
            "قبل الاعتماد عليها في تحليل الذكاء الاصطناعي."
        ),
        "schedule": {"cron": "30 6 * * *", "label_ar": "يوميًا — 06:30"},
        "sensitive": False,
        "requires_approval": False,
        "requires_gemini": False,
        "requires_sheets": False,  # sample-cohort fallback, disclosed in result
    },
}

PIPELINE_IDS: tuple[str, ...] = tuple(PIPELINES)


def get_pipeline(pipeline_id: Any) -> dict[str, Any] | None:
    """Pipeline definition (deep copy) or None for an unknown id."""
    pipeline = PIPELINES.get(str(pipeline_id or "").strip())
    return copy.deepcopy(pipeline) if pipeline else None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Intervention suggestion generator (pure logic)
# --------------------------------------------------------------------------

_RISK_ALIASES = {
    "high": "High", "عالية": "High", "عالي": "High", "مرتفعة": "High", "مرتفع": "High",
    "medium": "Medium", "متوسطة": "Medium", "متوسط": "Medium",
    "low": "Low", "منخفضة": "Low", "منخفض": "Low",
}
RISK_LEVEL_AR = {"High": "عالية", "Medium": "متوسطة", "Low": "منخفضة"}
_PRIORITY_AR = {"high": "عالية", "medium": "متوسطة", "low": "منخفضة"}
_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}

# Factor rules: (predicate on the factor value, suggestion template).
# Values come from a scored student row (absences, failures, G1, ...) or
# from top-driver dicts ({feature, direction, raw_value}).
def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


_FACTOR_RULES: dict[str, list[tuple[Callable[[Any], bool], dict[str, Any]]]] = {
    "absences": [
        (lambda v: (_num(v) or 0) >= 10, {
            "action_ar": "تواصل فوري مع ولي الأمر لمعرفة سبب الغياب المتكرر ووضع خطة انتظام",
            "category_ar": "الانتظام والحضور", "owner_role_ar": "مرشد",
            "priority": "high", "due_days": 2,
            "reason_ar": "غياب مرتفع (10 أيام فأكثر) من أقوى مؤشرات التعثر",
        }),
        (lambda v: 5 <= (_num(v) or 0) < 10, {
            "action_ar": "متابعة الحضور أسبوعيًا وتنبيه ولي الأمر عند أي غياب جديد",
            "category_ar": "الانتظام والحضور", "owner_role_ar": "مرشد",
            "priority": "medium", "due_days": 7,
            "reason_ar": "غياب ملحوظ (5–9 أيام) يحتاج متابعة قبل أن يتفاقم",
        }),
    ],
    "failures": [
        (lambda v: (_num(v) or 0) >= 1, {
            "action_ar": "خطة دعم أكاديمي فردية مع مراجعة أسباب الرسوب السابق وبناء مهارات الأساس",
            "category_ar": "الدعم الأكاديمي", "owner_role_ar": "معلم",
            "priority": "high", "due_days": 5,
            "reason_ar": "وجود رسوب سابق يرفع احتمالية التعثر بشكل كبير",
        }),
    ],
    "G1": [
        (lambda v: _num(v) is not None and _num(v) < 8, {
            "action_ar": "حصص تقوية في المادة واختبار قصير لقياس التقدم خلال أسبوعين",
            "category_ar": "الدعم الأكاديمي", "owner_role_ar": "معلم",
            "priority": "high", "due_days": 7,
            "reason_ar": "درجة الفترة الأولى منخفضة جدًا (أقل من 8/20)",
        }),
        (lambda v: _num(v) is not None and 8 <= _num(v) < 11, {
            "action_ar": "واجبات موجهة ومراجعة أسبوعية لرفع درجة المادة قبل الفترة التالية",
            "category_ar": "الدعم الأكاديمي", "owner_role_ar": "معلم",
            "priority": "medium", "due_days": 10,
            "reason_ar": "درجة الفترة الأولى دون المتوسط (8–10/20)",
        }),
    ],
    "G2": [
        (lambda v: _num(v) is not None and _num(v) < 8, {
            "action_ar": "اجتماع عاجل مع ولي الأمر وخطة إنقاذ للمادة قبل نهاية الفصل",
            "category_ar": "الدعم الأكاديمي", "owner_role_ar": "مرشد",
            "priority": "high", "due_days": 3,
            "reason_ar": "درجة الفترة الثانية منخفضة جدًا (أقل من 8/20)",
        }),
    ],
    "studytime": [
        (lambda v: _num(v) is not None and _num(v) <= 1, {
            "action_ar": "بناء جدول مذاكرة يومي قصير مع متابعة ولي الأمر وتسجيل الالتزام",
            "category_ar": "عادات الدراسة", "owner_role_ar": "مرشد",
            "priority": "medium", "due_days": 7,
            "reason_ar": "وقت المذاكرة الأسبوعي في أدنى مستوى",
        }),
    ],
    "health": [
        (lambda v: _num(v) is not None and _num(v) <= 2, {
            "action_ar": "إحالة للفحص الصحي المدرسي ومتابعة أثر الحالة الصحية على الحضور والتحصيل",
            "category_ar": "الصحة", "owner_role_ar": "مرشد",
            "priority": "medium", "due_days": 7,
            "reason_ar": "تقييم الصحة منخفض وقد يؤثر على الانتظام",
        }),
    ],
    "famrel": [
        (lambda v: _num(v) is not None and _num(v) <= 2, {
            "action_ar": "جلسة إرشاد أسري لتعزيز الدعم والمتابعة المنزلية للطالب",
            "category_ar": "الدعم الأسري", "owner_role_ar": "أخصائي اجتماعي",
            "priority": "medium", "due_days": 10,
            "reason_ar": "العلاقة الأسرية ضعيفة وفق البيانات",
        }),
    ],
    "goout": [
        (lambda v: _num(v) is not None and _num(v) >= 4, {
            "action_ar": "اتفاق مع ولي الأمر على تنظيم وقت الخروج مع الأصدقاء وربطه بإنجاز الواجبات",
            "category_ar": "عادات الدراسة", "owner_role_ar": "مرشد",
            "priority": "low", "due_days": 14,
            "reason_ar": "الخروج المتكرر مع الأصدقاء قد يزاحم وقت المذاكرة",
        }),
    ],
    "internet": [
        (lambda v: str(v).strip().lower() in ("no", "لا", "false", "0"), {
            "action_ar": "توفير بدائل ورقية/مدرسية للمواد الرقمية حتى لا يتأثر الطالب بغياب الإنترنت",
            "category_ar": "الدعم الأكاديمي", "owner_role_ar": "معلم",
            "priority": "low", "due_days": 14,
            "reason_ar": "لا يتوفر اتصال إنترنت منزلي للطالب",
        }),
    ],
    "schoolsup": [
        (lambda v: str(v).strip().lower() in ("no", "لا", "false", "0"), {
            "action_ar": "إدراج الطالب في برنامج الدعم المدرسي الإضافي للمادة",
            "category_ar": "الدعم الأكاديمي", "owner_role_ar": "إدارة",
            "priority": "medium", "due_days": 10,
            "reason_ar": "الطالب غير مسجل في الدعم المدرسي الإضافي",
        }),
    ],
    "famsup": [
        (lambda v: str(v).strip().lower() in ("no", "لا", "false", "0"), {
            "action_ar": "تواصل مع الأسرة لشرح كيفية دعم الطالب دراسيًا في المنزل",
            "category_ar": "الدعم الأسري", "owner_role_ar": "أخصائي اجتماعي",
            "priority": "low", "due_days": 14,
            "reason_ar": "الدعم الدراسي الأسري غير متوفر وفق البيانات",
        }),
    ],
    "traveltime": [
        (lambda v: (_num(v) or 0) >= 3, {
            "action_ar": "مراعاة طول وقت التنقل في مواعيد الدعم والواجبات وبحث حلول نقل إن أمكن",
            "category_ar": "الانتظام والحضور", "owner_role_ar": "إدارة",
            "priority": "low", "due_days": 14,
            "reason_ar": "وقت التنقل إلى المدرسة طويل",
        }),
    ],
}

_BASE_SUGGESTIONS: dict[str, list[dict[str, Any]]] = {
    "High": [
        {
            "action_ar": "جلسة إرشادية فردية عاجلة مع الطالب لوضع خطة تحسين ومتابعة أسبوعية",
            "category_ar": "الإرشاد", "owner_role_ar": "مرشد",
            "priority": "high", "due_days": 2,
            "reason_ar": "خطورة تعثر عالية تتطلب تدخلًا مكثفًا فوريًا",
        },
        {
            "action_ar": "إشعار ولي الأمر بمستوى الخطورة والاتفاق على متابعة مشتركة",
            "category_ar": "الدعم الأسري", "owner_role_ar": "مرشد",
            "priority": "high", "due_days": 3,
            "reason_ar": "إشراك الأسرة مبكرًا عند الخطورة العالية",
        },
    ],
    "Medium": [
        {
            "action_ar": "جلسة متابعة إرشادية ومراجعة خطة المذاكرة والحضور",
            "category_ar": "الإرشاد", "owner_role_ar": "مرشد",
            "priority": "medium", "due_days": 7,
            "reason_ar": "خطورة متوسطة تستدعي متابعة موجهة قبل التفاقم",
        },
    ],
    "Low": [
        {
            "action_ar": "تعزيز إيجابي وتشجيع على الاستمرار مع متابعة دورية خفيفة",
            "category_ar": "التعزيز", "owner_role_ar": "معلم",
            "priority": "low", "due_days": 14,
            "reason_ar": "خطورة منخفضة: وقاية وتعزيز للاستمرار",
        },
    ],
}


def normalize_risk_level(value: Any) -> str:
    """'High'/'عالية'/... -> canonical 'High'|'Medium'|'Low' ('' unknown)."""
    return _RISK_ALIASES.get(str(value or "").strip().lower(), "")


def _factor_items(factors: Any) -> list[tuple[str, Any]]:
    """Accept a row dict, a {feature: value} dict, or top-driver dicts."""
    items: list[tuple[str, Any]] = []
    if isinstance(factors, dict):
        items = [(str(k), v) for k, v in factors.items()]
    elif isinstance(factors, (list, tuple)):
        for entry in factors:
            if isinstance(entry, dict) and entry.get("feature"):
                # Protective drivers must not trigger interventions.
                if str(entry.get("direction") or "increases_risk") != "increases_risk":
                    continue
                items.append((str(entry["feature"]), entry.get("raw_value")))
            elif isinstance(entry, str) and entry.strip():
                items.append((entry.strip(), None))
    return items


def suggest_interventions(
    risk_level: Any,
    factors: Any = None,
    *,
    max_suggestions: int = 6,
) -> list[dict[str, Any]]:
    """Arabic intervention suggestions for one student (pure, deterministic).

    ``factors``: scored-row dict, {feature: value} dict, top-driver dicts
    (``feature``/``direction``/``raw_value``), or plain feature names.
    Returns suggestions sorted by priority then due days, deduplicated by
    action, each ``{action_ar, category_ar, owner_role_ar, priority,
    priority_ar, due_days, reason_ar, factor}``. Unknown risk level -> [].
    Suggestions are proposals only: applying one requires human approval.
    """
    level = normalize_risk_level(risk_level)
    if not level:
        return []
    suggestions: list[dict[str, Any]] = []
    seen_actions: set[str] = set()

    def _add(template: dict[str, Any], factor: str) -> None:
        action = template["action_ar"]
        if action in seen_actions:
            return
        seen_actions.add(action)
        suggestions.append({
            **template,
            "priority_ar": _PRIORITY_AR[template["priority"]],
            "factor": factor,
        })

    for template in _BASE_SUGGESTIONS[level]:
        _add(template, "risk_level")
    for feature, value in _factor_items(factors):
        for predicate, template in _FACTOR_RULES.get(feature, []):
            # A bare feature name (value None) means "this factor drives
            # risk": apply its strongest rule without a threshold check.
            if value is None or predicate(value):
                _add(template, feature)
                break
    suggestions.sort(key=lambda s: (_PRIORITY_ORDER[s["priority"]], s["due_days"]))
    return suggestions[: max(1, int(max_suggestions))]


# --------------------------------------------------------------------------
# Payload sanitization (queue never stores PII or secrets)
# --------------------------------------------------------------------------

_FORBIDDEN_KEY_PARTS = (
    "token", "secret", "password", "passwd", "api_key", "apikey", "code",
    "otp", "name", "email", "phone", "mobile", "national_id", "iqama",
    "الاسم", "البريد", "الجوال", "الهاتف",
)


def sanitize_payload(payload: Any) -> Any:
    """Deep-copy ``payload`` dropping PII/credential-looking keys."""
    if isinstance(payload, dict):
        return {
            str(k): sanitize_payload(v)
            for k, v in payload.items()
            if not any(part in str(k).lower() for part in _FORBIDDEN_KEY_PARTS)
        }
    if isinstance(payload, (list, tuple)):
        return [sanitize_payload(v) for v in payload]
    return payload


# --------------------------------------------------------------------------
# Approvals queue (in-memory, thread-safe, capped, ephemeral)
# --------------------------------------------------------------------------

APPROVAL_STATUSES = (
    "pending", "approved", "rejected", "applied",
    "approved_pending_manual_trigger", "apply_failed",
)
MAX_APPROVALS = 500


class ApprovalNotFound(KeyError):
    """Unknown approval id."""


class ApprovalAlreadyDecided(ValueError):
    """Approval item is no longer pending (double-decide guard)."""


class ApprovalsQueue:
    """Human-confirmation queue for sensitive automation actions.

    Thread-safe; every read returns deep copies. ``add`` with a
    ``dedupe_key`` returns the existing *pending* item instead of piling
    up duplicates on repeated pipeline runs. Capped at ``max_items``:
    oldest decided items are evicted first, then oldest overall.
    Add/decide events are audit-logged via ``audit_hook`` (default: the
    existing ``backend.core.audit.audit_log``).
    """

    def __init__(
        self,
        max_items: int = MAX_APPROVALS,
        audit_hook: Callable[..., None] | None = None,
    ) -> None:
        self._max_items = max(1, int(max_items))
        # None -> module-level audit_log, resolved at call time so the
        # hook can be rewired (tests, alternative audit sinks).
        self._audit_hook = audit_hook
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}

    # -- internals ---------------------------------------------------------
    def _audit(self, **kwargs: Any) -> None:
        try:
            (self._audit_hook or audit_log)(**kwargs)
        except Exception:
            pass  # auditing must never break the queue operation

    def _evict_locked(self) -> None:
        while len(self._items) > self._max_items:
            decided = [i for i in self._items.values() if i["status"] != "pending"]
            pool = decided or list(self._items.values())
            oldest = min(pool, key=lambda i: i["created_at"])
            del self._items[oldest["id"]]

    # -- public API --------------------------------------------------------
    def add(
        self,
        *,
        kind: str,
        pipeline: str,
        title_ar: str,
        payload: dict[str, Any] | None = None,
        dedupe_key: str = "",
        actor: str = "",
        role: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Add a pending item; returns ``(item, created)``.

        ``created`` is False when a pending item with the same
        ``dedupe_key`` already exists (that item is returned unchanged).
        """
        with self._lock:
            if dedupe_key:
                for existing in self._items.values():
                    if existing["status"] == "pending" and \
                            existing.get("dedupe_key") == dedupe_key:
                        return copy.deepcopy(existing), False
            item = {
                "id": uuid.uuid4().hex[:16],
                "kind": str(kind),
                "pipeline": str(pipeline),
                "title_ar": str(title_ar),
                "payload": sanitize_payload(payload or {}),
                "dedupe_key": str(dedupe_key or ""),
                "status": "pending",
                "created_at": _now_iso(),
                "created_by": str(actor or ""),
                "decided_at": None,
                "decided_by": "",
                "decision": None,
                "apply_result": None,
            }
            self._items[item["id"]] = item
            self._evict_locked()
            snapshot = copy.deepcopy(item)
        self._audit(
            actor=actor, role=role,
            action="إنشاء طلب اعتماد أتمتة",
            target=f"{pipeline}/{snapshot['id']}",
            details=f"النوع: {kind} — {title_ar}",
        )
        return snapshot, True

    def get(self, approval_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._items.get(str(approval_id or "").strip())
            if item is None:
                raise ApprovalNotFound(str(approval_id))
            return copy.deepcopy(item)

    def list(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Newest first, optionally filtered by status."""
        with self._lock:
            items = sorted(
                self._items.values(), key=lambda i: i["created_at"], reverse=True
            )
            if status:
                items = [i for i in items if i["status"] == status]
            return copy.deepcopy(items[: max(1, int(limit))])

    def pending_count(self, pipeline: str | None = None) -> int:
        with self._lock:
            return sum(
                1 for i in self._items.values()
                if i["status"] == "pending"
                and (pipeline is None or i["pipeline"] == pipeline)
            )

    def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        actor: str = "",
        role: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """Record the human decision (pending -> approved|rejected).

        Applying an approved item is the caller's job (api/main.py), which
        then calls :meth:`mark_apply_result`. Raises ApprovalNotFound /
        ApprovalAlreadyDecided so double-decides fail loudly (HTTP 409).
        """
        with self._lock:
            item = self._items.get(str(approval_id or "").strip())
            if item is None:
                raise ApprovalNotFound(str(approval_id))
            if item["status"] != "pending":
                raise ApprovalAlreadyDecided(item["status"])
            item["status"] = "approved" if approve else "rejected"
            item["decision"] = "approved" if approve else "rejected"
            item["decided_at"] = _now_iso()
            item["decided_by"] = str(actor or "")
            if note:
                item["decision_note_ar"] = str(note)[:500]
            snapshot = copy.deepcopy(item)
        self._audit(
            actor=actor, role=role,
            action="اعتماد طلب أتمتة" if approve else "رفض طلب أتمتة",
            target=f"{snapshot['pipeline']}/{snapshot['id']}",
            details=f"النوع: {snapshot['kind']} — {snapshot['title_ar']}",
        )
        return snapshot

    def mark_apply_result(
        self,
        approval_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record the apply outcome of an approved item.

        ``status``: applied | approved_pending_manual_trigger | apply_failed.
        """
        if status not in ("applied", "approved_pending_manual_trigger",
                          "apply_failed"):
            raise ValueError(f"invalid apply status: {status}")
        with self._lock:
            item = self._items.get(str(approval_id or "").strip())
            if item is None:
                raise ApprovalNotFound(str(approval_id))
            item["status"] = status
            item["apply_result"] = sanitize_payload(result or {})
            item["applied_at"] = _now_iso()
            return copy.deepcopy(item)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# --------------------------------------------------------------------------
# Run log (in-memory, thread-safe, capped, ephemeral)
# --------------------------------------------------------------------------

MAX_RUNS = 100


class RunLog:
    """Capped log of pipeline runs (newest first on read)."""

    def __init__(self, max_runs: int = MAX_RUNS) -> None:
        self._lock = threading.Lock()
        self._runs: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_runs)))

    def record(self, run: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "id": uuid.uuid4().hex[:16],
            "pipeline": str(run.get("pipeline") or ""),
            "status": str(run.get("status") or "completed"),
            "started_at": run.get("started_at") or _now_iso(),
            "finished_at": _now_iso(),
            "actor": str(run.get("actor") or ""),
            "summary_ar": str(run.get("summary_ar") or ""),
            "details": sanitize_payload(run.get("details") or {}),
        }
        with self._lock:
            self._runs.append(entry)
        return copy.deepcopy(entry)

    def list(self, *, limit: int = 20, pipeline: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            runs = list(reversed(self._runs))
        if pipeline:
            runs = [r for r in runs if r["pipeline"] == pipeline]
        return copy.deepcopy(runs[: max(1, int(limit))])

    def last_for(self, pipeline: str) -> dict[str, Any] | None:
        runs = self.list(limit=1, pipeline=pipeline)
        return runs[0] if runs else None

    def clear(self) -> None:
        with self._lock:
            self._runs.clear()


# Module-level singletons used by api/main.py (single-process deployment).
approvals_queue = ApprovalsQueue()
run_log = RunLog()


def reset_state() -> None:
    """Clear queue + run log (tests / operator reset)."""
    approvals_queue.clear()
    run_log.clear()


# --------------------------------------------------------------------------
# Status assembly (pure given the configured booleans)
# --------------------------------------------------------------------------

def build_status(
    *,
    gemini_key_present: bool,
    sheets_transport_present: bool,
    queue: ApprovalsQueue | None = None,
    runs: RunLog | None = None,
) -> dict[str, Any]:
    """Automation status payload. Booleans only — never key/token values."""
    queue = queue or approvals_queue
    runs = runs or run_log
    pipelines: list[dict[str, Any]] = []
    for definition in PIPELINES.values():
        missing_ar: list[str] = []
        if definition["requires_gemini"] and not gemini_key_present:
            missing_ar.append("مفتاح Gemini غير مضبوط على الخادم")
        if definition["requires_sheets"] and not sheets_transport_present:
            missing_ar.append("رابط مزامنة جداول البيانات (Apps Script) غير مضبوط")
        last_run = runs.last_for(definition["id"])
        pipelines.append({
            **copy.deepcopy(definition),
            "configured": not missing_ar,
            "missing_ar": missing_ar,
            "gemini_key_present": bool(gemini_key_present),
            "sheets_transport_present": bool(sheets_transport_present),
            "pending_approvals": queue.pending_count(definition["id"]),
            "last_run": last_run,
        })
    return {
        "pipelines": pipelines,
        "pending_approvals_count": queue.pending_count(),
        "recent_runs": runs.list(limit=20),
        "configured": {
            "gemini_key_present": bool(gemini_key_present),
            "sheets_transport_present": bool(sheets_transport_present),
        },
        "scheduler": {
            "active": False,
            "definitions_only": True,
            "note_ar": SCHEDULER_NOTE_AR,
        },
        "human_confirmation_ar": (
            "الإجراءات الحساسة (التدخلات، التقارير الشهرية وإيميلاتها، حفظ "
            "الدرجات المستخرجة) لا تُطبق تلقائيًا أبدًا؛ تنشئ طلب اعتماد "
            "ينتظر موافقة الإدارة أو المرشد."
        ),
        "ephemeral": True,
        "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
        "ephemeral_notice_en": EPHEMERAL_NOTICE_EN,
    }
