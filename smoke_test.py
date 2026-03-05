"""Regression smoke test for Step 2 care gap MCP."""

from __future__ import annotations

from db import ensure_database
from server import care_gap_matrix, intervention_planner, visit_checklist


def run_smoke(limit: int = 4) -> None:
    ensure_database()

    matrix = care_gap_matrix(None, limit=limit)
    patients = matrix.structuredContent.get("patients", [])
    if not patients:
        raise AssertionError("care_gap_matrix returned no patients")

    patient_ids = [entry["patient"]["patient_id"] for entry in patients]

    planner = intervention_planner(None, patient_ids=patient_ids)
    plans = planner.structuredContent.get("plans", [])
    if not plans:
        raise AssertionError("intervention_planner returned no plans")

    checklist = visit_checklist(None, patient_id=patient_ids[0])
    if "visit_plan" not in checklist.structuredContent:
        raise AssertionError("visit_checklist missing visit_plan")

    print(
        "Smoke test passed:",
        f"matrix_patients={len(patients)}",
        f"plans={len(plans)}",
        f"checklist_patient={patient_ids[0]}",
    )


if __name__ == "__main__":
    run_smoke()
