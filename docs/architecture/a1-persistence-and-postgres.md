# Aster Phase A1 — Transactional Correctness, Persistence Abstraction & PostgreSQL 16 Adapter

**Status:** Implemented on `upgrade/production-readiness`  
**Scope:** Persistence interface, PostgreSQL 16 adapter, versioned migrations, authorization principal boundary, non-blocking storage dispatch, persisted-state oracle, and persistence micro-benchmarks. Phases A2–A6 (voice lifecycle recovery, AI eval harness, WebRTC/audio streaming scaling, full HTTP/SSE/turnkey security hardening, CI/Docker/release) are explicitly out of scope for A1.

---

## 1. Driver & Dependency Selection

PostgreSQL 16 support uses **`psycopg==3.3.10`**, **`psycopg-binary==3.3.10`**, and **`psycopg-pool==3.3.4`** pinned in `backend/requirements.lock`.

- **Rationale over `psycopg2` / `asyncpg`:** `psycopg` v3 provides prebuilt Python 3.12 wheels on Windows and Linux (`psycopg-binary`), built-in `psycopg_pool.ConnectionPool` health/timeout management, native `TIMESTAMPTZ` and `JSONB` adaptation, explicit nested savepoint/transaction blocks (`conn.transaction()`), and clean future parity with `AsyncConnectionPool` if Aster moves deeper into async storage in A4 without changing SQL queries or error mapping.
- **No ORM:** Keeping explicit parameterized SQL preserves transparent transaction boundaries, predictable row-level lock ordering, and direct alignment with SQLite constraints (`held_slot` partial unique index).

---

## 2. Persistence Abstraction & Backend Factory

`backend/store.py` defines `ClinicBackend` (Python `Protocol`) separating persistence operations (`init`, `close`, `health_check`, `ensure_day_slots`, `fetch_snapshot_rows`, `changes`, `receipt`, `owned`, `mutate`) from domain validation and conversation state (`backend/clinic.py`, `backend/session.py`).

- **Reference SQLite Adapter (`backend/sqlite_backend.py`):** Preserves WAL mode, `PRAGMA busy_timeout=5000`, `PRAGMA foreign_keys=ON`, and direct `.connect()` / `.transaction()` hooks used by SQLite crash-boundary and lock-contention regression tests. Adds an idempotent `ALTER TABLE appointments ADD COLUMN owner_principal TEXT` migration on `init()`.
- **PostgreSQL 16 Adapter (`backend/postgres_backend.py`):** Implements `PostgresClinicBackend` backed by `ConnectionPool`, setting `connect_timeout` and `-c statement_timeout=<ms>` per connection, mapping `PoolTimeout`, `psycopg.OperationalError`, and transient SQLSTATEs (`57014`, `57P01`, `57P02`, `57P03`, `08000`, `08001`, `08003`, `08006`) into `StorageUnavailableError`.
- **Fail-Closed Factory (`backend/factory.py`):** `create_clinic_from_env()` inspects `ASTER_BACKEND` (`sqlite` default, `postgres` explicit). When `ASTER_BACKEND=postgres`, missing `DATABASE_URL`/`ASTER_DATABASE_URL`, unreachable DB, or pending migrations (`ASTER_PG_AUTO_MIGRATE=0`) fail loudly with `StorageUnavailableError` rather than silently falling back to an ephemeral SQLite file.

---

## 3. Versioned Schema & Migration Safety

Versioned SQL files reside in `backend/migrations/`:

1. `001_init.sql`: Creates `doctors`, `slots` (FK `doctors`), `appointments` (`reference PK`, `slot_id FK`, `phone`, `owner_principal`, `status` check, `created`/`cancelled TIMESTAMPTZ`), partial unique index `held_slot ON appointments(slot_id) WHERE status = 'Confirmed'`, `events` (`BIGSERIAL PK`, FK `appointments`), `events_reference` index, and `requests` (`id PK`, `result JSONB`, `created TIMESTAMPTZ`).
2. `002_auth_and_indexes.sql`: Adds `idx_slots_doctor_start`, `idx_appointments_phone_status`, and partial index `idx_appointments_owner`.

`run_pg_migrations()` acquires PostgreSQL session advisory lock `pg_advisory_lock(739104218)`, sets a bounded 30s `statement_timeout`, maintains `schema_migrations(version, name, checksum, applied_at)`, verifies SHA-256 checksums of previously applied scripts (raising `RuntimeError` on drift), and runs each unapplied migration in an explicit top-level `conn.transaction()`.

### Defect Fixed During Real PostgreSQL Verification

With `psycopg` default `autocommit=False`, issuing `SELECT ... FROM schema_migrations` before `with conn.transaction():` opened an implicit outer transaction (`INTRANS`), turning `with conn.transaction():` into a `SAVEPOINT` that was later rolled back by `finally: conn.rollback()`. The same pattern existed in `init(auto_migrate=False)` and `ensure_day_slots()`. Explicit `conn.commit()` after read-only pre-checks and top-level `with conn.transaction():` blocks resolved all three paths, verified against concurrent `Barrier(3)` cold starts on `postgres:16.16-alpine`.

---

## 4. Concurrency, Lock Ordering & Correctness Guarantees

Inside `PostgresClinicBackend.mutate()`:

1. **Per-Request Idempotency Serialization:** `SELECT pg_advisory_xact_lock(hashtext(request))` prevents racing duplicate submissions with the same request key from both missing `requests` and inserting duplicate appointments before committing `requests`.
2. **Idempotency Signature Fix (`D-A1-04`):** `Clinic.mutate()` SHA-256 request signatures now include `additional`, so reusing a request ID across `additional=False` and `additional=True` deterministically returns `REQUEST_CONFLICT`.
3. **Canonical Lock Ordering (`slots` before `appointments`):** For `book` and `move`, lock IDs `sorted({target, source})` are locked with `SELECT ... FROM slots WHERE id = ANY(%s) ORDER BY id ASC FOR UPDATE`, eliminating AB-BA swap deadlocks on bi-directional reschedules, followed by row locks on `appointments FOR UPDATE`.
4. **Partial Unique Index + Savepoint Catch:** `INSERT` / `UPDATE` on `appointments` uses a nested savepoint around `psycopg.errors.UniqueViolation` on `held_slot`, translating race losses cleanly to `SLOT_UNAVAILABLE` without poisoning the request or emitting phantom `events`.
5. **Independent Persisted-State Oracle (`backend/oracle.py`):** `verify_sqlite_persisted_state()` and `verify_postgres_persisted_state()` independently audit double-booked slots, foreign keys, `Confirmed`/`Cancelled` timestamp invariants, `Confirmed` / `Cancelled` / `Rescheduled` event-count invariants, orphan events, and corrupt request payloads.

---

## 5. Authorization Boundary vs Conversational Readback

Aster explicitly separates **conversational confirmation** (reducing accidental voice transcription mistakes) from **authenticated authorization** (controlling which patient records a caller may read or mutate):

- **`CallerPrincipal` (`backend/store.py`):** Immutable `(subject, authorized_phones)` principal parsed from short-lived HMAC-SHA256 bearer tokens (`sign_caller_token` / `verify_caller_token`) supplied to `POST /api/offer`.
- **`ASTER_AUTH_MODE`:**
  - `phone_confirmation_only` (backward-compatible local/demo default): Preserves single-caller voice-confirmation flows while still scoping records by `(phone, owner_principal IS NOT DISTINCT FROM NULL)`.
  - `enforced`: Every mutation and patient lookup (`book`, `move`, `cancel`, `owned`, `receipt`) requires a valid `CallerPrincipal` whose `authorized_phones` includes the target phone number (`AUTH_REQUIRED` / `FORBIDDEN` otherwise). Spoken phone numbers and yes/no readback alone cannot access or mutate another caller's appointment.
- **Compliance Disclaimer:** Aster operates strictly on synthetic fixtures and is **not** a HIPAA-certified or healthcare regulatory-compliant system.

---

## 6. Async Event Loop Boundary

`POST /api/offer`, `GET /api/dashboard`, `GET /api/ready`, and Pipecat tool execution share the FastAPI asyncio event loop:

- `backend/main.py` wraps `clinic.snapshot(...)` on `/api/dashboard` and `/api/ready` checks in `asyncio.to_thread(...)`.
- `backend/voice.py` runs `state.invoke(...)` inside `asyncio.to_thread(...)` so slow PostgreSQL transactions or temporary database outages do not block WebRTC signaling/audio coroutines, translating `(sqlite3.Error, StorageUnavailableError)` directly into `{"error": "CLINIC_UNAVAILABLE"}`.

---

## 7. Persistence Micro-Benchmark Summary (`docs/qa/a1-performance.json`)

**Important caveat:** These measurements isolate direct persistence/transaction `Clinic.mutate("book", ...)` throughput and latency on SQLite `3.49.1` vs containerized `postgres:16.16-alpine` over local TCP (`Windows 11`, Python `3.12.10`, 3 trials per workload, 1,080 pre-seeded slots, post-run `oracle_ok: true` and `unexpected_errors: 0`). They do **not** measure end-to-end WebRTC audio, STT, LLM, or TTS turn latency.

| Workload | Backend | Median Throughput | Median p50 | Median p95 | Median p99 |
|---|---:|---:|---:|---:|---:|
| Sequential 1 worker (120 ops) | SQLite WAL | 134.20 ops/s | 6.339 ms | 8.725 ms | 9.501 ms |
| Sequential 1 worker (120 ops) | PostgreSQL 16 | 92.05 ops/s | 10.199 ms | 14.583 ms | 17.095 ms |
| Concurrent 8 workers (160 ops) | SQLite WAL | 140.44 ops/s | 23.146 ms | 124.208 ms | 666.203 ms |
| Concurrent 8 workers (160 ops) | PostgreSQL 16 | 231.36 ops/s | 32.321 ms | 46.208 ms | 70.670 ms |

Under single-worker sequential traffic, embedded SQLite has lower per-call overhead than loopback PostgreSQL TCP roundtrips. Under 8 concurrent writers, PostgreSQL delivers ~65% higher throughput and ~9.4x lower p99 tail latency because row-level locking avoids SQLite's database-wide write serializer.
