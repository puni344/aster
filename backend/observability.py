"""Structured JSON logging, correlation IDs, and Prometheus text exposition."""

from __future__ import annotations

import contextvars
import json
import os
import sys
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi import Request

CORRELATION_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "aster_correlation_id", default=""
)


def instance_id() -> str:
    return os.getenv("ASTER_INSTANCE_ID") or f"aster-{os.getpid()}"


def current_correlation_id() -> str:
    return CORRELATION_ID.get() or ""


def structured_log(level: str, event: str, **fields: Any) -> None:
    if os.getenv("ASTER_JSON_LOGS", "1") == "0":
        return
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "level": level.upper(),
        "instance": instance_id(),
        "event": event,
    }
    cid = current_correlation_id()
    if cid:
        record["correlation_id"] = cid
    redacted_keys = {"phone", "text", "transcript", "audio", "sdp", "token", "secret", "api_key", "password", "dsn"}
    for k, v in fields.items():
        if k.lower() in redacted_keys:
            record[k] = "[REDACTED]"
        else:
            record[k] = v
    sys.stderr.write(json.dumps(record, default=str) + "\n")
    sys.stderr.flush()


class HttpMetrics:
    """Thread-safe HTTP request and latency accumulator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: Counter[tuple[str, str, int]] = Counter()
        self._latency_sum_ms: float = 0.0
        self._latency_count: int = 0

    def observe(self, method: str, path: str, status_code: int, duration_ms: float) -> None:
        with self._lock:
            self._requests[(method, path, int(status_code))] += 1
            self._latency_sum_ms += float(duration_ms)
            self._latency_count += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            reqs = {f"{m}:{p}:{s}": c for (m, p, s), c in sorted(self._requests.items())}
            avg = round(self._latency_sum_ms / self._latency_count, 3) if self._latency_count else 0.0
            return {
                "total_requests": self._latency_count,
                "avg_latency_ms": avg,
                "by_route_status": reqs,
            }

    def render_prometheus(self, telemetry_snap: dict[str, Any], *, db_ok: bool, shutting_down: bool) -> str:
        lines = [
            "# HELP aster_up Service liveness gauge",
            "# TYPE aster_up gauge",
            f"aster_up {0 if shutting_down else 1}",
            "# HELP aster_db_ready Database readiness gauge",
            "# TYPE aster_db_ready gauge",
            f"aster_db_ready {1 if db_ok else 0}",
            "# HELP aster_active_calls Current active voice sessions",
            "# TYPE aster_active_calls gauge",
            f"aster_active_calls {int(telemetry_snap.get('active_calls', 0))}",
            "# HELP aster_http_requests_total HTTP requests by method, path and status",
            "# TYPE aster_http_requests_total counter",
        ]
        with self._lock:
            for (method, path, status), count in sorted(self._requests.items()):
                lines.append(
                    f'aster_http_requests_total{{method="{method}",path="{path}",status="{status}"}} {count}'
                )
        lines.extend(
            [
                "# HELP aster_voice_events_total Voice lifecycle telemetry counters",
                "# TYPE aster_voice_events_total counter",
            ]
        )
        for ev_name, count in sorted((telemetry_snap.get("counters") or {}).items()):
            safe = ev_name.replace('"', "")
            lines.append(f'aster_voice_events_total{{event="{safe}"}} {int(count)}')
        return "\n".join(lines) + "\n"


def parse_ice_servers_from_env() -> list[dict[str, Any]]:
    """Build sanitized ICE/STUN/TURN configuration from environment variables."""
    raw_json = os.getenv("ASTER_ICE_SERVERS_JSON", "").strip()
    if raw_json:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, list):
            raise ValueError("ASTER_ICE_SERVERS_JSON must be a JSON array")
        return parsed
    servers: list[dict[str, Any]] = []
    stun_raw = os.getenv("ASTER_STUN_URLS", "").strip()
    if stun_raw:
        urls = [u.strip() for u in stun_raw.split(",") if u.strip()]
        if urls:
            servers.append({"urls": urls})
    turn_url = os.getenv("ASTER_TURN_URL", "").strip()
    if turn_url:
        entry: dict[str, Any] = {"urls": [turn_url]}
        if os.getenv("ASTER_TURN_USERNAME"):
            entry["username"] = os.getenv("ASTER_TURN_USERNAME")
        if os.getenv("ASTER_TURN_CREDENTIAL"):
            entry["credential"] = os.getenv("ASTER_TURN_CREDENTIAL")
        servers.append(entry)
    return servers


async def correlation_middleware(request: Request, call_next, metrics: HttpMetrics):
    cid = request.headers.get("x-request-id") or uuid4().hex[:16]
    tok = CORRELATION_ID.set(cid)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        CORRELATION_ID.reset(tok)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    metrics.observe(request.method, request.url.path, response.status_code, elapsed_ms)
    response.headers["X-Request-ID"] = cid
    response.headers["X-Aster-Replica"] = instance_id()
    return response
