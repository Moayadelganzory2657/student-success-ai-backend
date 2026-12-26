"""Configurable AI & Local Fallback Executive/Specialist Report Generator with Strict PDPL Scrubbing."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

import httpx
import pandas as pd
from pydantic import BaseModel, Field

from backend.core.config import (
    DEFAULT_PROVIDER_MODELS,
    POC_DISCLAIMER_AR,
    POC_DISCLAIMER_EN,
    get_settings,
)
from backend.core.interventions import generate_student_improvement_plan, get_grounded_recommendations
from backend.core.ml_engine import (
    compute_local_attributions,
    detect_pii_columns,
    get_model_and_info,
    get_top_drivers_list,
    load_default_data,
    normalize_batch_payload,
    normalize_student_payload,
    score_dataframe,
)
from backend.core.sources_catalog import get_course_alignment

AudienceType = Literal["management", "specialist", "student_plan"]
LanguageType = Literal["ar", "bilingual"]
HorizonType = Literal["early", "late"]
ProviderType = Literal["local_fallback", "openai", "gemini", "anthropic", "openai_compatible"]

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", re.IGNORECASE)
_SAUDI_ID_RE = re.compile(r"(?<!\d)[12]\d{9}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?966|00966|05|\+\d{1,3})[\s\-]?\d(?:[\s\-]?\d){6,12}(?!\d)")

OUTBOUND_EXCLUDED_FIELDS: set[str] = {
    "counselor_notes",
    "notes",
    "teacher_notes",
    "free_text",
    "comments",
}


class AIReporterError(RuntimeError):
    """Raised when an upstream AI API request fails and fallback is disabled."""

    def __init__(self, message: str, message_ar: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.message_ar = message_ar
        self.status_code = status_code


class AIConfig(BaseModel):
    provider: ProviderType = "local_fallback"
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    allow_fallback: bool = True


class ReportGenerationRequest(BaseModel):
    audience: AudienceType = "management"
    language: LanguageType = "ar"
    horizon: HorizonType = "early"
    student_ids: list[str] | None = None
    student_payload: dict[str, Any] | None = None
    students: list[dict[str, Any]] | None = None
    cohort_summary: dict[str, Any] | None = None
    ai_config: AIConfig | None = None


def scrub_pdpl_text(text: str) -> str:
    """Redact emails, phone numbers, and 10-digit Saudi National IDs / Iqama numbers."""
    if not text:
        return text
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = _SAUDI_ID_RE.sub("[REDACTED_SAUDI_ID]", cleaned)
    return cleaned


def _sanitize_value_for_outbound(val: Any) -> Any:
    if isinstance(val, str):
        return scrub_pdpl_text(val)
    if isinstance(val, dict):
        return sanitize_payload_for_outbound(val)
    if isinstance(val, list):
        return [_sanitize_value_for_outbound(v) for v in val]
    return val


def sanitize_payload_for_outbound(record: dict[str, Any]) -> dict[str, Any]:
    """
    Remove all PII columns, counselor_notes, and free-text personal fields,
    and regex-scrub remaining string values before any outbound AI API call.
    """
    pii_cols = set(detect_pii_columns(list(record.keys())))
    sanitized: dict[str, Any] = {}
    for key, val in record.items():
        key_norm = str(key).strip().lower()
        if key in pii_cols or key_norm in OUTBOUND_EXCLUDED_FIELDS:
            continue
        sanitized[key] = _sanitize_value_for_outbound(val)
    return sanitized


def _resolve_target_context(req: ReportGenerationRequest) -> dict[str, Any]:
    """Score or assemble the cohort & student improvement plans from flexible request inputs."""
    model, active_info, metrics = get_model_and_info(req.horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]
    best_name: str = active_info["best_model"]
    best_metrics = active_info["metrics"][best_name]

    scored_df: pd.DataFrame | None = None
    target_rows_df: pd.DataFrame | None = None
    local_counselor_notes: dict[str, str] = {}

    if req.student_payload is not None:
        norm_df = normalize_student_payload(req.student_payload, horizon=req.horizon)
        scored_df = score_dataframe(norm_df, model, feature_cols)
        target_rows_df = scored_df
        if "counselor_notes" in norm_df.columns:
            sid = str(scored_df.iloc[0]["student_id"])
            note = str(norm_df.iloc[0]["counselor_notes"])
            if note.strip():
                local_counselor_notes[sid] = note.strip()
    elif req.students is not None and len(req.students) > 0:
        # Handle inline scored or raw student records
        raw_df = pd.DataFrame(req.students)
        for idx, rec in enumerate(req.students):
            note = rec.get("counselor_notes")
            if note:
                sid = str(rec.get("student_id") or f"BAT-{idx + 1:03d}")
                local_counselor_notes[sid] = str(note)
        if all(c in raw_df.columns for c in feature_cols):
            # Enforce anti-leakage for early/late before scoring
            work_df = raw_df.drop(columns=["G3"], errors="ignore")
            if req.horizon == "early":
                work_df = work_df.drop(columns=["G2"], errors="ignore")
            scored_df = score_dataframe(work_df, model, feature_cols)
        else:
            norm_df = normalize_batch_payload(req.students, horizon=req.horizon)
            scored_df = score_dataframe(norm_df, model, feature_cols)
        target_rows_df = scored_df
    elif req.student_ids:
        default_df = load_default_data()
        full_scored = score_dataframe(default_df, model, feature_cols)
        wanted = {str(s).strip() for s in req.student_ids}
        subset = full_scored[full_scored["student_id"].isin(wanted)].copy()
        if subset.empty:
            subset = full_scored.sort_values("risk_probability", ascending=False).head(3)
        scored_df = full_scored
        target_rows_df = subset
    elif req.cohort_summary is not None:
        # Custom cohort summary provided without raw rows
        scored_df = None
        target_rows_df = None
    else:
        default_df = load_default_data()
        scored_df = score_dataframe(default_df, model, feature_cols)
        target_rows_df = scored_df.sort_values("risk_probability", ascending=False).head(3)

    # Build cohort KPI summary
    if req.cohort_summary is not None and scored_df is None:
        cohort_kpis = dict(req.cohort_summary)
    elif scored_df is not None:
        total_n = len(scored_df)
        high_n = int((scored_df["risk_level"] == "High").sum())
        med_n = int((scored_df["risk_level"] == "Medium").sum())
        low_n = int((scored_df["risk_level"] == "Low").sum())
        cohort_kpis = {
            "total_students": total_n,
            "high_risk_count": high_n,
            "medium_risk_count": med_n,
            "low_risk_count": low_n,
            "high_risk_pct": round(high_n / max(total_n, 1) * 100, 1),
            "medium_risk_pct": round(med_n / max(total_n, 1) * 100, 1),
            "low_risk_pct": round(low_n / max(total_n, 1) * 100, 1),
            "avg_risk_percent": round(float(scored_df["risk_percent"].mean()), 1) if total_n else 0.0,
        }
        if req.cohort_summary:
            cohort_kpis.update(req.cohort_summary)
    else:
        cohort_kpis = {}

    # Compute local attributions & improvement plans for priority students (up to 5)
    student_plans: list[dict[str, Any]] = []
    student_snapshots: list[dict[str, Any]] = []
    if target_rows_df is not None and not target_rows_df.empty:
        focus_df = target_rows_df.sort_values("risk_probability", ascending=False).head(5).copy()
        attrib = compute_local_attributions(focus_df, model, feature_cols, cat_cols)
        for idx in range(len(focus_df)):
            row = focus_df.iloc[idx]
            drivers = get_top_drivers_list(
                row,
                attrib["contrib_matrix"][idx],
                attrib["orig_features"],
                unit_label=attrib["unit_label"],
                method_label=attrib["method_label"],
                top_k=5,
            )
            plan = generate_student_improvement_plan(row, horizon=req.horizon, top_drivers=drivers)
            student_plans.append(plan)
            sid = str(row["student_id"])
            snap: dict[str, Any] = {
                "student_id": sid,
                "subject": str(row.get("subject", "N/A")),
                "risk_probability": float(row["risk_probability"]),
                "risk_percent": float(row["risk_percent"]),
                "risk_level": str(row["risk_level"]),
                "G1": None if pd.isna(row.get("G1")) else float(row.get("G1")),
                "absences": None if pd.isna(row.get("absences")) else float(row.get("absences")),
                "top_drivers": drivers,
                "grounded_source_ids": [c["source_id"] for c in plan["grounded_citations"]],
            }
            if req.horizon == "late" and "G2" in row.index and pd.notna(row.get("G2")):
                snap["G2"] = float(row.get("G2"))
            if sid in local_counselor_notes:
                snap["counselor_notes_local_only"] = local_counselor_notes[sid]
            student_snapshots.append(snap)

    return {
        "horizon": req.horizon,
        "model_name": best_name,
        "model_metrics": best_metrics,
        "thresholds": metrics["risk_thresholds"],
        "cohort_kpis": cohort_kpis,
        "student_snapshots": student_snapshots,
        "student_plans": student_plans,
        "local_counselor_notes": local_counselor_notes,
        "course_alignment": get_course_alignment(),
    }


def _build_outbound_prompt(req: ReportGenerationRequest, context: dict[str, Any]) -> tuple[str, str]:
    """Construct PDPL-scrubbed system and user prompts for external AI providers."""
    safe_cohort = sanitize_payload_for_outbound(context["cohort_kpis"])
    safe_snapshots = []
    for snap in context["student_snapshots"]:
        s_copy = dict(snap)
        s_copy.pop("counselor_notes_local_only", None)
        safe_snapshots.append(sanitize_payload_for_outbound(s_copy))

    safe_plans_brief = []
    for plan in context["student_plans"]:
        safe_plans_brief.append(
            sanitize_payload_for_outbound(
                {
                    "student_id": plan["student_id"],
                    "risk_level": plan["risk_level"],
                    "risk_percent": plan["risk_percent"],
                    "priority_tier_ar": plan["priority_tier_ar"],
                    "measurable_kpis": plan["measurable_kpis"],
                    "citations": [
                        {
                            "source_id": c["source_id"],
                            "citation_apa": c["citation_apa"],
                            "local_file": c["local_file"],
                        }
                        for c in plan["grounded_citations"]
                    ],
                    "weekly_milestones": plan["weekly_milestones"],
                }
            )
        )

    audience_label = {
        "management": "School Executive Management (إدارة مدارس الرياض)",
        "specialist": "Social Worker & Behavioral Psychologist Specialist (الأخصائي الاجتماعي والمرشد النفسي)",
        "student_plan": "Direct Actionable Student Improvement Plan (خطة تحسين الطالب المباشرة)",
    }[req.audience]

    lang_instruction = (
        "Write primarily in clear, formal Arabic suitable for Saudi school leadership and specialists."
        if req.language == "ar"
        else "Write in bilingual Arabic + English (Arabic primary with concise English technical subtitles)."
    )

    system_prompt = (
        "You are an educational AI & school social work specialist assistant for Riyadh Schools. "
        f"{lang_instruction} "
        "CRITICAL GOVERNANCE RULES: "
        "1) Explicitly note the PoC UCI dataset disclaimer and PDPL privacy compliance. "
        "2) Never fabricate student names or personal data; only use anonymized IDs provided. "
        "3) Cite only the exact grounded source_ids and APA citations provided in the JSON context. "
        "4) Frame all predictions as Human-in-the-Loop probabilistic decision support, never automated punishment. "
        "5) Include Dr. Sherif Tawfik's Learning Agentic AI 4-stage cycle (Perception -> Planning -> Execution -> Learning/Feedback). "
        "Output structured Markdown with clear headings: PoC/PDPL Notice, Quantitative Summary, Risk Drivers, "
        "Grounded Interventions (Social Work & Behavioral Psychology), Direct 3-Week Improvement Plan, and Course Alignment."
    )

    payload_obj = {
        "target_audience": audience_label,
        "prediction_horizon": req.horizon,
        "selected_model": context["model_name"],
        "model_metrics": context["model_metrics"],
        "risk_thresholds": context["thresholds"],
        "cohort_summary": safe_cohort,
        "student_snapshots": safe_snapshots,
        "grounded_improvement_plans": safe_plans_brief,
    }
    user_prompt = scrub_pdpl_text(
        f"Generate a complete {audience_label} report in Markdown from this PDPL-sanitized payload:\n\n"
        + json.dumps(payload_obj, ensure_ascii=False, indent=2)
    )
    return system_prompt, user_prompt


def _call_external_ai(
    provider: ProviderType,
    api_key: str,
    model: str,
    base_url: str,
    system_prompt: str,
    user_prompt: str,
) -> str:
    """Invoke OpenAI, OpenAI-Compatible, Gemini, or Anthropic APIs via httpx."""
    timeout = httpx.Timeout(30.0, connect=10.0)
    with httpx.Client(timeout=timeout) as client:
        if provider in ("openai", "openai_compatible"):
            root = (base_url or "https://api.openai.com/v1").rstrip("/")
            url = root if root.endswith("/chat/completions") else f"{root}/chat/completions"
            resp = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.3,
                },
            )
            if resp.status_code >= 400:
                raise AIReporterError(
                    f"OpenAI-compatible API error ({resp.status_code}): {resp.text[:300]}",
                    f"فشل الاتصال بخدمة الذكاء الاصطناعي ({resp.status_code}).",
                )
            data = resp.json()
            try:
                return str(data["choices"][0]["message"]["content"]).strip()
            except (KeyError, IndexError, TypeError) as exc:
                raise AIReporterError(
                    f"Unexpected OpenAI response format: {data}",
                    "تنسيق استجابة غير متوقع من مزود OpenAI.",
                ) from exc

        if provider == "gemini":
            root = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
            url = f"{root}/models/{model}:generateContent?key={api_key}"
            resp = client.post(
                url,
                headers={"Content-Type": "application/json"},
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {"temperature": 0.3},
                },
            )
            if resp.status_code >= 400:
                raise AIReporterError(
                    f"Gemini API error ({resp.status_code}): {resp.text[:300]}",
                    f"فشل الاتصال بخدمة Google Gemini ({resp.status_code}).",
                )
            data = resp.json()
            try:
                parts = data["candidates"][0]["content"]["parts"]
                return "\n".join(str(p.get("text", "")) for p in parts).strip()
            except (KeyError, IndexError, TypeError) as exc:
                raise AIReporterError(
                    f"Unexpected Gemini response format: {data}",
                    "تنسيق استجابة غير متوقع من مزود Gemini.",
                ) from exc

        if provider == "anthropic":
            root = (base_url or "https://api.anthropic.com/v1").rstrip("/")
            url = root if root.endswith("/messages") else f"{root}/messages"
            resp = client.post(
                url,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 2048,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_prompt}],
                },
            )
            if resp.status_code >= 400:
                raise AIReporterError(
                    f"Anthropic API error ({resp.status_code}): {resp.text[:300]}",
                    f"فشل الاتصال بخدمة Anthropic Claude ({resp.status_code}).",
                )
            data = resp.json()
            try:
                blocks = data["content"]
                return "\n".join(
                    str(b.get("text", "")) for b in blocks if isinstance(b, dict)
                ).strip()
            except (KeyError, TypeError) as exc:
                raise AIReporterError(
                    f"Unexpected Anthropic response format: {data}",
                    "تنسيق استجابة غير متوقع من مزود Anthropic.",
                ) from exc

    raise AIReporterError(
        f"Unsupported AI provider '{provider}'.",
        f"مزود الذكاء الاصطناعي '{provider}' غير مدعوم.",
        status_code=400,
    )


def _build_local_fallback_sections(
    req: ReportGenerationRequest, context: dict[str, Any]
) -> dict[str, str]:
    """Generate deterministic, grounded Arabic/bilingual report sections without external API keys."""
    bilingual = req.language == "bilingual"
    horizon_ar = "التنبؤ المبكر (G1 فقط — دون تسريب G2/G3)" if req.horizon == "early" else "التنبؤ المتأخر (G1 + G2 — دون G3)"
    m = context["model_metrics"]
    kpis = context["cohort_kpis"]
    plans: list[dict[str, Any]] = context["student_plans"]
    snaps: list[dict[str, Any]] = context["student_snapshots"]
    local_notes: dict[str, str] = context.get("local_counselor_notes", {})

    audience_titles = {
        "management": "التقرير التنفيذي لإدارة مدارس الرياض" + (" | Executive Management Report" if bilingual else ""),
        "specialist": "التقرير التخصصي للمرشد والأخصائي الاجتماعي والنفسي" + (" | Specialist Psychosocial Report" if bilingual else ""),
        "student_plan": "تقرير خطة التحسين الفردية المباشرة للطالب" + (" | Direct Student Improvement Plan" if bilingual else ""),
    }

    sec_governance = (
        f"### 1. إشعار الحوكمة والخصوصية (PDPL & PoC)\n"
        f"- {POC_DISCLAIMER_AR}\n"
        + (f"- {POC_DISCLAIMER_EN}\n" if bilingual else "")
        + f"- نمط التنبؤ المفعّل: **{horizon_ar}** | النموذج المعتمد: **{context['model_name']}**."
    )

    sec_quant = (
        f"### 2. الملخص الكمي وأداء النموذج\n"
        f"- **مؤشرات الفوج/العينة:** إجمالي الطلاب = **{kpis.get('total_students', 0)}** | "
        f"خطورة مرتفعة (≥65%) = **{kpis.get('high_risk_count', 0)}** ({kpis.get('high_risk_pct', 0)}%) | "
        f"خطورة متوسطة (35%–64.9%) = **{kpis.get('medium_risk_count', 0)}** ({kpis.get('medium_risk_pct', 0)}%) | "
        f"خطورة منخفضة (<35%) = **{kpis.get('low_risk_count', 0)}** ({kpis.get('low_risk_pct', 0)}%).\n"
        f"- **موثوقية النموذج ({context['model_name']}):** "
        f"Test Recall = **{m['test_recall'] * 100:.1f}%** | "
        f"Test F1 = **{m['test_f1'] * 100:.1f}%** | "
        f"Test ROC-AUC = **{m['test_roc_auc']:.3f}** | "
        f"CV Selection Score = **{m['cv_selection_score']:.4f}**."
    )

    driver_lines = []
    for snap in snaps:
        d_txt = "، ".join(
            f"{d['label_ar']} ({d['raw_value']} -> {d['contribution']:+.3f})"
            for d in snap["top_drivers"][:3]
        )
        note_line = (
            f" | *ملاحظة محلية للمرشد (غير مرسلة للخارج):* {local_notes[snap['student_id']]}"
            if snap["student_id"] in local_notes
            else ""
        )
        driver_lines.append(
            f"- **{snap['student_id']}** ({snap['subject']} | خطورة: **{snap['risk_percent']:.1f}% — {snap['risk_level']}**): {d_txt}{note_line}"
        )
    sec_drivers = "### 3. تحليل دوافع الخطورة والتفسير المحلي\n" + (
        "\n".join(driver_lines) if driver_lines else "- تم تلخيص مؤشرات الفوج الكلية دون تحديد طلاب فرديين."
    )

    # Deduplicated citations across plans
    cit_seen: dict[str, dict[str, Any]] = {}
    sw_items: list[str] = []
    bp_items: list[str] = []
    for plan in plans:
        for cit in plan["grounded_citations"]:
            cit_seen[cit["source_id"]] = cit
        for rec in plan["social_work_interventions"]:
            line = f"- **[{', '.join(rec['source_ids'])}] {rec['category_ar']}:** {rec['detail_ar']}"
            if line not in sw_items:
                sw_items.append(line)
        for rec in plan["behavioral_psychology_interventions"]:
            line = f"- **[{', '.join(rec['source_ids'])}] {rec['category_ar']}:** {rec['detail_ar']}"
            if line not in bp_items:
                bp_items.append(line)

    cit_lines = [
        f"- **{c['source_id']}**: {c['citation_apa']} (الملف المحلي: `{c['local_file']}`)"
        for c in cit_seen.values()
    ]
    sec_grounded = (
        "### 4. استراتيجية التدخل المؤصلة في الخدمة الاجتماعية وعلم النفس السلوكي\n"
        "#### أ) تدخلات الخدمة الاجتماعية (Social Work)\n"
        + ("\n".join(sw_items) if sw_items else "- متابعة وقائية أسرية-مدرسية وفق منظور الشخص في البيئة (PIE).")
        + "\n\n#### ب) تدخلات علم النفس السلوكي والتربوي (Behavioral Psychology)\n"
        + ("\n".join(bp_items) if bp_items else "- تعزيز التعلّم المنظّم ذاتياً ونظام الدعم متعدد المستويات (PBIS/MTSS).")
        + "\n\n#### ج) المراجع العلمية المحققة (R2 Verified Citations)\n"
        + ("\n".join(cit_lines) if cit_lines else "- يرجى مراجعة سجل المصادر العلمية الموثقة.")
    )

    plan_blocks = []
    for plan in plans[:3]:
        actions_txt = "\n".join(
            f"  - **{a['role_ar']}:** {a['action_ar']} ({', '.join(a['source_ids'])})"
            for a in plan["immediate_actions_48h"]
        )
        weeks_txt = "\n".join(
            f"  - **الأسبوع {w['week_number']} ({w['focus_ar']}):** الطالب: {w['student_task_ar']} | المؤشر المستهدف: {w['target_kpi_ar']}"
            for w in plan["weekly_milestones"]
        )
        kpis_txt = "\n".join(
            f"  - {k['metric_ar']}: الحالي `{k['baseline']}` -> المستهدف `{k['target']}`"
            for k in plan["measurable_kpis"]
        )
        plan_blocks.append(
            f"#### الطالب {plan['student_id']} — {plan['priority_tier_ar']}\n"
            f"{plan['executive_summary_ar']}\n"
            f"- **إجراءات الـ 48 ساعة الأولى:**\n{actions_txt}\n"
            f"- **خطة الـ 3 أسابيع:**\n{weeks_txt}\n"
            f"- **مؤشرات الأداء القابلة للقياس:**\n{kpis_txt}"
        )
    sec_plan = "### 5. خطة تحسين الطالب المباشرة (3 أسابيع)\n" + (
        "\n\n".join(plan_blocks) if plan_blocks else "- اختر طالباً محدداً لعرض خطة التحسين التفصيلية ذات الـ 3 أسابيع."
    )

    ca = context["course_alignment"]
    sec_course = (
        f"### 6. الربط بمحتوى المقرر الأكاديمي ({ca.get('course_name', '')} — {ca.get('instructor', '')})\n"
        "- **دورة الذكاء الاصطناعي الوكيلي التعلّمي (Learning Agentic AI):** "
        "1) الإدراك والذاكرة المحدودة (`lect_2`, `lect_3`) -> "
        "2) وحدة التخطيط والمنفعة بعتبات 0.35/0.65 (`lect_4`, الميد ترم Q7) -> "
        "3) وحدة التنفيذ والتقارير والمزامنة (`lect_4`, `lect_2` SaaS/PaaS) -> "
        "4) وحدة التعلّم والتأمل والرقابة البشرية HITL (`lect_3` مقارنة ذكاء الإنسان والآلة، `lect_4` Reflective Agents)."
    )

    return {
        "title": audience_titles[req.audience],
        "governance_pdpl": sec_governance,
        "quantitative_summary": sec_quant,
        "risk_drivers": sec_drivers,
        "grounded_interventions": sec_grounded,
        "improvement_plan": sec_plan,
        "course_alignment": sec_course,
    }


def generate_report(req: ReportGenerationRequest) -> dict[str, Any]:
    """
    Generate an executive/specialist report or student improvement plan using either:
      - External configurable AI API (OpenAI, OpenAI-compatible, Gemini, Anthropic) with PDPL scrubbing
      - Deterministic local fallback when provider=='local_fallback', API key is blank, or upstream fails with allow_fallback=True
    """
    settings = get_settings()
    cfg = req.ai_config or AIConfig()
    provider: ProviderType = cfg.provider or settings.AI_PROVIDER
    api_key = (cfg.api_key or settings.AI_API_KEY or "").strip()
    model = (cfg.model or settings.AI_MODEL or DEFAULT_PROVIDER_MODELS.get(provider, "")).strip()
    base_url = (cfg.base_url or settings.AI_BASE_URL or "").strip()
    allow_fallback = cfg.allow_fallback

    context = _resolve_target_context(req)
    sections = _build_local_fallback_sections(req, context)
    local_markdown = "\n\n".join(
        [
            f"# {sections['title']}",
            sections["governance_pdpl"],
            sections["quantitative_summary"],
            sections["risk_drivers"],
            sections["grounded_interventions"],
            sections["improvement_plan"],
            sections["course_alignment"],
        ]
    )

    if provider == "local_fallback":
        return {
            "generation_mode": "local_fallback",
            "provider_used": "local_fallback",
            "model_used": DEFAULT_PROVIDER_MODELS["local_fallback"],
            "fallback_reason": "Local deterministic grounded mode selected.",
            "pdpl_sanitized": True,
            "report_markdown": local_markdown,
            "sections": sections,
            "student_plans": context["student_plans"],
        }

    if not api_key:
        if allow_fallback:
            return {
                "generation_mode": "local_fallback",
                "provider_used": "local_fallback",
                "model_used": DEFAULT_PROVIDER_MODELS["local_fallback"],
                "fallback_reason": f"No API key provided for '{provider}'; switched cleanly to local fallback.",
                "pdpl_sanitized": True,
                "report_markdown": local_markdown,
                "sections": sections,
                "student_plans": context["student_plans"],
            }
        raise AIReporterError(
            f"API key is required for provider '{provider}' when allow_fallback=False.",
            f"مفتاح API مطلوب للمزود '{provider}' عند تعطيل البديل المحلي.",
            status_code=502,
        )

    system_prompt, user_prompt = _build_outbound_prompt(req, context)
    try:
        ai_markdown = _call_external_ai(
            provider=provider,
            api_key=api_key,
            model=model or DEFAULT_PROVIDER_MODELS[provider],
            base_url=base_url,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )
        return {
            "generation_mode": "ai_api",
            "provider_used": provider,
            "model_used": model or DEFAULT_PROVIDER_MODELS[provider],
            "fallback_reason": None,
            "pdpl_sanitized": True,
            "report_markdown": ai_markdown,
            "sections": sections,
            "student_plans": context["student_plans"],
        }
    except AIReporterError as exc:
        if allow_fallback:
            return {
                "generation_mode": "local_fallback",
                "provider_used": "local_fallback",
                "model_used": DEFAULT_PROVIDER_MODELS["local_fallback"],
                "fallback_reason": f"Upstream '{provider}' failed ({exc.message}); switched to local fallback.",
                "pdpl_sanitized": True,
                "report_markdown": local_markdown,
                "sections": sections,
                "student_plans": context["student_plans"],
            }
        raise
    except Exception as exc:
        if allow_fallback:
            return {
                "generation_mode": "local_fallback",
                "provider_used": "local_fallback",
                "model_used": DEFAULT_PROVIDER_MODELS["local_fallback"],
                "fallback_reason": f"Upstream '{provider}' network/runtime error ({exc}); switched to local fallback.",
                "pdpl_sanitized": True,
                "report_markdown": local_markdown,
                "sections": sections,
                "student_plans": context["student_plans"],
            }
        raise AIReporterError(
            f"Upstream '{provider}' error: {exc}",
            f"تعذر الاتصال بمزود الذكاء الاصطناعي '{provider}'.",
            status_code=502,
        ) from exc
