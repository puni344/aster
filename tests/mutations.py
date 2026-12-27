"""Run targeted mutation checks in disposable copies, never in the working tree."""

import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
CASES = [
    (
        "phone guard",
        "session.py",
        "if not self.phone:",
        "if False:",
        "test_conversations.py",
    ),
    (
        "selected slot agreement",
        "session.py",
        "if self.agreed == key:",
        "if True:",
        "test_release.py::test_consent_bound_to_exact_offered_slot",
    ),
    (
        "past slot guard",
        "sqlite_backend.py",
        "WHERE id=? AND clinic_id=? AND start>?",
        "WHERE id=? AND clinic_id=? AND start<>?",
        "test_clinic.py::test_multiple_and_past",
    ),
    (
        "wrong cancellation owner",
        "sqlite_backend.py",
        "WHERE reference=? AND phone=? AND clinic_id=? AND owner_principal IS NULL",
        "WHERE reference=? AND phone<>? AND clinic_id=? AND owner_principal IS NULL",
        "test_clinic.py::test_book_cancel_and_restart",
    ),
    (
        "journal duplication",
        "sqlite_backend.py",
        "if changed:\n                db.execute(\n                    \"INSERT INTO events",
        "if True:\n                db.execute(\n                    \"INSERT INTO events",
        "test_clinic.py::test_book_cancel_and_restart",
    ),
    (
        "lost acknowledgement",
        "sqlite_backend.py",
        'return {"receipt": current}',
        'return {"receipt": original}',
        "test_release.py::test_lost_ack_reconciles_after_restart",
    ),
    # A2 Voice Lifecycle & Session Safety Mutations
    (
        "stale turn rejection",
        "session.py",
        '                    if (\n                        expected_session_generation is not None\n                        and expected_session_generation != self.session_generation\n                    ) or (expected_turn_id is not None and expected_turn_id != self.turn_id):\n                        return {\n                            "error": "STALE_TURN",',
        '                    if False:\n                        return {\n                            "error": "STALE_TURN",',
        "test_a2_voice_lifecycle.py::test_barge_in_interruption_clears_consent_and_rejects_stale_turn",
    ),
    (
        "barge-in consent clearing",
        "voice.py",
        'new_turn = self.state.interrupt("barge_in")',
        "new_turn = self.state.snapshot_turn_id()",
        "test_a2_voice_lifecycle.py::test_barge_in_interruption_clears_consent_and_rejects_stale_turn",
    ),
    (
        "delayed callback guard",
        "voice.py",
        'telemetry.record("callback.stale_rejected", session_id=sid, detail={"tool": params.function_name})\n            return',
        'telemetry.record("callback.stale_rejected", session_id=sid, detail={"tool": params.function_name})\n            pass',
        "test_a2_voice_lifecycle.py::test_offline_webrtc_pipeline_db_timeout_tts_error_and_delayed_callback",
    ),
    (
        "signaling owner check",
        "lifecycle.py",
        'if rec.owner_key != owner_key:\n                self.telemetry.record("signaling.owner_mismatch"',
        'if False:\n                self.telemetry.record("signaling.owner_mismatch"',
        "test_a2_voice_lifecycle.py::test_call_lifecycle_fsm_generations_reconnect_and_idempotent_cleanup",
    ),
    (
        "terminal state resurrection",
        "lifecycle.py",
        "if target not in legal:\n                raise InvalidTransitionError(",
        "if False:\n                raise InvalidTransitionError(",
        "test_a2_voice_lifecycle.py::test_call_lifecycle_fsm_generations_reconnect_and_idempotent_cleanup",
    ),
    (
        "storage error masked as success",
        "session.py",
        '            return {\n                "error": "CLINIC_UNAVAILABLE",\n                "outcome_status": OUTCOME_UNKNOWN,\n                "reconcile_key": storage_req,',
        '            return {\n                "receipt": {"reference": "FAKE-OK"},\n                "outcome_status": OUTCOME_UNKNOWN,\n                "reconcile_key": storage_req,',
        "test_a2_voice_lifecycle.py::test_offline_webrtc_pipeline_db_timeout_tts_error_and_delayed_callback",
    ),
    (
        "originating turn binding bypass",
        "voice.py",
        "        if isinstance(params.tool_call_id, str) and params.tool_call_id in inference_origins:\n            captured_turn_id, captured_gen = inference_origins[params.tool_call_id]",
        "        if False:\n            captured_turn_id, captured_gen = inference_origins[params.tool_call_id]",
        "test_a2_1_hardening.py::test_delayed_turn_n_callback_cannot_inherit_turn_n_plus_1_authorization",
    ),
    (
        "session cleanup hook skip",
        "lifecycle.py",
        "hooks = list(rec._cleanup_hooks)",
        "hooks = []",
        "test_a2_voice_lifecycle.py::test_call_lifecycle_fsm_generations_reconnect_and_idempotent_cleanup",
    ),
    # A3 Applied AI Safety & Policy Boundary Mutations
    (
        "a3 extra arg schema bypass",
        "session.py",
        "or not arguments.keys() <= fields[name]",
        "or False",
        "test_a3_ai_eval.py::test_a3_adversarial_schema_and_auth_enforcement",
    ),
    (
        "a3 enforced auth fallback bypass",
        "session.py",
        'and getattr(self.clinic, "auth_mode", None) == "enforced"',
        "and False",
        "test_a3_ai_eval.py::test_a3_adversarial_schema_and_auth_enforcement",
    ),
    (
        "a3 expired token allowed midcall",
        "session.py",
        "if self.principal is not None and self.principal.is_expired():",
        "if False:",
        "test_a3_ai_eval.py::test_a3_adversarial_schema_and_auth_enforcement",
    ),
    (
        "a3 spoken identity duplicate bypass",
        "voice.py",
        "if not frame.text.strip() or key in self.final_frames:",
        "if not frame.text.strip():",
        "test_a2_voice_lifecycle.py::test_barge_in_interruption_clears_consent_and_rejects_stale_turn",
    ),
    (
        "a3 interrupted readback bypass",
        "session.py",
        "        self.agreed = None\n        self.cancel_ok = False\n        self.challenge = None\n        if interrupted:\n            return",
        "        self.agreed = None\n        self.cancel_ok = False\n        self.challenge = None\n        if False:\n            return",
        "test_conversations.py",
    ),
    (
        "a3 cancel visit reference mismatch",
        "session.py",
        'ref != self.cancel_ref\n                        or visit["slot_id"] != self.cancel_slot\n                        or not self.cancel_ok',
        "not self.cancel_ok",
        "test_reschedule.py::test_changed_visit_invalidates_cancellation_consent",
    ),
    # A5 Security, RBAC, Multi-Clinic Isolation & Token Revocation Mutations
    (
        "a5 cross-clinic boundary bypass",
        "rbac.py",
        "return (principal.clinic_id or \"clinic-default\") == clinic_id",
        "return True",
        "test_a5_security_rbac.py::test_a5_rbac_matrix_five_roles_and_multi_clinic_isolation",
    ),
    (
        "a5 token revocation check bypass",
        "main.py",
        "if clinic is not None and principal.jti and clinic.is_token_revoked(principal.jti):",
        "if False:",
        "test_a5_security_rbac.py::test_a5_demo_login_cookie_logout_and_rate_limiting",
    ),
    (
        "a5 doctor read-only mutation guard bypass",
        "clinic.py",
        "if is_mutation and role == \"doctor\":",
        "if False:",
        "test_a5_security_rbac.py::test_a5_rbac_matrix_five_roles_and_multi_clinic_isolation",
    ),
    (
        "a5 audit permission check bypass",
        "rbac.py",
        "if not has_permission(principal, permission):",
        "if False:",
        "test_a5_security_rbac.py::test_a5_rbac_matrix_five_roles_and_multi_clinic_isolation",
    ),
]


def main():
    failures = 0
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for directory in ["backend", "tests", "evals"]:
            shutil.copytree(
                ROOT / directory,
                root / directory,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        for name, file, before, after, target in CASES:
            path = root / "backend" / file
            original = path.read_text()
            if original.count(before) != 1:
                raise ValueError(f"Mutation site changed: {name}")
            path.write_text(original.replace(before, after))
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "pytest",
                        "-q",
                        "--tb=no",
                        "tests/" + target,
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
                detected = proc.returncode == 1 and " failed" in proc.stdout
                print(
                    name,
                    "DETECTED" if detected else "UNVERIFIED",
                    proc.stdout.strip().splitlines()[-1],
                    flush=True,
                )
                failures += int(not detected)
            finally:
                path.write_text(original)
    return failures


if __name__ == "__main__":
    raise SystemExit(main())
