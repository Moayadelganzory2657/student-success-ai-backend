"""Pydantic v2 request and response schemas for the FastAPI backend."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

STUDENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{2,63}$"
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"

from backend.core.ai_reporter import AIConfig, AudienceType, HorizonType, LanguageType


class ErrorResponse(BaseModel):
    detail: str
    error_code: str
    message_ar: str


class HealthResponse(BaseModel):
    status: Literal["ok"]
    models_loaded: bool
    early_model: str
    late_model: str
    sources_count: int
    course_alignment_count: int
    version: str


class DriverAttribution(BaseModel):
    feature: str
    label_ar: str
    label_en: str
    raw_value: Any
    contribution: float
    direction: Literal["increases_risk", "protective"]
    attribution_unit: str
    attribution_method: str


class CitationItem(BaseModel):
    source_id: str
    domain: str
    title: str
    title_ar: str
    authors: list[str]
    year: int | None = None
    citation_apa: str
    source_url: str
    local_file: str


class GroundedRecommendation(BaseModel):
    id: str
    domain: Literal["social_work", "behavioral_psychology", "academic"]
    category: str
    category_ar: str
    category_en: str
    detail: str
    detail_ar: str
    detail_en: str
    framework_name_ar: str
    framework_name_en: str
    source_ids: list[str]
    citations: list[CitationItem]


class AgenticStage(BaseModel):
    stage_id: str
    stage_key: Literal["perception", "planning", "execution", "learning_feedback"]
    title_ar: str
    title_en: str
    course_reference: str
    summary_ar: str
    summary_en: str


class ImmediateAction(BaseModel):
    role_ar: str
    role_en: str
    action_ar: str
    action_en: str
    source_ids: list[str]


class WeeklyMilestone(BaseModel):
    week_number: int
    focus_ar: str
    focus_en: str
    student_task_ar: str
    educator_task_ar: str
    family_task_ar: str
    target_kpi_ar: str
    grounded_source_ids: list[str]


class MeasurableKPI(BaseModel):
    metric_ar: str
    metric_en: str
    baseline: str
    target: str
    timeline: str


class StudentImprovementPlan(BaseModel):
    student_id: str
    horizon: HorizonType
    risk_probability: float
    risk_percent: float
    risk_level: Literal["Low", "Medium", "High"]
    priority_tier_ar: str
    priority_tier_en: str
    executive_summary_ar: str
    executive_summary_en: str
    agentic_ai_workflow: list[AgenticStage]
    immediate_actions_48h: list[ImmediateAction]
    weekly_milestones: list[WeeklyMilestone]
    measurable_kpis: list[MeasurableKPI]
    social_work_interventions: list[GroundedRecommendation]
    behavioral_psychology_interventions: list[GroundedRecommendation]
    grounded_citations: list[CitationItem]
    human_in_the_loop_notice_ar: str
    human_in_the_loop_notice_en: str


class SinglePredictRequest(BaseModel):
    horizon: HorizonType = "early"
    student: dict[str, Any]


class SinglePredictionResponse(BaseModel):
    student_id: str
    horizon: HorizonType
    model_used: str
    risk_probability: float
    risk_percent: float
    risk_level: Literal["Low", "Medium", "High"]
    top_drivers: list[DriverAttribution]
    improvement_plan: StudentImprovementPlan
    recommendations: list[GroundedRecommendation]


class BatchPredictRequest(BaseModel):
    horizon: HorizonType = "early"
    students: list[dict[str, Any]] = Field(default_factory=list, max_length=500)


class ScoredStudentResult(BaseModel):
    student_id: str
    subject: str
    G1: float | None = None
    G2: float | None = None
    absences: float | None = None
    failures: float | None = None
    studytime: float | None = None
    risk_probability: float
    risk_percent: float
    risk_level: Literal["Low", "Medium", "High"]
    top_risk_drivers: str
    top_drivers: list[DriverAttribution]
    suggested_next_step: str
    features: dict[str, Any] = Field(default_factory=dict)


BatchStudentResult = ScoredStudentResult


class BatchPredictionResponse(BaseModel):
    horizon: HorizonType
    model_used: str
    summary_kpis: dict[str, Any]
    validation: dict[str, Any]
    results: list[ScoredStudentResult]
    priority_plans: list[StudentImprovementPlan]


class SampleStudentsResponse(BaseModel):
    horizon: HorizonType
    model_used: str
    total: int
    limit: int
    offset: int
    summary_kpis: dict[str, Any]
    students: list[ScoredStudentResult]


class ReportRequestSchema(BaseModel):
    audience: AudienceType = "management"
    language: LanguageType = "ar"
    horizon: HorizonType = "early"
    student_ids: list[str] | None = Field(default=None, max_length=500)
    student_payload: dict[str, Any] | None = None
    students: list[dict[str, Any]] | None = None
    cohort_summary: dict[str, Any] | None = None
    ai_config: AIConfig | None = None


class ReportGenerationResponse(BaseModel):
    generation_mode: Literal["ai_api", "local_fallback"]
    provider_used: str
    model_used: str
    fallback_reason: str | None = None
    pdpl_sanitized: bool
    report_markdown: str
    sections: dict[str, str]
    student_plans: list[StudentImprovementPlan] = Field(default_factory=list)


class SheetsStatusResponse(BaseModel):
    gspread_installed: bool
    credentials_configured: bool
    webhook_configured: bool = False
    mode: Literal["credentialed", "local_fallback", "apps_script"]
    message_ar: str
    message_en: str


class SheetsImportRequest(BaseModel):
    sheet_id: str | None = None
    worksheet_name: str = "Students"
    credentials_json: dict[str, Any] | str | None = None
    horizon: HorizonType = "early"
    allow_fallback: bool = True


class SheetsImportResponse(BaseModel):
    mode: Literal["credentialed", "local_fallback", "apps_script"]
    source_format: str
    rows_imported: int
    validation: dict[str, Any]
    records: list[dict[str, Any]]


class SheetsExportRequest(BaseModel):
    horizon: HorizonType = "early"
    students: list[dict[str, Any]] | None = None
    student_ids: list[str] | None = None
    sheet_id: str | None = None
    worksheet_name: str = "AI_Intervention_Sync"
    credentials_json: dict[str, Any] | str | None = None
    format: Literal["both", "csv", "xlsx"] = "both"
    allow_fallback: bool = True


class SheetsExportResponse(BaseModel):
    mode: Literal["credentialed", "local_fallback", "apps_script"]
    rows_synced: int
    worksheet_name: str
    csv_fallback_base64: str | None = None
    xlsx_fallback_base64: str | None = None
    synced_at: str
    message_ar: str


class StudentPdfReportRequest(BaseModel):
    student_id: str = Field(pattern=STUDENT_ID_PATTERN)
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
    horizon: HorizonType = "early"


class StudentPdfReportResponse(BaseModel):
    report_number: str = ""
    student_id: str
    month: str
    pdf_url: str
    months_included: list[str]
    ai_used: bool
    risk_level: str
    risk_percent: float


class StudentPdfBatchRequest(BaseModel):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
    horizon: HorizonType = "early"
    limit: int = Field(default=50, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class StudentPdfBatchResponse(BaseModel):
    month: str
    generated: int
    reports: list[StudentPdfReportResponse]
    errors: list[dict[str, str]] = Field(default_factory=list)


# --- Contacts / email / AI extras ------------------------------------------

class SendMonthlyEmailsRequest(BaseModel):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
    test_mode: bool = True
    test_emails: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("test_emails")
    @classmethod
    def _valid_emails(cls, value: list[str]) -> list[str]:
        import re

        for email in value:
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
                raise ValueError(f"invalid email: {email}")
        return [e.strip().lower() for e in value]


class ClassSummaryRequest(BaseModel):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
    horizon: HorizonType = "early"
    class_name: str | None = Field(default=None, max_length=64)


class FollowupEventsRequest(BaseModel):
    horizon: HorizonType = "early"
    limit: int = Field(default=25, ge=1, le=50)


class DataQualityRequest(BaseModel):
    horizon: HorizonType = "early"


# --- Magic-code auth / roles -----------------------------------------------

EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class AuthRequestCodeRequest(BaseModel):
    email: str = Field(pattern=EMAIL_PATTERN, max_length=254)

    @field_validator("email")
    @classmethod
    def _normalize(cls, value: str) -> str:
        return value.strip().lower()


class AuthRequestCodeResponse(BaseModel):
    sent: bool = True
    message_ar: str


class AuthVerifyCodeRequest(BaseModel):
    email: str = Field(pattern=EMAIL_PATTERN, max_length=254)
    code: str = Field(pattern=r"^\d{6}$")

    @field_validator("email")
    @classmethod
    def _normalize(cls, value: str) -> str:
        return value.strip().lower()


class AuthVerifyCodeResponse(BaseModel):
    token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    email: str
    role: str
    student_id: str = ""
    class_name: str = ""
    name: str = ""


class VerifyReportResponse(BaseModel):
    valid: bool
    report_number: str
    month: str | None = None
    issued_at: str | None = None
    status: str | None = None


class MonthlyRunRequest(BaseModel):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
    horizon: HorizonType = "early"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=50)
    # None = auto: emails/follow-ups run only on the first chunk
    # (offset == 0) so paging through chunks never re-sends them.
    send_emails: bool | None = None
    create_followups: bool | None = None
    test_mode: bool = False
    test_emails: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("test_emails")
    @classmethod
    def _valid_emails(cls, value: list[str]) -> list[str]:
        import re

        for email in value:
            if not re.fullmatch(EMAIL_PATTERN, email.strip()):
                raise ValueError(f"invalid email: {email}")
        return [e.strip().lower() for e in value]


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    horizon: HorizonType = "early"
    class_name: str | None = Field(default=None, max_length=64)


class InterventionCreateRequest(BaseModel):
    student_id: str = Field(pattern=STUDENT_ID_PATTERN)
    action: str = Field(min_length=1, max_length=1000)
    result: str = Field(default="", max_length=1000)
    notes: str = Field(default="", max_length=1000)


class SubjectGradeRequest(BaseModel):
    student_id: str = Field(pattern=STUDENT_ID_PATTERN)
    month: str = Field(pattern=MONTH_PATTERN)
    subject: str = Field(min_length=1, max_length=128)
    grade_percent: float = Field(ge=0, le=100)
    teacher_notes: str = Field(default="", max_length=1000)
