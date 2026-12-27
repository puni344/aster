# Aster System Architecture, Data Model & Operations Guide

## 1. High-Level System Architecture

```mermaid
flowchart LR
    Caller["Browser User / Voice Caller"] --> Nginx["Nginx Reverse Proxy (:8080)"]
    Nginx -->|"/api/offer (X-Aster-Session hash)"| A1["Aster Replica 1 (:8000)"]
    Nginx -->|"/api/offer (X-Aster-Session hash)"| A2["Aster Replica 2 (:8000)"]
    Nginx -->|"REST / SSE / Dashboard"| A1
    Nginx -->|"REST / SSE / Dashboard"| A2
    A1 -->|"psycopg_pool + Advisory/Row Locks"| PG["PostgreSQL 16 (Primary Store)"]
    A2 -->|"psycopg_pool + Advisory/Row Locks"| PG
    A1 -->|"Pipecat WebRTC Pipeline"| Voice["STT + SpokenIdentity + Gemini LLM + TTS"]
```

- **Local Development / Test Mode** continues to support standalone SQLite (`ASTER_BACKEND=sqlite`) without Docker.
- **Multi-Replica Mode** uses PostgreSQL 16 (`ASTER_BACKEND=postgres`) for atomic booking/rescheduling/cancellation, commit-ordered SSE revisions (`events` trigger `events_assign_watermark()`), server-side token revocation (`revoked_tokens`), and redacted audit logging (`audit_logs`).
- WebRTC `SmallWebRTCRequestHandler` sessions are process-local (`SessionRegistry`), requiring sticky routing per `X-Aster-Session` / `pc_id` at the reverse proxy (`deploy/nginx.conf`).

## 2. Database Entity-Relationship Model

```mermaid
erDiagram
    CLINICS ||--o{ SLOTS : scopes
    CLINICS ||--o{ APPOINTMENTS : scopes
    CLINICS ||--o{ AUDIT_LOGS : logs
    DOCTORS ||--o{ SLOTS : schedules
    SLOTS ||--o{ APPOINTMENTS : holds
    APPOINTMENTS ||--o{ EVENTS : emits

    CLINICS {
        text id PK
        text name
        text timezone
    }
    DOCTORS {
        text id PK
        text name
        text specialty
        integer duration
    }
    SLOTS {
        text id PK
        text clinic_id FK
        text doctor FK
        timestamptz start
    }
    APPOINTMENTS {
        text reference PK
        text clinic_id FK
        text slot_id FK
        text phone
        text owner_principal
        text status
        timestamptz created
        timestamptz cancelled
    }
    EVENTS {
        bigint id PK
        text clinic_id
        text reference FK
        text status
        timestamptz created
    }
    REQUESTS {
        text id PK
        jsonb result
        timestamptz created
    }
    REVOKED_TOKENS {
        text jti PK
        text subject
        text clinic_id
        timestamptz revoked_at
        bigint expires_at
    }
    AUDIT_LOGS {
        bigint id PK
        timestamptz created
        text clinic_id FK
        text actor_subject
        text actor_role
        text action
        text resource_ref
        text outcome
        text detail
    }
```

Key relational invariant: `CREATE UNIQUE INDEX held_slot ON appointments(slot_id) WHERE status = 'Confirmed'` prevents double booking even under concurrent requests across multiple replicas.

## 3. Voice Pipeline & Originating Turn Sequence

```mermaid
sequenceDiagram
    participant U as Browser / Caller
    participant N as Nginx Proxy
    participant V as FastAPI + Pipecat Worker
    participant C as Conversation State
    participant DB as PostgreSQL 16 / SQLite

    U->>N: POST /api/offer (SDP + Auth Cookie/Bearer)
    N->>V: Route to pinned replica
    V->>C: Bind session_generation & CallState.ACTIVE
    U->>V: WebRTC PCM audio -> ElevenLabs STT -> SpokenIdentity
    V->>C: user(transcript) + increment turn_id
    Note over V,C: Inference captures (turn_id, session_generation)
    V->>C: Tool invoke(expected_turn_id, expected_session_generation)
    alt Caller barged in or reconnected
        C-->>V: STALE_TURN (mutation aborted)
    else Confirmation valid & authorized
        C->>DB: Clinic.mutate(action, slot, phone, scoped_request_id)
        DB-->>C: Commit row + event revision + request ledger
        C-->>V: OUTCOME_DEFINITIVE_SUCCESS + receipt
        V-->>U: RTVI tool-end + SSE dashboard push
    end
```

## 4. State Machines

### Voice Call Lifecycle (`backend/lifecycle.py`)

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> SIGNALING : validate_offer
    SIGNALING --> ACTIVE : pc connected
    ACTIVE --> RECONNECTING : ICE restart
    RECONNECTING --> ACTIVE : generation++ rebind
    SIGNALING --> CLOSING : hangup / timeout
    ACTIVE --> CLOSING : hangup / idle timeout
    RECONNECTING --> CLOSING : grace expired
    CLOSING --> CLOSED : cleanup complete
    SIGNALING --> FAILED : fatal media/setup error
    ACTIVE --> FAILED : fatal worker error
    CLOSED --> [*]
    FAILED --> [*]
```

### Appointment Lifecycle (`backend/clinic.py`)

```mermaid
stateDiagram-v2
    [*] --> Confirmed : book_appointment / POST appointments
    Confirmed --> Confirmed : reschedule_appointment (Confirmed + Rescheduled event)
    Confirmed --> Cancelled : cancel_appointment / POST cancel (Cancelled timestamp + event)
    Cancelled --> [*] : Terminal (slot freed by partial unique index)
```

## 5. API Reference Summary

| Endpoint | Method | Auth / RBAC Policy | Purpose |
|---|---|---|---|
| `/api/health` | `GET` | Public | Process liveness (`live` or `draining`) & instance ID |
| `/api/ready` | `GET` | Public | DB readiness probe (`200` / `503` bounded at 1.5s) |
| `/api/metrics` | `GET` | Caller token when enforced | JSON voice call, turn, & HTTP metrics |
| `/api/metrics/prometheus` | `GET` | Caller token when enforced | Prometheus v0.0.4 metrics scrape |
| `/api/rtc-config` | `GET` | Caller token when enforced | Configured STUN/TURN ICE server list |
| `/api/rbac/matrix` | `GET` | Public metadata | 5-role permission & clinic-isolation specification |
| `/api/clinics` | `GET` | Scoped to principal clinic (`*` for platform admin) | List accessible clinic sites |
| `/api/auth/login` | `POST` | Rate-limited synthetic/demo auth | Issue HMAC token & `HttpOnly` `aster_session` cookie |
| `/api/auth/logout` | `POST` | Active session/token | Revoke `jti` server-side & delete session cookie |
| `/api/auth/me` | `GET` | Caller token when enforced | Current authenticated subject, role, permissions & clinic |
| `/api/auth/revoke` | `POST` | `clinic_admin` (own clinic) / `platform_admin` (any) | Persist revoked `jti` in `revoked_tokens` |
| `/api/dashboard` | `GET` | Role & clinic scoped when authenticated | Roster, slots, visits, revision, missing env check |
| `/api/doctors` | `GET` | `availability:read` + clinic scope | Doctor list & slot statuses for clinic/day |
| `/api/appointments` | `GET` | Role scoped (`patient` own, `doctor` assigned, staff clinic) | List clinic-filtered appointments |
| `/api/appointments` | `POST` | Rate-limited, `patient` own / clinic staff (`doctor` `403`) | Idempotent booking |
| `/api/appointments/{ref}/reschedule` | `POST` | Rate-limited, `patient` own / clinic staff | Atomic reschedule preserving original on conflict |
| `/api/appointments/{ref}/cancel` | `POST` | Rate-limited, `patient` own / clinic staff | Idempotent cancellation liberating future slot |
| `/api/audit` | `GET` | `clinic_admin` (own clinic) / `platform_admin` (all) | Redacted security & booking audit feed |
| `/api/events` | `GET` | Role & clinic scoped | SSE event stream supporting `Last-Event-ID` |
| `/api/offer` | `POST` / `PATCH` | `voice:session` (`doctor` `403`), rate-limited, sticky owner | WebRTC SDP offer & trickle ICE negotiation |

## 6. Operational Runbook: Incident Recovery & Rollback

1. **Database Unavailability / Pool Exhaustion:**
   - `/api/ready` fails closed with HTTP `503` within 1.5s while `/api/health` remains `200`. Nginx stops forwarding or returns `503` directly (no upstream retry storm).
   - Once PostgreSQL recovers, `psycopg_pool` reconnects cleanly and `/api/ready` flips back to `200`.
2. **PostgreSQL Backup & Verified Restore:**
   - Backup: `pg_dump -U aster -d aster --clean --if-exists > aster-backup.sql`
   - Restore: `psql -U aster -d aster -v ON_ERROR_STOP=1 < aster-backup.sql`
   - Integrity check: run `python -c "from backend.oracle import verify_postgres_persisted_state; print(verify_postgres_persisted_state(os.environ['DATABASE_URL']))"` and confirm `ok == True`.
3. **Code / Schema Rollback:**
   - Stop new container tasks, restore previous release image (`git checkout a4-checkpoint` / `a5-checkpoint` tag), and restore pre-migration PostgreSQL backup if rolling back schema migration `005`.
   - Emergency demo-login disable without code rollback: set `ASTER_DISABLE_DEMO_LOGIN=1` and `ASTER_AUTH_MODE=enforced`.

## 7. Known Limitations & Disclaimers

- **Synthetic Data Only:** No HIPAA, SOC 2, or clinical certification is claimed or implied. All patient numbers and practitioner names are fictional test fixtures.
- **Voice WebRTC Session Pinning:** `SmallWebRTCTransport` holds live peer state in process memory; horizontal scaling requires Nginx sticky session hashing (`X-Aster-Session`) cleanly documented in [WebRTC ICE Deployment](webrtc-ice-deployment.md).
- **Paid AI Providers:** Unit/CI and offline evaluation suites mock Gemini and ElevenLabs transports (`Mode 1` & `Mode 2` + `v2_blind`). Live model invocation (`Mode 3`) remains strictly opt-in (`NOT_RUN` in offline verification).
