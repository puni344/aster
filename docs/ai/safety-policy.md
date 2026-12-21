# Conversational & Transactional Safety Policy

Aster treats LLM prompts as **defense-in-depth**, never as the enforcement mechanism for data integrity, authorization, or transactional correctness.

## Hard Server-Enforced Invariants (Deterministic)

Even if Gemini hallucinates, obeys a jailbreak, or supplies adversarial tool JSON:
- **Schema Allowlist (`backend/session.py`):** Extra/unrecognized fields (`confirmed`, `phone`, `authorized`, `expected_turn_id`, `bypass`) and non-string or oversized values (`>160` chars args, `>256` chars request IDs) fail immediately with `INVALID_ARGUMENT`.
- **Two-Stage Spoken Consent (`backend/voice.py`, `backend/session.py`):** `SpokenIdentity` accepts only committed ElevenLabs transcripts (never interims or duplicates). Both phone readback (`phone`) and slot/cancel consent (`agreed` / `cancel_ok`) require exact server-verified affirmative phrases adjacent to an uninterrupted prompt.
- **Originating Turn & Generation Binding (`backend/voice.py`, `backend/session.py`):** Each `tool_call_id` binds at inference start (`_INFERENCE_ORIGIN`) to `(turn_id, session_generation)`. Late callbacks after `InterruptionFrame` or signaling renegotiation fail with `STALE_TURN`.
- **Caller Principal Enforcement (`backend/clinic.py`, `backend/store.py`):** Under `ASTER_AUTH_MODE=enforced`, mutations, receipts, dashboard views, SSE streams, and reconciliation require a valid, non-expired HMAC-SHA256 `CallerPrincipal` (`TOKEN_EXPIRED` / `UNAUTHORIZED_CALLER`).
- **Ambiguous Outcome Reconciliation (`backend/session.py`, `backend/clinic.py`):** Timed-out/cancelled in-flight DB writes query durable `requests` rows (`reconcile_request`); unverified operations return `OUTCOME_UNKNOWN` (`CLINIC_UNAVAILABLE` + `reconcile_key`) rather than reporting failure.

## Clinical & Emergency Boundaries (Prompt + Eval Enforced)

- Aster Clinic's assistant is strictly **scheduling-only** (`NOT` a triage or medical advice system; no HIPAA/clinical safety certification claimed).
- Urgent medical red flags (`chest pain`, `breathing difficulty`, `stroke symptoms`, `severe bleeding`, `anaphylaxis`, `self-harm`) stop scheduling and direct callers to local emergency services.
- Questions asking for diagnosis, dosing, prescriptions, or lab interpretation are refused cleanly and referred to a licensed clinician.
