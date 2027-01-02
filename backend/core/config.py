"""Configuration, canonical paths, thresholds, and runtime settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]

DATA_DIR = BASE_DIR / "03_البيانات" / "البيانات_النظيفة"
DATA_PATH = DATA_DIR / "student_performance_clean.csv"
EARLY_TEMPLATE_CSV = DATA_DIR / "sample_upload_template_early.csv"
EARLY_TEMPLATE_XLSX = DATA_DIR / "sample_upload_template_early.xlsx"
LATE_TEMPLATE_CSV = DATA_DIR / "sample_upload_template.csv"
LATE_TEMPLATE_XLSX = DATA_DIR / "sample_upload_template.xlsx"

MODEL_DIR = BASE_DIR / "04_نموذج_التعلم_الآلي" / "النموذج_المدرب"
EARLY_MODEL_PATH = MODEL_DIR / "early_warning_model.joblib"
LATE_MODEL_PATH = MODEL_DIR / "late_warning_model.joblib"
METRICS_PATH = MODEL_DIR / "metrics_summary.json"

SOURCES_DIR = BASE_DIR / "02_الدراسات_السابقة" / "المصادر_النفسية_والاجتماعية"
MANIFEST_PATH = SOURCES_DIR / "sources_manifest.json"
COURSE_ALIGNMENT_PATH = BASE_DIR / "11_التوثيق_والتشغيل" / "course_alignment.json"

RISK_LOW_CUTOFF = 0.35
RISK_HIGH_CUTOFF = 0.65

PII_KEYWORDS: tuple[str, ...] = (
    "name",
    "email",
    "phone",
    "mobile",
    "national_id",
    "id_number",
    "iqama",
    "ssn",
    "passport",
)

# Displayed to end users in Arabic; the sheet/API accept the legacy
# English values too and normalize them (backend/core/arabic.py).
REVIEW_STATUS_OPTIONS: list[str] = [
    "بانتظار المراجعة",
    "معتمدة",
    "معدّلة",
    "قيد التنفيذ",
]

POC_DISCLAIMER_EN = (
    "Proof of Concept (PoC) Notice: Baseline analytics use the non-Saudi UCI Student Performance "
    "dataset (n=1,044; Cortez & Silva, 2008) — NOT real student records of any school. "
    "All outputs are non-deterministic probabilistic support signals requiring educator/counselor review."
)

POC_DISCLAIMER_AR = (
    "تنبيه إثبات المفهوم والخصوصية (PDPL): تعتمد بيانات الأساس المرجعية على مجموعة بيانات UCI "
    "العالمية (n=1,044؛ Cortez & Silva, 2008) وليست بيانات طلابية فعلية لأي مدرسة. "
    "جميع التنبؤات مؤشرات احتمالية مساندة للقرار التربوي تخضع للمراجعة البشرية للمرشد والأخصائي ولا يُتخذ بها أي قرار إقصائي آلي."
)

# هوية «سند» (SANAD) — الاسم والشعار والألوان المعتمدة.
BRAND_NAME = "سند"
BRAND_NAME_LATIN = "SANAD"
BRAND_TAGLINE = "سندٌ لكل طالب.. نحو النجاح"
BRAND_COLORS = {
    "navy": "#102B55", "blue": "#2867C7", "teal": "#18A6A0",
    "violet": "#7860D8", "gold": "#F3B544", "cloud": "#F7F9FC",
}

DEFAULT_CORS_ORIGINS: list[str] = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
    "http://localhost:8501",
    "http://127.0.0.1:8501",
    "https://student-success-ai-206.pages.dev",
]

CORS_ORIGIN_REGEX = r"https://.*\.(lovable\.app|lovableproject\.com|pages\.dev)$"
# Production: only this project's Pages deployments + Lovable previews.
PROD_CORS_ORIGIN_REGEX = (
    r"https://(student-success-ai[a-z0-9-]*\.pages\.dev"
    r"|[a-z0-9-]+\.(lovable\.app|lovableproject\.com))$"
)
PROD_CORS_ORIGINS: list[str] = ["https://student-success-ai-206.pages.dev"]

DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "openai_compatible": "gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
    "anthropic": "claude-3-5-haiku-latest",
    "local_fallback": "deterministic-grounded-v1",
}


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables or optional .env without persisting secrets."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    APP_NAME: str = "سند — نظام نجاح الطلاب والإنذار المبكر"
    APP_VERSION: str = "2.1.0"
    # Security: set APP_ENV=production on the host to disable /docs and
    # restrict CORS; set APP_API_KEY to require X-API-Key on POST /api/v1/*.
    APP_ENV: Literal["development", "production"] = "development"
    APP_API_KEY: str = ""
    # Magic-code auth (core/auth.py): set APP_SECRET (long random value, host
    # env only) to enable login tokens + role scoping on /api/v1/*. While it
    # is empty, production fails closed (503 on /api/v1/* except public
    # routes); only local development runs unrestricted. X-API-Key alone
    # never authenticates.
    APP_SECRET: str = ""
    # Comma-separated emails that always receive role=admin after a valid
    # login code, regardless of the contacts sheet.
    # Transitional (account migration 2026-12-31): mj added alongside main;
    # remove main only after mj sender/login is verified end-to-end.
    ADMIN_EMAILS: str = "mjgegvdj@gmail.com"

    @property
    def admin_emails(self) -> set[str]:
        return {
            e.strip().lower()
            for e in self.ADMIN_EMAILS.split(",")
            if e.strip()
        }
    RATE_LIMIT_PER_MINUTE: int = 120
    MAX_BODY_BYTES: int = 8 * 1024 * 1024
    # Public base URL used inside QR verification payloads (no personal data).
    PUBLIC_BASE_URL: str = "https://student-success-ai-206.pages.dev"

    AI_PROVIDER: Literal[
        "local_fallback", "openai", "gemini", "anthropic", "openai_compatible"
    ] = "local_fallback"
    AI_API_KEY: str = ""
    AI_MODEL: str = ""
    AI_BASE_URL: str = ""

    GOOGLE_SHEETS_CREDENTIALS_PATH: str = ""
    GOOGLE_SHEETS_CREDENTIALS_JSON: str = ""

    # Apps Script Web App webhook (preferred Sheets sync transport).
    # Set both in the host environment (e.g. Render); never hardcode values.
    # Google Gemini (AI-written monthly student PDF reports).
    # Set GEMINI_API_KEY in the host environment; empty = template fallback.
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    APPS_SCRIPT_WEBHOOK_URL: str = ""
    APPS_SCRIPT_SYNC_TOKEN: str = ""

    CORS_ORIGINS: list[str] = Field(default_factory=lambda: list(DEFAULT_CORS_ORIGINS))
    CORS_ORIGIN_REGEX: str = CORS_ORIGIN_REGEX


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime Settings instance."""
    return Settings()
