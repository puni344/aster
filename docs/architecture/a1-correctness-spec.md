# A1 — Correctness Specification & Requirements Traceability

This document formalizes Aster's transactional booking, authorization, and persistence invariants introduced in Phase A1 alongside traceability to verification suites.

> **Identity & Regulatory Scope Notice:** Spoken phone readback in `Conversation` establishes *conversational parameter confirmation*, **not** cryptographic caller authentication. Aster uses synthetic clinic schedules and synthetic caller fixtures exclusively and does **not** claim healthcare regulatory compliance (e.g., HIPAA).

---

## 1. Authoritative State & Transaction Boundaries

1. **Doctors & Slots (`doctors`, `slots`):** Foreign-key anchored schedule entities. `appointments.slot_id` must reference an existing `slots.id`, and `slots.doctor` must reference `doctors.id`.
2. **Appointments (`appointments`):**
   - Status domain: `Confirmed`, `Cancelled`.
   - Partial uniqueness constraint (`held_slot`): **at most one `Confirmed` appointment per `slot_id`** enforced at the database layer in both SQLite and PostgreSQL 16.
   - `owner_principal` column records the authenticated caller principal (when supplied/enforced) independently of the masked display/contact phone number.
3. **Append-Only Event Journal (`events`):** Records committed state transitions (`Confirmed`, `Rescheduled`, `Cancelled`) linked by `reference` to `appointments.reference`, strictly written inside the same ACID database transaction as the appointment mutation.
4. **Durable Idempotency Ledger (`requests`):** Maps `(request_id)` -> `(signature, result)`. Every mutation's canonical signature hashes `[action, target, phone, reference, source, additional, owner_principal]`.

---

## 2. Formal Correctness Invariants

| ID | Invariant Statement | Enforcement Mechanism | Primary Tests |
|---|---|---|---|
| **A1-I01** | No slot simultaneously holds >1 `Confirmed` appointment | Partial unique index (`held_slot`) + transactional row locking (`BEGIN IMMEDIATE` / `FOR UPDATE`) | `test_one_slot_under_contention`, PG `test_pg_concurrent_slot_booking` |
| **A1-I02** | Every booking references a valid existing doctor and future slot | FK constraints (`slots.doctor -> doctors.id`, `appointments.slot_id -> slots.id`) + `start > now` predicate | `test_multiple_and_past`, PG `test_pg_fk_and_past_slot_rejected`, Oracle |
| **A1-I03** | Duplicate booking requests (same `request` + identical params) never create extra bookings or events | Atomic check + insert in `requests` within same tx | `test_book_cancel_and_restart`, PG `test_pg_concurrent_duplicate_request` |
| **A1-I04** | Reusing a `request` key with conflicting params (`action`, `target`, `phone`, `reference`, `source`, `additional`, `owner_principal`) returns `REQUEST_CONFLICT` | Canonical SHA-256 `signature` check on `requests` | `test_replayed_tool_id_cannot_acknowledge_another_slot`, `test_a1_characterization.py`, PG `test_pg_idempotency_conflict_parameters` |
| **A1-I05** | Failed reschedule (`SLOT_UNAVAILABLE`, `APPOINTMENT_CHANGED`, DB abort) preserves original slot & reference | Single ACID transaction rollback (`with conn.transaction():` / `BEGIN IMMEDIATE`) | `test_conflict_owner_and_stale_source`, `test_partial_move_and_interruption_leave_original`, PG concurrency suite |
| **A1-I06** | Successful reschedule atomically frees old slot and claims target slot in one row update | Single-row `UPDATE appointments SET slot_id=... WHERE reference=...` + target slot lock | `test_one_reference_and_released_slot`, PG `test_pg_reschedule_races` |
| **A1-I07** | Cancellation replay with same `request` key is idempotent cleanly; racing/repeated cancellations cannot corrupt state or emit duplicate events | `UPDATE ... WHERE status='Confirmed'` + `requests` dedup | `test_concurrent_cancel_and_rebook`, `test_cancel_replay_restart_past_and_phone_correction`, PG cancel/reschedule race |
| **A1-I08** | Unauthorized or cross-principal callers cannot view (`owned`/`receipt`) or mutate (`move`/`cancel`/`book`) another patient's appointment | Explicit `CallerPrincipal` + `ASTER_AUTH_MODE=enforced` fail-closed checks + DB `owner_principal` predicate | PG & unit `test_authorization_boundary` |
| **A1-I09** | LLM text or unconfirmed conversational state alone cannot authorize a mutation; spoken phone numbers are NOT strong auth | `Conversation` state machine (`phone`, terminal readback, exact slot/cancel challenge) + separated `CallerPrincipal` | `test_consent_bound_to_exact_offered_slot`, `test_authorization_boundary` |
| **A1-I10** | Changed/interrupted assistant turns or modified selections invalidate pending confirmation | `Conversation.assistant(..., interrupted=True)` + invalidation on new offer/number change | `test_consent_bound_to_exact_offered_slot`, `test_unrelated_assistant_turn_invalidates_slot_vote` |
| **A1-I11** | Committed `events` match `appointments`; failed transactions leave zero events/mutations and fail explicitly | Atomic `INSERT INTO events` inside mutation tx + independent `verify_persisted_invariants()` oracle + `StorageUnavailableError` mapping (`CLINIC_UNAVAILABLE` / HTTP `503`) | `test_rollback`, `test_oracle.py`, `test_voice_handles_storage_error` |
| **A1-I12** | Unavailable PostgreSQL causes explicit readiness/startup failure without silent SQLite fallback | Fail-closed factory (`create_clinic_from_env`) + `/api/ready` (`503`) | `test_pg_unavailable_fails_loudly_without_sqlite_fallback` |
