"""FastAPI entrypoint exposing Riyadh Schools AI ML, interventions, reports, and Google Sheets sync."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

import numpy as np
import pandas as pd
from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.api.schemas import (
    BatchPredictionResponse,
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
from backend.core.security import SecurityMiddleware
from backend.core.interventions import (
    generate_student_improvement_plan,
    get_grounded_recommendations,
    get_suggested_next_step,
)
from backend.core.ml_engine import (
    FEATURE_DEFAULTS,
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
        "Production-oriented FastAPI backend for Riyadh Schools AI Student Success & Early Intervention. "
        "Exposes Early/Late ML scoring, local explainability, Social Work & Behavioral Psychology grounded "
        "improvement plans, configurable PDPL-safe AI/local reports, and Google Sheets sync."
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
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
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


@app.exception_handler(HTTPException)
async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": str(exc.detail),
            "error_code": f"HTTP_{exc.status_code}",
            "message_ar": str(exc.detail),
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
                "subject": str(row.get("subject", "N/A")),
                "G1": _safe_opt_float(row.get("G1")),
                "G2": g2_val,
                "absences": _safe_opt_float(row.get("absences")),
                "failures": _safe_opt_float(row.get("failures")),
                "studytime": _safe_opt_float(row.get("studytime")),
                "risk_probability": float(row["risk_probability"]),
                "risk_percent": float(row["risk_percent"]),
                "risk_level": str(row["risk_level"]),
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


router = APIRouter(prefix="/api/v1")


@app.get("/", tags=["Root"])
def root_info() -> dict[str, Any]:
    return {
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "docs_url": "/docs",
        "health_url": "/api/v1/health",
        "poc_disclaimer": POC_DISCLAIMER_EN,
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
        "poc_disclaimer": POC_DISCLAIMER_EN,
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
    horizon: HorizonType = Query("early"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    risk_level: Literal["High", "Medium", "Low"] | None = Query(None),
) -> dict[str, Any]:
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
                "subject": str(row.get("subject", "N/A")),
                "G1": _safe_opt_float(row.get("G1")),
                "G2": _safe_opt_float(row.get("G2")) if horizon == "late" else None,
                "absences": _safe_opt_float(row.get("absences")),
                "failures": _safe_opt_float(row.get("failures")),
                "studytime": _safe_opt_float(row.get("studytime")),
                "risk_probability": float(row["risk_probability"]),
                "risk_percent": float(row["risk_percent"]),
                "risk_level": str(row["risk_level"]),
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
    horizon: HorizonType = Query("early"),
) -> dict[str, Any]:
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
        "top_drivers": drivers,
        "improvement_plan": plan,
        "recommendations": recs,
    }


@router.post("/predict/single", response_model=SinglePredictionResponse, tags=["Predictions"])
def predict_single(req: SinglePredictRequest) -> dict[str, Any]:
    try:
        norm_df = normalize_student_payload(req.student, horizon=req.horizon)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_STUDENT_PAYLOAD",
            message_ar=f"خطأ في التحقق من بيانات الطالب: {exc}",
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
        "top_drivers": drivers,
        "improvement_plan": plan,
        "recommendations": recs,
    }


@router.post("/predict/batch", response_model=BatchPredictionResponse, tags=["Predictions"])
def predict_batch(req: BatchPredictRequest) -> dict[str, Any]:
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
            message_ar=f"خطأ في التحقق من بيانات الدفعة: {exc}",
        ) from exc

    model, active_info, metrics = get_model_and_info(req.horizon)
    early_cols = metrics["early_prediction"]["features_used"]
    late_cols = metrics["late_prediction"]["features_used"]
    validation = validate_uploaded_df(norm_df, early_cols, late_cols)
    scored_df = score_dataframe(norm_df, model, active_info["features_used"])

    return _build_batch_outputs(scored_df, model, active_info, req.horizon, validation)


@router.post("/predict/upload", response_model=BatchPredictionResponse, tags=["Predictions"])
async def predict_upload(
    file: UploadFile = File(...),
    horizon: HorizonType = Form("early"),
) -> dict[str, Any]:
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
            message_ar=f"تعذر قراءة الملف المرفوع: {exc}",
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
            message_ar=f"الأعمدة المطلوبة للتنبؤ ({horizon}) ناقصة: {missing_req}",
        )

    work_df = raw_df.drop(columns=["G3"], errors="ignore")
    if horizon == "early":
        work_df = work_df.drop(columns=["G2"], errors="ignore")
    if "student_id" not in work_df.columns:
        work_df.insert(0, "student_id", [f"UPL-{i:04d}" for i in range(1, len(work_df) + 1)])

    scored_df = score_dataframe(work_df, model, active_info["features_used"])
    return _build_batch_outputs(scored_df, model, active_info, horizon, validation)


@router.post("/reports/generate", response_model=ReportGenerationResponse, tags=["Reports & AI"])
def reports_generate(req: ReportRequestSchema) -> dict[str, Any]:
    core_req = ReportGenerationRequest(**req.model_dump())
    try:
        return generate_report(core_req)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=str(exc),
            error_code="INVALID_REPORT_TARGET",
            message_ar=f"بيانات طلب التقرير غير صالحة: {exc}",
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
            message_ar="صيغة الشهر غير صالحة؛ المطلوب YYYY-MM.",
        )
    return value


def _require_transport() -> AppsScriptTransport:
    transport = AppsScriptTransport.from_settings()
    if transport is None:
        raise APIError(
            status_code=503,
            detail="Apps Script webhook is not configured on the server.",
            error_code="SHEETS_WEBHOOK_NOT_CONFIGURED",
            message_ar="رابط مزامنة Google Sheets غير مضبوط على الخادم.",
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
    }
    clean = {
        k: v
        for k, v in student.items()
        if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                     "الاسم", "الفصل", "صورة_الطالب")
    }
    try:
        norm_df = normalize_student_payload(clean, horizon=horizon)
    except ValueError as exc:
        raise APIError(
            status_code=422,
            detail=f"Invalid student record {student_id}: {exc}",
            error_code="INVALID_STUDENT_PAYLOAD",
            message_ar=f"بيانات الطالب {student_id} في الشيت غير صالحة: {exc}",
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
    text, ai_used = generate_report_text(clean, prediction, plan, month)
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
            student_id, base64.b64encode(pdf_bytes).decode("ascii")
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
        "risk_percent": prediction["risk_percent"],
    }


@router.post(
    "/reports/student-pdf",
    response_model=StudentPdfReportResponse,
    tags=["Reports & AI"],
)
def student_pdf_report(req: StudentPdfReportRequest) -> dict[str, Any]:
    month = _validate_month(req.month)
    transport = _require_transport()
    try:
        records = transport.read_records("", "Students")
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
            message_ar=f"الطالب {req.student_id} غير موجود في جدول Google Sheets.",
        )
    return _build_student_pdf(transport, student, month, req.horizon)


@router.post(
    "/reports/student-pdf/batch",
    response_model=StudentPdfBatchResponse,
    tags=["Reports & AI"],
)
def student_pdf_batch(req: StudentPdfBatchRequest) -> dict[str, Any]:
    month = _validate_month(req.month)
    transport = _require_transport()
    try:
        records = transport.read_records("", "Students")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    reports: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for student in records[: max(1, min(req.limit, 50))]:
        sid = str(student.get("student_id", "")).strip()
        if not sid:
            continue
        try:
            reports.append(_build_student_pdf(transport, student, month, req.horizon))
        except APIError as exc:
            errors.append({"student_id": sid, "error": exc.detail})
    return {"month": month, "generated": len(reports), "reports": reports, "errors": errors}



@router.get("/reports/ai-status", tags=["Reports & AI"])
def reports_ai_status() -> dict[str, Any]:
    """Gemini diagnostic: key configured?, model, last error category.
    Never returns the key itself."""
    return ai_status()


@router.post("/contacts/sync-access", tags=["Contacts & Email"])
def contacts_sync_access() -> dict[str, Any]:
    """Share Drive reports per جهات_الاتصال (parent=file, teacher/admin=folder)."""
    transport = _require_transport()
    try:
        return transport.sync_contacts_access()
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


@router.post("/reports/send-monthly-emails", tags=["Contacts & Email"])
def send_monthly_emails(req: SendMonthlyEmailsRequest) -> dict[str, Any]:
    month = _validate_month(req.month)
    if req.test_mode and not req.test_emails:
        raise APIError(422, "test_mode requires test_emails.", "TEST_EMAILS_REQUIRED",
                       "وضع التجربة يتطلب بريدًا تجريبيًا واحدًا على الأقل.")
    transport = _require_transport()
    try:
        return transport.send_monthly_emails(month, req.test_mode, req.test_emails)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


@router.post("/reports/class-summary", tags=["Reports & AI"])
def class_summary(req: ClassSummaryRequest) -> dict[str, Any]:
    """Aggregate-only Gemini executive summary for a class/cohort."""
    month = _validate_month(req.month)
    transport = _require_transport()
    try:
        records = transport.read_records("", "Students")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    if req.class_name:
        records = [r for r in records
                   if str(r.get("الفصل") or "").strip() == req.class_name.strip()]
    clean_records = [
        {k: v for k, v in r.items()
         if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                      "الاسم", "الفصل", "صورة_الطالب")}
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
                       "بيانات الطلاب في الشيت غير صالحة.") from exc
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
def class_summary_structured(req: ClassSummaryRequest) -> dict[str, Any]:
    """Structured Gemini JSON summary (proposal keys) + early-decline list."""
    base = class_summary(req)
    stats = dict(base["stats"])
    # Early decline needs scored rows with G2; recompute honestly from sheet.
    decline: list[dict[str, Any]] = []
    try:
        transport = _require_transport()
        records = transport.read_records("", "Students")
        if req.class_name:
            records = [r for r in records
                       if str(r.get("الفصل") or "").strip() == req.class_name.strip()]
        clean_records = [
            {k: v for k, v in r.items()
             if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                          "الاسم", "الفصل", "صورة_الطالب")}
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
def reports_data_quality(req: DataQualityRequest) -> dict[str, Any]:
    """Data-quality monitor over sheet cohort (missing/duplicates/conflicts)."""
    transport = _require_transport()
    try:
        records = transport.read_records("", "Students")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    return data_quality_report(records[:1000])


@router.post("/reports/followup-events", tags=["Contacts & Email"])
def followup_events(req: FollowupEventsRequest) -> dict[str, Any]:
    """Create Google Calendar follow-ups for high-risk students (IDs only)."""
    transport = _require_transport()
    try:
        records = transport.read_records("", "Students")
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc
    clean_records = [
        {k: v for k, v in r.items()
         if k not in ("sync_status", "updated_at", "تقرير_PDF", "pdf_report_url",
                      "الاسم", "الفصل", "صورة_الطالب")}
        for r in records[:500]
    ]
    if not clean_records:
        raise APIError(404, "No students found.", "NO_STUDENTS", "لا يوجد طلاب.")
    try:
        norm_df = normalize_batch_payload(clean_records, horizon=req.horizon)
        model, active_info, _ = get_model_and_info(req.horizon)
        scored = score_dataframe(norm_df, model, active_info["features_used"])
        attrib = compute_local_attributions(
            scored, model, active_info["features_used"], active_info["categorical_cols"])
    except ValueError as exc:
        raise APIError(422, f"Invalid student records: {exc}", "INVALID_STUDENT_PAYLOAD",
                       "بيانات الطلاب في الشيت غير صالحة.") from exc
    items: list[dict[str, Any]] = []
    for idx, (_, row) in enumerate(scored.iterrows()):
        if str(row["risk_level"]) != "High":
            continue
        drivers = get_top_drivers_list(
            row, attrib["contrib_matrix"][idx], attrib["orig_features"],
            unit_label=attrib["unit_label"], method_label=attrib["method_label"], top_k=3)
        plan = generate_student_improvement_plan(row, horizon=req.horizon, top_drivers=drivers)
        actions = plan.get("immediate_actions_48h") or []
        first = actions[0].get("action_ar", "") if actions and isinstance(actions[0], dict) else ""
        items.append({
            "student_id": str(row["student_id"]),
            "risk_percent": float(row["risk_percent"]),
            "action_ar": str(first)[:300],
        })
    items.sort(key=lambda x: x["risk_percent"], reverse=True)
    items = items[: req.limit]
    if not items:
        return {"created": 0, "skipped": 0, "message_ar": "لا يوجد طلاب خطورة عالية."}
    try:
        return transport.create_followup_events(items)
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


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


@router.post("/sheets/import", response_model=SheetsImportResponse, tags=["Google Sheets"])
async def sheets_import(request: Request) -> dict[str, Any]:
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
                message_ar="يجب إرفاق ملف CSV أو Excel في حقل 'file'.",
            )
        file_bytes = await upload.read(settings.MAX_BODY_BYTES + 1)
        if len(file_bytes) > settings.MAX_BODY_BYTES:
            raise APIError(413, 'Uploaded file too large.', 'PAYLOAD_TOO_LARGE',
                           'حجم الملف أكبر من الحد المسموح.')
        horizon_raw = str(form.get("horizon", "early")).strip().lower()
        horizon: HorizonType = "late" if horizon_raw == "late" else "early"
        sheet_id = form.get("sheet_id")
        worksheet_name = str(form.get("worksheet_name") or "Students")
        try:
            return service.import_students(
                sheet_id=str(sheet_id) if sheet_id else None,
                worksheet_name=worksheet_name,
                fallback_file_bytes=file_bytes,
                fallback_filename=getattr(upload, "filename", "fallback.csv"),
                horizon=horizon,
            )
        except ValueError as exc:
            raise APIError(
                status_code=400,
                detail=str(exc),
                error_code="INVALID_FALLBACK_FILE",
                message_ar=f"تعذر قراءة ملف الاستيراد المحلي: {exc}",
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
            message_ar="معاملات استيراد Google Sheets غير صالحة.",
        ) from exc

    try:
        return service.import_students(
            sheet_id=parsed_req.sheet_id,
            worksheet_name=parsed_req.worksheet_name,
            credentials_json=parsed_req.credentials_json,
            horizon=parsed_req.horizon,
            allow_fallback=parsed_req.allow_fallback,
        )
    except GoogleSheetsCredentialError as exc:
        raise APIError(400, exc.message, "INVALID_SHEETS_CREDENTIALS", exc.message_ar) from exc
    except GoogleSheetsUnavailableError as exc:
        raise APIError(503, exc.message, "SHEETS_UNAVAILABLE", exc.message_ar) from exc
    except GoogleSheetsError as exc:
        raise APIError(exc.status_code, exc.message, "SHEETS_ERROR", exc.message_ar) from exc


@router.post("/sheets/export", response_model=SheetsExportResponse, tags=["Google Sheets"])
def sheets_export(req: SheetsExportRequest) -> dict[str, Any]:
    model, active_info, _ = get_model_and_info(req.horizon)
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]

    if req.students is not None and len(req.students) > 0:
        raw_df = pd.DataFrame(req.students)
        if all(c in raw_df.columns for c in feature_cols):
            work_df = raw_df.drop(columns=["G3"], errors="ignore")
            if req.horizon == "early":
                work_df = work_df.drop(columns=["G2"], errors="ignore")
            scored_df = score_dataframe(work_df, model, feature_cols)
        else:
            try:
                norm_df = normalize_batch_payload(req.students, horizon=req.horizon)
            except ValueError as exc:
                raise APIError(
                    status_code=422,
                    detail=str(exc),
                    error_code="INVALID_EXPORT_STUDENTS",
                    message_ar=f"بيانات الطلاب للتصدير غير صالحة: {exc}",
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
                scored_df = full_scored.sort_values("risk_probability", ascending=False).head(25)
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


app.include_router(router)
