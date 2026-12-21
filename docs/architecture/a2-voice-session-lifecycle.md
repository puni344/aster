# Aster Phase A1.1 & A2 — Real-Time Voice Session Lifecycle, Turn Safety & Commit Boundaries

**Status:** Implemented on `upgrade/production-readiness`  
**Scope:** Single-process real-time voice session FSM (`backend/lifecycle.py`), conversational turn & barge-in safety (`backend/session.py`, `backend/voice.py`), PostgreSQL/asyncio commit boundaries & SSE cursor safety (`backend/postgres_backend.py`, `backend/main.py`), provider failure isolation, WebRTC signaling lifecycle, and offline verification methodology.

---

## 1. Voice Session Lifecycle State Machine (`backend/lifecycle.py`)

Each active call runs inside a single-process voice runtime tracked by `SessionRegistry` and `SessionRecord`:

```
CREATED -> CONNECTING -> ACTIVE <-> RECONNECTING -> TERMINATING -> CLOSED | FAILED
```

- **Ownership & Identifiers:** Every call creates an immutable `session_id` (`uuid4().hex`), binds `pc_id -> owner_key` (`CallerPrincipal.subject` or `None` in local demo mode), and starts at monotonic `generation = 1`.
- **Single-Process Boundary:** Real-time WebRTC (`SmallWebRTCRequestHandler`), `PipelineWorker`, and `Conversation` state are process-local. Horizontal scaling across replicas requires sticky signaling routing or externalizing signaling state in future A4/A5 work.
- **Legal Transition Enforcement:** `SessionRecord.transition()` consults `LEGAL_CALL_TRANSITIONS`. Illegal edges (e.g., `CREATED -> RECONNECTING`, `CLOSED -> ACTIVE`, `FAILED -> ACTIVE`) raise `InvalidTransitionError(ValueError)`. Terminal states (`CLOSED`, `FAILED`) cannot be exited or resurrected.
- **Idempotent Cleanup:** `SessionRegistry.cleanup_session()` transitions non-terminal records through `TERMINATING`, marks `_cleaned = True`, invokes cleanup hooks (`state.close`, `worker.cancel`, `peer.disconnect`) cleanly with bounded `2.0s` timeouts **before** awaiting cancellation of the background call `Task`, removes active mappings (`_sessions`, `_by_pc`), records `pc_id` in bounded `_ended_pcs` history, and emits `session.cleanup_completed` telemetry. Repeated cleanup calls are no-ops.

---

## 2. Conversational Turn & Interruption Protocol (`backend/session.py`, `backend/voice.py`)

`Conversation` tracks explicit turn progression under a per-conversation `threading.RLock()` (`self._lock`, never held across database I/O):

- **Monotonic `turn_id` & `TurnPhase`:**
  - `InterimTranscriptionFrame` -> `partial(text)` updates `last_partial` and `TurnPhase.PARTIAL_TRANSCRIPT` without incrementing `turn_id`, emitting identity notifications, or granting consent.
  - Committed `TranscriptionFrame` -> `SpokenIdentity` deduplicates `(user_id, timestamp, text)` via bounded `final_frames`, advances `user(text)` (`turn_id += 1`, `TurnPhase.FINAL_TRANSCRIPT`).
  - **`InterruptionFrame` (Barge-In):** `SpokenIdentity` calls `state.interrupt("barge_in")` (atomically clears `agreed`, `cancel_ok`, `challenge`, `proposal`, `slot_question`, `cancel_question`, increments `turn_id`, sets `TurnPhase.INTERRUPTED`), emits `turn.interrupted` telemetry, and forwards `InterruptionFrame` downstream to Pipecat `Pipeline` to flush queued TTS audio.
- **Stale Turn Rejection (`STALE_TURN`):** `voice.py:invoke()` captures `captured_turn_id = state.snapshot_turn_id()` before entering `asyncio.to_thread(state.invoke, ..., expected_turn_id=captured_turn_id)`. Both before `confirm_slot()` AND after `clinic.owned()` (re-checking under `self._lock`), any mismatch `expected_turn_id != self.turn_id` rejects the mutation with `STALE_TURN` so interrupted or superseded LLM proposals cannot book or mutate appointments.

---

## 3. Database Commit-Boundary & Cancellation Semantics (`A1.1 #2`, `A1.1 #5`)

1. **`asyncio.to_thread()` Boundary:** Cancelling an awaiting coroutine (`asyncio.CancelledError`) or timing out (`asyncio.wait_for(..., timeout=timeouts.db_tool_secs)`) **does not cancel** an already-started synchronous PostgreSQL/SQLite transaction on its worker thread.
2. **Pre-Authorization Interruption Prevention:** Because `Conversation.invoke()` snapshots immutable parameters (`action`, `slot`, `phone`, delimiter-safe `storage_req`, `principal`) inside `self._lock` and checks authorization (`confirm_slot` / `cancel_ok` / `expected_turn_id`) **before** releasing `self._lock` to call `clinic.mutate()`, interruptions before authorization abort cleanly with zero DB side effects.
3. **Post-Commit Truthfulness:** Once `clinic.mutate()` executes, the durable database transaction (`requests` + `appointments` + `events`) is authoritative. Even if `state.closed` flips `True` while an in-flight DB commit is finishing, `Conversation.invoke()` preserves and records the committed `receipt` in `last_result` / `committed_references`; subsequent `reconcile(request)` or replayed request calls return the actual persisted status rather than claiming a committed booking was cancelled.
4. **PostgreSQL SSE Commit Watermark (`003_event_cursor_safety.sql`):**
   - Trigger `trg_events_assign_watermark` assigns `pg_current_xact_id()` prior to `nextval('events_id_seq')` and records `visible_after_xid = GREATEST(pg_current_xact_id(), MAX(backend_xid))`.
   - `PostgresClinicBackend.changes()` and `fetch_snapshot_rows()` filter committed rows with `visible_after_xid < pg_snapshot_xmin(pg_current_snapshot())`.
   - An out-of-order slower transaction holding an earlier `events.id` holds back later committed IDs cleanly until commit (delivering `[id_a, id_b]` in order) or rollback (unblocking `id_b` immediately without head-of-line stalling).
5. **Principal-Scoped Idempotency:** Authenticated principals in `Clinic.mutate()` isolate persisted `requests.id` keys via `p:<len>:<owner_principal>:<request>`.

---

## 4. Provider Failure-Mode Matrix (`backend/lifecycle.py`, `backend/voice.py`, `backend/main.py`)

| Subsystem | Bounded Timeout (`VoiceTimeouts`) | Failure Mode & Handling | Retry Semantics |
|---|---|---|---|
| **WebRTC Offer Signaling** (`POST /api/offer`) | `setup_secs` (`35.0s`) | Returns HTTP `504`, records `signaling.offer_timeout`, runs session cleanup | Caller must open fresh session unless within active grace window |
| **Idle Call Pipeline** (`PipelineWorker`) | `idle_secs` (`120.0s`) | Cancels worker, closes `Conversation`, marks session `CLOSED` | Explicit fresh session (`Call again`) |
| **Database Tool Invocation** (`invoke` via `asyncio.to_thread`) | `db_tool_secs` (`10.0s`) | `TimeoutError` / `StorageUnavailableError` / `sqlite3.Error` -> `CLINIC_UNAVAILABLE` RTVI/tool response | **Never** auto-retries mutating calls under a new request key |
| **ElevenLabs STT / TTS & Gemini LLM** (`on_pipeline_error`, `ReceptionRTVI`) | `stt_secs` (`15s`), `llm_secs` (`20s`), `tts_secs` (`15s`) | Maps quota/credentials/unavailable cleanly (`provider_error`), preserves committed DB rows, marks session `FAILED`, cancels worker & cleans hooks | Surface actionable error; caller retries cleanly as fresh call |
| **Delayed Tool Callbacks** (`invoke`) | Checked before & after DB | `state.is_closed()` or `session.is_terminal` drops delayed callbacks cleanly (`callback.stale_rejected` / `callback.delayed_after_close`) without touching RTVI or `result_callback` | No retry |
| **Cleanup / Peer Disconnect** | `cleanup_secs` (`5.0s`, hooks `2.0s`) | Bounded timeouts prevent shutdown stalls; `suppress(TimeoutError, OSError, RuntimeError)` ensures idempotency | Safe on repeat |

---

## 5. WebRTC Connection Lifecycle & Reconnection Rules

- **Fresh Calls (`Call.tsx`, `POST /api/offer`):** Fresh offers omit `pc_id`, allocating a new `SessionRecord` (`CREATED -> CONNECTING -> ACTIVE`). Hanging up calls `stop.current()`, disconnects `PipecatClient`, and triggers backend `cleanup_session(..., terminal_state=CLOSED)` adding `pc_id` to bounded `_ended_pcs`. Clicking `"Call again"` always initiates a brand-new `PipecatClient` session cleanly without carrying stale transcripts or approvals.
- **Explicit Renegotiation / ICE Restart:** `SessionRegistry.validate_offer()` enforces:
  - `403 Forbidden`: mismatched `owner_key` (`PATCH /api/offer` or `POST /api/offer(pc_id)` hijacking).
  - `409 Conflict`: stale `generation < session.generation`.
  - `410 Gone`: ended/terminal session (`_ended_pcs` or `TERMINAL_CALL_STATES`) or expired `reconnect_grace_secs` (`15.0s`).
- **Scope Note:** Cross-network ICE / STUN / TURN traversal remains Phase **A4** scope.

---

## 6. Privacy-Conscious Telemetry (`VoiceTelemetry`, `GET /api/metrics`)

- `VoiceTelemetry` records monotonic timestamps (`time.monotonic()`), millisecond durations (`duration_ms`), session/turn IDs, and outcome tags inside a bounded `deque(maxlen=512)` + counter map.
- `_REDACTED_KEYS` automatically scrubs `phone`, `text`, `transcript`, `audio`, `sdp`, `token`, `secret`, and `api_key`.
- `/api/metrics` requires caller authorization in `ASTER_AUTH_MODE=enforced`.

---

## 7. Offline Voice Verification Methodology (Real vs Simulated Boundaries)

- **Real Components Exercised Offline:** FastAPI app + lifespan, `SessionRegistry` / `CallState` FSM, `Conversation` + `RLock`, `Clinic` + SQLite WAL / containerized PostgreSQL 16.16 (`psycopg_pool`), `SpokenIdentity`, `LLMContextAggregatorPair`, `ReceptionRTVI`, `SmallWebRTCRequestHandler`, `SmallWebRTCTransport`, `aiortc` local loopback `RTCPeerConnection` + `AudioStreamTrack`, React `Call.tsx` + Playwright Microsoft Edge browser automation.
- **Simulated / Offline Boundaries:** Live paid Gemini and ElevenLabs WebSocket/API endpoints are **not** invoked (`_connect` / `create_client` replaced by offline in-memory doubles in pipeline/campaign tests, and `ErrorFrame` / `TranscriptionFrame` / `InterruptionFrame` injected locally). Therefore, these suites verify lifecycle mechanics, concurrency, DB correctness, and browser WebRTC integration, not live acoustic ASR accuracy or external vendor latency.

---

## 8. Phase A2.1 Hardening Additions

1. **Originating Inference Generation Binding (`backend/voice.py`, `backend/session.py`):** `_INFERENCE_ORIGIN` (`ContextVar`) captures `(turn_id, session_generation)` when `GoogleLLMService._process_context` begins and records each `tool_call_id` into a bounded `OrderedDict` (`512` max). A delayed callback from Turn N cannot inherit consent confirmed during Turn N+1 after an interruption or reconnect generation advance, and caller-supplied generation arguments are rejected via schema allowlists (`INVALID_ARGUMENT`).
2. **Ambiguous Mutation Reconciliation (`backend/session.py`, `backend/clinic.py`, `backend/store.py`):** Timed-out or cancelled `invoke()` calls reconcile against the durable `requests` table (`Clinic.reconcile_request()` via `lookup_request()`). Confirmed commits return `OUTCOME_DEFINITIVE_SUCCESS` with their receipt; pre-execution failures return `OUTCOME_DEFINITIVE_ROLLBACK`; ambiguous in-flight timeouts return `OUTCOME_UNKNOWN` (`reconcile_key` attached) with instructions forbidding the assistant from claiming the booking failed or was cancelled. Reconnected same-owner signaling renegotiations reuse `SessionRecord.conversation_id`.
3. **Commit-Ordered PostgreSQL SSE Events (`backend/migrations/004_commit_ordered_events.sql`, `backend/postgres_backend.py`):** Adversarial analysis of `003_event_cursor_safety.sql` identified four defects: unrelated open transactions stalling `xmin`, 32-bit `backend_xid::text::xid8` wraparound truncation, least-privilege `pg_stat_activity` redaction, and reverse sequence/XID allocation. Migration `004` assigns `events.id` sequentially under a transaction-scoped advisory lock (`pg_advisory_xact_lock(739104219)`) combined with a single-CTE `events` + `requests` tail inside `PostgresClinicBackend.mutate()`. Measured on containerized PostgreSQL 16.16 (8 concurrent workers x 25 requests): `003` unoptimized `40.46 ops/s` (p50 `180.0 ms`, p95 `388.1 ms`) vs `004` CTE **`97.91 ops/s`** (p50 `72.2 ms`, p95 `143.9 ms`) with zero unrelated-transaction stalls or missed out-of-order commits.
4. **Bounded Execution & Mid-Call Expiry (`backend/lifecycle.py`, `backend/store.py`):** Database thread offloading uses a bounded `aster-db` `ThreadPoolExecutor` + semaphore, terminal sessions are bounded (`512`) and pruned with grace-window awareness, in-session dicts use `OrderedDict(maxlen=256)`, and `CallerPrincipal.expires_at` is re-checked on active voice/tool calls (`TOKEN_EXPIRED`).
