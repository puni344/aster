# Aster · Resilient Voice & Clinic Appointment System

Aster is a synthetic clinic appointment scheduling and real-time WebRTC voice reception system engineered for PostgreSQL 16 concurrency correctness, role-based access control, fail-closed voice session safety, and reproducible multi-replica deployment.

> **Disclaimer:** Aster operates exclusively on fictional doctor rosters and synthetic patient data. It makes no claim of HIPAA compliance, SOC 2 certification, or clinical readiness.

## Architecture & Engineering Highlights

- **Transactional Scheduling & Dual Persistence:** Supports standalone SQLite (`ASTER_BACKEND=sqlite`) and PostgreSQL 16 (`ASTER_BACKEND=postgres`) with partial unique slot indexing (`held_slot`), atomic reschedule (`FOR UPDATE` row locking + idempotent request receipts), advisory-serialized commit-ordered SSE revisions (`events_assign_watermark()`), and an independent raw-table correctness oracle (`backend/oracle.py`).
- **Real-Time Voice & Turn Safety:** Pipecat WebRTC pipeline (`ElevenLabs` STT/TTS + `Google Gemini` function calling) with explicit `CallState` lifecycle generations, barge-in `InterruptionFrame` direction filtering, originating inference turn binding, ambiguous timeout reconciliation (`reconcile_request`), and bounded resource registries (`backend/lifecycle.py`, `backend/session.py`, `backend/voice.py`).
- **5-Role RBAC, Multi-Clinic Isolation & Security (`backend/rbac.py`, `backend/security.py`):**
  - Enforced HMAC-SHA256 tokens (`Bearer`, `x-caller-token`, or `HttpOnly` `aster_session` cookie) with `clinic_id` isolation (`clinic-default`, `clinic-north`).
  - Role matrix covering `patient`, `receptionist` (legacy `desk`), `doctor` (read-only assigned view), `clinic_admin`, and `platform_admin`.
  - Server-side `jti` token revocation (`revoked_tokens`), redacted `audit_logs`, and sliding-window HTTP rate limiting (`429 Retry-After`).
- **Containerization & Observability (`Dockerfile`, `deploy/nginx.conf`, `docker-compose.yml`):** Non-root UID `10001` multi-stage build, `nginx` sticky WebRTC routing + unbuffered SSE streaming, `/api/health`, fail-closed `/api/ready` (`1.5s` bound), `/api/metrics/prometheus`, `/api/rtc-config`, and structured JSON logs with PII/secret scrubbing.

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

- **AI Evaluation Governance:** Deterministic offline suites cover `v1` (`192` dev + `192` heldout) and frozen `v2_blind` (`276` scenarios across `12` separated metric groups). Offline clause checks are explicitly labeled separate from `Mode 3` live Gemini evaluation (`NOT_RUN` unless opted in with explicit quota approval).
- **Complete Verification Register:** See [Aster_Complete_Test_Case_Register.xlsx](Aster_Complete_Test_Case_Register.xlsx) (generated directly from executed test artifacts by `scripts/generate_test_register.py`).

## Documentation Index

- [System Architecture, DB ER, Sequence Diagrams, API Reference & Runbook](docs/architecture/production-system-guide.md)
- [RBAC, Threat Model & Security Controls](docs/security/rbac-and-security.md)
- [WebRTC ICE / STUN / TURN Deployment Guide](docs/architecture/webrtc-ice-deployment.md)
- [A4 Reliability & k6 Benchmarks](docs/qa/a4-reliability-and-benchmarks.md)
- [A3.1 Blind Evaluation Audit & Failure Investigation](docs/qa/a3.1-audit-and-failure-investigation.md)
- [Testing & Baseline Evidence Archive](docs/testing.md)
