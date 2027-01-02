"""Pydantic v2 request and response schemas for the FastAPI backend."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

STUDENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{2,63}$"
MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"

from backend.core.ai_reporter import AIConfig, AudienceType, HorizonType, LanguageType
from backend.core.arabic import normalize_horizon


class _HorizonInput(BaseModel):
    """Accept horizon in Arabic (مبكر/متأخر) or English (early/late)."""

    horizon: HorizonType = "early"

    @field_validator("horizon", mode="before")
    @classmethod
    def _normalize_horizon(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = normalize_horizon(value, default="")
            return normalized or value
        return value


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
    risk_level_ar: str = ""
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


class SinglePredictRequest(_HorizonInput):
    student: dict[str, Any]


class SinglePredictionResponse(BaseModel):
    student_id: str
    horizon: HorizonType
    model_used: str
    risk_probability: float
    risk_percent: float
    risk_level: Literal["Low", "Medium", "High"]
    risk_level_ar: str = ""
    top_drivers: list[DriverAttribution]
    improvement_plan: StudentImprovementPlan
    recommendations: list[GroundedRecommendation]


class BatchPredictRequest(_HorizonInput):
    students: list[dict[str, Any]] = Field(default_factory=list, max_length=500)


class ScoredStudentResult(BaseModel):
    student_id: str
    subject: str
    subject_ar: str = ""
    G1: float | None = None
    G2: float | None = None
    absences: float | None = None
    failures: float | None = None
    studytime: float | None = None
    risk_probability: float
    risk_percent: float
    risk_level: Literal["Low", "Medium", "High"]
    risk_level_ar: str = ""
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


class ReportRequestSchema(_HorizonInput):
    audience: AudienceType = "management"

    @field_validator("audience", mode="before")
    @classmethod
    def _normalize_audience(cls, value: object) -> object:
        return {
            "إدارة": "management", "الإدارة": "management",
            "مرشد": "specialist", "أخصائي": "specialist",
            "خطة طالب": "student_plan", "طالب": "student_plan",
        }.get(value, value) if isinstance(value, str) else value
    language: LanguageType = "ar"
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


class SheetsImportRequest(_HorizonInput):
    sheet_id: str | None = None
    worksheet_name: str = "الطلاب"
    credentials_json: dict[str, Any] | str | None = None
    allow_fallback: bool = True


class SheetsImportResponse(BaseModel):
    mode: Literal["credentialed", "local_fallback", "apps_script"]
    source_format: str
    rows_imported: int
    validation: dict[str, Any]
    records: list[dict[str, Any]]


class SheetsExportRequest(_HorizonInput):
    students: list[dict[str, Any]] | None = None
    student_ids: list[str] | None = None
    sheet_id: str | None = None
    worksheet_name: str = "نتائج_الذكاء_الاصطناعي"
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


class StudentPdfReportRequest(_HorizonInput):
    student_id: str = Field(pattern=STUDENT_ID_PATTERN)
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)


class StudentPdfReportResponse(BaseModel):
    report_number: str = ""
    student_id: str
    month: str
    pdf_url: str
    months_included: list[str]
    ai_used: bool
    risk_level: str
    risk_level_ar: str = ""
    risk_percent: float


class StudentPdfBatchRequest(_HorizonInput):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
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


class ClassSummaryRequest(_HorizonInput):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
    class_name: str | None = Field(default=None, max_length=64)


class FollowupEventsRequest(_HorizonInput):
    limit: int = Field(default=25, ge=1, le=50)


class DataQualityRequest(_HorizonInput):
    pass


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
    role_ar: str = ""
    student_id: str = ""
    class_name: str = ""
    name: str = ""


class VerifyReportResponse(BaseModel):
    valid: bool
    report_number: str
    month: str | None = None
    issued_at: str | None = None
    status: str | None = None


class MonthlyRunRequest(_HorizonInput):
    month: str | None = Field(default=None, pattern=MONTH_PATTERN)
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


class AskRequest(_HorizonInput):
    question: str = Field(min_length=1, max_length=1000)
    class_name: str | None = Field(default=None, max_length=64)


class InterventionCreateRequest(BaseModel):
    student_id: str = Field(pattern=STUDENT_ID_PATTERN)
    action: str = Field(min_length=1, max_length=1000)
    result: str = Field(default="", max_length=1000)
    notes: str = Field(default="", max_length=1000)


# --- Academic-quality upgrades ----------------------------------------------

class ExplainRequest(_HorizonInput):
    student: dict[str, Any]


class FairnessRequest(BaseModel):
    # Empty/omitted = UCI reference cohort (honestly labelled in source_ar).
    students: list[dict[str, Any]] | None = Field(default=None, max_length=1000)


class InterventionImpactRequest(BaseModel):
    # Both optional: omit to discover available_months.
    month_a: str | None = Field(default=None, pattern=MONTH_PATTERN)
    month_b: str | None = Field(default=None, pattern=MONTH_PATTERN)


class ResearchExportRequest(BaseModel):
    # Empty/omitted = fetch current cohort from the sheet (get_students).
    students: list[dict[str, Any]] | None = Field(default=None, max_length=2000)
    pseudonymize: bool = True


class PublicationExportRequest(BaseModel):
    # Empty/omitted = fetch current cohort from the sheet when available;
    # otherwise the workbook carries reference metrics only, labelled.
    students: list[dict[str, Any]] | None = Field(default=None, max_length=2000)


class AbstractRequest(BaseModel):
    students: list[dict[str, Any]] | None = Field(default=None, max_length=2000)
    # Optional Gemini polish of the template abstract; numbers must
    # survive verbatim or the template text is returned unchanged.
    polish: bool = False


class SubjectGradeRequest(BaseModel):
    student_id: str = Field(pattern=STUDENT_ID_PATTERN)
    month: str = Field(pattern=MONTH_PATTERN)
    subject: str = Field(min_length=1, max_length=128)
    grade_percent: float = Field(ge=0, le=100)
    teacher_notes: str = Field(default="", max_length=1000)


# --- Admin user management (جهات_الاتصال) ----------------------------------
# Role/scope values are validated in api/main.py (Arabic error messages):
# role إدارة/مرشد/معلم/ولي أمر, scope الكل/فصل/طالب (English aliases accepted
# and stored in Arabic, matching the contacts sheet).

def _parse_active(value: object) -> object:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("نعم", "yes", "true", "1", "مفعّل", "مفعل"):
            return True
        if text in ("لا", "no", "false", "0", "معطّل", "معطل"):
            return False
    return value


class AdminUserCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    email: str = Field(max_length=254)
    name: str = Field(
        default="", max_length=120,
        validation_alias=AliasChoices("name", "الاسم"),
    )
    role: str = Field(
        max_length=64, validation_alias=AliasChoices("role", "الدور"),
    )
    scope: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices(
            "scope", "access", "access_level", "مستوى_الوصول"),
    )
    active: bool = Field(
        default=True, validation_alias=AliasChoices("active", "مفعّل"),
    )
    class_name: str = Field(
        default="", max_length=64,
        validation_alias=AliasChoices("class_name", "class", "الفصل"),
    )
    student_id: str = Field(
        default="", max_length=64,
        validation_alias=AliasChoices("student_id", "student"),
    )

    @field_validator("active", mode="before")
    @classmethod
    def _active(cls, value: object) -> object:
        return _parse_active(value)


class AdminUserPatchRequest(BaseModel):
    """Partial update; omitted fields keep their stored values.

    ``current_role`` / ``current_student_id`` (or the role/student_id query
    params) select which contacts row to patch when one email has several
    rows (e.g. a parent linked to two students). ``email`` itself is
    immutable here — delete + create to change it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    email: str | None = Field(default=None, max_length=254)
    name: str | None = Field(
        default=None, max_length=120,
        validation_alias=AliasChoices("name", "الاسم"),
    )
    role: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("role", "الدور"),
    )
    scope: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices(
            "scope", "access", "access_level", "مستوى_الوصول"),
    )
    active: bool | None = Field(
        default=None, validation_alias=AliasChoices("active", "مفعّل"),
    )
    class_name: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("class_name", "class", "الفصل"),
    )
    student_id: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("student_id", "student"),
    )
    current_role: str | None = Field(default=None, max_length=64)
    current_student_id: str | None = Field(default=None, max_length=64)

    @field_validator("active", mode="before")
    @classmethod
    def _active(cls, value: object) -> object:
        return _parse_active(value)


# --- Tasks (لوحة المهام / Kanban) ------------------------------------------
# Status/priority/role accept Arabic or English spellings and are stored
# canonically (new/in_progress/waiting/done, low/medium/high/urgent);
# unknown values are a 422 with an Arabic message from api/main.py, so
# validators here only normalize what they recognize and pass the rest
# through for that check. Persistence: backend/core/tasks.py.

def _task_text(value: object, max_len: int) -> object:
    # Explicit null = empty (create) / clear (patch, via model_fields_set).
    if value is None:
        return ""
    return str(value).strip()[:max_len]


class _TaskFields(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    @field_validator("title", mode="before", check_fields=False)
    @classmethod
    def _title(cls, value: object) -> object:
        return _task_text(value, 200)

    @field_validator("description", mode="before", check_fields=False)
    @classmethod
    def _description(cls, value: object) -> object:
        return _task_text(value, 1000)

    @field_validator("student_id", "class_name", mode="before",
                     check_fields=False)
    @classmethod
    def _short_text(cls, value: object) -> object:
        return _task_text(value, 64)

    @field_validator("assignee_email", mode="before", check_fields=False)
    @classmethod
    def _email(cls, value: object) -> object:
        if value is None:
            return ""
        return str(value).strip().lower()[:254]


class TaskCreateRequest(_TaskFields):
    title: str = Field(
        min_length=1, max_length=200,
        validation_alias=AliasChoices("title", "name", "العنوان"),
    )
    description: str = Field(
        default="", max_length=1000,
        validation_alias=AliasChoices(
            "description", "details", "notes", "الوصف"),
    )
    status: str = Field(default="new", max_length=64)
    priority: str = Field(default="medium", max_length=64)
    due_date: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("due_date", "due_at", "deadline"),
    )
    student_id: str = Field(
        default="", max_length=64,
        validation_alias=AliasChoices("student_id", "student"),
    )
    assignee_email: str = Field(
        default="", max_length=254,
        validation_alias=AliasChoices(
            "assignee_email", "assigned_to", "assignee"),
    )
    assignee_role: str = Field(
        default="", max_length=64,
        validation_alias=AliasChoices("assignee_role", "assigned_role"),
    )
    class_name: str = Field(
        default="", max_length=64,
        validation_alias=AliasChoices("class_name", "class", "الفصل"),
    )


class TaskPatchRequest(_TaskFields):
    """Partial update; omitted fields keep stored values, explicit
    null/empty clears description/due_date/student/assignee/class."""

    title: str | None = Field(
        default=None, max_length=200,
        validation_alias=AliasChoices("title", "name", "العنوان"),
    )
    description: str | None = Field(
        default=None, max_length=1000,
        validation_alias=AliasChoices(
            "description", "details", "notes", "الوصف"),
    )
    status: str | None = Field(default=None, max_length=64)
    priority: str | None = Field(default=None, max_length=64)
    due_date: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("due_date", "due_at", "deadline"),
    )
    student_id: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("student_id", "student"),
    )
    assignee_email: str | None = Field(
        default=None, max_length=254,
        validation_alias=AliasChoices(
            "assignee_email", "assigned_to", "assignee"),
    )
    assignee_role: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("assignee_role", "assigned_role"),
    )
    class_name: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("class_name", "class", "الفصل"),
    )


class StructureStaffCreateRequest(BaseModel):
    """Create a teacher/supervisor contact (structure admin CRUD)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    email: str = Field(max_length=254)
    name: str = Field(
        default="", max_length=120,
        validation_alias=AliasChoices("name", "الاسم"),
    )
    class_name: str = Field(
        default="", max_length=64,
        validation_alias=AliasChoices("class_name", "class", "الفصل"),
    )
    active: bool = True


class StructureStaffPatchRequest(BaseModel):
    """Partial staff update; omitted fields keep stored values."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    name: str | None = Field(
        default=None, max_length=120,
        validation_alias=AliasChoices("name", "الاسم"),
    )
    class_name: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("class_name", "class", "الفصل"),
    )
    active: bool | None = None


class StructureClassCreateRequest(BaseModel):
    """Create a class by assigning its teacher (contacts upsert).

    A class with no students and no teacher has nowhere durable to live
    in the sheet, so a teacher is required; the class then appears in
    GET /structure with student_count 0 until students join it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    name: str = Field(
        min_length=1, max_length=64,
        validation_alias=AliasChoices("name", "class_name", "class", "الفصل"),
    )
    teacher_email: str = Field(max_length=254)
    teacher_name: str = Field(default="", max_length=120)
