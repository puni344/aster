# Aster · Resilient Voice & Clinic Appointment System

Aster is a synthetic clinic appointment scheduling and real-time WebRTC voice reception system engineered for PostgreSQL 16 concurrency correctness, role-based access control, fail-closed voice session safety, and reproducible multi-replica deployment.

> **Disclaimer:** Aster operates exclusively on fictional doctor rosters and synthetic patient data. It makes no claim of HIPAA compliance, SOC 2 certification, or clinical readiness.

## Architecture & Engineering Highlights

- **Transactional Scheduling & Dual Persistence:** Supports standalone SQLite (`ASTER_BACKEND=sqlite`) and PostgreSQL 16 (`ASTER_BACKEND=postgres`) with partial unique slot indexing (`held_slot`), atomic reschedule (`FOR UPDATE` row locking + idempotent request receipts), advisory-serialized commit-ordered SSE revisions (`events_assign_watermark()`), and an independent raw-table correctness oracle (`backend/oracle.py`).
- **Real-Time Voice & Turn Safety:** Pipecat WebRTC pipeline (`ElevenLabs` STT/TTS + `Google Gemini` function calling) with explicit `CallState` lifecycle generations, barge-in `InterruptionFrame` direction filtering, originating inference turn binding, ambiguous timeout reconciliation (`reconcile_request`), and bounded resource registries (`backend/lifecycle.py`, `backend/session.py`, `backend/voice.py`).
- **5-Role RBAC, Multi-Clinic Isolation & Security (`backend/rbac.py`, `backend/security.py`):**
  - Enforced HMAC-SHA256 tokens (`Bearer`, `x-caller-token`, or `HttpOnly; SameSite=Lax` cookie `aster_session` with conditional `Secure` flag & double-submit `X-CSRF-Token` CSRF protection) with `clinic_id` isolation (`clinic-default`, `clinic-north`).
  - Role matrix covering `patient`, `receptionist` (legacy `desk`), `doctor` (read-only assigned view), `clinic_admin`, and `platform_admin`.
  - Server-side PostgreSQL-shared `jti` token revocation (`revoked_tokens`), atomic PostgreSQL-shared rate limiting (`rate_limits`, `429 Retry-After`), redacted `audit_logs`, and demo onboarding disabled by default when `ASTER_ENV=production`.
- **Containerization & Observability (`Dockerfile`, `deploy/nginx.conf`, `docker-compose.yml`):** Non-root UID `10001` multi-stage build, `nginx` sticky WebRTC routing + `2s` `proxy_connect_timeout` failover + unbuffered SSE streaming, `/api/health`, fail-closed `/api/ready` (`1.5s` bound), `/api/metrics/prometheus`, `/api/rtc-config`, and structured JSON logs with PII/secret scrubbing.

## Quick Start

### 1. Local Standalone Mode (SQLite)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r backend/requirements.lock -r tests/requirements-qa.txt
npm --prefix frontend ci
npm --prefix frontend run build
.\.venv\Scripts\python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Open `http://127.0.0.1:8000` (local demo mode allows open exploration as well as role onboarding via **Sign in**). For hardened auth testing, set `ASTER_AUTH_MODE=enforced` and `ASTER_CALLER_SECRET`.

### 2. Multi-Replica Container Stack (Nginx + 2x Aster + PostgreSQL 16)

```bash
docker compose up -d --build
# Open http://127.0.0.1:8080
```

## Verification & Reproducible Checks

```powershell
# Lint & credential scan
.\.venv\Scripts\python -m ruff check backend tests
.\.venv\Scripts\python -m tests.scan_credentials

# Backend test suite against real PostgreSQL 16 (and standalone SQLite when unset)
$env:ASTER_PG_TEST_URL = "postgres://aster:aster_local_dev_pw@127.0.0.1:15437/aster"
.\.venv\Scripts\python -m pytest -v -o faulthandler_timeout=90 tests

# Targeted critical mutation suite (24 operators in isolated temp copies)
.\.venv\Scripts\python -m tests.mutations

# Frontend unit & cross-browser Playwright E2E
npm --prefix frontend run test:unit
npm --prefix frontend test
$env:ASTER_BROWSER="chromium"; npm --prefix frontend test
```

- **AI Evaluation Governance:** Deterministic offline suites cover `v1` (`192` dev + `192` heldout) and frozen `v2_blind` (`269/276` passing; `8/8` critical safety/reconciliation metrics `23/23`; all 7 non-critical gaps documented transparently). Authorized live text/tool evaluation against `gemini-3.5-flash-lite` (Google Free Tier `500 RPD`, `$0.00` actual spend) is **`IN_PROGRESS`**: `smoke-v2` passed **10/10**, first-run V2 completed **120** scenarios with **109/120 (90.83%)** raw model correctness (`113/120 / 94.17%` after separating `4` harness `"invalid"`-phone defects), **46/47 (97.87%)** tool selection, **48/48 (100%)** executed safety challenges blocked, **0** critical violations, and **0** hallucinated confirmations; on the independent 12-scenario `v3_probe`, `PROMPT_V3` scored **11/12 (91.67%)** vs. `PROMPT_V2` **6/12 (50.0%)**; remaining `dev`, `3x` reliability, `heldout`, and `blind` stages are actively running across Free Tier windows. Post-eval confirmation hardening (`_matches_confirmation_question`) and full regression suites (`163/163` PostgreSQL backend with `87%` coverage, `144` passed / `19` PG-skipped SQLite, `24/24` mutations, `10/10` Chromium + `10/10` Edge Playwright, `2/2` unit) pass; text-only Gemini eval does **not** prove acoustic WebRTC/ElevenLabs voice accuracy.
- **Verified Benchmarks & Failover (A6.1 Live Compose Stack):** `5,487` k6 HTTP requests (`152.23 req/s`, `0.00%` fail, `p95=313.76 ms`), `40/40` simulated PG16 voice sessions (`34.58 sessions/s`, `p95=393.06 ms`, `p99=463.87 ms` — excludes vendor audio/LLM latency), PG16 outage -> `/api/ready` `503` (`1509.06 ms`) -> `200` (`32.51 ms`), and replica stop/start failover with Nginx `2s` connect timeout.
- **Live Provider Requirements & Known Limitations:** Real voice calls require `ELEVENLABS_API_KEY` (Scribe Realtime STT + Flash TTS), `GEMINI_API_KEY` (Gemini Flash function calling), a microphone, and TURN/STUN config outside localhost (`webrtc-ice-deployment.md`). Active WebRTC peers live in single-replica memory and require Nginx sticky routing. Container OS base CVE scanning (`trivy`/`docker scout`) requires Docker Hub login or CI Trivy runner.
- **Complete Verification Register:** See [Aster_Complete_Test_Case_Register.xlsx](Aster_Complete_Test_Case_Register.xlsx) (generated directly from executed test artifacts by `scripts/generate_test_register.py`).

## Documentation Index

- [A6.2 Authorized Live Gemini Evaluation & Failure Investigation](docs/qa/a6.2-live-gemini-eval-report.md)
- [A6.1 Final Independent Release Audit & Comparative Benchmarks](docs/qa/a6.1-release-audit.md)
- [System Architecture, DB ER, Sequence Diagrams, API Reference & Runbook](docs/architecture/production-system-guide.md)
- [RBAC, Threat Model & Security Controls](docs/security/rbac-and-security.md)
- [WebRTC ICE / STUN / TURN Deployment Guide](docs/architecture/webrtc-ice-deployment.md)
- [A4 Reliability & k6 Benchmarks](docs/qa/a4-reliability-and-benchmarks.md)
- [A3.1 Blind Evaluation Audit & Failure Investigation](docs/qa/a3.1-audit-and-failure-investigation.md)
- [Testing & Baseline Evidence Archive](docs/testing.md)
