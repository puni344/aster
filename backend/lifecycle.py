"""Formal real-time voice session lifecycle, turn tracking, and privacy-safe telemetry."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from typing import Any
from uuid import uuid4

log = logging.getLogger("aster.lifecycle")


class InvalidTransitionError(ValueError):
    """Raised when a session attempts an illegal call lifecycle transition."""


class CallState(StrEnum):
    """Finite state machine states for a single-process WebRTC call session."""

    CREATED = "CREATED"
    CONNECTING = "CONNECTING"
    ACTIVE = "ACTIVE"
    RECONNECTING = "RECONNECTING"
    TERMINATING = "TERMINATING"
    CLOSED = "CLOSED"
    FAILED = "FAILED"


TERMINAL_CALL_STATES: frozenset[CallState] = frozenset({CallState.CLOSED, CallState.FAILED})

LEGAL_CALL_TRANSITIONS: dict[CallState, frozenset[CallState]] = {
    CallState.CREATED: frozenset({
        CallState.CONNECTING,
        CallState.TERMINATING,
        CallState.CLOSED,
        CallState.FAILED,
    }),
    CallState.CONNECTING: frozenset({
        CallState.ACTIVE,
        CallState.TERMINATING,
        CallState.CLOSED,
        CallState.FAILED,
    }),
    CallState.ACTIVE: frozenset({
        CallState.RECONNECTING,
        CallState.TERMINATING,
        CallState.CLOSED,
        CallState.FAILED,
    }),
    CallState.RECONNECTING: frozenset({
        CallState.ACTIVE,
        CallState.TERMINATING,
        CallState.CLOSED,
        CallState.FAILED,
    }),
    CallState.TERMINATING: frozenset({
        CallState.CLOSED,
        CallState.FAILED,
    }),
    CallState.CLOSED: frozenset(),
    CallState.FAILED: frozenset(),
}


class TurnPhase(StrEnum):
    """Observable conversational turn progression within a call."""

    IDLE = "IDLE"
    PARTIAL_TRANSCRIPT = "PARTIAL_TRANSCRIPT"
    FINAL_TRANSCRIPT = "FINAL_TRANSCRIPT"
    LLM_INFERENCE = "LLM_INFERENCE"
    TOOL_PROPOSED = "TOOL_PROPOSED"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    AUTHORIZED_MUTATION = "AUTHORIZED_MUTATION"
    COMMITTED = "COMMITTED"
    ASSISTANT_SPEAKING = "ASSISTANT_SPEAKING"
    INTERRUPTED = "INTERRUPTED"
    FAILED = "FAILED"


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    return max(0.05, float(raw))


@dataclass(frozen=True)
class VoiceTimeouts:
    """Bounded per-subsystem timeouts isolating slow or hung voice dependencies."""

    setup_secs: float = 35.0
    idle_secs: float = 120.0
    stt_secs: float = 15.0
    llm_secs: float = 20.0
    tts_secs: float = 15.0
    db_tool_secs: float = 10.0
    reconnect_grace_secs: float = 15.0
    cleanup_secs: float = 5.0
    max_db_concurrency: int = 8

    @classmethod
    def from_env(cls) -> VoiceTimeouts:
        return cls(
            setup_secs=_float_env("ASTER_SETUP_TIMEOUT_SECS", 35.0),
            idle_secs=_float_env("ASTER_IDLE_TIMEOUT_SECS", 120.0),
            stt_secs=_float_env("ASTER_STT_TIMEOUT_SECS", 15.0),
            llm_secs=_float_env("ASTER_LLM_TIMEOUT_SECS", 20.0),
            tts_secs=_float_env("ASTER_TTS_TIMEOUT_SECS", 15.0),
            db_tool_secs=_float_env("ASTER_DB_TOOL_TIMEOUT_SECS", 10.0),
            reconnect_grace_secs=_float_env("ASTER_RECONNECT_GRACE_SECS", 15.0),
            cleanup_secs=_float_env("ASTER_CLEANUP_TIMEOUT_SECS", 5.0),
            max_db_concurrency=max(1, int(os.getenv("ASTER_MAX_DB_CONCURRENCY", "8"))),
        )


@dataclass(frozen=True)
class TelemetryEvent:
    """Privacy-safe structured voice lifecycle telemetry event."""

    event: str
    monotonic_ts: float
    session_id: str | None = None
    turn_id: int | None = None
    state: str | None = None
    duration_ms: float | None = None
    outcome: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


_REDACTED_KEYS = frozenset({"phone", "text", "transcript", "audio", "sdp", "token", "secret", "api_key"})


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _sanitize_detail(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in value]
    return value


def _sanitize_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    if not detail:
        return {}
    clean: dict[str, Any] = {}
    for k, v in detail.items():
        if str(k).lower() in _REDACTED_KEYS:
            clean[k] = "[REDACTED]"
        else:
            clean[k] = _sanitize_value(v)
    return clean


class VoiceTelemetry:
    """Thread-safe ring buffer + counters without raw phones, transcripts, or audio."""

    def __init__(self, *, maxlen: int = 512):
        self._lock = threading.Lock()
        self._events: deque[TelemetryEvent] = deque(maxlen=maxlen)
        self._counters: Counter[str] = Counter()

    def record(
        self,
        event: str,
        *,
        session_id: str | None = None,
        turn_id: int | None = None,
        state: CallState | str | None = None,
        duration_ms: float | None = None,
        outcome: str | None = None,
        detail: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> TelemetryEvent:
        item = TelemetryEvent(
            event=event,
            monotonic_ts=clock(),
            session_id=session_id,
            turn_id=turn_id,
            state=state.value if isinstance(state, CallState) else state,
            duration_ms=round(duration_ms, 3) if duration_ms is not None else None,
            outcome=outcome,
            detail=_sanitize_detail(detail),
        )
        with self._lock:
            self._events.append(item)
            self._counters[event] += 1
        return item

    def snapshot(self, *, active_calls: int = 0) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            recent = [
                {
                    "event": e.event,
                    "session_id": e.session_id,
                    "turn_id": e.turn_id,
                    "state": e.state,
                    "duration_ms": e.duration_ms,
                    "outcome": e.outcome,
                    "detail": dict(e.detail),
                }
                for e in list(self._events)[-20:]
            ]
        return {"active_calls": active_calls, "counters": counters, "recent": recent}


@dataclass
class SessionRecord:
    """Authoritative single-process record of an active or finished voice call."""

    session_id: str
    pc_id: str | None
    owner_key: str | None
    conversation_id: str = field(default_factory=lambda: uuid4().hex)
    generation: int = 1
    state: CallState = CallState.CREATED
    created_mono: float = field(default_factory=time.monotonic)
    last_activity_mono: float = field(default_factory=time.monotonic)
    ended_mono: float | None = None
    failure_reason: str | None = None
    task: asyncio.Task[Any] | None = None
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    _cleanup_hooks: list[Callable[[], Any]] = field(default_factory=list, repr=False)
    _cleaned: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def is_terminal(self) -> bool:
        with self._lock:
            return self.state in TERMINAL_CALL_STATES

    def touch(self, clock: Callable[[], float] | None = None) -> None:
        clk = clock or self._clock
        with self._lock:
            self.last_activity_mono = clk()

    def add_cleanup(self, hook: Callable[[], Any]) -> None:
        with self._lock:
            if hook not in self._cleanup_hooks:
                self._cleanup_hooks.append(hook)

    def transition(
        self,
        target: CallState,
        *,
        reason: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> CallState:
        clk = clock or self._clock
        with self._lock:
            if target == self.state:
                return self.state
            legal = LEGAL_CALL_TRANSITIONS[self.state]
            if target not in legal:
                raise InvalidTransitionError(
                    f"Illegal session transition {self.state.value} -> {target.value}"
                )
            self.state = target
            self.last_activity_mono = clk()
            if target in TERMINAL_CALL_STATES:
                self.ended_mono = self.last_activity_mono
                if reason and target == CallState.FAILED:
                    self.failure_reason = reason
            return self.state


class SessionRegistry:
    """Single-process call registry enforcing ownership, generations, reconnection, and cleanup."""

    def __init__(
        self,
        *,
        telemetry: VoiceTelemetry | None = None,
        reconnect_grace_secs: float = 15.0,
        max_ended_history: int = 512,
        max_sessions: int = 512,
        max_db_concurrency: int = 8,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._lock = threading.Lock()
        self.telemetry = telemetry or VoiceTelemetry()
        self.reconnect_grace_secs = float(reconnect_grace_secs)
        self.max_ended_history = max(1, int(max_ended_history))
        self.max_sessions = max(1, int(max_sessions))
        self.max_db_concurrency = max(1, int(max_db_concurrency))
        self._clock = clock
        self._sessions: dict[str, SessionRecord] = {}
        self._by_pc: dict[str, SessionRecord] = {}
        self._ended_pcs: deque[str] = deque(maxlen=self.max_ended_history)
        self._ended_lookup: set[str] = set()
        self._db_executor: ThreadPoolExecutor | None = ThreadPoolExecutor(
            max_workers=self.max_db_concurrency, thread_name_prefix="aster-db"
        )
        self._db_sem = threading.BoundedSemaphore(self.max_db_concurrency)

    def _ensure_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._db_executor is None:
                self._db_executor = ThreadPoolExecutor(
                    max_workers=self.max_db_concurrency, thread_name_prefix="aster-db"
                )
            return self._db_executor

    async def run_db(self, fn: Callable[..., Any], *args: Any, timeout: float | None = None, **kwargs: Any) -> Any:
        """Execute blocking DB calls in a bounded dedicated pool without starving asyncio default workers."""
        if not self._db_sem.acquire(timeout=0.25):
            self.telemetry.record("db.executor_saturated")
            raise TimeoutError("Database worker pool saturated")
        released = False
        executor = self._ensure_executor()
        loop = asyncio.get_running_loop()

        def _call():
            nonlocal released
            try:
                return fn(*args, **kwargs)
            finally:
                if not released:
                    released = True
                    self._db_sem.release()

        fut = loop.run_in_executor(executor, partial(_call))
        if timeout is None:
            return await fut
        return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._sessions.values() if s.state not in TERMINAL_CALL_STATES)

    def get(self, session_id: str) -> SessionRecord | None:
        with self._lock:
            return self._sessions.get(session_id)

    def get_by_pc(self, pc_id: str) -> SessionRecord | None:
        with self._lock:
            return self._by_pc.get(pc_id)

    def create_session(
        self,
        *,
        owner_key: str | None = None,
        pc_id: str | None = None,
    ) -> SessionRecord:
        now = self._clock()
        rec = SessionRecord(
            session_id=uuid4().hex,
            pc_id=pc_id,
            owner_key=owner_key,
            generation=1,
            state=CallState.CREATED,
            created_mono=now,
            last_activity_mono=now,
            _clock=self._clock,
        )
        with self._lock:
            if len(self._sessions) >= self.max_sessions:
                terminal_ids = [
                    sid for sid, item in self._sessions.items() if item.state in TERMINAL_CALL_STATES
                ]
                for sid in terminal_ids[: len(self._sessions) - self.max_sessions + 1]:
                    dead = self._sessions.pop(sid, None)
                    if dead and dead.pc_id and self._by_pc.get(dead.pc_id) is dead:
                        self._by_pc.pop(dead.pc_id, None)
            self._sessions[rec.session_id] = rec
            if pc_id:
                self._by_pc[pc_id] = rec
        self.telemetry.record("session.created", session_id=rec.session_id, state=CallState.CREATED)
        return rec

    def attach_pc(
        self,
        session_id: str,
        pc_id: str,
        *,
        task: asyncio.Task[Any] | None = None,
    ) -> SessionRecord:
        with self._lock:
            rec = self._sessions[session_id]
            rec.pc_id = pc_id
            if task is not None:
                rec.task = task
            self._by_pc[pc_id] = rec
            if rec.state == CallState.CREATED:
                rec.transition(CallState.CONNECTING, clock=self._clock)
        self.telemetry.record(
            "session.connecting",
            session_id=session_id,
            state=rec.state,
            detail={"generation": rec.generation},
        )
        return rec

    def validate_offer(
        self,
        *,
        pc_id: str | None,
        owner_key: str | None,
        restart_pc: bool = False,
        expected_generation: int | None = None,
    ) -> tuple[str, int, SessionRecord | None]:
        """Authorize a WebRTC offer: returns (status_code_tag, http_status, existing_record)."""
        if not pc_id:
            return "new", 200, None
        now = self._clock()
        with self._lock:
            rec = self._by_pc.get(pc_id)
            if rec is None:
                if pc_id in self._ended_lookup:
                    self.telemetry.record("signaling.expired_offer", detail={"reason": "ended_pc"})
                    return "expired", 410, None
                return "new", 200, None
            if rec.owner_key != owner_key:
                self.telemetry.record("signaling.owner_mismatch", session_id=rec.session_id)
                return "forbidden", 403, rec
            if rec.state in TERMINAL_CALL_STATES:
                self.telemetry.record("signaling.terminal_offer", session_id=rec.session_id, state=rec.state)
                return "expired", 410, rec
            if expected_generation is not None and expected_generation < rec.generation:
                self.telemetry.record(
                    "signaling.stale_generation",
                    session_id=rec.session_id,
                    detail={"expected": expected_generation, "current": rec.generation},
                )
                return "stale_generation", 409, rec
            if restart_pc:
                if now - rec.last_activity_mono > self.reconnect_grace_secs:
                    self.telemetry.record("signaling.reconnect_expired", session_id=rec.session_id)
                    return "expired", 410, rec
                if rec.state == CallState.ACTIVE:
                    rec.transition(CallState.RECONNECTING, clock=self._clock)
                rec.generation += 1
                self.telemetry.record(
                    "session.reconnecting",
                    session_id=rec.session_id,
                    state=rec.state,
                    detail={"generation": rec.generation},
                )
            return "reuse", 200, rec

    def validate_patch(
        self,
        *,
        pc_id: str,
        owner_key: str | None,
        expected_generation: int | None = None,
    ) -> tuple[str, int]:
        with self._lock:
            rec = self._by_pc.get(pc_id)
            if rec is None:
                if pc_id in self._ended_lookup:
                    return "ended", 404
                return "missing", 404
            if rec.owner_key != owner_key:
                self.telemetry.record("signaling.patch_forbidden", session_id=rec.session_id)
                return "forbidden", 403
            if rec.state in TERMINAL_CALL_STATES:
                return "ended", 404
            if expected_generation is not None and expected_generation < rec.generation:
                self.telemetry.record("signaling.patch_stale_generation", session_id=rec.session_id)
                return "stale_generation", 409
            rec.touch(self._clock)
            return "ok", 200

    async def cleanup_session(
        self,
        session_id: str,
        *,
        terminal_state: CallState = CallState.CLOSED,
        reason: str = "closed",
        cancel_task: bool = False,
    ) -> None:
        if terminal_state not in TERMINAL_CALL_STATES:
            raise ValueError("terminal_state must be CLOSED or FAILED")
        with self._lock:
            rec = self._sessions.get(session_id)
            if rec is None:
                return
            if rec._cleaned:
                return
            rec._cleaned = True
            if rec.state not in TERMINAL_CALL_STATES and rec.state != CallState.TERMINATING:
                rec.transition(CallState.TERMINATING, clock=self._clock)
            hooks = list(rec._cleanup_hooks)
            task = rec.task
            pc_id = rec.pc_id
            duration_ms = (self._clock() - rec.created_mono) * 1000.0

        for hook in hooks:
            try:
                res = hook()
                if asyncio.iscoroutine(res):
                    await asyncio.wait_for(res, timeout=2.0)
            except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
                log.warning("Session %s cleanup hook failed: %s", session_id, type(exc).__name__)

        current = asyncio.current_task()
        if cancel_task and task is not None and task is not current and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(task, timeout=2.0)

        with self._lock:
            if rec.state not in TERMINAL_CALL_STATES:
                rec.transition(terminal_state, reason=reason, clock=self._clock)
            if pc_id:
                if self._by_pc.get(pc_id) is rec:
                    self._by_pc.pop(pc_id, None)
                if pc_id not in self._ended_lookup:
                    if len(self._ended_pcs) == self._ended_pcs.maxlen and self._ended_pcs:
                        evicted = self._ended_pcs.popleft()
                        self._ended_lookup.discard(evicted)
                    self._ended_pcs.append(pc_id)
                    self._ended_lookup.add(pc_id)
            self._sessions.pop(session_id, None)

        self.telemetry.record(
            "session.cleanup_completed",
            session_id=session_id,
            state=terminal_state,
            duration_ms=duration_ms,
            outcome=reason,
        )

    async def cleanup_all(self) -> None:
        with self._lock:
            ids = list(self._sessions.keys())
        for sid in ids:
            await self.cleanup_session(sid, terminal_state=CallState.CLOSED, reason="shutdown", cancel_task=True)
        with self._lock:
            executor = self._db_executor
            self._db_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=False)
