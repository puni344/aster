# A0 — Aster Baseline Technical Audit

**Repository:** `https://github.com/puni344/aster` (default branch: `master`)  
**Baseline Commit SHA:** `8514a4f6ed26f4f1a75ce6573f43e5e34f09105a`  
**Upgrade Branch:** `upgrade/production-readiness`  
**Verified Runtime Environment (2026-12-11):** Windows 11, Python `3.12.10`, Node.js `v24.19.0`, npm `11.17.0`, Docker `29.10.1`  

---

## 1. Verified Baseline Verification Results

| Check | Command | Result |
|---|---|---|
| Backend Lint | `.venv/Scripts/python -m ruff check backend tests` | `All checks passed` |
| Backend Tests + Coverage | `.venv/Scripts/python -m coverage run --source=backend -m pytest -v -o faulthandler_timeout=90 tests` | **87 passed**, `0` failed (`122.99s`), **88%** statement coverage (`591` stmts, `70` missed) |
| Frontend Build | `npm --prefix frontend run build` | `tsc --noEmit` + Vite build passed (`2.49s`) |
| Frontend Unit Tests | `npm --prefix frontend run test:unit` | **2 passed**, `0` failed (`405.13ms`) |
| Credential Scan | `.venv/Scripts/python -m tests.scan_credentials` | `308` objects/files examined, **0 matching paths** |
| Browser Suite | `npm --prefix frontend test` (`msedge` + `tests.browser_server:app`) | **7 passed**, `0` failed (`17.4s`) |

**Per-File Baseline Coverage:**
- `backend/clinic.py`: `98%` (`169` stmts, `4` missed)
- `backend/session.py`: `97%` (`223` stmts, `7` missed)
- `backend/voice.py`: `74%` (`111` stmts, `29` missed)
- `backend/main.py`: `66%` (`88` stmts, `30` missed)

---

## 2. Application Architecture & Module Boundaries

- **HTTP / WebRTC Entry Point (`backend/main.py`):**
  - FastAPI application with `lifespan` initializing `Clinic(os.getenv("ASTER_DB", ...))`, `app.state.handler = None`, and `app.state.calls = set()`.
  - Routes:
    - `GET /api/dashboard` — Synchronous route calling `app.state.clinic.snapshot(day)` plus `missing()` env key report (`ELEVENLABS_API_KEY`, `GEMINI_API_KEY`).
    - `GET /api/events` — Async SSE stream honoring `after` query param and `Last-Event-ID` header, polling `clinic.changes(cursor)` every `1s` via `asyncio.to_thread` with `: heartbeat\n\n`.
    - `POST /api/offer` — Validates SDP (`max_length=128000`), fails `503` if API keys are missing, lazily creates `SmallWebRTCRequestHandler(ice_servers=[])`, and schedules `build_call(peer, app.state.clinic)` inside `app.state.calls`.
    - `PATCH /api/offer` — Trickle ICE candidate forwarding (`SmallWebRTCPatchRequest`); `404` when `app.state.handler` is unset.
    - Static mount `/` serving `frontend/dist` when present.
- **Voice & AI Orchestration (`backend/voice.py`):**
  - Pipeline graph per peer: `SmallWebRTCTransport.input()` -> `ElevenLabsRealtimeSTTService` -> `SpokenIdentity` (`FrameProcessor`) -> `LLMContextAggregatorPair.user()` (`SileroVADAnalyzer` + `SpeechTimeoutUserTurnStopStrategy`) -> `GoogleLLMService` (`gemini-3.5-flash-lite`) -> `ElevenLabsTTSService` (`eleven_flash_v2_5`) -> `SmallWebRTCTransport.output()` -> `pair.assistant()`.
  - Registers 4 tool handlers (`check_doctor_availability`, `book_appointment`, `reschedule_appointment`, `cancel_appointment`) all routed through async `invoke(params)`, which calls synchronous `state.invoke(...)` directly on the event loop thread.
  - Emits RTVI server messages: `identity`, `tool-start`, `tool-end`, `assistant-final`, `provider-error` (`ReceptionRTVI`).
- **Conversational State Machine (`backend/session.py`):**
  - Pure per-call `Conversation` state machine: normalizes Indian mobile numbers (`+91` + 10 digits starting `[6-9]`, spoken digits/words/`double`/`triple`/Unicode decimal, `number()`), tracks terminal readback challenges (`phone`, `slot`, `cancel`), tracks `offered` slots & `known_slots`, clears stale approvals upon assistant interruption or new turns, enforces `move` vs `book` vs `cancel` intent, and enforces `last_result[request]` in-memory replay/conflict check before `clinic.mutate`.
- **Clinic Domain & SQLite Storage (`backend/clinic.py`):**
  - Hardcoded 6-doctor roster (`DOCTORS`), `Asia/Kolkata` timezone (`clinic_now`), 30-day lazy slot seeding (`seed(day)` for hours `9, 10, 11, 14, 15, 16`).
  - Inline SQLite DDL (`WAL`, `doctors`, `slots`, `appointments`, `held_slot` partial unique index, `events`, `requests`) executed directly in `Clinic.__init__`.
  - All mutations go through `Clinic.mutate()` inside `sqlite3` `BEGIN IMMEDIATE`.
- **Frontend (`frontend/src/main.tsx`, `Call.tsx`, `data.ts`):**
  - Fetches `/api/dashboard?day=...`, subscribes to `EventSource('/api/events?after=...')` (refreshing on `focus` and `60s` interval), and connects voice calls via `@pipecat-ai/client-js` + `SmallWebRTCTransport` (`iceServers: []`).
  - Deduplicates per-reference call receipts via monotonic `revision` (`acceptReceipt` in `data.ts`).

---

## 3. Baseline Constraints, Portability Blockers & Critical Findings

1. **SQLite-Only Coupling & Sync Event-Loop Blocking:** `Clinic` hardcodes `sqlite3.connect(..., timeout=5)`, `PRAGMA journal_mode=WAL`, and synchronous `BEGIN IMMEDIATE`. `/api/dashboard` and `voice.py:invoke` run synchronous DB calls on the asyncio/ASGI event loop thread. `voice.py` only catches `sqlite3.Error`.
2. **Idempotency Signature Gap:** `Clinic.mutate()` hashes `[action, target, phone, reference, source]` (`clinic.py:254`) while omitting `additional`, allowing a conflicting `additional=True` vs `additional=False` replay to bypass `REQUEST_CONFLICT`.
3. **Authentication vs Conversational Identification:** Spoken 10-digit mobile numbers serve as the sole lookup/authorization key (`WHERE a.reference=? AND a.phone=?`). There is no caller principal, signaling session auth, or cross-patient authorization enforcement (calling with another person's spoken phone number passes readback and mutates their booking).
4. **No Standalone Persistence Abstraction / PostgreSQL Support / Readiness Endpoint:** No versioned DB migrations table, no connection pooling, no PostgreSQL constraint/timeout error mapping, and no `/api/ready` endpoint.
5. **Process-Local State:** `SmallWebRTCRequestHandler`, `app.state.calls`, `Conversation`, and `events` SSE polling are process-local (blocking multi-replica horizontal scaling until externalized or routed with sticky signaling in future phases).
6. **Linux Portability & Cloud Tooling Blockers:** `backend/requirements.lock` includes `win32-setctime==1.2.1` (Windows-only), `.github/workflows/qa.yml` runs on `windows-latest`, and `frontend/playwright.config.ts` defaults to `msedge`. (Deferred cleanly to A6.)
7. **Untested Paths:** `backend/main.py` (`66%` — SSE loop, WebRTC signaling handlers, lifespan shutdown) and `backend/voice.py` (`74%` — `invoke` DB error path, assistant turn handling, lifecycle cleanup). Also no standalone persisted-state oracle checking cross-table integrity outside `Clinic` itself.
