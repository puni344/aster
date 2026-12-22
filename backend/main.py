import asyncio
import inspect
import json
import os
import sys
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
from .store import verify_caller_token

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
logger.remove()
logger.add(sys.stderr, level="WARNING", diagnose=False, backtrace=False)


def missing():
    return [
        key for key in ("ELEVENLABS_API_KEY", "GEMINI_API_KEY") if not os.getenv(key)
    ]


def _resolve_caller_principal(request: Request):
    auth_mode = os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower()
    secret = os.getenv("ASTER_CALLER_SECRET", "")
    if auth_mode != "enforced" and not secret:
        return None
    if not secret:
        raise HTTPException(503, "Caller token verification key is not configured")
    auth = request.headers.get("authorization", "")
    token = (
        auth.split(" ", 1)[1].strip()
        if auth.lower().startswith("bearer ")
        else request.headers.get("x-caller-token", "")
    )
    principal = verify_caller_token(token, secret)
    if principal is None:
        raise HTTPException(401, "Valid caller authorization token required")
    return principal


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
async def dashboard(request: Request = None, day: date | None = None):
    if request is not None:
        principal = _resolve_caller_principal(request)
    elif os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower() == "enforced":
        raise HTTPException(401, "Valid caller authorization token required")
    else:
        principal = None
    if principal is not None:
        snapshot = await asyncio.to_thread(
            app.state.clinic.snapshot,
            day or clinic_now().date(),
            principal=principal,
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
    request: Request, after: int = Query(default=0, ge=0, le=9223372036854775807)
):
    principal = _resolve_caller_principal(request)

    async def stream():
        last = request.headers.get("last-event-id", "")
        cursor = max(after, int(last) if last.isdigit() and len(last) < 19 else 0, 0)
        while not await request.is_disconnected():
            if principal is not None and principal.role != "desk":
                rows, cursor = await asyncio.to_thread(
                    app.state.clinic.changes_for_principal, cursor, principal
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


class Offer(BaseModel):
    sdp: str = Field(min_length=1, max_length=128000)
    type: str = Field(pattern="^offer$")
    pc_id: str | None = None
    restart_pc: bool = False
    generation: int | None = Field(default=None, ge=1)


@app.post("/api/offer")
async def offer(body: Offer, request: Request):
    principal = _resolve_caller_principal(request)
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
