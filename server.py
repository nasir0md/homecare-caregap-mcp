"""FastMCP server exposing Step 2 care-gap planning tools for the HomeCare demo."""

import contextlib
import datetime as dt
from typing import Dict, Iterable, List, Optional

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Mount

from db import ensure_database, query_df, query_one, query_value

ensure_database()


def _transport_security_settings() -> TransportSecuritySettings:
    """Configure transport security defaults for local + Vercel hosting."""

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    )


def md_table(headers: Iterable[str], rows: Iterable[Iterable[object]]) -> str:
    header_list = [str(h) for h in headers]
    header_row = " | ".join(header_list)
    divider = " | ".join(["---"] * len(header_list))
    body_rows = [
        " | ".join("" if v is None else str(v) for v in row)
        for row in rows
    ]
    return "\n".join([header_row, divider, *body_rows]) if body_rows else "(no data)"


mcp = FastMCP(
    "homecare-caregap",
    stateless_http=True,
    streamable_http_path="/",
    transport_security=_transport_security_settings(),
)


def _to_float(value) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_date(raw) -> Optional[dt.date]:
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    if hasattr(raw, "to_pydatetime"):
        value = raw.to_pydatetime()
        if isinstance(value, dt.datetime):
            return value.date()
        if isinstance(value, dt.date):
            return value
    raw_str = str(raw)
    if raw_str.upper() in {"NAT", "NAN", "NONE", ""}:
        return None
    try:
        return dt.date.fromisoformat(raw_str.split("T")[0])
    except (TypeError, ValueError):
        return None


def _days_since(date_value: Optional[dt.date]) -> Optional[int]:
    if not date_value:
        return None
    if hasattr(date_value, "to_pydatetime"):
        value = date_value.to_pydatetime()
        if isinstance(value, dt.datetime):
            date_value = value.date()
        elif isinstance(value, dt.date):
            date_value = value
        else:
            return None
    if str(date_value).upper() in {"NAT", "NAN"}:
        return None
    return (dt.date.today() - date_value).days


def _load_patient_feature_rows() -> List[dict]:
    return query_df(
        """
        SELECT
            p.patient_id,
            p.sex,
            p.year_of_birth,
            p.insurance_type,
            rs.risk_tier,
            lh.value AS hba1c_value,
            lh.lab_date AS hba1c_date,
            sbp.value AS sbp_value,
            sbp.measure_date AS sbp_date,
            dbp.value AS dbp_value,
            dbp.measure_date AS dbp_date,
            le.last_encounter_date,
            le.last_encounter_type,
            le.last_encounter_facility,
            le.primary_dx_code,
            le.primary_dx_desc,
            eye.eye_exam_date,
            neph.nephropathy_date
        FROM patients p
        LEFT JOIN risk_scores rs USING (patient_id)
        LEFT JOIN latest_hba1c lh USING (patient_id)
        LEFT JOIN latest_sbp sbp USING (patient_id)
        LEFT JOIN latest_dbp dbp USING (patient_id)
        LEFT JOIN last_encounter_summary le USING (patient_id)
        LEFT JOIN latest_eye_exam eye USING (patient_id)
        LEFT JOIN latest_nephropathy_screen neph USING (patient_id);
        """
    )


def _summarize_patient_row(row: dict) -> dict:
    today = dt.date.today()
    year_of_birth = row.get("year_of_birth")
    age = today.year - int(year_of_birth) if year_of_birth else None

    hba1c_value = _to_float(row.get("hba1c_value"))
    hba1c_date = _parse_date(row.get("hba1c_date"))
    hba1c_days_overdue = _days_since(hba1c_date) if hba1c_date else None

    sbp_value = _to_float(row.get("sbp_value"))
    sbp_date = _parse_date(row.get("sbp_date"))
    sbp_days_overdue = _days_since(sbp_date) if sbp_date else None

    dbp_value = _to_float(row.get("dbp_value"))

    eye_exam_date = _parse_date(row.get("eye_exam_date"))
    eye_exam_days = _days_since(eye_exam_date) if eye_exam_date else None

    neph_date = _parse_date(row.get("nephropathy_date"))
    neph_days = _days_since(neph_date) if neph_date else None

    last_encounter_date = _parse_date(row.get("last_encounter_date"))
    last_encounter_days = _days_since(last_encounter_date) if last_encounter_date else None

    severity = 0
    reasons: List[str] = []

    if hba1c_value is not None and hba1c_value >= 9:
        severity += 4
        reasons.append(f"HbA1c {hba1c_value:.1f}% ({hba1c_date})")
    elif hba1c_days_overdue is not None and hba1c_days_overdue > 180:
        severity += 2
        reasons.append(f"HbA1c overdue {hba1c_days_overdue} days")

    if sbp_value is not None and sbp_value >= 160:
        severity += 3
        reasons.append(f"SBP {int(round(sbp_value))} mmHg ({sbp_date})")
    elif sbp_days_overdue is not None and sbp_days_overdue > 45:
        severity += 1
        reasons.append(f"BP not captured in {sbp_days_overdue} days")

    if eye_exam_days is None or eye_exam_days > 365:
        severity += 1
        reasons.append("Retinal exam overdue")

    if neph_days is None or neph_days > 365:
        severity += 1
        reasons.append("Kidney screening overdue")

    if last_encounter_days is not None and last_encounter_days <= 30:
        if row.get("last_encounter_type") and row["last_encounter_type"].upper() in {"INPATIENT", "ED", "EMERGENCY", "HOSPITAL"}:
            severity += 2
            reasons.append(f"Recent {row['last_encounter_type']} encounter ({last_encounter_date})")

    if (row.get("risk_tier") or "").upper() == "HIGH":
        severity += 1

    composite_risk = max(45, min(95, 55 + severity * 5))
    missing_screenings: List[str] = []
    if eye_exam_days is None or eye_exam_days > 365:
        overdue = "never" if eye_exam_days is None else f"{eye_exam_days} days ago"
        missing_screenings.append(f"Diabetic retinal exam ({overdue})")
    if neph_days is None or neph_days > 365:
        overdue = "never" if neph_days is None else f"{neph_days} days ago"
        missing_screenings.append(f"Nephropathy screening ({overdue})")

    alternate_flag = (hba1c_value is not None and hba1c_value >= 9.5) or (sbp_value is not None and sbp_value >= 170)

    return {
        "patient_id": row["patient_id"],
        "sex": row.get("sex"),
        "year_of_birth": year_of_birth,
        "age": age,
        "insurance_type": row.get("insurance_type"),
        "risk_tier": row.get("risk_tier") or "LOW",
        "primary_dx_code": row.get("primary_dx_code"),
        "primary_dx_desc": row.get("primary_dx_desc"),
        "last_encounter_date": last_encounter_date.isoformat() if last_encounter_date else None,
        "last_encounter_type": row.get("last_encounter_type"),
        "last_encounter_facility": row.get("last_encounter_facility"),
        "hba1c_value": hba1c_value,
        "hba1c_date": hba1c_date.isoformat() if hba1c_date else None,
        "hba1c_days_overdue": hba1c_days_overdue,
        "sbp_value": sbp_value,
        "dbp_value": dbp_value,
        "bp_date": sbp_date.isoformat() if sbp_date else None,
        "bp_days_overdue": sbp_days_overdue,
        "composite_risk_score": composite_risk,
        "severity": severity,
        "severity_reasons": reasons,
        "missing_screenings": missing_screenings,
        "alternate_therapy_flag": alternate_flag,
    }


def _select_patients(
    patient_ids: Optional[List[str]] = None,
    limit: int = 6,
    include_medium_risk: bool = False,
) -> List[dict]:
    limit = max(1, min(limit, 12))
    rows = [_summarize_patient_row(row) for row in _load_patient_feature_rows()]

    if patient_ids:
        id_position = {pid: idx for idx, pid in enumerate(patient_ids)}
        selected = [row for row in rows if row["patient_id"] in id_position]
        selected.sort(key=lambda row: id_position[row["patient_id"]])
        return selected

    chosen: List[dict] = []
    for row in rows:
        risk = (row.get("risk_tier") or "").upper()
        if row["severity"] <= 0:
            continue
        if risk == "HIGH":
            chosen.append(row)
        elif include_medium_risk and risk == "MEDIUM":
            chosen.append(row)

    chosen.sort(
        key=lambda r: (
            r["severity"],
            r.get("hba1c_value") or 0,
            r.get("sbp_value") or 0,
        ),
        reverse=True,
    )
    return chosen[:limit]


def _build_gap_plan(summary: dict) -> List[dict]:
    gaps: List[dict] = []

    def make_days_overdue(days: Optional[int], target: int) -> Optional[int]:
        if days is None:
            return None
        overdue = days - target
        return overdue if overdue > 0 else 0

    hba1c_gap_days = make_days_overdue(summary.get("hba1c_days_overdue"), 90)
    hba1c_value = summary.get("hba1c_value")
    if hba1c_value is None or hba1c_value >= 8 or (hba1c_gap_days is not None and hba1c_gap_days > 0):
        gap_notes = (
            "No HbA1c result recorded in the last 90 days."
            if hba1c_value is None
            else f"Latest HbA1c {hba1c_value:.1f}% (overdue {hba1c_gap_days} days)." if hba1c_gap_days else f"Latest HbA1c {hba1c_value:.1f}%."
        )
        gaps.append(
            {
                "gap_id": "CDC-HbA1c",
                "gap_name": "Comprehensive Diabetes Care: HbA1c Control <8%",
                "days_overdue": hba1c_gap_days,
                "closure_opportunity": "Draw labs at next RN home visit; escalate to PCP if >9%.",
                "recommended_channel": "Home care RN + PCP follow-up",
                "quality_score_impact": 580,
                "notes": gap_notes,
                "alternate_therapy_flag": bool(summary.get("alternate_therapy_flag")),
            }
        )

    bp_days_overdue = make_days_overdue(summary.get("bp_days_overdue"), 30)
    sbp_value = summary.get("sbp_value")
    dbp_value = summary.get("dbp_value")
    if sbp_value is None or sbp_value >= 140 or (bp_days_overdue is not None and bp_days_overdue > 0):
        bp_note = (
            "No recent blood pressure capture."
            if sbp_value is None
            else f"Latest blood pressure {int(round(sbp_value))}/{int(round(dbp_value or 0))} mmHg."
        )
        gaps.append(
            {
                "gap_id": "CBP",
                "gap_name": "Controlling High Blood Pressure",
                "days_overdue": bp_days_overdue,
                "closure_opportunity": "Manual BP + medication reconciliation next visit; escalate if still uncontrolled.",
                "recommended_channel": "RN home visit",
                "quality_score_impact": 420,
                "notes": bp_note,
                "alternate_therapy_flag": bool(summary.get("alternate_therapy_flag") and (sbp_value or 0) >= 170),
            }
        )

    if summary.get("missing_screenings"):
        for item in summary["missing_screenings"]:
            if "retinal" in item.lower():
                hed_id = "CDC-Eye"
                impact = 210
                channel = "Schedule ophthalmology referral"
            else:
                hed_id = "CDC-Neph"
                impact = 180
                channel = "Order urine microalbumin via lab partner"
            gaps.append(
                {
                    "gap_id": hed_id,
                    "gap_name": item,
                    "days_overdue": None,
                    "closure_opportunity": channel,
                    "recommended_channel": channel,
                    "quality_score_impact": impact,
                    "notes": item,
                    "alternate_therapy_flag": False,
                }
            )

    if summary.get("severity") >= 7:
        gaps.append(
            {
                "gap_id": "ALTERNATE-THERAPY",
                "gap_name": "Alternate Therapy Evaluation Required",
                "days_overdue": None,
                "closure_opportunity": "Escalate to quality manager for alternate therapy review.",
                "recommended_channel": "Care gap escalation desk",
                "quality_score_impact": 0,
                "notes": "Multiple uncontrolled indicators in spite of standard therapy.",
                "alternate_therapy_flag": True,
            }
        )

    return gaps


def _latest_values(patient_id: str, vital: str) -> dict | None:
    row = query_one(
        """
        SELECT measure_value, measure_date
        FROM (
            SELECT *, ROW_NUMBER() OVER (ORDER BY measure_date DESC) AS rn
            FROM vital_signs
            WHERE patient_id = ? AND upper(vital_type) = ?
        )
        WHERE rn = 1;
        """,
        [patient_id, vital.upper()],
    )
    return row


def _lab_series(patient_id: str, keyword: str, limit: int = 6) -> List[dict]:
    return query_df(
        """
        SELECT lab_date, lab_name, lab_result, units
        FROM labs
        WHERE patient_id = ? AND lower(lab_name) LIKE ?
        ORDER BY lab_date DESC
        LIMIT ?;
        """,
        [patient_id, f"%{keyword.lower()}%", limit],
    )


def _bp_history(patient_id: str, limit: int = 4) -> List[dict]:
    rows = query_df(
        """
        SELECT measure_date, vital_type, measure_value
        FROM vital_signs
        WHERE patient_id = ?
          AND upper(vital_type) IN ('SBP', 'DBP')
        ORDER BY measure_date DESC
        LIMIT ?;
        """,
        [patient_id, limit * 2],
    )

    grouped: Dict[dt.date, dict] = {}
    for row in rows:
        raw_date = _parse_date(row.get("measure_date"))
        if raw_date is None:
            continue
        entry = grouped.setdefault(
            raw_date,
            {"date": raw_date, "sbp": None, "dbp": None},
        )
        value = _to_float(row.get("measure_value"))
        vital = (row.get("vital_type") or "").upper()
        if vital == "SBP":
            entry["sbp"] = value
        elif vital == "DBP":
            entry["dbp"] = value

    ordered = sorted(grouped.values(), key=lambda r: r["date"], reverse=True)[:limit]
    for entry in ordered:
        entry["date"] = entry["date"].isoformat()
    return ordered


def _recent_medications(patient_id: str, limit: int = 6) -> List[dict]:
    return query_df(
        """
        SELECT medication_name, med_start, med_end, dose, route
        FROM medications
        WHERE patient_id = ?
        ORDER BY med_start DESC NULLS LAST
        LIMIT ?;
        """,
        [patient_id, limit],
    )


def _recent_encounters(patient_id: str, limit: int = 4) -> List[dict]:
    return query_df(
        """
        SELECT encounter_date, encounter_type, facility_type, primary_dx_code, discharge_status
        FROM encounters
        WHERE patient_id = ?
        ORDER BY encounter_date DESC
        LIMIT ?;
        """,
        [patient_id, limit],
    )


def _lab_value(entry: dict | None) -> Optional[float]:
    if not entry:
        return None
    return _to_float(entry.get("lab_result"))


def _priority_label(score: int) -> str:
    if score >= 60:
        return "Critical"
    if score >= 45:
        return "High"
    if score >= 30:
        return "Medium"
    return "Routine"


def _build_intervention_plan(summary: dict) -> dict:
    patient_id = summary["patient_id"]
    gaps = _build_gap_plan(summary)
    hba1c_series = _lab_series(patient_id, "hba1c")
    egfr_series = _lab_series(patient_id, "egfr", limit=4)
    bp_history = _bp_history(patient_id)
    medications = _recent_medications(patient_id)
    encounters = _recent_encounters(patient_id)
    latest_sbp = _latest_values(patient_id, "SBP")
    latest_dbp = _latest_values(patient_id, "DBP")

    latest_hba1c_entry = hba1c_series[0] if hba1c_series else None
    latest_hba1c = _lab_value(latest_hba1c_entry)
    glycemic_status = "Data missing"
    glycemic_actions: List[str] = []
    glycemic_trend: Optional[str] = None

    if latest_hba1c is None:
        glycemic_actions.append("Schedule HbA1c draw during next RN visit and update regimen review.")
    elif latest_hba1c < 7.5:
        glycemic_status = "At goal"
        glycemic_actions.append("Maintain current diabetes regimen; reinforce adherence and lifestyle coaching.")
    elif latest_hba1c < 9:
        glycemic_status = "Borderline"
        glycemic_actions.append("Review diet/adherence; add diabetes educator touch within 14 days.")
    else:
        glycemic_status = "Uncontrolled"
        glycemic_actions.append("Escalate to PCP/endocrinology for medication intensification within 14 days.")

    if len(hba1c_series) >= 2:
        prev_value = _lab_value(hba1c_series[1])
        if prev_value is not None and latest_hba1c is not None:
            delta = latest_hba1c - prev_value
            if abs(delta) < 0.2:
                glycemic_trend = "Stable vs prior reading."
            elif delta < 0:
                glycemic_trend = f"Improving by {abs(delta):.1f} points since {hba1c_series[1]['lab_date']}."
            else:
                glycemic_trend = f"Worsening by {delta:.1f} points since {hba1c_series[1]['lab_date']}."

    latest_sbp_value = _to_float((latest_sbp or {}).get("measure_value"))
    latest_dbp_value = _to_float((latest_dbp or {}).get("measure_value"))
    bp_status = "No recent data"
    bp_actions: List[str] = []
    bp_trend: Optional[str] = None

    if latest_sbp_value is None:
        bp_actions.append("Capture manual BP and posture-specific vitals during RN visit.")
    elif latest_sbp_value < 140:
        bp_status = "At goal"
        bp_actions.append("Continue current antihypertensive regimen; reinforce home monitoring.")
    elif latest_sbp_value < 160:
        bp_status = "Borderline"
        bp_actions.append("Perform med reconciliation; consider titration if home readings remain elevated.")
    else:
        bp_status = "Uncontrolled"
        bp_actions.append("Notify PCP for potential urgent medication adjustment; recheck within 72 hours.")

    if len(bp_history) >= 2:
        current = bp_history[0]
        previous = bp_history[1]
        if current.get("sbp") is not None and previous.get("sbp") is not None:
            delta = current["sbp"] - previous["sbp"]
            if abs(delta) <= 5:
                bp_trend = "Stable compared to prior captured BP."
            elif delta < 0:
                bp_trend = f"Improving by {abs(delta):.0f} mmHg vs {previous['date']}."
            else:
                bp_trend = f"Worsening by {delta:.0f} mmHg vs {previous['date']}."

    screening_actions: List[str] = []
    screening_status = "Up to date"
    if summary.get("missing_screenings"):
        screening_status = "Overdue"
        for item in summary["missing_screenings"]:
            screening_actions.append(f"Close gap: {item}.")

    last_encounter = summary.get("last_encounter_date")
    encounter_summary = None
    if last_encounter:
        encounter_summary = (
            f"{summary.get('last_encounter_type') or 'Encounter'} on {last_encounter} "
            f"({summary.get('last_encounter_facility') or 'facility n/a'})"
        )

    priority_score = summary.get("severity", 0) * 10
    if summary.get("alternate_therapy_flag"):
        priority_score += 15
    if glycemic_status == "Uncontrolled":
        priority_score += 10
    if bp_status == "Uncontrolled":
        priority_score += 8
    if screening_status == "Overdue":
        priority_score += 4
    priority_score = min(100, priority_score)

    gap_actions = [
        {
            "gap_id": gap["gap_id"],
            "action": gap["closure_opportunity"],
            "channel": gap["recommended_channel"],
            "quality_impact": gap["quality_score_impact"],
            "alternate_therapy_flag": gap["alternate_therapy_flag"],
        }
        for gap in gaps
    ]

    care_team_tasks: List[dict] = []
    for gap in gaps[:3]:
        due = 7 if (gap.get("days_overdue") or 0) else 14
        care_team_tasks.append(
            {
                "owner": "Quality nurse navigator",
                "task": gap["closure_opportunity"],
                "due_in_days": due,
                "gap_id": gap["gap_id"],
            }
        )

    if summary.get("alternate_therapy_flag"):
        care_team_tasks.append(
            {
                "owner": "Clinical pharmacist",
                "task": "Review therapy effectiveness and propose alternate regimen.",
                "due_in_days": 5,
                "gap_id": "ALTERNATE-THERAPY",
            }
        )

    education_topics: List[str] = []
    if glycemic_status in {"Borderline", "Uncontrolled"}:
        education_topics.append("Reinforce diabetes self-management (glucometer use, carb counting).")
    if bp_status in {"Borderline", "Uncontrolled"}:
        education_topics.append("Teach low-sodium diet and home BP cuff technique.")
    if screening_status == "Overdue":
        education_topics.append("Explain importance of annual retinal and kidney screenings.")
    if not education_topics:
        education_topics.append("Assess social determinants impacting adherence and transportation.")

    therapy_response = {
        "glycemic_status": glycemic_status,
        "glycemic_trend": glycemic_trend,
        "glycemic_actions": glycemic_actions,
        "bp_status": bp_status,
        "bp_trend": bp_trend,
        "bp_actions": bp_actions,
        "screening_status": screening_status,
        "screening_actions": screening_actions,
        "recent_encounter": encounter_summary,
    }

    plan = {
        "patient": summary,
        "priority_score": priority_score,
        "priority_label": _priority_label(priority_score),
        "focus_areas": summary.get("severity_reasons") or [],
        "gap_summary": gap_actions,
        "gap_count": len(gaps),
        "therapy_response": therapy_response,
        "care_team_tasks": care_team_tasks,
        "education_topics": education_topics,
        "supporting_data": {
            "hba1c_series": hba1c_series,
            "egfr_series": egfr_series,
            "bp_history": bp_history,
            "medications": medications,
            "encounters": encounters,
            "latest_bp": {
                "sbp": latest_sbp,
                "dbp": latest_dbp,
            },
        },
    }
    return plan


@mcp.tool(
    name="care_gap_matrix",
    description=(
        "Step 2a registry of open care gaps with aggregated quality impact, recommended closure channels, "
        "and patient drill-down."
    ),
)
def care_gap_matrix(
    ctx: Context,  # noqa: ARG001
    limit: int = 6,
    include_medium_risk: bool = False,
) -> CallToolResult:
    selected = _select_patients(limit=limit, include_medium_risk=include_medium_risk)
    if not selected:
        message = "No patients currently meet the Step 2 criteria for gap planning."
        return CallToolResult(content=[TextContent(type="text", text=message)], structuredContent={"patients": []})

    matrix: Dict[str, dict] = {}
    structured_patients: List[dict] = []

    for summary in selected:
        gaps = _build_gap_plan(summary)
        structured_patients.append({"patient": summary, "gaps": gaps})
        for gap in gaps:
            entry = matrix.setdefault(
                gap["gap_id"],
                {
                    "gap_id": gap["gap_id"],
                    "gap_name": gap["gap_name"],
                    "recommended_channels": set(),
                    "patient_refs": [],
                    "total_quality_impact": 0,
                    "overdue_count": 0,
                    "alternate_flags": 0,
                },
            )
            entry["recommended_channels"].add(gap["recommended_channel"])
            entry["patient_refs"].append(
                {
                    "patient_id": summary["patient_id"],
                    "severity": summary["severity"],
                    "risk_tier": summary["risk_tier"],
                    "days_overdue": gap.get("days_overdue"),
                    "notes": gap.get("notes"),
                }
            )
            entry["total_quality_impact"] += gap["quality_score_impact"]
            if gap.get("days_overdue"):
                entry["overdue_count"] += 1
            if gap.get("alternate_therapy_flag"):
                entry["alternate_flags"] += 1

    matrix_entries = []
    for entry in matrix.values():
        channels = sorted(entry["recommended_channels"])
        entry["recommended_channels"] = channels
        entry["patient_count"] = len(entry["patient_refs"])
        matrix_entries.append(entry)

    matrix_entries.sort(
        key=lambda item: (item["total_quality_impact"], item["patient_count"]),
        reverse=True,
    )

    table_rows = [
        [
            f"{entry['gap_id']} — {entry['gap_name']}",
            entry["patient_count"],
            entry["overdue_count"],
            entry["total_quality_impact"],
            ", ".join(entry["recommended_channels"]),
            entry["alternate_flags"],
        ]
        for entry in matrix_entries
    ]

    markdown_sections = [
        "# Care Gap Matrix (Step 2a)",
        f"Evaluated **{len(selected)}** patients; identified **{sum(entry['patient_count'] for entry in matrix_entries)}** gap occurrences.",
        md_table(
            ["Gap", "Patients", "Overdue", "Quality impact", "Channels", "Alt therapy flags"],
            table_rows,
        ),
        "\nUse structured content for patient drill-down and quality submissions.",
    ]

    structured = {
        "generated_at": dt.datetime.utcnow().isoformat() + "Z",
        "filters": {
            "limit": limit,
            "include_medium_risk": include_medium_risk,
        },
        "matrix": matrix_entries,
        "patients": structured_patients,
    }

    return CallToolResult(
        content=[TextContent(type="text", text="\n\n".join(markdown_sections))],
        structuredContent=structured,
    )


@mcp.tool(
    name="intervention_planner",
    description=(
        "Step 2b intervention planner: therapy response assessment, prioritized actions, and care team tasking "
        "for selected patients."
    ),
)
def intervention_planner(
    ctx: Context,  # noqa: ARG001
    patient_ids: Optional[List[str]] = None,
    limit: int = 6,
    include_medium_risk: bool = False,
) -> CallToolResult:
    selected = _select_patients(patient_ids=patient_ids, limit=limit, include_medium_risk=include_medium_risk)
    if not selected:
        message = "No patients available for intervention planning. Provide patient_ids or adjust filters."
        return CallToolResult(content=[TextContent(type="text", text=message)], structuredContent={"plans": []})

    plans = [_build_intervention_plan(summary) for summary in selected]
    plans.sort(key=lambda plan: plan["priority_score"], reverse=True)

    table_rows = [
        [
            plan["patient"]["patient_id"],
            plan["priority_label"],
            plan["priority_score"],
            ", ".join(plan["focus_areas"][:2]) or "Escalate for assessment",
            plan["care_team_tasks"][0]["task"] if plan["care_team_tasks"] else "Review in RN huddle",
        ]
        for plan in plans
    ]

    markdown_sections = [
        "# Intervention Planner (Step 2b)",
        f"Generated care team playbooks for **{len(plans)}** patients.",
        md_table(
            ["Patient", "Priority", "Score", "Focus signals", "Immediate task"],
            table_rows,
        ),
        "\nUse structured content for detailed tasks, education topics, and supporting data.",
    ]

    structured = {
        "generated_at": dt.datetime.utcnow().isoformat() + "Z",
        "filters": {
            "patient_ids": patient_ids or [],
            "limit": limit,
            "include_medium_risk": include_medium_risk,
        },
        "plans": plans,
    }

    return CallToolResult(
        content=[TextContent(type="text", text="\n\n".join(markdown_sections))],
        structuredContent=structured,
    )


@mcp.tool(
    name="visit_checklist",
    description="Step 2c RN visit checklist: pre-visit prep, in-home tasks, and post-visit documentation prompts.",
)
def visit_checklist(ctx: Context, patient_id: str) -> CallToolResult:  # noqa: ARG001
    summary_list = _select_patients(patient_ids=[patient_id], limit=1, include_medium_risk=True)
    summary = summary_list[0] if summary_list else None
    if not summary:
        message = f"Patient {patient_id} not found in dataset."
        return CallToolResult(content=[TextContent(type="text", text=message)], structuredContent={"error": message})

    plan = _build_intervention_plan(summary)

    visit_plan = {
        "pre_visit": [
            "Review latest HbA1c and BP readings; note gaps highlighted in the matrix.",
            "Coordinate equipment (glucometer, cuff) and ensure lab orders are active.",
            "Confirm transportation or caregiver availability for any specialist referrals.",
        ],
        "in_visit": [
            "Perform vital capture (manual BP x2, pulse, weight). Document in MCP before leaving home.",
            "Complete medication reconciliation including insulin or antihypertensive adherence barriers.",
            "Deliver education topics: " + "; ".join(plan["education_topics"]),
            "Collect labs if standing order exists (capillary HbA1c / venipuncture). Package per protocol.",
            "Assess social needs impacting adherence (food access, supplies, cost). Capture SDOH screening.",
        ],
        "post_visit": [
            "Upload vitals and lab specimens; update quality registry within 24 hours.",
            "Trigger care team tasks from planner (" + ", ".join(task["gap_id"] for task in plan["care_team_tasks"]) + ").",
            "Message PCP with concise SBAR summary highlighting uncontrolled metrics.",
            "Schedule follow-up visit or telehealth check based on priority label (" + plan["priority_label"] + ").",
        ],
        "documentation_prompts": [
            "Document rationale for any therapy escalation or patient refusal.",
            "Attach lab requisition IDs and note specimen hand-off time.",
            "Record patient education understanding using teach-back method.",
            "Flag alternate therapy review in quality tracker if indicated.",
        ],
    }

    markdown_sections = [
        f"# RN Visit Checklist — {patient_id}",
        f"**Priority:** {plan['priority_label']} (score {plan['priority_score']}). Risk tier {summary['risk_tier']}.",
        "\n## Pre-visit Prep",
        "\n".join(f"- {item}" for item in visit_plan["pre_visit"]),
        "\n## In-home Activities",
        "\n".join(f"- {item}" for item in visit_plan["in_visit"]),
        "\n## Post-visit Actions",
        "\n".join(f"- {item}" for item in visit_plan["post_visit"]),
        "\n## Documentation Prompts",
        "\n".join(f"- {item}" for item in visit_plan["documentation_prompts"]),
    ]

    structured = {
        "generated_at": dt.datetime.utcnow().isoformat() + "Z",
        "patient": plan["patient"],
        "priority_score": plan["priority_score"],
        "priority_label": plan["priority_label"],
        "visit_plan": visit_plan,
        "care_team_tasks": plan["care_team_tasks"],
        "education_topics": plan["education_topics"],
        "supporting_data": plan["supporting_data"],
    }

    return CallToolResult(
        content=[TextContent(type="text", text="\n\n".join(markdown_sections))],
        structuredContent=structured,
    )


_http_app = mcp.streamable_http_app()


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    async with mcp.session_manager.run():
        yield


def build_app() -> Starlette:
    app = Starlette(routes=[Mount("/mcp", app=_http_app)], lifespan=lifespan)

    app = CORSMiddleware(
        app,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "Mcp-Session-Id"],
        expose_headers=["Mcp-Session-Id"],
    )
    return app


app = build_app()


if __name__ == "__main__":
    from mcp.server.stdio import StdioServerTransport

    transport = StdioServerTransport(mcp)
    mcp.run(transport)
