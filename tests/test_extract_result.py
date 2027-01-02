"""Tests for POST /api/v1/entry/extract-result (استخراج كشف نتيجة).

Gemini is always mocked — no real key, file, or student data. Fabricated
tokens only, anonymized fake fields.

Run: python -m pytest tests/test_extract_result.py -q
"""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

os.environ.setdefault("APP_SECRET", "test-secret-for-extract-result")
os.environ.setdefault("APP_API_KEY", "test-api-key-for-extract")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.core import result_extraction  # noqa: E402
from backend.core.auth import issue_token  # noqa: E402

SECRET = main.get_settings().APP_SECRET
client = TestClient(main.app, raise_server_exceptions=False)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF_BYTES = b"%PDF-1.7\n" + b"\x00" * 64

FAKE_EXTRACTION = {
    "student_id": "STU-1001",
    "student_name": "اسم يجب حذفه",
    "الاسم": "اسم يجب حذفه أيضًا",
    "month": "2026-12",
    "class_name": "أ-1",
    "overall_percent": 87.5,
    "absences": 2,
    "subjects": [
        {"subject": "رياضيات", "grade_raw": 45, "subject_max": 50,
         "grade_percent": None, "confidence": 0.95, "name": "x"},
        {"subject": "عربي", "grade_raw": None, "subject_max": None,
         "grade_percent": 80, "confidence": 0.8},
    ],
    "field_confidence": {"student_id": 0.9, "month": 0.85},
    "confidence": 0.88,
    "missing_fields": [],
}


def _headers(role: str) -> dict[str, str]:
    token = issue_token(
        SECRET, email=f"{role}@example.test", role=role,
        student_id="STU-1001" if role == "parent" else "",
        class_name="أ-1" if role == "teacher" else "",
    )
    return {"Authorization": f"Bearer {token}"}


def _post(role: str | None, data: bytes = PNG_BYTES,
          filename: str = "result.png", mime: str = "image/png"):
    return client.post(
        "/api/v1/entry/extract-result",
        headers=_headers(role) if role else {},
        files={"file": (filename, data, mime)},
    )


@pytest.fixture
def mock_extractor(monkeypatch):
    calls: list[tuple[int, str]] = []

    def fake(file_bytes: bytes, mime_type: str):
        calls.append((len(file_bytes), mime_type))
        return json.loads(json.dumps(FAKE_EXTRACTION))

    monkeypatch.setattr(main, "extract_result_document", fake)
    return calls


def test_unauthenticated_gets_401(mock_extractor):
    assert _post(None).status_code == 401
    assert mock_extractor == []


def test_parent_forbidden(mock_extractor):
    assert _post("parent").status_code == 403
    assert mock_extractor == []


@pytest.mark.parametrize("role", ["admin", "counselor", "teacher"])
def test_staff_success_strips_names(mock_extractor, role):
    response = _post(role)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["student_id"] == "STU-1001"
    assert body["month"] == "2026-12"
    assert body["overall_percent"] == 87.5
    assert body["confidence"] == 0.88
    assert body["field_confidence"]["student_id"] == 0.9
    assert body["missing_fields"] == []
    # grade_percent derived from raw/max; names stripped everywhere
    assert body["subjects"][0]["grade_percent"] == 90.0
    dumped = json.dumps(body, ensure_ascii=False)
    assert "اسم يجب حذفه" not in dumped
    assert "student_name" not in dumped and '"name"' not in dumped
    assert mock_extractor == [(len(PNG_BYTES), "image/png")]


def test_pdf_accepted(mock_extractor):
    response = _post("teacher", PDF_BYTES, "result.pdf", "application/pdf")
    assert response.status_code == 200, response.text
    assert mock_extractor == [(len(PDF_BYTES), "application/pdf")]


def test_unsupported_mime_415(mock_extractor):
    response = _post("teacher", b"plain text", "result.txt", "text/plain")
    assert response.status_code == 415
    assert mock_extractor == []


def test_spoofed_mime_415(mock_extractor):
    response = _post("teacher", b"not really a png", "result.png", "image/png")
    assert response.status_code == 415
    assert mock_extractor == []


def test_oversized_file_413(mock_extractor):
    big = PNG_BYTES + b"\x00" * (10 * 1024 * 1024)
    assert _post("teacher", big).status_code == 413
    assert mock_extractor == []


def test_empty_file_422(mock_extractor):
    assert _post("teacher", b"").status_code == 422
    assert mock_extractor == []


def test_sanitize_missing_and_clamps():
    out = result_extraction.sanitize_extraction({
        "student_name": "x",
        "month": "ديسمبر",
        "overall_percent": 140,
        "subjects": [{"subject": "علوم", "grade_percent": -5, "confidence": 2}],
        "confidence": 1.7,
    })
    assert out["student_id"] is None
    assert out["month"] is None
    assert out["overall_percent"] == 100.0
    assert out["subjects"][0]["grade_percent"] == 0.0
    assert out["subjects"][0]["confidence"] == 1.0
    assert out["confidence"] == 1.0
    assert set(out["missing_fields"]) >= {
        "student_id", "month", "class_name", "absences"}
    assert "student_name" not in out


def test_gemini_call_is_mocked_and_key_stays_server_side(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            text = json.dumps(FAKE_EXTRACTION, ensure_ascii=False)
            return {"candidates": [{"content": {"parts": [{"text": text}]}}]}

    class FakeClient:
        def __init__(self, timeout=None):
            captured["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None):
            captured.update(url=url, headers=headers, payload=json)
            return FakeResponse()

    monkeypatch.setattr(
        result_extraction, "get_settings",
        lambda: SimpleNamespace(
            GEMINI_API_KEY="test-gemini-key", GEMINI_MODEL="gemini-3.5-flash-lite"),
    )
    monkeypatch.setattr(result_extraction.httpx, "Client", FakeClient)

    out = result_extraction.extract_result_document(PNG_BYTES, "image/png")
    assert out["student_id"] == "STU-1001"
    assert "student_name" not in out
    # key travels in the header only, never in the request body/prompt
    assert captured["headers"]["x-goog-api-key"] == "test-gemini-key"
    assert "test-gemini-key" not in json.dumps(captured["payload"])
    part = captured["payload"]["contents"][0]["parts"][1]["inline_data"]
    assert part["mime_type"] == "image/png" and part["data"]


def test_missing_gemini_key_is_503(monkeypatch):
    monkeypatch.setattr(
        result_extraction, "get_settings",
        lambda: SimpleNamespace(GEMINI_API_KEY="", GEMINI_MODEL=""),
    )
    with pytest.raises(result_extraction.ExtractionError) as excinfo:
        result_extraction.extract_result_document(PNG_BYTES, "image/png")
    assert excinfo.value.status_code == 503
