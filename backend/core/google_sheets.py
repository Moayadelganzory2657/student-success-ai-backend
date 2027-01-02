"""Google Sheets integration: Apps Script webhook (preferred), lazy gspread, CSV/Excel fallback."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import pandas as pd

from backend.core.arabic import (
    canonicalize_record_keys,
    normalize_category_value,
    review_status_label_ar,
    risk_label_ar,
    sheet_name_candidates,
    subject_label_ar,
)
from backend.core.config import get_settings
from backend.core.ml_engine import (
    detect_pii_columns,
    get_model_and_info,
    load_default_data,
    parse_uploaded_file,
    validate_uploaded_df,
)

HorizonType = Literal["early", "late"]


class GoogleSheetsError(RuntimeError):
    """Base error for Google Sheets operations."""

    def __init__(self, message: str, message_ar: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.message_ar = message_ar
        self.status_code = status_code


class GoogleSheetsCredentialError(GoogleSheetsError):
    """Raised when provided Google Service Account credentials JSON is malformed or invalid."""

    def __init__(self, message: str, message_ar: str) -> None:
        super().__init__(message, message_ar, status_code=400)


class GoogleSheetsUnavailableError(GoogleSheetsError):
    """Raised when live Google Sheets credentials/libraries are missing and fallback is disabled."""

    def __init__(self, message: str, message_ar: str) -> None:
        super().__init__(message, message_ar, status_code=503)


@runtime_checkable
class SheetTransport(Protocol):
    """Transport abstraction for Google Sheets sync (live gspread or testable mock/local fallback)."""

    def read_records(self, sheet_id: str, worksheet_name: str) -> list[dict[str, Any]]:
        ...

    def write_records(
        self, sheet_id: str, worksheet_name: str, rows: list[dict[str, Any]]
    ) -> int:
        ...


def is_gspread_installed() -> bool:
    return (
        importlib.util.find_spec("gspread") is not None
        and importlib.util.find_spec("google.oauth2.service_account") is not None
    )


def parse_credentials_info(
    credentials_json: dict[str, Any] | str | None = None,
) -> dict[str, Any] | None:
    """Resolve Service Account credentials from direct input or environment settings without saving to disk."""
    raw: dict[str, Any] | str | None = credentials_json
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        settings = get_settings()
        if settings.GOOGLE_SHEETS_CREDENTIALS_JSON.strip():
            raw = settings.GOOGLE_SHEETS_CREDENTIALS_JSON.strip()
        elif settings.GOOGLE_SHEETS_CREDENTIALS_PATH.strip():
            path = Path(settings.GOOGLE_SHEETS_CREDENTIALS_PATH.strip())
            if not path.exists():
                raise GoogleSheetsCredentialError(
                    f"Configured GOOGLE_SHEETS_CREDENTIALS_PATH does not exist: {path}",
                    "مسار ملف اعتماد Google Sheets المحدد غير موجود.",
                )
            raw = path.read_text(encoding="utf-8")
        else:
            return None

    if isinstance(raw, dict):
        info = dict(raw)
    elif isinstance(raw, str):
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GoogleSheetsCredentialError(
                f"Invalid Google Service Account JSON: {exc}",
                "ملف اعتماد Google Service Account JSON غير صالح.",
            ) from exc
        if not isinstance(loaded, dict):
            raise GoogleSheetsCredentialError(
                "Service Account credentials JSON must be a JSON object.",
                "يجب أن يكون ملف اعتماد Google Sheets كائن JSON صحيحاً.",
            )
        info = loaded
    else:
        raise GoogleSheetsCredentialError(
            "Unsupported credentials_json type.",
            "صيغة بيانات اعتماد Google Sheets غير مدعومة.",
        )

    if "client_email" not in info or "private_key" not in info:
        raise GoogleSheetsCredentialError(
            "Service Account JSON is missing required 'client_email' or 'private_key' fields.",
            "ملف الاعتماد يفتقد حقول 'client_email' أو 'private_key' المطلوبة.",
        )
    return info


class GSpreadTransport:
    """Live Google Sheets transport using lazy-imported gspread and google-auth."""

    SCOPES = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    def __init__(self, credentials_info: dict[str, Any]) -> None:
        self._credentials_info = credentials_info

    def _get_client(self) -> Any:
        try:
            import gspread  # type: ignore[import-not-found]
            from google.oauth2.service_account import Credentials  # type: ignore[import-not-found]
        except ImportError as exc:
            raise GoogleSheetsUnavailableError(
                "Optional packages 'gspread' and 'google-auth' are not installed.",
                "مكتبتا 'gspread' و 'google-auth' غير مثبتتين؛ استخدم وضع التصدير والاستيراد المحلي.",
            ) from exc

        creds = Credentials.from_service_account_info(
            self._credentials_info, scopes=self.SCOPES
        )
        return gspread.authorize(creds)

    def read_records(self, sheet_id: str, worksheet_name: str) -> list[dict[str, Any]]:
        client = self._get_client()
        spreadsheet = client.open_by_key(sheet_id)
        ws = None
        for candidate in sheet_name_candidates(worksheet_name):
            try:
                ws = spreadsheet.worksheet(candidate)
                break
            except Exception:
                continue
        if ws is None:
            ws = spreadsheet.worksheet(worksheet_name)  # raise the real error
        # Arabic display headers -> machine keys for the API/ML layer.
        return [canonicalize_record_keys(r) for r in ws.get_all_records()]

    def write_records(
        self, sheet_id: str, worksheet_name: str, rows: list[dict[str, Any]]
    ) -> int:
        client = self._get_client()
        spreadsheet = client.open_by_key(sheet_id)
        ws = None
        for candidate in sheet_name_candidates(worksheet_name):
            try:
                ws = spreadsheet.worksheet(candidate)
                break
            except Exception:
                continue
        if ws is None:
            # New sheets are created with the Arabic name.
            ws = spreadsheet.add_worksheet(
                title=sheet_name_candidates(worksheet_name)[0],
                rows=max(len(rows) + 10, 100), cols=20,
            )
        ws.clear()
        if not rows:
            return 0
        headers = list(rows[0].keys())
        values = [headers] + [[row.get(h, "") for h in headers] for row in rows]
        ws.update(values)
        return len(rows)


class AppsScriptTransport:
    """Live Google Sheets transport via the bound Apps Script Web App webhook.

    Contract (integration/Code.gs): POST JSON {"action": ..., "token": ...}
    to the /exec URL; actions get_students / sync_predictions / upsert_students.
    Apps Script answers through a redirect to script.googleusercontent.com,
    so redirects must be followed. The token travels in the JSON body because
    Apps Script web apps cannot read request headers.
    """

    MAX_ROWS_PER_REQUEST = 500  # mirrors CONFIG.maxRowsPerRequest in Code.gs

    def __init__(self, webhook_url: str, sync_token: str, timeout: float = 60.0) -> None:
        self._webhook_url = webhook_url.strip()
        self._sync_token = sync_token.strip()
        self._timeout = timeout

    @classmethod
    def from_settings(cls) -> "AppsScriptTransport | None":
        settings = get_settings()
        url = settings.APPS_SCRIPT_WEBHOOK_URL.strip()
        token = settings.APPS_SCRIPT_SYNC_TOKEN.strip()
        if url and token:
            return cls(url, token)
        return None

    def _post(self, action: str, **payload: Any) -> dict[str, Any]:
        body = {"action": action, "token": self._sync_token, "source": "fastapi_backend", **payload}
        try:
            with httpx.Client(follow_redirects=True, timeout=self._timeout) as client:
                response = client.post(self._webhook_url, json=body)
        except httpx.HTTPError as exc:
            raise GoogleSheetsError(
                f"Apps Script webhook unreachable: {exc}",
                "تعذر الوصول إلى رابط مزامنة Google Sheets (Apps Script). تحقق من الرابط والاتصال.",
                status_code=502,
            ) from exc
        if response.status_code >= 400:
            raise GoogleSheetsError(
                f"Apps Script webhook HTTP {response.status_code}",
                "رفض خادم مزامنة Google Sheets الطلب. تحقق من نشر تطبيق الويب وصلاحياته.",
                status_code=502,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise GoogleSheetsError(
                "Apps Script webhook returned a non-JSON response (check deployment access settings).",
                "أعاد رابط المزامنة رداً غير صالح؛ تأكد أن تطبيق الويب منشور بوصول «أي شخص لديه الرابط».",
                status_code=502,
            ) from exc
        if not isinstance(data, dict) or data.get("ok") is not True:
            error = str(data.get("error", "unknown_error")) if isinstance(data, dict) else "unknown_error"
            status = 401 if "unauthorized" in error else 502
            message_ar = str(data.get("message_ar") or "") if isinstance(data, dict) else ""
            raise GoogleSheetsError(
                f"Apps Script webhook error: {error}",
                message_ar or (
                    "فشلت مزامنة جداول البيانات"
                    + ("؛ توكن المزامنة غير صحيح." if status == 401 else ".")
                ),
                status_code=status,
            )
        return data

    def read_records(self, sheet_id: str, worksheet_name: str) -> list[dict[str, Any]]:
        # The script is bound to one spreadsheet; sheet_id/worksheet are advisory.
        records: list[dict[str, Any]] = []
        offset = 0
        while True:
            data = self._post(
                "get_students", offset=offset, limit=self.MAX_ROWS_PER_REQUEST
            )
            batch = data.get("students") or []
            records.extend(batch)
            if len(batch) < self.MAX_ROWS_PER_REQUEST:
                return records
            offset += len(batch)

    def write_records(
        self,
        sheet_id: str,
        worksheet_name: str,
        rows: list[dict[str, Any]],
        plans: list[dict[str, Any]] | None = None,
    ) -> int:
        synced = 0
        for start in range(0, len(rows), self.MAX_ROWS_PER_REQUEST):
            chunk = rows[start : start + self.MAX_ROWS_PER_REQUEST]
            payload: dict[str, Any] = {"predictions": chunk}
            if plans and start == 0:
                payload["plans"] = plans[: self.MAX_ROWS_PER_REQUEST]
            data = self._post("sync_predictions", **payload)
            synced += int(data.get("inserted", 0)) + int(data.get("updated", 0))
        return synced

    # -- Monthly student PDF reports -------------------------------------
    def save_report_section(self, section: dict[str, Any]) -> dict[str, Any]:
        return self._post("save_report_section", section=section)

    def get_report_sections(self, student_id: str) -> list[dict[str, Any]]:
        data = self._post("get_report_sections", student_id=student_id)
        return data.get("sections") or []

    def save_student_pdf(self, student_id: str, pdf_base64: str,
                         class_name: str = "") -> dict[str, Any]:
        return self._post(
            "save_student_pdf", student_id=student_id, pdf_base64=pdf_base64,
            class_name=class_name,
        )

    # -- Contacts / access / email / calendar -----------------------------
    def upsert_contacts(self, contacts: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post("upsert_contacts", contacts=contacts)

    def list_contacts(self) -> list[dict[str, Any]]:
        """All جهات_الاتصال rows (admin user management).

        Requires the Apps Script ``list_contacts`` action (Code.gs reads
        them via readContacts_); an older deployment answers
        unknown_action, surfaced as GoogleSheetsError (502).
        """
        data = self._post("list_contacts")
        contacts = data.get("contacts") or data.get("users") or []
        return [c for c in contacts if isinstance(c, dict)]

    def delete_contact(
        self, email: str, role: str = "", student_id: str = ""
    ) -> dict[str, Any]:
        """Delete one جهات_الاتصال row by email+role+student_id.

        Requires the Apps Script ``delete_contact`` action; role/student_id
        are always sent (possibly empty) so the script matches exactly one
        row — the same key upsert_contacts writes by.
        """
        return self._post(
            "delete_contact",
            email=email,
            role=role,
            student_id=student_id,
        )

    def sync_contacts_access(self) -> dict[str, Any]:
        return self._post("sync_contacts_access")

    def send_monthly_emails(
        self, month: str, test_mode: bool, test_emails: list[str]
    ) -> dict[str, Any]:
        return self._post(
            "send_monthly_emails",
            month=month,
            test_mode=test_mode,
            test_emails=test_emails,
        )

    def create_followup_events(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post("create_followup_events", items=items)

    # -- Magic-code auth / report verification / interventions / grades ---
    # Code.gs owns contacts + hashed login codes; these are thin proxies.
    # ``is_admin`` tells the script the email is in backend ADMIN_EMAILS so
    # it may issue a code even when the email is not in جهات_الاتصال.
    def send_login_code(self, email: str, is_admin: bool = False) -> dict[str, Any]:
        return self._post("send_login_code", email=email, is_admin=is_admin)

    def verify_login_code(
        self, email: str, code: str, is_admin: bool = False
    ) -> dict[str, Any]:
        return self._post(
            "verify_login_code", email=email, code=code, is_admin=is_admin
        )

    def verify_report(self, report_number: str) -> dict[str, Any]:
        return self._post("verify_report", report_number=report_number)

    def add_intervention(self, intervention: dict[str, Any]) -> dict[str, Any]:
        return self._post("add_intervention", intervention=intervention)

    def list_interventions(self, student_id: str = "") -> dict[str, Any]:
        return self._post("list_interventions", student_id=student_id)

    def upsert_subject_grade(self, grade: dict[str, Any]) -> dict[str, Any]:
        return self._post("upsert_subject_grade", grade=grade)

    def get_subject_grades(
        self, student_id: str = "", month: str = ""
    ) -> dict[str, Any]:
        return self._post(
            "get_subject_grades", student_id=student_id, month=month
        )

    # -- Academic-quality upgrades: monthly sections + audit log ----------
    def get_all_report_sections(self) -> list[dict[str, Any]]:
        """All monthly report sections (student_id/month/risk/plan_status/
        class_name) for intervention-impact comparison."""
        data = self._post("get_all_report_sections")
        return data.get("sections") or []

    def append_audit(self, entry: dict[str, Any]) -> dict[str, Any]:
        return self._post("append_audit", entry=entry)

    def get_audit(self, limit: int = 200) -> list[dict[str, Any]]:
        data = self._post("get_audit", limit=limit)
        return data.get("entries") or []

    def clear_audit(self) -> dict[str, Any]:
        """Clear all سجل_التدقيق data rows (header kept) via Apps Script.

        Owner-ordered reset of the demo project's activity log only; the
        script touches no other tab and returns the exact cleared count.
        """
        return self._post("clear_audit")


def _plan_payloads(plans_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten improvement plans into the Code.gs upsertPlans_ row shape."""
    payloads: list[dict[str, Any]] = []
    for sid, plan in plans_by_id.items():
        if not plan:
            continue
        actions = plan.get("immediate_actions_48h") or []
        milestones = plan.get("weekly_milestones") or []
        kpis = plan.get("measurable_kpis") or []
        payloads.append(
            {
                "student_id": plan.get("student_id", sid),
                "horizon": plan.get("horizon", "early"),
                "priority": plan.get("priority_tier_ar", ""),
                "executive_summary": plan.get("executive_summary_ar", ""),
                "immediate_actions_48h": "؛ ".join(
                    f"{a.get('role_ar', '')}: {a.get('action_ar', '')}".strip(": ")
                    for a in actions
                    if isinstance(a, dict)
                ),
                "weekly_milestones": "؛ ".join(
                    f"أسبوع {m.get('week_number', '')}: {m.get('focus_ar', '')}"
                    for m in milestones
                    if isinstance(m, dict)
                ),
                "kpis": "؛ ".join(
                    f"{k.get('metric_ar', '')}: الحالي {k.get('baseline', '')}، المستهدف {k.get('target', '')}"
                    for k in kpis
                    if isinstance(k, dict)
                ),
                "review_status": review_status_label_ar("Pending Review"),
            }
        )
    return payloads


class LocalFallbackTransport:
    """In-memory / local CSV & Excel fallback transport for offline or non-credentialed workflows."""

    def __init__(self) -> None:
        self.snapshots: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def read_records(self, sheet_id: str, worksheet_name: str) -> list[dict[str, Any]]:
        key = (sheet_id or "local_default", worksheet_name)
        if key in self.snapshots:
            return list(self.snapshots[key])
        default_df = load_default_data().head(25).copy()
        return default_df.to_dict(orient="records")

    def write_records(
        self, sheet_id: str, worksheet_name: str, rows: list[dict[str, Any]]
    ) -> int:
        key = (sheet_id or "local_default", worksheet_name)
        self.snapshots[key] = list(rows)
        return len(rows)


def _strip_pii_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    pii_cols = detect_pii_columns(list(df.columns))
    if not pii_cols:
        return df.copy()
    return df.drop(columns=pii_cols, errors="ignore").copy()


def _serialize_validation(diag: dict[str, Any]) -> dict[str, Any]:
    out = dict(diag)
    missing_df = out.get("missing_by_col")
    if isinstance(missing_df, pd.DataFrame):
        out["missing_by_col"] = missing_df.to_dict(orient="records")
    return out


def _dataframe_to_csv_b64(df: pd.DataFrame) -> str:
    csv_bytes = df.to_csv(index=False).encode("utf-8-sig")
    return base64.b64encode(csv_bytes).decode("ascii")


def _dataframe_to_xlsx_b64(df: pd.DataFrame, sheet_name: str = "نتائج_الذكاء_الاصطناعي") -> str:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=sheet_name[:31], index=False)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class GoogleSheetsService:
    """High-level service managing credentialed Google Sheets sync and local CSV/Excel fallback."""

    def __init__(self, transport: SheetTransport | None = None) -> None:
        self._injected_transport = transport
        self._local_transport = LocalFallbackTransport()

    def get_status(
        self,
        credentials_json: dict[str, Any] | str | None = None,
        sheet_id: str | None = None,
    ) -> dict[str, Any]:
        gspread_ok = is_gspread_installed()
        creds_info = parse_credentials_info(credentials_json)
        creds_ok = creds_info is not None
        webhook_ok = AppsScriptTransport.from_settings() is not None

        if webhook_ok and self._injected_transport is None:
            mode: Literal["credentialed", "local_fallback", "apps_script"] = "apps_script"
            msg_en = "Google Sheets sync via Apps Script webhook is configured."
            msg_ar = "مزامنة Google Sheets عبر Apps Script مفعلة وجاهزة."
        elif self._injected_transport is not None or (gspread_ok and creds_ok):
            mode = "credentialed"
            msg_en = (
                "Google Sheets live sync is ready."
                if sheet_id
                else "Google Sheets credentials detected; provide a target Sheet ID to sync live."
            )
            msg_ar = (
                "الاتصال المباشر مع Google Sheets جاهز للتشغيل."
                if sheet_id
                else "بيانات اعتماد Google Sheets مفعلة؛ أدخل معرف الجدول (Sheet ID) للمزامنة المباشرة."
            )
        else:
            mode = "local_fallback"
            if not gspread_ok and not creds_ok:
                msg_en = "gspread/google-auth and Service Account credentials are not configured; Local CSV/Excel Fallback mode is active."
                msg_ar = "وضع البديل المحلي (CSV/Excel Fallback) نشط حالياً لعدم توفر مكتبة gspread أو بيانات اعتماد الخدمة."
            elif not gspread_ok:
                msg_en = "gspread/google-auth not installed; Local CSV/Excel Fallback mode is active."
                msg_ar = "مكتبة gspread غير مثبتة؛ وضع البديل المحلي (CSV/Excel Fallback) نشط."
            else:
                msg_en = "No Service Account credentials configured; Local CSV/Excel Fallback mode is active."
                msg_ar = "لم يتم إدخال بيانات اعتماد Google Service Account؛ وضع البديل المحلي (CSV/Excel Fallback) نشط."

        return {
            "gspread_installed": gspread_ok,
            "credentials_configured": creds_ok
            or webhook_ok
            or (self._injected_transport is not None),
            "webhook_configured": webhook_ok,
            "mode": mode,
            "message_ar": msg_ar,
            "message_en": msg_en,
        }

    def import_students(
        self,
        sheet_id: str | None = None,
        worksheet_name: str = "الطلاب",
        credentials_json: dict[str, Any] | str | None = None,
        fallback_file_bytes: bytes | None = None,
        fallback_filename: str | None = None,
        horizon: HorizonType = "early",
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        _, _, metrics = get_model_and_info(horizon)
        early_cols = metrics["early_prediction"]["features_used"]
        late_cols = metrics["late_prediction"]["features_used"]

        if fallback_file_bytes is not None:
            raw_df, fmt_info = parse_uploaded_file(
                fallback_file_bytes, fallback_filename or "sheets_fallback.csv"
            )
            diag = validate_uploaded_df(raw_df, early_cols, late_cols)
            clean_df = _strip_pii_dataframe(raw_df)
            if "student_id" not in clean_df.columns:
                clean_df.insert(0, "student_id", [f"GSH-{i:04d}" for i in range(1, len(clean_df) + 1)])
            for col in clean_df.columns:
                clean_df[col] = clean_df[col].map(
                    lambda v, c=col: normalize_category_value(c, v) or v)
            records = [
                canonicalize_record_keys(r)
                for r in clean_df.where(pd.notna(clean_df), None).to_dict(orient="records")
            ]
            return {
                "mode": "local_fallback",
                "source_format": fmt_info,
                "rows_imported": len(records),
                "validation": _serialize_validation(diag),
                "records": records,
            }

        creds_info = parse_credentials_info(credentials_json)
        use_live = False
        live_mode: Literal["credentialed", "apps_script"] = "credentialed"
        transport: SheetTransport = self._local_transport
        webhook = AppsScriptTransport.from_settings()

        if self._injected_transport is not None:
            use_live = True
            transport = self._injected_transport
        elif webhook is not None:
            use_live = True
            live_mode = "apps_script"
            transport = webhook
        elif creds_info is not None and is_gspread_installed() and (sheet_id or "").strip():
            use_live = True
            transport = GSpreadTransport(creds_info)
        elif not allow_fallback:
            raise GoogleSheetsUnavailableError(
                "Google Sheets live sync unavailable (missing webhook/credentials, sheet_id, or gspread) and fallback disabled.",
                "تعذر الاتصال بـ Google Sheets بسبب نقص إعدادات المزامنة أو معرف الجدول مع تعطيل البديل المحلي.",
            )

        raw_records = [
            canonicalize_record_keys(r)
            for r in transport.read_records(sheet_id or "local_default", worksheet_name)
        ]
        raw_df = pd.DataFrame(raw_records)
        for col in raw_df.columns:
            raw_df[col] = raw_df[col].map(
                lambda v, c=col: normalize_category_value(c, v) or v)
        if raw_df.empty:
            diag = validate_uploaded_df(pd.DataFrame(columns=early_cols), early_cols, late_cols)
            diag["n_rows"] = 0
            diag["n_cols"] = 0
            return {
                "mode": live_mode if use_live else "local_fallback",
                "source_format": "google_sheets" if use_live else "local_fallback_snapshot",
                "rows_imported": 0,
                "validation": _serialize_validation(diag),
                "records": [],
            }

        diag = validate_uploaded_df(raw_df, early_cols, late_cols)
        clean_df = _strip_pii_dataframe(raw_df)
        clean_df = clean_df.drop(
            columns=[c for c in ("sync_status", "updated_at") if c in clean_df.columns],
            errors="ignore",
        )
        if "student_id" not in clean_df.columns:
            clean_df.insert(0, "student_id", [f"GSH-{i:04d}" for i in range(1, len(clean_df) + 1)])
        records = clean_df.where(pd.notna(clean_df), None).to_dict(orient="records")
        return {
            "mode": live_mode if use_live else "local_fallback",
            "source_format": "google_sheets" if use_live else "local_fallback_snapshot",
            "rows_imported": len(records),
            "validation": _serialize_validation(diag),
            "records": records,
        }

    def export_results(
        self,
        sheet_id: str | None,
        scored_df: pd.DataFrame,
        plans_by_id: dict[str, dict[str, Any]],
        worksheet_name: str = "نتائج_الذكاء_الاصطناعي",
        credentials_json: dict[str, Any] | str | None = None,
        fmt: Literal["both", "csv", "xlsx"] = "both",
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        synced_at = datetime.now(timezone.utc).isoformat()
        clean_df = _strip_pii_dataframe(scored_df)

        export_rows: list[dict[str, Any]] = []
        for _, row in clean_df.iterrows():
            sid = str(row.get("student_id", "STU-UNKNOWN"))
            plan = plans_by_id.get(sid, {})
            actions_48h = plan.get("immediate_actions_48h", [])
            immediate_action = (
                actions_48h[0].get("action_ar", "") if actions_48h else str(row.get("suggested_next_step", ""))
            )
            citations = plan.get("grounded_citations", [])
            source_ids = ", ".join(c.get("source_id", "") for c in citations if c.get("source_id"))
            export_rows.append(
                {
                    "student_id": sid,
                    "subject": str(row.get("subject", "N/A")),
                    "risk_probability": float(row.get("risk_probability", 0.0)),
                    "risk_percent": float(row.get("risk_percent", 0.0)),
                    "risk_level": str(row.get("risk_level", "Low")),
                    "top_risk_drivers": str(row.get("top_risk_drivers", "")),
                    "immediate_action_48h": immediate_action,
                    "grounded_source_ids": source_ids,
                    "synced_at": synced_at,
                }
            )

        # Downloaded CSV/Excel are end-user files: Arabic headers + values.
        # export_rows (machine keys/values) still go to the webhook as-is.
        file_df = pd.DataFrame(export_rows).rename(columns={
            "student_id": "معرّف_الطالب", "subject": "المادة",
            "risk_probability": "احتمال_الخطورة", "risk_percent": "نسبة_الخطورة",
            "risk_level": "مستوى_الخطورة",
            "top_risk_drivers": "أبرز_عوامل_الخطورة",
            "immediate_action_48h": "إجراء_خلال_48_ساعة",
            "grounded_source_ids": "معرّفات_المصادر", "synced_at": "وقت_المزامنة",
        })
        if not file_df.empty:
            file_df["المادة"] = file_df["المادة"].map(subject_label_ar)
            file_df["مستوى_الخطورة"] = file_df["مستوى_الخطورة"].map(risk_label_ar)
        csv_b64 = _dataframe_to_csv_b64(file_df) if fmt in ("both", "csv") else None
        xlsx_b64 = (
            _dataframe_to_xlsx_b64(
                file_df, sheet_name=sheet_name_candidates(worksheet_name)[0])
            if fmt in ("both", "xlsx")
            else None
        )

        creds_info = parse_credentials_info(credentials_json)
        use_live = False
        live_mode: Literal["credentialed", "apps_script"] = "credentialed"
        transport: SheetTransport = self._local_transport
        webhook = AppsScriptTransport.from_settings()

        if self._injected_transport is not None:
            use_live = True
            transport = self._injected_transport
        elif webhook is not None:
            use_live = True
            live_mode = "apps_script"
            transport = webhook
        elif creds_info is not None and is_gspread_installed() and (sheet_id or "").strip():
            use_live = True
            transport = GSpreadTransport(creds_info)
        elif not allow_fallback:
            raise GoogleSheetsUnavailableError(
                "Google Sheets export unavailable (missing webhook/credentials, sheet_id, or gspread) and fallback disabled.",
                "تعذر التصدير إلى Google Sheets بسبب نقص إعدادات المزامنة أو معرف الجدول.",
            )

        if isinstance(transport, AppsScriptTransport):
            rows_synced = transport.write_records(
                sheet_id or "apps_script",
                worksheet_name,
                export_rows,
                plans=_plan_payloads(plans_by_id),
            )
        else:
            rows_synced = transport.write_records(
                sheet_id or "local_default", worksheet_name, export_rows
            )
        mode: Literal["credentialed", "local_fallback", "apps_script"] = (
            live_mode if use_live else "local_fallback"
        )
        msg_ar = (
            f"تمت مزامنة {rows_synced} سجل طالب بنجاح مع ورقة «{sheet_name_candidates(worksheet_name)[0]}»."
            if use_live
            else f"تم تجهيز {rows_synced} سجل طالب عبر البديل المحلي (CSV/Excel) مع إزالة جميع المعرفات الشخصية (PDPL)."
        )

        return {
            "mode": mode,
            "rows_synced": rows_synced,
            "worksheet_name": worksheet_name,
            "csv_fallback_base64": csv_b64,
            "xlsx_fallback_base64": xlsx_b64,
            "synced_at": synced_at,
            "message_ar": msg_ar,
        }
