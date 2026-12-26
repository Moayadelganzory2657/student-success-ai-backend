"""Grounded Social Work & Behavioral Psychology Intervention & Student Improvement Plan Engine."""

from __future__ import annotations

from typing import Any, Literal

import pandas as pd

from backend.core.sources_catalog import get_source_by_id

HorizonType = Literal["early", "late"]


def _get_val(row: pd.Series | dict[str, Any], col: str) -> Any:
    if isinstance(row, pd.Series):
        return row[col] if col in row.index else None
    return row.get(col)


def _safe_num(row: pd.Series | dict[str, Any], col: str, default: float | None = None) -> float | None:
    raw = _get_val(row, col)
    if raw is None:
        return default
    val = pd.to_numeric(raw, errors="coerce")
    return default if pd.isna(val) else float(val)


def _safe_str(row: pd.Series | dict[str, Any], col: str, default: str = "") -> str:
    raw = _get_val(row, col)
    if raw is None or pd.isna(raw):
        return default
    return str(raw).strip()


def _citation_payload(source_id: str) -> dict[str, Any]:
    src = get_source_by_id(source_id)
    if src is None:
        raise KeyError(f"Source ID '{source_id}' not found in sources_manifest.json")
    return {
        "source_id": src["source_id"],
        "domain": src["domain"],
        "title": src["title"],
        "title_ar": src.get("title_ar", src["title"]),
        "authors": src.get("authors", []),
        "year": src.get("year"),
        "citation_apa": src["citation_apa"],
        "source_url": src["source_url"],
        "local_file": src["local_file"],
    }


def _framework_meta(source_id: str) -> tuple[str, str]:
    src = get_source_by_id(source_id)
    if src and src.get("frameworks"):
        fw = src["frameworks"][0]
        return fw.get("name_ar", src["title"]), fw.get("name_en", src["title"])
    return (src.get("title_ar", "") if src else ""), (src.get("title", "") if src else "")


def _make_rec(
    rec_id: str,
    domain: Literal["social_work", "behavioral_psychology", "academic"],
    category_ar: str,
    category_en: str,
    detail_ar: str,
    detail_en: str,
    source_ids: list[str],
) -> dict[str, Any]:
    primary_sid = source_ids[0]
    fw_ar, fw_en = _framework_meta(primary_sid)
    citations = [_citation_payload(sid) for sid in source_ids]
    return {
        "id": rec_id,
        "domain": domain,
        "category": f"{category_en} | {category_ar}",
        "category_ar": category_ar,
        "category_en": category_en,
        "detail": f"{detail_ar} ({', '.join(source_ids)})",
        "detail_ar": detail_ar,
        "detail_en": detail_en,
        "framework_name_ar": fw_ar,
        "framework_name_en": fw_en,
        "source_ids": list(source_ids),
        "citations": citations,
    }


def get_grounded_recommendations(
    row: pd.Series | dict[str, Any],
    horizon: HorizonType = "early",
) -> list[dict[str, Any]]:
    """
    Generate evidence-grounded Social Work & Behavioral Psychology interventions.
    Strictly enforces horizon isolation:
      - In 'early' mode, G2 and G3 are NEVER read or referenced.
      - In 'late' mode, G3 is NEVER read or referenced.
    """
    recs: list[dict[str, Any]] = []
    risk_level = _safe_str(row, "risk_level", "Low") or "Low"

    g1 = _safe_num(row, "G1")
    # Strict anti-leakage guard: read G2 ONLY in 'late' mode; never read G3
    g2 = _safe_num(row, "G2") if horizon == "late" else None

    absences = _safe_num(row, "absences")
    failures = _safe_num(row, "failures")
    studytime = _safe_num(row, "studytime")
    goout = _safe_num(row, "goout")
    famrel = _safe_num(row, "famrel")
    health = _safe_num(row, "health")
    dalc = _safe_num(row, "Dalc")
    walc = _safe_num(row, "Walc")

    schoolsup = _safe_str(row, "schoolsup").lower()
    famsup = _safe_str(row, "famsup").lower()
    higher = _safe_str(row, "higher").lower()
    guardian = _safe_str(row, "guardian").lower()
    internet = _safe_str(row, "internet").lower()
    subject = _safe_str(row, "subject", "Course") or "Course"
    subject_ar = "الرياضيات" if subject == "Math" else ("اللغة البرتغالية" if subject == "Portuguese" else subject)

    # 1. Tiered MTSS / PBIS + Psychosocial Triage (SW-03, BP-03)
    if risk_level == "High":
        recs.append(
            _make_rec(
                rec_id="REC-TIER3-WRAP",
                domain="behavioral_psychology",
                category_ar="خطة دعم مكثفة متعددة التخصصات (المستوى الثالث MTSS/PBIS)",
                category_en="Tier 3 Intensive Individualized Support Plan",
                detail_ar=(
                    "تفعيل خطة تدخل فردية موثقة لمدة 3 أسابيع بمراجعة نصف أسبوعية وفق نموذج الدعم متعدد المستويات "
                    "(PBIS Tier 3) والتقييم النفسي الاجتماعي المبكر دون إجراءات عقابية."
                ),
                detail_en=(
                    "Initiate a documented 3-week Tier 3 PBIS/MTSS individualized support plan with bi-weekly "
                    "progress checks and non-punitive psychosocial triage."
                ),
                source_ids=["BP-03", "SW-03"],
            )
        )
        recs.append(
            _make_rec(
                rec_id="REC-SW-INTAKE",
                domain="social_work",
                category_ar="جلسة دراسة حالة اجتماعية وإرشادية (Casework Intake)",
                category_en="Social Work Casework & Counseling Intake",
                detail_ar=(
                    "عقد جلسة فردية مع الأخصائي الاجتماعي والمرشد الطلابي خلال 48–72 ساعة لاستكشاف العوائق "
                    "الأسرية والنفسية والبيئية المحيطة بالطالب (منظور الشخص في البيئة PIE)."
                ),
                detail_en=(
                    "Conduct a 1-on-1 social worker & school counselor intake within 48-72 hours using "
                    "Person-in-Environment (PIE) casework to uncover non-academic barriers."
                ),
                source_ids=["SW-02", "SW-04", "BP-05"],
            )
        )

    # 2. Academic Grade Triggers (G1 always allowed; G2 allowed ONLY in 'late' mode)
    if g1 is not None and g1 < 10:
        recs.append(
            _make_rec(
                rec_id="REC-ACAD-G1",
                domain="behavioral_psychology",
                category_ar="سقالات تعليمية وتدعيم المفاهيم الأساسية (G1)",
                category_en="Diagnostic Scaffolding for Period 1 Grade (G1)",
                detail_ar=(
                    f"درجة الفترة الأولى في {subject_ar} ({g1:.0f}/20) دون عتبة الإتقان (10/20)؛ "
                    "تطبيق السقالات التعليمية التدريجية وأهداف الإتقان المرحلية لإغلاق الفجوات الأساسية."
                ),
                detail_en=(
                    f"{subject} Period 1 score (G1={g1:.0f}/20) is below the 10/20 threshold; deploy "
                    "stepwise instructional scaffolding and mastery micro-goals."
                ),
                source_ids=["BP-02", "BP-05"],
            )
        )

    if horizon == "late" and g2 is not None:
        if g1 is not None and g2 < g1:
            recs.append(
                _make_rec(
                    rec_id="REC-ACAD-G2-DROP",
                    domain="behavioral_psychology",
                    category_ar="تدخل عاجل لمعالجة التراجع بين الفترتين (G2 < G1)",
                    category_en="Period 2 Regression Recovery & Cognitive Reframing",
                    detail_ar=(
                        f"لوحظ تراجع في الأداء بين الفترتين (G2={g2:.0f} مقابل G1={g1:.0f})؛ يُوصى بتشخيص "
                        "أخطاء الاختبار الأخير وإعادة البناء المعرفي لقلق الاختبارات وتحويله إلى خطة مراجعة مركزة."
                    ),
                    detail_en=(
                        f"Grade regression detected (G2={g2:.0f} vs G1={g1:.0f}); audit recent assessment gaps "
                        "and apply cognitive-behavioral test-anxiety reframing."
                    ),
                    source_ids=["BP-01", "BP-02"],
                )
            )
        elif g2 < 10:
            recs.append(
                _make_rec(
                    rec_id="REC-ACAD-G2-LOW",
                    domain="behavioral_psychology",
                    category_ar="مراجعة مكثفة ما قبل الاختبار النهائي (G2 < 10)",
                    category_en="Intensive Pre-Final Remediation (Period 2)",
                    detail_ar=(
                        f"درجة الفترة الثانية ({g2:.0f}/20) ما زالت دون الحد الأدنى للنجاح؛ تفعيل مجموعات تقوية "
                        "مباشرة وتدريب أسبوعي موجه قبل التقييم الختامي."
                    ),
                    detail_en=(
                        f"Period 2 score (G2={g2:.0f}/20) remains below passing threshold; prioritize intensive "
                        "pre-final remediation and guided practice."
                    ),
                    source_ids=["BP-02", "BP-01"],
                )
            )

    # 3. Attendance Barrier Mitigation (SW-01, BP-03)
    if absences is not None and absences >= 6:
        recs.append(
            _make_rec(
                rec_id="REC-SW-ATTEND",
                domain="social_work",
                category_ar="برنامج معالجة الغياب وإزالة عوائق الانتظام المدرسي",
                category_en="Attendance-Barrier Mitigation & Check-In/Check-Out",
                detail_ar=(
                    f"ارتفاع معدل الغياب ({absences:.0f} يوماً)؛ تفعيل متابعة الحضور الوقائية بالتعاون مع الأسرة "
                    "ونظام المتابعة اليومية (Check-In/Check-Out) لتحديد مسببات التغيب ومعالجتها."
                ),
                detail_en=(
                    f"Elevated absences ({absences:.0f} days); launch preventive school social work attendance "
                    "outreach and daily PBIS Check-In/Check-Out monitoring."
                ),
                source_ids=["SW-01", "BP-03"],
            )
        )

    # 4. Family Cohesion, Guardian Liaison & Home-School Support (SW-02, SW-05)
    if (
        risk_level in ("High", "Medium")
        or famsup == "no"
        or (famrel is not None and famrel <= 2)
        or guardian == "other"
    ):
        fam_note_ar = []
        if famsup == "no":
            fam_note_ar.append("غياب الدعم الأسري المباشر")
        if famrel is not None and famrel <= 2:
            fam_note_ar.append(f"انخفاض مؤشر العلاقة الأسرية ({famrel:.0f}/5)")
        if guardian == "other":
            fam_note_ar.append("إشراف ولي أمر غير الوالدين")
        reason_ar = " (" + "، ".join(fam_note_ar) + ")" if fam_note_ar else ""
        recs.append(
            _make_rec(
                rec_id="REC-SW-FAMILY",
                domain="social_work",
                category_ar="تعزيز التماسك الأسري والشراكة مع ولي الأمر",
                category_en="Family Engagement & Home-School Scaffolding",
                detail_ar=(
                    f"تنسيق لقاء إيجابي وداعم مع ولي الأمر{reason_ar} لبناء روتين استذكار منزلي هادئ "
                    "ومتابعة أسبوعية مشتركة بين البيت والمدرسة."
                ),
                detail_en=(
                    "Coordinate a supportive parent/guardian liaison to establish a structured home study "
                    "routine and weekly school-family communication."
                ),
                source_ids=["SW-05", "SW-02"],
            )
        )

    # 5. Self-Regulated Learning & Peer Norms (BP-02, BP-04)
    if (studytime is not None and studytime <= 2) or (goout is not None and goout >= 4):
        st_txt = f"studytime={studytime:.0f}/4" if studytime is not None else "نقص تنظيم وقت المذاكرة"
        go_txt = f"، goout={goout:.0f}/5" if goout is not None else ""
        recs.append(
            _make_rec(
                rec_id="REC-BP-SRL",
                domain="behavioral_psychology",
                category_ar="التعلّم المنظّم ذاتياً وإدارة الوقت ومعايير الأقران",
                category_en="Self-Regulated Learning & Prosocial Peer Structuring",
                detail_ar=(
                    f"مؤشرات السلوك الدراسي ({st_txt}{go_txt}) تستدعي جدولة كتل مذاكرة أسبوعية مقسمة "
                    "وتوجيه وقت الفراغ نحو أنشطة مدرسية إيجابية ومجموعات أقران داعمة للتحصيل."
                ),
                detail_en=(
                    f"Study-behavior indicators ({st_txt}{go_txt}) indicate need for time-blocked self-regulated "
                    "study schedules and structured prosocial peer activities."
                ),
                source_ids=["BP-02", "BP-04"],
            )
        )

    # 6. Prior Failures & Learned Helplessness / Aspiration Support (BP-01, BP-05)
    if (failures is not None and failures > 0) or higher == "no":
        fail_txt = f"{failures:.0f} مرات تعثر سابقة" if (failures is not None and failures > 0) else "تراجع الطموح الأكاديمي"
        recs.append(
            _make_rec(
                rec_id="REC-BP-REFRAME",
                domain="behavioral_psychology",
                category_ar="إعادة العزو السلوكي ومعالجة آثار التعثر السابق",
                category_en="Adaptive Attribution & Overcoming Learned Helplessness",
                detail_ar=(
                    f"رصد ({fail_txt})؛ تطبيق جلسات تعزيز الثقة بالذات وإعادة العزو من «العجز الثابت» إلى "
                    "«الجهد والاستراتيجية القابلة للتطوير» مع ربط المادة بأهداف الطالب المستقبلية."
                ),
                detail_en=(
                    "Counter learned helplessness after prior academic setbacks through positive reinforcement, "
                    "adaptive effort attribution, and future-goal counseling."
                ),
                source_ids=["BP-01", "BP-05", "BP-04"],
            )
        )

    # 7. School Academic Support & Structural Resource Equity (SW-04, BP-05)
    if (risk_level in ("High", "Medium") and schoolsup == "no") or internet == "no":
        recs.append(
            _make_rec(
                rec_id="REC-SW-EQUITY",
                domain="social_work",
                category_ar="توفير الدعم المدرسي والموارد التعليمية التعويضية",
                category_en="School Support Enrollment & Structural Resource Equity",
                detail_ar=(
                    f"إدراج الطالب في حصص الدعم المدرسي المنظمة لمادة {subject_ar} وتعويض أي فجوات في الموارد "
                    "المنزلية (مثل توفر الإنترنت أو مساحة المذاكرة) عبر مصادر المدرسة وفق منظور العدالة البيئية."
                ),
                detail_en=(
                    f"Enroll student in structured school tutoring for {subject} and bridge home resource gaps "
                    "using campus study resources under the PIE equity framework."
                ),
                source_ids=["SW-04", "BP-05"],
            )
        )

    # 8. Health & Wellbeing Check-In (SW-03, BP-01)
    if (health is not None and health <= 2) or (dalc is not None and dalc >= 3) or (walc is not None and walc >= 4):
        recs.append(
            _make_rec(
                rec_id="REC-SW-HEALTH",
                domain="social_work",
                category_ar="الوقاية الصحية والدعم النفسي السلوكي للتكيف مع الضغوط",
                category_en="School Health & Psychosocial Stress-Coping Referral",
                detail_ar=(
                    "رصد مؤشرات تتطلب عناية بالصحة العامة أو عادات نهاية الأسبوع؛ تقييم الحالة عبر العيادة "
                    "المدرسية والمرشد النفسي وتعزيز مهارات التكيف الصحي وتنظيم النوم."
                ),
                detail_en=(
                    "Health or lifestyle risk signal detected; coordinate school nurse/counselor check-in and "
                    "teach adaptive stress-coping and sleep hygiene strategies."
                ),
                source_ids=["SW-03", "BP-01"],
            )
        )

    # 9. Medium-Risk Tier 2 Check-In fallback
    if risk_level == "Medium" and len(recs) < 2:
        recs.append(
            _make_rec(
                rec_id="REC-TIER2-CICO",
                domain="behavioral_psychology",
                category_ar="متابعة وقائية موجهة (المستوى الثاني PBIS Tier 2)",
                category_en="Tier 2 Targeted Check-In / Check-Out",
                detail_ar=(
                    "إجراء متابعة سريعة مع المعلم والمرشد خلال 10 أيام دراسية لمراجعة التقدم الأسبوعي "
                    "وترسيخ العادات الدراسية الإيجابية."
                ),
                detail_en=(
                    "Conduct a Tier 2 Check-In/Check-Out review within 10 school days to reinforce positive "
                    "study routines and prevent escalation."
                ),
                source_ids=["BP-03", "SW-03"],
            )
        )

    # 10. Low-Risk Tier 1 Positive Reinforcement
    if not recs:
        recs.append(
            _make_rec(
                rec_id="REC-TIER1-MAINTAIN",
                domain="behavioral_psychology",
                category_ar="تعزيز الاستقرار الأكاديمي (المستوى الأول PBIS Tier 1)",
                category_en="Tier 1 Positive Reinforcement & Momentum",
                detail_ar=(
                    "الطالب ضمن المسار المستقر؛ الاستمرار في التعزيز الإيجابي الصفي والمراقبة الدورية "
                    "ضمن الوقاية الشاملة دون الحاجة لتدخل استثنائي."
                ),
                detail_en=(
                    "Student is on track; continue Tier 1 positive reinforcement and routine classroom "
                    "monitoring with no extraordinary intervention required."
                ),
                source_ids=["BP-03", "BP-02"],
            )
        )

    return recs


def get_recommendations(
    row: pd.Series | dict[str, Any],
    horizon: HorizonType = "early",
) -> list[dict[str, Any]]:
    """Backward-compatible wrapper returning grounded recommendation dictionaries."""
    return get_grounded_recommendations(row, horizon=horizon)


def get_suggested_next_step(
    row: pd.Series | dict[str, Any],
    horizon: HorizonType = "early",
) -> str:
    """Return top grounded next-step summary string for tabular exports."""
    recs = get_grounded_recommendations(row, horizon=horizon)
    top = recs[0]
    return f"{top['category_en']} — {top['detail_ar']} [{', '.join(top['source_ids'])}]"


def generate_student_improvement_plan(
    row: pd.Series | dict[str, Any],
    horizon: HorizonType = "early",
    top_drivers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Build a complete, direct, actionable StudentImprovementPlan grounded in:
      - Dr. Sherif Tawfik's 4-Stage Learning Agentic AI workflow
      - Verified Social Work (SW-01..SW-05) & Behavioral Psychology (BP-01..BP-05) sources
      - Strict Early/Late anti-leakage (never reading G2/G3 in 'early' mode, never reading G3 in 'late')
    """
    student_id = _safe_str(row, "student_id", "STU-UNKNOWN") or "STU-UNKNOWN"
    risk_prob = _safe_num(row, "risk_probability", 0.0) or 0.0
    risk_pct = _safe_num(row, "risk_percent", round(risk_prob * 100, 1)) or round(risk_prob * 100, 1)
    risk_level = _safe_str(row, "risk_level", "Low") or "Low"

    g1 = _safe_num(row, "G1")
    g2 = _safe_num(row, "G2") if horizon == "late" else None
    absences = _safe_num(row, "absences")
    studytime = _safe_num(row, "studytime")
    subject = _safe_str(row, "subject", "Math") or "Math"
    subject_ar = "الرياضيات" if subject == "Math" else ("اللغة البرتغالية" if subject == "Portuguese" else subject)

    recs = get_grounded_recommendations(row, horizon=horizon)
    sw_recs = [r for r in recs if r["domain"] == "social_work"]
    bp_recs = [r for r in recs if r["domain"] != "social_work"]

    # Collect deduplicated grounded citations
    citations_map: dict[str, dict[str, Any]] = {}
    for r in recs:
        for cit in r["citations"]:
            citations_map[cit["source_id"]] = cit
    # Ensure at least one SW and one BP citation appear for balanced grounding
    if not sw_recs:
        citations_map.setdefault("SW-03", _citation_payload("SW-03"))
    if not bp_recs:
        citations_map.setdefault("BP-03", _citation_payload("BP-03"))
    grounded_citations = list(citations_map.values())
    all_source_ids = [c["source_id"] for c in grounded_citations]

    if risk_level == "High":
        priority_ar = "المستوى الثالث — تدخل عاجل ومكثف (PBIS Tier 3)"
        priority_en = "Tier 3 — Urgent Intensive Wraparound Support"
    elif risk_level == "Medium":
        priority_ar = "المستوى الثاني — متابعة موجهة وتعزيز منتظم (PBIS Tier 2)"
        priority_en = "Tier 2 — Targeted Check-In & Scaffolding"
    else:
        priority_ar = "المستوى الأول — وقاية شاملة وتعزيز الاستمرار (PBIS Tier 1)"
        priority_en = "Tier 1 — Universal Maintenance & Positive Reinforcement"

    driver_summary_ar = ""
    driver_summary_en = ""
    if top_drivers:
        top_names_ar = [d.get("label_ar", d.get("feature", "")) for d in top_drivers[:3]]
        top_names_en = [d.get("label_en", d.get("feature", "")) for d in top_drivers[:3]]
        driver_summary_ar = f" أبرز العوامل المؤثرة وفق النموذج: {'، '.join(top_names_ar)}."
        driver_summary_en = f" Top local model drivers: {', '.join(top_names_en)}."

    horizon_label_ar = "المبكر (بعد الفترة الأولى فقط)" if horizon == "early" else "المتأخر (الفترتين الأولى والثانية)"
    horizon_label_en = "Early (G1 only)" if horizon == "early" else "Late (G1 + G2)"

    exec_ar = (
        f"الطالب ({student_id}) في مساق {subject_ar} مصنف ضمن فئة الخطورة ({risk_level}) باحتمالية تعثر {risk_pct:.1f}% "
        f"في نمط التنبؤ {horizon_label_ar}.{driver_summary_ar} "
        f"تستهدف هذه الخطة التدخلية المباشرة رفع التحصيل والانتظام خلال 3 أسابيع استناداً إلى أطر الخدمة الاجتماعية وعلم النفس السلوكي."
    )
    exec_en = (
        f"Student {student_id} ({subject}) is flagged as {risk_level} risk ({risk_pct:.1f}% probability) under {horizon_label_en} mode."
        f"{driver_summary_en} This 3-week improvement plan delivers concrete actions grounded in Social Work and Behavioral Psychology."
    )

    # Learning Agentic AI 4-Stage Workflow (Dr. Sherif Tawfik, Lect 2-4 & Midterm Q7)
    telemetry_parts: list[str] = [
        f"G1={g1:.0f}/20" if g1 is not None else "G1=غير متوفر",
    ]
    if horizon == "late" and g2 is not None:
        telemetry_parts.append(f"G2={g2:.0f}/20")
    if absences is not None:
        telemetry_parts.append(f"الغياب={absences:.0f} أيام")
    telemetry_str = "، ".join(telemetry_parts)

    agentic_workflow = [
        {
            "stage_id": "stage_1_perception",
            "stage_key": "perception",
            "title_ar": "1. الإدراك والذاكرة المحدودة (Perception & Limited Memory AI)",
            "title_en": "1. Perception & Limited Memory Telemetry",
            "course_reference": "lect_2.pptx (Big Data 3Vs), lect_3_arabic.pptx (Slide 22), lect_4_new_arabic.pptx (Slides 33-35)",
            "summary_ar": (
                f"رصد مدخلات الطالب المعزولة الهوية في النمط {horizon_label_ar} "
                f"({telemetry_str}) مع استبعاد أي معرفات شخصية."
            ),
            "summary_en": f"Ingested anonymized student telemetry in {horizon_label_en} mode with strict anti-leakage and PDPL protection.",
        },
        {
            "stage_id": "stage_2_planning",
            "stage_key": "planning",
            "title_ar": "2. وحدة التخطيط والتوجيه بالمنفعة (Planning & Utility-Based Risk Tiering)",
            "title_en": "2. Planning & Utility-Based Risk Tiering",
            "course_reference": "lect_4_new_arabic.pptx (Slides 12-17, 33-35), اجابة_اختبار_الميد_ترم_12_12_2026.pdf (Q7)",
            "summary_ar": f"تصنيف الخطورة إلى ({priority_ar}) بناءً على عتبات المنفعة غير المتماثلة (0.35 / 0.65) ومواءمة {len(recs)} تدخلات علمية مؤصلة.",
            "summary_en": f"Mapped probability ({risk_pct:.1f}%) to {priority_en} and selected {len(recs)} evidence-grounded interventions.",
        },
        {
            "stage_id": "stage_3_execution",
            "stage_key": "execution",
            "title_ar": "3. وحدة التنفيذ متعددة الأدوار (Execution & Multi-Role Actions)",
            "title_en": "3. Execution & Coordinated Tool/Role Dispatch",
            "course_reference": "lect_4_new_arabic.pptx (Slides 34-37), lect_2.pptx (SaaS/PaaS Execution)",
            "summary_ar": "توزيع مهام فورية خلال 48 ساعة ومعالم أسبوعية واضحة للمرشد، الأخصائي الاجتماعي، المعلم، وولي الأمر.",
            "summary_en": "Dispatched 48-hour actions and 3-week structured milestones across advisor, social worker, teacher, and guardian.",
        },
        {
            "stage_id": "stage_4_learning_feedback",
            "stage_key": "learning_feedback",
            "title_ar": "4. وحدة التعلّم والتأمل والرقابة البشرية (Learning, Reflective Evaluation & HITL)",
            "title_en": "4. Learning, Reflective Evaluation & Human-in-the-Loop",
            "course_reference": "lect_3_arabic.pptx (Slides 4-5), lect_4_new_arabic.pptx (Slides 18-22, 38-39), Midterm Q7",
            "summary_ar": "مراجعة بشرية إلزامية من المرشد/الأخصائي وتحديث مؤشرات الأداء أسبوعياً لإغلاق حلقة التعلّم المستمر.",
            "summary_en": "Requires counselor/educator approval and weekly KPI reassessment to close the reflective learning loop.",
        },
    ]

    # Immediate 48-hour actions
    immediate_actions_48h = [
        {
            "role_ar": "المرشد الطلابي / الأكاديمي",
            "role_en": "School Counselor / Academic Advisor",
            "action_ar": (
                "عقد لقاء فردي داعم خلال 48 ساعة لمراجعة نتائج التقييم وتحديد أهداف أسبوعية واقعية وقابلة للقياس."
                if risk_level in ("High", "Medium")
                else "إرسال رسالة تعزيز إيجابية وتشجيع الطالب على الحفاظ على وتيرة الأداء."
            ),
            "action_en": (
                "Hold a supportive 1-on-1 check-in within 48 hours to review indicators and set realistic weekly goals."
                if risk_level in ("High", "Medium")
                else "Send positive reinforcement recognizing consistent academic progress."
            ),
            "source_ids": ["BP-03", "BP-05"],
        },
        {
            "role_ar": "الأخصائي الاجتماعي",
            "role_en": "School Social Worker",
            "action_ar": (
                "فتح ملف دراسة حالة وقائية وفحص العوائق الأسرية أو الحضورية (منظور PIE) والتنسيق مع ولي الأمر."
                if risk_level == "High" or (absences is not None and absences >= 6)
                else "التحقق من استقرار البيئة الأسرية وتوفر مستلزمات المذاكرة الأساسية."
            ),
            "action_en": (
                "Initiate preventive PIE social casework assessing attendance and family barriers with guardian outreach."
                if risk_level == "High" or (absences is not None and absences >= 6)
                else "Verify home study stability and family support readiness."
            ),
            "source_ids": ["SW-01", "SW-02", "SW-03"],
        },
        {
            "role_ar": "معلم المادة",
            "role_en": "Subject Teacher",
            "action_ar": (
                f"تحديد المهارات الأساسية الحرجة في {subject_ar} وإلحاق الطالب بخطة سقالات تعليمية وتقوية موجهة."
                if (g1 is not None and g1 < 12) or risk_level != "Low"
                else f"تقديم مهام إثرائية اختيارية للحفاظ على الدافعية في {subject_ar}."
            ),
            "action_en": (
                f"Identify foundational skill gaps in {subject} and assign targeted scaffolding exercises."
                if (g1 is not None and g1 < 12) or risk_level != "Low"
                else f"Offer enrichment tasks in {subject} to sustain motivation."
            ),
            "source_ids": ["BP-02"],
        },
        {
            "role_ar": "ولي الأمر",
            "role_en": "Parent / Guardian",
            "action_ar": "اعتماد جدول مذاكرة منزلي ثابت بمكان هادئ ومتابعة الالتزام بالحضور الصباحي يومياً.",
            "action_en": "Establish a quiet daily home study routine and reinforce consistent morning attendance.",
            "source_ids": ["SW-05", "SW-02"],
        },
    ]

    # 3-Week Milestones
    target_grade_label = "درجة الفترة الثانية (G2)" if horizon == "early" else "الاختبار النهائي (G3)"
    weekly_milestones = [
        {
            "week_number": 1,
            "focus_ar": "التشخيص وبناء الروتين وإزالة العوائق المباشرة",
            "focus_en": "Diagnostic Assessment, Routine Building & Barrier Removal",
            "student_task_ar": "تنظيم جدول المذاكرة الأسبوعي (3 كتل تركيز يومية قصيرة) وتحديد أصعب 3 مفاهيم في المادة.",
            "educator_task_ar": "إجراء جلسة الإرشاد الأولى وتشخيص الفجوات الأساسية وتفعيل الدعم المدرسي.",
            "family_task_ar": "تهيئة بيئة استذكار منزلية هادئة وتأكيد التزام الحضور اليومي.",
            "target_kpi_ar": "إتمام 100% من جلسات التشخيص + صفر غياب غير مبرر خلال الأسبوع 1.",
            "grounded_source_ids": [s for s in ["SW-01", "SW-05", "BP-02"] if s in all_source_ids] or all_source_ids[:2],
        },
        {
            "week_number": 2,
            "focus_ar": "التدعيم المكثف وتنمية التعلّم المنظّم ذاتياً",
            "focus_en": "Targeted Scaffolding & Self-Regulated Learning",
            "student_task_ar": f"حضور حصص التقوية في {subject_ar} وحل تدريبات تطبيقية تدريجية مع تقييم ذاتي أسبوعي.",
            "educator_task_ar": "متابعة Check-In/Check-Out نصف أسبوعية وتقديم تغذية راجعة تعزيزية على التحسن الجزئي.",
            "family_task_ar": "متابعة إنجاز ساعات المذاكرة المخططة والتواصل الأسبوعي مع المرشد.",
            "target_kpi_ar": "تحسن +20% في درجات الواجبات والاختبارات القصيرة + الالتزام بساعات المذاكرة المستهدفة.",
            "grounded_source_ids": [s for s in ["BP-01", "BP-02", "BP-03"] if s in all_source_ids] or all_source_ids[:2],
        },
        {
            "week_number": 3,
            "focus_ar": "قياس الأثر والتقييم التأملي وتثبيت المكاسب",
            "focus_en": "Impact Evaluation, Reflective Review & Gain Consolidation",
            "student_task_ar": f"اجتياز التقييم التكويني التجريبي استعداداً لـ {target_grade_label} وتوثيق استراتيجيات النجاح.",
            "educator_task_ar": "إعادة احتساب مؤشر الخطورة وتحديث حالة المراجعة البشرية (Approved/In Progress/Modified).",
            "family_task_ar": "جلسة مراجعة أسرية-مدرسية لتقييم التحسن وتثبيت الخطة للفترة القادمة.",
            "target_kpi_ar": f"رفع الجاهزية نحو {target_grade_label} ≥ 12/20 (أو +3 درجات تحسن) وخفض الغياب إلى ≤ 1 يوم.",
            "grounded_source_ids": [s for s in ["SW-03", "BP-03", "BP-05"] if s in all_source_ids] or all_source_ids[:2],
        },
    ]

    # Measurable KPIs (never leaking G2 in early mode or G3 in any mode)
    baseline_grade = g2 if (horizon == "late" and g2 is not None) else g1
    if baseline_grade is not None:
        target_grade = min(20, max(12, int(round(baseline_grade)) + 3))
        grade_baseline_str = f"{baseline_grade:.0f}/20"
        grade_target_str = f">= {target_grade}/20 (في {target_grade_label})"
    else:
        grade_baseline_str = "N/A"
        grade_target_str = f">= 12/20 (في {target_grade_label})"

    study_base = f"{studytime:.0f}/4" if studytime is not None else "غير محدد"
    abs_base = f"{absences:.0f} أيام" if absences is not None else "غير محدد"

    measurable_kpis = [
        {
            "metric_ar": f"الهدف التحصيلي ({target_grade_label})",
            "metric_en": f"Academic Mastery Target ({'G2' if horizon == 'early' else 'G3'})",
            "baseline": grade_baseline_str,
            "target": grade_target_str,
            "timeline": "3 أسابيع | 3 Weeks",
        },
        {
            "metric_ar": "الالتزام بالحضور والحد من الغياب",
            "metric_en": "Monthly Attendance Ceiling",
            "baseline": abs_base,
            "target": "<= 2 أيام غياب شهرياً (صفر غياب غير مبرر)",
            "timeline": "أسبوعياً / شهرياً",
        },
        {
            "metric_ar": "معدل المذاكرة الأسبوعي المنظّم",
            "metric_en": "Weekly Self-Regulated Study Time",
            "baseline": study_base,
            "target": ">= المستوى 3 (5–10 ساعات أسبوعياً)",
            "timeline": "3 أسابيع | 3 Weeks",
        },
    ]

    return {
        "student_id": student_id,
        "horizon": horizon,
        "risk_probability": round(risk_prob, 4),
        "risk_percent": round(risk_pct, 1),
        "risk_level": risk_level,
        "priority_tier_ar": priority_ar,
        "priority_tier_en": priority_en,
        "executive_summary_ar": exec_ar,
        "executive_summary_en": exec_en,
        "agentic_ai_workflow": agentic_workflow,
        "immediate_actions_48h": immediate_actions_48h,
        "weekly_milestones": weekly_milestones,
        "measurable_kpis": measurable_kpis,
        "social_work_interventions": sw_recs,
        "behavioral_psychology_interventions": bp_recs,
        "grounded_citations": grounded_citations,
        "human_in_the_loop_notice_ar": (
            "إشعار حوكمة الإنسان في الحلقة (HITL) وPDPL: هذه الخطة توصية مساندة مبنية على احتمالات التعلم الآلي "
            "ومصادر الخدمة الاجتماعية وعلم النفس الموثقة، وتخضع للاعتماد والتكييف من قبل المرشد التربوي والأخصائي الاجتماعي."
        ),
        "human_in_the_loop_notice_en": (
            "Human-in-the-Loop & PDPL Notice: This improvement plan is a non-deterministic decision-support guide "
            "grounded in verified Social Work and Behavioral Psychology sources and requires educator/counselor approval."
        ),
    }
