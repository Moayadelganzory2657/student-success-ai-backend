"""Automation tests for سند backend (pipelines, approvals, RBAC).

Fabricated tokens only, anonymized fake students, mocked Apps Script
transport — no real codes/passwords/data, nothing sent anywhere.

Run: python -m pytest tests/test_automation.py -q
"""

from __future__ import annotations

import itertools
import os
import sys
import threading

os.environ.setdefault("APP_SECRET", "test-secret-for-automation")
os.environ.setdefault("APP_API_KEY", "test-api-key-for-automation")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")
os.environ.setdefault("ADMIN_EMAILS", "boss@example.test")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.core import automation  # noqa: E402
from backend.core.auth import issue_token  # noqa: E402
from backend.core.google_sheets import GoogleSheetsError  # noqa: E402
from backend.core.ml_engine import load_default_data  # noqa: E402

SETTINGS = main.get_settings()
SECRET = SETTINGS.APP_SECRET
assert SECRET, "APP_SECRET must be set for automation tests"


def _fake_students() -> list[dict]:
    rows = load_default_data().head(6).to_dict(orient="records")
    students = []
    for i, row in enumerate(rows):
        rec = {k: (v.item() if hasattr(v, "item") else v) for k, v in row.items()}
        rec["student_id"] = f"STU-90{i:02d}"
        rec["الاسم"] = f"طالب اختبار {i}"
        rec["الفصل"] = "أ-1"
        # Extreme risk signals so the scan must flag High/Medium.
        rec.update({"G1": 2, "absences": 25, "failures": 2, "studytime": 1})
        students.append(rec)
    return students


class FakeTransport:
    """In-memory Apps Script webhook stand-in."""

    def __init__(self) -> None:
        self.students = _fake_students()
        self.created_interventions: list[dict] = []
        self.sync_calls = 0
        self.monthly_email_calls = 0
        self.fail_intervention = False

    def read_records(self, sheet_id, worksheet_name):
        return [dict(s) for s in self.students]

    def sync_contacts_access(self):
        self.sync_calls += 1
        return {"ok": True, "granted": 3, "revoked": 1, "skipped": []}

    def add_intervention(self, payload):
        if self.fail_intervention:
            raise GoogleSheetsError("webhook down", "تعذر الوصول", status_code=502)
        self.created_interventions.append(dict(payload))
        return {"ok": True, "id": "INT-AUTO-1"}

    def send_monthly_emails(self, month, test_mode, test_emails):
        self.monthly_email_calls += 1
        return {"sent": 0}

    def append_audit(self, entry):
        return {"ok": True}


FAKE = FakeTransport()
AUDIT_CALLS: list[dict] = []


def _capture_audit(**kwargs):
    AUDIT_CALLS.append(dict(kwargs))


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    automation.reset_state()
    AUDIT_CALLS.clear()
    FAKE.created_interventions.clear()
    FAKE.sync_calls = 0
    FAKE.monthly_email_calls = 0
    FAKE.fail_intervention = False
    monkeypatch.setattr(main, "audit_log", _capture_audit)
    monkeypatch.setattr(automation, "audit_log", _capture_audit)
    monkeypatch.setattr(
        main.AppsScriptTransport, "from_settings",
        classmethod(lambda cls: FAKE),
    )
    yield
    automation.reset_state()


client = TestClient(main.app)
_ip_counter = itertools.count(1)


def headers(role: str, **claims) -> dict:
    token = issue_token(
        SECRET, email=f"{role}@example.test", role=role, **claims)
    return {"Authorization": f"Bearer {token}",
            "X-Forwarded-For": f"10.1.0.{next(_ip_counter) % 250 + 1}"}


ADMIN = lambda: headers("admin")  # noqa: E731
COUNSELOR = lambda: headers("counselor")  # noqa: E731
TEACHER = lambda: headers("teacher", class_name="أ-1")  # noqa: E731
PARENT = lambda: headers("parent", student_id="STU-9000")  # noqa: E731


# ---------------------------------------------------------------------------
# Pure logic: pipelines / schedules / suggestions
# ---------------------------------------------------------------------------

def test_pipeline_definitions_complete():
    assert set(automation.PIPELINE_IDS) == {
        "ai_ingestion", "risk_scan", "intervention_suggestions",
        "monthly_reports", "access_sync", "data_quality",
    }
    for pipeline in automation.PIPELINES.values():
        assert pipeline["name_ar"] and pipeline["description_ar"]
        assert "cron" in pipeline["schedule"]
        assert pipeline["schedule"]["label_ar"]
    assert automation.PIPELINES["monthly_reports"]["sensitive"] is True
    assert automation.PIPELINES["monthly_reports"]["requires_approval"] is True
    assert automation.PIPELINES["ai_ingestion"]["schedule"]["cron"] is None
    assert automation.get_pipeline("nope") is None
    # Returned definitions are copies, not the registry itself.
    automation.get_pipeline("risk_scan")["name_ar"] = "عبث"
    assert automation.PIPELINES["risk_scan"]["name_ar"] != "عبث"


def test_suggestions_high_risk_factors_arabic_priority_due():
    suggestions = automation.suggest_interventions(
        "High", {"absences": 15, "failures": 1, "G1": 5, "studytime": 1})
    assert suggestions
    assert all(s["action_ar"] and s["priority_ar"] for s in suggestions)
    assert all(isinstance(s["due_days"], int) and s["due_days"] >= 1
               for s in suggestions)
    assert suggestions[0]["priority"] == "high"
    actions = " ".join(s["action_ar"] for s in suggestions)
    assert "ولي الأمر" in actions  # absences + high-risk base
    # Sorted by priority then due days; deduplicated.
    keys = [(s["priority"], s["due_days"]) for s in suggestions]
    assert len({s["action_ar"] for s in suggestions}) == len(suggestions)
    assert keys == sorted(
        keys, key=lambda k: ({"high": 0, "medium": 1, "low": 2}[k[0]], k[1]))


def test_suggestions_medium_low_arabic_level_and_drivers():
    medium = automation.suggest_interventions("متوسطة", {"absences": 6})
    assert medium and medium[0]["priority"] in ("medium", "high")
    low = automation.suggest_interventions("Low", {})
    assert len(low) == 1 and low[0]["priority"] == "low"
    assert automation.suggest_interventions("unknown", {}) == []
    # Top-driver dicts: protective drivers never trigger interventions.
    drivers = [
        {"feature": "absences", "direction": "increases_risk", "raw_value": 20},
        {"feature": "failures", "direction": "protective", "raw_value": 0},
    ]
    from_drivers = automation.suggest_interventions("High", drivers)
    assert any(s["factor"] == "absences" for s in from_drivers)
    assert not any(s["factor"] == "failures" for s in from_drivers)
    # Bare feature names apply the strongest rule.
    bare = automation.suggest_interventions("Medium", ["failures"])
    assert any(s["factor"] == "failures" for s in bare)
    # Healthy factors do not trigger factor rules.
    healthy = automation.suggest_interventions(
        "Medium", {"absences": 0, "failures": 0, "G1": 18, "studytime": 4})
    assert all(s["factor"] == "risk_level" for s in healthy)


# ---------------------------------------------------------------------------
# Pure logic: approvals queue + run log
# ---------------------------------------------------------------------------

def test_queue_add_decide_dedupe_and_sanitization():
    audit: list[dict] = []
    queue = automation.ApprovalsQueue(audit_hook=lambda **kw: audit.append(kw))
    item, created = queue.add(
        kind="intervention_suggestion", pipeline="risk_scan",
        title_ar="مقترح", dedupe_key="intervention:STU-1:High",
        payload={"student_id": "STU-1", "الاسم": "سرّي",
                 "email": "x@example.test", "api_token": "nope",
                 "nested": {"phone": "123", "risk_percent": 90}},
        actor="admin@example.test", role="admin",
    )
    assert created and item["status"] == "pending"
    assert item["payload"] == {"student_id": "STU-1",
                               "nested": {"risk_percent": 90}}
    again, created_again = queue.add(
        kind="intervention_suggestion", pipeline="risk_scan",
        title_ar="مقترح مكرر", dedupe_key="intervention:STU-1:High")
    assert not created_again and again["id"] == item["id"]
    assert queue.pending_count() == 1
    decided = queue.decide(item["id"], approve=False,
                           actor="admin@example.test", role="admin")
    assert decided["status"] == "rejected" and decided["decided_by"]
    with pytest.raises(automation.ApprovalAlreadyDecided):
        queue.decide(item["id"], approve=True)
    with pytest.raises(automation.ApprovalNotFound):
        queue.decide("missing", approve=True)
    # After a decision the same dedupe key may be created again.
    _, recreated = queue.add(
        kind="intervention_suggestion", pipeline="risk_scan",
        title_ar="مقترح جديد", dedupe_key="intervention:STU-1:High")
    assert recreated
    assert [a["action"] for a in audit] == [
        "إنشاء طلب اعتماد أتمتة", "رفض طلب أتمتة", "إنشاء طلب اعتماد أتمتة"]
    # Reads are copies: mutating them cannot corrupt the queue.
    snapshot = queue.list()[0]
    snapshot["status"] = "applied"
    assert queue.get(snapshot["id"])["status"] == "pending"


def test_queue_cap_evicts_decided_first_and_thread_safety():
    queue = automation.ApprovalsQueue(max_items=5, audit_hook=lambda **kw: None)
    ids = []
    for i in range(5):
        item, _ = queue.add(kind="k", pipeline="risk_scan", title_ar=f"t{i}")
        ids.append(item["id"])
    queue.decide(ids[0], approve=True)
    queue.add(kind="k", pipeline="risk_scan", title_ar="new")
    remaining = {i["id"] for i in queue.list(limit=50)}
    assert ids[0] not in remaining and len(remaining) == 5

    big = automation.ApprovalsQueue(max_items=1000, audit_hook=lambda **kw: None)

    def _add_many(n: int) -> None:
        for i in range(50):
            big.add(kind="k", pipeline="risk_scan", title_ar=f"t{n}-{i}",
                    dedupe_key=f"k:{n}:{i}")

    threads = [threading.Thread(target=_add_many, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert big.pending_count() == 400


def test_run_log_capped_newest_first():
    log = automation.RunLog(max_runs=3)
    for i in range(5):
        log.record({"pipeline": "risk_scan", "summary_ar": f"run{i}"})
    runs = log.list()
    assert [r["summary_ar"] for r in runs] == ["run4", "run3", "run2"]
    assert log.last_for("risk_scan")["summary_ar"] == "run4"
    assert log.last_for("access_sync") is None


def test_build_status_booleans_only_and_ephemeral_disclosure():
    status = automation.build_status(
        gemini_key_present=False, sheets_transport_present=True,
        queue=automation.ApprovalsQueue(audit_hook=lambda **kw: None),
        runs=automation.RunLog(),
    )
    by_id = {p["id"]: p for p in status["pipelines"]}
    assert by_id["ai_ingestion"]["configured"] is False
    assert by_id["ai_ingestion"]["gemini_key_present"] is False
    assert by_id["access_sync"]["configured"] is True
    assert by_id["risk_scan"]["schedule"]["cron"] == "0 7 * * 0"
    assert status["scheduler"]["active"] is False
    assert status["ephemeral"] is True and status["ephemeral_notice_ar"]
    assert status["pending_approvals_count"] == 0


# ---------------------------------------------------------------------------
# Endpoints: RBAC
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/v1/automation/status", None),
    ("POST", "/api/v1/automation/run", {"pipeline": "data_quality"}),
    ("GET", "/api/v1/automation/approvals", None),
    ("POST", "/api/v1/automation/approvals/abc/decide", {"approve": True}),
])
def test_automation_rbac_401_unauth_403_teacher_parent(method, path, body):
    assert client.request(method, path, json=body).status_code == 401
    for role_headers in (TEACHER, PARENT):
        resp = client.request(method, path, json=body, headers=role_headers())
        assert resp.status_code == 403, (method, path, resp.text)


def test_status_endpoint_admin_and_counselor():
    for role_headers in (ADMIN, COUNSELOR):
        resp = client.get("/api/v1/automation/status", headers=role_headers())
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert {p["id"] for p in body["pipelines"]} == set(automation.PIPELINE_IDS)
        assert body["configured"]["sheets_transport_present"] is True
        assert isinstance(body["configured"]["gemini_key_present"], bool)
        assert body["pending_approvals_count"] == 0
        assert body["recent_runs"] == []
        assert body["ephemeral_notice_ar"]
        # No secret material anywhere in the payload.
        assert SETTINGS.GEMINI_API_KEY == "" or \
            SETTINGS.GEMINI_API_KEY not in resp.text


# ---------------------------------------------------------------------------
# Endpoints: runs
# ---------------------------------------------------------------------------

def test_run_unknown_pipeline_422_and_audited():
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "nope"}, headers=ADMIN())
    assert resp.status_code == 422
    assert any("غير معروف" in str(c.get("details", "")) for c in AUDIT_CALLS)


def test_run_ai_ingestion_status_only():
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "ai_ingestion"}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["extract_endpoint"] == "/api/v1/entry/extract-result"
    assert body["human_confirmation_required"] is True
    assert body["auto_applied"] is False and body["approvals_created"] == 0
    assert isinstance(body["gemini_key_present"], bool)


def test_run_access_sync_executes_and_audits():
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "access_sync"}, headers=COUNSELOR())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"]["granted"] == 3 and "ok" not in body["result"]
    assert FAKE.sync_calls == 1
    assert any("مزامنة صلاحيات" in str(c.get("action", "")) for c in AUDIT_CALLS)
    status = client.get("/api/v1/automation/status", headers=ADMIN()).json()
    assert status["recent_runs"][0]["pipeline"] == "access_sync"


def test_run_access_sync_without_transport_503(monkeypatch):
    monkeypatch.setattr(main.AppsScriptTransport, "from_settings",
                        classmethod(lambda cls: None))
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "access_sync"}, headers=ADMIN())
    assert resp.status_code == 503
    status = client.get("/api/v1/automation/status", headers=ADMIN()).json()
    assert status["recent_runs"][0]["status"] == "failed"


def test_run_data_quality_sheet_and_sample_fallback(monkeypatch):
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "data_quality"}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "google_sheets"
    assert body["report"]["total_records"] == len(FAKE.students)

    monkeypatch.setattr(main.AppsScriptTransport, "from_settings",
                        classmethod(lambda cls: None))
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "data_quality"}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"] == "sample_cohort"


def test_run_risk_scan_creates_approvals_not_auto_apply_and_dedupes():
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "risk_scan", "limit": 10},
                       headers=ADMIN())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "google_sheets"
    assert body["total_students"] == len(FAKE.students)
    assert body["high_risk_count"] + body["medium_risk_count"] >= 1
    assert body["approvals_created"] >= 1
    assert body["auto_applied"] is False
    assert FAKE.created_interventions == []  # nothing applied without approval

    approvals = client.get(
        "/api/v1/automation/approvals?status=pending", headers=ADMIN()).json()
    assert approvals["pending_count"] == body["approvals_created"]
    item = approvals["approvals"][0]
    assert item["kind"] == "intervention_suggestion"
    assert item["payload"]["suggestions"]
    assert "الاسم" not in str(item["payload"])  # anonymized IDs only

    # Re-running dedupes pending items instead of piling up duplicates.
    resp2 = client.post("/api/v1/automation/run",
                        json={"pipeline": "intervention_suggestions",
                              "limit": 10},
                        headers=ADMIN())
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["approvals_created"] == 0
    assert resp2.json()["approvals_deduped"] >= 1


def test_run_risk_scan_sample_cohort_fallback_disclosed(monkeypatch):
    monkeypatch.setattr(main.AppsScriptTransport, "from_settings",
                        classmethod(lambda cls: None))
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "risk_scan", "limit": 5},
                       headers=ADMIN())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["source"] == "sample_cohort"
    assert body["approvals_created"] == 5
    assert "العينة" in body["message_ar"]


def test_run_monthly_reports_only_creates_approval():
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "monthly_reports",
                             "month": "2027-01"},
                       headers=ADMIN())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "approval_requested"
    assert body["approvals_created"] == 1 and body["auto_applied"] is False
    assert FAKE.monthly_email_calls == 0  # no email without approval
    again = client.post("/api/v1/automation/run",
                        json={"pipeline": "monthly_reports",
                              "month": "2027-01"},
                        headers=ADMIN())
    assert again.json()["approvals_created"] == 0
    assert again.json()["approvals_deduped"] == 1


# ---------------------------------------------------------------------------
# Endpoints: approvals decide
# ---------------------------------------------------------------------------

def _create_intervention_approval() -> str:
    resp = client.post("/api/v1/automation/run",
                       json={"pipeline": "risk_scan", "limit": 10},
                       headers=ADMIN())
    assert resp.status_code == 200, resp.text
    return resp.json()["approval_ids"][0]


def test_decide_approve_intervention_applies_via_transport():
    approval_id = _create_intervention_approval()
    resp = client.post(
        f"/api/v1/automation/approvals/{approval_id}/decide",
        json={"approve": True}, headers=COUNSELOR())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] is True
    assert body["approval"]["status"] == "applied"
    assert len(FAKE.created_interventions) == 1
    intervention = FAKE.created_interventions[0]
    assert intervention["student_id"].startswith("STU-90")
    assert intervention["action"] and intervention["created_by_role"] == "counselor"
    assert any("تطبيق اعتماد" in str(c.get("action", "")) for c in AUDIT_CALLS)
    # Double-decide is a conflict, unknown id is 404.
    again = client.post(
        f"/api/v1/automation/approvals/{approval_id}/decide",
        json={"approve": True}, headers=ADMIN())
    assert again.status_code == 409
    missing = client.post(
        "/api/v1/automation/approvals/deadbeef/decide",
        json={"approve": True}, headers=ADMIN())
    assert missing.status_code == 404


def test_decide_reject_applies_nothing():
    approval_id = _create_intervention_approval()
    resp = client.post(
        f"/api/v1/automation/approvals/{approval_id}/decide",
        json={"approve": False, "note": "غير مناسب الآن"}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    assert resp.json()["approval"]["status"] == "rejected"
    assert resp.json()["applied"] is False
    assert FAKE.created_interventions == []


def test_decide_approve_monthly_pending_manual_trigger_no_email():
    run = client.post("/api/v1/automation/run",
                      json={"pipeline": "monthly_reports", "month": "2027-01"},
                      headers=ADMIN())
    approval_id = run.json()["approval_ids"][0]
    resp = client.post(
        f"/api/v1/automation/approvals/{approval_id}/decide",
        json={"approve": True}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["approval"]["status"] == "approved_pending_manual_trigger"
    assert body["applied"] is False
    assert "monthly-run" in body["next_step_ar"]
    assert FAKE.monthly_email_calls == 0


def test_decide_approve_intervention_apply_failure_recorded():
    approval_id = _create_intervention_approval()
    FAKE.fail_intervention = True
    resp = client.post(
        f"/api/v1/automation/approvals/{approval_id}/decide",
        json={"approve": True}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    assert resp.json()["approval"]["status"] == "apply_failed"
    assert resp.json()["applied"] is False
    assert any("فشل تطبيق" in str(c.get("action", "")) for c in AUDIT_CALLS)


def test_decide_approve_intervention_without_transport_pending_manual(monkeypatch):
    approval_id = _create_intervention_approval()
    monkeypatch.setattr(main.AppsScriptTransport, "from_settings",
                        classmethod(lambda cls: None))
    resp = client.post(
        f"/api/v1/automation/approvals/{approval_id}/decide",
        json={"approve": True}, headers=ADMIN())
    assert resp.status_code == 200, resp.text
    assert resp.json()["approval"]["status"] == \
        "approved_pending_manual_trigger"
    assert FAKE.created_interventions == []


def test_approvals_list_status_filter_validation():
    resp = client.get("/api/v1/automation/approvals?status=bogus",
                      headers=ADMIN())
    assert resp.status_code == 422
    resp = client.get("/api/v1/automation/approvals", headers=COUNSELOR())
    assert resp.status_code == 200
    assert resp.json()["ephemeral"] is True
