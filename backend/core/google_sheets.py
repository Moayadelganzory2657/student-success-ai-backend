"""Google Sheets integration with lazy gspread imports, SheetTransport protocol, and CSV/Excel fallback."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import pandas as pd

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
        ws = spreadsheet.worksheet(worksheet_name)
        return list(ws.get_all_records())

    def write_records(
        self, sheet_id: str, worksheet_name: str, rows: list[dict[str, Any]]
    ) -> int:
        client = self._get_client()
        spreadsheet = client.open_by_key(sheet_id)
        try:
            ws = spreadsheet.worksheet(worksheet_name)
        except Exception:
            ws = spreadsheet.add_worksheet(
                title=worksheet_name, rows=max(len(rows) + 10, 100), cols=20
            )
        ws.clear()
        if not rows:
            return 0
        headers = list(rows[0].keys())
        values = [headers] + [[row.get(h, "") for h in headers] for row in rows]
        ws.update(values)
        return len(rows)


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


def _dataframe_to_xlsx_b64(df: pd.DataFrame, sheet_name: str = "AI_Intervention_Sync") -> str:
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

        if self._injected_transport is not None or (gspread_ok and creds_ok):
            mode: Literal["credentialed", "local_fallback"] = "credentialed"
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
            "credentials_configured": creds_ok or (self._injected_transport is not None),
            "mode": mode,
            "message_ar": msg_ar,
            "message_en": msg_en,
        }

    def import_students(
        self,
        sheet_id: str | None = None,
        worksheet_name: str = "Students",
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
            records = clean_df.where(pd.notna(clean_df), None).to_dict(orient="records")
            return {
                "mode": "local_fallback",
                "source_format": fmt_info,
                "rows_imported": len(records),
                "validation": _serialize_validation(diag),
                "records": records,
            }

        creds_info = parse_credentials_info(credentials_json)
        use_live = False
        transport: SheetTransport = self._local_transport

        if self._injected_transport is not None:
            use_live = True
            transport = self._injected_transport
        elif creds_info is not None and is_gspread_installed() and (sheet_id or "").strip():
            use_live = True
            transport = GSpreadTransport(creds_info)
        elif not allow_fallback:
            raise GoogleSheetsUnavailableError(
                "Google Sheets live sync unavailable (missing credentials, sheet_id, or gspread) and fallback disabled.",
                "تعذر الاتصال بـ Google Sheets بسبب نقص بيانات الاعتماد أو معرف الجدول مع تعطيل البديل المحلي.",
            )

        raw_records = transport.read_records(sheet_id or "local_default", worksheet_name)
        raw_df = pd.DataFrame(raw_records)
        if raw_df.empty:
            diag = validate_uploaded_df(pd.DataFrame(columns=early_cols), early_cols, late_cols)
            diag["n_rows"] = 0
            diag["n_cols"] = 0
            return {
                "mode": "credentialed" if use_live else "local_fallback",
                "source_format": "google_sheets" if use_live else "local_fallback_snapshot",
                "rows_imported": 0,
                "validation": _serialize_validation(diag),
                "records": [],
            }

        diag = validate_uploaded_df(raw_df, early_cols, late_cols)
        clean_df = _strip_pii_dataframe(raw_df)
        if "student_id" not in clean_df.columns:
            clean_df.insert(0, "student_id", [f"GSH-{i:04d}" for i in range(1, len(clean_df) + 1)])
        records = clean_df.where(pd.notna(clean_df), None).to_dict(orient="records")
        return {
            "mode": "credentialed" if use_live else "local_fallback",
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
        worksheet_name: str = "AI_Intervention_Sync",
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

        export_out_df = pd.DataFrame(export_rows)
        csv_b64 = _dataframe_to_csv_b64(export_out_df) if fmt in ("both", "csv") else None
        xlsx_b64 = (
            _dataframe_to_xlsx_b64(export_out_df, sheet_name=worksheet_name)
            if fmt in ("both", "xlsx")
            else None
        )

        creds_info = parse_credentials_info(credentials_json)
        use_live = False
        transport: SheetTransport = self._local_transport

        if self._injected_transport is not None:
            use_live = True
            transport = self._injected_transport
        elif creds_info is not None and is_gspread_installed() and (sheet_id or "").strip():
            use_live = True
            transport = GSpreadTransport(creds_info)
        elif not allow_fallback:
            raise GoogleSheetsUnavailableError(
                "Google Sheets export unavailable (missing credentials, sheet_id, or gspread) and fallback disabled.",
                "تعذر التصدير إلى Google Sheets بسبب نقص بيانات الاعتماد أو معرف الجدول.",
            )

        rows_synced = transport.write_records(
            sheet_id or "local_default", worksheet_name, export_rows
        )
        mode: Literal["credentialed", "local_fallback"] = (
            "credentialed" if use_live else "local_fallback"
        )
        msg_ar = (
            f"تمت مزامنة {rows_synced} سجل طالب بنجاح مع ورقة '{worksheet_name}' في Google Sheets."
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
