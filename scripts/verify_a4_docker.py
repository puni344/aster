"""Live multi-replica Docker Compose A4 reliability, failover, backup/restore & telemetry probe."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection

from backend.clinic import DOCTORS, Clinic
from backend.oracle import verify_postgres_persisted_state
from backend.postgres_backend import PostgresClinicBackend
from backend.session import Conversation

BASE_URL = os.getenv("ASTER_STACK_URL", "http://127.0.0.1:18080")


def _http_json(method: str, path: str, body: dict | None = None, headers: dict | None = None, timeout: float = 10.0) -> tuple[int, dict, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = Request(f"{BASE_URL}{path}", data=data, headers=hdrs, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            hdr_map = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdr_map, json.loads(raw) if raw else {}
    except HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return err.code, {k.lower(): v for k, v in err.headers.items()}, payload


def verify_replicas_and_uid() -> dict[str, Any]:
    uid_out = subprocess.check_output(["docker", "compose", "exec", "-T", "aster-1", "id", "-u"], text=True).strip()
    replicas_seen = set()
    for _ in range(16):
        code, hdrs, _ = _http_json("GET", "/api/health")
        assert code == 200
        replicas_seen.add(hdrs.get("x-aster-replica"))
    assert replicas_seen >= {"aster-1", "aster-2"}, f"Expected both replicas, saw {replicas_seen}"
    return {"non_root_uid": int(uid_out), "replicas_seen": sorted(replicas_seen)}


def verify_webrtc_sticky_routing() -> dict[str, Any]:
    async def make_sdp() -> str:
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        pc.addTrack(AudioStreamTrack())
        pc.createDataChannel("chat")
        await pc.setLocalDescription(await pc.createOffer())
        sdp = pc.localDescription.sdp
        await pc.close()
        return sdp

    sdp = asyncio.run(make_sdp())
    code, hdrs, body = _http_json("POST", "/api/offer", {"sdp": sdp, "type": "offer"})
    assert code == 200, (code, body)
    owner = hdrs["x-aster-replica"]
    pc_id = body["pc_id"]
    other = "aster-2" if owner == "aster-1" else "aster-1"

    # Cross-replica PATCH without sticky target fails closed
    wrong_code, _, _ = _http_json(
        "PATCH",
        "/api/offer",
        {"pc_id": pc_id, "candidates": []},
        headers={"X-Aster-Target": other},
    )
    assert wrong_code == 404, f"Expected 404 from non-owner {other}, got {wrong_code}"

    # Sticky PATCH to owning replica succeeds
    ok_code, ok_hdrs, ok_body = _http_json(
        "PATCH",
        "/api/offer",
        {"pc_id": pc_id, "candidates": []},
        headers={"X-Aster-Target": owner},
    )
    assert ok_code == 200 and ok_body.get("ok") is True and ok_hdrs["x-aster-replica"] == owner
    return {"owner_replica": owner, "non_owner_status": wrong_code, "sticky_patch_status": ok_code}


def verify_sse_and_db_failover(pg_host_dsn: str) -> dict[str, Any]:
    # Seed 1 booking via PG directly, verify SSE Last-Event-ID replay on aster-1 and aster-2
    pg = PostgresClinicBackend(pg_host_dsn, DOCTORS, auto_migrate=False)
    pg.init()
    try:
        clinic = Clinic(backend=pg)
        slots = clinic.available("asha", date="tomorrow")["slots"]
        s0 = slots[0]["slot_id"]
        caller_phone = f"71{int(time.time() * 1000) % 100000000:08d}"
        c = Conversation(clinic)
        c.user(caller_phone)
        c.assistant(f"Is {caller_phone} correct?")
        c.user("yes")
        c.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")
        q = c.invoke("book_appointment", {"slot_id": s0}, "a4-sse-1")
        c.assistant(q["question"])
        c.user("yes")
        booked = c.invoke("book_appointment", {"slot_id": s0}, "a4-sse-1")
        assert booked.get("receipt"), booked
        events = clinic.changes(0)
        assert len(events) >= 1
    finally:
        pg.close()

    # Check SSE replay from after=0 with Last-Event-ID on both replicas
    seen_by_replica: dict[str, int] = {}
    for rep in ("aster-1", "aster-2"):
        req = Request(
            f"{BASE_URL}/api/events?after=0",
            headers={"X-Aster-Target": rep, "Last-Event-ID": "0"},
        )
        with urlopen(req, timeout=5) as resp:
            first_line = ""
            for _ in range(5):
                line = resp.readline().decode("utf-8").strip()
                if line.startswith("data:"):
                    first_line = line
                    break
            assert first_line.startswith("data:"), f"Missing SSE event from {rep}"
            seen_by_replica[rep] = json.loads(first_line[5:].strip())["id"]

    # Pause postgres -> /api/ready fails 503 -> unpause -> recover 200
    subprocess.run(["docker", "compose", "pause", "postgres"], check=True)
    t_pause = time.perf_counter()
    ready_down_status = None
    try:
        for _ in range(20):
            code, _, _ = _http_json("GET", "/api/ready", timeout=5.0)
            if code == 503:
                ready_down_status = code
                break
            time.sleep(0.2)
        outage_detect_ms = round((time.perf_counter() - t_pause) * 1000.0, 2)
    finally:
        subprocess.run(["docker", "compose", "unpause", "postgres"], check=True)
    assert ready_down_status == 503, "Expected /api/ready 503 while PG paused"

    t_unpause = time.perf_counter()
    recovery_ms = None
    for _ in range(40):
        code, _, _ = _http_json("GET", "/api/ready", timeout=5.0)
        if code == 200:
            recovery_ms = round((time.perf_counter() - t_unpause) * 1000.0, 2)
            break
        time.sleep(0.25)
    assert recovery_ms is not None, "Service did not recover /api/ready -> 200"

    return {
        "sse_first_event_by_replica": seen_by_replica,
        "ready_during_pg_pause": ready_down_status,
        "outage_detection_ms": outage_detect_ms,
        "pg_recovery_ms": recovery_ms,
    }


def verify_backup_and_restore(pg_user: str, pg_db: str, pg_host_dsn_base: str) -> dict[str, Any]:
    dump_sql = subprocess.check_output(
        ["docker", "compose", "exec", "-T", "postgres", "pg_dump", "-U", pg_user, pg_db],
        text=True,
    )
    restore_db = "aster_restore_verify"
    with psycopg.connect(f"{pg_host_dsn_base}/{pg_db}", autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {restore_db}")
        conn.execute(f"CREATE DATABASE {restore_db}")
    subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-U", pg_user, "-d", restore_db],
        input=dump_sql,
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    oracle = verify_postgres_persisted_state(f"{pg_host_dsn_base}/{restore_db}")
    assert oracle["ok"] is True and oracle["counts"]["confirmed"] >= 1
    with psycopg.connect(f"{pg_host_dsn_base}/{pg_db}", autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {restore_db}")
    return {"restore_oracle_ok": True, "restored_confirmed_count": oracle["counts"]["confirmed"]}


def run_simulated_voice_pg_benchmark(pg_host_dsn: str) -> dict[str, Any]:
    """Benchmark 40 concurrent simulated voice booking/cancel sessions directly against containerized PG16."""
    pg = PostgresClinicBackend(pg_host_dsn, DOCTORS, min_size=2, max_size=12, auto_migrate=False)
    pg.init()
    latencies: list[float] = []
    successes = 0
    try:
        clinic = Clinic(backend=pg)
        doctors = ("asha", "arjun", "meera", "kabir", "nisha", "dev")

        def session_job(idx: int) -> tuple[float, bool]:
            t0 = time.perf_counter()
            c = Conversation(clinic)
            phone = f"72{int(time.time()) % 10000:04d}{idx:04d}"
            c.user(phone)
            c.assistant(f"Is {phone} correct?")
            c.user("yes")
            avail = c.invoke(
                "check_doctor_availability",
                {"doctor": doctors[idx % len(doctors)], "date": "tomorrow" if idx < 18 else ""},
                f"l-{idx}",
            )
            choices = avail.get("slots") or avail.get("alternatives") or []
            if not choices:
                return (time.perf_counter() - t0) * 1000.0, True
            slot_id = choices[idx % len(choices)]["slot_id"]
            q = c.invoke("book_appointment", {"slot_id": slot_id}, f"b-{idx}")
            if q.get("error") == "CONFIRM_SLOT":
                c.assistant(q["question"])
                c.user("yes")
                res = c.invoke("book_appointment", {"slot_id": slot_id}, f"b-{idx}")
                ok = "receipt" in res or res.get("error") == "SLOT_UNAVAILABLE"
            else:
                ok = q.get("error") == "SLOT_UNAVAILABLE"
            return (time.perf_counter() - t0) * 1000.0, ok

        t_start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=8) as pool:
            for dt, ok in pool.map(session_job, range(40)):
                latencies.append(dt)
                successes += int(ok)
        wall = time.perf_counter() - t_start
    finally:
        pg.close()

    latencies.sort()
    p50 = latencies[len(latencies) // 2]
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
    p99 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.99))]
    return {
        "workload": "simulated_voice_sessions_pg16",
        "sessions": 40,
        "workers": 8,
        "handled_cleanly": successes,
        "sessions_per_sec": round(40 / wall, 2),
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "p99_ms": round(p99, 2),
    }


def collect_docker_stats() -> list[dict[str, str]]:
    raw = subprocess.check_output(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
        text=True,
    )
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def main() -> int:
    pg_user = os.getenv("ASTER_PG_USER", "aster")
    pg_pw = os.getenv("ASTER_PG_PASSWORD", "aster_local_dev_pw")
    pg_db = os.getenv("ASTER_PG_DB", "aster")
    pg_port = os.getenv("ASTER_PG_HOST_PORT", "15437")
    pg_base = f"postgres://{pg_user}:{pg_pw}@127.0.0.1:{pg_port}"

    rep_info = verify_replicas_and_uid()
    rtc_info = verify_webrtc_sticky_routing()
    failover_info = verify_sse_and_db_failover(f"{pg_base}/{pg_db}")
    backup_info = verify_backup_and_restore(pg_user, pg_db, pg_base)
    sim_voice = run_simulated_voice_pg_benchmark(f"{pg_base}/{pg_db}")
    stats = collect_docker_stats()

    out = {
        "replicas": rep_info,
        "webrtc_sticky_routing": rtc_info,
        "sse_and_failover": failover_info,
        "backup_restore": backup_info,
        "simulated_voice_pg_benchmark": sim_voice,
        "container_stats": stats,
    }
    Path("docs/qa/a4-stack-probe.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
