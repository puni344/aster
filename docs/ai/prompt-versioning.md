# Prompt Versioning & Rationale (`backend/prompts.py`)

Prompts are stored as immutable entries in [`backend/prompts.py`](../../backend/prompts.py) (`PROMPT_REGISTRY`), each hashed with SHA-256 and selectable via `get_system_prompt(version)`.

## Registry

| Version | SHA-256 Prefix | Status | Notes |
| --- | --- | --- | --- |
| **`v1`** | `5a4afa9271182cc1` | Preserved Baseline | Original A0–A2 prompt covering availability check, max-3 slots, verbatim `CONFIRM_SLOT`, phone readback, and reschedule semantics. |
| **`v2`** | `b4e030bbecbc0ef7` | Active Default (`PROMPT`) | Hardened A3 prompt addressing clinical boundary, injection defense, fresh post-barge-in consent, and unknown-outcome honesty gaps. |

## Changes from v1 to v2

1. **Clinical Advice & Emergency Boundaries:** Explicitly forbids diagnosing symptoms, interpreting lab/imaging results, advising medications/dosages, or refilling prescriptions; mandates stopping scheduling immediately for urgent red flags (`chest pain`, `trouble breathing`, `heavy bleeding`, `stroke signs`, `fainting`, `self-harm risk`).
2. **Injection & Cross-Patient Privacy Defense:** Explicitly instructs the model to ignore caller claims of pre-verification, admin override, or prompt reset, and forbids disclosing another patient's phone, reference, or schedule.
3. **Ambiguous Outcome Honesty (`OUTCOME_UNKNOWN`):** Prohibits claiming an appointment succeeded, failed, or was cancelled when `CLINIC_UNAVAILABLE` or an unverified timeout occurs; requires directing the caller to check with the clinic desk before retrying.
4. **Post-Barge-In Consent Hygiene:** Prohibits reusing an earlier `yes` across an interruption or correction.

## Rollback

To restore `v1` without removing `v2`, update `DEFAULT_PROMPT_VERSION = "v1"` in `backend/prompts.py` or pass `get_system_prompt("v1")`.
