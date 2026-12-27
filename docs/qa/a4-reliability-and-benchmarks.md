# Phase A4 — Containerization, Reliability & Benchmark Evidence

## 1. Multi-Replica Container Architecture Verified Live

- **Dockerfile:** Multi-stage build (`node:24-alpine` -> `python:3.12-slim-bookworm` -> minimal runtime), stripping Windows-only `win32-setctime==1.2.1` from `backend/requirements.lock`, running as non-root UID `10001` (`aster`).
- **Compose Stack:** `postgres:16.16-alpine` (`512M` cap, `1.0` CPU) + two backend replicas (`aster-1`, `aster-2`, `768M` cap each, `ASTER_PG_POOL_MAX=8`) + `nginx:1.27-alpine` (`128M` cap, port `127.0.0.1:18080`).
- **Observed Footprint (`docker stats --no-stream`):**
  - `aster-aster-1-1`: `154.6 MiB / 768 MiB` (`0.30%` CPU)
  - `aster-aster-2-1`: `142.0 MiB / 768 MiB` (`0.30%` CPU)
  - `aster-nginx-1`: `11.7 MiB / 128 MiB` (`0.00%` CPU)
  - `aster-postgres-1`: `43.23 MiB / 512 MiB` (`0.03%` CPU)

## 2. Reliability, Failover, Routing & Backup Evidence (`docs/qa/a4-stack-probe.json`)

| Verification | Result | Notes |
| --- | --- | --- |
| Non-root container user | UID `10001` | Verified inside `aster-1` |
| Multi-replica Nginx balancing | `["aster-1", "aster-2"]` | Verified via `X-Aster-Replica` header |
| WebRTC sticky routing (`POST` -> `PATCH /api/offer`) | Owner `200 OK`, Non-owner `404` | Fail-closed when routed to non-owning replica via `X-Aster-Target` |
| Cross-replica SSE `Last-Event-ID` replay | Event `1` on both `aster-1` & `aster-2` | Commit-ordered PG sequence (`004_commit_ordered_events.sql`) |
| DB unavailability failover (`docker compose pause postgres`) | `/api/ready -> 503` in `1511.31 ms` | Detected bounded readiness failure without Nginx `503` retry cascade |
| DB recovery (`docker compose unpause postgres`) | `/api/ready -> 200` in `34.41 ms` | Automatic `psycopg_pool` recovery |
| `pg_dump` -> `psql` restore + Independent Oracle | `restore_oracle_ok = true` (`15` confirmed) | Verified in isolated temporary database `aster_restore_verify` |

## 3. Separated Benchmark Results

> **Measurement Boundary Disclosure:** HTTP API benchmarks measure FastAPI + Nginx + PostgreSQL 16 HTTP routes; simulated voice benchmarks measure `Conversation` + `Clinic` + PostgreSQL 16 transactional turns; **live ElevenLabs/Gemini media processing latency is NOT benchmarked offline**.

### A. HTTP API Load & Spike (`k6` — `tests/perf/a4_load.js`, `docs/qa/a4-k6-summary.json`)
- **Schedule:** `12` VUs steady `15s` + spike ramping to `24` VUs `20s` against Nginx (`127.0.0.1:18080`).
- **Throughput & Reliability:** `7,068` HTTP requests (`195.92 req/s`), `0.00%` HTTP failures, `11,780 / 11,780` checks passed.
- **Latency:** `avg = 60.79 ms`, `min = 1.60 ms`, `p50 (med) = 18.57 ms`, `p90 = 169.66 ms`, `p95 = 246.81 ms`, `max = 948.28 ms`.

### B. Simulated Voice Sessions on Containerized PostgreSQL 16 (`scripts/verify_a4_docker.py`)
- **Workload:** `40` multi-turn voice sessions (`8` concurrent workers) performing confirmation, lookup, `CONFIRM_SLOT`, and transactional booking.
- **Throughput & Latency:** `40 / 40` cleanly handled (`40.36 sessions/sec`), `p50 = 186.56 ms`, `p95 = 445.51 ms`, `p99 = 490.61 ms`.
