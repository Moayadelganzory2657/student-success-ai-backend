#!/usr/bin/env python3
"""Demo cohort seed + junk-duplicate cleanup plan for سند (script only).

Safety contract (hard):
- Default is a **dry run**: it prints a JSON report and writes nothing.
- ``--apply`` additionally requires ``--confirm-apply`` AND the env var
  ``SANAD_DEMO_SEED_CONFIRM=نعم``; without all three it refuses.
- Cleanup is *planned*, never silently executed: duplicate student rows
  cannot be deleted through the Apps Script webhook at all (there is no
  delete-student action), so they are only reported. Duplicate contacts
  are deleted only under ``--apply --cleanup-contacts``.
- Demo data is unmistakably labeled: student ids ``DEMO-STU-###``, names
  «طالب تجريبي ###», classes «تجريبي - …», ``demo`` field «نعم (تجريبي)».
  No real student data, no real emails (``@example.test`` only).

The cohort is deterministic (fixed seed): 3 demo classes x 12 students
with realistic correlated features (grades/absences/failures/study time
drive a simple risk heuristic), 2 months of subject grades, monthly
report sections, interventions for the highest-risk demo students, and
demo tasks. Re-running ``--apply`` upserts the same ids (idempotent).

Usage:
    python scripts/seed_demo_data.py                 # dry-run report
    python scripts/seed_demo_data.py --students 36 --month 2026-12
    SANAD_DEMO_SEED_CONFIRM=نعم python scripts/seed_demo_data.py \
        --apply --confirm-apply                      # writes via webhook
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEMO_PREFIX = "DEMO-STU-"
DEMO_CLASSES = (
    ("تجريبي - أول متوسط أ", "أول متوسط"),
    ("تجريبي - أول متوسط ب", "أول متوسط"),
    ("تجريبي - ثاني متوسط أ", "ثاني متوسط"),
)
DEMO_TEACHERS = (
    ("demo-teacher-1@example.test", "معلم تجريبي 1", DEMO_CLASSES[0][0]),
    ("demo-teacher-2@example.test", "معلم تجريبي 2", DEMO_CLASSES[1][0]),
    ("demo-teacher-3@example.test", "معلم تجريبي 3", DEMO_CLASSES[2][0]),
)
SUBJECTS_AR = ("الرياضيات", "اللغة العربية", "العلوم", "اللغة الإنجليزية")
# Ids/names that look like junk rows left by manual testing.
_JUNK_MARKERS = ("test", "xxx", "تجربة", "حذف", "junk", "asdf", "0000")


def _risk_percent(g1: float, absences: int, failures: int,
                  studytime: int) -> float:
    """Simple transparent heuristic for demo rows only (not the ML model)."""
    score = (
        (20 - g1) * 3.2
        + min(absences, 30) * 0.9
        + failures * 9
        + (4 - studytime) * 4
    )
    return round(max(2.0, min(97.0, score)), 1)


def _risk_level(percent: float) -> str:
    return "High" if percent >= 65 else "Medium" if percent >= 40 else "Low"


def build_demo_cohort(
    count: int = 36, *, seed: int = 20270102, month: str = "2026-12"
) -> dict[str, Any]:
    """Deterministic anonymized demo cohort (students/grades/reports/...)."""
    rng = random.Random(seed)
    students: list[dict[str, Any]] = []
    for i in range(1, count + 1):
        class_name, grade = DEMO_CLASSES[(i - 1) % len(DEMO_CLASSES)]
        # Latent ability drives grades/absences together (realistic spread:
        # most students fine, a tail genuinely at risk).
        ability = rng.betavariate(2.2, 1.6)  # 0..1, mean ~0.58
        g1 = round(max(0.0, min(20.0, ability * 17 + rng.gauss(1.5, 2.2))), 1)
        g2 = round(max(0.0, min(20.0, g1 + rng.gauss(0.4, 1.6))), 1)
        absences = max(0, int(rng.gauss((1 - ability) * 14, 4)))
        failures = 0 if ability > 0.35 else rng.choice((0, 1, 1, 2))
        studytime = max(1, min(4, round(ability * 3 + rng.gauss(0.6, 0.7))))
        percent = _risk_percent(g1, absences, failures, studytime)
        sid = f"{DEMO_PREFIX}{i:03d}"
        students.append({
            "student_id": sid,
            "الاسم": f"طالب تجريبي {i:03d}",
            "name": f"طالب تجريبي {i:03d}",
            "الفصل": class_name,
            "class_name": class_name,
            "grade": grade,
            "demo": "نعم (تجريبي)",
            "school": "GP",
            "sex": rng.choice(("F", "M")),
            "age": rng.choice((13, 14, 14, 15)),
            "address": rng.choice(("U", "U", "R")),
            "famsize": rng.choice(("GT3", "LE3")),
            "Pstatus": rng.choice(("T", "T", "A")),
            "Medu": rng.randint(1, 4), "Fedu": rng.randint(1, 4),
            "Mjob": rng.choice(("at_home", "services", "teacher", "other")),
            "Fjob": rng.choice(("services", "teacher", "other", "health")),
            "reason": rng.choice(("course", "home", "reputation")),
            "guardian": rng.choice(("mother", "father", "other")),
            "traveltime": rng.randint(1, 3),
            "studytime": studytime,
            "failures": failures,
            "schoolsup": "yes" if percent >= 65 else "no",
            "famsup": rng.choice(("yes", "no")),
            "paid": rng.choice(("yes", "no")),
            "activities": rng.choice(("yes", "no")),
            "nursery": "yes",
            "higher": "yes" if ability > 0.3 else "no",
            "internet": rng.choice(("yes", "yes", "no")),
            "romantic": "no",
            "famrel": rng.randint(3, 5), "freetime": rng.randint(2, 4),
            "goout": rng.randint(1, 4),
            "Dalc": 1, "Walc": 1,
            "health": rng.randint(3, 5),
            "absences": absences,
            "G1": g1, "G2": g2, "subject": "Math",
            "risk_percent": percent,
            "risk_level": _risk_level(percent),
        })

    prev_month = _previous_month(month)
    subject_grades: list[dict[str, Any]] = []
    report_sections: list[dict[str, Any]] = []
    for student in students:
        for m, base in ((prev_month, student["G1"]), (month, student["G2"])):
            if not m:
                continue
            for subject in SUBJECTS_AR:
                pct = max(5.0, min(100.0, base * 5 + rng.gauss(0, 7)))
                subject_grades.append({
                    "student_id": student["student_id"], "month": m,
                    "subject": subject, "grade_percent": round(pct, 1),
                    "teacher_notes": "درجة تجريبية",
                    "source_reference": "بيانات تجريبية (seed)",
                    "entered_by": "demo-seed@example.test",
                    "entered_by_role": "admin",
                })
            report_sections.append({
                "student_id": student["student_id"], "month": m,
                "generated_at": f"{m}-28T09:00:00+00:00",
                "risk_level": student["risk_level"],
                "risk_percent": student["risk_percent"],
                "report_text": (
                    f"تقرير شهري تجريبي للطالب {student['student_id']} "
                    f"لشهر {m}: مستوى الخطورة {student['risk_level']} "
                    f"({student['risk_percent']}٪). بيانات تجريبية للعرض فقط."
                ),
                "ai_used": False, "ai_model_version": "demo-seed",
                "class_name": student["class_name"],
            })

    interventions: list[dict[str, Any]] = []
    for student in sorted(students, key=lambda s: -s["risk_percent"])[:8]:
        interventions.append({
            "student_id": student["student_id"],
            "action": "متابعة تجريبية: خطة دعم أكاديمي",
            "result": "قيد المتابعة",
            "notes": "تدخل تجريبي ضمن بيانات العرض (seed).",
            "created_by": "demo-seed@example.test",
            "created_by_role": "counselor",
        })

    contacts = [{
        "name": name, "role": "معلم", "email": email,
        "student_id": "", "class_name": class_name,
        "access": "فصل", "active": True,
    } for email, name, class_name in DEMO_TEACHERS]

    return {
        "students": students,
        "subject_grades": subject_grades,
        "report_sections": report_sections,
        "interventions": interventions,
        "contacts": contacts,
        "month": month,
    }


def _previous_month(month: str) -> str:
    try:
        year, mon = int(month[:4]), int(month[5:7])
    except (ValueError, IndexError):
        return ""
    if mon == 1:
        return f"{year - 1}-12"
    return f"{year}-{mon - 1:02d}"


def plan_cleanup(
    students: list[dict[str, Any]],
    contacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Dry-run cleanup plan: junk/duplicate rows, nothing deleted here.

    Student duplicates/junk are report-only (no delete-student webhook
    action); contact duplicates list the exact rows a confirmed
    ``--cleanup-contacts`` apply would delete (keeping the first).
    """
    ids = [str(s.get("student_id") or "").strip() for s in students
           if isinstance(s, dict)]
    duplicate_ids = sorted(
        sid for sid, n in Counter(ids).items() if sid and n > 1)
    junk_students = sorted({
        sid for sid in ids
        if sid and not sid.startswith(DEMO_PREFIX)
        and any(marker in sid.lower() for marker in _JUNK_MARKERS)
    })
    missing_id = sum(1 for sid in ids if not sid)

    contact_keys: Counter = Counter()
    for contact in contacts or []:
        if not isinstance(contact, dict):
            continue
        key = (
            str(contact.get("email") or contact.get("البريد_الإلكتروني")
                or "").strip().lower(),
            str(contact.get("role") or contact.get("الدور") or "").strip(),
            str(contact.get("student_id") or "").strip(),
        )
        if key[0]:
            contact_keys[key] += 1
    duplicate_contacts = [
        {"email": email, "role": role, "student_id": sid, "rows": n,
         "delete_rows": n - 1}
        for (email, role, sid), n in sorted(contact_keys.items()) if n > 1
    ]
    return {
        "students_total": len(ids),
        "duplicate_student_ids": duplicate_ids,
        "junk_student_ids": junk_students,
        "students_missing_id": missing_id,
        "duplicate_contacts": duplicate_contacts,
        "notes_ar": (
            "حذف صفوف الطلاب غير متاح عبر رابط المزامنة (لا يوجد إجراء "
            "حذف طالب)؛ التكرارات تُبلَّغ هنا فقط وتُحذف يدويًا من "
            "الجدول. تكرارات جهات الاتصال تُحذف فقط مع --apply "
            "--cleanup-contacts والتأكيدات الكاملة."
        ),
    }


def dry_run_report(
    cohort: dict[str, Any],
    existing_students: list[dict[str, Any]] | None = None,
    existing_contacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    students = cohort["students"]
    risk = Counter(s["risk_level"] for s in students)
    return {
        "mode": "dry-run",
        "writes": 0,
        "demo_cohort": {
            "students": len(students),
            "classes": sorted({s["class_name"] for s in students}),
            "risk_counts": dict(risk),
            "subject_grades": len(cohort["subject_grades"]),
            "report_sections": len(cohort["report_sections"]),
            "interventions": len(cohort["interventions"]),
            "teacher_contacts": len(cohort["contacts"]),
            "month": cohort["month"],
            "label_ar": "كل البيانات موسومة تجريبية (DEMO-STU / طالب تجريبي).",
        },
        "cleanup_plan": plan_cleanup(
            existing_students or [], existing_contacts or []),
        "existing_data_checked": existing_students is not None,
    }


def apply_seed(transport: Any, cohort: dict[str, Any], *,
               cleanup_contacts: bool = False,
               existing_contacts: list[dict[str, Any]] | None = None
               ) -> dict[str, Any]:
    """Write the demo cohort via the existing webhook actions (upserts)."""
    result: dict[str, Any] = {}
    result["students_synced"] = transport.write_records(
        "", "الطلاب", cohort["students"])
    result["contacts"] = transport.upsert_contacts(cohort["contacts"])
    for grade in cohort["subject_grades"]:
        transport.upsert_subject_grade(grade)
    result["subject_grades"] = len(cohort["subject_grades"])
    for section in cohort["report_sections"]:
        transport.save_report_section(section)
    result["report_sections"] = len(cohort["report_sections"])
    for intervention in cohort["interventions"]:
        transport.add_intervention(intervention)
    result["interventions"] = len(cohort["interventions"])
    if cleanup_contacts:
        plan = plan_cleanup([], existing_contacts or [])
        deleted = 0
        for dup in plan["duplicate_contacts"]:
            for _ in range(dup["delete_rows"]):
                transport.delete_contact(
                    dup["email"], role=dup["role"],
                    student_id=dup["student_id"])
                deleted += 1
        result["duplicate_contacts_deleted"] = deleted
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--students", type=int, default=36)
    parser.add_argument("--month", default="2026-12")
    parser.add_argument("--apply", action="store_true",
                        help="write via the Apps Script webhook")
    parser.add_argument("--confirm-apply", action="store_true")
    parser.add_argument("--cleanup-contacts", action="store_true",
                        help="with --apply: delete duplicate contact rows")
    parser.add_argument("--check-existing", action="store_true",
                        help="read existing students/contacts for the "
                             "cleanup plan (read-only)")
    args = parser.parse_args(argv)

    cohort = build_demo_cohort(args.students, month=args.month)
    transport = None
    existing_students = existing_contacts = None
    if args.check_existing or args.apply:
        from backend.core.google_sheets import AppsScriptTransport

        transport = AppsScriptTransport.from_settings()
        if transport is None:
            print(json.dumps(
                {"error": "webhook_not_configured",
                 "message_ar": "رابط مزامنة جداول البيانات غير مضبوط."},
                ensure_ascii=False))
            return 2
        existing_students = transport.read_records("", "الطلاب")
        existing_contacts = transport.list_contacts()

    report = dry_run_report(cohort, existing_students, existing_contacts)
    if not args.apply:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if not args.confirm_apply or \
            os.environ.get("SANAD_DEMO_SEED_CONFIRM") != "نعم":
        print(json.dumps(
            {"error": "confirmation_required",
             "message_ar": "الكتابة تتطلب --confirm-apply ومتغير البيئة "
                           "SANAD_DEMO_SEED_CONFIRM=نعم. لم يُكتب شيء.",
             "dry_run": report},
            ensure_ascii=False, indent=2))
        return 3
    applied = apply_seed(
        transport, cohort, cleanup_contacts=args.cleanup_contacts,
        existing_contacts=existing_contacts)
    print(json.dumps(
        {"mode": "applied", "result": applied, "plan": report},
        ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
