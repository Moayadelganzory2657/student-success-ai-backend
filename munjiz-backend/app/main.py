"""مُنجِز API — FastAPI app factory and routes (base /api/v1).

Contract (frontend is built against this exactly; errors carry message_ar):
auth magic-code, dashboard, meetings (+analyze/approve/minutes.pdf), tasks,
people, weekly report (+pdf), reminders, audit, sync, seed, health.
Demo mode: APP_SECRET unset -> auth_enabled=false, endpoints open as a demo
admin. Human-in-the-loop: analysis never sends anything; only approve
creates tasks/decisions and triggers calendar + reminders (best-effort).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Any

import httpx
from fastapi import Body, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (JSONResponse, PlainTextResponse, RedirectResponse,
                               Response)
from pydantic import BaseModel, Field

from app.auth import (Principal, TokenError, is_placeholder_email,
                      issue_token, login_eligibility, normalize_email,
                      normalize_login_code, normalize_role, resolve_role,
                      role_label_ar, verify_token)
from app.commitments import (annotate_drafts, classification_summary,
                             commitment_graph, ensure_evidence,
                             integrations_hub, merge_or_create)
from app.config import CORS_ORIGIN_REGEX, Settings
from app.exports import abstract_payload, publication_xlsx
from app.extractor import analyze_transcript, normalize_priority
from app.gate import COOKIE_NAME, gate_response, serve_app, session_claims
from app.google_wave3 import register_wave3
from app.intelligence import (backup_export, backup_import, calendar_ics,
                              data_quality_payload, evaluation_payload,
                              fix_data_quality, notifications_payload,
                              risk_map, risk_payload, schedule_week_payload,
                              search_payload, simulate_workload,
                              workload_payload)
from app.pdf_reports import minutes_pdf, user_manual_pdf, weekly_pdf
from app.security import SecurityMiddleware, error_response
from app.store import (Store, effective_status, is_overdue, normalize_status,
                       parse_date, public_decision, public_meeting,
                       public_person, public_task)
from app.store import _as_id_list, normalize_recurrence
from app.wave2 import (accept_invites_for, blocked_error_message,
                       emit_outbound, has_dependency_cycle, open_blockers,
                       register_wave2, scan_overdue_events,
                       spawn_next_occurrence, validate_attachment_url)
from app.webhook import (INVALID_CODE_MESSAGE_AR, AppsScriptWebhook,
                         WebhookError)
from app.whatsapp import (WhatsAppError, create_tasks_from_drafts,
                          digest_payload, handle_command, inbox_payload,
                          mask_phone, opt_ins_payload, parse_and_analyze,
                          process_webhook_payload, reminders_payload,
                          send_whatsapp_message, set_opt_in, status_payload,
                          verify_signature)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ApiError(Exception):
    def __init__(self, status: int, detail: str, message_ar: str,
                 code: str = "ERROR") -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail
        self.message_ar, self.code = message_ar, code


def _not_found(what_ar: str) -> ApiError:
    return ApiError(404, f"{what_ar} not found.", f"{what_ar} غير موجود.", "NOT_FOUND")


# ------------------------------------------------------------------ schemas

class RequestCodeIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class VerifyCodeIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=4, max_length=12)


class MeetingIn(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    date: str = ""
    environment: str = Field(default="", max_length=120)
    participants: list[str] = Field(default_factory=list, max_length=100)
    transcript: str = Field(default="", max_length=200_000)


class TaskDraftIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    owner: str = Field(default="", max_length=160)
    due_date: str = ""
    priority: str = "متوسطة"
    environment: str = Field(default="", max_length=120)
    evidence_text: str = Field(default="", max_length=1000)
    sender: str = Field(default="", max_length=160)
    source: str = Field(default="", max_length=80)
    extracted_at: str = ""
    confidence: float | None = None
    is_suggestion: bool = False


class ApproveIn(BaseModel):
    summary: str = Field(default="", max_length=8000)
    decisions: list[str] = Field(default_factory=list, max_length=50)
    tasks: list[TaskDraftIn] = Field(default_factory=list, max_length=100)
    risks: list[str] = Field(default_factory=list, max_length=50)


class TaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=300)
    owner: str = Field(default="", max_length=160)
    due_date: str = ""
    priority: str = "متوسطة"
    environment: str = Field(default="", max_length=120)
    meeting_id: str = ""
    description: str = Field(default="", max_length=2000)
    status: str = "جديدة"
    recurrence: str = ""
    blocked_by: list[str] = Field(default_factory=list, max_length=50)
    parent_task_id: str = Field(default="", max_length=64)
    source: str = Field(default="", max_length=80)
    evidence_text: str = Field(default="", max_length=1000)
    sender: str = Field(default="", max_length=160)
    confidence: float | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list,
                                              max_length=50)


class TaskPatchIn(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    owner: str | None = Field(default=None, max_length=160)
    due_date: str | None = None
    priority: str | None = None
    environment: str | None = Field(default=None, max_length=120)
    status: str | None = None
    description: str | None = Field(default=None, max_length=2000)
    recurrence: str | None = None
    blocked_by: list[str] | None = Field(default=None, max_length=50)
    parent_task_id: str | None = Field(default=None, max_length=64)
    focus_block: dict[str, Any] | None = None


class PersonIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    email: str = Field(default="", max_length=254)
    role: str = "member"
    environment: str = Field(default="", max_length=120)


class RemindersIn(BaseModel):
    test_mode: bool = False
    test_emails: list[str] = Field(default_factory=list, max_length=20)


class SimulateIn(BaseModel):
    task_id: str = Field(min_length=1, max_length=64)
    new_owner: str = Field(default="", max_length=160)
    new_due_date: str = ""


class DataQualityFixIn(BaseModel):
    kind: str = Field(min_length=1, max_length=64)


class TranscribeIn(BaseModel):
    filename: str = Field(default="", max_length=300)
    mime_type: str = Field(default="", max_length=120)
    # ~15 MB decoded audio ≈ 20 MB base64; the route enforces the cap.
    audio_base64: str = Field(min_length=1, max_length=21_500_000)


class WhatsAppParseIn(BaseModel):
    text: str = Field(min_length=1, max_length=500_000)
    source_name: str = Field(default="", max_length=200)
    environment: str = Field(default="", max_length=120)


class WhatsAppDraftIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    owner: str = Field(default="", max_length=160)
    due_date: str = ""
    priority: str = "متوسطة"
    environment: str = Field(default="", max_length=120)
    sender: str = Field(default="", max_length=160)
    snippet: str = Field(default="", max_length=1000)
    evidence_text: str = Field(default="", max_length=1000)
    confidence: float | None = None
    is_suggestion: bool = False


class WhatsAppApproveIn(BaseModel):
    tasks: list[WhatsAppDraftIn] = Field(default_factory=list, max_length=100)


class WhatsAppOptInIn(BaseModel):
    phone: str = Field(min_length=7, max_length=32)
    name: str = Field(default="", max_length=160)
    opted_in: bool = True


class WhatsAppSendIn(BaseModel):
    phone: str = Field(min_length=7, max_length=32)
    text: str = Field(default="", max_length=4096)
    template_name: str = Field(default="", max_length=200)
    template_params: list[str] = Field(default_factory=list, max_length=20)


class WhatsAppCommandIn(BaseModel):
    phone: str = Field(default="", max_length=32)
    sender_name: str = Field(default="", max_length=160)
    text: str = Field(min_length=1, max_length=500)


# ------------------------------------------------------------- computations

def dashboard_payload(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    tasks = [t for t in store.tasks.values()
             if normalize_status(t.get("status")) != "ملغاة"]
    public = [public_task(t, today) for t in tasks]
    done = [t for t in public if t["status"] == "منجزة"]
    overdue = sorted([t for t in public if t["is_overdue"]],
                     key=lambda t: t["due_date"])
    by_status = Counter(t["effective_status"] for t in public)
    kpis = {
        "today": sum(1 for t in public
                     if t["due_date"] == today.isoformat() and t["status"] != "منجزة"),
        "overdue": len(overdue),
        "in_progress": sum(1 for t in public if t["status"] == "قيد التنفيذ"),
        "done": len(done),
        "total": len(public),
        "completion_rate": round(100 * len(done) / len(public), 1) if public else 0.0,
    }

    def grouped(key: str, label: str) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for t in public:
            name = str(t.get(key) or "").strip() or "غير محدد"
            row = groups.setdefault(name, {label: name, "total": 0,
                                           "done": 0, "overdue": 0})
            row["total"] += 1
            row["done"] += 1 if t["status"] == "منجزة" else 0
            row["overdue"] += 1 if t["is_overdue"] else 0
        return sorted(groups.values(), key=lambda r: (-r["overdue"], -r["total"], r[label]))

    upcoming = sorted(
        [t for t in public if t["status"] != "منجزة" and t["due_date"]
         and today.isoformat() <= t["due_date"]
         <= (today + timedelta(days=7)).isoformat()],
        key=lambda t: t["due_date"])[:10]
    return {
        "kpis": kpis,
        "by_status": {s: by_status.get(s, 0) for s in
                      ("جديدة", "قيد التنفيذ", "منجزة", "متأخرة", "ملغاة")},
        "by_person": grouped("owner", "name"),
        "by_environment": grouped("environment", "environment"),
        "upcoming": upcoming,
        "overdue_tasks": overdue[:20],
    }


def weekly_payload(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    dash = dashboard_payload(store, today)
    # Week starting Sunday (regional work week).
    start = today - timedelta(days=(today.weekday() + 1) % 7)
    end = start + timedelta(days=6)
    week_label = f"أسبوع {start.isoformat()} إلى {end.isoformat()}"
    decisions = sorted(store.decisions.values(),
                       key=lambda d: str(d.get("created_at", "")), reverse=True)[:10]
    kpis = dash["kpis"]
    highlights = [
        f"أُنجزت {kpis['done']} من {kpis['total']} مهمة "
        f"(نسبة الإنجاز {kpis['completion_rate']}%).",
    ]
    if kpis["overdue"]:
        highlights.append(f"توجد {kpis['overdue']} مهمة متأخرة تحتاج متابعة أو تصعيدًا.")
    else:
        highlights.append("لا توجد مهام متأخرة هذا الأسبوع.")
    if kpis["today"]:
        highlights.append(f"{kpis['today']} مهمة مستحقة اليوم.")
    if decisions:
        highlights.append(f"أحدث قرار: {decisions[0].get('text', '')}")
    return {
        "week_label": week_label, "kpis": kpis,
        "overdue": dash["overdue_tasks"],
        "decisions_recent": [public_decision(d) for d in decisions],
        "by_person": dash["by_person"],
        "by_environment": dash["by_environment"],
        "highlights_ar": highlights,
    }


# ---------------------------------------------------------------------- app

def create_app(settings: Settings | None = None,
               store: Store | None = None) -> FastAPI:
    settings = settings or Settings()
    if store is None:
        store = Store(webhook=AppsScriptWebhook.from_settings(settings))
    # Offline demo: seed immediately so first paint has the 3 scenarios.
    # With a webhook, lifespan pulls the sheet first, then seeds if empty.
    if store.webhook is None and store.is_empty and settings.SEED_DEMO:
        store.seed_demo()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if store.webhook is not None:
            try:
                store.pull_all()
            except Exception as exc:  # graceful offline demo
                store.last_sync_error = getattr(exc, "message_ar", "") or type(exc).__name__
            if store.is_empty and settings.SEED_DEMO:
                store.seed_demo()
        yield

    production = settings.APP_ENV == "production"
    app = FastAPI(title=settings.APP_NAME, version=settings.APP_VERSION,
                  docs_url=None if production else "/docs",
                  redoc_url=None, openapi_url=None if production else "/openapi.json",
                  lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.local_codes: dict[str, dict[str, Any]] = {}

    app.add_middleware(SecurityMiddleware, settings=settings)
    app.add_middleware(
        CORSMiddleware, allow_origins=settings.cors_origins,
        allow_origin_regex=CORS_ORIGIN_REGEX, allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key",
                       "X-Sheet-Secret"])

    @app.exception_handler(ApiError)
    async def _api_error(_req: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.detail, exc.code, exc.message_ar)

    @app.exception_handler(RequestValidationError)
    async def _validation(_req: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(422, "Validation error.", "VALIDATION_ERROR",
                              "بيانات غير صالحة؛ تحقق من الحقول المدخلة.")

    @app.exception_handler(WhatsAppError)
    async def _whatsapp(_req: Request, exc: WhatsAppError) -> JSONResponse:
        return error_response(exc.status, exc.detail, exc.code, exc.message_ar)

    @app.exception_handler(WebhookError)
    async def _webhook(_req: Request, exc: WebhookError) -> JSONResponse:
        return error_response(exc.status_code, exc.message,
                              "WEBHOOK_ERROR", exc.message_ar)

    @app.exception_handler(Exception)
    async def _unhandled(_req: Request, exc: Exception) -> JSONResponse:
        return error_response(500, "Internal server error.", "INTERNAL_ERROR",
                              "حدث خطأ داخلي غير متوقع؛ حاول مرة أخرى.")

    # ------------------------------------------------------------ auth deps
    def principal(request: Request) -> Principal:
        if not settings.auth_enabled:
            return Principal.demo()
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else "" or request.cookies.get(COOKIE_NAME, "")
        if not token:
            raise ApiError(401, "Missing bearer token.",
                           "سجّل الدخول أولًا للمتابعة.", "UNAUTHORIZED")
        try:
            return Principal.from_claims(verify_token(settings.APP_SECRET, token))
        except TokenError as exc:
            raise ApiError(401, str(exc),
                           "انتهت الجلسة أو الرمز غير صالح؛ سجّل الدخول مجددًا.",
                           "UNAUTHORIZED") from exc

    def writer(user: Principal = Depends(principal)) -> Principal:
        if not user.can_write:
            raise ApiError(403, "Viewer role is read-only.",
                           "دور المراقب للاطلاع فقط ولا يمكنه التعديل.", "FORBIDDEN")
        return user

    def admin(user: Principal = Depends(principal)) -> Principal:
        if not user.is_admin:
            raise ApiError(403, "Admin role required.",
                           "هذا الإجراء متاح للإدارة فقط.", "FORBIDDEN")
        return user

    def audit(user: Principal, action: str, target: str = "",
              details: str = "") -> None:
        store.audit(actor=user.email, role=user.role, action=action,
                    target=target, details=details)

    # --------------------------------------------------------------- health
    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        # Public + minimal by design: no counts/config/emails leak to
        # anyone who has the link. Details live behind login below.
        return {"ok": True, "status": "ok", "service": "munjiz",
                "name_ar": "مُنجِز",
                "tagline_ar": "نظام إدارة الالتزامات والقرارات"}

    @app.get("/api/v1/system/status")
    async def system_status(user: Principal = Depends(principal)
                            ) -> dict[str, Any]:
        """Authenticated status for Settings/Google pages (clean cards)."""
        webhook = store.webhook is not None
        return {
            "ok": True, "status": "ok", "service": "munjiz",
            "name_ar": "مُنجِز",
            "tagline_ar": "نظام إدارة الالتزامات والقرارات",
            "version": settings.APP_VERSION,
            "auth_enabled": settings.auth_enabled,
            "demo_mode": not settings.auth_enabled,
            "invite_only": True,
            "webhook_configured": webhook,
            "sheet_connected": webhook,
            "notion_configured": settings.notion_configured,
            "outbound_webhook_configured":
                settings.outbound_webhook_configured,
            "gemini_configured": bool(settings.GEMINI_API_KEY.strip()),
            "gemini_model": settings.gemini_model,
            "counts": {"meetings": len(store.meetings),
                       "tasks": len(store.tasks),
                       "people": len(store.people),
                       "decisions": len(store.decisions)},
            "last_sync_at": store.last_sync_at,
            "last_sync_error": store.last_sync_error,
            "message_ar": "الخدمة تعمل." if settings.auth_enabled else
                          "الخدمة تعمل في الوضع التجريبي (تسجيل الدخول معطّل).",
        }

    @app.get("/")
    async def root(request: Request) -> Response:
        # Private gate: public link shows only a generic closed page.
        if settings.auth_enabled and session_claims(request, settings.APP_SECRET):
            return RedirectResponse("/app", status_code=303)
        return gate_response()

    @app.get("/app")
    async def app_index(request: Request) -> Response:
        return serve_app(request, settings.APP_SECRET, settings.auth_enabled)

    @app.get("/app/{subpath:path}")
    async def app_assets(request: Request, subpath: str) -> Response:
        return serve_app(request, settings.APP_SECRET,
                         settings.auth_enabled, subpath)

    @app.post("/api/v1/auth/logout")
    async def logout() -> JSONResponse:
        resp = JSONResponse({"ok": True, "message_ar": "تم تسجيل الخروج."})
        resp.delete_cookie(COOKIE_NAME, path="/", httponly=True,
                           secure=True, samesite="lax")
        return resp

    # ----------------------------------------------------------------- auth
    @app.post("/api/v1/auth/request-code")
    async def request_code(body: RequestCodeIn) -> dict[str, Any]:
        email = normalize_email(body.email)
        if not EMAIL_RE.match(email):
            raise ApiError(422, "Invalid email.", "أدخل بريدًا إلكترونيًا صحيحًا.",
                           "VALIDATION_ERROR")
        if not settings.auth_enabled:
            return {"sent": False, "demo": True,
                    "message_ar": "الوضع التجريبي مفعّل: الدخول مفتوح دون رمز تحقق."}
        generic = {"sent": True,
                   "message_ar": "الدخول بالدعوة فقط: إذا كان بريدك مدعوًا أو "
                                 "مسجلًا فسيصلك رمز تحقق من 6 أرقام."}
        if is_placeholder_email(email):
            return generic  # seed/demo addresses never receive codes
        is_admin = email in settings.admin_emails
        if store.webhook is not None:
            # Generic response either way (no account enumeration); Code.gs
            # is authoritative for the sheet: it only emails admins,
            # people-sheet members with real emails, or pending invites.
            store.webhook.call("send_login_code", email=email, is_admin=is_admin)
            return generic
        if settings.LOGIN_CODE_DEV_MODE and settings.APP_ENV != "production":
            if login_eligibility(email, settings.admin_emails,
                                 store.people.values(),
                                 store.invites.values()) is None:
                return generic  # unknown email: no code, no account
            code = f"{secrets.randbelow(1_000_000):06d}"
            app.state.local_codes[email] = {
                "hash": hashlib.sha256(code.encode()).hexdigest(),
                "exp": time.time() + 600, "attempts": 0}
            return {"sent": True, "dev_code": code,
                    "message_ar": "وضع التطوير المحلي: رمز التحقق ظاهر في الاستجابة."}
        raise ApiError(503, "Login email is not configured.",
                       "إرسال رمز الدخول غير مهيأ بعد (اربط Apps Script أولًا).",
                       "AUTH_NOT_CONFIGURED")

    @app.post("/api/v1/auth/verify-code")
    async def verify_code(body: VerifyCodeIn) -> dict[str, Any]:
        email = normalize_email(body.email)
        if not settings.auth_enabled:
            if email:
                accept_invites_for(store, email)
            user = Principal.demo()
            return {"token": "demo", "demo": True,
                    "user": {**user.public_user(), "email": email or user.email}}
        code = normalize_login_code(body.code)
        if is_placeholder_email(email):
            raise ApiError(401, "Invalid or expired code.",
                           INVALID_CODE_MESSAGE_AR, "INVALID_CODE")
        person: dict[str, Any] | None = None
        sheet_invite: dict[str, Any] | None = None
        if store.webhook is not None:
            try:
                result = store.webhook.call(
                    "verify_login_code", email=email, code=code,
                    is_admin=email in settings.admin_emails)
            except WebhookError as exc:
                if ("invalid_code" in exc.error_code
                        or "expired" in exc.error_code
                        or "invalid_code" in exc.message
                        or "expired" in exc.message):
                    raise ApiError(401, "Invalid or expired code.",
                                   INVALID_CODE_MESSAGE_AR,
                                   "INVALID_CODE") from exc
                raise
            if not result.get("valid"):
                raise ApiError(401, "Invalid or expired code.",
                               INVALID_CODE_MESSAGE_AR,
                               "INVALID_CODE")
            person = result.get("person") or {}
            sheet_invite = result.get("invite") or None
        elif settings.LOGIN_CODE_DEV_MODE and settings.APP_ENV != "production":
            record = app.state.local_codes.get(email)
            ok = bool(record and record["exp"] > time.time()
                      and record["attempts"] < 5 and hmac.compare_digest(
                          record["hash"],
                          hashlib.sha256(code.encode()).hexdigest()))
            if record:
                record["attempts"] += 1
            if not ok:
                raise ApiError(401, "Invalid or expired code.",
                               INVALID_CODE_MESSAGE_AR,
                               "INVALID_CODE")
            app.state.local_codes.pop(email, None)
            person = store.find_person_by_email(email) or {}
        else:
            raise ApiError(503, "Login email is not configured.",
                           "تسجيل الدخول غير مهيأ بعد (اربط Apps Script أولًا).",
                           "AUTH_NOT_CONFIGURED")
        # Invite-only, enforced again here even with a valid code: admin,
        # known member, pending invite, or Code.gs confirming a sheet
        # member/invite. Unknown emails never get a token or an account.
        eligible = login_eligibility(email, settings.admin_emails,
                                     store.people.values(),
                                     store.invites.values())
        if eligible is None and not (sheet_invite or (person or {}).get("name")):
            raise ApiError(401, "Invalid or expired code.",
                           INVALID_CODE_MESSAGE_AR, "INVALID_CODE")
        accepted_invite = accept_invites_for(store, email) or sheet_invite
        local = store.find_person_by_email(email) or {}
        name = str(person.get("name") or local.get("name") or "").strip()
        environment = str(person.get("environment")
                          or local.get("environment")
                          or (accepted_invite or {}).get("environment")
                          or "").strip()
        role = resolve_role(
            email,
            person.get("role") or local.get("role")
            or (accepted_invite or {}).get("role"),
            settings.admin_emails)
        if accepted_invite and not name:
            name = email.split("@")[0]
        if name:
            store.add_person({"name": name, "email": email, "role": role,
                              "environment": environment}, write_through=False)
        token = issue_token(settings.APP_SECRET, email=email, role=role,
                            name=name, environment=environment)
        user = Principal(email=email, name=name, role=role, environment=environment)
        audit(user, "تسجيل دخول", email, f"الدور: {role_label_ar(role)}")
        resp = JSONResponse({"token": token, "user": user.public_user()})
        resp.set_cookie(COOKIE_NAME, token, max_age=12 * 60 * 60, path="/",
                        httponly=True, secure=True, samesite="lax")
        return resp

    # ------------------------------------------------------------ dashboard
    @app.get("/api/v1/dashboard")
    async def dashboard(user: Principal = Depends(principal)) -> dict[str, Any]:
        return dashboard_payload(store)

    # ------------------------------------------------------------- meetings
    @app.get("/api/v1/meetings")
    async def list_meetings(user: Principal = Depends(principal)) -> dict[str, Any]:
        meetings = sorted(store.meetings.values(),
                          key=lambda m: (str(m.get("date", "")), str(m.get("id", ""))),
                          reverse=True)
        return {"meetings": [public_meeting(m) for m in meetings]}

    @app.post("/api/v1/meetings", status_code=201)
    async def create_meeting(body: MeetingIn,
                             user: Principal = Depends(writer)) -> dict[str, Any]:
        meeting_date = parse_date(body.date) or date.today()
        with store.lock:
            meeting = {
                "id": store.next_meeting_id(), "title": body.title.strip(),
                "date": meeting_date.isoformat(),
                "environment": body.environment.strip(),
                "participants": [p.strip() for p in body.participants if p.strip()],
                "transcript": body.transcript, "summary": "", "decisions": [],
                "risks": [], "status": "مسودة", "ai_used": False, "model": "",
                "proposed_tasks": [], "created_at": date.today().isoformat(),
                "updated_at": date.today().isoformat(), "approved_at": "",
            }
            store.meetings[meeting["id"]] = meeting
        store.push_meetings([meeting])
        audit(user, "إنشاء اجتماع", meeting["id"], meeting["title"])
        return public_meeting(meeting)

    def get_meeting_or_404(meeting_id: str) -> dict[str, Any]:
        meeting = store.meetings.get(meeting_id)
        if meeting is None:
            raise _not_found("الاجتماع")
        return meeting

    @app.get("/api/v1/meetings/{meeting_id}")
    async def get_meeting(meeting_id: str,
                          user: Principal = Depends(principal)) -> dict[str, Any]:
        return public_meeting(get_meeting_or_404(meeting_id))

    @app.post("/api/v1/meetings/{meeting_id}/analyze")
    async def analyze_meeting(meeting_id: str,
                              user: Principal = Depends(writer)) -> dict[str, Any]:
        meeting = get_meeting_or_404(meeting_id)
        if not str(meeting.get("transcript") or "").strip():
            raise ApiError(422, "Meeting transcript is empty.",
                           "نص الاجتماع فارغ؛ أضف النص قبل التحليل.",
                           "VALIDATION_ERROR")
        result = analyze_transcript(
            settings, meeting["transcript"],
            meeting_date=parse_date(meeting.get("date")) or date.today(),
            participants=list(meeting.get("participants") or []),
            environment=str(meeting.get("environment") or ""),
            source="اجتماع")
        annotate_drafts(result["tasks"], list(store.tasks.values()))
        result["classification_summary"] = classification_summary(
            result["tasks"])
        with store.lock:
            meeting["summary"] = result["summary"]
            meeting["decisions"] = result["decisions"]
            meeting["risks"] = result["risks"]
            meeting["proposed_tasks"] = result["tasks"]
            meeting["ai_used"] = result["ai_used"]
            meeting["model"] = result["model"]
            meeting["updated_at"] = date.today().isoformat()
        store.push_meetings([meeting])
        audit(user, "تحليل اجتماع", meeting_id,
              f"مهام مقترحة: {len(result['tasks'])}، قرارات: "
              f"{len(result['decisions'])}، ذكاء اصطناعي: "
              f"{'نعم' if result['ai_used'] else 'بديل حتمي'}")
        return {"meeting_id": meeting_id, **result}

    @app.post("/api/v1/meetings/{meeting_id}/approve")
    async def approve_meeting(meeting_id: str, body: ApproveIn,
                              user: Principal = Depends(writer)) -> dict[str, Any]:
        meeting = get_meeting_or_404(meeting_id)
        summary = body.summary.strip() or str(meeting.get("summary") or "")
        decisions = [d.strip() for d in body.decisions if d.strip()] \
            or list(meeting.get("decisions") or [])
        risks = [r.strip() for r in body.risks if r.strip()] \
            or list(meeting.get("risks") or [])
        drafts = body.tasks or [TaskDraftIn(**t) for t in
                                meeting.get("proposed_tasks") or []]
        created_tasks: list[dict[str, Any]] = []
        merged_tasks: list[dict[str, Any]] = []
        conflict_tasks: list[dict[str, Any]] = []
        created_decisions: list[dict[str, Any]] = []
        with store.lock:
            for draft in drafts:
                title = draft.title.strip()
                if not title:
                    continue
                parsed_due = parse_date(draft.due_date)
                task = {
                    "id": "", "meeting_id": meeting_id,
                    "title": title, "owner": draft.owner.strip(),
                    # Never invent a deadline: empty stays empty.
                    "due_date": parsed_due.isoformat() if parsed_due else "",
                    "priority": normalize_priority(draft.priority),
                    "status": "جديدة",
                    "environment": draft.environment.strip()
                    or str(meeting.get("environment") or ""),
                    "description": "", "calendar_event_id": "",
                    "created_at": date.today().isoformat(),
                    "updated_at": date.today().isoformat(), "completed_at": "",
                    "recurrence": "", "blocked_by": [], "parent_task_id": "",
                    "focus_block": None,
                    "source": draft.source.strip() or "اجتماع",
                    "evidence_text": draft.evidence_text.strip(),
                    "sender": draft.sender.strip(),
                    "extracted_at": draft.extracted_at.strip()
                    or date.today().isoformat(),
                    "confidence": draft.confidence,
                    "approval_status": "معتمد",
                    "is_suggestion": draft.is_suggestion,
                    "attachments": [], "comments": [], "activity": [],
                    "next_occurrence_id": "",
                }
                result_task, outcome = merge_or_create(store, task)
                if outcome == "created":
                    created_tasks.append(result_task)
                elif outcome == "merged":
                    if result_task not in merged_tasks:
                        merged_tasks.append(result_task)
                else:
                    if result_task not in conflict_tasks:
                        conflict_tasks.append(result_task)
            existing_decisions = {d.get("text") for d in store.decisions.values()
                                  if d.get("meeting_id") == meeting_id}
            for text in decisions:
                if text in existing_decisions:
                    continue
                decision = {"id": store.next_decision_id(),
                            "meeting_id": meeting_id, "text": text,
                            "status": "معتمد",
                            "created_at": date.today().isoformat()}
                store.decisions[decision["id"]] = decision
                created_decisions.append(decision)
            meeting.update({"summary": summary, "decisions": decisions,
                            "risks": risks, "status": "معتمد",
                            "approved_at": date.today().isoformat(),
                            "updated_at": date.today().isoformat()})
        store.push_meetings([meeting])
        if merged_tasks or conflict_tasks:
            store.push_tasks(merged_tasks + conflict_tasks)
        if created_tasks:
            store.push_tasks(created_tasks)
            for _task in created_tasks:
                store.log_activity(_task, "إنشاء مهمة", user.name or user.email,
                                   f"من اجتماع {meeting_id}")
                emit_outbound(store, settings, "task.created", _task)
        if created_decisions:
            store.push_decisions(created_decisions)
        calendar: dict[str, Any] = {"created": 0, "skipped": True}
        reminders: dict[str, Any] = {"sent": 0, "skipped": True}
        if store.webhook is not None and created_tasks:
            payload_tasks = [_task_with_owner_email(store, t) for t in created_tasks]
            try:
                calendar = store.webhook.call("create_calendar_events",
                                              tasks=payload_tasks)
            except Exception:
                calendar = {"created": 0, "error": True}
            try:
                reminders = store.webhook.call(
                    "send_reminders", tasks=payload_tasks,
                    people=[public_person(p) for p in store.people.values()],
                    test_mode=False, test_emails=[], kind="assignment")
            except Exception:
                reminders = {"sent": 0, "error": True}
        audit(user, "اعتماد اجتماع", meeting_id,
              f"مهام منشأة: {len(created_tasks)}، مدموجة: "
              f"{len(merged_tasks)}، متعارضة: {len(conflict_tasks)}، "
              f"قرارات: {len(created_decisions)}")
        return {**public_meeting(meeting),
                "tasks": [public_task(t) for t in created_tasks],
                "merged_tasks": [public_task(t) for t in merged_tasks],
                "conflict_tasks": [public_task(t) for t in conflict_tasks],
                "decisions_created": [public_decision(d) for d in created_decisions],
                "calendar": calendar, "reminders": reminders,
                "message_ar": "اعتُمد الاجتماع وأُنشئت المهام والقرارات."}

    @app.get("/api/v1/meetings/{meeting_id}/minutes.pdf")
    async def meeting_minutes_pdf(meeting_id: str,
                                  user: Principal = Depends(principal)) -> Response:
        meeting = get_meeting_or_404(meeting_id)
        tasks = [public_task(t) for t in sorted(
            (t for t in store.tasks.values() if t.get("meeting_id") == meeting_id),
            key=lambda t: str(t.get("id", "")))]
        if not tasks and meeting.get("proposed_tasks"):
            tasks = [{**t, "id": "—", "status": "جديدة",
                      "effective_status": "جديدة", "is_overdue": False}
                     for t in meeting["proposed_tasks"]]
        pdf, report_no = minutes_pdf(public_meeting(meeting), tasks)
        audit(user, "تصدير محضر PDF", meeting_id, report_no)
        return Response(content=pdf, media_type="application/pdf", headers={
            "Content-Disposition":
                f'attachment; filename="munjiz-minutes-{meeting_id}.pdf"',
            "X-Report-Number": report_no})

    # ---------------------------------------------------------------- tasks
    @app.get("/api/v1/tasks")
    async def list_tasks(status: str = "", owner: str = "",
                         environment: str = "", q: str = "",
                         user: Principal = Depends(principal)) -> dict[str, Any]:
        today = date.today()
        risks = risk_map(store, today)  # additive risk_score/risk_level
        out = []
        for task in store.tasks.values():
            pub = public_task(task, today)
            pub.update(risks.get(str(task.get("id", "")),
                                 {"risk_score": 0, "risk_level": "منخفضة"}))
            if status and status not in (pub["status"], pub["effective_status"],
                                         normalize_status(status)):
                continue
            if owner and owner.strip() not in pub["owner"]:
                continue
            if environment and environment.strip() != pub["environment"]:
                continue
            if q and q.strip() not in f"{pub['title']} {pub['owner']} {pub['id']}":
                continue
            out.append(pub)
        out.sort(key=lambda t: (t["due_date"] or "9999-12-31", t["id"]))
        return {"tasks": out}

    @app.post("/api/v1/tasks", status_code=201)
    async def create_task(body: TaskIn,
                          user: Principal = Depends(writer)) -> dict[str, Any]:
        blocked_by = _as_id_list(body.blocked_by)
        unknown = [b for b in blocked_by if b not in store.tasks]
        if unknown:
            raise ApiError(422, "Unknown blocked_by task.",
                           f"مهام حاجبة غير موجودة: {'، '.join(unknown)}.",
                           "VALIDATION_ERROR")
        attachments = []
        for raw in body.attachments:
            validated = validate_attachment_url(str(raw.get("url") or ""))
            if validated is None:
                raise ApiError(422, "Attachment URL must be HTTPS.",
                               "روابط المرفقات يجب أن تكون HTTPS صالحة.",
                               "VALIDATION_ERROR")
            attachments.append({**validated,
                                "label": str(raw.get("label") or validated["kind"])})
        parsed_due = parse_date(body.due_date)
        task = {
            "id": "", "meeting_id": body.meeting_id.strip(),
            "title": body.title.strip(), "owner": body.owner.strip(),
            # Never invent a deadline: empty stays empty.
            "due_date": parsed_due.isoformat() if parsed_due else "",
            "priority": normalize_priority(body.priority),
            "status": normalize_status(body.status),
            "environment": body.environment.strip(),
            "description": body.description.strip(), "calendar_event_id": "",
            "created_at": date.today().isoformat(),
            "updated_at": date.today().isoformat(),
            "completed_at": date.today().isoformat()
            if normalize_status(body.status) == "منجزة" else "",
            "recurrence": normalize_recurrence(body.recurrence),
            "blocked_by": blocked_by,
            "parent_task_id": body.parent_task_id.strip(),
            "focus_block": None,
            "source": body.source.strip() or "يدوي",
            "evidence_text": body.evidence_text.strip()
            or body.description.strip() or body.title.strip(),
            "sender": body.sender.strip() or (user.name or user.email),
            "extracted_at": date.today().isoformat(),
            "confidence": body.confidence,
            "approval_status": "معتمد",
            "attachments": attachments, "comments": [], "activity": [],
            "next_occurrence_id": "",
        }
        # Dedup across sources: a duplicate merges sources, a conflicting
        # owner/deadline is recorded for human choice (see commitments).
        task, outcome = merge_or_create(store, task)
        if outcome != "created":
            store.log_activity(
                task, "دمج مصدر مكرر" if outcome == "merged"
                else "تعارض بانتظار اختيار بشري",
                user.name or user.email, task["title"])
            store.push_tasks([task])
            audit(user, "دمج مهمة مكررة" if outcome == "merged"
                  else "تعارض مهمة", task["id"], task["title"])
            result = public_task(task)
            result["dedup_outcome"] = outcome
            result["message_ar"] = (
                "هذه المهمة موجودة؛ دُمج مصدرها الجديد فيها دون تكرار."
                if outcome == "merged" else
                "توجد مهمة بنفس العنوان بمسؤول أو موعد مختلف؛ سُجّل "
                "التعارض لاختيارك ولم يُستبدل شيء.")
            return result
        store.log_activity(task, "إنشاء مهمة", user.name or user.email,
                           task["title"])
        store.push_tasks([task])
        emit_outbound(store, settings, "task.created", task)
        audit(user, "إنشاء مهمة", task["id"], task["title"])
        return public_task(task)

    @app.patch("/api/v1/tasks/{task_id}")
    async def patch_task(task_id: str, body: TaskPatchIn,
                         user: Principal = Depends(writer)) -> dict[str, Any]:
        task = store.tasks.get(task_id)
        if task is None:
            raise _not_found("المهمة")
        old_status = normalize_status(task.get("status"))
        if body.blocked_by is not None:
            blocked_by = _as_id_list(body.blocked_by)
            if task_id in blocked_by:
                raise ApiError(422, "Task cannot block itself.",
                               "لا يمكن أن تحجب المهمة نفسها.",
                               "VALIDATION_ERROR")
            unknown = [b for b in blocked_by if b not in store.tasks]
            if unknown:
                raise ApiError(422, "Unknown blocked_by task.",
                               f"مهام حاجبة غير موجودة: {'، '.join(unknown)}.",
                               "VALIDATION_ERROR")
            if has_dependency_cycle(store, task_id, blocked_by):
                raise ApiError(422, "Dependency cycle.",
                               "تبعية دائرية: سلسلة الحجب تعود إلى المهمة "
                               "نفسها.", "VALIDATION_ERROR")
        if body.status is not None and \
                normalize_status(body.status) == "منجزة" and \
                old_status != "منجزة":
            blockers = open_blockers(store, {
                **task,
                "blocked_by": body.blocked_by
                if body.blocked_by is not None else task.get("blocked_by")})
            if blockers:
                raise ApiError(409, "Task is blocked.",
                               blocked_error_message(blockers), "BLOCKED")
        with store.lock:
            if body.title is not None and body.title.strip():
                task["title"] = body.title.strip()
            if body.owner is not None:
                task["owner"] = body.owner.strip()
            if body.due_date is not None:
                parsed = parse_date(body.due_date)
                if parsed is None and body.due_date.strip():
                    raise ApiError(422, "Invalid due_date.",
                                   "تاريخ الاستحقاق غير صالح (YYYY-MM-DD).",
                                   "VALIDATION_ERROR")
                task["due_date"] = parsed.isoformat() if parsed else ""
            if body.priority is not None:
                task["priority"] = normalize_priority(body.priority)
            if body.environment is not None:
                task["environment"] = body.environment.strip()
            if body.description is not None:
                task["description"] = body.description.strip()
            if body.status is not None:
                task["status"] = normalize_status(body.status)
                task["completed_at"] = (date.today().isoformat()
                                        if task["status"] == "منجزة" else "")
            if body.recurrence is not None:
                task["recurrence"] = normalize_recurrence(body.recurrence)
            if body.blocked_by is not None:
                task["blocked_by"] = _as_id_list(body.blocked_by)
            if body.parent_task_id is not None:
                task["parent_task_id"] = body.parent_task_id.strip()
            if body.focus_block is not None:
                task["focus_block"] = body.focus_block or None
            task["updated_at"] = date.today().isoformat()
        next_occurrence = None
        if normalize_status(task.get("status")) == "منجزة" and \
                old_status != "منجزة":
            store.log_activity(task, "إنجاز مهمة", user.name or user.email)
            next_occurrence = spawn_next_occurrence(store, settings, task)
            emit_outbound(store, settings, "task.completed", task)
        elif body.status is not None and \
                normalize_status(body.status) != old_status:
            store.log_activity(task, "تغيير حالة", user.name or user.email,
                               f"{old_status} ← {task['status']}")
        store.push_tasks([task])
        if body.status is not None and normalize_status(body.status) != old_status:
            audit(user, "تغيير حالة مهمة", task_id,
                  f"{old_status} ← {task['status']}")
        result = public_task(task)
        if next_occurrence is not None:
            result["next_occurrence"] = public_task(next_occurrence)
        return result

    @app.delete("/api/v1/tasks/{task_id}")
    async def delete_task(task_id: str,
                          user: Principal = Depends(admin)) -> dict[str, Any]:
        with store.lock:
            removed = store.tasks.pop(task_id, None)
        if removed is None:
            raise _not_found("المهمة")
        if store.webhook is not None:
            try:
                store.webhook.call("delete_task", task_id=task_id)
            except Exception:
                pass
        audit(user, "حذف مهمة", task_id, str(removed.get("title", "")))
        return {"deleted": True, "id": task_id, "message_ar": "حُذفت المهمة."}

    # --------------------------------------------------------------- people
    @app.get("/api/v1/people")
    async def list_people(user: Principal = Depends(principal)) -> dict[str, Any]:
        today = date.today()
        stats: dict[str, dict[str, int]] = {}
        for task in store.tasks.values():
            if normalize_status(task.get("status")) == "ملغاة":
                continue
            row = stats.setdefault(str(task.get("owner") or ""),
                                   {"total": 0, "done": 0, "overdue": 0})
            row["total"] += 1
            row["done"] += 1 if normalize_status(task.get("status")) == "منجزة" else 0
            row["overdue"] += 1 if is_overdue(task, today) else 0
        people = []
        for person in sorted(store.people.values(),
                             key=lambda p: str(p.get("name", ""))):
            pub = public_person(person)
            pub.update(stats.get(pub["name"], {"total": 0, "done": 0, "overdue": 0}))
            people.append(pub)
        return {"people": people}

    @app.post("/api/v1/people", status_code=201)
    async def create_person(body: PersonIn,
                            user: Principal = Depends(writer)) -> dict[str, Any]:
        email = normalize_email(body.email)
        if email and not EMAIL_RE.match(email):
            raise ApiError(422, "Invalid email.", "أدخل بريدًا إلكترونيًا صحيحًا.",
                           "VALIDATION_ERROR")
        record = store.add_person({
            "name": body.name.strip(), "email": email,
            "role": normalize_role(body.role),
            "environment": body.environment.strip()})
        audit(user, "إضافة شخص", email or record["name"],
              f"{record['name']} — {role_label_ar(record['role'])}")
        return {**public_person(record), "total": 0, "done": 0, "overdue": 0}

    # -------------------------------------------------------------- reports
    @app.get("/api/v1/reports/weekly")
    async def weekly_report(user: Principal = Depends(principal)) -> dict[str, Any]:
        return weekly_payload(store)

    @app.get("/api/v1/reports/weekly.pdf")
    async def weekly_report_pdf(user: Principal = Depends(principal)) -> Response:
        pdf, report_no = weekly_pdf(weekly_payload(store))
        audit(user, "تصدير تقرير أسبوعي PDF", report_no)
        return Response(content=pdf, media_type="application/pdf", headers={
            "Content-Disposition": 'attachment; filename="munjiz-weekly.pdf"',
            "X-Report-Number": report_no})

    # ------------------------------------------------------------ reminders
    @app.post("/api/v1/reminders/send")
    async def send_reminders(body: RemindersIn,
                             user: Principal = Depends(writer)) -> dict[str, Any]:
        scan_overdue_events(store, settings)
        today = date.today()
        horizon = (today + timedelta(days=3)).isoformat()
        due = [t for t in store.tasks.values()
               if normalize_status(t.get("status")) not in ("منجزة", "ملغاة")
               and t.get("due_date") and str(t["due_date"]) <= horizon]
        payload_tasks = [_task_with_owner_email(store, t) for t in due]
        if store.webhook is None:
            audit(user, "إرسال تذكيرات (تجريبي)", "",
                  f"مهام مستحقة قريبًا/متأخرة: {len(due)}")
            return {"sent": 0, "demo": True, "tasks_considered": len(due),
                    "message_ar": "الوضع التجريبي: لا بريد يُرسل دون ربط "
                                  "Apps Script، لكن التذكيرات جاهزة للإرسال."}
        result = store.webhook.call(
            "send_reminders", tasks=payload_tasks,
            people=[public_person(p) for p in store.people.values()],
            test_mode=body.test_mode,
            test_emails=[normalize_email(e) for e in body.test_emails if e.strip()],
            kind="reminder")
        audit(user, "إرسال تذكيرات", "",
              f"أُرسل: {result.get('sent', 0)}، وضع اختبار: {body.test_mode}")
        return {**result, "tasks_considered": len(due),
                "message_ar": result.get("message_ar") or "أُرسلت التذكيرات."}

    # -------------------------------------------------------- audit / sync
    @app.get("/api/v1/audit")
    async def get_audit(limit: int = 200,
                        user: Principal = Depends(admin)) -> dict[str, Any]:
        entries = list(reversed(store.audit_entries))[:max(1, min(limit, 1000))]
        return {"entries": entries}

    @app.post("/api/v1/sync")
    async def sync(user: Principal = Depends(admin)) -> dict[str, Any]:
        if store.webhook is None:
            return {"synced": False, "demo": True,
                    "message_ar": "لا مزامنة في الوضع التجريبي؛ اربط Apps Script "
                                  "للمزامنة مع Google Sheets."}
        pulled = store.pull_all()
        pushed = store.push_all()
        audit(user, "مزامنة يدوية", "", f"سحب: {pulled}، دفع: {pushed}")
        return {"synced": True, "pulled": pulled, "pushed": pushed,
                "message_ar": "اكتملت المزامنة مع Google Sheets."}

    @app.post("/api/v1/seed/demo")
    async def seed_demo(user: Principal = Depends(admin)) -> dict[str, Any]:
        counts = store.seed_demo(force=True)
        pushed = store.push_all() if store.webhook is not None else {}
        audit(user, "تحميل بيانات تجريبية", "", str(counts))
        return {"seeded": True, "counts": counts, "pushed": pushed,
                "message_ar": "حُمّلت سيناريوهات العرض الثلاثة (تعليم/مبيعات/حكومي)."}

    # ------------------------------------------- intelligence (evaluation…)
    @app.get("/api/v1/evaluation")
    async def evaluation(user: Principal = Depends(principal)) -> dict[str, Any]:
        return evaluation_payload(settings)

    @app.get("/api/v1/commitments/graph")
    async def commitments_graph(user: Principal = Depends(principal)
                                ) -> dict[str, Any]:
        return commitment_graph(store)

    @app.get("/api/v1/integrations/hub")
    async def integrations_hub_route(user: Principal = Depends(principal)
                                     ) -> dict[str, Any]:
        return integrations_hub(store, settings)

    @app.get("/api/v1/workload")
    async def workload(user: Principal = Depends(principal)) -> dict[str, Any]:
        return workload_payload(store)

    @app.post("/api/v1/workload/simulate")
    async def workload_simulate(body: SimulateIn,
                                user: Principal = Depends(principal)
                                ) -> dict[str, Any]:
        try:
            result = simulate_workload(store, body.task_id, body.new_owner,
                                       body.new_due_date)
        except ValueError as exc:
            raise ApiError(422, "Invalid simulate payload.", str(exc),
                           "VALIDATION_ERROR") from exc
        if result is None:
            raise _not_found("المهمة")
        return result

    @app.get("/api/v1/tasks/risk")
    async def tasks_risk(user: Principal = Depends(principal)) -> dict[str, Any]:
        return risk_payload(store)

    @app.get("/api/v1/schedule/week")
    async def schedule_week(user: Principal = Depends(principal)) -> dict[str, Any]:
        return schedule_week_payload(store)

    @app.get("/api/v1/schedule/calendar.ics")
    async def schedule_calendar(focus: int = 0,
                                user: Principal = Depends(principal)) -> Response:
        return Response(
            content=calendar_ics(store, focus=bool(focus)),
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition":
                     'attachment; filename="munjiz-calendar.ics"'})

    @app.get("/api/v1/notifications")
    async def notifications(user: Principal = Depends(principal)) -> dict[str, Any]:
        return notifications_payload(store)

    @app.get("/api/v1/docs/user-manual.pdf")
    async def user_manual(user: Principal = Depends(principal)) -> Response:
        pdf, report_no = user_manual_pdf()
        return Response(content=pdf, media_type="application/pdf", headers={
            "Content-Disposition":
                'attachment; filename="munjiz-user-manual.pdf"',
            "X-Report-Number": report_no})

    @app.get("/api/v1/export/publication.xlsx")
    async def export_publication(user: Principal = Depends(principal)) -> Response:
        return Response(
            content=publication_xlsx(store, settings),
            media_type=("application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet"),
            headers={"Content-Disposition":
                     'attachment; filename="munjiz-publication.xlsx"'})

    @app.post("/api/v1/export/abstract")
    async def export_abstract(body: dict[str, Any] | None = Body(default=None),
                              user: Principal = Depends(principal)
                              ) -> dict[str, Any]:
        return abstract_payload(store, settings)

    # ------------------------------------------------- admin demo / backup
    @app.post("/api/v1/demo/reset")
    async def demo_reset(user: Principal = Depends(admin)) -> dict[str, Any]:
        counts = store.seed_demo(force=True)
        pushed = store.push_all() if store.webhook is not None else {}
        audit(user, "إعادة البيانات التجريبية", "", str(counts))
        return {"seeded": True, "reset": True, "counts": counts,
                "pushed": pushed,
                "message_ar": "أُعيدت سيناريوهات العرض الثلاثة إلى حالتها "
                              "الأصلية (تعليم/مبيعات/حكومي)."}

    @app.get("/api/v1/backup/export")
    async def backup_export_route(user: Principal = Depends(admin)) -> dict[str, Any]:
        payload = backup_export(store)
        audit(user, "تصدير نسخة احتياطية", "",
              f"اجتماعات: {len(payload['meetings'])}، "
              f"مهام: {len(payload['tasks'])}")
        return payload

    @app.post("/api/v1/backup/import")
    async def backup_import_route(body: dict[str, Any] = Body(...),
                                  user: Principal = Depends(admin)
                                  ) -> dict[str, Any]:
        try:
            counts = backup_import(store, body)
        except ValueError as exc:
            raise ApiError(422, "Invalid backup payload.", str(exc),
                           "VALIDATION_ERROR") from exc
        pushed = store.push_all() if store.webhook is not None else {}
        audit(user, "استيراد نسخة احتياطية", "", str(counts))
        return {"imported": True, "counts": counts, "pushed": pushed,
                "message_ar": "استُوردت النسخة الاحتياطية واستُبدلت البيانات "
                              "الحالية بالكامل."}

    @app.get("/api/v1/data-quality")
    async def data_quality(user: Principal = Depends(principal)) -> dict[str, Any]:
        return data_quality_payload(store)

    @app.post("/api/v1/data-quality/fix")
    async def data_quality_fix(body: DataQualityFixIn,
                               user: Principal = Depends(writer)) -> dict[str, Any]:
        try:
            result = fix_data_quality(store, body.kind.strip())
        except ValueError as exc:
            raise ApiError(422, "Unknown data-quality kind.", str(exc),
                           "VALIDATION_ERROR") from exc
        changed = result.pop("changed_tasks")
        if changed:
            store.push_tasks(changed)
        audit(user, "إصلاح جودة بيانات", body.kind.strip(),
              f"أُصلح: {result['fixed']}")
        return result

    # ------------------------------------------------------- audio → text
    @app.post("/api/v1/meetings/transcribe-audio")
    async def transcribe_audio(body: TranscribeIn,
                               user: Principal = Depends(writer)) -> dict[str, Any]:
        if not settings.GEMINI_API_KEY.strip():
            raise ApiError(
                503, "Gemini is not configured for audio transcription.",
                "تفريغ الصوت غير متاح: لا يوجد مفتاح Gemini مهيأ "
                "(GEMINI_API_KEY). الصق نص الاجتماع يدويًا في حقل النص "
                "وسيعمل التحليل كاملًا بالمستخرج البديل.",
                "GEMINI_NOT_CONFIGURED")
        mime = (body.mime_type or "audio/mpeg").strip().lower()
        if not mime.startswith("audio/"):
            raise ApiError(422, "Unsupported mime type.",
                           "نوع الملف غير مدعوم؛ ارفع ملفًا صوتيًا "
                           "(mp3/wav/m4a/ogg).", "VALIDATION_ERROR")
        encoded = body.audio_base64.strip()
        if encoded.startswith("data:") and "," in encoded:
            encoded = encoded.split(",", 1)[1]
        try:
            audio = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ApiError(422, "Invalid base64 audio.",
                           "بيانات الصوت غير صالحة (base64).",
                           "VALIDATION_ERROR") from exc
        if len(audio) > 15 * 1024 * 1024:
            raise ApiError(413, "Audio exceeds 15 MB.",
                           "حجم التسجيل أكبر من 15 ميغابايت؛ قسّمه أو "
                           "اضغطه ثم أعد الرفع.", "PAYLOAD_TOO_LARGE")
        if not audio:
            raise ApiError(422, "Empty audio.", "ملف الصوت فارغ.",
                           "VALIDATION_ERROR")
        model = settings.gemini_model
        prompt = (
            "فرّغ هذا التسجيل الصوتي لاجتماع عربي نصيًا بالعربية كما "
            "قيل، دون تلخيص أو إضافة. إذا أمكن تمييز المتحدثين فابدأ كل "
            "مقطع بسطر «الاسم:» (أو «متحدث 1:» عند عدم معرفة الاسم). "
            "أعد النص المفرّغ فقط دون أي شرح.")
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(
                    "https://generativelanguage.googleapis.com/v1beta/"
                    f"models/{model}:generateContent",
                    headers={"x-goog-api-key": settings.GEMINI_API_KEY.strip(),
                             "Content-Type": "application/json"},
                    json={"contents": [{"parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime,
                                         "data": base64.b64encode(audio).decode()}},
                    ]}],
                        "generationConfig": {"temperature": 0.1,
                                             "maxOutputTokens": 8192}})
        except httpx.HTTPError as exc:
            raise ApiError(502, f"Gemini unreachable: {type(exc).__name__}",
                           "تعذر الوصول إلى Gemini للتفريغ؛ حاول لاحقًا أو "
                           "الصق النص يدويًا.", "GEMINI_UPSTREAM") from exc
        finally:
            audio = b""  # never retained or logged
        if response.status_code >= 400:
            raise ApiError(502, f"Gemini error {response.status_code}.",
                           "رفض Gemini تفريغ التسجيل؛ تحقق من صيغة الملف "
                           "أو الصق النص يدويًا.", "GEMINI_UPSTREAM")
        try:
            parts = response.json()["candidates"][0]["content"]["parts"]
            transcript = "".join(p.get("text", "") for p in parts).strip()
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ApiError(502, "Unexpected Gemini response.",
                           "استجابة غير متوقعة من Gemini؛ حاول مجددًا.",
                           "GEMINI_UPSTREAM") from exc
        if not transcript:
            raise ApiError(502, "Empty transcript from Gemini.",
                           "لم يُستخرج نص من التسجيل؛ تأكد من وضوح الصوت.",
                           "GEMINI_UPSTREAM")
        speakers: list[str] = []
        for line in transcript.splitlines():
            m = re.match(r"^([^:：]{2,40})[:：]\s", line.strip())
            if m and not re.search(r"\d{2}:\d{2}", m.group(1)):
                name = m.group(1).strip()
                if name not in speakers:
                    speakers.append(name)
        audit(user, "تفريغ تسجيل صوتي", body.filename[:120],
              f"متحدثون: {len(speakers)}، أحرف النص: {len(transcript)}")
        return {"transcript": transcript, "speakers": speakers,
                "model": model}

    # -------------------------------------------------------------- search
    @app.get("/api/v1/search")
    async def search(q: str = "",
                     user: Principal = Depends(principal)) -> dict[str, Any]:
        return search_payload(store, q)

    # ------------------------------------------------------------ WhatsApp
    @app.post("/api/v1/whatsapp/parse")
    async def whatsapp_parse(body: WhatsAppParseIn,
                             user: Principal = Depends(writer)) -> dict[str, Any]:
        result = parse_and_analyze(settings, body.text, body.source_name,
                                   body.environment)
        audit(user, "استيراد محادثة واتساب", body.source_name,
              f"رسائل: {len(result['messages'])}، "
              f"مسودات مهام: {len(result['drafts'])}")
        return result

    @app.post("/api/v1/whatsapp/approve", status_code=201)
    async def whatsapp_approve(body: WhatsAppApproveIn,
                               user: Principal = Depends(writer)) -> dict[str, Any]:
        created = create_tasks_from_drafts(
            store, [t.model_dump() for t in body.tasks])
        audit(user, "اعتماد مهام واتساب", "",
              f"مهام منشأة: {len(created)}")
        return {"created": [public_task(t) for t in created],
                "count": len(created),
                "message_ar": f"أُنشئت {len(created)} مهمة من محادثة واتساب."}

    @app.get("/api/v1/whatsapp/webhook")
    async def whatsapp_webhook_verify(
            hub_mode: str = Query(default="", alias="hub.mode"),
            hub_verify_token: str = Query(default="", alias="hub.verify_token"),
            hub_challenge: str = Query(default="", alias="hub.challenge")
            ) -> PlainTextResponse:
        expected = settings.WHATSAPP_VERIFY_TOKEN.strip()
        if hub_mode == "subscribe" and expected and hmac.compare_digest(
                hub_verify_token, expected):
            return PlainTextResponse(hub_challenge)
        raise ApiError(403, "WhatsApp webhook verification failed.",
                       "فشل التحقق من ويب هوك واتساب: رمز التحقق غير مطابق.",
                       "FORBIDDEN")

    @app.post("/api/v1/whatsapp/webhook")
    async def whatsapp_webhook(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not verify_signature(settings, raw,
                                request.headers.get("x-hub-signature-256", "")):
            raise ApiError(403, "Invalid X-Hub-Signature-256.",
                           "توقيع ويب هوك واتساب غير صالح؛ رُفض الطلب.",
                           "FORBIDDEN")
        try:
            payload = await request.json()
        except ValueError as exc:
            raise ApiError(422, "Invalid webhook JSON.",
                           "حمولة الويب هوك ليست JSON صالحًا.",
                           "VALIDATION_ERROR") from exc
        if not isinstance(payload, dict):
            raise ApiError(422, "Invalid webhook payload.",
                           "حمولة الويب هوك غير صالحة.", "VALIDATION_ERROR")
        summary, changed = process_webhook_payload(store, settings, payload)
        if summary["received"] or changed:
            store.audit(actor="واتساب", role="", action="رسائل واتساب واردة",
                        details=f"استُلم: {summary['received']}، "
                                f"أوامر: {len(summary['commands'])}، "
                                f"مهام معدّلة: {len(changed)}")
        return summary

    @app.get("/api/v1/whatsapp/inbox")
    async def whatsapp_inbox(user: Principal = Depends(principal)) -> dict[str, Any]:
        return inbox_payload(store)

    def _inbox_item_or_404(item_id: str) -> dict[str, Any]:
        for item in store.whatsapp_inbox:
            if item.get("id") == item_id:
                return item
        raise _not_found("رسالة الوارد")

    @app.post("/api/v1/whatsapp/inbox/{item_id}/approve", status_code=201)
    async def whatsapp_inbox_approve(item_id: str,
                                     user: Principal = Depends(writer)
                                     ) -> dict[str, Any]:
        item = _inbox_item_or_404(item_id)
        if item.get("status") == "معتمد":
            raise ApiError(409, "Inbox item already approved.",
                           "هذه الرسالة معتمدة مسبقًا؛ لم تُنشأ مهام مكررة.",
                           "CONFLICT")
        created = create_tasks_from_drafts(store, item.get("drafts") or [])
        with store.lock:
            item["status"] = "معتمد"
        audit(user, "اعتماد رسالة واتساب", item_id,
              f"مهام منشأة: {len(created)}")
        return {"created": [public_task(t) for t in created],
                "count": len(created), "status": item["status"],
                "message_ar": f"أُنشئت {len(created)} مهمة من الرسالة."}

    @app.post("/api/v1/whatsapp/inbox/{item_id}/dismiss")
    async def whatsapp_inbox_dismiss(item_id: str,
                                     user: Principal = Depends(writer)
                                     ) -> dict[str, Any]:
        item = _inbox_item_or_404(item_id)
        with store.lock:
            item["status"] = "مرفوض"
        audit(user, "رفض رسالة واتساب", item_id)
        return {"id": item_id, "status": item["status"],
                "message_ar": "رُفضت الرسالة ولن تُنشأ منها مهام."}

    @app.post("/api/v1/whatsapp/opt-in")
    async def whatsapp_opt_in(body: WhatsAppOptInIn,
                              user: Principal = Depends(writer)) -> dict[str, Any]:
        record = set_opt_in(store, phone=body.phone, name=body.name,
                            opted_in=body.opted_in)
        audit(user, "موافقة واتساب", mask_phone(record["phone"]),
              f"{body.name} — موافق: {body.opted_in}")
        return {"phone_masked": mask_phone(record["phone"]),
                "name": record["name"], "opted_in": record["opted_in"],
                "message_ar": ("سُجلت موافقة المستلم على رسائل واتساب."
                               if body.opted_in else
                               "سُجل إلغاء موافقة المستلم؛ لن تُرسل إليه رسائل.")}

    @app.get("/api/v1/whatsapp/opt-ins")
    async def whatsapp_opt_ins(user: Principal = Depends(principal)) -> dict[str, Any]:
        return opt_ins_payload(store)

    @app.post("/api/v1/whatsapp/send")
    async def whatsapp_send(body: WhatsAppSendIn,
                            user: Principal = Depends(writer)) -> dict[str, Any]:
        result = send_whatsapp_message(
            store, settings, phone=body.phone, text=body.text,
            template_name=body.template_name.strip(),
            template_params=body.template_params)
        audit(user, "إرسال واتساب", result["phone_masked"],
              f"أُرسل: {result['sent']}، اختبار: {result['test_mode']}، "
              f"قالب: {body.template_name or 'نص حر'}")
        return result

    @app.post("/api/v1/whatsapp/command")
    async def whatsapp_command(body: WhatsAppCommandIn,
                               user: Principal = Depends(writer)) -> dict[str, Any]:
        result, changed = handle_command(
            store, text=body.text, sender_name=body.sender_name,
            phone=body.phone)
        audit(user, "أمر واتساب", body.sender_name or mask_phone(body.phone),
              f"الأمر: {result['command']}، مهام معدّلة: {len(changed)}")
        return result

    @app.get("/api/v1/whatsapp/digest")
    async def whatsapp_digest(owner: str = "",
                              user: Principal = Depends(principal)
                              ) -> dict[str, Any]:
        return digest_payload(store, owner.strip())

    @app.get("/api/v1/whatsapp/reminders")
    async def whatsapp_reminders(user: Principal = Depends(principal)) -> dict[str, Any]:
        return reminders_payload(store)

    @app.get("/api/v1/whatsapp/status")
    async def whatsapp_status(user: Principal = Depends(principal)) -> dict[str, Any]:
        return status_payload(store, settings)

    # ------------------------------------------------------------- wave 2
    register_wave2(app, settings=settings, store=store, principal=principal,
                   writer=writer, admin=admin, audit=audit,
                   api_error=ApiError, not_found=_not_found,
                   weekly_payload=weekly_payload)

    # ------------------------------------------------------------- wave 3
    register_wave3(app, settings=settings, store=store, principal=principal,
                   writer=writer, admin=admin, audit=audit,
                   api_error=ApiError, not_found=_not_found,
                   weekly_payload=weekly_payload)

    return app


def _task_with_owner_email(store: Store, task: dict[str, Any]) -> dict[str, Any]:
    pub = public_task(task)
    person = store.find_person_by_name(str(task.get("owner") or ""))
    pub["owner_email"] = normalize_email(person.get("email")) if person else ""
    return pub


app = create_app()
