# Aster Authentication, RBAC & Application Security Architecture

## 1. Threat Model & Identity Trust Boundaries

Aster separates **conversational spoken identity confirmation** from **cryptographic caller authentication**:

- **Spoken identity confirmation** (saying a 10-digit Indian phone number and repeating `"yes"` back to the assistant) protects against misheard digits during casual demo calls (`ASTER_AUTH_MODE=phone_confirmation_only`). It is **never** a security boundary.
- **Enforced caller authentication** (`ASTER_AUTH_MODE=enforced`) requires a server-signed HMAC-SHA256 token (`Authorization: Bearer <token>`, `x-caller-token`, or `HttpOnly; SameSite=Lax` cookie `aster_session`) carrying `sub`, `phones`, `role`, `clinic`, optional `doc`, `jti`, and `exp`.
- Every authenticated token is verified on entry in `backend/main.py:_resolve_caller_principal` using constant-time HMAC validation (`hmac.compare_digest`), expiry verification (`exp < now`), and durable server-side revocation check (`revoked_tokens.jti`).

## 2. Role-Permission Matrix

| Role (`normalize_role`) | Clinic Scope | Availability | Own / Clinic Booking Ops | Doctor Schedule | Audit Log | Token Revocation | Voice Call (`/api/offer`) |
|---|---|---|---|---|---|---|---|
| `patient` | Assigned `clinic_id` | Read | Own `owner_principal` + authorized `phones` only | No | `403` | `403` | Yes |
| `receptionist` (alias `desk`) | Assigned `clinic_id` | Read | Clinic-wide book / reschedule / cancel | Read clinic | `403` | `403` | Yes |
| `doctor` | Assigned `clinic_id` & `doctor_id` | Read | `403 FORBIDDEN_ROLE` (read-only) | Own assigned visits | `403` | `403` | `403 FORBIDDEN_ROLE` |
| `clinic_admin` | Assigned `clinic_id` | Read | Clinic-wide book / reschedule / cancel | Full clinic | Scoped to `clinic_id` | Own clinic `jti` only | Yes |
| `platform_admin` | All clinics (`*`) | Read all | Cross-clinic ops | All clinics | Global (`*`) | Any clinic `jti` | Yes |

## 3. Data & Operational Security Controls

1. **Multi-Clinic Isolation (`clinic_id`):**
   - Clinics (`clinic-default`, `clinic-north`) are isolated on `slots`, `appointments`, `events`, and `audit_logs`.
   - Idempotency keys in `Clinic._scope_request_key` incorporate `(clinic_id, owner_principal, request)` lengths so identical client `request_id` values cannot collide across principals or clinics.
2. **Server-Side Token Revocation (`revoked_tokens`):**
   - `POST /api/auth/logout` revokes the active `jti` and clears the `aster_session` cookie.
   - `POST /api/auth/revoke` lets `clinic_admin` revoke tokens inside their clinic and `platform_admin` revoke across clinics, immediately invalidating future Bearer or cookie replays.
3. **Sliding-Window Rate Limiting (`backend/security.py:SlidingWindowRateLimiter`):**
   - Bounded per-actor/IP buckets protect `/api/auth/login` (`ASTER_RATE_LIMIT_AUTH`), `/api/appointments*` (`ASTER_RATE_LIMIT_MUTATE`), and `/api/offer` (`ASTER_RATE_LIMIT_OFFER`), returning HTTP `429` with `Retry-After`.
4. **Input Validation & PII/Secret Redaction:**
   - Pydantic constraints strictly validate E.164 Indian synthetic phone patterns (`^\+91[6-9]\d{9}$`), SDP sizes (`<= 128 KB`), bounded request IDs, and ICE candidate geometry.
   - Dashboard rows and audit logs always mask phones (`•••• 3210`) and scrub bearer tokens / provider API keys (`sk_...`, `AIza...`, `AQ....`) via `redact_sensitive_text` and `redact_audit_detail`.
5. **Security Disclaimers:**
   - Aster is a synthetic-data portfolio and verification system. It makes **no claim of HIPAA compliance, SOC 2 certification, or production clinical readiness**. Synthetic demo accounts exist strictly for local evaluation and automated E2E testing (`ASTER_DISABLE_DEMO_LOGIN=1` disables demo login in hardened deployments).
