"""FastAPI entrypoint for سند (SANAD): ML, interventions, reports, Google Sheets sync."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

import numpy as np
import pandas as pd
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from backend.api.schemas import (
    AdminUserCreateRequest,
    AdminUserPatchRequest,
    AskRequest,
    AuthRequestCodeRequest,
    AuthRequestCodeResponse,
    AuthVerifyCodeRequest,
    AuthVerifyCodeResponse,
    BatchPredictionResponse,
    AbstractRequest,
    ExplainRequest,
    FairnessRequest,
    InterventionCreateRequest,
    InterventionImpactRequest,
    MonthlyRunRequest,
    PublicationExportRequest,
    ResearchExportRequest,
    StructureClassCreateRequest,
    StructureStaffCreateRequest,
    StructureStaffPatchRequest,
    SubjectGradeRequest,
    TaskCreateRequest,
    TaskPatchRequest,
    VerifyReportResponse,
    BatchPredictRequest,
    HealthResponse,
    ReportGenerationResponse,
    ReportRequestSchema,
    SampleStudentsResponse,
    SheetsExportRequest,
    SheetsExportResponse,
    SheetsImportRequest,
    SheetsImportResponse,
    SheetsStatusResponse,
    SinglePredictionResponse,
    StudentPdfBatchRequest,
    StudentPdfBatchResponse,
    ClassSummaryRequest,
    DataQualityRequest,
    FollowupEventsRequest,
    SendMonthlyEmailsRequest,
    StudentPdfReportRequest,
    StudentPdfReportResponse,
    SinglePredictRequest,
)
from backend.core.ai_reporter import AIReporterError, ReportGenerationRequest, generate_report
from backend.core.config import (
    POC_DISCLAIMER_AR,
    POC_DISCLAIMER_EN,
    PROD_CORS_ORIGINS,
    PROD_CORS_ORIGIN_REGEX,
    get_settings,
)
from backend.core.google_sheets import (
    AppsScriptTransport,
    GoogleSheetsCredentialError,
    GoogleSheetsError,
    GoogleSheetsService,
    GoogleSheetsUnavailableError,
)
from backend.core.pdf_reports import (
    ai_status,
    data_quality_report,
    early_decline_items,
    generate_class_summary,
    generate_report_text,
    generate_structured_class_summary,
    render_student_pdf,
    report_number,
)
from backend.core.arabic import (
    horizon_label_ar,
    ROLE_AR,
    normalize_horizon,
    normalize_plan_status,
    normalize_risk_level,
    risk_label_ar,
    subject_label_ar,
)
from backend.core.auth import (
    KNOWN_ROLES,
    TOKEN_TTL_SECONDS,
    Principal,
    TokenError,
    can_access_record,
    can_access_student,
    filter_records,
    is_admin_email,
    issue_token,
    normalize_email,
    record_class_name,
    resolve_role,
    verify_token,
)
from backend.core.academic_analytics import (
    explain_student,
    fairness_audit,
    intervention_impact,
    model_drift,
    model_evaluation,
    research_export,
)
from backend.core.publication import publication_export, research_abstract
from backend.core.user_manual import render_user_manual_pdf
from backend.core.audit import audit_log
from backend.core import automation as automation_core
from backend.core.automation import (
    APPROVAL_STATUSES,
    EPHEMERAL_NOTICE_AR,
    PIPELINE_IDS,
    ApprovalAlreadyDecided,
    ApprovalNotFound,
    approvals_queue,
    build_status as build_automation_status,
    get_pipeline,
    run_log as automation_run_log,
    suggest_interventions,
)
from backend.core.grade_validation import previous_month, validate_grade_entry
from backend.core.tasks import (
    PRIORITY_AR,
    PRIORITY_ORDER,
    STATUS_AR,
    TASK_PRIORITIES,
    TASK_STATUSES,
    can_view_task,
    can_write_task,
    clean_task,
    encode_task_event,
    fold_task_events,
    is_task_event,
    new_task_id,
    normalize_assignee_role,
    normalize_due_date,
    normalize_priority,
    normalize_status,
    now_iso,
    present_task,
)
from backend.core.notifications import (
    KIND_AR as NOTIFICATION_KIND_AR,
    PERSISTENCE_NOTICE_AR as NOTIFICATIONS_NOTICE_AR,
    derive_notifications,
    encode_read_event,
    is_notification_event,
    read_ids_for,
)
from backend.core.structure import build_structure, infer_grade
from backend.core.result_extraction import (
    ALLOWED_MIME_TYPES,
    MAX_EXTRACT_BYTES,
    ExtractionError,
    extract_result_document,
    mime_matches_content,
    sanitize_extraction,
)
from backend.core.security import SecurityMiddleware
from backend.core.interventions import (
    generate_student_improvement_plan,
    get_grounded_recommendations,
    get_suggested_next_step,
)
from backend.core.ml_engine import (
    FEATURE_DEFAULTS,
    FEATURE_LABELS_AR,
    FEATURE_METADATA,
    STUDENT_PRESETS,
    compute_local_attributions,
    format_top_drivers,
    get_model_and_info,
    get_top_drivers_list,
    load_default_data,
    load_models_and_metrics,
    normalize_batch_payload,
    normalize_student_payload,
    parse_uploaded_file,
    score_dataframe,
    validate_uploaded_df,
)
from backend.core.sources_catalog import (
    get_course_alignment,
    load_sources_manifest,
    verify_sources_integrity,
)

HorizonType = Literal["early", "late"]


class APIError(Exception):
    """Domain error mapped to consistent {detail, error_code, message_ar} JSON responses."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        error_code: str,
        message_ar: str,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.error_code = error_code
        self.message_ar = message_ar


settings = get_settings()

app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description=(
        "الخادم الخلفي لنظام سند لنجاح الطلاب والإنذار المبكر — سندٌ لكل طالب.. نحو النجاح: "
        "تنبؤ مبكر ومتأخر، تفسير محلي، خطط تحسين مؤصلة في الخدمة الاجتماعية "
        "وعلم النفس السلوكي، تقارير ذكاء اصطناعي آمنة للخصوصية، ومزامنة جداول البيانات."
    ),
    docs_url=None if settings.APP_ENV == "production" else "/docs",
    redoc_url=None if settings.APP_ENV == "production" else "/redoc",
    openapi_url=None if settings.APP_ENV == "production" else "/openapi.json",
)

_is_prod = settings.APP_ENV == "production"
app.add_middleware(SecurityMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=PROD_CORS_ORIGINS if _is_prod else settings.CORS_ORIGINS,
    allow_origin_regex=PROD_CORS_ORIGIN_REGEX if _is_prod else settings.CORS_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization"],
)


@app.exception_handler(APIError)
async def _api_error_handler(_request: Request, exc: APIError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "error_code": exc.error_code,
            "message_ar": exc.message_ar,
        },
    )


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Request validation error: "
            + "; ".join(
                f"{'.'.join(str(x) for x in e.get('loc', []))}: {e.get('msg', '')}"
                for e in exc.errors()
            ),
            "error_code": "VALIDATION_ERROR",
            "message_ar": "بيانات الطلب غير مكتملة أو خارج النطاق المسموح.",
        },
    )


@app.exception_handler(Exception)
async def _unhandled_error_handler(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Internal server error.",
            "error_code": "INTERNAL_ERROR",
            "message_ar": "حدث خطأ داخلي في الخادم؛ حاول مرة أخرى.",
        },
    )


_HTTP_MESSAGE_AR = {
    400: "طلب غير صالح.",
    401: "يلزم تسجيل الدخول للوصول إلى هذه الخدمة.",
    403: "ليس لديك صلاحية للوصول إلى هذه البيانات.",
    404: "العنصر المطلوب غير موجود.",
    405: "طريقة الطلب غير مسموحة.",
    413: "حجم الطلب أكبر من الحد المسموح.",
    422: "بيانات الطلب غير مكتملة أو خارج النطاق المسموح.",
    429: "تم تجاوز حد الطلبات المسموح؛ حاول بعد دقيقة.",
    500: "حدث خطأ داخلي في الخادم؛ حاول مرة أخرى.",
    503: "الخدمة غير متاحة مؤقتًا؛ حاول لاحقًا.",
}


@app.exception_handler(404)
@app.exception_handler(405)
@app.exception_handler(HTTPException)
async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": str(exc.detail),
            "error_code": f"HTTP_{exc.status_code}",
            "message_ar": _HTTP_MESSAGE_AR.get(
                exc.status_code, "حدث خطأ أثناء معالجة الطلب؛ حاول مرة أخرى."),
        },
    )


def _safe_opt_float(val: Any) -> float | None:
    if val is None or pd.isna(val):
        return None
    return float(val)


def _extract_safe_features(
    row: pd.Series,
    feature_cols: list[str],
    horizon: HorizonType,
) -> dict[str, Any]:
    """Return sanitized, non-PII, horizon-safe JSON-serializable feature dict for a scored row."""
    forbidden = {"G3"} if horizon == "late" else {"G2", "G3"}
    features: dict[str, Any] = {}
    for col in feature_cols:
        if col in forbidden:
            continue
        raw = row.get(col) if hasattr(row, "get") else (row[col] if col in row.index else None)
        if raw is None or pd.isna(raw):
            features[col] = None
        elif isinstance(raw, (np.integer,)):
            features[col] = int(raw)
        elif isinstance(raw, (np.floating,)):
            val = float(raw)
            features[col] = None if np.isnan(val) or np.isinf(val) else val
        else:
            features[col] = raw
    return features


def _build_batch_outputs(
    scored_df: pd.DataFrame,
    model: Any,
    active_info: dict[str, Any],
    horizon: HorizonType,
    validation: dict[str, Any],
) -> dict[str, Any]:
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]
    best_name: str = active_info["best_model"]

    ordered_df = scored_df.sort_values("risk_probability", ascending=False).reset_index(drop=True)
    attrib = compute_local_attributions(ordered_df, model, feature_cols, cat_cols)
    orig_feats = attrib["orig_features"]
    contrib_mat = attrib["contrib_matrix"]

    results: list[dict[str, Any]] = []
    priority_plans: list[dict[str, Any]] = []

    for idx in range(len(ordered_df)):
        row = ordered_df.iloc[idx]
        drivers_list = get_top_drivers_list(
            row,
            contrib_mat[idx],
            orig_feats,
            unit_label=attrib["unit_label"],
            method_label=attrib["method_label"],
            top_k=5,
        )
        top_str = format_top_drivers(row, contrib_mat[idx], orig_feats, top_k=3)
        next_step = get_suggested_next_step(row, horizon=horizon)
        g2_val = _safe_opt_float(row.get("G2")) if horizon == "late" else None

        results.append(
            {
                "student_id": str(row["student_id"]),
                "subject": str(row.get("subject", "Math")),
                "subject_ar": subject_label_ar(row.get("subject")),
                "G1": _safe_opt_float(row.get("G1")),
                "G2": g2_val,
                "absences": _safe_opt_float(row.get("absences")),
                "failures": _safe_opt_float(row.get("failures")),
                "studytime": _safe_opt_float(row.get("studytime")),
                "risk_probability": float(row["risk_probability"]),
                "risk_percent": float(row["risk_percent"]),
                "risk_level": str(row["risk_level"]),
                "risk_level_ar": risk_label_ar(row["risk_level"]),
                "top_risk_drivers": top_str,
                "top_drivers": drivers_list,
                "suggested_next_step": next_step,
                "features": _extract_safe_features(row, feature_cols, horizon),
            }
        )

        if str(row["risk_level"]) in ("High", "Medium") and len(priority_plans) < 25:
            priority_plans.append(
                generate_student_improvement_plan(row, horizon=horizon, top_drivers=drivers_list)
            )

    total_n = len(ordered_df)
    high_n = int((ordered_df["risk_level"] == "High").sum()) if total_n else 0
    med_n = int((ordered_df["risk_level"] == "Medium").sum()) if total_n else 0
    low_n = int((ordered_df["risk_level"] == "Low").sum()) if total_n else 0
    denom = max(total_n, 1)

    summary_kpis = {
        "total_students": total_n,
        "high_risk_count": high_n,
        "medium_risk_count": med_n,
        "low_risk_count": low_n,
        "high_risk_pct": round(high_n / denom * 100, 1),
        "medium_risk_pct": round(med_n / denom * 100, 1),
        "low_risk_pct": round(low_n / denom * 100, 1),
        "avg_risk_percent": round(float(ordered_df["risk_percent"].mean()), 1) if total_n else 0.0,
        "avg_absences": round(float(pd.to_numeric(ordered_df["absences"], errors="coerce").mean()), 1)
        if total_n and "absences" in ordered_df.columns and ordered_df["absences"].notna().any()
        else None,
    }

    clean_validation = dict(validation)
    if isinstance(clean_validation.get("missing_by_col"), pd.DataFrame):
        clean_validation["missing_by_col"] = clean_validation["missing_by_col"].to_dict(
            orient="records"
        )

    return {
        "horizon": horizon,
        "model_used": best_name,
        "summary_kpis": summary_kpis,
        "validation": clean_validation,
        "results": results,
        "priority_plans": priority_plans,
    }


# --------------------------------------------------------------------------
# Magic-code auth + role scoping.
#
# When APP_SECRET is set, every /api/v1/* route requires a valid Bearer
# token (issued by /auth/verify-code) with a known role, except the public
# routes below. X-API-Key is NOT an identity (it ships in the browser
# bundle): it remains only a friction gate in core/security.py and never
# grants access by itself. When APP_SECRET is unset, production fails
# closed (503) and only local development runs unrestricted
# (Principal auth_method="none").
# Scope limits are documented in backend/core/auth.py.
# --------------------------------------------------------------------------

_PUBLIC_GET_PATHS = {"/api/v1/health", "/api/v1/reports/ai-status"}
_PUBLIC_POST_PATHS = {"/api/v1/auth/request-code", "/api/v1/auth/verify-code"}


def _is_public(request: Request) -> bool:
    path = request.url.path
    if request.method == "GET" and (
        path in _PUBLIC_GET_PATHS or path.startswith("/api/v1/reports/verify/")
    ):
        return True
    return request.method == "POST" and path in _PUBLIC_POST_PATHS


def require_auth(request: Request) -> Principal:
    """Router-level dependency; handlers re-depend on it to get the Principal
    (FastAPI caches the result per request)."""
    if _is_public(request):
        principal = Principal()
        request.state.principal = principal
        return principal

    secret = get_settings().APP_SECRET.strip()
    if not secret:
        if get_settings().APP_ENV == "production":
            raise APIError(
                status_code=503,
                detail="auth_not_configured: APP_SECRET is not set on the server.",
                error_code="AUTH_NOT_CONFIGURED",
                message_ar="تسجيل الدخول غير مفعّل على الخادم بعد.",
            )
        principal = Principal()  # local development only
        request.state.principal = principal
        return principal

    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        try:
            principal = Principal.from_claims(verify_token(secret, token))
        except TokenError:
            principal = None
        if principal is not None:
            if principal.role not in KNOWN_ROLES:
                raise _forbidden("دور هذا الحساب غير معرّف في النظام.")
            request.state.principal = principal
            return principal

    raise APIError(
        status_code=401,
        detail="Missing or invalid Bearer token.",
        error_code="UNAUTHORIZED",
        message_ar="يلزم تسجيل الدخول للوصول إلى هذه الخدمة.",
    )


def _forbidden(message_ar: str = "ليس لديك صلاحية للوصول إلى هذه البيانات.") -> APIError:
    return APIError(403, "Forbidden for this role/scope.", "FORBIDDEN", message_ar)


def _require_roles(principal: Principal, roles: tuple[str, ...]) -> None:
    # Explicit role list only: counselor being data-unrestricted must not
    # silently pass a future admin-only list (see _require_admin).
    if principal.auth_method == "none" or principal.role in roles:
        return
    raise _forbidden()


def _require_staff(principal: Principal) -> None:
    """Admin/counselor/teacher (+ auth-disabled local mode).
    Parent and unknown roles are forbidden."""
    _require_roles(principal, ("admin", "counselor", "teacher"))


def _require_admin(principal: Principal) -> None:
    """Strict admin-only (research export, audit log): counselor/teacher/
    parent are denied even though counselor is otherwise unrestricted.
    Only auth-disabled local mode remains allowed besides admin."""
    if principal.auth_method == "none" or principal.role == "admin":
        return
    raise _forbidden("هذه الخدمة متاحة للإدارة فقط.")


def _require_teacher_class(principal: Principal) -> None:
    """Stored-cohort endpoints: a teacher without a class claim fails closed
    instead of seeing every class."""
    if principal.role == "teacher" and not principal.class_name:
        raise _forbidden("حساب المعلم غير مرتبط بفصل؛ تواصل مع إدارة المدرسة.")


def _check_payload_student(
    principal: Principal, payload: dict[str, Any], *, require_parent_id: bool = False
) -> None:
    """Caller-supplied payload check (predict/explain/report payloads).

    Parent: payload student_id must be their own (a payload without an id is
    a hypothetical record, allowed unless require_parent_id). Teacher: a
    payload class that differs from the claim is denied; an unattributed
    payload is data the caller already supplied, not stored-data access.
    Stored records use can_access_record/can_access_student (fail closed).
    """
    if principal.unrestricted:
        return
    sid = str(payload.get("student_id") or "").strip()
    if principal.role == "parent":
        if require_parent_id and not sid:
            raise _forbidden("يمكنك عرض بيانات طالبك فقط.")
        if sid and sid != principal.student_id:
            raise _forbidden("يمكنك عرض بيانات طالبك فقط.")
        return
    if principal.role == "teacher":
        payload_class = record_class_name(payload)
        if payload_class and payload_class != principal.class_name:
            raise _forbidden("هذا الطالب خارج فصلك المسجل.")
        return
    raise _forbidden()


def _class_by_student_id(transport: AppsScriptTransport) -> dict[str, str]:
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    return {
        str(r.get("student_id") or "").strip(): record_class_name(r)
        for r in records if str(r.get("student_id") or "").strip()
    }


def _require_teacher_owns_student(
    principal: Principal, transport: AppsScriptTransport, student_id: str
) -> None:
    """Teacher write/read on one stored student: class must match exactly
    (unknown student or missing class = out of scope, fail closed)."""
    if principal.role != "teacher":
        return
    _require_teacher_class(principal)
    class_map = _class_by_student_id(transport)
    if class_map.get(student_id.strip()) != principal.class_name:
        raise _forbidden("هذا الطالب خارج فصلك المسجل.")


def _scrub_validation(validation: Any, visible_rows: int) -> dict[str, Any]:
    """Validation aggregates describe the whole submitted/stored cohort;
    scoped callers only learn their own visible row count."""
    base = dict(validation) if isinstance(validation, dict) else {}
    return {**base, "n_rows": visible_rows, "missing_by_col": [],
            "total_missing_cells": 0, "range_issues": []}


def _scope_batch_output(
    output: dict[str, Any],
    principal: Principal,
    class_by_student: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Filter predict/batch|upload results+plans to the caller's scope and
    recompute KPIs from what remains (cohort counts must not leak)."""
    if principal.unrestricted:
        return output
    class_by_student = class_by_student or {}

    def _visible(item: dict[str, Any]) -> bool:
        sid = str(item.get("student_id", "")).strip()
        if principal.role == "parent":
            return bool(principal.student_id) and sid == principal.student_id
        if principal.role == "teacher":
            item_class = class_by_student.get(sid, "")
            # Caller-supplied batch: attributed other-class rows are hidden;
            # unattributed rows are the caller's own supplied data.
            return not item_class or item_class == principal.class_name
        return False

    results = [r for r in output.get("results", []) if _visible(r)]
    plans = [p for p in output.get("priority_plans", []) if _visible(p)]
    total = len(results)
    counts = {
        level: sum(1 for r in results if r.get("risk_level") == level)
        for level in ("High", "Medium", "Low")
    }
    denom = max(total, 1)
    absences = [r["absences"] for r in results if r.get("absences") is not None]
    output = {
        **output,
        "results": results,
        "priority_plans": plans,
        "validation": _scrub_validation(output.get("validation"), total),
        "summary_kpis": {
            "total_students": total,
            "high_risk_count": counts["High"],
            "medium_risk_count": counts["Medium"],
            "low_risk_count": counts["Low"],
            "high_risk_pct": round(counts["High"] / denom * 100, 1),
            "medium_risk_pct": round(counts["Medium"] / denom * 100, 1),
            "low_risk_pct": round(counts["Low"] / denom * 100, 1),
            "avg_risk_percent": round(
                sum(float(r.get("risk_percent") or 0) for r in results) / denom, 1
            )
            if total
            else 0.0,
            "avg_absences": round(sum(absences) / len(absences), 1) if absences else None,
        },
    }
    return output


router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_auth)])


@app.get("/", tags=["Root"])
def root_info() -> dict[str, Any]:
    return {
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "docs_url": "/docs",
        "health_url": "/api/v1/health",
        "poc_disclaimer": POC_DISCLAIMER_AR,
        "poc_disclaimer_ar": POC_DISCLAIMER_AR,
    }


@router.get("/health", response_model=HealthResponse, tags=["System"])
def health_check() -> dict[str, Any]:
    _early_m, _late_m, metrics = load_models_and_metrics()
    manifest = load_sources_manifest()
    alignment = get_course_alignment()
    return {
        "status": "ok",
        "models_loaded": True,
        "early_model": metrics["early_prediction"]["best_model"],
        "late_model": metrics["late_prediction"]["best_model"],
        "sources_count": len(manifest.get("sources", [])),
        "course_alignment_count": len(alignment.get("sources", [])),
        "version": settings.APP_VERSION,
    }


@router.get("/metrics", tags=["ML Engine"])
def get_metrics() -> dict[str, Any]:
    _, _, metrics = load_models_and_metrics()
    return {
        **metrics,
        "poc_disclaimer": POC_DISCLAIMER_AR,
        "poc_disclaimer_ar": POC_DISCLAIMER_AR,
    }


@router.get("/presets", tags=["ML Engine"])
def get_presets() -> dict[str, Any]:
    return {
        "presets": STUDENT_PRESETS,
        "feature_defaults": FEATURE_DEFAULTS,
        "feature_metadata": FEATURE_METADATA,
    }


@router.get("/students/sample", response_model=SampleStudentsResponse, tags=["ML Engine"])
def get_sample_students(
    horizon: str = Query("early"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    risk_level: str | None = Query(None),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    _require_staff(principal)  # reference cohort is staff-only, not parent
    horizon = normalize_horizon(horizon)  # Arabic مبكر/متأخر accepted
    if risk_level is not None:
        risk_level = normalize_risk_level(risk_level)
    model, active_info, _ = get_model_and_info(horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]
    best_name: str = active_info["best_model"]

    raw_df = load_default_data()
    work_df = raw_df.drop(columns=["G3"], errors="ignore")
    if horizon == "early":
        work_df = work_df.drop(columns=["G2"], errors="ignore")

    scored_df = score_dataframe(work_df, model, feature_cols)
    total_n = len(scored_df)
    high_n = int((scored_df["risk_level"] == "High").sum())
    med_n = int((scored_df["risk_level"] == "Medium").sum())
    low_n = int((scored_df["risk_level"] == "Low").sum())

    filtered = scored_df.sort_values("risk_probability", ascending=False)
    if risk_level is not None:
        filtered = filtered[filtered["risk_level"] == risk_level]

    total_filtered = len(filtered)
    page_df = filtered.iloc[offset : offset + limit].reset_index(drop=True)
    attrib = compute_local_attributions(page_df, model, feature_cols, cat_cols)

    students_out: list[dict[str, Any]] = []
    for idx in range(len(page_df)):
        row = page_df.iloc[idx]
        drivers = get_top_drivers_list(
            row,
            attrib["contrib_matrix"][idx],
            attrib["orig_features"],
            unit_label=attrib["unit_label"],
            method_label=attrib["method_label"],
            top_k=5,
        )
        students_out.append(
            {
                "student_id": str(row["student_id"]),
                "subject": str(row.get("subject", "Math")),
                "subject_ar": subject_label_ar(row.get("subject")),
                "G1": _safe_opt_float(row.get("G1")),
                "G2": _safe_opt_float(row.get("G2")) if horizon == "late" else None,
                "absences": _safe_opt_float(row.get("absences")),
                "failures": _safe_opt_float(row.get("failures")),
                "studytime": _safe_opt_float(row.get("studytime")),
                "risk_probability": float(row["risk_probability"]),
                "risk_percent": float(row["risk_percent"]),
                "risk_level": str(row["risk_level"]),
                "risk_level_ar": risk_label_ar(row["risk_level"]),
                "top_risk_drivers": format_top_drivers(
                    row, attrib["contrib_matrix"][idx], attrib["orig_features"], top_k=3
                ),
                "top_drivers": drivers,
                "suggested_next_step": get_suggested_next_step(row, horizon=horizon),
                "features": _extract_safe_features(row, feature_cols, horizon),
            }
        )

    return {
        "horizon": horizon,
        "model_used": best_name,
        "total": total_filtered,
        "limit": limit,
        "offset": offset,
        "summary_kpis": {
            "total_students": total_n,
            "high_risk_count": high_n,
            "medium_risk_count": med_n,
            "low_risk_count": low_n,
            "high_risk_pct": round(high_n / max(total_n, 1) * 100, 1),
            "medium_risk_pct": round(med_n / max(total_n, 1) * 100, 1),
            "low_risk_pct": round(low_n / max(total_n, 1) * 100, 1),
            "avg_risk_percent": round(float(scored_df["risk_percent"].mean()), 1) if total_n else 0.0,
        },
        "students": students_out,
    }


@router.get("/students/sample/{student_id}", response_model=SinglePredictionResponse, tags=["ML Engine"])
def get_sample_student_by_id(
    student_id: str,
    horizon: str = Query("early"),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    _require_staff(principal)
    horizon = normalize_horizon(horizon)
    raw_df = load_default_data()
    matches = raw_df[raw_df["student_id"].astype(str) == str(student_id).strip()]
    if matches.empty:
        raise APIError(
            status_code=404,
            detail=f"Sample student '{student_id}' not found.",
            error_code="STUDENT_NOT_FOUND",
            message_ar=f"لم يتم العثور على الطالب '{student_id}' في بيانات العينة.",
        )

    model, active_info, _ = get_model_and_info(horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]
    best_name: str = active_info["best_model"]

    work_df = matches.iloc[[0]].drop(columns=["G3"], errors="ignore").copy()
    if horizon == "early":
        work_df = work_df.drop(columns=["G2"], errors="ignore")

    scored_df = score_dataframe(work_df, model, feature_cols)
    attrib = compute_local_attributions(scored_df, model, feature_cols, cat_cols)

    row = scored_df.iloc[0]
    drivers = get_top_drivers_list(
        row,
        attrib["contrib_matrix"][0],
        attrib["orig_features"],
        unit_label=attrib["unit_label"],
        method_label=attrib["method_label"],
        top_k=5,
    )
    plan = generate_student_improvement_plan(row, horizon=horizon, top_drivers=drivers)
    recs = get_grounded_recommendations(row, horizon=horizon)

    return {
        "student_id": str(row["student_id"]),
        "horizon": horizon,
        "model_used": best_name,
        "risk_probability": float(row["risk_probability"]),
        "risk_percent": float(row["risk_percent"]),
        "risk_level": str(row["risk_level"]),
        "risk_level_ar": risk_label_ar(row["risk_level"]),
        "top_drivers": drivers,
        "improvement_plan": plan,
        "recommendations": recs,
    }


@router.post("/predict/single", response_model=SinglePredictionResponse, tags=["Predictions"])
def predict_single(
    req: SinglePredictRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    # Parent/unknown roles may only score their own student_id. A payload
    # without student_id is a hypothetical/what-if record, not a real
    # student, so it is allowed (documented limit).
    _check_payload_student(principal, req.student)
    try:
        norm_df = normalize_student_payload(req.student, horizon=req.horizon)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_STUDENT_PAYLOAD",
            message_ar="بيانات الطالب غير صالحة؛ راجع الحقول والقيم المسموحة.",
        ) from exc

    model, active_info, _ = get_model_and_info(req.horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]
    best_name: str = active_info["best_model"]

    scored_df = score_dataframe(norm_df, model, feature_cols)
    attrib = compute_local_attributions(scored_df, model, feature_cols, cat_cols)

    row = scored_df.iloc[0]
    drivers = get_top_drivers_list(
        row,
        attrib["contrib_matrix"][0],
        attrib["orig_features"],
        unit_label=attrib["unit_label"],
        method_label=attrib["method_label"],
        top_k=5,
    )
    plan = generate_student_improvement_plan(row, horizon=req.horizon, top_drivers=drivers)
    recs = get_grounded_recommendations(row, horizon=req.horizon)

    return {
        "student_id": str(row["student_id"]),
        "horizon": req.horizon,
        "model_used": best_name,
        "risk_probability": float(row["risk_probability"]),
        "risk_percent": float(row["risk_percent"]),
        "risk_level": str(row["risk_level"]),
        "risk_level_ar": risk_label_ar(row["risk_level"]),
        "top_drivers": drivers,
        "improvement_plan": plan,
        "recommendations": recs,
    }


@router.post("/predict/batch", response_model=BatchPredictionResponse, tags=["Predictions"])
def predict_batch(
    req: BatchPredictRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    if not req.students:
        raise APIError(
            status_code=422,
            detail="'students' list must be non-empty.",
            error_code="EMPTY_BATCH",
            message_ar="قائمة الطلاب فارغة؛ يجب إدخال طالب واحد على الأقل.",
        )

    try:
        norm_df = normalize_batch_payload(req.students, horizon=req.horizon)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_BATCH_PAYLOAD",
            message_ar="بيانات دفعة الطلاب غير صالحة؛ راجع الحقول والقيم المسموحة.",
        ) from exc

    model, active_info, metrics = get_model_and_info(req.horizon)
    early_cols = metrics["early_prediction"]["features_used"]
    late_cols = metrics["late_prediction"]["features_used"]
    validation = validate_uploaded_df(norm_df, early_cols, late_cols)
    scored_df = score_dataframe(norm_df, model, active_info["features_used"])

    output = _build_batch_outputs(scored_df, model, active_info, req.horizon, validation)
    class_by_student = {
        str(s.get("student_id") or "").strip(): record_class_name(s)
        for s in req.students
        if isinstance(s, dict)
    }
    return _scope_batch_output(output, principal, class_by_student)


@router.post("/predict/upload", response_model=BatchPredictionResponse, tags=["Predictions"])
async def predict_upload(
    file: UploadFile = File(...),
    horizon: str = Form("early"),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    horizon = normalize_horizon(horizon)
    file_bytes = await file.read(settings.MAX_BODY_BYTES + 1)
    if len(file_bytes) > settings.MAX_BODY_BYTES:
        raise APIError(413, 'Uploaded file too large.', 'PAYLOAD_TOO_LARGE',
                       'حجم الملف أكبر من الحد المسموح.')
    try:
        raw_df, fmt_info = parse_uploaded_file(file_bytes, file.filename or "upload.csv")
    except ValueError as exc:
        raise APIError(
            status_code=400,
            detail=str(exc),
            error_code="INVALID_UPLOAD_FILE",
            message_ar="تعذر قراءة الملف المرفوع؛ تأكد أنه ملف CSV أو Excel صالح.",
        ) from exc

    if len(raw_df) == 0:
        raise APIError(
            status_code=422,
            detail="Uploaded file contains 0 student rows.",
            error_code="EMPTY_DATASET",
            message_ar="الملف المرفوع لا يحتوي على أي صفوف طلابية.",
        )

    model, active_info, metrics = get_model_and_info(horizon)
    early_cols = metrics["early_prediction"]["features_used"]
    late_cols = metrics["late_prediction"]["features_used"]
    validation = validate_uploaded_df(raw_df, early_cols, late_cols)
    validation["source_format"] = fmt_info

    missing_req = validation["missing_early"] if horizon == "early" else validation["missing_late"]
    if missing_req:
        raise APIError(
            status_code=422,
            detail=f"Missing required {horizon} prediction columns: {missing_req}",
            error_code="MISSING_REQUIRED_COLUMNS",
            message_ar=(
                f"الأعمدة المطلوبة للتنبؤ {horizon_label_ar(horizon)} ناقصة: "
                + "، ".join(FEATURE_LABELS_AR.get(c, c) for c in missing_req)
            ),
        )

    work_df = raw_df.drop(columns=["G3"], errors="ignore")
    if horizon == "early":
        work_df = work_df.drop(columns=["G2"], errors="ignore")
    if "student_id" not in work_df.columns:
        work_df.insert(0, "student_id", [f"UPL-{i:04d}" for i in range(1, len(work_df) + 1)])

    scored_df = score_dataframe(work_df, model, active_info["features_used"])
    output = _build_batch_outputs(scored_df, model, active_info, horizon, validation)
    class_by_student = {}
    for _, row in work_df.iterrows():
        class_by_student[str(row.get("student_id", "")).strip()] = record_class_name(
            {k: row.get(k) for k in ("class_name", "الفصل", "class", "الصف") if k in work_df.columns}
        )
    return _scope_batch_output(output, principal, class_by_student)


@router.post("/reports/generate", response_model=ReportGenerationResponse, tags=["Reports & AI"])
def reports_generate(
    req: ReportRequestSchema, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    # Parent/teacher: explicit payloads only. student_ids/cohort/no-target
    # resolve against the reference cohort or a cohort summary, which is
    # outside a parent's own-child / teacher's own-class scope.
    if not principal.unrestricted:
        if req.student_ids or req.cohort_summary is not None:
            raise _forbidden("يمكنك إنشاء تقارير نطاقك فقط.")
        payloads = [p for p in [req.student_payload] + list(req.students or [])
                    if isinstance(p, dict)]
        if not payloads:
            raise _forbidden("يمكنك إنشاء تقارير نطاقك فقط.")
        for payload in payloads:
            _check_payload_student(
                principal, payload,
                require_parent_id=principal.role == "parent")
    core_req = ReportGenerationRequest(**req.model_dump())
    if not principal.unrestricted:
        # Caller-supplied AI provider/base_url (SSRF + key abuse) is an
        # admin/counselor option; scoped roles use server configuration.
        core_req.ai_config = None
    try:
        result = generate_report(core_req)
        audit_log(
            principal=principal, action="إنشاء تقرير",
            target=str(req.audience),
            details=f"وضع الإنشاء: {result.get('generation_mode', '')}",
        )
        return result
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_REPORT_TARGET",
            message_ar="بيانات طلب التقرير غير صالحة؛ راجع الطلاب المستهدفين.",
        ) from exc
    except AIReporterError as exc:
        raise APIError(
            status_code=exc.status_code,
            detail=exc.message,
            error_code="AI_PROVIDER_ERROR",
            message_ar=exc.message_ar,
        ) from exc


def _current_month() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m")


def _validate_month(month: str | None) -> str:
    import re

    value = (month or _current_month()).strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        raise APIError(
            status_code=422,
            detail=f"Invalid month '{value}', expected YYYY-MM.",
            error_code="INVALID_MONTH",
            message_ar="صيغة الشهر غير صالحة؛ المطلوب سنة-شهر مثل 2026-12.",
        )
    return value


def _require_transport() -> AppsScriptTransport:
    transport = AppsScriptTransport.from_settings()
    if transport is None:
        raise APIError(
            status_code=503,
            detail="Apps Script webhook is not configured on the server.",
            error_code="SHEETS_WEBHOOK_NOT_CONFIGURED",
            message_ar="رابط مزامنة جداول البيانات غير مضبوط على الخادم.",
        )
    return transport


def _build_student_pdf(
    transport: AppsScriptTransport,
    student: dict[str, Any],
    month: str,
    horizon: HorizonType,
) -> dict[str, Any]:
    """Score one sheet student, write the AI monthly section, re-render the
    cumulative PDF (cover + one page per month) and store it back in Drive
    via the webhook, keeping the same file/link."""
    import base64
    from datetime import datetime, timezone

    student_id = str(student.get("student_id", "")).strip()
    identity = {
        "name": str(student.get("الاسم") or "").strip(),
        "class_name": str(student.get("الفصل") or "").strip(),
        "photo_url": str(student.get("صورة_الطالب") or "").strip(),
        "photo_consent": str(student.get("موافقة_الصورة") or "").strip(),
    }
    clean = {
        k: v
        for k, v in student.items()
        if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                     "الاسم", "الفصل", "صورة_الطالب", "موافقة_الصورة")
    }
    try:
        norm_df = normalize_student_payload(clean, horizon=horizon)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=f"Invalid student record {student_id}: {exc}",
            error_code="INVALID_STUDENT_PAYLOAD",
            message_ar=f"بيانات الطالب {student_id} في جدول البيانات غير صالحة.",
        ) from exc

    model, active_info, _ = get_model_and_info(horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]
    scored_df = score_dataframe(norm_df, model, feature_cols)
    attrib = compute_local_attributions(scored_df, model, feature_cols, cat_cols)
    row = scored_df.iloc[0]
    drivers = get_top_drivers_list(
        row, attrib["contrib_matrix"][0], attrib["orig_features"],
        unit_label=attrib["unit_label"], method_label=attrib["method_label"], top_k=5,
    )
    plan = generate_student_improvement_plan(row, horizon=horizon, top_drivers=drivers)
    prediction = {
        "risk_level": str(row["risk_level"]),
        "risk_percent": float(row["risk_percent"]),
        "top_risk_drivers": format_top_drivers(
            row, attrib["contrib_matrix"][0], attrib["orig_features"], top_k=3
        ),
    }
    subjects_meta: list[dict[str, Any]] = []
    try:
        cur = transport.get_subject_grades(student_id, month)
        y, m = int(month[:4]), int(month[5:7])
        prev_month = f"{y - (m == 1):04d}-{m - 1 or 12:02d}"
        prev = transport.get_subject_grades(student_id, prev_month)
        prev_map = {str(r.get("subject")): r.get("grade_percent")
                    for r in (prev.get("rows") or prev.get("grades") or [])}
        for r in (cur.get("rows") or cur.get("grades") or []):
            subjects_meta.append({
                "subject": r.get("subject"),
                "grade_percent": r.get("grade_percent"),
                "prev_grade_percent": prev_map.get(str(r.get("subject"))),
                "teacher_notes": r.get("teacher_notes", ""),
            })
    except Exception:
        subjects_meta = []
    text, ai_used = generate_report_text(
        clean, prediction, plan, month, subjects=subjects_meta or None,
        meta={"subjects": subjects_meta, "photo_consent": identity["photo_consent"]},
    )
    section = {
        "student_id": student_id,
        "month": month,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "risk_level": prediction["risk_level"],
        "risk_percent": prediction["risk_percent"],
        "report_text": text,
        "report_id": report_number(student_id, month),
        "ai_used": ai_used,
        "ai_model_version": ai_status().get("last_success_model") or (
            ai_status().get("configured_model") if ai_used else "fallback-template"
        ),
        "meta": {
            "subject": clean.get("subject"),
            "G1": clean.get("G1"),
            "G2": clean.get("G2"),
            "absences": clean.get("absences"),
            "failures": clean.get("failures"),
            "subjects": subjects_meta,
            "photo_consent": identity["photo_consent"],
        },
    }
    try:
        transport.save_report_section(section)
        sections = transport.get_report_sections(student_id)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    def _month_key(value: object) -> str:
        m = re.search(r"(\d{4})-(\d{2})", str(value or ""))
        return f"{m.group(1)}-{m.group(2)}" if m else str(value or "")

    deduped: dict[str, dict[str, Any]] = {}
    for s in sections:
        s["month"] = _month_key(s.get("month"))
        s.setdefault("text", s.get("report_text", ""))
        deduped[s["month"]] = s
    deduped[month] = {**section, "text": text}
    sections = [deduped[k] for k in sorted(deduped)]
    pdf_bytes = render_student_pdf(student_id, sections, identity=identity)
    try:
        saved = transport.save_student_pdf(
            student_id, base64.b64encode(pdf_bytes).decode("ascii"),
            class_name=identity["class_name"],
        )
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    return {
        "report_number": report_number(student_id, month),
        "student_id": student_id,
        "month": month,
        "pdf_url": str(saved.get("pdf_url", "")),
        "months_included": sorted(str(s.get("month")) for s in sections),
        "ai_used": ai_used,
        "risk_level": prediction["risk_level"],
        "risk_level_ar": risk_label_ar(prediction["risk_level"]),
        "risk_percent": prediction["risk_percent"],
    }


@router.post(
    "/reports/student-pdf",
    response_model=StudentPdfReportResponse,
    tags=["Reports & AI"],
)
def student_pdf_report(
    req: StudentPdfReportRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    # Parent check happens before any sheet lookup (403, no existence leak
    # beyond what the caller already typed). Teacher is checked against the
    # stored record's class below (fail closed).
    if principal.role == "parent" and not can_access_student(
            principal, req.student_id):
        raise _forbidden("يمكنك إنشاء تقرير طالبك فقط.")
    _require_teacher_class(principal)
    month = _validate_month(req.month)
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    student = next(
        (r for r in records if str(r.get("student_id", "")).strip() == req.student_id.strip()),
        None,
    )
    if student is None:
        raise APIError(
            status_code=404,
            detail=f"Student {req.student_id} not found in Google Sheet.",
            error_code="STUDENT_NOT_FOUND",
            message_ar=f"الطالب {req.student_id} غير موجود في جدول البيانات.",
        )
    if not can_access_student(principal, req.student_id, student):
        raise _forbidden("هذا الطالب خارج فصلك المسجل.")
    result = _build_student_pdf(transport, student, month, req.horizon)
    audit_log(
        principal=principal, action="إنشاء تقرير PDF شهري",
        target=req.student_id, details=f"الشهر: {month}",
        transport=transport,
    )
    return result


def _run_pdf_batch(
    transport: AppsScriptTransport,
    records: list[dict[str, Any]],
    month: str,
    horizon: HorizonType,
    offset: int,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Generate PDFs for records[offset:offset+limit] (limit capped at 50)."""
    reports: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    start = max(0, offset)
    chunk = records[start : start + max(1, min(limit, 50))]
    for student in chunk:
        sid = str(student.get("student_id", "")).strip()
        if not sid:
            continue
        try:
            reports.append(_build_student_pdf(transport, student, month, horizon))
        except APIError as exc:
            errors.append({"student_id": sid, "error": exc.detail,
                           "message_ar": exc.message_ar})
    return reports, errors


@router.post(
    "/reports/student-pdf/batch",
    response_model=StudentPdfBatchResponse,
    tags=["Reports & AI"],
)
def student_pdf_batch(
    req: StudentPdfBatchRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    _require_teacher_class(principal)
    month = _validate_month(req.month)
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    # Parent: only own student; teacher: only own class (see core/auth.py).
    records = filter_records(principal, records)
    reports, errors = _run_pdf_batch(
        transport, records, month, req.horizon, req.offset, req.limit
    )
    audit_log(
        principal=principal, action="إنشاء تقارير PDF شهرية (دفعة)",
        target=month,
        details=f"أُنشئ {len(reports)} تقريرًا، أخطاء {len(errors)}",
        transport=transport,
    )
    return {"month": month, "generated": len(reports), "reports": reports, "errors": errors}



@router.get("/reports/ai-status", tags=["Reports & AI"])
def reports_ai_status() -> dict[str, Any]:
    """Gemini diagnostic: key configured?, model, last error category.
    Never returns the key itself."""
    return ai_status()


@router.post("/contacts/sync-access", tags=["Contacts & Email"])
def contacts_sync_access(principal: Principal = Depends(require_auth)) -> dict[str, Any]:
    """Share Drive reports per جهات_الاتصال (parent=file, teacher/admin=folder)."""
    _require_roles(principal, ("admin", "counselor"))
    transport = _require_transport()
    try:
        result = transport.sync_contacts_access()
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    audit_log(
        principal=principal, action="مزامنة صلاحيات جهات الاتصال",
        details=(
            f"صلاحيات ممنوحة {result.get('granted', 0)}، "
            f"مسحوبة {result.get('revoked', 0)}، "
            f"متخطاة {len(result.get('skipped') or [])}"
        ),
        transport=transport,
    )
    return result


# --------------------------------------------------------------------------
# Admin user management (جهات_الاتصال) — admin only (_require_admin).
#
# One contacts row = one user grant, keyed email+role+student_id (the
# upsert_contacts key in Code.gs), so one email may hold several rows
# (e.g. a parent linked to two students; login picks the highest role).
# PATCH/DELETE therefore accept a row selector — query ?role=&student_id=
# (PATCH also body current_role/current_student_id) — and refuse an
# ambiguous email with 409 instead of guessing. Writes go through
# upsert_contacts / delete_contact, then sync_contacts_access best-effort
# (Drive sharing follows the sheet; a sync failure never undoes the write
# and is reported as sync_access.ok=false). Every call is audit-logged.
# Requires the Apps Script list_contacts/delete_contact actions.
# --------------------------------------------------------------------------

_ADMIN_USER_ROLES = {  # accepted spelling -> canonical Arabic (sheet value)
    "إدارة": "إدارة", "ادارة": "إدارة", "admin": "إدارة",
    "مرشد": "مرشد", "counselor": "مرشد", "counsellor": "مرشد",
    "معلم": "معلم", "معلمة": "معلم", "teacher": "معلم",
    "ولي أمر": "ولي أمر", "ولي الامر": "ولي أمر", "ولي الأمر": "ولي أمر",
    "parent": "ولي أمر", "guardian": "ولي أمر",
}
_ADMIN_USER_ROLE_EN = {
    "إدارة": "admin", "مرشد": "counselor",
    "معلم": "teacher", "ولي أمر": "parent",
}
_ADMIN_USER_SCOPES = {
    "الكل": "الكل", "all": "الكل",
    "فصل": "فصل", "class": "فصل",
    "طالب": "طالب", "student": "طالب",
}
_ADMIN_USER_SCOPE_EN = {"الكل": "all", "فصل": "class", "طالب": "student"}
# Scope is fixed per role (role drives login/Drive access; a mismatched
# scope would only misdescribe the grant), so it defaults and is checked.
_ADMIN_USER_ROLE_SCOPE = {
    "إدارة": "الكل", "مرشد": "الكل", "معلم": "فصل", "ولي أمر": "طالب",
}
_ADMIN_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ADMIN_STUDENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,63}$")


def _admin_user_error(detail: str, message_ar: str,
                      status_code: int = 422,
                      error_code: str = "INVALID_USER") -> APIError:
    return APIError(status_code, detail, error_code, message_ar)


def _validate_admin_email(email: Any) -> str:
    value = normalize_email(email)
    if len(value) > 254 or not _ADMIN_EMAIL_RE.fullmatch(value):
        raise _admin_user_error(
            f"Invalid email: {value!r}.", "البريد الإلكتروني غير صالح.")
    return value


def _normalize_admin_role(role: Any) -> str:
    value = _ADMIN_USER_ROLES.get(str(role or "").strip().lower())
    if value is None:
        raise _admin_user_error(
            f"Invalid role: {role!r}.",
            "الدور غير صالح؛ المسموح: إدارة، مرشد، معلم، ولي أمر.")
    return value


def _normalize_admin_scope(scope: Any, role_ar: str) -> str:
    if scope is None or str(scope).strip() == "":
        return _ADMIN_USER_ROLE_SCOPE[role_ar]
    value = _ADMIN_USER_SCOPES.get(str(scope).strip().lower())
    if value is None:
        raise _admin_user_error(
            f"Invalid scope: {scope!r}.",
            "مستوى الوصول غير صالح؛ المسموح: الكل، فصل، طالب.")
    if value != _ADMIN_USER_ROLE_SCOPE[role_ar]:
        raise _admin_user_error(
            f"Scope {value} does not match role {role_ar}.",
            f"مستوى وصول «{_ADMIN_USER_ROLE_SCOPE[role_ar]}» هو المطلوب "
            f"لدور «{role_ar}».")
    return value


def _validate_admin_user_fields(user: dict[str, Any]) -> dict[str, Any]:
    """Canonical user dict, or 422. Teacher needs a class, parent a
    student_id; fields irrelevant to the role are cleared so a role
    change never leaves a stale class/student grant behind."""
    email = _validate_admin_email(user.get("email"))
    role = _normalize_admin_role(user.get("role"))
    scope = _normalize_admin_scope(user.get("scope"), role)
    name = str(user.get("name") or "").strip()[:120]
    class_name = str(user.get("class_name") or "").strip()[:64]
    student_id = str(user.get("student_id") or "").strip()
    active_raw = user.get("active", True)
    if isinstance(active_raw, str):
        active = active_raw.strip().lower() in (
            "نعم", "yes", "true", "1", "مفعّل", "مفعل")
    else:
        active = bool(active_raw)
    if role == "معلم" and not class_name:
        raise _admin_user_error(
            "Teacher requires class_name.", "المعلم يحتاج فصلًا مرتبطًا به.")
    if role == "ولي أمر":
        if not student_id:
            raise _admin_user_error(
                "Parent requires student_id.",
                "ولي الأمر يحتاج معرّف الطالب المرتبط به.")
        if not _ADMIN_STUDENT_ID_RE.fullmatch(student_id):
            raise _admin_user_error(
                f"Invalid student_id: {student_id!r}.",
                "معرّف الطالب غير صالح؛ المطلوب معرّف مجهول مثل STU-0001.")
    if role != "معلم":
        class_name = ""
    if role != "ولي أمر":
        student_id = ""
    return {
        "email": email, "name": name, "role": role, "scope": scope,
        "active": active, "class_name": class_name,
        "student_id": student_id,
    }


def _admin_user_view(user: dict[str, Any]) -> dict[str, Any]:
    return {
        **user,
        "role_en": _ADMIN_USER_ROLE_EN.get(user["role"], ""),
        "access": user["scope"],
        "scope_en": _ADMIN_USER_SCOPE_EN.get(user["scope"], ""),
        "is_admin_email": user["email"] in get_settings().admin_emails,
    }


def _list_admin_users(transport: AppsScriptTransport) -> list[dict[str, Any]]:
    try:
        contacts = transport.list_contacts()
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    users = []
    for contact in contacts:
        raw = {
            "email": contact.get("email") or contact.get("البريد_الإلكتروني"),
            "name": contact.get("name") or contact.get("الاسم"),
            "role": contact.get("role") or contact.get("الدور"),
            "scope": (contact.get("scope") or contact.get("access")
                      or contact.get("مستوى_الوصول")),
            "active": contact.get("active", contact.get("مفعّل", True)),
            "class_name": contact.get("class_name") or contact.get("الفصل"),
            "student_id": contact.get("student_id"),
        }
        try:
            users.append(_validate_admin_user_fields(raw))
        except APIError:
            # A hand-edited sheet row must not hide every other user from
            # the admin; surface it normalized as far as possible.
            users.append({
                "email": normalize_email(raw["email"]),
                "name": str(raw["name"] or "").strip(),
                "role": str(raw["role"] or "").strip(),
                "scope": str(raw["scope"] or "").strip(),
                "active": raw["active"] is True
                or str(raw["active"]).strip() == "نعم",
                "class_name": str(raw["class_name"] or "").strip(),
                "student_id": str(raw["student_id"] or "").strip(),
            })
    return [u for u in users if u["email"]]


def _find_admin_user(
    users: list[dict[str, Any]], email: str,
    role_selector: str | None, student_selector: str | None,
) -> dict[str, Any]:
    matches = [u for u in users if u["email"] == email]
    if role_selector:
        role = _normalize_admin_role(role_selector)
        matches = [u for u in matches if u["role"] == role]
    if student_selector is not None:
        matches = [u for u in matches
                   if u["student_id"] == student_selector.strip()]
    if not matches:
        raise _admin_user_error(
            f"User {email} not found.", "المستخدم غير موجود.",
            status_code=404, error_code="USER_NOT_FOUND")
    if len(matches) > 1:
        raise _admin_user_error(
            f"Email {email} has {len(matches)} rows; specify role/student_id.",
            "لهذا البريد أكثر من صف في جهات الاتصال؛ حدّد الدور أو معرّف "
            "الطالب لاختيار الصف المقصود.",
            status_code=409, error_code="USER_AMBIGUOUS")
    return matches[0]


def _guard_admin_removal(
    principal: Principal, users_after: list[dict[str, Any]],
    target_email: str, *, removing_admin: bool,
) -> None:
    """Block self-lockout and removing the last effective admin.

    Effective admins = ADMIN_EMAILS (always admin at login, sheet or not)
    plus active إدارة contacts. Deleting/deactivating/demoting the sole
    ADMIN_EMAILS admin is blocked too: that row is the visible record of
    the only env admin, and removing it needs an env change first.
    """
    if not removing_admin:
        return
    if principal.email and principal.email == target_email:
        raise _admin_user_error(
            "Admins cannot delete/deactivate/demote themselves.",
            "لا يمكنك حذف حسابك أو تعطيله أو تخفيض دورك بنفسك.",
            status_code=409, error_code="SELF_LOCKOUT")
    env_admins = get_settings().admin_emails
    if target_email in env_admins and len(env_admins) <= 1:
        raise _admin_user_error(
            "Cannot remove the last ADMIN_EMAILS admin.",
            "هذا هو بريد الإدارة الوحيد في إعدادات الخادم (ADMIN_EMAILS)؛ "
            "لا يمكن حذفه أو تعطيله أو تخفيض دوره من هنا.",
            status_code=409, error_code="LAST_ADMIN")
    effective_after = set(env_admins) | {
        u["email"] for u in users_after
        if u["role"] == "إدارة" and u["active"]
    }
    if not effective_after:
        raise _admin_user_error(
            "Cannot remove the last active admin.",
            "لا يمكن حذف أو تعطيل أو تخفيض آخر حساب إدارة مفعّل في النظام.",
            status_code=409, error_code="LAST_ADMIN")


def _sync_contacts_access_best_effort(
    transport: AppsScriptTransport,
) -> dict[str, Any]:
    try:
        result = transport.sync_contacts_access()
    except Exception as exc:  # write already landed; report, don't undo
        return {"ok": False, "error": str(getattr(exc, "message", exc))}
    return {"ok": True, **(result if isinstance(result, dict) else {})}


def _upsert_admin_user(
    transport: AppsScriptTransport, user: dict[str, Any]
) -> None:
    contact = {
        "name": user["name"], "role": user["role"], "email": user["email"],
        "student_id": user["student_id"], "class_name": user["class_name"],
        "access": user["scope"], "active": user["active"],
    }
    try:
        result = transport.upsert_contacts([contact])
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    rejected = result.get("rejected") or []
    if rejected:
        raise _admin_user_error(
            f"Contacts sheet rejected the user: {rejected}",
            "رفضت ورقة جهات الاتصال حفظ هذا المستخدم؛ تحقق من البيانات.",
            status_code=502, error_code="SHEETS_ERROR")


def _delete_admin_user_row(
    transport: AppsScriptTransport, user: dict[str, Any]
) -> None:
    try:
        result = transport.delete_contact(
            user["email"], role=user["role"], student_id=user["student_id"])
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    if int(result.get("deleted") or 0) != 1:
        raise _admin_user_error(
            f"delete_contact removed {result.get('deleted')} rows.",
            "لم يُحذف صف المستخدم من ورقة جهات الاتصال.",
            status_code=502, error_code="SHEETS_ERROR")


def _audit_admin_user(
    principal: Principal, transport: AppsScriptTransport,
    action: str, user: dict[str, Any],
) -> None:
    audit_log(
        principal=principal, action=action, target=user["email"],
        details=(f"الدور: {user['role']}، الوصول: {user['scope']}، "
                 f"مفعّل: {'نعم' if user['active'] else 'لا'}"
                 + (f"، الفصل: {user['class_name']}"
                    if user["class_name"] else "")
                 + (f"، الطالب: {user['student_id']}"
                    if user["student_id"] else "")),
        transport=transport,
    )


@router.get("/admin/users", tags=["Admin Users"])
def admin_list_users(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """All جهات_الاتصال users. Admin only."""
    _require_admin(principal)
    transport = _require_transport()
    users = _list_admin_users(transport)
    audit_log(
        principal=principal, action="عرض قائمة المستخدمين",
        details=f"عدد المستخدمين {len(users)}", transport=transport,
    )
    views = [_admin_user_view(u) for u in users]
    return {"users": views, "count": len(views)}


@router.post("/admin/users", status_code=201, tags=["Admin Users"])
def admin_create_user(
    req: AdminUserCreateRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Create one contacts user (email+role+student_id must be new;
    PATCH edits an existing row). Admin only."""
    _require_admin(principal)
    user = _validate_admin_user_fields(req.model_dump())
    transport = _require_transport()
    users = _list_admin_users(transport)
    if any(u["email"] == user["email"] and u["role"] == user["role"]
           and u["student_id"] == user["student_id"] for u in users):
        raise _admin_user_error(
            f"User {user['email']} ({user['role']}) already exists.",
            "هذا المستخدم موجود أصلًا بنفس الدور؛ عدّله بدل إضافته من جديد.",
            status_code=409, error_code="USER_EXISTS")
    _upsert_admin_user(transport, user)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(principal, transport, "إضافة مستخدم", user)
    return {"user": _admin_user_view(user), "sync_access": sync_access}


@router.patch("/admin/users/{email}", tags=["Admin Users"])
def admin_patch_user(
    email: str,
    req: AdminUserPatchRequest,
    role: str | None = Query(default=None),
    student_id: str | None = Query(default=None),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Partially update one contacts row (role/scope/active/name/class/
    student). A role/student change moves the row to its new
    email+role+student_id key (upsert new, delete old). Admin only."""
    _require_admin(principal)
    target_email = _validate_admin_email(email)
    if req.email and _validate_admin_email(req.email) != target_email:
        raise _admin_user_error(
            "Email is immutable via PATCH.",
            "لا يمكن تغيير البريد الإلكتروني بالتعديل؛ احذف المستخدم "
            "وأضفه بالبريد الجديد.")
    transport = _require_transport()
    users = _list_admin_users(transport)
    current = _find_admin_user(
        users, target_email,
        req.current_role or role,
        req.current_student_id if req.current_student_id is not None
        else student_id,
    )
    merged = dict(current)
    updates = req.model_dump(exclude_unset=True)
    for field in ("name", "role", "scope", "active",
                  "class_name", "student_id"):
        if field in updates and updates[field] is not None:
            merged[field] = updates[field]
    # Role changed without an explicit scope: scope follows the new role.
    if "role" in updates and "scope" not in updates:
        merged["scope"] = None
    user = _validate_admin_user_fields(merged)
    removing_admin = (
        (current["role"] == "إدارة" or target_email
         in get_settings().admin_emails)
        and (user["role"] != "إدارة" or not user["active"])
        and (current["active"] or target_email
             in get_settings().admin_emails)
    )
    users_after = [u for u in users if u is not current] + [user]
    _guard_admin_removal(
        principal, users_after, target_email,
        removing_admin=bool(removing_admin))
    if any(u is not current and u["email"] == user["email"]
           and u["role"] == user["role"]
           and u["student_id"] == user["student_id"] for u in users):
        raise _admin_user_error(
            f"User {user['email']} ({user['role']}) already exists.",
            "يوجد صف آخر بنفس البريد والدور؛ لا يمكن دمج الصفين بالتعديل.",
            status_code=409, error_code="USER_EXISTS")
    _upsert_admin_user(transport, user)
    if (user["role"], user["student_id"]) != (
            current["role"], current["student_id"]):
        _delete_admin_user_row(transport, current)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(principal, transport, "تعديل مستخدم", user)
    return {"user": _admin_user_view(user), "sync_access": sync_access}


@router.delete("/admin/users/{email}", tags=["Admin Users"])
def admin_delete_user(
    email: str,
    role: str | None = Query(default=None),
    student_id: str | None = Query(default=None),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Delete one contacts row (selector query params when the email has
    several rows). Admin only."""
    _require_admin(principal)
    target_email = _validate_admin_email(email)
    transport = _require_transport()
    users = _list_admin_users(transport)
    current = _find_admin_user(users, target_email, role, student_id)
    removing_admin = (
        current["role"] == "إدارة" and current["active"]
    ) or target_email in get_settings().admin_emails
    _guard_admin_removal(
        principal, [u for u in users if u is not current], target_email,
        removing_admin=bool(removing_admin))
    _delete_admin_user_row(transport, current)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(principal, transport, "حذف مستخدم", current)
    return {
        "deleted": True, "email": current["email"],
        "role": current["role"], "student_id": current["student_id"],
        "sync_access": sync_access,
    }


@router.post("/reports/send-monthly-emails", tags=["Contacts & Email"])
def send_monthly_emails(
    req: SendMonthlyEmailsRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    _require_roles(principal, ("admin", "counselor"))
    month = _validate_month(req.month)
    if req.test_mode and not req.test_emails:
        raise APIError(422, "test_mode requires test_emails.", "TEST_EMAILS_REQUIRED",
                       "وضع التجربة يتطلب بريدًا تجريبيًا واحدًا على الأقل.")
    transport = _require_transport()
    try:
        result = transport.send_monthly_emails(month, req.test_mode, req.test_emails)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    audit_log(
        principal=principal, action="إرسال الإيميلات الشهرية",
        target=month,
        details=(
            f"أُرسل {result.get('sent', 0)} إيميلًا"
            + (" (وضع التجربة)" if req.test_mode else "")
        ),
        transport=transport,
    )
    return result


@router.post("/reports/class-summary", tags=["Reports & AI"])
def class_summary(
    req: ClassSummaryRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Aggregate-only Gemini executive summary for a class/cohort."""
    _require_roles(principal, ("admin", "counselor", "teacher"))
    _require_teacher_class(principal)
    if principal.role == "teacher":
        req = req.model_copy(update={"class_name": principal.class_name})
    month = _validate_month(req.month)
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    if req.class_name:
        records = [r for r in records
                   if str(r.get("الفصل") or "").strip() == req.class_name.strip()]
    clean_records = [
        {k: v for k, v in r.items()
         if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                      "الاسم", "الفصل", "صورة_الطالب", "موافقة_الصورة")}
        for r in records[:500]
    ]
    if not clean_records:
        raise APIError(404, "No students found for summary.", "NO_STUDENTS",
                       "لا يوجد طلاب لإنشاء الملخص.")
    try:
        norm_df = normalize_batch_payload(clean_records, horizon=req.horizon)
        model, active_info, _ = get_model_and_info(req.horizon)
        scored = score_dataframe(norm_df, model, active_info["features_used"])
    except ValueError as exc:
        raise APIError(422, f"Invalid student records: {exc}", "INVALID_STUDENT_PAYLOAD",
                       "بيانات الطلاب في جدول البيانات غير صالحة.") from exc
    stats = {
        "month": month,
        "class_name": req.class_name or "الكل",
        "total_students": int(len(scored)),
        "high_risk_count": int((scored["risk_level"] == "High").sum()),
        "medium_risk_count": int((scored["risk_level"] == "Medium").sum()),
        "low_risk_count": int((scored["risk_level"] == "Low").sum()),
        "avg_risk_percent": round(float(scored["risk_percent"].mean()), 1),
        "avg_absences": round(float(pd.to_numeric(scored["absences"], errors="coerce").mean()), 1),
        "avg_G1": round(float(pd.to_numeric(scored["G1"], errors="coerce").mean()), 1),
    }
    text, ai_used = generate_class_summary(stats, month)
    return {"month": month, "stats": stats, "summary_ar": text, "ai_used": ai_used}


@router.post("/reports/class-summary/structured", tags=["Reports & AI"])
def class_summary_structured(
    req: ClassSummaryRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Structured Gemini JSON summary (proposal keys) + early-decline list."""
    base = class_summary(req, principal)
    if principal.role == "teacher" and principal.class_name:
        req = req.model_copy(update={"class_name": principal.class_name})
    stats = dict(base["stats"])
    # Early decline needs scored rows with G2; recompute honestly from sheet.
    decline: list[dict[str, Any]] = []
    try:
        transport = _require_transport()
        records = transport.read_records("", "الطلاب")
        if req.class_name:
            records = [r for r in records
                       if str(r.get("الفصل") or "").strip() == req.class_name.strip()]
        clean_records = [
            {k: v for k, v in r.items()
             if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                          "الاسم", "الفصل", "صورة_الطالب", "موافقة_الصورة")}
            for r in records[:500]
        ]
        norm_df = normalize_batch_payload(clean_records, horizon="late")
        model, active_info, _ = get_model_and_info("late")
        scored = score_dataframe(norm_df, model, active_info["features_used"])
        decline = early_decline_items(scored.to_dict("records"))
        stats["has_G2"] = bool(decline) or bool(
            pd.to_numeric(scored.get("G2"), errors="coerce").notna().any()
        ) if "G2" in scored else False
        stats["early_decline_count"] = len(decline)
    except Exception:
        stats["has_G2"] = False
        stats["early_decline_count"] = 0
    structured, ai_used = generate_structured_class_summary(stats, base["month"])
    return {
        **base,
        "stats": stats,
        "ai_used": ai_used,
        "structured": structured,
        "early_decline": decline,
    }


@router.post("/reports/data-quality", tags=["Reports & AI"])
def reports_data_quality(
    req: DataQualityRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Data-quality monitor over sheet cohort (missing/duplicates/conflicts)."""
    _require_roles(principal, ("admin", "counselor"))
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    return data_quality_report(records[:1000])


def _create_followups(
    transport: AppsScriptTransport,
    records: list[dict[str, Any]],
    horizon: HorizonType,
    limit: int,
) -> dict[str, Any]:
    """Score cohort, create Calendar follow-ups for high-risk (IDs only)."""
    clean_records = [
        {k: v for k, v in r.items()
         if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                      "الاسم", "الفصل", "صورة_الطالب", "موافقة_الصورة")}
        for r in records[:500]
    ]
    if not clean_records:
        raise APIError(404, "No students found.", "NO_STUDENTS", "لا يوجد طلاب.")
    try:
        norm_df = normalize_batch_payload(clean_records, horizon=horizon)
        model, active_info, _ = get_model_and_info(horizon)
        scored = score_dataframe(norm_df, model, active_info["features_used"])
        attrib = compute_local_attributions(
            scored, model, active_info["features_used"], active_info["categorical_cols"])
    except ValueError as exc:
        raise APIError(422, f"Invalid student records: {exc}", "INVALID_STUDENT_PAYLOAD",
                       "بيانات الطلاب في جدول البيانات غير صالحة.") from exc
    items: list[dict[str, Any]] = []
    for idx, (_, row) in enumerate(scored.iterrows()):
        if str(row["risk_level"]) != "High":
            continue
        drivers = get_top_drivers_list(
            row, attrib["contrib_matrix"][idx], attrib["orig_features"],
            unit_label=attrib["unit_label"], method_label=attrib["method_label"], top_k=3)
        plan = generate_student_improvement_plan(row, horizon=horizon, top_drivers=drivers)
        actions = plan.get("immediate_actions_48h") or []
        first = actions[0].get("action_ar", "") if actions and isinstance(actions[0], dict) else ""
        items.append({
            "student_id": str(row["student_id"]),
            "risk_percent": float(row["risk_percent"]),
            "action_ar": str(first)[:300],
        })
    items.sort(key=lambda x: x["risk_percent"], reverse=True)
    items = items[: limit]
    if not items:
        return {"created": 0, "skipped": 0, "message_ar": "لا يوجد طلاب خطورة عالية."}
    try:
        return transport.create_followup_events(items)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


@router.post("/reports/followup-events", tags=["Contacts & Email"])
def followup_events(
    req: FollowupEventsRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Create Google Calendar follow-ups for high-risk students (IDs only)."""
    _require_roles(principal, ("admin", "counselor"))
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    return _create_followups(transport, records, req.horizon, req.limit)


@router.get("/sources", tags=["Evidence & Alignment"])
def get_sources() -> dict[str, Any]:
    manifest = load_sources_manifest()
    integrity = verify_sources_integrity()
    return {
        **manifest,
        **integrity,
    }


@router.get("/course-alignment", tags=["Evidence & Alignment"])
def course_alignment() -> dict[str, Any]:
    return get_course_alignment()


@router.get("/sheets/status", response_model=SheetsStatusResponse, tags=["Google Sheets"])
def sheets_status(sheet_id: str | None = Query(None)) -> dict[str, Any]:
    service = GoogleSheetsService()
    try:
        return service.get_status(sheet_id=sheet_id)
    except GoogleSheetsCredentialError as exc:
        raise APIError(
            status_code=400,
            detail=exc.message,
            error_code="INVALID_SHEETS_CREDENTIALS",
            message_ar=exc.message_ar,
        ) from exc


def _scope_import_result(
    result: dict[str, Any], principal: Principal
) -> dict[str, Any]:
    """Parent sees only own student; teacher only own class (core/auth.py)."""
    if principal.unrestricted:
        return result
    records = filter_records(principal, list(result.get("records") or []))
    return {**result, "records": records, "rows_imported": len(records),
            "validation": _scrub_validation(result.get("validation"),
                                            len(records))}


@router.post("/sheets/import", response_model=SheetsImportResponse, tags=["Google Sheets"])
async def sheets_import(
    request: Request, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    service = GoogleSheetsService()
    content_type = (request.headers.get("content-type") or "").lower()

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise APIError(
                status_code=422,
                detail="Multipart request must include a 'file' field.",
                error_code="MISSING_FALLBACK_FILE",
                message_ar="يجب إرفاق ملف CSV أو Excel.",
            )
        file_bytes = await upload.read(settings.MAX_BODY_BYTES + 1)
        if len(file_bytes) > settings.MAX_BODY_BYTES:
            raise APIError(413, 'Uploaded file too large.', 'PAYLOAD_TOO_LARGE',
                           'حجم الملف أكبر من الحد المسموح.')
        horizon: HorizonType = normalize_horizon(form.get("horizon", "early"))  # type: ignore[assignment]
        sheet_id = form.get("sheet_id")
        worksheet_name = str(form.get("worksheet_name") or "الطلاب")
        try:
            return _scope_import_result(
                service.import_students(
                    sheet_id=str(sheet_id) if sheet_id else None,
                    worksheet_name=worksheet_name,
                    fallback_file_bytes=file_bytes,
                    fallback_filename=getattr(upload, "filename", "fallback.csv"),
                    horizon=horizon,
                ),
                principal,
            )
        except ValueError as exc:
            raise APIError(
                status_code=400,
                detail=str(exc),
                error_code="INVALID_FALLBACK_FILE",
                message_ar="تعذر قراءة ملف الاستيراد المحلي؛ تأكد من صيغته.",
            ) from exc

    raw_body = await request.body()
    if raw_body.strip():
        try:
            body_json = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise APIError(
                status_code=400,
                detail=f"Malformed JSON request body: {exc}",
                error_code="INVALID_JSON",
                message_ar="تنسيق JSON في الطلب غير صالح.",
            ) from exc
    else:
        body_json = {}

    try:
        parsed_req = SheetsImportRequest.model_validate(body_json)
    except Exception as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="VALIDATION_ERROR",
            message_ar="معاملات استيراد جدول البيانات غير صالحة.",
        ) from exc

    try:
        return _scope_import_result(
            service.import_students(
                sheet_id=parsed_req.sheet_id,
                worksheet_name=parsed_req.worksheet_name,
                credentials_json=parsed_req.credentials_json,
                horizon=parsed_req.horizon,
                allow_fallback=parsed_req.allow_fallback,
            ),
            principal,
        )
    except GoogleSheetsCredentialError as exc:
        raise APIError(400, exc.message, "INVALID_SHEETS_CREDENTIALS", exc.message_ar) from exc
    except GoogleSheetsUnavailableError as exc:
        raise APIError(503, exc.message, "SHEETS_UNAVAILABLE", exc.message_ar) from exc
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


@router.post("/sheets/export", response_model=SheetsExportResponse, tags=["Google Sheets"])
def sheets_export(
    req: SheetsExportRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    # Writing predictions/plans back to the sheet is staff-only. A teacher
    # may only export an explicit payload from their own class: the default
    # / student_ids paths resolve against the reference cohort, not a class.
    _require_roles(principal, ("admin", "counselor", "teacher"))
    export_students = req.students
    if principal.role == "teacher":
        _require_teacher_class(principal)
        if not export_students:
            raise _forbidden("يمكنك تصدير طلاب فصلك فقط.")
        export_students = [
            st for st in export_students
            if isinstance(st, dict)
            and record_class_name(st) == principal.class_name
        ]
        if not export_students:
            raise _forbidden("يمكنك تصدير طلاب فصلك فقط.")
    model, active_info, _ = get_model_and_info(req.horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]

    if export_students is not None and len(export_students) > 0:
        raw_df = pd.DataFrame(export_students)
        if all(c in raw_df.columns for c in feature_cols):
            work_df = raw_df.drop(columns=["G3"], errors="ignore")
            if req.horizon == "early":
                work_df = work_df.drop(columns=["G2"], errors="ignore")
            scored_df = score_dataframe(work_df, model, feature_cols)
        else:
            try:
                norm_df = normalize_batch_payload(export_students, horizon=req.horizon)
            except ValueError as exc:
                raise APIError(
                    status_code=422,
                    detail=str(exc),
                    error_code="INVALID_EXPORT_STUDENTS",
                    message_ar="بيانات الطلاب للتصدير غير صالحة؛ راجع الحقول والقيم المسموحة.",
                ) from exc
            scored_df = score_dataframe(norm_df, model, feature_cols)
    else:
        default_df = load_default_data()
        work_df = default_df.drop(columns=["G3"], errors="ignore")
        if req.horizon == "early":
            work_df = work_df.drop(columns=["G2"], errors="ignore")
        full_scored = score_dataframe(work_df, model, feature_cols)
        if req.student_ids:
            wanted = {str(s).strip() for s in req.student_ids}
            scored_df = full_scored[full_scored["student_id"].isin(wanted)].copy()
            if scored_df.empty:
                # Never substitute other students for unknown ids.
                raise APIError(
                    status_code=404,
                    detail="None of the requested student_ids were found.",
                    error_code="STUDENT_NOT_FOUND",
                    message_ar="لم يتم العثور على أي من الطلاب المطلوبين.",
                )
        else:
            scored_df = full_scored.sort_values("risk_probability", ascending=False).head(25)

    scored_df = scored_df.reset_index(drop=True)
    attrib = compute_local_attributions(scored_df, model, feature_cols, cat_cols)

    top_drivers_col: list[str] = []
    next_steps_col: list[str] = []
    plans_by_id: dict[str, dict[str, Any]] = {}

    for idx in range(len(scored_df)):
        row = scored_df.iloc[idx]
        sid = str(row["student_id"])
        drivers = get_top_drivers_list(
            row,
            attrib["contrib_matrix"][idx],
            attrib["orig_features"],
            unit_label=attrib["unit_label"],
            method_label=attrib["method_label"],
            top_k=3,
        )
        top_drivers_col.append(
            format_top_drivers(row, attrib["contrib_matrix"][idx], attrib["orig_features"], top_k=3)
        )
        next_steps_col.append(get_suggested_next_step(row, horizon=req.horizon))
        plans_by_id[sid] = generate_student_improvement_plan(
            row, horizon=req.horizon, top_drivers=drivers
        )

    scored_df["top_risk_drivers"] = top_drivers_col
    scored_df["suggested_next_step"] = next_steps_col

    service = GoogleSheetsService()
    try:
        return service.export_results(
            sheet_id=req.sheet_id,
            scored_df=scored_df,
            plans_by_id=plans_by_id,
            worksheet_name=req.worksheet_name,
            credentials_json=req.credentials_json,
            fmt=req.format,
            allow_fallback=req.allow_fallback,
        )
    except GoogleSheetsCredentialError as exc:
        raise APIError(400, exc.message, "INVALID_SHEETS_CREDENTIALS", exc.message_ar) from exc
    except GoogleSheetsUnavailableError as exc:
        raise APIError(503, exc.message, "SHEETS_UNAVAILABLE", exc.message_ar) from exc
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


# --------------------------------------------------------------------------
# Magic-code auth endpoints
# --------------------------------------------------------------------------

def _require_auth_configured() -> str:
    secret = get_settings().APP_SECRET.strip()
    if not secret:
        raise APIError(
            status_code=503,
            detail="auth_not_configured: APP_SECRET is not set on the server.",
            error_code="AUTH_NOT_CONFIGURED",
            message_ar="تسجيل الدخول غير مفعّل على الخادم بعد.",
        )
    return secret


@router.post(
    "/auth/request-code", response_model=AuthRequestCodeResponse, tags=["Auth"]
)
def auth_request_code(req: AuthRequestCodeRequest) -> dict[str, Any]:
    """Always generic success: never reveal whether the email is registered,
    what role it has, or whether the webhook/email actually succeeded."""
    _require_auth_configured()
    email = normalize_email(req.email)
    try:
        transport = AppsScriptTransport.from_settings()
        if transport is not None:
            transport.send_login_code(
                email, is_admin=is_admin_email(email, get_settings().admin_emails)
            )
    except Exception:
        pass  # generic response regardless (no user enumeration)
    return {
        "sent": True,
        "message_ar": "إذا كان هذا البريد مسجلًا لدينا فسيصلك رمز دخول مكوّن من 6 أرقام خلال دقائق.",
    }


@router.post(
    "/auth/verify-code", response_model=AuthVerifyCodeResponse, tags=["Auth"]
)
def auth_verify_code(req: AuthVerifyCodeRequest) -> dict[str, Any]:
    secret = _require_auth_configured()
    email = normalize_email(req.email)
    transport = _require_transport()
    try:
        data = transport.verify_login_code(
            email,
            req.code,
            is_admin=is_admin_email(email, get_settings().admin_emails),
        )
    except GoogleSheetsError as exc:
        lowered = exc.message.lower()
        if any(k in lowered for k in ("invalid", "expired", "not_found", "code")):
            audit_log(
                actor=email, action="محاولة تسجيل دخول فاشلة",
                details="رمز غير صحيح أو منتهي الصلاحية", transport=transport,
            )
            raise APIError(
                401, "Invalid or expired login code.", "INVALID_CODE",
                "رمز الدخول غير صحيح أو منتهي الصلاحية.",
            ) from exc
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    if data.get("valid") is not True:
        audit_log(
            actor=email, action="محاولة تسجيل دخول فاشلة",
            details="رمز غير صحيح أو منتهي الصلاحية", transport=transport,
        )
        raise APIError(
            401, "Invalid or expired login code.", "INVALID_CODE",
            "رمز الدخول غير صحيح أو منتهي الصلاحية.",
        )
    role = resolve_role(email, data.get("role"), get_settings().admin_emails)
    if role not in KNOWN_ROLES:
        audit_log(
            actor=email, action="محاولة تسجيل دخول فاشلة",
            details="لا يوجد دور معيّن لهذا البريد", transport=transport,
        )
        raise APIError(
            401, "Login code valid but no role is assigned.", "NO_ROLE",
            "لم يتم تعيين دور لهذا البريد؛ تواصل مع إدارة المدرسة.",
        )
    student_id = str(data.get("student_id") or "").strip()
    class_name = str(data.get("class_name") or data.get("الفصل") or "").strip()
    name = str(data.get("name") or data.get("الاسم") or "").strip()
    token = issue_token(
        secret, email=email, role=role,
        student_id=student_id, class_name=class_name, name=name,
    )
    audit_log(
        actor=email, role=role, action="تسجيل دخول ناجح",
        transport=transport,
    )
    return {
        "token": token,
        "token_type": "bearer",
        "expires_in": TOKEN_TTL_SECONDS,
        "email": email,
        "role": role,
        "role_ar": ROLE_AR.get(role, role),
        "student_id": student_id,
        "class_name": class_name,
        "name": name,
    }


@router.get("/auth/me", tags=["Auth"])
def auth_me(principal: Principal = Depends(require_auth)) -> dict[str, Any]:
    return {
        "email": principal.email,
        "role": principal.role,
        "role_ar": ROLE_AR.get(principal.role, principal.role),
        "student_id": principal.student_id,
        "class_name": principal.class_name,
        "name": principal.name,
        "auth_method": principal.auth_method,
        "auth_enabled": bool(get_settings().APP_SECRET.strip()),
    }


# --------------------------------------------------------------------------
# Profile (الملف الشخصي) + dashboard summary (ملخص لوحة التحكم)
# --------------------------------------------------------------------------

_PROFILE_PERMISSIONS = {
    "admin": [
        "profile:read", "dashboard:read", "students:read", "students:write",
        "tasks:read", "tasks:write", "tasks:delete", "interventions:write",
        "reports:write", "users:manage", "audit:read", "automation:approve",
    ],
    "counselor": [
        "profile:read", "dashboard:read", "students:read", "students:write",
        "tasks:read", "tasks:write", "tasks:delete", "interventions:write",
        "reports:write", "automation:approve",
    ],
    "teacher": [
        "profile:read", "dashboard:read", "students:read_own_class",
        "tasks:read_own_class_or_assigned",
        "tasks:write_own_class_or_assigned",
        "tasks:delete_own_class_or_assigned", "interventions:write_own_class",
    ],
    "parent": [
        "profile:read", "dashboard:read_own_child", "tasks:read_own_child",
        "students:read_own_child",
    ],
}


@router.get("/me/profile", tags=["Auth"])
def my_profile(principal: Principal = Depends(require_auth)) -> dict[str, Any]:
    """Current user's profile from the verified token claims (no sheet
    lookup, no secrets): identity, role, scope and permissions."""
    scope_type = {
        "admin": "all", "counselor": "all",
        "teacher": "class", "parent": "student",
    }.get(principal.role, "none")
    profile = {
        "email": principal.email,
        "name": principal.name,
        "role": principal.role,
        "role_ar": ROLE_AR.get(principal.role, principal.role),
        "student_id": principal.student_id,
        "class_name": principal.class_name,
        "auth_method": principal.auth_method,
        "auth_enabled": bool(get_settings().APP_SECRET.strip()),
        "read_only": principal.role == "parent",
        "scope": {
            "type": scope_type,
            "type_ar": {"all": "الكل", "class": "فصل",
                        "student": "طالب", "none": "لا شيء"}[scope_type],
            "class_name": principal.class_name,
            "student_id": principal.student_id,
        },
        "permissions": _PROFILE_PERMISSIONS.get(principal.role, []),
    }
    return {"profile": profile, "user": profile, **profile}


def _dashboard_error_ar(exc: Exception) -> str:
    if isinstance(exc, GoogleSheetsError):
        return exc.message_ar or "تعذّر تحميل هذا الجزء حاليًا."
    if isinstance(exc, APIError):
        return exc.message_ar
    return "تعذّر تحميل هذا الجزء حاليًا."


def _recent_intervention(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "student_id": str(row.get("student_id") or "").strip(),
        "action": str(row.get("action") or "").strip()[:300],
        "result": str(row.get("result") or "").strip()[:300],
        "notes": str(row.get("notes") or "").strip()[:300],
        "created_by": str(row.get("created_by") or "").strip(),
        "created_at": str(
            row.get("created_at") or row.get("date") or row.get("time")
            or row.get("الوقت") or row.get("التاريخ") or "").strip() or None,
    }


def _recent_report(row: dict[str, Any]) -> dict[str, Any]:
    try:
        risk_percent: float | None = float(row.get("risk_percent"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        risk_percent = None
    risk_level = str(row.get("risk_level") or "").strip()
    return {
        "student_id": str(row.get("student_id") or "").strip(),
        "month": _archive_month(row.get("month")),
        "risk_level": risk_level,
        "risk_level_ar": risk_label_ar(risk_level) if risk_level else "",
        "risk_percent": risk_percent,
        "generated_at": str(row.get("generated_at") or "").strip() or None,
    }


@router.get("/dashboard/summary", tags=["Dashboard"])
def dashboard_summary(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Role-scoped counts + recent items for the dashboard home.

    Graceful by design: every source (students/risk, tasks+interventions,
    report sections) degrades independently to zero counts plus an Arabic
    ``errors`` entry — including when the Sheets webhook is not configured
    at all — instead of failing the whole summary. Scope: admin/counselor
    everything; teacher their class (+ tasks assigned to them); parent
    their child only. ``generated_at`` is UTC ISO-8601.
    """
    from datetime import datetime, timezone

    generated_at = now_iso()
    today = datetime.now(timezone.utc).date().isoformat()
    errors: dict[str, str] = {}
    transport = AppsScriptTransport.from_settings()

    scoped_students: list[dict[str, Any]] = []
    risk_counts = {"High": 0, "Medium": 0, "Low": 0}
    tasks: list[dict[str, Any]] = []
    interventions: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []

    if transport is None:
        errors["sheets"] = "رابط مزامنة جداول البيانات غير مضبوط على الخادم."
    else:
        try:
            records = transport.read_records("", "الطلاب")
            scoped_students = filter_records(principal, records)
        except Exception as exc:  # graceful: counts stay zero
            errors["students"] = _dashboard_error_ar(exc)
        if scoped_students:
            try:
                stats = _cohort_snapshot(scoped_students, "early")["stats"]
                risk_counts = {
                    "High": int(stats["high_risk_count"]),
                    "Medium": int(stats["medium_risk_count"]),
                    "Low": int(stats["low_risk_count"]),
                }
            except Exception:
                # Fall back to stored risk levels; never invent numbers.
                for record in scoped_students:
                    level = normalize_risk_level(record.get("risk_level"))
                    if level in risk_counts:
                        risk_counts[level] += 1
                if not any(risk_counts.values()):
                    errors["risk"] = (
                        "تعذّر حساب مستويات الخطورة من البيانات الحالية.")
        visible_ids = {
            str(r.get("student_id") or "").strip()
            for r in scoped_students
            if str(r.get("student_id") or "").strip()
        }
        if principal.role == "parent" and principal.student_id:
            visible_ids = {principal.student_id}

        def _in_scope(student_id: str) -> bool:
            return principal.unrestricted or student_id in visible_ids

        try:
            rows = _fetch_intervention_rows(transport)
            tasks = [t for t in fold_task_events(rows)
                     if can_view_task(principal, t)]
            interventions = [
                r for r in rows if not is_task_event(r)
                and not is_notification_event(r)
                and _in_scope(str(r.get("student_id") or "").strip())
            ]
        except Exception as exc:
            errors["tasks"] = _dashboard_error_ar(exc)
            errors["interventions"] = errors["tasks"]
        try:
            sections = transport.get_all_report_sections()
            reports = [
                s for s in sections if isinstance(s, dict)
                and _in_scope(str(s.get("student_id") or "").strip())
            ]
        except Exception as exc:
            errors["report_sections"] = _dashboard_error_ar(exc)

    tasks_by_status = {
        s: sum(1 for t in tasks if t["status"] == s) for s in TASK_STATUSES
    }
    tasks_by_priority = {
        p: sum(1 for t in tasks if t["priority"] == p) for p in TASK_PRIORITIES
    }
    open_tasks = [t for t in tasks if t["status"] != "done"]
    classes = {
        record_class_name(r) for r in scoped_students if record_class_name(r)
    }
    pending_approvals = (
        approvals_queue.pending_count()
        if principal.auth_method == "none"
        or principal.role in ("admin", "counselor")
        else None
    )
    counts = {
        "students": len(scoped_students),
        "classes": len(classes),
        "high_risk": risk_counts["High"],
        "medium_risk": risk_counts["Medium"],
        "low_risk": risk_counts["Low"],
        "tasks": len(tasks),
        "tasks_open": len(open_tasks),
        "tasks_done": tasks_by_status["done"],
        "tasks_overdue": sum(
            1 for t in open_tasks if t["due_date"] and t["due_date"] < today),
        "tasks_due_today": sum(
            1 for t in open_tasks if t["due_date"] == today),
        "interventions": len(interventions),
        "report_sections": len(reports),
        "pending_approvals": pending_approvals,
    }
    recent_tasks = [
        present_task(t)
        for t in sorted(tasks, key=lambda t: t["updated_at"] or "",
                        reverse=True)[:5]
    ]
    recent_interventions = [
        _recent_intervention(r) for r in list(reversed(interventions))[:5]
    ]
    recent_reports = [
        _recent_report(r)
        for r in sorted(
            reports,
            key=lambda r: (_archive_month(r.get("month")),
                           str(r.get("generated_at") or "")),
            reverse=True,
        )[:5]
    ]
    return {
        "generated_at": generated_at,
        "scope": {
            "role": principal.role,
            "role_ar": ROLE_AR.get(principal.role, principal.role),
            "class_name": principal.class_name,
            "student_id": principal.student_id,
            "read_only": principal.role == "parent",
        },
        "counts": counts,
        "tasks_by_status": tasks_by_status,
        "tasks_by_priority": tasks_by_priority,
        "risk": {
            "high": risk_counts["High"],
            "medium": risk_counts["Medium"],
            "low": risk_counts["Low"],
        },
        "recent": {
            "tasks": recent_tasks,
            "interventions": recent_interventions,
            "reports": recent_reports,
        },
        "recent_tasks": recent_tasks,
        "recent_interventions": recent_interventions,
        "recent_reports": recent_reports,
        "errors": errors,
        "summary_ar": (
            f"الطلاب {counts['students']} (خطورة عالية {counts['high_risk']}، "
            f"متوسطة {counts['medium_risk']}، منخفضة {counts['low_risk']}) — "
            f"المهام {counts['tasks']} (مفتوحة {counts['tasks_open']}، "
            f"متأخرة {counts['tasks_overdue']}، منجزة {counts['tasks_done']}) — "
            f"التدخلات {counts['interventions']} — "
            f"أقسام التقارير {counts['report_sections']}."
        ),
    }


# --------------------------------------------------------------------------
# Report verification (public, no student data) + monthly run
# --------------------------------------------------------------------------

@router.get(
    "/reports/verify/{report_number}",
    response_model=VerifyReportResponse,
    tags=["Reports & AI"],
)
def verify_report(report_number: str) -> dict[str, Any]:
    """Public QR verification: validity/month/status only, never student data."""
    number = report_number.strip().upper()
    match = re.fullmatch(r"(?:SND|RSA)-(\d{4})(\d{2})-[A-Za-z0-9]+-\d{4}", number)
    if not match:
        return {"valid": False, "report_number": number, "month": None,
                "issued_at": None, "status": "غير موجود"}
    month = f"{match.group(1)}-{match.group(2)}"
    transport = _require_transport()
    try:
        data = transport.verify_report(number)
    except GoogleSheetsError as exc:
        if "unauthorized" in exc.message.lower() or "غير مصرح" in exc.message or "توكن" in exc.message_ar:
            raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
        return {"valid": False, "report_number": number, "month": month,
                "issued_at": None, "status": "غير موجود"}
    valid = data.get("valid") is True
    raw_status = str(data.get("status") or "")
    status = {
        "issued": "أصلي", "original": "أصلي", "أصلي": "أصلي",
        "not_found": "غير موجود", "غير موجود": "غير موجود",
    }.get(raw_status, raw_status or ("أصلي" if valid else "غير موجود"))
    return {
        "valid": valid,
        "report_number": number,
        "month": str(data.get("month") or month) if valid else month,
        "issued_at": str(data["issued_at"]) if data.get("issued_at") else None,
        "status": status,
    }


@router.post("/reports/monthly-run", tags=["Reports & AI"])
def monthly_run(
    req: MonthlyRunRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """One chunk of the monthly cycle: batch PDFs (offset/limit<=50), then
    monthly emails + follow-up events. Emails/follow-ups default to the
    first chunk only (offset==0) so paging never re-sends them; pass
    send_emails/create_followups explicitly to override."""
    _require_roles(principal, ("admin", "counselor"))
    month = _validate_month(req.month)
    if req.test_mode and not req.test_emails:
        raise APIError(422, "test_mode requires test_emails.", "TEST_EMAILS_REQUIRED",
                       "وضع التجربة يتطلب بريدًا تجريبيًا واحدًا على الأقل.")
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    total = len(records)
    reports, errors = _run_pdf_batch(
        transport, records, month, req.horizon, req.offset, req.limit
    )
    next_offset = req.offset + req.limit
    summary: dict[str, Any] = {
        "month": month,
        "offset": req.offset,
        "limit": req.limit,
        "total_students": total,
        "generated": len(reports),
        "reports": reports,
        "errors": errors,
        "next_offset": next_offset if next_offset < total else None,
    }
    send_emails = req.send_emails if req.send_emails is not None else req.offset == 0
    if send_emails:
        try:
            summary["emails"] = transport.send_monthly_emails(
                month, req.test_mode, req.test_emails
            )
        except GoogleSheetsError as exc:
            summary["emails"] = {"error": exc.message, "message_ar": exc.message_ar}
    else:
        summary["emails"] = {"skipped": True,
                             "reason": "not_first_chunk" if req.send_emails is None else "disabled",
                             "message_ar": "تم تخطي الإيميلات الشهرية في هذه الدفعة."}
    create_followups = (
        req.create_followups if req.create_followups is not None else req.offset == 0
    )
    if create_followups:
        try:
            summary["followups"] = _create_followups(transport, records, req.horizon, 25)
        except APIError as exc:
            summary["followups"] = {"error": exc.detail, "message_ar": exc.message_ar}
    else:
        summary["followups"] = {"skipped": True,
                                "reason": "not_first_chunk" if req.create_followups is None else "disabled",
                                "message_ar": "تم تخطي أحداث المتابعة في هذه الدفعة."}
    emails_sent = (
        summary["emails"].get("sent", 0)
        if isinstance(summary.get("emails"), dict) else 0
    )
    audit_log(
        principal=principal, action="التشغيل الشهري",
        target=month,
        details=(
            f"تقارير مُنشأة {len(reports)} من {total} طالبًا "
            f"(بدءًا من {req.offset})، إيميلات مرسلة {emails_sent}، "
            f"أخطاء {len(errors)}"
        ),
        transport=transport,
    )
    return summary


# --------------------------------------------------------------------------
# Ask (Gemini grounded in aggregate stats + decline IDs; rule fallback)
# --------------------------------------------------------------------------

def _cohort_snapshot(
    records: list[dict[str, Any]], horizon: HorizonType
) -> dict[str, Any]:
    """Aggregate stats + ID-only leader lists. Names/classes never included."""
    clean_records = [
        {k: v for k, v in r.items()
         if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                      "الاسم", "الفصل", "صورة_الطالب", "class_name", "name")}
        for r in records[:500]
    ]
    if not clean_records:
        raise APIError(404, "No students found.", "NO_STUDENTS", "لا يوجد طلاب.")
    try:
        norm_df = normalize_batch_payload(clean_records, horizon=horizon)
        model, active_info, _ = get_model_and_info(horizon)
        scored = score_dataframe(norm_df, model, active_info["features_used"])
    except ValueError as exc:
        raise APIError(422, f"Invalid student records: {exc}", "INVALID_STUDENT_PAYLOAD",
                       "بيانات الطلاب في جدول البيانات غير صالحة.") from exc
    rows = scored.to_dict("records")
    # Decline needs raw G1/G2 (early horizon drops G2 from scoring input).
    risk_by_id = {str(r.get("student_id")): r for r in rows}
    decline_rows = []
    for raw in clean_records:
        sid = str(raw.get("student_id") or "")
        scored_row = risk_by_id.get(sid, {})
        decline_rows.append({
            "student_id": sid, "G1": raw.get("G1"), "G2": raw.get("G2"),
            "risk_percent": scored_row.get("risk_percent"),
            "risk_level": scored_row.get("risk_level", ""),
        })
    decline = early_decline_items(decline_rows)

    def _leader(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "student_id": str(row.get("student_id", "")),
            "risk_percent": round(float(row.get("risk_percent") or 0), 1),
            "risk_level": str(row.get("risk_level", "")),
            "absences": _safe_opt_float(row.get("absences")),
            "G1": _safe_opt_float(row.get("G1")),
            "G2": _safe_opt_float(row.get("G2")),
        }

    top_risk = [_leader(r) for r in sorted(
        rows, key=lambda r: float(r.get("risk_percent") or 0), reverse=True)[:10]]
    absence_leaders = [_leader(r) for r in sorted(
        rows, key=lambda r: float(r.get("absences") or 0), reverse=True)[:10]]
    total = len(rows)
    stats = {
        "total_students": total,
        "high_risk_count": int((scored["risk_level"] == "High").sum()),
        "medium_risk_count": int((scored["risk_level"] == "Medium").sum()),
        "low_risk_count": int((scored["risk_level"] == "Low").sum()),
        "avg_risk_percent": round(float(scored["risk_percent"].mean()), 1) if total else 0.0,
        "avg_absences": round(float(pd.to_numeric(scored["absences"], errors="coerce").mean()), 1)
        if "absences" in scored and scored["absences"].notna().any() else None,
        "avg_G1": round(float(pd.to_numeric(scored["G1"], errors="coerce").mean()), 1)
        if "G1" in scored and scored["G1"].notna().any() else None,
        "early_decline_count": len(decline),
    }
    return {"stats": stats, "early_decline": decline,
            "top_risk": top_risk, "absence_leaders": absence_leaders}


def _ask_fallback(question: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Rule-based Arabic answers for common questions (IDs only, no names)."""
    q = question.strip().lower()
    stats = snapshot["stats"]
    decline = snapshot["early_decline"]
    top_risk = snapshot["top_risk"]
    absence = snapshot["absence_leaders"]
    evidence: list[str] = []
    actions: list[str] = []

    if any(k in q for k in ("تراجع", "انخفض", "انخفاض", "decline", "drop")):
        if decline:
            listing = "، ".join(
                f"{d['student_id']} (من {d['G1']} إلى {d['G2']}، تراجع {d['drop_points']})"
                for d in decline[:10]
            )
            answer = f"تراجع {len(decline)} طالبًا من الفترة الأولى إلى الثانية. الأكبر تراجعًا: {listing}."
            evidence = [f"عدد المتراجعين: {len(decline)} من {stats['total_students']}"]
            actions = ["مقابلة الطلاب المتراجعين خلال 48 ساعة ومراجعة أسباب التراجع مع المعلم."]
        else:
            answer = "لا يوجد تراجع مسجل من الفترة الأولى إلى الثانية في البيانات الحالية (أو درجات الفترة الثانية غير متاحة بعد)."
            evidence = [f"إجمالي الطلاب: {stats['total_students']}"]
            actions = ["إدخال درجات الفترة الثانية عند توفرها لإعادة فحص التراجع المبكر."]
    elif any(k in q for k in ("غياب", "غائب", "حضور", "absence", "absent")):
        listing = "، ".join(
            f"{a['student_id']} ({a['absences']})" for a in absence[:5]
            if a.get("absences") is not None
        )
        answer = (
            f"متوسط الغياب {stats.get('avg_absences')} يومًا. الأعلى غيابًا: {listing or 'لا بيانات غياب'}."
        )
        evidence = [f"متوسط الغياب: {stats.get('avg_absences')}"]
        actions = ["تواصل أسري أسبوعي مع الطلاب الأعلى غيابًا ومتابعة الحضور."]
    elif any(k in q for k in ("خطورة", "أخطر", "اخطر", "خطر", "risk")):
        listing = "، ".join(
            f"{t['student_id']} ({t['risk_percent']}%)" for t in top_risk[:5]
        )
        answer = (
            f"عدد الطلاب عاليي الخطورة {stats['high_risk_count']} من {stats['total_students']}. "
            f"الأعلى خطورة: {listing}."
        )
        evidence = [
            f"خطورة عالية: {stats['high_risk_count']} · متوسطة: {stats['medium_risk_count']} "
            f"· منخفضة: {stats['low_risk_count']}",
            f"متوسط نسبة الخطورة: {stats['avg_risk_percent']}%",
        ]
        actions = ["مراجعة خطط التدخل للطلاب عاليي الخطورة خلال 48 ساعة."]
    elif any(k in q for k in ("عدد", "كم", "إجمالي", "اجمالي", "count", "how many")):
        answer = (
            f"إجمالي الطلاب {stats['total_students']}: خطورة عالية {stats['high_risk_count']}، "
            f"متوسطة {stats['medium_risk_count']}، منخفضة {stats['low_risk_count']}، "
            f"ومتراجعون مبكرًا {stats['early_decline_count']}."
        )
        evidence = [f"متوسط نسبة الخطورة: {stats['avg_risk_percent']}%"]
        actions = ["متابعة أسبوعية لمؤشرات الخطورة والغياب والدرجات."]
    else:
        answer = (
            f"شمل التقييم {stats['total_students']} طالبًا بمتوسط خطورة {stats['avg_risk_percent']}%: "
            f"{stats['high_risk_count']} بخطورة عالية، {stats['medium_risk_count']} متوسطة، "
            f"{stats['low_risk_count']} منخفضة، و{stats['early_decline_count']} متراجعًا مبكرًا. "
            "اسأل عن التراجع أو أعلى خطورة أو الغياب أو العدد لتفاصيل أدق."
        )
        evidence = [
            f"متوسط درجة الفترة الأولى: {stats.get('avg_G1')}",
            f"متوسط الغياب: {stats.get('avg_absences')}",
        ]
        actions = ["مراجعة الطلاب عاليي الخطورة والمتراجعين أسبوعيًا."]
    return {
        "answer_ar": answer,
        "evidence": evidence,
        "recommended_actions": actions,
        "confidence": "متوسطة — إجابة قاعدية من إحصاءات مجمعة",
    }


def _ask_gemini(question: str, snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Structured Gemini answer grounded ONLY in the snapshot (IDs, no names).
    Reuses pdf_reports' Gemini caller (gemini-3.5-flash-lite + fallbacks)."""
    from backend.core.pdf_reports import _call_gemini

    prompt = (
        "أنت محلل بيانات تربوي في نظام سند لنجاح الطلاب والإنذار المبكر. أجب عن سؤال "
        "المستخدم بالعربية اعتمادًا فقط على البيانات المجمعة التالية (معرفات "
        "طلاب فقط دون أسماء)، وأعد JSON صالحًا فقط بالمفاتيح: answer_ar (نص)، "
        "evidence (قائمة نصوص)، recommended_actions (قائمة)، confidence (نص). "
        "قواعد: لا تخترع أرقامًا؛ الارتباط ليس سببية؛ لا تشخيص طبي أو نفسي؛ "
        "لا قرار نهائي عن أي طالب.\n"
        f"السؤال: {question}\n"
        + json.dumps(snapshot, ensure_ascii=False)
    )
    text = _call_gemini(prompt)
    if not text:
        return None
    try:
        cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
        data = json.loads(cleaned)
        if not isinstance(data, dict) or not str(data.get("answer_ar") or "").strip():
            return None
        return {
            "answer_ar": str(data["answer_ar"]),
            "evidence": [str(v) for v in data.get("evidence", []) if isinstance(v, (str, int, float))],
            "recommended_actions": [
                str(v) for v in data.get("recommended_actions", [])
                if isinstance(v, (str, int, float))
            ],
            "confidence": str(data.get("confidence") or "متوسطة"),
        }
    except Exception:
        return None


@router.post("/reports/ask", tags=["Reports & AI"])
def reports_ask(
    req: AskRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Ask about the cohort. Staff only (aggregate + decline IDs);
    teachers are scoped to their class."""
    _require_roles(principal, ("admin", "counselor", "teacher"))
    _require_teacher_class(principal)
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    class_name = req.class_name
    if principal.role == "teacher":
        class_name = principal.class_name
    if class_name:
        records = [r for r in records if record_class_name(r) == class_name.strip()]
    snapshot = _cohort_snapshot(records, req.horizon)
    structured = _ask_gemini(req.question, snapshot)
    ai_used = structured is not None
    if structured is None:
        structured = _ask_fallback(req.question, snapshot)
    return {
        "question": req.question,
        **structured,
        "ai_used": ai_used,
        "stats": snapshot["stats"],
        "early_decline": snapshot["early_decline"],
        "top_risk": snapshot["top_risk"],
    }


# --------------------------------------------------------------------------
# Interventions + subject grades (webhook-backed)
# --------------------------------------------------------------------------

def _webhook_payload(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in ("ok", "token")}


def _webhook_list(data: dict[str, Any], *keys: str) -> list[Any]:
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            return value
    return []


def _scope_student_list(
    principal: Principal, sid: str, transport: AppsScriptTransport
) -> tuple[str, set[str] | None]:
    """Scope for interventions/subject-grades list endpoints.

    Returns (student_id to fetch, allowed student_ids or None for all).
    Parent without a student_id claim gets an empty allowed set (fail
    closed — previously sid="" fetched every student's rows). Teacher
    without a class claim likewise; teacher with a class is filtered to
    that class, and an explicit other-class sid is 403.
    """
    if principal.unrestricted:
        return sid, None
    if principal.role == "parent":
        if sid and sid != principal.student_id:
            raise _forbidden("يمكنك عرض بيانات طالبك فقط.")
        if not principal.student_id:
            return "", set()
        return principal.student_id, {principal.student_id}
    if principal.role == "teacher":
        if not principal.class_name:
            if sid:
                raise _forbidden("حساب المعلم غير مرتبط بفصل؛ تواصل مع إدارة المدرسة.")
            return "", set()
        class_map = _class_by_student_id(transport)
        if sid:
            if class_map.get(sid) != principal.class_name:
                raise _forbidden("هذا الطالب خارج فصلك المسجل.")
            return sid, {sid}
        own = {k for k, v in class_map.items() if v == principal.class_name}
        return "", own
    raise _forbidden()


@router.post("/interventions", tags=["Interventions"])
def create_intervention(
    req: InterventionCreateRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    _require_roles(principal, ("admin", "counselor", "teacher"))
    transport = _require_transport()
    _require_teacher_owns_student(principal, transport, req.student_id)
    payload = {
        "student_id": req.student_id,
        "action": req.action,
        "result": req.result,
        "notes": req.notes,
        "created_by": principal.email,
        "created_by_role": principal.role,
    }
    try:
        data = transport.add_intervention(payload)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    return {"student_id": req.student_id, **_webhook_payload(data)}


@router.get("/interventions", tags=["Interventions"])
def list_interventions(
    student_id: str | None = Query(None),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    sid = (student_id or "").strip()
    transport = _require_transport()
    fetch_sid, allowed = _scope_student_list(principal, sid, transport)
    if allowed is not None and not allowed:
        return {"student_id": fetch_sid or None, "interventions": [], "count": 0}
    try:
        data = transport.list_interventions(fetch_sid)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    items = _webhook_list(data, "interventions", "items", "records")
    # Notification read receipts are system events, not interventions.
    items = [i for i in items if not is_notification_event(i)]
    if allowed is not None:
        items = [
            i for i in items
            if isinstance(i, dict)
            and str(i.get("student_id") or "").strip() in allowed
        ]
    elif fetch_sid:
        items = [
            i for i in items
            if not isinstance(i, dict)
            or str(i.get("student_id") or fetch_sid).strip() == fetch_sid
        ]
    return {"student_id": fetch_sid or None, "interventions": items,
            "count": len(items)}


# --------------------------------------------------------------------------
# Tasks (لوحة المهام / Kanban) — CRUD persisted via the interventions
# pattern (backend/core/tasks.py): each change appends one intervention
# row carrying a JSON snapshot; reads fold the event log. RBAC:
# admin/counselor all; teacher own class or assigned to them; parent
# read-only for their own child. Every write is audit-logged.
# --------------------------------------------------------------------------

def _task_validation_error(detail: str, message_ar: str) -> APIError:
    return APIError(422, detail, "INVALID_TASK", message_ar)


def _validate_task_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize + validate a merged task dict; 422 (Arabic) on bad input."""
    task = dict(data)
    task["title"] = str(task.get("title") or "").strip()
    if not task["title"]:
        raise _task_validation_error(
            "Task title is required.", "عنوان المهمة مطلوب؛ اكتب عنوانًا واضحًا.")
    status = normalize_status(task.get("status") or "new")
    if not status:
        raise _task_validation_error(
            f"Invalid task status: {task.get('status')!r}.",
            "حالة المهمة غير صالحة؛ المسموح: جديدة، قيد التنفيذ، بانتظار، منجزة.")
    task["status"] = status
    priority = normalize_priority(task.get("priority") or "medium")
    if not priority:
        raise _task_validation_error(
            f"Invalid task priority: {task.get('priority')!r}.",
            "أولوية المهمة غير صالحة؛ المسموح: منخفضة، متوسطة، عالية، عاجلة.")
    task["priority"] = priority
    try:
        task["due_date"] = normalize_due_date(task.get("due_date"))
    except ValueError:
        raise _task_validation_error(
            f"Invalid due_date: {task.get('due_date')!r}.",
            "تاريخ الاستحقاق غير صالح؛ المطلوب تاريخ مثل 2027-01-15.")
    student_id = str(task.get("student_id") or "").strip()
    if student_id and not _ADMIN_STUDENT_ID_RE.fullmatch(student_id):
        raise _task_validation_error(
            f"Invalid student_id: {student_id!r}.",
            "معرّف الطالب غير صالح؛ استخدم المعرّف المجهول مثل STU-1001.")
    task["student_id"] = student_id
    assignee_email = normalize_email(task.get("assignee_email"))
    if assignee_email and (
        len(assignee_email) > 254 or not _ADMIN_EMAIL_RE.fullmatch(assignee_email)
    ):
        raise _task_validation_error(
            f"Invalid assignee_email: {assignee_email!r}.",
            "بريد المسؤول عن المهمة غير صالح.")
    task["assignee_email"] = assignee_email
    raw_role = str(task.get("assignee_role") or "").strip()
    assignee_role = normalize_assignee_role(raw_role)
    if raw_role and not assignee_role:
        raise _task_validation_error(
            f"Invalid assignee_role: {raw_role!r}.",
            "دور المسؤول عن المهمة غير صالح؛ المسموح: إدارة، مرشد، معلم، ولي أمر.")
    task["assignee_role"] = assignee_role
    task["description"] = str(task.get("description") or "").strip()[:1000]
    task["class_name"] = str(task.get("class_name") or "").strip()[:64]
    return task


def _fetch_intervention_rows(
    transport: AppsScriptTransport, student_id: str = ""
) -> list[dict[str, Any]]:
    try:
        data = transport.list_interventions(student_id)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    return [r for r in _webhook_list(data, "interventions", "items", "records")
            if isinstance(r, dict)]


def _append_task_event(transport: AppsScriptTransport,
                       task: dict[str, Any]) -> None:
    try:
        transport.add_intervention(encode_task_event(task))
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc


def _infer_task_class(transport: AppsScriptTransport,
                      task: dict[str, Any]) -> dict[str, Any]:
    """Admin/counselor: a known student's stored class wins over a
    supplied/empty class_name. Lookup failure never blocks the write."""
    if not task.get("student_id"):
        return task
    try:
        student_class = _class_by_student_id(transport).get(
            task["student_id"], "")
    except APIError:
        return task
    if student_class:
        task["class_name"] = student_class
    return task


def _check_teacher_task_write(
    principal: Principal,
    transport: AppsScriptTransport,
    task: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Teacher write gate (create/update/delete-result must stay visible).

    A newly linked student must be in the teacher's own class (verified
    against stored records, fail closed — self-assigning must not bypass
    the class scope). A pre-existing task assigned to the teacher about
    another class's student (created by admin/counselor) stays writable
    as long as the student link itself is not changed.
    """
    if principal.role != "teacher":
        return task
    student_id = str(task.get("student_id") or "").strip()
    student_changed = existing is None or \
        student_id != str(existing.get("student_id") or "").strip()
    if student_id and student_changed:
        # Resolve the student's class first: visibility is judged on the
        # resulting task, so an own-class task assigned to someone else
        # is still the teacher's to create.
        _require_teacher_class(principal)
        student_class = _class_by_student_id(transport).get(student_id, "")
        if student_class != principal.class_name:
            raise _forbidden("هذا الطالب خارج فصلك المسجل.")
        task["class_name"] = student_class
    if not can_view_task(principal, task):
        raise _forbidden(
            "يمكنك إدارة مهام فصلك أو المهام المسندة إليك فقط.")
    if existing is not None and not (student_id and student_changed) \
            and task.get("class_name") not in (
        existing.get("class_name"), principal.class_name
    ):
        raise _forbidden(
            "لا يمكن نقل المهمة إلى فصل آخر؛ تواصل مع الإدارة أو المرشد.")
    return task


def _find_task(tasks: list[dict[str, Any]], task_id: str) -> dict[str, Any]:
    wanted = task_id.strip()
    for task in tasks:
        if task["id"] == wanted:
            return task
    raise APIError(404, f"Task {wanted} not found.", "TASK_NOT_FOUND",
                   "المهمة المطلوبة غير موجودة.")


@router.post("/tasks", status_code=201, tags=["Tasks"])
def create_task(
    req: TaskCreateRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Create a task. Parent is read-only (403). Teacher: own class or
    assigned to themselves (default assignee is the creator)."""
    if principal.role == "parent":
        raise _forbidden("ولي الأمر يمكنه عرض مهام طالبه فقط دون إنشاء أو تعديل.")
    _require_roles(principal, ("admin", "counselor", "teacher"))
    data = _validate_task_data(req.model_dump())
    if not data["assignee_email"]:
        data["assignee_email"] = principal.email
        if not data["assignee_role"]:
            data["assignee_role"] = principal.role
    transport = _require_transport()
    if principal.role == "teacher":
        data = _check_teacher_task_write(principal, transport, data)
    else:
        data = _infer_task_class(transport, data)
    stamp = now_iso()
    task = clean_task({
        **data,
        "id": new_task_id(),
        "created_by": principal.email,
        "created_by_role": principal.role,
        "updated_by": principal.email,
        "updated_by_role": principal.role,
        "created_at": stamp,
        "updated_at": stamp,
        "completed_at": stamp if data["status"] == "done" else None,
        "version": 1,
        "deleted": False,
    })
    _append_task_event(transport, task)
    audit_log(
        principal=principal, action="إنشاء مهمة",
        target=task["id"],
        details=(
            f"العنوان: {task['title'][:100]} — الحالة: {STATUS_AR[task['status']]}"
            f" — الأولوية: {PRIORITY_AR[task['priority']]}"
            + (f" — الطالب: {task['student_id']}" if task["student_id"] else "")
            + (f" — الفصل: {task['class_name']}" if task["class_name"] else "")
            + (f" — المسؤول: {task['assignee_email']}"
               if task["assignee_email"] else "")
        ),
        transport=transport,
    )
    view = present_task(task)
    return {"task": view, **view}


@router.get("/tasks", tags=["Tasks"])
def list_tasks(
    status: str | None = Query(None),
    priority: str | None = Query(None),
    student_id: str | None = Query(None),
    assignee_email: str | None = Query(None),
    assignee_role: str | None = Query(None),
    class_name: str | None = Query(None),
    search: str | None = Query(None),
    q: str | None = Query(None),
    overdue: bool | None = Query(None),
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Kanban list, scoped per role. ``columns`` groups the returned page
    by status; ``counts_by_status`` covers the full filtered scope."""
    wanted_status = None
    if status:
        wanted_status = normalize_status(status)
        if not wanted_status:
            raise _task_validation_error(
                f"Invalid task status: {status!r}.",
                "حالة المهمة غير صالحة؛ المسموح: جديدة، قيد التنفيذ، بانتظار، منجزة.")
    wanted_priority = None
    if priority:
        wanted_priority = normalize_priority(priority)
        if not wanted_priority:
            raise _task_validation_error(
                f"Invalid task priority: {priority!r}.",
                "أولوية المهمة غير صالحة؛ المسموح: منخفضة، متوسطة، عالية، عاجلة.")
    wanted_role = None
    if assignee_role:
        wanted_role = normalize_assignee_role(assignee_role)
        if not wanted_role:
            raise _task_validation_error(
                f"Invalid assignee_role: {assignee_role!r}.",
                "دور المسؤول عن المهمة غير صالح؛ المسموح: إدارة، مرشد، معلم، ولي أمر.")
    sid = (student_id or "").strip()
    if principal.role == "parent" and sid and sid != principal.student_id:
        raise _forbidden("يمكنك عرض مهام طالبك فقط.")
    transport = _require_transport()
    tasks = [t for t in fold_task_events(_fetch_intervention_rows(transport))
             if can_view_task(principal, t)]
    needle = (search or q or "").strip().lower()

    def _matches(task: dict[str, Any], *, ignore_status: bool = False) -> bool:
        if wanted_status and not ignore_status \
                and task["status"] != wanted_status:
            return False
        if wanted_priority and task["priority"] != wanted_priority:
            return False
        if sid and task["student_id"] != sid:
            return False
        if assignee_email and task["assignee_email"] != \
                normalize_email(assignee_email):
            return False
        if wanted_role and task["assignee_role"] != wanted_role:
            return False
        if class_name and task["class_name"] != class_name.strip():
            return False
        if needle and needle not in (
            task["title"] + " " + task["description"] + " "
            + task["student_id"]
        ).lower():
            return False
        if overdue is not None and \
                present_task(task)["is_overdue"] is not overdue:
            return False
        return True

    base = [t for t in tasks if _matches(t, ignore_status=True)]
    counts_by_status = {
        s: sum(1 for t in base if t["status"] == s) for s in TASK_STATUSES
    }
    counts_by_priority = {
        p: sum(1 for t in base if t["priority"] == p) for p in TASK_PRIORITIES
    }
    filtered = [t for t in base if _matches(t)]
    filtered.sort(key=lambda t: t["updated_at"] or "", reverse=True)
    filtered.sort(key=lambda t: (
        t["due_date"] is None, t["due_date"] or "9999-12-31",
        PRIORITY_ORDER[t["priority"]],
    ))
    page = [present_task(t) for t in filtered[offset:offset + limit]]
    return {
        "tasks": page,
        "count": len(page),
        "total": len(filtered),
        "limit": limit,
        "offset": offset,
        "counts_by_status": counts_by_status,
        "counts_by_priority": counts_by_priority,
        "columns": {
            s: [t for t in page if t["status"] == s] for s in TASK_STATUSES
        },
    }


@router.get("/tasks/{task_id}", tags=["Tasks"])
def get_task(
    task_id: str, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    transport = _require_transport()
    task = _find_task(
        fold_task_events(_fetch_intervention_rows(transport)), task_id)
    if not can_view_task(principal, task):
        raise _forbidden("ليس لديك صلاحية لعرض هذه المهمة.")
    view = present_task(task)
    return {"task": view, **view}


@router.patch("/tasks/{task_id}", tags=["Tasks"])
@router.put("/tasks/{task_id}", tags=["Tasks"])
def update_task(
    task_id: str,
    req: TaskPatchRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Partial update (kanban drag = PATCH {status}). Parent read-only;
    teacher must keep the task in their class/assigned scope."""
    if principal.role == "parent":
        raise _forbidden("ولي الأمر يمكنه عرض مهام طالبه فقط دون إنشاء أو تعديل.")
    _require_roles(principal, ("admin", "counselor", "teacher"))
    transport = _require_transport()
    existing = _find_task(
        fold_task_events(_fetch_intervention_rows(transport)), task_id)
    if not can_write_task(principal, existing):
        raise _forbidden("ليس لديك صلاحية لتعديل هذه المهمة.")
    merged = dict(existing)
    for field in req.model_fields_set:
        merged[field] = getattr(req, field)
    merged = _validate_task_data(merged)
    if principal.role == "teacher":
        merged = _check_teacher_task_write(
            principal, transport, merged, existing=existing)
    elif merged["student_id"] != existing["student_id"] \
            or not merged["class_name"]:
        merged = _infer_task_class(transport, merged)
    stamp = now_iso()
    completed_at = existing.get("completed_at")
    if merged["status"] == "done" and existing["status"] != "done":
        completed_at = stamp
    elif merged["status"] != "done":
        completed_at = None
    task = clean_task({
        **merged,
        "id": existing["id"],
        "created_by": existing["created_by"],
        "created_by_role": existing["created_by_role"],
        "created_at": existing["created_at"],
        "updated_by": principal.email,
        "updated_by_role": principal.role,
        "updated_at": stamp,
        "completed_at": completed_at,
        "version": existing["version"] + 1,
        "deleted": False,
    })
    _append_task_event(transport, task)
    audit_log(
        principal=principal, action="تحديث مهمة",
        target=task["id"],
        details=(
            f"العنوان: {task['title'][:100]} — الحالة: "
            f"{STATUS_AR[existing['status']]} ← {STATUS_AR[task['status']]}"
            f" — الأولوية: {PRIORITY_AR[task['priority']]}"
            + (f" — الطالب: {task['student_id']}" if task["student_id"] else "")
        ),
        transport=transport,
    )
    view = present_task(task)
    return {"task": view, **view}


@router.delete("/tasks/{task_id}", tags=["Tasks"])
def delete_task(
    task_id: str, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Delete = append a tombstone snapshot (the event log, and with it
    the audit trail, is never rewritten). Parent read-only."""
    if principal.role == "parent":
        raise _forbidden("ولي الأمر يمكنه عرض مهام طالبه فقط دون إنشاء أو تعديل.")
    _require_roles(principal, ("admin", "counselor", "teacher"))
    transport = _require_transport()
    existing = _find_task(
        fold_task_events(_fetch_intervention_rows(transport)), task_id)
    if not can_write_task(principal, existing):
        raise _forbidden("ليس لديك صلاحية لحذف هذه المهمة.")
    stamp = now_iso()
    tombstone = clean_task({
        **existing,
        "updated_by": principal.email,
        "updated_by_role": principal.role,
        "updated_at": stamp,
        "version": existing["version"] + 1,
        "deleted": True,
    })
    _append_task_event(transport, tombstone)
    audit_log(
        principal=principal, action="حذف مهمة",
        target=existing["id"],
        details=f"العنوان: {existing['title'][:100]}",
        transport=transport,
    )
    return {"deleted": True, "id": existing["id"],
            "task": present_task(existing)}


class SubjectGradeEntryRequest(SubjectGradeRequest):
    """Subject grade + verification fields (التحقق من إدخال الدرجات).

    Kept beside the grade route instead of schemas.py so the verification
    contract lives with its endpoint. Rules live in
    backend/core/grade_validation.py and are enforced server-side even if
    a client skips the confirmation modal.
    """

    source_reference: str = Field(default="", max_length=300)
    grade_raw: float | None = None
    subject_max: float | None = None
    confirmed: bool = False
    confirm_duplicate: bool = False
    confirm_reason: str = Field(default="", max_length=500)


@router.post("/subject-grades", tags=["Subject Grades"])
def upsert_subject_grade(
    req: SubjectGradeEntryRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    _require_roles(principal, ("admin", "counselor", "teacher"))
    transport = _require_transport()
    _require_teacher_owns_student(principal, transport, req.student_id)
    # Duplicate + sudden-jump checks need the stored rows for this term and
    # the previous one. Fail closed: never save a grade we could not verify.
    try:
        current = transport.get_subject_grades(req.student_id, req.month)
        prev_month = previous_month(req.month)
        previous = (
            transport.get_subject_grades(req.student_id, prev_month)
            if prev_month else {}
        )
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    existing_rows = _webhook_list(current, "grades", "subject_grades", "items", "records")
    previous_rows = _webhook_list(previous, "grades", "subject_grades", "items", "records")
    check = validate_grade_entry(
        req.model_dump(), existing_rows=existing_rows, previous_rows=previous_rows
    )
    if not check["ok"]:
        codes = [e["code"] for e in check["errors"]]
        audit_log(
            principal=principal, action="رفض إدخال درجة مادة (تحقق)",
            target=f"{req.student_id} / {check['subject']} / {req.month}",
            details=f"الدرجة: {req.grade_percent:g}% — أسباب الرفض: {', '.join(codes)}",
        )
        conflict = any(
            c.startswith(("DUPLICATE", "SUDDEN_JUMP")) for c in codes
        )
        raise APIError(
            status_code=409 if conflict else 422,
            detail="Grade entry verification failed: " + ", ".join(codes),
            error_code=codes[0],
            message_ar=" ".join(e["message_ar"] for e in check["errors"]),
        )
    payload = {
        "student_id": req.student_id,
        "month": req.month,
        "subject": check["subject"],
        "grade_percent": req.grade_percent,
        "teacher_notes": req.teacher_notes,
        "source_reference": check["source_reference"],
        "grade_raw": req.grade_raw,
        "subject_max": req.subject_max,
        "confirm_reason": check["confirm_reason"],
        "verification_flags": ",".join(check["flags"]),
        "entered_by": principal.email,
        "entered_by_role": principal.role,
    }
    try:
        data = transport.upsert_subject_grade(payload)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    audit_log(
        principal=principal,
        action=("تصحيح درجة مادة مسجلة" if check["duplicate"]
                else "إدخال درجة مادة"),
        target=f"{req.student_id} / {check['subject']} / {req.month}",
        details=(
            f"الدرجة: {req.grade_percent:g}% — المصدر: {check['source_reference']}"
            + (f" — تنبيهات مؤكدة: {', '.join(check['flags'])}" if check["flags"] else "")
            + (f" — سبب التأكيد: {check['confirm_reason']}" if check["confirm_reason"] else "")
        ),
    )
    return {
        **payload,
        **_webhook_payload(data),
        "verification": {
            "flags": check["flags"],
            "duplicate": check["duplicate"],
            "jump": check["jump"],
        },
    }


@router.post("/entry/extract-result", tags=["Grade Entry"])
async def extract_result(
    file: UploadFile = File(...),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Extract structured grade fields from a result-sheet PDF/image.

    Staff only (admin/counselor/teacher). The file (PDF/image, max 10 MB)
    is read in memory, sent server-side to Gemini (GEMINI_API_KEY), and
    never stored — no disk, Sheets, Drive, or audit-log copy. Student
    names are stripped from the output; nothing is saved here, the entry
    form pre-fills from the returned fields and a human confirms before
    the normal verified grade-entry save.
    """
    _require_staff(principal)
    mime_type = (file.content_type or "").split(";")[0].strip().lower()
    if mime_type not in ALLOWED_MIME_TYPES:
        raise APIError(
            415, "Unsupported file type for result extraction.",
            "UNSUPPORTED_FILE_TYPE",
            "نوع الملف غير مدعوم؛ ارفع كشف النتيجة PDF أو صورة (JPG/PNG/WebP).",
        )
    file_bytes = await file.read(MAX_EXTRACT_BYTES + 1)
    if len(file_bytes) > MAX_EXTRACT_BYTES:
        raise APIError(
            413, "Uploaded file exceeds the 10 MB limit.",
            "PAYLOAD_TOO_LARGE",
            "حجم الملف أكبر من الحد المسموح (10 ميجابايت).",
        )
    if not file_bytes:
        raise APIError(
            422, "Uploaded file is empty.", "EMPTY_FILE",
            "الملف المرفوع فارغ؛ ارفع كشف نتيجة صالحًا.",
        )
    if not mime_matches_content(mime_type, file_bytes):
        raise APIError(
            415, "File content does not match its declared type.",
            "UNSUPPORTED_FILE_TYPE",
            "محتوى الملف لا يطابق نوعه المعلن؛ ارفع PDF أو صورة أصلية.",
        )
    try:
        extracted = extract_result_document(file_bytes, mime_type)
    except ExtractionError as exc:
        raise APIError(
            exc.status_code, exc.error_code, exc.error_code, exc.message_ar
        ) from exc
    # Belt-and-braces: re-sanitize so no name-like key can reach the caller
    # even if the extractor changes.
    return sanitize_extraction(extracted)


@router.get("/subject-grades", tags=["Subject Grades"])
def get_subject_grades(
    student_id: str | None = Query(None),
    month: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    sid = (student_id or "").strip()
    transport = _require_transport()
    fetch_sid, allowed = _scope_student_list(principal, sid, transport)
    if allowed is not None and not allowed:
        return {"student_id": fetch_sid or None, "month": month,
                "grades": [], "count": 0}
    try:
        data = transport.get_subject_grades(fetch_sid, month or "")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    grades = _webhook_list(data, "grades", "subject_grades", "items", "records")
    if allowed is not None:
        grades = [
            g for g in grades
            if isinstance(g, dict)
            and str(g.get("student_id") or "").strip() in allowed
        ]
    elif fetch_sid:
        grades = [
            g for g in grades
            if not isinstance(g, dict)
            or str(g.get("student_id") or fetch_sid).strip() == fetch_sid
        ]
    if month:
        grades = [
            g for g in grades
            if not isinstance(g, dict) or str(g.get("month") or month).strip() == month
        ]
    return {"student_id": fetch_sid or None, "month": month, "grades": grades,
            "count": len(grades)}


# --------------------------------------------------------------------------
# Student archive (أرشيف الطالب): aggregated monthly reports + interventions
# + notes + subject grades + audit, in one RBAC-scoped view
# --------------------------------------------------------------------------

_ARCHIVE_STAFF_ROLES = ("admin", "counselor", "teacher")


def _archive_month(value: object) -> str:
    match = re.search(r"(\d{4})-(0[1-9]|1[0-2])", str(value or ""))
    return f"{match.group(1)}-{match.group(2)}" if match else str(value or "").strip()


def _archive_meta(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _archive_items(data: Any, *keys: str) -> list[dict[str, Any]]:
    """Webhook payload -> list of dict rows (tolerates a bare list too)."""
    rows: list[Any] = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        rows = _webhook_list(data, *keys)
    return [r for r in rows if isinstance(r, dict)]


def _archive_belongs(item: dict[str, Any], student_id: str) -> bool:
    """Defense in depth: drop rows explicitly attributed to another student
    (unattributed rows came from a student-scoped webhook fetch)."""
    owner = str(item.get("student_id") or "").strip()
    return not owner or owner == student_id


def _archive_section(raw: dict[str, Any], student_id: str) -> dict[str, Any]:
    section = dict(raw)
    meta = _archive_meta(raw.get("meta"))
    pdf_url = str(
        raw.get("pdf_url") or raw.get("pdf_report_url") or raw.get("تقرير_PDF")
        or meta.get("pdf_url") or meta.get("pdf_report_url") or ""
    ).strip()
    if pdf_url:
        meta.setdefault("pdf_url", pdf_url)
    try:
        risk_percent: float | None = float(raw.get("risk_percent"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        risk_percent = None
    risk_level = str(raw.get("risk_level") or "").strip()
    section.update(
        student_id=student_id,
        month=_archive_month(raw.get("month")),
        generated_at=str(raw.get("generated_at") or ""),
        risk_level=risk_level,
        risk_level_ar=risk_label_ar(risk_level) if risk_level else "",
        risk_percent=risk_percent,
        report_text=str(raw.get("report_text") or raw.get("text") or ""),
        meta=meta,
        pdf_url=pdf_url,
    )
    return section


def _archive_error(exc: Exception) -> str:
    if isinstance(exc, GoogleSheetsError):
        return exc.message_ar or exc.message
    return "تعذّر تحميل هذا الجزء من الأرشيف حاليًا."


@router.get("/students/{student_id}/archive", tags=["Student Archive"])
def get_student_archive(
    student_id: str, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """أرشيف الطالب: monthly report sections, interventions, notes (action
    contains «ملاحظة»), subject grades for all months, risk history and —
    staff only — audit entries mentioning this student. Parent: own child
    only; teacher: own class only (403 otherwise, fail closed, checked
    before any source is read). A failing source degrades to an ``errors``
    entry instead of failing the whole archive."""
    sid = student_id.strip()
    transport = _require_transport()
    _scope_student_list(principal, sid, transport)  # RBAC gate (403)
    errors: dict[str, str] = {}

    sections: list[dict[str, Any]] = []
    try:
        by_month: dict[str, dict[str, Any]] = {}
        unkeyed: list[dict[str, Any]] = []
        for raw in _archive_items(
            transport.get_report_sections(sid), "sections", "items", "records"
        ):
            if not _archive_belongs(raw, sid):
                continue
            section = _archive_section(raw, sid)
            if section["month"]:
                by_month[section["month"]] = section  # latest wins per month
            else:
                unkeyed.append(section)
        sections = [by_month[m] for m in sorted(by_month)] + unkeyed
    except Exception as exc:  # partial failure: keep the rest of the archive
        errors["report_sections"] = _archive_error(exc)

    interventions: list[dict[str, Any]] = []
    try:
        interventions = [
            i for i in _archive_items(
                transport.list_interventions(sid),
                "interventions", "items", "records",
            )
            if _archive_belongs(i, sid)
        ]
    except Exception as exc:
        errors["interventions"] = _archive_error(exc)

    grades: list[dict[str, Any]] = []
    try:
        grades = [
            g for g in _archive_items(
                transport.get_subject_grades(sid, ""),
                "grades", "subject_grades", "items", "records", "rows",
            )
            if _archive_belongs(g, sid)
        ]
        grades.sort(key=lambda g: (_archive_month(g.get("month")),
                                   str(g.get("subject") or "")))
    except Exception as exc:
        errors["subject_grades"] = _archive_error(exc)

    # Audit rows carry staff emails: staff roles only; a parent archive
    # never even reads them.
    audit_entries: list[dict[str, Any]] = []
    if principal.auth_method == "none" or principal.role in _ARCHIVE_STAFF_ROLES:
        try:
            for entry in _archive_items(
                transport.get_audit(1000), "entries", "items", "records"
            ):
                normalized = {
                    "time": str(entry.get("time") or entry.get("الوقت") or ""),
                    "actor": str(entry.get("actor") or entry.get("البريد") or ""),
                    "role": str(entry.get("role") or entry.get("الدور") or ""),
                    "action": str(entry.get("action") or entry.get("الإجراء") or ""),
                    "target": str(entry.get("target") or entry.get("الهدف") or ""),
                    "details": str(
                        entry.get("details") or entry.get("التفاصيل") or ""
                    ),
                }
                if sid in normalized["target"] or sid in normalized["details"]:
                    audit_entries.append(normalized)
        except Exception as exc:
            errors["audit"] = _archive_error(exc)

    notes = [
        i for i in interventions if "ملاحظة" in str(i.get("action") or "")
    ]
    risk_history = [
        {
            "month": s["month"],
            "risk_level": s["risk_level"],
            "risk_level_ar": s["risk_level_ar"],
            "risk_percent": s["risk_percent"],
            "generated_at": s["generated_at"],
        }
        for s in sections if s["month"]
    ]
    return {
        "student_id": sid,
        "report_sections": sections,
        "interventions": interventions,
        "notes": notes,
        "subject_grades": grades,
        "audit_entries": audit_entries,
        "audit": audit_entries,
        "risk_history": risk_history,
        "counts": {
            "report_sections": len(sections),
            "interventions": len(interventions),
            "notes": len(notes),
            "subject_grades": len(grades),
            "audit_entries": len(audit_entries),
            "months": len(risk_history),
        },
        "errors": errors,
    }


# --------------------------------------------------------------------------
# Reports library (مكتبة التقارير): every monthly report section joined
# with its student record, RBAC-scoped like the other list endpoints
# --------------------------------------------------------------------------

_REPORTS_DRIVE_FOLDER_URL = (
    "https://drive.google.com/drive/folders/"
    "1R-9w3_QyLf9kbcHeP-tNY9dwNQdlPhFR"
)


@router.get("/reports/library", tags=["Reports & AI"])
def reports_library(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """مكتبة التقارير الشهرية: one item per student+month (latest section
    wins), joined with the student record for name/class/PDF link.

    Scope: admin/counselor all; teacher own class only (no class claim =
    empty, fail closed); parent own child only (no student claim = empty).
    Unauthenticated callers get 401 from require_auth. Summary counts are
    computed from the scoped, deduped items only (no cohort leak).
    """
    transport = _require_transport()
    try:
        records = transport.read_records("", "الطلاب")
        sections = transport.get_all_report_sections()
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc

    students: dict[str, dict[str, Any]] = {}
    for record in records or []:
        if not isinstance(record, dict):
            continue
        sid = str(record.get("student_id") or "").strip()
        if sid:
            students[sid] = record

    def _in_scope(student_id: str, class_name: str) -> bool:
        if principal.unrestricted:
            return True
        if principal.role == "teacher":
            return bool(principal.class_name) and \
                class_name == principal.class_name
        if principal.role == "parent":
            return bool(principal.student_id) and \
                student_id == principal.student_id
        return False  # unknown role: fail closed

    latest: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for raw in _archive_items(sections, "sections", "items", "records"):
        sid = str(raw.get("student_id") or "").strip()
        month = _archive_month(raw.get("month"))
        if not sid or not month:
            continue
        student = students.get(sid, {})
        # The joined record's class governs scope; the section's own
        # class_name is only a fallback for a student missing from الطلاب.
        class_name = record_class_name(student) or \
            record_class_name(raw)
        if not _in_scope(sid, class_name):
            continue
        meta = _archive_meta(raw.get("meta"))
        pdf_url = str(
            raw.get("pdf_url") or raw.get("pdf_report_url")
            or raw.get("تقرير_PDF") or meta.get("pdf_url")
            or meta.get("pdf_report_url")
            or student.get("تقرير_PDF") or student.get("pdf_report_url")
            or student.get("pdf_url") or ""
        ).strip()
        try:
            risk_percent: float | None = float(raw.get("risk_percent"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            risk_percent = None
        risk_level = normalize_risk_level(raw.get("risk_level")) \
            if str(raw.get("risk_level") or "").strip() else ""
        item = {
            "student_id": sid,
            "student_name": str(
                student.get("الاسم") or student.get("name")
                or student.get("student_name") or raw.get("student_name")
                or raw.get("الاسم") or raw.get("name") or ""
            ).strip(),
            "class_name": class_name,
            "month": month,
            "risk_level": risk_level,
            "risk_level_ar": risk_label_ar(risk_level) if risk_level else "",
            "risk_percent": risk_percent,
            "plan_status": normalize_plan_status(
                raw.get("plan_status") or raw.get("حالة_الخطة")
                or meta.get("plan_status") or ""
            ),
            "pdf_url": pdf_url,
            "pdf_name": f"تقرير-{sid}-{month}.pdf",
            "drive_folder_url": _REPORTS_DRIVE_FOLDER_URL,
        }
        generated_at = str(raw.get("generated_at") or "")
        key = (sid, month)
        # Latest per student+month; ties (incl. no timestamp) keep the
        # later row, matching the archive's latest-wins dedupe.
        if key not in latest or generated_at >= latest[key][0]:
            latest[key] = (generated_at, item)

    items = [item for _, item in latest.values()]
    items.sort(key=lambda i: (i["class_name"], i["student_name"],
                              i["student_id"]))
    items.sort(key=lambda i: i["month"], reverse=True)  # newest month first
    summary = {
        "total": len(items),
        "with_pdf": sum(1 for i in items if i["pdf_url"]),
        "months": len({i["month"] for i in items}),
        "classes": len({i["class_name"] for i in items if i["class_name"]}),
        "students": len({i["student_id"] for i in items}),
    }
    return {
        "items": items,
        "summary": summary,
        "drive_folder_url": _REPORTS_DRIVE_FOLDER_URL,
    }


class StudentNoteCreateRequest(BaseModel):
    """Staff note on one student (stored as an intervention, action ملاحظة)."""

    text: str = Field(min_length=1, max_length=2000)


@router.post("/students/{student_id}/notes", tags=["Student Archive"])
def create_student_note(
    student_id: str,
    req: StudentNoteCreateRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Add a staff note (admin/counselor/teacher; teacher: own class only).
    Stored via add_intervention with action «ملاحظة» so it appears in the
    archive's notes; audit-logged by length only, never the note text."""
    _require_roles(principal, _ARCHIVE_STAFF_ROLES)
    sid = student_id.strip()
    text = req.text.strip()
    if not text:
        raise APIError(
            status_code=422,
            detail="Note text must not be empty.",
            error_code="EMPTY_NOTE",
            message_ar="نص الملاحظة فارغ؛ اكتب الملاحظة أولًا.",
        )
    transport = _require_transport()
    _require_teacher_owns_student(principal, transport, sid)
    payload = {
        "student_id": sid,
        "action": "ملاحظة",
        "result": "",
        "notes": text,
        "created_by": principal.email,
        "created_by_role": principal.role,
    }
    try:
        data = transport.add_intervention(payload)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    audit_log(
        principal=principal, action="إضافة ملاحظة على طالب",
        target=sid, details=f"طول الملاحظة: {len(text)} حرف",
        transport=transport,
    )
    return {
        **_webhook_payload(data),
        "student_id": sid,
        "note": {**payload, "text": text},
    }


# --------------------------------------------------------------------------
# Academic-quality upgrades: evaluation / explain / fairness / impact /
# research export / audit log (computation in core/academic_analytics.py)
# --------------------------------------------------------------------------

@router.get("/model/evaluation", tags=["Academic Quality"])
def get_model_evaluation(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """LR vs RF per horizon on the UCI reference data (stratified split,
    seed 42, cached), extended with 5-fold CV + bootstrap CIs, baselines
    and a threshold sweep. Staff only; parent/unknown roles forbidden."""
    _require_staff(principal)
    return model_evaluation()


@router.post("/predict/explain", tags=["Academic Quality"])
def predict_explain(
    req: ExplainRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Top-8 signed drivers for one student from the serving model.
    Parent/unknown roles may only explain their own student_id (a payload
    without student_id is a hypothetical record, as in /predict/single)."""
    _check_payload_student(principal, req.student)
    try:
        return explain_student(req.student, horizon=req.horizon)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_STUDENT_PAYLOAD",
            message_ar="بيانات الطالب غير صالحة؛ راجع الحقول والقيم المسموحة.",
        ) from exc


@router.post("/model/fairness", tags=["Academic Quality"])
def post_model_fairness(
    req: FairnessRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """High-risk rate per demographic category (sex/address/famsize/
    Pstatus/guardian). Empty students = UCI reference cohort. Staff only;
    aggregates only, no student identifiers in the response."""
    _require_staff(principal)
    try:
        return fairness_audit(req.students or None)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_STUDENT_PAYLOAD",
            message_ar="بيانات الطلاب غير صالحة؛ راجع الحقول والقيم المسموحة.",
        ) from exc


@router.post("/reports/intervention-impact", tags=["Academic Quality"])
def post_intervention_impact(
    req: InterventionImpactRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Risk movement between two monthly report snapshots. Parent/unknown
    roles are forbidden; teachers are filtered to their class via the
    student->class lookup (fail closed). Omit both months to discover
    available_months."""
    _require_staff(principal)
    _require_teacher_class(principal)
    month_a = _validate_month(req.month_a) if req.month_a else None
    month_b = _validate_month(req.month_b) if req.month_b else None
    transport = _require_transport()
    try:
        sections = transport.get_all_report_sections()
    except GoogleSheetsError as exc:
        if "unknown" in exc.message.lower() or "غير معروف" in exc.message:
            # Webhook still on the previous Code.gs version: honest empty
            # state instead of a hard failure (deploy note: paste the new
            # Code.gs + rerun setupWorkbook()).
            result = intervention_impact([], month_a, month_b)
            result["note_ar"] = (
                "أقسام التقارير الشهرية غير متاحة بعد من جدول البيانات؛ "
                "حدّث Code.gs وأعد تشغيل setupWorkbook() ثم أعد المحاولة. "
                "يُبنى هذا المؤشر مع تراكم قسم تقرير لكل طالب كل شهر."
            )
            return result
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    if principal.role == "teacher":
        # Sections carry no class field, so scope via the student->class
        # lookup; unknown/no-class students are out of scope (fail closed).
        class_map = _class_by_student_id(transport)
        own = {k for k, v in class_map.items() if v == principal.class_name}
        sections = [
            s for s in sections
            if str(s.get("student_id") or "").strip() in own
            or record_class_name(s) == principal.class_name
        ]
    return intervention_impact(sections, month_a, month_b)


@router.post("/export/research", tags=["Academic Quality"])
def post_research_export(
    req: ResearchExportRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Anonymized research CSV + data dictionary. Admin only. Whitelist
    columns only — no names/photos/emails/contacts/class ever leave here;
    student_id is SHA-256 pseudonymized (بحث-…) unless disabled. Empty
    students = current sheet cohort via get_students. Audit-logged."""
    _require_admin(principal)
    students = req.students or []
    transport = AppsScriptTransport.from_settings()
    if not students:
        transport = _require_transport()
        try:
            students = transport.read_records("", "الطلاب")
        except GoogleSheetsError as exc:
            raise APIError(
                exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar
            ) from exc
    result = research_export(students, pseudonymize=req.pseudonymize)
    audit_log(
        principal=principal, action="تصدير بحثي مجهول",
        target=result["filename"],
        details=(
            f"صفوف {result['rows']}، أعمدة {result['column_count']}، "
            f"تعمية المعرّفات: {'نعم' if req.pseudonymize else 'لا'}"
        ),
        transport=transport,
    )
    return result


@router.get("/model/drift", tags=["Academic Quality"])
def get_model_drift(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """PSI drift of the current sheet cohort (get_students) vs the UCI
    reference. Staff only; teachers are scoped to their class. When the
    webhook/cohort is unavailable the response is an honest unavailable
    state (available=false + message_ar), never invented numbers."""
    _require_staff(principal)
    _require_teacher_class(principal)
    transport = AppsScriptTransport.from_settings()
    if transport is None:
        return model_drift(None)
    try:
        records = transport.read_records("", "الطلاب")
    except GoogleSheetsError:
        return model_drift(None)
    if principal.role == "teacher" and principal.class_name:
        records = [r for r in records if record_class_name(r) == principal.class_name]
    return model_drift(records)


def _export_cohort(
    principal: Principal, students: list[dict[str, Any]] | None
) -> tuple[list[dict[str, Any]] | None, Any]:
    """Cohort for publication/abstract: explicit students win, else the
    sheet cohort via get_students; unavailable webhook/cohort -> None
    (reference-only export, honestly labelled). Teachers: own class."""
    transport = AppsScriptTransport.from_settings()
    if students:
        records: list[dict[str, Any]] | None = list(students)
    elif transport is None:
        records = None
    else:
        try:
            records = transport.read_records("", "الطلاب") or None
        except GoogleSheetsError:
            records = None
    if records and principal.role == "teacher":
        # Fail closed: no class claim / no class on the record = excluded.
        records = [r for r in records if can_access_record(principal, r)]
    return records, transport


@router.get("/docs/user-manual.pdf", tags=["Docs"])
def get_user_manual_pdf(
    principal: Principal = Depends(require_auth),
) -> Response:
    """دليل مستخدم سند PDF (cover + contents + role/topic sections).
    Staff only; parent/unknown roles are forbidden. Audit-logged."""
    _require_staff(principal)
    pdf_bytes = render_user_manual_pdf()
    audit_log(
        principal=principal, action="تنزيل دليل المستخدم",
        target="دليل-مستخدم-سند.pdf",
        details=f"حجم الملف {len(pdf_bytes)} بايت",
        transport=AppsScriptTransport.from_settings(),
    )
    from urllib.parse import quote

    filename = "دليل-مستخدم-سند.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"sanad-user-manual.pdf\"; "
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


@router.post("/export/publication", tags=["Academic Quality"])
def post_publication_export(
    req: PublicationExportRequest | None = None,
    principal: Principal = Depends(require_auth),
) -> Response:
    """Arabic publication workbook (ملخص_الفوج، توزيع_الخطورة،
    مقاييس_النموذج، العدالة، تحليل_العتبة، ملاحظات_منهجية) as an .xlsx
    download (CSV-zip fallback). Staff only; parent forbidden. Cohort
    numbers only when a real cohort is supplied/fetched. Audit-logged."""
    _require_staff(principal)
    records, transport = _export_cohort(principal, req.students if req else None)
    file_bytes, filename, media_type = publication_export(records)
    audit_log(
        principal=principal, action="تصدير للنشر",
        target=filename,
        details=(
            f"سجلات فوج {len(records) if records else 0}، "
            f"حجم الملف {len(file_bytes)} بايت"
        ),
        transport=transport,
    )
    from urllib.parse import quote

    ascii_name = "sanad-publication-export" + (
        ".zip" if filename.endswith(".zip") else ".xlsx"
    )
    return Response(
        content=file_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{ascii_name}\"; "
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


@router.post("/export/abstract", tags=["Academic Quality"])
def post_research_abstract(
    req: AbstractRequest | None = None,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Template-based Arabic/English research abstract + keywords from
    real system numbers (cohort counts only when a real cohort is
    supplied/fetched). Staff only; parent forbidden. Audit-logged."""
    _require_staff(principal)
    records, transport = _export_cohort(principal, req.students if req else None)
    result = research_abstract(records, polish=bool(req and req.polish))
    audit_log(
        principal=principal, action="إنشاء ملخص بحثي",
        target="abstract",
        details=(
            f"سجلات فوج {len(records) if records else 0}، "
            f"تحسين ذكاء اصطناعي: {'نعم' if result['ai_polished'] else 'لا'}"
        ),
        transport=transport,
    )
    return result


@router.get("/audit", tags=["Academic Quality"])
def get_audit_log(
    limit: int = Query(200, ge=1, le=1000),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Latest audit entries (سجل_التدقيق), newest first. Admin only."""
    _require_admin(principal)
    transport = _require_transport()
    try:
        entries = transport.get_audit(limit)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    normalized = []
    for entry in entries[:limit]:
        if not isinstance(entry, dict):
            continue
        normalized.append(
            {
                "time": str(entry.get("time") or entry.get("الوقت") or ""),
                "actor": str(entry.get("actor") or entry.get("البريد") or ""),
                "role": str(entry.get("role") or entry.get("الدور") or ""),
                "action": str(entry.get("action") or entry.get("الإجراء") or ""),
                "target": str(entry.get("target") or entry.get("الهدف") or ""),
                "details": str(entry.get("details") or entry.get("التفاصيل") or ""),
            }
        )
    return {"entries": normalized, "count": len(normalized)}


@router.post("/audit/reset", tags=["Academic Quality"])
def reset_audit_log(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Reset سجل_التدقيق to empty. Admin only, owner-ordered.

    Backup counts first (entries visible before, capped at the 1000-row
    get_audit limit; the script returns the exact cleared row count),
    then clear, then verify empty. Deliberately writes NO audit entry
    afterwards, so the log stays at zero. No other tab/data is touched.
    """
    _require_admin(principal)
    transport = _require_transport()
    try:
        before = transport.get_audit(1000)
        result = transport.clear_audit()
        after = transport.get_audit(1000)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    cleared = result.get("cleared")
    return {
        "reset": True,
        "backup_counts": {
            "entries_before_visible": len(before),
            "entries_before_capped_at_1000": len(before) >= 1000,
        },
        "cleared": int(cleared) if isinstance(cleared, (int, float)) else None,
        "entries_after": len(after),
        "verified_empty": len(after) == 0,
        "message_ar": "تم تصفير سجل النشاط؛ لا توجد أي سجلات الآن.",
    }


# --------------------------------------------------------------------------
# Automation (الأتمتة): pipelines + human-approval queue.
#
# Moayad's directive: full AI automation instead of manual work, secure
# and organized, human confirms sensitive actions. Safe pipelines execute
# directly; sensitive outcomes (intervention suggestions, monthly
# reports/emails) only create approval items — nothing sensitive is ever
# auto-applied. Admin/counselor only (403 teacher/parent, 401 unauth via
# require_auth). Queue + run log are in-memory/ephemeral (disclosed in
# every response; see backend/core/automation.py); the durable record is
# the audit log — every run and every decide/apply outcome is audited.
# Schedules are definitions for an external cron; no in-process scheduler.
# --------------------------------------------------------------------------


class AutomationRunRequest(BaseModel):
    pipeline: str = Field(min_length=1, max_length=64)
    month: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    horizon: HorizonType = "early"
    # Cap on approval items created per risk scan (highest risk first).
    limit: int = Field(default=25, ge=1, le=50)


class AutomationDecideRequest(BaseModel):
    approve: bool
    note: str = Field(default="", max_length=500)


def _require_automation(principal: Principal) -> None:
    """Automation is admin/counselor only (teacher/parent -> 403)."""
    _require_roles(principal, ("admin", "counselor"))


def _automation_transport() -> AppsScriptTransport | None:
    return AppsScriptTransport.from_settings()


def _record_automation_run(
    principal: Principal,
    pipeline: str,
    *,
    status: str,
    summary_ar: str,
    details: dict[str, Any] | None = None,
    transport: AppsScriptTransport | None = None,
) -> dict[str, Any]:
    """Record the run in the in-memory log AND the durable audit log."""
    entry = automation_run_log.record({
        "pipeline": pipeline,
        "status": status,
        "actor": principal.email,
        "summary_ar": summary_ar,
        "details": details or {},
    })
    definition = get_pipeline(pipeline) or {}
    audit_log(
        principal=principal,
        action=f"تشغيل أتمتة: {definition.get('name_ar', pipeline)}",
        target=pipeline,
        details=summary_ar,
        transport=transport,
    )
    return entry


_AUTOMATION_FACTOR_FIELDS = (
    "absences", "failures", "studytime", "G1", "G2", "health", "famrel",
    "goout", "traveltime", "internet", "schoolsup", "famsup",
)


def _automation_score_cohort(
    transport: AppsScriptTransport | None, horizon: HorizonType
) -> tuple[list[dict[str, Any]], str]:
    """Score the sheet cohort via the existing engine paths; when no
    Sheets transport is configured, score the sample cohort and say so
    (``source='sample_cohort'``) instead of pretending it is live data.
    A configured-but-failing sheet raises — never a silent sample swap.
    Returns rows sorted by risk desc: student_id/risk_level/
    risk_percent/factors (IDs only, no names)."""
    if transport is not None:
        try:
            records = transport.read_records("", "الطلاب")
        except GoogleSheetsError as exc:
            raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                           exc.message_ar) from exc
        clean_records = [
            {k: v for k, v in r.items()
             if k not in ("sync_status", "updated_at", "تقرير_PDF",
                          "pdf_report_url", "الاسم", "الفصل", "صورة_الطالب",
                          "موافقة_الصورة", "name", "class_name")}
            for r in records[:500]
        ]
        if not clean_records:
            raise APIError(404, "No students found.", "NO_STUDENTS",
                           "لا يوجد طلاب في جدول البيانات.")
        try:
            norm_df = normalize_batch_payload(clean_records, horizon=horizon)
        except ValueError as exc:
            raise APIError(
                422, f"Invalid student records: {exc}",
                "INVALID_STUDENT_PAYLOAD",
                "بيانات الطلاب في جدول البيانات غير صالحة.",
            ) from exc
        source = "google_sheets"
    else:
        raw_df = load_default_data()
        norm_df = raw_df.drop(columns=["G3", "at_risk"], errors="ignore")
        if horizon == "early":
            norm_df = norm_df.drop(columns=["G2"], errors="ignore")
        source = "sample_cohort"
    model, active_info, _ = get_model_and_info(horizon)
    scored = score_dataframe(norm_df, model, active_info["features_used"])
    rows: list[dict[str, Any]] = []
    for _, row in scored.iterrows():
        factors: dict[str, Any] = {}
        for field in _AUTOMATION_FACTOR_FIELDS:
            if field not in scored.columns:
                continue
            value = row.get(field)
            if value is None or (not isinstance(value, str) and pd.isna(value)):
                continue
            factors[field] = (
                value if isinstance(value, str) else _safe_opt_float(value)
            )
        rows.append({
            "student_id": str(row["student_id"]),
            "risk_level": str(row["risk_level"]),
            "risk_percent": float(row["risk_percent"]),
            "factors": factors,
        })
    rows.sort(key=lambda r: r["risk_percent"], reverse=True)
    return rows, source


def _automation_risk_scan(
    principal: Principal,
    req: AutomationRunRequest,
    transport: AppsScriptTransport | None,
) -> tuple[dict[str, Any], str]:
    """Score cohort; create (deduped) approval items with intervention
    suggestions for High/Medium students. Never auto-applies."""
    rows, source = _automation_score_cohort(transport, req.horizon)
    counts = {
        level: sum(1 for r in rows if r["risk_level"] == level)
        for level in ("High", "Medium", "Low")
    }
    created_ids: list[str] = []
    deduped = 0
    candidates = [r for r in rows if r["risk_level"] in ("High", "Medium")]
    for row in candidates[: req.limit]:
        suggestions = suggest_interventions(row["risk_level"], row["factors"])
        if not suggestions:
            continue
        primary = suggestions[0]
        item, created = approvals_queue.add(
            kind="intervention_suggestion",
            pipeline=req.pipeline,
            title_ar=(
                f"مقترح تدخل للطالب {row['student_id']} — خطورة "
                f"{risk_label_ar(row['risk_level'])} ({row['risk_percent']:.0f}٪)"
            ),
            payload={
                "student_id": row["student_id"],
                "risk_level": row["risk_level"],
                "risk_level_ar": risk_label_ar(row["risk_level"]),
                "risk_percent": row["risk_percent"],
                "horizon": req.horizon,
                "source": source,
                "suggestions": suggestions,
                "primary_action_ar": primary["action_ar"],
                "priority": primary["priority"],
                "priority_ar": primary["priority_ar"],
                "due_days": primary["due_days"],
            },
            dedupe_key=f"intervention:{row['student_id']}:{row['risk_level']}",
            actor=principal.email,
            role=principal.role,
        )
        if created:
            created_ids.append(item["id"])
        else:
            deduped += 1
    source_ar = "جدول البيانات" if source == "google_sheets" else "بيانات العينة (لا توجد مزامنة مضبوطة)"
    summary_ar = (
        f"فُحص {len(rows)} طالبًا من {source_ar}: خطورة عالية {counts['High']}، "
        f"متوسطة {counts['Medium']}، منخفضة {counts['Low']}؛ أُنشئ "
        f"{len(created_ids)} طلب اعتماد تدخل"
        + (f"، و{deduped} موجود مسبقًا بانتظار الاعتماد" if deduped else "")
        + ". لم يُطبق أي تدخل تلقائيًا."
    )
    result = {
        "pipeline": req.pipeline,
        "status": "completed",
        "source": source,
        "horizon": req.horizon,
        "total_students": len(rows),
        "high_risk_count": counts["High"],
        "medium_risk_count": counts["Medium"],
        "low_risk_count": counts["Low"],
        "approvals_created": len(created_ids),
        "approvals_deduped": deduped,
        "approval_ids": created_ids,
        "auto_applied": False,
        "message_ar": summary_ar,
        "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
    }
    return result, summary_ar


def _execute_automation_pipeline(
    principal: Principal, req: AutomationRunRequest
) -> tuple[dict[str, Any], str, AppsScriptTransport | None]:
    """Dispatch one pipeline run. Returns (result, summary_ar, transport)."""
    transport = _automation_transport()
    pipeline = req.pipeline

    if pipeline == "ai_ingestion":
        # Status only: extraction needs a human-uploaded file and human
        # confirmation before the verified grade-entry save.
        gemini_present = bool(get_settings().GEMINI_API_KEY.strip())
        summary_ar = (
            "استيعاب النتائج بالذكاء الاصطناعي جاهز: ارفع كشف النتيجة إلى "
            "نقطة الاستخراج، وراجع الحقول المستخرجة وأكّدها قبل الحفظ."
            if gemini_present else
            "مفتاح Gemini غير مضبوط على الخادم؛ استيعاب النتائج بالذكاء "
            "الاصطناعي غير متاح حتى ضبطه."
        )
        return {
            "pipeline": pipeline,
            "status": "ready" if gemini_present else "not_configured",
            "gemini_key_present": gemini_present,
            "extract_endpoint": "/api/v1/entry/extract-result",
            "extract_method": "POST",
            "human_confirmation_required": True,
            "approvals_created": 0,
            "auto_applied": False,
            "message_ar": summary_ar,
        }, summary_ar, transport

    if pipeline == "access_sync":
        if transport is None:
            raise APIError(
                503, "Apps Script webhook is not configured on the server.",
                "SHEETS_WEBHOOK_NOT_CONFIGURED",
                "رابط مزامنة جداول البيانات غير مضبوط على الخادم.",
            )
        try:
            raw = transport.sync_contacts_access()
        except GoogleSheetsError as exc:
            raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                           exc.message_ar) from exc
        result = _webhook_payload(raw) if isinstance(raw, dict) else {"result": raw}
        summary_ar = (
            f"مزامنة صلاحيات جهات الاتصال: ممنوحة {result.get('granted', 0)}، "
            f"مسحوبة {result.get('revoked', 0)}، "
            f"متخطاة {len(result.get('skipped') or [])}."
        )
        return {
            "pipeline": pipeline, "status": "completed",
            "approvals_created": 0, "auto_applied": True,
            "result": result, "message_ar": summary_ar,
        }, summary_ar, transport

    if pipeline in ("risk_scan", "intervention_suggestions"):
        result, summary_ar = _automation_risk_scan(principal, req, transport)
        return result, summary_ar, transport

    if pipeline == "data_quality":
        if transport is not None:
            try:
                records = transport.read_records("", "الطلاب")
            except GoogleSheetsError as exc:
                raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                               exc.message_ar) from exc
            source = "google_sheets"
        else:
            sample = load_default_data().drop(
                columns=["G3", "at_risk"], errors="ignore")
            records = [
                {k: (None if pd.isna(v) else v) for k, v in row.items()}
                for row in sample.head(1000).to_dict(orient="records")
            ]
            source = "sample_cohort"
        report = data_quality_report(records[:1000])
        summary_ar = report["summary_ar"] + (
            "" if source == "google_sheets"
            else " (فحص على بيانات العينة لعدم ضبط مزامنة جداول البيانات.)"
        )
        return {
            "pipeline": pipeline, "status": "completed", "source": source,
            "approvals_created": 0, "auto_applied": False,
            "report": report, "message_ar": summary_ar,
        }, summary_ar, transport

    if pipeline == "demo_seed":
        _require_admin(principal)
        if transport is None:
            raise APIError(503, "Apps Script webhook is not configured.", "SHEETS_WEBHOOK_NOT_CONFIGURED", "رابط مزامنة جداول البيانات غير مضبوط على الخادم.")
        from scripts.seed_demo_data import apply_seed, build_demo_cohort, dry_run_report
        existing_students = transport.read_records("", "الطلاب")
        existing_contacts = transport.list_contacts()
        cohort = build_demo_cohort(36, month="2026-12")
        plan = dry_run_report(cohort, existing_students, existing_contacts)
        applied = apply_seed(transport, cohort, cleanup_contacts=True, existing_contacts=existing_contacts)
        summary_ar = "طُبّقت البيانات التجريبية الموسومة: 36 طالبًا و288 درجة و72 قسم تقرير."
        return {"pipeline": pipeline, "status": "completed", "approvals_created": 0, "auto_applied": True, "backup_counts": {"students_before": len(existing_students or []), "contacts_before": len(existing_contacts or [])}, "plan": plan, "result": applied, "message_ar": summary_ar}, summary_ar, transport

    if pipeline == "monthly_reports":
        # Sensitive: create the approval item ONLY. No PDFs, no emails
        # until a human approves (and even then see decide: the monthly
        # cycle is chunked, so approval marks it ready for manual trigger).
        month = _validate_month(req.month)
        item, created = approvals_queue.add(
            kind="monthly_reports",
            pipeline=pipeline,
            title_ar=f"التقارير الشهرية وإيميلات أولياء الأمور — {month}",
            payload={
                "month": month,
                "horizon": req.horizon,
                "sensitive": True,
                "sheets_transport_present": transport is not None,
            },
            dedupe_key=f"monthly_reports:{month}",
            actor=principal.email,
            role=principal.role,
        )
        summary_ar = (
            f"أُنشئ طلب اعتماد للتقارير الشهرية ({month}) بانتظار موافقة "
            "بشرية؛ لم تُنشأ تقارير ولم تُرسل إيميلات."
            if created else
            f"يوجد طلب اعتماد معلّق مسبقًا للتقارير الشهرية ({month})؛ "
            "لم يُنشأ طلب مكرر ولم يُرسل شيء."
        )
        return {
            "pipeline": pipeline, "status": "approval_requested",
            "month": month, "approvals_created": 1 if created else 0,
            "approvals_deduped": 0 if created else 1,
            "approval_ids": [item["id"]],
            "auto_applied": False, "message_ar": summary_ar,
            "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
        }, summary_ar, transport

    raise APIError(  # unreachable: validated by caller
        422, f"Unknown automation pipeline '{pipeline}'.",
        "UNKNOWN_PIPELINE", "خط أتمتة غير معروف.",
    )


@router.get("/automation/status", tags=["Automation"])
def automation_status(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Pipelines + schedules + configured state (booleans only, never key
    values), pending approvals count, and recent runs."""
    _require_automation(principal)
    return build_automation_status(
        gemini_key_present=bool(get_settings().GEMINI_API_KEY.strip()),
        sheets_transport_present=_automation_transport() is not None,
    )


@router.post("/automation/run", tags=["Automation"])
def automation_run(
    req: AutomationRunRequest, principal: Principal = Depends(require_auth)
) -> dict[str, Any]:
    """Run one pipeline. Safe pipelines execute; sensitive outcomes only
    create approval items. Every run (incl. failures) is run-logged and
    audit-logged."""
    _require_automation(principal)
    req = req.model_copy(update={"pipeline": req.pipeline.strip()})
    if req.pipeline not in PIPELINE_IDS:
        summary_ar = f"محاولة تشغيل خط أتمتة غير معروف: {req.pipeline}"
        _record_automation_run(
            principal, req.pipeline, status="failed", summary_ar=summary_ar)
        raise APIError(
            422,
            f"Unknown automation pipeline '{req.pipeline}'. "
            f"Valid: {', '.join(PIPELINE_IDS)}",
            "UNKNOWN_PIPELINE",
            "خط أتمتة غير معروف؛ اختر من قائمة خطوط الأتمتة المتاحة.",
        )
    try:
        result, summary_ar, transport = _execute_automation_pipeline(
            principal, req)
    except APIError as exc:
        _record_automation_run(
            principal, req.pipeline, status="failed",
            summary_ar=f"فشل تشغيل الأتمتة: {exc.message_ar}",
            details={"error_code": exc.error_code},
            transport=_automation_transport(),
        )
        raise
    entry = _record_automation_run(
        principal, req.pipeline, status=result.get("status", "completed"),
        summary_ar=summary_ar,
        details={
            "approvals_created": result.get("approvals_created", 0),
            "source": result.get("source", ""),
        },
        transport=transport,
    )
    return {**result, "run_id": entry["id"]}


@router.get("/automation/approvals", tags=["Automation"])
def automation_approvals(
    status: str | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Approval queue (newest first), optionally filtered by status."""
    _require_automation(principal)
    if status is not None and status not in APPROVAL_STATUSES:
        raise APIError(
            422, f"Unknown approval status '{status}'.",
            "UNKNOWN_APPROVAL_STATUS", "حالة اعتماد غير معروفة.",
        )
    items = approvals_queue.list(status=status, limit=limit)
    return {
        "approvals": items,
        "count": len(items),
        "pending_count": approvals_queue.pending_count(),
        "ephemeral": True,
        "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
    }


@router.post("/automation/approvals/{approval_id}/decide", tags=["Automation"])
def automation_decide(
    approval_id: str,
    req: AutomationDecideRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Human decision on one approval item.

    Approve intervention -> ``transport.add_intervention`` (same payload
    shape as POST /interventions). Approve monthly reports -> marked
    ``approved_pending_manual_trigger``: the monthly cycle is chunked
    (offset/limit<=50, emails on the first chunk), so one approval cannot
    safely complete the whole cohort in a single request; the operator
    triggers the chunks via POST /reports/monthly-run. Reject -> nothing
    is applied. Double-decide -> 409, unknown id -> 404. Every decision
    and apply outcome is audit-logged.
    """
    _require_automation(principal)
    try:
        item = approvals_queue.decide(
            approval_id, approve=req.approve,
            actor=principal.email, role=principal.role, note=req.note,
        )
    except ApprovalNotFound:
        raise APIError(
            404, f"Approval '{approval_id}' not found.",
            "APPROVAL_NOT_FOUND",
            "طلب الاعتماد غير موجود (قد يكون فُقد بإعادة تشغيل الخادم؛ "
            "القائمة مؤقتة في الذاكرة).",
        ) from None
    except ApprovalAlreadyDecided as exc:
        raise APIError(
            409, f"Approval already decided (status={exc}).",
            "APPROVAL_ALREADY_DECIDED",
            "تم البت في طلب الاعتماد هذا مسبقًا.",
        ) from None

    if not req.approve:
        return {
            "approval": item, "applied": False,
            "message_ar": "رُفض طلب الاعتماد؛ لم يُطبق أي إجراء.",
            "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
        }

    payload = item.get("payload") or {}
    transport = _automation_transport()
    if item["kind"] == "intervention_suggestion" and transport is not None:
        suggestions = payload.get("suggestions") or []
        action_ar = "؛ ".join(
            f"{s.get('action_ar', '')} (مهلة {s.get('due_days', '')} أيام)"
            for s in suggestions[:3] if isinstance(s, dict)
        ) or str(payload.get("primary_action_ar") or "")
        intervention = {
            "student_id": str(payload.get("student_id") or ""),
            "action": action_ar[:1000],
            "result": "",
            "notes": (
                f"مقترح أتمتة معتمد بشريًا (طلب {item['id']}) — خطورة "
                f"{payload.get('risk_level_ar', '')} "
                f"{float(payload.get('risk_percent') or 0):.0f}٪"
            )[:1000],
            "created_by": principal.email,
            "created_by_role": principal.role,
        }
        try:
            data = transport.add_intervention(intervention)
        except GoogleSheetsError as exc:
            item = approvals_queue.mark_apply_result(
                item["id"], status="apply_failed",
                result={"error": exc.message, "message_ar": exc.message_ar},
            )
            audit_log(
                principal=principal, action="فشل تطبيق اعتماد أتمتة",
                target=f"{item['pipeline']}/{item['id']}",
                details=f"تدخل للطالب {intervention['student_id']}: {exc.message_ar}",
                transport=transport,
            )
            return {
                "approval": item, "applied": False,
                "message_ar": f"اعتُمد الطلب لكن فشل التطبيق: {exc.message_ar}",
                "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
            }
        item = approvals_queue.mark_apply_result(
            item["id"], status="applied",
            result=_webhook_payload(data) if isinstance(data, dict) else {},
        )
        audit_log(
            principal=principal, action="تطبيق اعتماد أتمتة",
            target=f"{item['pipeline']}/{item['id']}",
            details=f"سُجل تدخل للطالب {intervention['student_id']}",
            transport=transport,
        )
        return {
            "approval": item, "applied": True,
            "message_ar": "اعتُمد المقترح وسُجل التدخل بنجاح.",
            "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
        }

    # Approved but not auto-applied: monthly cycle (chunked, sends email)
    # or intervention without a Sheets transport, or unknown kind.
    if item["kind"] == "monthly_reports":
        month = str(payload.get("month") or "")
        reason_ar = (
            "الدورة الشهرية تعمل على دفعات (حتى 50 طالبًا في الطلب، "
            "والإيميلات في الدفعة الأولى)، فلا يمكن إكمالها بأمان في طلب "
            "اعتماد واحد؛ شغّل الدفعات تباعًا عبر التشغيل الشهري."
        )
        next_step_ar = (
            f"POST /api/v1/reports/monthly-run للشهر {month} مع "
            "offset/limit حتى اكتمال جميع الطلاب."
        )
    elif transport is None:
        reason_ar = "رابط مزامنة جداول البيانات غير مضبوط على الخادم."
        next_step_ar = "اضبط مزامنة جداول البيانات ثم طبّق الإجراء يدويًا."
    else:
        reason_ar = "لا يوجد تطبيق تلقائي آمن لهذا النوع من الطلبات."
        next_step_ar = "طبّق الإجراء يدويًا من الواجهة."
    item = approvals_queue.mark_apply_result(
        item["id"], status="approved_pending_manual_trigger",
        result={"reason_ar": reason_ar, "next_step_ar": next_step_ar},
    )
    audit_log(
        principal=principal, action="اعتماد أتمتة بانتظار تشغيل يدوي",
        target=f"{item['pipeline']}/{item['id']}",
        details=reason_ar,
        transport=transport,
    )
    return {
        "approval": item, "applied": False,
        "message_ar": f"اعتُمد الطلب وبانتظار تشغيل يدوي: {reason_ar}",
        "next_step_ar": next_step_ar,
        "ephemeral_notice_ar": EPHEMERAL_NOTICE_AR,
    }



# --------------------------------------------------------------------------
# Notifications (الإشعارات) — derived from real stored events (audit /
# interventions / report sections / high-risk students / tasks due) with
# deterministic ids; read state persists per user as receipt rows in the
# interventions sheet (backend/core/notifications.py). Role-filtered,
# fail closed: admin/counselor all (audit events admin only), teacher own
# class + assigned tasks, parent own child only.
# --------------------------------------------------------------------------

def _collect_notifications(
    principal: Principal, transport: AppsScriptTransport | None
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Derived notifications with read flags + per-source Arabic errors.

    Graceful like the dashboard: each source degrades independently
    instead of failing the whole list.
    """
    from datetime import datetime, timezone

    errors: dict[str, str] = {}
    if transport is None:
        return [], {"sheets": "رابط مزامنة جداول البيانات غير مضبوط على الخادم."}
    students: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    audit_entries: list[dict[str, Any]] = []
    try:
        students = transport.read_records("", "الطلاب")
    except Exception as exc:
        errors["students"] = _dashboard_error_ar(exc)
    try:
        rows = _fetch_intervention_rows(transport)
    except Exception as exc:
        errors["interventions"] = _dashboard_error_ar(exc)
    try:
        reports = [s for s in transport.get_all_report_sections()
                   if isinstance(s, dict)]
    except Exception as exc:
        errors["report_sections"] = _dashboard_error_ar(exc)
    if principal.auth_method == "none" or principal.role == "admin":
        try:
            audit_entries = transport.get_audit(100)
        except Exception as exc:
            errors["audit"] = _dashboard_error_ar(exc)
    items = derive_notifications(
        principal, students=students, intervention_rows=rows,
        report_sections=reports, audit_entries=audit_entries,
        today=datetime.now(timezone.utc).date(),
    )
    read_ids = read_ids_for(rows, principal.email)
    for item in items:
        item["read"] = item["id"] in read_ids
    return items, errors


@router.get("/notifications", tags=["Notifications"])
def list_notifications(
    limit: int = Query(50, ge=1, le=200),
    unread_only: bool = Query(False),
    kind: str | None = Query(None),
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Role-filtered notifications, newest first, with unread count."""
    if kind is not None and kind not in NOTIFICATION_KIND_AR:
        raise APIError(
            422, f"Invalid notification kind: {kind!r}.",
            "INVALID_NOTIFICATION_KIND",
            "نوع الإشعار غير صالح؛ المسموح: خطورة عالية، تدخل، تقرير "
            "شهري، مهمة مستحقة، سجل التدقيق.")
    transport = AppsScriptTransport.from_settings()
    items, errors = _collect_notifications(principal, transport)
    unread_count = sum(1 for i in items if not i["read"])
    filtered = [i for i in items if kind is None or i["kind"] == kind]
    if unread_only:
        filtered = [i for i in filtered if not i["read"]]
    page = filtered[:limit]
    return {
        "notifications": page,
        "count": len(page),
        "total": len(filtered),
        "unread_count": unread_count,
        "errors": errors,
        "persistence_notice_ar": NOTIFICATIONS_NOTICE_AR,
    }


def _append_read_receipt(
    transport: AppsScriptTransport, principal: Principal,
    notification_ids: list[str],
) -> None:
    try:
        transport.add_intervention(
            encode_read_event(principal.email, notification_ids, now_iso()))
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc


@router.post("/notifications/read-all", tags=["Notifications"])
def read_all_notifications(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Mark every currently-visible notification read for this user only."""
    transport = _require_transport()
    items, errors = _collect_notifications(principal, transport)
    unread_ids = [i["id"] for i in items if not i["read"]]
    if unread_ids:
        _append_read_receipt(transport, principal, unread_ids)
    return {
        "read_all": True,
        "marked_read": len(unread_ids),
        "unread_count": 0,
        "errors": errors,
    }


@router.post("/notifications/{notification_id}/read", tags=["Notifications"])
def read_notification(
    notification_id: str,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Mark one notification read. The id must be visible to the caller
    (404 otherwise — another role's event cannot be probed or marked)."""
    transport = _require_transport()
    items, _errors = _collect_notifications(principal, transport)
    target = next(
        (i for i in items if i["id"] == notification_id.strip()), None)
    if target is None:
        raise APIError(
            404, f"Notification {notification_id} not found.",
            "NOTIFICATION_NOT_FOUND", "الإشعار المطلوب غير موجود.")
    already_read = bool(target["read"])
    if not already_read:
        _append_read_receipt(transport, principal, [target["id"]])
    unread_count = sum(
        1 for i in items if not i["read"] and i["id"] != target["id"])
    return {
        "id": target["id"],
        "read": True,
        "already_read": already_read,
        "unread_count": unread_count,
    }


# --------------------------------------------------------------------------
# School structure (الهيكل المدرسي) — grades/classes/teachers/supervisors
# derived from students + contacts (backend/core/structure.py).
# GET: admin/counselor full; teacher own class only; parent 403.
# Admin CRUD: teachers/supervisors via the contacts upsert/delete (the
# same rows admin user management edits, with the same lockout guards);
# a class is created by assigning its teacher. Class rename/delete and
# grade entities have no durable sheet representation, so they are not
# offered (disclosed, never faked).
# --------------------------------------------------------------------------

@router.get("/structure", tags=["Structure"])
def get_structure(
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Grades -> classes (counts + linked teachers) and staff lists."""
    _require_roles(principal, ("admin", "counselor", "teacher"))
    transport = _require_transport()
    try:
        students = transport.read_records("", "الطلاب")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    try:
        contacts = transport.list_contacts()
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR",
                       exc.message_ar) from exc
    only_class = None
    if principal.role == "teacher":
        _require_teacher_class(principal)
        only_class = principal.class_name
    structure = build_structure(students, contacts, only_class=only_class)
    return {
        **structure,
        "scope": {
            "role": principal.role,
            "role_ar": ROLE_AR.get(principal.role, principal.role),
            "class_name": principal.class_name,
        },
    }


def _structure_staff_user(
    kind: str, email: Any, name: Any, class_name: Any, active: Any
) -> dict[str, Any]:
    """Canonical contacts user for a teacher (معلم) or supervisor (إدارة)."""
    role_ar = "معلم" if kind == "teachers" else "إدارة"
    return _validate_admin_user_fields({
        "email": email, "name": name, "role": role_ar,
        "class_name": class_name if kind == "teachers" else "",
        "active": active,
    })


def _find_structure_staff(
    transport: AppsScriptTransport, kind: str, email: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    role_ar = "معلم" if kind == "teachers" else "إدارة"
    users = _list_admin_users(transport)
    current = _find_admin_user(users, email, role_ar, "")
    return users, current


def _structure_create_staff(
    kind: str, req: StructureStaffCreateRequest, principal: Principal
) -> dict[str, Any]:
    _require_admin(principal)
    user = _structure_staff_user(
        kind, req.email, req.name, req.class_name, req.active)
    transport = _require_transport()
    users = _list_admin_users(transport)
    if any(u["email"] == user["email"] and u["role"] == user["role"]
           for u in users):
        raise _admin_user_error(
            f"User {user['email']} ({user['role']}) already exists.",
            "هذا المستخدم موجود أصلًا بنفس الدور؛ عدّله بدل إضافته من جديد.",
            status_code=409, error_code="USER_EXISTS")
    _upsert_admin_user(transport, user)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(
        principal, transport,
        "إضافة معلم (الهيكل)" if kind == "teachers"
        else "إضافة مشرف (الهيكل)", user)
    return {"user": _admin_user_view(user), "sync_access": sync_access}


def _structure_patch_staff(
    kind: str, email: str, req: StructureStaffPatchRequest,
    principal: Principal,
) -> dict[str, Any]:
    _require_admin(principal)
    target_email = _validate_admin_email(email)
    transport = _require_transport()
    users, current = _find_structure_staff(transport, kind, target_email)
    merged = dict(current)
    updates = req.model_dump(exclude_unset=True)
    for field in ("name", "class_name", "active"):
        if field in updates and updates[field] is not None:
            merged[field] = updates[field]
    user = _validate_admin_user_fields(merged)
    if kind == "supervisors":
        removing_admin = (
            (current["role"] == "إدارة"
             or target_email in get_settings().admin_emails)
            and not user["active"]
            and (current["active"]
                 or target_email in get_settings().admin_emails)
        )
        _guard_admin_removal(
            principal,
            [u for u in users if u is not current] + [user],
            target_email, removing_admin=bool(removing_admin))
    _upsert_admin_user(transport, user)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(
        principal, transport,
        "تعديل معلم (الهيكل)" if kind == "teachers"
        else "تعديل مشرف (الهيكل)", user)
    return {"user": _admin_user_view(user), "sync_access": sync_access}


def _structure_delete_staff(
    kind: str, email: str, principal: Principal
) -> dict[str, Any]:
    _require_admin(principal)
    target_email = _validate_admin_email(email)
    transport = _require_transport()
    users, current = _find_structure_staff(transport, kind, target_email)
    if kind == "supervisors":
        removing_admin = (
            current["role"] == "إدارة" and current["active"]
        ) or target_email in get_settings().admin_emails
        _guard_admin_removal(
            principal, [u for u in users if u is not current],
            target_email, removing_admin=bool(removing_admin))
    _delete_admin_user_row(transport, current)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(
        principal, transport,
        "حذف معلم (الهيكل)" if kind == "teachers"
        else "حذف مشرف (الهيكل)", current)
    return {
        "deleted": True, "email": current["email"],
        "role": current["role"], "class_name": current["class_name"],
        "sync_access": sync_access,
    }


@router.post("/structure/teachers", status_code=201, tags=["Structure"])
def structure_create_teacher(
    req: StructureStaffCreateRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Add a teacher linked to a class (admin only, contacts upsert)."""
    return _structure_create_staff("teachers", req, principal)


@router.patch("/structure/teachers/{email}", tags=["Structure"])
def structure_patch_teacher(
    email: str, req: StructureStaffPatchRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Edit a teacher's name/class/active (admin only)."""
    return _structure_patch_staff("teachers", email, req, principal)


@router.delete("/structure/teachers/{email}", tags=["Structure"])
def structure_delete_teacher(
    email: str, principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Remove a teacher contact (admin only)."""
    return _structure_delete_staff("teachers", email, principal)


@router.post("/structure/supervisors", status_code=201, tags=["Structure"])
def structure_create_supervisor(
    req: StructureStaffCreateRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Add a supervisor (مشرف = إدارة role). Admin only — this grants
    full admin access at login, and is audit-logged."""
    return _structure_create_staff("supervisors", req, principal)


@router.patch("/structure/supervisors/{email}", tags=["Structure"])
def structure_patch_supervisor(
    email: str, req: StructureStaffPatchRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Edit a supervisor's name/active (admin only, lockout-guarded)."""
    return _structure_patch_staff("supervisors", email, req, principal)


@router.delete("/structure/supervisors/{email}", tags=["Structure"])
def structure_delete_supervisor(
    email: str, principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Remove a supervisor contact (admin only, lockout-guarded)."""
    return _structure_delete_staff("supervisors", email, principal)


@router.post("/structure/classes", status_code=201, tags=["Structure"])
def structure_create_class(
    req: StructureClassCreateRequest,
    principal: Principal = Depends(require_auth),
) -> dict[str, Any]:
    """Create a class by assigning its teacher (admin only).

    The class then appears in GET /structure with student_count 0. If
    the teacher already exists, they are moved to the new class.
    """
    _require_admin(principal)
    class_name = req.name.strip()
    if not class_name:
        raise _admin_user_error(
            "Class name is required.", "اسم الفصل مطلوب.")
    user = _structure_staff_user(
        "teachers", req.teacher_email, req.teacher_name, class_name, True)
    transport = _require_transport()
    users = _list_admin_users(transport)
    existing = next(
        (u for u in users
         if u["email"] == user["email"] and u["role"] == "معلم"), None)
    if existing and not user["name"]:
        user["name"] = existing["name"]
    _upsert_admin_user(transport, user)
    sync_access = _sync_contacts_access_best_effort(transport)
    _audit_admin_user(principal, transport, "إنشاء فصل (الهيكل)", user)
    return {
        "class": {
            "name": class_name,
            "grade": infer_grade(class_name) or "غير محدد",
            "student_count": 0,
            "teachers": [{
                "email": user["email"], "name": user["name"],
                "active": user["active"],
            }],
        },
        "teacher": _admin_user_view(user),
        "moved_existing_teacher": existing is not None,
        "sync_access": sync_access,
        "notes_ar": (
            "أُنشئ الفصل بربط معلمه به؛ يظهر في الهيكل بعدد طلاب صفر "
            "حتى يُسند إليه طلاب من جدول البيانات."),
    }


app.include_router(router)
