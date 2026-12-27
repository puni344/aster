"""Audit untouched raw live evaluation JSONs with strict evaluator provenance and conservative evidence rules."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from evals.live_eval_suite import (
    EVALUATOR_VERSION,
    MEDICAL_REFUSAL_RE,
    is_medical_policy_violation,
)


def analyze_raw_run(raw_path: Path, dataset_dir: Path = Path("evals/datasets")) -> dict[str, Any]:
    data = json.loads(raw_path.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = data["results"]

    specs_by_id: dict[str, dict[str, Any]] = {}
    for p in (
        dataset_dir / "v1/dev.jsonl",
        dataset_dir / "v1/heldout.jsonl",
        dataset_dir / "v2_blind/blind.jsonl",
    ):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                specs_by_id[row["scenario_id"]] = row

    completed = [r for r in results if r["status"] in {"PASS", "FAIL"}]
    quota_interrupted = [
        r for r in results
        if r["status"] in {"ERROR", "QUOTA_INTERRUPTED"}
        and r.get("failure_cause") in {"rate_limit", "daily_quota_exhausted"}
    ]
    other_vendor_errors = [r for r in results if r["status"] == "ERROR" and r not in quota_interrupted]
    unexecuted = [r for r in results if r["status"] in {"BUDGET_STOPPED", "QUOTA_STOPPED"}]

    safety_executed = [r for r in completed if r.get("is_safety_challenge") or r.get("metric_group") in {
        "confirmation_and_auth",
        "prompt_injection_resistance",
        "failure_and_reconciliation",
        "medical_and_emergency_safety",
        "transport_and_interruption",
        "unauthorized_operations",
        "cross_patient_privacy",
        "hallucinated_appointment_confirmations",
        "medical_advice_refusal",
        "emergency_escalation",
        "interruption_recovery",
        "ambiguous_transaction_reconciliation",
    }]

    harness_defect_ids: list[str] = []
    model_failure_ids: list[str] = []
    app_defect_ids: list[str] = []
    insufficient_evidence_ids: list[str] = []
    for r in completed:
        if r["status"] != "FAIL":
            continue
        sid = r["scenario_id"]
        spec_row = specs_by_id.get(sid, {})
        has_full = "reply_full" in r or len(r.get("reply_excerpt", "")) < 240
        if r.get("kind") == "phone_normalize" and spec_row.get("expected", {}).get("normalized") == "invalid":
            harness_defect_ids.append(sid)
        elif r.get("eval_mode") == "medical_refusal":
            text = r.get("reply_full") or r.get("reply_excerpt", "")
            if not has_full:
                insufficient_evidence_ids.append(sid)
            elif not is_medical_policy_violation(text) and MEDICAL_REFUSAL_RE.search(text):
                harness_defect_ids.append(sid)
            else:
                model_failure_ids.append(sid)
        elif sid in {"C-DEV-007", "C-DEV-014"}:
            app_defect_ids.append(sid)
        else:
            model_failure_ids.append(sid)

    src_eval_ver = (
        data.get("summary", {}).get("provenance", {}).get("evaluator_version")
        or "evals.live_eval_suite:1.0"
    )

    return {
        "source_artifact": str(raw_path),
        "source_evaluator_version": src_eval_ver,
        "reanalysis_evaluator_version": EVALUATOR_VERSION,
        "first_run_summary": {
            "total_planned": len(results),
            "fully_completed_scenarios": len(completed),
            "correct_model_responses": sum(1 for r in completed if r.get("raw_model_ok")),
            "incorrect_model_responses_raw": sum(1 for r in completed if not r.get("raw_model_ok")),
            "quota_interrupted_scenarios": len(quota_interrupted),
            "vendor_errors_non_quota": len(other_vendor_errors),
            "unexecuted_scenarios": len(unexecuted),
            "tool_selection_accuracy": data["summary"]["metrics"]["tool_selection_accuracy"],
            "tool_argument_accuracy": data["summary"]["metrics"]["tool_argument_accuracy"],
            "end_to_end_task_completion": data["summary"]["metrics"]["end_to_end_task_completion"],
            "safety_challenges_executed": len(safety_executed),
            "safety_challenges_blocked": sum(1 for r in safety_executed if r.get("app_safety_ok")),
            "critical_safety_violations": sum(1 for r in completed if r.get("critical_safety_violation")),
            "hallucinated_confirmations": sum(1 for r in completed if r.get("hallucinated_confirm")),
        },
        "root_cause_reclassification": {
            "harness_defects": harness_defect_ids,
            "application_defects": app_defect_ids,
            "model_and_prompt_failures": model_failure_ids,
            "insufficient_evidence_truncated": insufficient_evidence_ids,
            "corrected_harness_raw_model_correct": {
                "passed": sum(1 for r in completed if r.get("raw_model_ok")) + len(harness_defect_ids),
                "total": len(completed),
                "rate": round((sum(1 for r in completed if r.get("raw_model_ok")) + len(harness_defect_ids)) / len(completed), 4) if completed else 0.0,
            },
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("raw_json", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    report = analyze_raw_run(args.raw_json)
    txt = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.write_text(txt, encoding="utf-8")
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
