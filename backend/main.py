import asyncio
import hmac
import inspect
import json
import os
import secrets
import sys
import time
from contextlib import asynccontextmanager, suppress
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, Field

from .clinic import clinic_now
from .factory import create_clinic_from_env
from .lifecycle import CallState, SessionRegistry, VoiceTelemetry, VoiceTimeouts
from .observability import (
    HttpMetrics,
    correlation_middleware,
    instance_id,
    parse_ice_servers_from_env,
    structured_log,
)
from .rbac import (
    authorize_http_action,
    can_access_clinic,
    normalize_role,
    permissions_for_role,
    rbac_matrix_document,
)
from .security import (
    SYNTHETIC_ACCOUNTS,
    SlidingWindowRateLimiter,
    authenticate_synthetic_account,
    is_demo_login_enabled,
    redact_sensitive_text,
)
from .store import CallerPrincipal, verify_caller_token

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
logger.remove()
logger.add(sys.stderr, level="WARNING", diagnose=False, backtrace=False)

SESSION_COOKIE_NAME = "aster_session"
CSRF_COOKIE_NAME = "aster_csrf"


def _is_https_request(request: Request) -> bool:
    if os.getenv("ASTER_SECURE_COOKIES", "").strip().lower() in {"1", "true", "yes"}:
        return True
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _assert_cookie_csrf(request: Request) -> None:
    if request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    cookie_tok = request.cookies.get(CSRF_COOKIE_NAME, "").strip()
    header_tok = request.headers.get("x-csrf-token", "").strip()
    if not cookie_tok or not header_tok or not hmac.compare_digest(cookie_tok, header_tok):
        raise HTTPException(403, "CSRF validation failed for cookie-authenticated session")


def missing():
    return [
        key for key in ("ELEVENLABS_API_KEY", "GEMINI_API_KEY") if not os.getenv(key)
    ]


def _signing_secret(*, allow_ephemeral: bool = False) -> str:
    env_secret = (
        os.getenv("ASTER_CALLER_SECRET", "").strip()
        or os.getenv("ASTER_SESSION_SECRET", "").strip()
    )
    if env_secret:
        return env_secret
    if not allow_ephemeral:
        return ""
    ephemeral = getattr(app.state, "_ephemeral_secret", None)
    if not ephemeral:
        ephemeral = secrets.token_hex(32)
        app.state._ephemeral_secret = ephemeral
    return ephemeral


def _extract_raw_token(request: Request) -> tuple[str, bool]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip(), False
    header_tok = request.headers.get("x-caller-token", "").strip()
    if header_tok:
        return header_tok, False
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    return cookie_tok, bool(cookie_tok)


def _resolve_caller_principal(request: Request) -> CallerPrincipal | None:
    auth_mode = os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower()
    caller_secret = os.getenv("ASTER_CALLER_SECRET", "").strip()
    token, via_cookie = _extract_raw_token(request)
    if auth_mode != "enforced" and not caller_secret:
        if not token:
            return None
        if via_cookie:
            _assert_cookie_csrf(request)
        shared_or_ephemeral = _signing_secret(allow_ephemeral=False) or getattr(
            app.state, "_ephemeral_secret", None
        )
        if not shared_or_ephemeral:
            raise HTTPException(401, "Session verification key unavailable for supplied token")
        principal = verify_caller_token(token, shared_or_ephemeral)
        if principal is None:
            raise HTTPException(401, "Valid caller authorization token required")
    else:
        if not caller_secret:
            raise HTTPException(503, "Caller token verification key is not configured")
        principal = verify_caller_token(token, caller_secret)
        if principal is None:
            raise HTTPException(401, "Valid caller authorization token required")
        if via_cookie:
            _assert_cookie_csrf(request)
    clinic = getattr(app.state, "clinic", None)
    if clinic is not None and principal.jti and clinic.is_token_revoked(principal.jti):
        raise HTTPException(401, "Session token has been revoked")
    return principal


def _client_actor_key(request: Request, principal: CallerPrincipal | None = None) -> str:
    if principal is not None:
        return f"sub:{principal.subject}"
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    host = fwd or (request.client.host if request.client else "unknown")
    return f"ip:{host}"


def _enforce_rate_limit(
    request: Request,
    bucket: str,
    *,
    env_var: str,
    default_limit: int,
    principal: CallerPrincipal | None = None,
) -> None:
    raw_limit = os.getenv(env_var, "").strip()
    limit = int(raw_limit) if raw_limit.isdigit() else default_limit
    actor = _client_actor_key(request, principal)
    clinic = getattr(app.state, "clinic", None)
    outcome = (
        clinic.check_rate_limit(bucket, actor, limit=limit, window_seconds=60)
        if clinic is not None and hasattr(clinic, "check_rate_limit")
        else None
    )
    if outcome is None:
        limiter: SlidingWindowRateLimiter | None = getattr(app.state, "rate_limiter", None)
        if limiter is None:
            return
        allowed, retry_after = limiter.check(bucket, actor, limit=limit, window_seconds=60)
    else:
        allowed, retry_after = outcome
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded; retry shortly",
            headers={"Retry-After": str(retry_after)},
        )


def _domain_error_http(result: dict) -> HTTPException:
    code = str(result.get("error", "BAD_REQUEST"))
    status = 400
    if code in {"UNAUTHORIZED_CALLER", "TOKEN_EXPIRED"}:
        status = 401
    elif code in {"FORBIDDEN_ROLE", "FORBIDDEN_CLINIC_SCOPE"}:
        status = 403
    elif code in {"APPOINTMENT_NOT_FOUND"}:
        status = 404
    elif code in {"SLOT_UNAVAILABLE", "REQUEST_CONFLICT", "APPOINTMENT_CHANGED", "EXISTING_VISIT"}:
        status = 409
    elif code in {"INVALID_DATE", "INVALID_TIME", "DATE_OUT_OF_RANGE", "AMBIGUOUS_DOCTOR", "DOCTOR_NOT_FOUND"}:
        status = 422
    return HTTPException(status_code=status, detail=result)


@asynccontextmanager
async def lifespan(app):
    timeouts = VoiceTimeouts.from_env()
    app.state.timeouts = timeouts
    app.state.telemetry = VoiceTelemetry()
    app.state.http_metrics = HttpMetrics()
    app.state.shutting_down = False
    app.state.ice_servers = parse_ice_servers_from_env()
    app.state.registry = SessionRegistry(
        telemetry=app.state.telemetry,
        reconnect_grace_secs=timeouts.reconnect_grace_secs,
        max_db_concurrency=timeouts.max_db_concurrency,
    )
    app.state.clinic = create_clinic_from_env()
    app.state.rate_limiter = SlidingWindowRateLimiter()
    app.state._ephemeral_secret = None
    app.state.handler = None
    app.state.calls = set()
    app.state.pc_owners = {}
    structured_log("info", "startup.complete", backend=app.state.clinic.backend.backend_name)
    try:
        yield
    finally:
        app.state.shutting_down = True
        structured_log("info", "shutdown.draining")
        await app.state.registry.cleanup_all()
        if app.state.handler:
            with suppress(asyncio.TimeoutError, OSError, RuntimeError):
                await asyncio.wait_for(app.state.handler.close(), timeout=timeouts.cleanup_secs)
        tasks = list(app.state.calls)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        app.state.pc_owners.clear()
        app.state.clinic.close()
        structured_log("info", "shutdown.complete")


app = FastAPI(title="Aster Reception", lifespan=lifespan)


@app.middleware("http")
async def _attach_observability(request: Request, call_next):
    metrics = getattr(app.state, "http_metrics", None)
    if metrics is None:
        metrics = HttpMetrics()
        app.state.http_metrics = metrics
    return await correlation_middleware(request, call_next, metrics)


@app.get("/api/health")
async def health():
    return {
        "status": "draining" if getattr(app.state, "shutting_down", False) else "live",
        "instance": instance_id(),
    }


@app.get("/api/ready")
async def ready():
    if getattr(app.state, "shutting_down", False):
        return JSONResponse(
            {"ok": False, "reason": "shutting_down", "instance": instance_id()},
            status_code=503,
        )
    try:
        status = await asyncio.wait_for(
            asyncio.to_thread(app.state.clinic.health_check),
            timeout=1.5,
        )
    except Exception as exc:  # noqa: BLE001
        status = {"ok": False, "error": type(exc).__name__}
    return JSONResponse(
        {**status, "instance": instance_id()},
        status_code=200 if status.get("ok") else 503,
    )


@app.get("/api/metrics")
async def metrics(request: Request):
    _resolve_caller_principal(request)
    snap = app.state.telemetry.snapshot(active_calls=app.state.registry.active_count())
    http_m = getattr(app.state, "http_metrics", None)
    if http_m is not None:
        snap["http"] = http_m.snapshot()
    snap["instance"] = instance_id()
    return snap


@app.get("/api/metrics/prometheus")
async def metrics_prometheus(request: Request):
    _resolve_caller_principal(request)
    snap = app.state.telemetry.snapshot(active_calls=app.state.registry.active_count())
    try:
        db_ok = bool((await asyncio.to_thread(app.state.clinic.health_check)).get("ok"))
    except Exception:  # noqa: BLE001
        db_ok = False
    http_m = getattr(app.state, "http_metrics", None) or HttpMetrics()
    body = http_m.render_prometheus(
        snap, db_ok=db_ok, shutting_down=bool(getattr(app.state, "shutting_down", False))
    )
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")


@app.get("/api/rtc-config")
async def rtc_config(request: Request):
    _resolve_caller_principal(request)
    servers = list(getattr(app.state, "ice_servers", []))
    return {"iceServers": servers, "instance": instance_id()}


@app.get("/api/dashboard")
async def dashboard(
    request: Request = None,
    day: date | None = None,
    clinic_id: str | None = Query(default=None, max_length=64),
):
    if request is not None:
        principal = _resolve_caller_principal(request)
    elif os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower() == "enforced":
        raise HTTPException(401, "Valid caller authorization token required")
    else:
        principal = None
    target_clinic = clinic_id if isinstance(clinic_id, str) and clinic_id else None
    if principal is not None:
        if target_clinic and target_clinic != "*" and not can_access_clinic(principal, target_clinic):
            raise HTTPException(403, "Cross-clinic dashboard access is denied")
        if target_clinic == "*" and normalize_role(principal.role) != "platform_admin":
            raise HTTPException(403, "Only platform administrators may query all clinics")
        snapshot = await asyncio.to_thread(
            app.state.clinic.snapshot,
            day or clinic_now().date(),
            principal=principal,
            clinic_id=target_clinic or principal.clinic_id,
        )
    else:
        if target_clinic and target_clinic != "clinic-default":
            snapshot = await asyncio.to_thread(
                app.state.clinic.snapshot,
                day or clinic_now().date(),
                clinic_id=target_clinic,
            )
        else:
            snapshot = await asyncio.to_thread(
                app.state.clinic.snapshot,
                day or clinic_now().date(),
            )
    return {
        **snapshot,
        "missing": missing(),
    }


@app.get("/api/events")
async def events(
    request: Request,
    after: int = Query(default=0, ge=0, le=9223372036854775807),
    clinic_id: str | None = Query(default=None, max_length=64),
):
    principal = _resolve_caller_principal(request)
    if principal is not None and clinic_id and clinic_id != "*" and not can_access_clinic(principal, clinic_id):
        raise HTTPException(403, "Cross-clinic event stream access is denied")
    if principal is not None and clinic_id == "*" and normalize_role(principal.role) != "platform_admin":
        raise HTTPException(403, "Only platform administrators may stream all clinics")

    async def stream():
        last = request.headers.get("last-event-id", "")
        cursor = max(after, int(last) if last.isdigit() and len(last) < 19 else 0, 0)
        while not await request.is_disconnected():
            if principal is not None:
                rows, cursor = await asyncio.to_thread(
                    app.state.clinic.changes_for_principal,
                    cursor,
                    principal,
                    clinic_id=clinic_id,
                )
            else:
                rows = await asyncio.to_thread(app.state.clinic.changes, cursor)
                if rows:
                    cursor = rows[-1]["id"]
            for row in rows:
                yield f"id: {row['id']}\ndata: {json.dumps(row)}\n\n"
            if not rows:
                yield ": heartbeat\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


class LoginRequest(BaseModel):
    account_id: str | None = Field(default=None, max_length=64)
    role: str | None = Field(default=None, max_length=32)
    clinic_id: str | None = Field(default="clinic-default", max_length=64)
    phone: str | None = Field(default=None, max_length=20)
    passcode: str | None = Field(default=None, max_length=128)
    ttl_seconds: int = Field(default=900, ge=60, le=86400)


class RevokeRequest(BaseModel):
    jti: str | None = Field(default=None, max_length=128)
    token: str | None = Field(default=None, max_length=4096)


class BookAppointmentRequest(BaseModel):
    slot_id: str = Field(min_length=3, max_length=128)
    phone: str = Field(pattern=r"^\+91[6-9]\d{9}$")
    clinic_id: str | None = Field(default=None, max_length=64)
    request_id: str = Field(min_length=4, max_length=128)
    additional: bool = False


class RescheduleAppointmentRequest(BaseModel):
    slot_id: str = Field(min_length=3, max_length=128)
    phone: str | None = Field(default=None, pattern=r"^\+91[6-9]\d{9}$")
    clinic_id: str | None = Field(default=None, max_length=64)
    request_id: str = Field(min_length=4, max_length=128)
    source_slot_id: str | None = Field(default=None, max_length=128)


class CancelAppointmentRequest(BaseModel):
    phone: str | None = Field(default=None, pattern=r"^\+91[6-9]\d{9}$")
    clinic_id: str | None = Field(default=None, max_length=64)
    request_id: str = Field(min_length=4, max_length=128)


@app.get("/api/rbac/matrix")
async def get_rbac_matrix():
    return rbac_matrix_document()


@app.get("/api/clinics")
async def get_clinics(request: Request):
    principal = _resolve_caller_principal(request)
    clinics = await asyncio.to_thread(app.state.clinic.list_clinics)
    if principal is not None and normalize_role(principal.role) != "platform_admin":
        clinics = [c for c in clinics if c["id"] == (principal.clinic_id or "clinic-default")]
    return {"clinics": clinics}


@app.post("/api/auth/login")
async def auth_login(body: LoginRequest, request: Request):
    _enforce_rate_limit(
        request, "auth.login", env_var="ASTER_RATE_LIMIT_AUTH", default_limit=30
    )
    if not is_demo_login_enabled():
        await asyncio.to_thread(
            app.state.clinic.record_audit,
            principal=None,
            action="auth.login",
            resource_ref=body.account_id or body.role,
            outcome="denied:demo_disabled",
            detail={"reason": "demo_login_disabled", "clinic_id": body.clinic_id or "clinic-default"},
            clinic_id=body.clinic_id or "clinic-default",
        )
        raise HTTPException(403, "Demo authentication is disabled in production mode")
    auth_mode = os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower()
    secret = _signing_secret(allow_ephemeral=(auth_mode != "enforced"))
    if not secret:
        raise HTTPException(503, "Caller token verification key is not configured")
    session_data = authenticate_synthetic_account(
        account_id=body.account_id,
        role=body.role,
        clinic_id=body.clinic_id,
        phone=body.phone,
        passcode=body.passcode,
        secret=secret,
        ttl_seconds=body.ttl_seconds,
    )
    if session_data is None:
        await asyncio.to_thread(
            app.state.clinic.record_audit,
            principal=None,
            action="auth.login",
            resource_ref=body.account_id or body.role,
            outcome="denied",
            detail={"reason": "invalid_credentials", "clinic_id": body.clinic_id or "clinic-default"},
            clinic_id=body.clinic_id or "clinic-default",
        )
        raise HTTPException(401, "Invalid login credentials or role selection")

    signed_principal = verify_caller_token(session_data["token"], secret)
    await asyncio.to_thread(
        app.state.clinic.record_audit,
        principal=signed_principal,
        action="auth.login",
        resource_ref=session_data["subject"],
        outcome="success",
        detail={"role": session_data["role"], "clinic_id": session_data["clinic_id"]},
        clinic_id=session_data["clinic_id"],
    )
    csrf_token = secrets.token_urlsafe(24)
    secure_flag = _is_https_request(request)
    response = JSONResponse(
        {
            "authenticated": True,
            "token": session_data["token"],
            "csrf_token": csrf_token,
            "principal": {
                "subject": session_data["subject"],
                "display_name": session_data["display_name"],
                "role": session_data["role"],
                "canonical_role": normalize_role(session_data["role"]),
                "permissions": session_data["permissions"],
                "clinic_id": session_data["clinic_id"],
                "doctor_id": session_data["doctor_id"],
                "phones": session_data["phones"],
                "expires_in": session_data["expires_in"],
            },
        }
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_data["token"],
        max_age=body.ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=secure_flag,
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=body.ttl_seconds,
        httponly=False,
        samesite="lax",
        secure=secure_flag,
    )
    return response


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    token, via_cookie = _extract_raw_token(request)
    if via_cookie:
        _assert_cookie_csrf(request)
    secret = _signing_secret(allow_ephemeral=True)
    principal = verify_caller_token(token, secret) if token and secret else None
    if principal is not None and principal.jti:
        await asyncio.to_thread(
            app.state.clinic.revoke_token,
            jti=principal.jti,
            subject=principal.subject,
            clinic_id=principal.clinic_id,
            expires_at=principal.expires_at or int(time.time()) + 900,
        )
        await asyncio.to_thread(
            app.state.clinic.record_audit,
            principal=principal,
            action="auth.logout",
            resource_ref=principal.jti,
            outcome="success",
            detail={"clinic_id": principal.clinic_id},
            clinic_id=principal.clinic_id,
        )
    response = JSONResponse({"ok": True, "authenticated": False})
    response.delete_cookie(SESSION_COOKIE_NAME)
    response.delete_cookie(CSRF_COOKIE_NAME)
    return response


@app.get("/api/auth/me")
async def auth_me(request: Request):
    principal = _resolve_caller_principal(request)
    auth_mode = os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower()
    if principal is None:
        return {
            "authenticated": False,
            "auth_mode": auth_mode,
            "role": "anonymous_demo",
            "permissions": [],
            "clinic_id": "clinic-default",
        }
    canonical = normalize_role(principal.role)
    display_name = next(
        (acc["display_name"] for acc in SYNTHETIC_ACCOUNTS.values() if acc["subject"] == principal.subject),
        principal.subject,
    )
    return {
        "authenticated": True,
        "auth_mode": auth_mode,
        "subject": principal.subject,
        "display_name": display_name,
        "role": principal.role,
        "canonical_role": canonical,
        "permissions": list(permissions_for_role(canonical)),
        "clinic_id": principal.clinic_id,
        "doctor_id": principal.doctor_id,
        "phones": ["•••• " + p[-4:] for p in sorted(principal.authorized_phones)],
        "jti": principal.jti,
        "expires_at": principal.expires_at,
    }


@app.post("/api/auth/revoke")
async def auth_revoke(body: RevokeRequest, request: Request):
    actor = _resolve_caller_principal(request)
    if actor is None:
        raise HTTPException(401, "Valid administrator token required")
    target_jti = (body.jti or "").strip()
    target_subject = "unknown"
    target_clinic = actor.clinic_id or "clinic-default"
    target_exp = int(time.time()) + 3600
    if body.token:
        secret = _signing_secret(allow_ephemeral=True)
        parsed = verify_caller_token(body.token.strip(), secret) if secret else None
        if parsed is None:
            raise HTTPException(400, "Supplied target token could not be verified")
        target_jti = parsed.jti
        target_subject = parsed.subject
        target_clinic = parsed.clinic_id
        target_exp = parsed.expires_at or target_exp
    if not target_jti:
        raise HTTPException(400, "Either jti or token is required")

    perm_needed = "auth:revoke_any" if target_clinic != actor.clinic_id else "auth:revoke_clinic"
    decision = authorize_http_action(
        actor,
        perm_needed if normalize_role(actor.role) == "platform_admin" else "auth:revoke_clinic",
        clinic_id=target_clinic,
    )
    if not decision.allowed:
        await asyncio.to_thread(
            app.state.clinic.record_audit,
            principal=actor,
            action="auth.revoke",
            resource_ref=target_jti,
            outcome=f"denied:{decision.error_code}",
            detail={"target_clinic": target_clinic},
            clinic_id=actor.clinic_id,
        )
        raise HTTPException(decision.http_status, decision.reason)

    await asyncio.to_thread(
        app.state.clinic.revoke_token,
        jti=target_jti,
        subject=target_subject,
        clinic_id=target_clinic,
        expires_at=target_exp,
    )
    await asyncio.to_thread(
        app.state.clinic.record_audit,
        principal=actor,
        action="auth.revoke",
        resource_ref=target_jti,
        outcome="success",
        detail={"target_subject": target_subject, "clinic_id": target_clinic},
        clinic_id=target_clinic,
    )
    return {"revoked": True, "jti": target_jti, "clinic_id": target_clinic}


@app.get("/api/doctors")
async def list_doctors(
    request: Request,
    day: date | None = None,
    clinic_id: str | None = Query(default=None, max_length=64),
):
    principal = _resolve_caller_principal(request)
    target_clinic = clinic_id or (principal.clinic_id if principal is not None else "clinic-default")
    if principal is not None and not can_access_clinic(principal, target_clinic):
        raise HTTPException(403, "Cross-clinic doctor availability access is denied")
    snap = await asyncio.to_thread(
        app.state.clinic.snapshot,
        day or clinic_now().date(),
        principal=principal,
        clinic_id=target_clinic,
    )
    return {"date": snap["date"], "clinic_id": snap["clinic_id"], "doctors": snap["doctors"]}


@app.get("/api/appointments")
async def list_appointments(
    request: Request,
    day: date | None = None,
    clinic_id: str | None = Query(default=None, max_length=64),
):
    principal = _resolve_caller_principal(request)
    target_clinic = clinic_id or (principal.clinic_id if principal is not None else "clinic-default")
    if principal is not None:
        if target_clinic != "*" and not can_access_clinic(principal, target_clinic):
            raise HTTPException(403, "Cross-clinic appointment access is denied")
        if target_clinic == "*" and normalize_role(principal.role) != "platform_admin":
            raise HTTPException(403, "Only platform administrators may view all clinics")
    snap = await asyncio.to_thread(
        app.state.clinic.snapshot,
        day or clinic_now().date(),
        principal=principal,
        clinic_id=target_clinic,
    )
    return {
        "date": snap["date"],
        "clinic_id": snap["clinic_id"],
        "appointments": snap["appointments"],
        "revision": snap["revision"],
    }


def _seed_slot_day(clinic, slot_id: str, clinic_id: str) -> None:
    import re as _re

    m = _re.search(r"(\d{4}-\d{2}-\d{2})", slot_id)
    if not m:
        return
    with suppress(ValueError):
        clinic.seed(date.fromisoformat(m.group(1)), clinic_id=clinic_id)


@app.post("/api/appointments")
async def create_appointment(body: BookAppointmentRequest, request: Request):
    principal = _resolve_caller_principal(request)
    _enforce_rate_limit(
        request, "appointments.mutate", env_var="ASTER_RATE_LIMIT_MUTATE", default_limit=60, principal=principal
    )
    target_clinic = body.clinic_id or (principal.clinic_id if principal is not None else "clinic-default")
    if principal is not None:
        perm = "appointments:book_own" if normalize_role(principal.role) == "patient" else "appointments:book_clinic"
        decision = authorize_http_action(principal, perm, clinic_id=target_clinic)
        if not decision.allowed:
            await asyncio.to_thread(
                app.state.clinic.record_audit,
                principal=principal,
                action="appointment.book",
                resource_ref=body.slot_id,
                outcome=f"denied:{decision.error_code}",
                detail={"clinic_id": target_clinic},
                clinic_id=target_clinic,
            )
            raise HTTPException(decision.http_status, decision.reason)
    await asyncio.to_thread(_seed_slot_day, app.state.clinic, body.slot_id, target_clinic)
    result = await asyncio.to_thread(
        app.state.clinic.mutate,
        "book",
        body.slot_id,
        body.phone,
        body.request_id,
        additional=body.additional,
        principal=principal,
        clinic_id=target_clinic,
    )
    if "error" in result:
        raise _domain_error_http(result)
    return result


@app.post("/api/appointments/{reference}/reschedule")
async def reschedule_appointment(
    reference: str, body: RescheduleAppointmentRequest, request: Request
):
    principal = _resolve_caller_principal(request)
    _enforce_rate_limit(
        request, "appointments.mutate", env_var="ASTER_RATE_LIMIT_MUTATE", default_limit=60, principal=principal
    )
    target_clinic = body.clinic_id or (principal.clinic_id if principal is not None else "clinic-default")
    if principal is not None:
        perm = (
            "appointments:reschedule_own"
            if normalize_role(principal.role) == "patient"
            else "appointments:reschedule_clinic"
        )
        decision = authorize_http_action(principal, perm, clinic_id=target_clinic)
        if not decision.allowed:
            raise HTTPException(decision.http_status, decision.reason)
    visit = await asyncio.to_thread(
        app.state.clinic.lookup_visit_by_reference, reference.strip().upper(), clinic_id=target_clinic
    )
    if not visit:
        raise HTTPException(404, {"error": "APPOINTMENT_NOT_FOUND"})
    phone = body.phone or visit["phone"]
    result = await asyncio.to_thread(
        app.state.clinic.mutate,
        "move",
        body.slot_id,
        phone,
        body.request_id,
        reference=visit["reference"],
        source=body.source_slot_id or visit["slot_id"],
        principal=principal,
        clinic_id=target_clinic,
    )
    if "error" in result:
        raise _domain_error_http(result)
    return result


@app.post("/api/appointments/{reference}/cancel")
async def cancel_appointment(
    reference: str, body: CancelAppointmentRequest, request: Request
):
    principal = _resolve_caller_principal(request)
    _enforce_rate_limit(
        request, "appointments.mutate", env_var="ASTER_RATE_LIMIT_MUTATE", default_limit=60, principal=principal
    )
    target_clinic = body.clinic_id or (principal.clinic_id if principal is not None else "clinic-default")
    if principal is not None:
        perm = (
            "appointments:cancel_own"
            if normalize_role(principal.role) == "patient"
            else "appointments:cancel_clinic"
        )
        decision = authorize_http_action(principal, perm, clinic_id=target_clinic)
        if not decision.allowed:
            raise HTTPException(decision.http_status, decision.reason)
    visit = await asyncio.to_thread(
        app.state.clinic.lookup_visit_by_reference, reference.strip().upper(), clinic_id=target_clinic
    )
    if not visit:
        raise HTTPException(404, {"error": "APPOINTMENT_NOT_FOUND"})
    if principal is None and not body.phone:
        raise HTTPException(400, {"error": "PHONE_REQUIRED"})
    phone = body.phone or visit["phone"]
    result = await asyncio.to_thread(
        app.state.clinic.mutate,
        "cancel",
        visit["reference"],
        phone,
        body.request_id,
        principal=principal,
        clinic_id=target_clinic,
    )
    if "error" in result:
        raise _domain_error_http(result)
    return result


@app.get("/api/audit")
async def get_audit_logs(
    request: Request,
    clinic_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=100, ge=1, le=500),
):
    principal = _resolve_caller_principal(request)
    if principal is None:
        raise HTTPException(401, "Valid administrator token required")
    canonical = normalize_role(principal.role)
    perm = "audit:read_all" if canonical == "platform_admin" else "audit:read_clinic"
    target_clinic = (
        clinic_id
        if canonical == "platform_admin"
        else (clinic_id or principal.clinic_id)
    )
    decision = authorize_http_action(
        principal,
        perm,
        clinic_id=None if (canonical == "platform_admin" and target_clinic is None) else target_clinic,
    )
    if not decision.allowed:
        raise HTTPException(decision.http_status, decision.reason)
    logs = await asyncio.to_thread(
        app.state.clinic.list_audit_logs,
        clinic_id=target_clinic,
        limit=limit,
    )
    return {"clinic_id": target_clinic or "*", "logs": logs}


class Offer(BaseModel):
    sdp: str = Field(min_length=1, max_length=128000)
    type: str = Field(pattern="^offer$")
    pc_id: str | None = None
    restart_pc: bool = False
    generation: int | None = Field(default=None, ge=1)


@app.post("/api/offer")
async def offer(body: Offer, request: Request):
    principal = _resolve_caller_principal(request)
    _enforce_rate_limit(
        request, "voice.offer", env_var="ASTER_RATE_LIMIT_OFFER", default_limit=30, principal=principal
    )
    if principal is not None:
        decision = authorize_http_action(principal, "voice:session")
        if not decision.allowed:
            raise HTTPException(decision.http_status, redact_sensitive_text(decision.reason))
    owner_key = principal.subject if principal is not None else None
    if body.pc_id and body.pc_id in app.state.pc_owners and app.state.pc_owners[body.pc_id] != owner_key:
        raise HTTPException(403, "Signaling session is owned by another caller")
    tag, _status_code, existing_session = app.state.registry.validate_offer(
        pc_id=body.pc_id,
        owner_key=owner_key,
        restart_pc=body.restart_pc,
        expected_generation=body.generation,
    )
    if tag == "reuse" and existing_session is not None:
        conv = getattr(existing_session, "_conversation", None)
        if conv is not None:
            conv.bind_session_generation(existing_session.generation)
    if tag == "forbidden":
        raise HTTPException(403, "Signaling session is owned by another caller")
    if tag == "stale_generation":
        raise HTTPException(409, "Stale connection generation rejected")
    if tag == "expired":
        raise HTTPException(410, "Session expired or ended; start a new call")
    if missing():
        raise HTTPException(503, "Voice configuration missing: " + ", ".join(missing()))
    from pipecat.transports.smallwebrtc.request_handler import (
        SmallWebRTCRequest,
        SmallWebRTCRequestHandler,
    )

    from .voice import build_call

    timeouts = getattr(app.state, "timeouts", None) or VoiceTimeouts.from_env()
    if not app.state.handler:
        app.state.handler = SmallWebRTCRequestHandler(
            ice_servers=list(getattr(app.state, "ice_servers", []))
        )

    params = inspect.signature(build_call).parameters
    var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    accepts_principal = "principal" in params or var_kw
    accepts_lifecycle = "session" in params or var_kw
    if principal is not None and not accepts_principal:
        raise RuntimeError("Voice builder does not accept authenticated caller principal")

    async def start(peer):
        pc_id = getattr(peer, "pc_id", None)
        if pc_id:
            app.state.pc_owners[pc_id] = owner_key
        session = app.state.registry.create_session(owner_key=owner_key, pc_id=pc_id)

        async def run():
            terminal = CallState.CLOSED
            reason = "completed"
            try:
                kwargs: dict[str, object] = {}
                if accepts_principal:
                    kwargs["principal"] = principal
                if accepts_lifecycle:
                    kwargs["session"] = session
                    kwargs["telemetry"] = app.state.telemetry
                    kwargs["timeouts"] = timeouts
                    if "registry" in params or var_kw:
                        kwargs["registry"] = app.state.registry
                await build_call(peer, app.state.clinic, **kwargs)
            except asyncio.CancelledError:
                reason = "cancelled"
                raise
            except Exception as exc:
                terminal = CallState.FAILED
                reason = type(exc).__name__
                raise
            finally:
                if pc_id:
                    app.state.pc_owners.pop(pc_id, None)
                await app.state.registry.cleanup_session(
                    session.session_id,
                    terminal_state=terminal if not session.is_terminal else session.state,
                    reason=reason,
                )
                with suppress(asyncio.TimeoutError, OSError, RuntimeError):
                    await asyncio.wait_for(peer.disconnect(), timeout=timeouts.cleanup_secs)

        task = asyncio.create_task(run())
        app.state.calls.add(task)
        task.add_done_callback(app.state.calls.discard)
        if pc_id:
            app.state.registry.attach_pc(session.session_id, pc_id, task=task)
        else:
            session.task = task

    try:
        return await asyncio.wait_for(
            app.state.handler.handle_web_request(
                SmallWebRTCRequest(**body.model_dump(exclude={"generation"})), start
            ),
            timeout=timeouts.setup_secs,
        )
    except TimeoutError as exc:
        app.state.telemetry.record("signaling.offer_timeout")
        raise HTTPException(504, "Call signaling timed out") from exc


class Candidate(BaseModel):
    candidate: str = Field(max_length=4096)
    sdp_mid: str = Field(max_length=128)
    sdp_mline_index: int = Field(ge=0, le=128)


class Candidates(BaseModel):
    pc_id: str
    candidates: list[Candidate] = Field(max_length=128)
    generation: int | None = Field(default=None, ge=1)


@app.patch("/api/offer")
async def patch(body: Candidates, request: Request):
    principal = _resolve_caller_principal(request)
    owner_key = principal.subject if principal is not None else None
    if not app.state.handler:
        raise HTTPException(404, "Call ended")
    if body.pc_id in app.state.pc_owners and app.state.pc_owners[body.pc_id] != owner_key:
        raise HTTPException(403, "Signaling session is owned by another caller")
    tag, _status = app.state.registry.validate_patch(
        pc_id=body.pc_id,
        owner_key=owner_key,
        expected_generation=body.generation,
    )
    if tag == "forbidden":
        raise HTTPException(403, "Signaling session is owned by another caller")
    if tag == "stale_generation":
        raise HTTPException(409, "Stale connection generation rejected")
    if tag == "ended":
        raise HTTPException(404, "Call ended")
    if tag == "missing" and body.pc_id not in app.state.pc_owners and getattr(app.state.clinic, "auth_mode", None) == "enforced":
        raise HTTPException(404, "Call ended")
    from pipecat.transports.smallwebrtc.request_handler import (
        IceCandidate,
        SmallWebRTCPatchRequest,
    )

    await app.state.handler.handle_patch_request(
        SmallWebRTCPatchRequest(
            body.pc_id, [IceCandidate(**c.model_dump()) for c in body.candidates]
        )
    )
    return {"ok": True}


if (ROOT / "frontend/dist").is_dir():
    app.mount(
        "/", StaticFiles(directory=ROOT / "frontend/dist", html=True), name="dashboard"
    )
