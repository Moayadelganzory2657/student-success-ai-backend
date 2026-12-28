"""Runtime settings for مُنجِز (env only; never hardcode secrets).

Identity: deep teal #0B3B39, teal #14919B, gold #E9B44C, ink #10201F.
Demo mode: when APP_SECRET is unset, auth is disabled (health reports
auth_enabled=false) and every endpoint is open as a demo admin — the same
pattern as Sanad. Set APP_SECRET (+ webhook) to enable magic-code login.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[1]
FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"

BRAND_NAME = "مُنجِز"
BRAND_NAME_LATIN = "MUNJIZ"
BRAND_TAGLINE = "نظام إدارة الالتزامات والقرارات"
BRAND_COLORS = {
    "deep_teal": "#0B3B39",
    "teal": "#14919B",
    "gold": "#E9B44C",
    "ink": "#10201F",
    "cloud": "#F4F8F7",
}

# *.pages.dev frontends + local dev. Extra origins via CORS_ORIGINS env (csv).
CORS_ORIGIN_REGEX = r"https://[a-z0-9-]+\.pages\.dev$"
LOCAL_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    APP_NAME: str = "مُنجِز — نظام إدارة الالتزامات والقرارات"
    APP_VERSION: str = "0.1.0"
    APP_ENV: Literal["development", "production"] = "development"
    # Optional friction gate: when set, writes need X-API-Key or a Bearer token.
    APP_API_KEY: str = ""
    # Magic-code signing key. Empty = demo mode (auth disabled, open admin).
    APP_SECRET: str = ""
    # Comma-separated emails that are always role=admin after a valid code.
    ADMIN_EMAILS: str = ""
    # Local-only escape hatch: issue login codes in-memory and return dev_code
    # in the response (never enable in production; webhook email is the path).
    LOGIN_CODE_DEV_MODE: bool = False

    RATE_LIMIT_PER_MINUTE: int = 120
    # 8 MB: wave-3 Drive upload accepts 5 MB decoded (~6.7 MB base64 JSON).
    MAX_BODY_BYTES: int = 8 * 1024 * 1024
    CORS_ORIGINS: str = ""  # extra comma-separated origins

    # Gemini extraction. Empty key = deterministic fallback extractor.
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    # Apps Script webhook persistence (integration/Code.gs).
    APPS_SCRIPT_WEBHOOK_URL: str = ""
    SYNC_TOKEN: str = ""
    APPS_SCRIPT_SYNC_TOKEN: str = ""  # accepted alias (Sanad naming)

    SEED_DEMO: bool = True  # auto-seed the 3 scenarios when the store is empty

    # Wave 2 integrations (all optional; unset = test-mode logging only,
    # tokens are never returned by any endpoint).
    NOTION_TOKEN: str = ""
    NOTION_DATABASE_ID: str = ""
    OUTBOUND_WEBHOOK_URL: str = ""  # Make / n8n / Zapier catch-hook
    OUTBOUND_WEBHOOK_SECRET: str = ""  # optional X-Munjiz-Secret header

    @property
    def notion_configured(self) -> bool:
        return bool(self.NOTION_TOKEN.strip()
                    and self.NOTION_DATABASE_ID.strip())

    @property
    def outbound_webhook_configured(self) -> bool:
        return bool(self.OUTBOUND_WEBHOOK_URL.strip())

    # Wave 3 Google integrations (all optional; Docs/Drive/Forms/Tasks go
    # through the Apps Script webhook, Chat is a direct incoming webhook).
    # URLs/secrets here are never returned except the public form/folder
    # links; the Chat webhook URL embeds a key and stays server-side.
    GOOGLE_FORM_URL: str = ""  # published intake-form link (public)
    GOOGLE_DRIVE_FOLDER_URL: str = ""  # shared Drive folder link (public)
    GOOGLE_CHAT_WEBHOOK_URL: str = ""  # incoming webhook (secret-bearing)
    # Shared secret for POST /sync/sheet-edit (Apps Script onEdit trigger);
    # falls back to SYNC_TOKEN when unset.
    SHEET_EDIT_SECRET: str = ""

    @property
    def chat_configured(self) -> bool:
        return bool(self.GOOGLE_CHAT_WEBHOOK_URL.strip())

    @property
    def sheet_edit_secret(self) -> str:
        return (self.SHEET_EDIT_SECRET or self.sync_token).strip()

    # WhatsApp Business Platform (Cloud API). All optional: without
    # TOKEN + PHONE_NUMBER_ID (or with TEST_MODE on) sends are only logged.
    # Sending additionally requires per-recipient opt-in, and free-form
    # text is only allowed within 24h of the recipient's last inbound
    # message — otherwise an approved template is required (Meta rules).
    WHATSAPP_VERIFY_TOKEN: str = ""
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_TEMPLATE_REMINDER: str = "munjiz_reminder"
    WHATSAPP_TEMPLATE_DIGEST: str = "munjiz_daily_digest"
    WHATSAPP_TEST_MODE: bool = True

    @property
    def whatsapp_configured(self) -> bool:
        return bool(self.WHATSAPP_TOKEN.strip()
                    and self.WHATSAPP_PHONE_NUMBER_ID.strip())

    @property
    def admin_emails(self) -> set[str]:
        return {e.strip().lower() for e in self.ADMIN_EMAILS.split(",") if e.strip()}

    @property
    def sync_token(self) -> str:
        return (self.SYNC_TOKEN or self.APPS_SCRIPT_SYNC_TOKEN).strip()

    @property
    def auth_enabled(self) -> bool:
        return bool(self.APP_SECRET.strip())

    @property
    def webhook_configured(self) -> bool:
        return bool(self.APPS_SCRIPT_WEBHOOK_URL.strip() and self.sync_token)

    @property
    def cors_origins(self) -> list[str]:
        extra = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        return LOCAL_CORS_ORIGINS + extra

    @property
    def gemini_model(self) -> str:
        model = (self.GEMINI_MODEL or "").strip() or "gemini-3.5-flash-lite"
        if model.startswith("gemini-2."):  # 2.x is retired for this project
            return "gemini-3.5-flash-lite"
        return model
