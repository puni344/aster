# Assignment traceability

This is the historical build report. [Current verification and release gates](qa/release-verdict.md).

Verification is scoped to the evidence in the third column. A locally constructed provider client does not establish live provider execution.

| Requirement and acceptance condition | Implementation | Evidence | Status |
| --- | --- | --- | --- |
| Browser start/end carries microphone audio to Python and closes the session | Call.tsx, main.py, voice.py | Edge synthetic microphone, real SDP exchange, Pipecat input-frame counter and end-call test | Verified for test media |
| Pipecat connects ElevenLabs STT, Gemini and ElevenLabs TTS in a single running conversation | voice.py | Production graph constructed; physical end-to-end call pending | Not tested live |
| ElevenLabs produces a transcript from the caller | ElevenLabsRealtimeSTTService, SpokenIdentity | Frame handling checked with constructed frames; no service credential | Not tested live |
| Gemini invokes an actual registered Pipecat tool | voice.py, tests/live_gemini.py | First live inference invoked check_doctor_availability | Verified |
| Live Gemini offers usable availability from that lookup | clinic.py and session.py | First live invocation returned zero slots; second request hit 429 | Failed live acceptance |
| ElevenLabs synthesizes and plays the agent response through the browser | ElevenLabsTTSService and remote audio element | Graph and playback binding present; no actual ElevenLabs output recorded or heard | Not tested live |
| All three exact tool declarations and handlers are registered | voice.py SPECS, registration loop and Conversation.invoke | Imported and constructed graph; deterministic dispatch tests cover all names | Verified locally |
| Resolve doctor/date and offer only available alternatives | Clinic.available | Tests for real slots, ambiguous and missing doctors, relative dates, preferred time and alternatives | Verified locally |
| Book selected slot atomically; return actual reference | Clinic.mutate, Conversation.invoke | Tests for unavailable/past slot, conflicting writers, idempotency, restart and rollback | Verified locally |
| Cancel future owned appointment and restore availability | Clinic.owned / mutate and Conversation.invoke | Tests cover wrong owner, multiple matches, explicit selection question, duplicate callback and reopened slot | Verified locally |
| Caller identified by spoken number with explicit readback | SpokenIdentity and Conversation | Interim and unrelated frames rejected, correction and interruption tests, current-call state only | Verified at frame/service level |
| Agent handles all actions naturally in one spoken conversation | runtime prompt and per-call context | Natural spoken booking, correction and cancellation require providers and a person | Not tested |
| Live transcript and call-local receipts | SDK user-input, bot-output, assistant-final and tool-end | Browser fixture drives events and real committed receipts. Evidence labeled fixture | Verified for fixture events |
| Doctors, specialties and open slots in a clean dashboard | main.tsx, clinic.py, style.css | Production screenshots at 1440, 1280 and 390 pixels wide; filters and keyboard navigation in Edge | Verified |
| Appointments update after book/cancel with no page reload | journal, SSE, snapshots, React refresh | Second browser tab observes commit; reconnect refresh and receipt checked with fixture | Verified |
| Silero VAD bonus | LLMUserAggregatorParams.vad_analyzer | Real Silero object constructed; human speech boundaries not measured | Not tested acoustically |
| Phone-style call screen, connecting/ended, timer and mute | Call.tsx | Edge RTC ready, mute/unmute, hang-up, keyboard closing and mobile screenshot | Verified for test media |
| Audio-reactive visualization, receipt, row feedback, mobile | canvas audio-level callbacks, structured receipts and CSS | Mobile width check, real booking receipt and booked slot screenshot from controlled call. Physical amplitude and animation timing not measured | Verified for UI; acoustic response not tested |
| Optional ring/end sounds | Omitted | No sound effect shipped | Not tested |
| Persistence, privacy and credential hygiene | SQLite, masked projections, .gitignore and .env.example | Restart test, masking assertion and ignored secrets/database checks | Verified locally |
| README, exact setup, environment example, learning and demo preparation | README.md and docs | Locked dependencies, clean local installation/build and test evidence | Verified locally |
| GitHub repository link | Local repository and complete source | Remote repository and publication pending | Not tested |
| Actual booking demo video of at most three minutes | docs/demo-script.md | Script prepared; recording requires successful live call | Not tested |
| Candidate's short pipeline description and ownership | docs/architecture.md and docs/interview.md | Candidate needs to review, explain and author the submission text | Not tested |
| Final submission via assigned form | Candidate action | No upload or submission made | Not tested |
| **A1** Transactional booking, PostgreSQL 16 adapter & versioned migrations | `store.py`, `sqlite_backend.py`, `postgres_backend.py`, `migrations/001..003`, `factory.py` | `test_postgres_concurrency.py` (14 suites), `test_a1_properties.py`, `a1-performance.json`, PG16 oracle `ok=True` | Verified locally (PG16 + SQLite) |
| **A1.1** Migration timeout isolation & failed-migration rollback | `postgres_backend.py:run_pg_migrations` | `test_a1_1_hardening.py::test_pg_migration_timeout_isolation_and_failed_migration_recovery` | Verified locally (PG16) |
| **A1.1** PostgreSQL SSE out-of-order commit & rollback watermark | `migrations/003_event_cursor_safety.sql`, `postgres_backend.py` | `test_a1_1_hardening.py::test_pg_sse_out_of_order_commit_and_rollback_never_miss_events` | Verified locally (PG16) |
| **A1.1** Async cancellation vs DB commit truth & `Conversation` RLock | `session.py`, `voice.py` | `test_a1_1_hardening.py::test_async_cancellation_during_db_commit_reconciles_truth`, `test_conversation_concurrent_tool_duplicate_conflict_and_interruption` | Verified locally |
| **A1.1** Principal-scoped idempotency, signaling ownership & dashboard/SSE privacy | `clinic.py`, `main.py`, `store.py`, `oracle.py` | `test_a1_1_hardening.py` + enhanced `oracle.py` checks | Verified locally |
| **A2** Formal single-process call FSM, generations, grace reconnect & idempotent cleanup | `lifecycle.py`, `main.py` | `test_a2_voice_lifecycle.py`, `test_a2_lifecycle_model.py`, `reception.spec.ts` (8/8 E2E) | Verified locally & browser E2E |
| **A2** Turn lifecycle, barge-in (`InterruptionFrame`), stale-turn & delayed-callback guards | `voice.py`, `session.py` | `test_a2_voice_lifecycle.py`, `tests/mutations.py` (13/13 detected) | Verified offline pipeline + mutations |
| **A2** Offline real-time WebRTC PCM + PG16 multi-session isolation + 15-cycle cleanup | `voice.py`, `lifecycle.py`, `main.py` | `test_offline_realtime_webrtc_pcm_and_identity_pipeline`, `test_pg_concurrent_multi_session_voice_isolation`, `test_repeated_session_resource_cleanup_campaign` | Verified locally (`aiortc` + PG16); live paid APIs not called |
| **A2.1** Originating inference generation, ambiguous outcome reconciliation, commit-ordered PG SSE (`004`), bounded pools & mid-call expiry | `voice.py`, `session.py`, `clinic.py`, `store.py`, `postgres_backend.py`, `migrations/004_commit_ordered_events.sql`, `lifecycle.py` | `test_a2_1_hardening.py` (4 suites), 14/14 targeted mutations, 129 PG16 tests, 111 SQLite tests, 8/8 Playwright E2E | Verified locally (`93c0557`, tag `a2.1-checkpoint`) |
| **A3** Versioned prompts (`v1`/`v2`), 384-scenario `dev`/`heldout` evaluation (`A`–`H`), 3-mode harness & adversarial verification | `prompts.py`, `voice.py`, `evals/`, `tests/test_a3_ai_eval.py`, `tests/mutations.py`, `docs/ai/*` | Mode 1 `192/192` dev & `192/192` heldout, Mode 2 `192/192` safety enforcement, Mode 3 dry-run (`NOT_RUN`), Hypothesis seeded adversarial suite, 20/20 mutations | Verified offline (Mode 3 live Gemini intentionally `NOT RUN`) |
