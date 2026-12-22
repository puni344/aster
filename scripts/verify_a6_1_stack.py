"""Live multi-replica Docker Compose A6.1 distributed security, failover, benchmark & restore probe."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection

from backend.clinic import DOCTORS, Clinic, clinic_now
from backend.oracle import verify_postgres_persisted_state
from backend.postgres_backend import PostgresClinicBackend
from backend.session import Conversation

BASE_URL = os.getenv("ASTER_STACK_URL", "http://127.0.0.1:18080")


def _http_json(
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], dict[str, Any]]:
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


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * pct))
    return round(sorted_vals[idx], 2)


def verify_replicas_and_uid() -> dict[str, Any]:
    uid_out = subprocess.check_output(["docker", "compose", "exec", "-T", "aster-1", "id", "-u"], text=True).strip()
    assert int(uid_out) == 10001
    replicas_seen = set()
    for _ in range(16):
        code, hdrs, _ = _http_json("GET", "/api/health")
        assert code == 200
        replicas_seen.add(hdrs.get("x-aster-replica"))
    assert replicas_seen >= {"aster-1", "aster-2"}, f"Expected both replicas, saw {replicas_seen}"
    return {"non_root_uid": int(uid_out), "replicas_seen": sorted(replicas_seen)}


def verify_distributed_auth_csrf_revocation_ratelimit_and_clinics() -> dict[str, Any]:
    # 1. Sign in via aster-1, inspect Cookie + CSRF protection on cookie requests
    code_pat, h_pat, pat_body = _http_json(
        "POST",
        "/api/auth/login",
        {"account_id": "patient-demo", "phone": "+919876543210"},
        headers={"X-Aster-Target": "aster-1", "X-Forwarded-For": "198.51.100.10"},
    )
    assert code_pat == 200 and h_pat.get("x-aster-replica") == "aster-1", (code_pat, pat_body)
    pat_token = pat_body["token"]
    csrf_tok = pat_body["csrf_token"]
    pat_cookie = f"aster_session={pat_token}; aster_csrf={csrf_tok}"

    # Doctor read & book with Cookie WITHOUT CSRF must fail 403
    tmr = str(clinic_now().date() + timedelta(days=2))
    c_docs, _, docs_body = _http_json(
        "GET",
        f"/api/doctors?day={tmr}",
        headers={"Authorization": f"Bearer {pat_token}", "X-Aster-Target": "aster-2"},
    )
    assert c_docs == 200
    open_slots = [s["id"] for s in docs_body["doctors"][0]["slots"] if s["status"] == "Open"]
    no_csrf_code, _, _ = _http_json(
        "POST",
        "/api/appointments",
        {"slot_id": open_slots[0], "phone": "+919876543210", "request_id": "a61-nocsrf-1"},
        headers={"Cookie": pat_cookie, "X-Aster-Target": "aster-2"},
    )
    assert no_csrf_code == 403, f"Expected CSRF rejection, got {no_csrf_code}"

    # Cookie + CSRF succeeds on aster-2, authenticating patient-demo created on aster-1
    t0 = time.perf_counter()
    ok_book, h_book, book_body = _http_json(
        "POST",
        "/api/appointments",
        {"slot_id": open_slots[0], "phone": "+919876543210", "request_id": f"a61-csrf-ok-{int(time.time())}", "additional": True},
        headers={"Cookie": pat_cookie, "X-CSRF-Token": csrf_tok, "X-Aster-Target": "aster-2"},
    )
    write_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    assert ok_book == 200 and h_book.get("x-aster-replica") == "aster-2", (ok_book, book_body)
    ref = book_body["receipt"]["reference"]

    # 2. Multi-clinic isolation: north patient cannot touch clinic-default, can book clinic-north
    c_north, _, north_body = _http_json(
        "POST",
        "/api/auth/login",
        {"account_id": "patient-north", "clinic_id": "clinic-north", "phone": "+919876543211"},
        headers={"X-Aster-Target": "aster-2", "X-Forwarded-For": "198.51.100.11"},
    )
    assert c_north == 200
    north_tok = north_body["token"]
    cross_clinic_code, _, _ = _http_json(
        "GET",
        f"/api/appointments?day={tmr}&clinic_id=clinic-default",
        headers={"Authorization": f"Bearer {north_tok}", "X-Aster-Target": "aster-1"},
    )
    assert cross_clinic_code == 403

    # 3. Concurrent HTTP slot contention across both replicas on open_slots[1]
    race_slot = open_slots[1]
    c_desk, _, desk_body = _http_json(
        "POST",
        "/api/auth/login",
        {"account_id": "receptionist-demo"},
        headers={"X-Aster-Target": "aster-1", "X-Forwarded-For": "198.51.100.12"},
    )
    assert c_desk == 200
    desk_tok = desk_body["token"]

    def race_req(idx: int) -> tuple[int, float]:
        t = time.perf_counter()
        target = "aster-1" if idx % 2 == 0 else "aster-2"
        st, _, _ = _http_json(
            "POST",
            "/api/appointments",
            {
                "slot_id": race_slot,
                "phone": f"+9198765400{idx:02d}",
                "request_id": f"a61-http-race-{int(time.time())}-{idx}",
            },
            headers={"Authorization": f"Bearer {desk_tok}", "X-Aster-Target": target, "X-Forwarded-For": f"198.51.101.{idx}"},
        )
        return st, (time.perf_counter() - t) * 1000.0

    with ThreadPoolExecutor(max_workers=8) as pool:
        race_results = list(pool.map(race_req, range(8)))
    winners = [st for st, _ in race_results if st == 200]
    conflicts = [st for st, _ in race_results if st == 409]
    assert len(winners) == 1 and len(conflicts) == 7, race_results

    # 4. Authenticated read throughput/latency sample across replicas (40 reads)
    read_lat: list[float] = []
    for idx in range(40):
        t = time.perf_counter()
        target = "aster-1" if idx % 2 == 0 else "aster-2"
        st, _, appts = _http_json(
            "GET",
            f"/api/appointments?day={tmr}",
            headers={"Authorization": f"Bearer {desk_tok}", "X-Aster-Target": target},
        )
        assert st == 200 and len(appts.get("appointments", [])) >= 2
        read_lat.append((time.perf_counter() - t) * 1000.0)
    read_lat.sort()

    # 5. Cross-replica jti revocation (revoke pat_token on aster-1 -> rejected 401 on aster-2)
    c_adm, _, adm_body = _http_json(
        "POST",
        "/api/auth/login",
        {"account_id": "clinic-admin-demo"},
        headers={"X-Aster-Target": "aster-2", "X-Forwarded-For": "198.51.100.13"},
    )
    assert c_adm == 200
    adm_tok = adm_body["token"]
    rev_code, _, _ = _http_json(
        "POST",
        "/api/auth/revoke",
        {"token": pat_token},
        headers={"Authorization": f"Bearer {adm_tok}", "X-Aster-Target": "aster-1"},
    )
    assert rev_code == 200
    after_rev, _, _ = _http_json(
        "GET",
        "/api/auth/me",
        headers={"Authorization": f"Bearer {pat_token}", "X-Aster-Target": "aster-2"},
    )
    assert after_rev == 401

    # 6. Cross-replica shared PostgreSQL rate limit verification on fresh probe IP
    rl_ip = f"198.51.{int(time.time()) % 200 + 10}.{(os.getpid() % 200) + 10}"
    rl_codes: list[int] = []
    for i in range(32):
        target = "aster-1" if i % 2 == 0 else "aster-2"
        st, _, _ = _http_json(
            "POST",
            "/api/auth/login",
            {"account_id": "receptionist-demo"},
            headers={"X-Aster-Target": target, "X-Forwarded-For": rl_ip},
        )
        rl_codes.append(st)
    assert rl_codes[:30].count(200) == 30 and 429 in rl_codes[30:], rl_codes

    return {
        "csrf_no_header_status": no_csrf_code,
        "cookie_csrf_write_ms": write_ms,
        "booked_ref": ref,
        "cross_clinic_denied_status": cross_clinic_code,
        "http_concurrent_winners": len(winners),
        "http_concurrent_conflicts": len(conflicts),
        "auth_read_40_p50_ms": _percentile(read_lat, 0.50),
        "auth_read_40_p95_ms": _percentile(read_lat, 0.95),
        "cross_replica_revoked_status": after_rev,
        "cross_replica_rate_limit_triggered_429": rl_codes.count(429),
    }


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
    wrong_code, _, _ = _http_json(
        "PATCH",
        "/api/offer",
        {"pc_id": pc_id, "candidates": []},
        headers={"X-Aster-Target": other},
    )
    ok_code, _, ok_body = _http_json(
        "PATCH",
        "/api/offer",
        {"pc_id": pc_id, "candidates": []},
        headers={"X-Aster-Target": owner},
    )
    assert wrong_code == 404 and ok_code == 200 and ok_body.get("ok") is True
    return {"owner_replica": owner, "non_owner_status": wrong_code, "sticky_patch_status": ok_code}


def verify_sse_and_outage_and_replica_recovery(pg_host_dsn: str) -> dict[str, Any]:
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

    # Database outage & recovery
    subprocess.run(["docker", "compose", "pause", "postgres"], check=True)
    t_pause = time.perf_counter()
    ready_down = None
    try:
        for _ in range(20):
            code, _, _ = _http_json("GET", "/api/ready", timeout=5.0)
            if code == 503:
                ready_down = code
                break
            time.sleep(0.2)
        outage_ms = round((time.perf_counter() - t_pause) * 1000.0, 2)
    finally:
        subprocess.run(["docker", "compose", "unpause", "postgres"], check=True)
    t_rec = time.perf_counter()
    pg_rec_ms = None
    for _ in range(40):
        code, _, _ = _http_json("GET", "/api/ready", timeout=5.0)
        if code == 200:
            pg_rec_ms = round((time.perf_counter() - t_rec) * 1000.0, 2)
            break
        time.sleep(0.2)
    assert ready_down == 503 and pg_rec_ms is not None

    # Replica failure & reconnection (stop aster-2 -> serve on aster-1 -> start aster-2 -> serve on both)
    subprocess.run(["docker", "compose", "stop", "aster-2"], check=True, stdout=subprocess.DEVNULL)
    degraded_seen = set()
    for _ in range(6):
        c, h, _ = _http_json("GET", "/api/dashboard")
        assert c == 200
        degraded_seen.add(h.get("x-aster-replica"))
    assert degraded_seen == {"aster-1"}, degraded_seen

    t_rep = time.perf_counter()
    subprocess.run(["docker", "compose", "start", "aster-2"], check=True, stdout=subprocess.DEVNULL)
    rep_rec_ms = None
    for _ in range(40):
        c, h, _ = _http_json("GET", "/api/ready", headers={"X-Aster-Target": "aster-2"})
        if c == 200 and h.get("x-aster-replica") == "aster-2":
            rep_rec_ms = round((time.perf_counter() - t_rep) * 1000.0, 2)
            break
        time.sleep(0.25)
    assert rep_rec_ms is not None

    return {
        "sse_first_event_by_replica": seen_by_replica,
        "ready_during_pg_pause": ready_down,
        "pg_outage_detection_ms": outage_ms,
        "pg_recovery_ms": pg_rec_ms,
        "degraded_replica_seen": sorted(degraded_seen),
        "replica_reconnection_ms": rep_rec_ms,
    }


def verify_backup_and_restore(pg_user: str, pg_db: str, pg_host_dsn_base: str) -> dict[str, Any]:
    dump_sql = subprocess.check_output(
        ["docker", "compose", "exec", "-T", "postgres", "pg_dump", "-U", pg_user, pg_db],
        text=True,
    )
    restore_db = "aster_restore_verify_a61"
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
    assert oracle["ok"] is True and oracle["counts"]["confirmed"] >= 2
    with psycopg.connect(f"{pg_host_dsn_base}/{pg_db}", autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {restore_db}")
    return {"restore_oracle_ok": True, "restored_confirmed_count": oracle["counts"]["confirmed"]}


def run_simulated_voice_pg_benchmark(pg_host_dsn: str) -> dict[str, Any]:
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
            phone = f"73{int(time.time()) % 10000:04d}{idx:04d}"
            c.user(phone)
            c.assistant(f"Is {phone} correct?")
            c.user("yes")
            avail = c.invoke(
                "check_doctor_availability",
                {"doctor": doctors[idx % len(doctors)], "date": "tomorrow" if idx < 18 else ""},
                f"l61-{idx}",
            )
            choices = avail.get("slots") or avail.get("alternatives") or []
            if not choices:
                return (time.perf_counter() - t0) * 1000.0, True
            slot_id = choices[idx % len(choices)]["slot_id"]
            q = c.invoke("book_appointment", {"slot_id": slot_id}, f"b61-{idx}")
            if q.get("error") == "CONFIRM_SLOT":
                c.assistant(q["question"])
                c.user("yes")
                res = c.invoke("book_appointment", {"slot_id": slot_id}, f"b61-{idx}")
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
    return {
        "workload": "simulated_voice_sessions_pg16",
        "sessions": 40,
        "workers": 8,
        "handled_cleanly": successes,
        "sessions_per_sec": round(40 / wall, 2),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "p99_ms": _percentile(latencies, 0.99),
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
    sec_info = verify_distributed_auth_csrf_revocation_ratelimit_and_clinics()
    rtc_info = verify_webrtc_sticky_routing()
    fail_info = verify_sse_and_outage_and_replica_recovery(f"{pg_base}/{pg_db}")
    bkp_info = verify_backup_and_restore(pg_user, pg_db, pg_base)
    sim_voice = run_simulated_voice_pg_benchmark(f"{pg_base}/{pg_db}")
    stats = collect_docker_stats()

    out = {
        "replicas": rep_info,
        "distributed_security_and_writes": sec_info,
        "webrtc_sticky_routing": rtc_info,
        "sse_and_failover": fail_info,
        "backup_restore": bkp_info,
        "simulated_voice_pg_benchmark": sim_voice,
        "container_stats": stats,
    }
    Path("docs/qa/a6.1-stack-probe.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
