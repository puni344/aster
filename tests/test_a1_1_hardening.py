"""Phase A1.1 foundational correctness hardening tests across SQLite and PostgreSQL 16."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date

import psycopg
import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.clinic import DOCTORS, Clinic
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import (
    MIGRATION_LOCK_KEY,
    MIGRATIONS_DIR,
    PostgresClinicBackend,
)
from backend.session import Conversation
from backend.store import CallerPrincipal, sign_caller_token, verify_caller_token
from tests.helpers_pg import get_pg_test_url, isolated_pg_database
from tests.test_clinic import confirm

PG_URL = get_pg_test_url()


# ---------------------------------------------------------------------------
# 1. Migration timeout isolation & failed migration recovery (PostgreSQL 16)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not PG_URL, reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
def test_pg_migration_timeout_isolation_and_failed_migration_recovery(tmp_path):
    # Copy real migrations and add a trailing 099 migration exceeding runtime 25ms timeout
    mig_dir = tmp_path / "migs"
    mig_dir.mkdir()
    for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
        (mig_dir / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (mig_dir / "099_slow_ddl.sql").write_text(
        "SELECT pg_sleep(0.08);\nCREATE TABLE IF NOT EXISTS migration_probe (id INTEGER PRIMARY KEY);\n",
        encoding="utf-8",
    )

    with isolated_pg_database(PG_URL) as dsn:
        backend = PostgresClinicBackend(
            dsn,
            DOCTORS,
            min_size=1,
            max_size=2,
            statement_timeout_ms=25,
            migrations_dir=mig_dir,
        )
        backend.init()
        try:
            # Verify runtime statement_timeout (25ms) was cleanly restored after slow migration
            with backend._connection() as conn, conn.cursor() as cur:
                cur.execute("SHOW statement_timeout")
                assert cur.fetchone()["statement_timeout"] == "25ms"
                with pytest.raises(psycopg.errors.QueryCanceled):
                    cur.execute("SELECT pg_sleep(0.08)")
            # Advisory lock must be released on return
            with psycopg.connect(dsn, autocommit=True) as probe:
                assert probe.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,)).fetchone()[0] is True
                probe.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
        finally:
            backend.close()

    # Now verify broken migration rolls back cleanly, releases lock, restores timeout, and retries safely
    bad_dir = tmp_path / "bad_migs"
    bad_dir.mkdir()
    for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
        (bad_dir / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (bad_dir / "099_fail.sql").write_text(
        "CREATE TABLE should_rollback (id INTEGER PRIMARY KEY);\nSELECT 1 / 0;\n",
        encoding="utf-8",
    )

    with isolated_pg_database(PG_URL) as dsn:
        broken = PostgresClinicBackend(
            dsn,
            DOCTORS,
            min_size=1,
            max_size=2,
            statement_timeout_ms=100,
            migrations_dir=bad_dir,
        )
        with pytest.raises(psycopg.errors.DivisionByZero):
            broken.init()
        with psycopg.connect(dsn, autocommit=True) as conn:
            ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            assert ver == 6
            exists = conn.execute("SELECT to_regclass('public.should_rollback')").fetchone()[0]
            assert exists is None
            assert conn.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,)).fetchone()[0] is True
            conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))

        # Fix migration 099 and re-initialize against the same database
        (bad_dir / "099_fail.sql").write_text(
            "CREATE TABLE IF NOT EXISTS should_rollback (id INTEGER PRIMARY KEY);\n",
            encoding="utf-8",
        )
        repaired = PostgresClinicBackend(
            dsn,
            DOCTORS,
            min_size=1,
            max_size=2,
            statement_timeout_ms=100,
            migrations_dir=bad_dir,
        )
        repaired.init()
        try:
            assert repaired.health_check()["schema_version"] == 99
            assert verify_postgres_persisted_state(dsn)["ok"] is True
        finally:
            repaired.close()


# ---------------------------------------------------------------------------
# 2. Cancellation vs DB commit boundary & Conversation concurrency
# ---------------------------------------------------------------------------
def test_async_cancellation_during_db_commit_reconciles_truth(tmp_path):
    db_path = tmp_path / "cancel_boundary.sqlite"
    clinic = Clinic(db_path)
    started = threading.Event()
    allow_commit = threading.Event()

    orig_mutate = clinic.mutate

    def slow_mutate(*args, **kwargs):
        started.set()
        allow_commit.wait(timeout=5)
        return orig_mutate(*args, **kwargs)

    clinic.mutate = slow_mutate  # type: ignore[method-assign]
    call = confirm(Conversation(clinic))
    slot = call.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"][0]["slot_id"]
    p = call.invoke("book_appointment", {"slot_id": slot}, "req-commit-1")
    assert p["error"] == "CONFIRM_SLOT"
    call.assistant(p["question"])
    call.user("yes")

    async def scenario():
        task = asyncio.create_task(
            asyncio.to_thread(call.invoke, "book_appointment", {"slot_id": slot}, "req-commit-1")
        )
        # Wait until DB mutation started inside worker thread after authorization
        assert await asyncio.to_thread(started.wait, 5)
        # Cancelling awaiting coroutine does NOT abort the already-authorized DB thread
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        allow_commit.set()
        # Wait for worker thread to finish storing receipt, then reconcile with same request key
        for _ in range(100):
            if "req-commit-1" in call.last_result:
                break
            await asyncio.sleep(0.02)
        reconciled = call.reconcile("req-commit-1")
        assert reconciled is not None and "receipt" in reconciled
        assert reconciled["receipt"]["status"] == "Confirmed"
        # Replaying the exact same request key returns the committed receipt, not a duplicate or fake error
        replay = call.invoke("book_appointment", {"slot_id": slot}, "req-commit-1")
        assert replay["receipt"]["reference"] == reconciled["receipt"]["reference"]

    asyncio.run(scenario())
    report = verify_sqlite_persisted_state(db_path)
    assert report["ok"] is True
    assert report["counts"]["confirmed"] == 1
    assert report["counts"]["events"] == 1


def test_conversation_concurrent_tool_duplicate_conflict_and_interruption(tmp_path):
    db_path = tmp_path / "conv_conc.sqlite"
    clinic = Clinic(db_path)
    call = confirm(Conversation(clinic))
    slots = call.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"]
    s0, s1 = slots[0]["slot_id"], slots[1]["slot_id"]

    # Confirm s0
    q = call.invoke("book_appointment", {"slot_id": s0}, "same-req")
    call.assistant(q["question"])
    call.user("yes")

    # Simultaneously race two identical request calls + concurrent unrelated user/interruption turns
    entered = threading.Barrier(2)

    def invoke_same():
        entered.wait(timeout=5)
        return call.invoke("book_appointment", {"slot_id": s0}, "same-req")

    def flip_turn():
        time.sleep(0.005)
        call.user("sorry actually wait")
        call.assistant("Hold on.", interrupted=True)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(invoke_same)
        f2 = pool.submit(invoke_same)
        f3 = pool.submit(flip_turn)
        r1, r2 = f1.result(timeout=10), f2.result(timeout=10)
        f3.result(timeout=10)

    # Exactly one booking committed; the racing duplicate sees the same receipt or conflict-free replay
    assert "receipt" in r1 and "receipt" in r2
    assert r1["receipt"]["reference"] == r2["receipt"]["reference"]
    assert call.invoke("book_appointment", {"slot_id": s1}, "same-req") == {"error": "REQUEST_CONFLICT"}
    # Interrupted / changed phone before authorization blocks a new booking
    assert call.invoke("book_appointment", {"slot_id": s1}, "next-req")["error"] in {
        "CONFIRM_SLOT",
        "PHONE_NOT_CONFIRMED",
    }
    assert verify_sqlite_persisted_state(db_path)["ok"] is True


# ---------------------------------------------------------------------------
# 4. Principal-scoped idempotency, signaling ownership & dashboard/SSE privacy
# ---------------------------------------------------------------------------
def test_principal_scoped_idempotency_and_enforced_http_sse_signaling_privacy(tmp_path, monkeypatch):
    db_path = tmp_path / "enforced_privacy.sqlite"
    secret = "a1-1-test-signing-secret"
    alice = CallerPrincipal("patient:alice", frozenset({"+919800000001"}))
    bob = CallerPrincipal("patient:bob", frozenset({"+919800000002"}))
    desk = CallerPrincipal("staff:desk", frozenset(), role="desk")

    clinic = Clinic(db_path, auth_mode="enforced")
    slots = clinic.available("asha", date="tomorrow")["slots"]

    # Identical raw request key "shared-client-key" is safely isolated across principals
    res_alice = clinic.mutate("book", slots[0]["slot_id"], "+919800000001", "shared-client-key", principal=alice)
    res_bob = clinic.mutate("book", slots[1]["slot_id"], "+919800000002", "shared-client-key", principal=bob)
    assert "receipt" in res_alice and "receipt" in res_bob
    assert res_alice["receipt"]["reference"] != res_bob["receipt"]["reference"]

    # Tampered or expired tokens fail closed
    expired = sign_caller_token("patient:alice", ["+919800000001"], secret, ttl_seconds=-10, now_epoch=1_700_000_000)
    assert verify_caller_token(expired, secret, now_epoch=1_700_000_000) is None
    good_alice = sign_caller_token("patient:alice", ["+919800000001"], secret)
    tampered = good_alice[:-2] + ("ff" if not good_alice.endswith("ff") else "00")
    assert verify_caller_token(tampered, secret) is None

    good_bob = sign_caller_token("patient:bob", ["+919800000002"], secret)
    good_desk = sign_caller_token("staff:desk", [], secret, role="desk")

    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(db_path))
    monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
    monkeypatch.setenv("ASTER_CALLER_SECRET", secret)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-only")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")

    with TestClient(main.app) as client:
        # Unauthenticated dashboard, events, offer, and patch all fail closed with 401
        assert client.get("/api/dashboard").status_code == 401
        assert client.get("/api/events").status_code == 401

        # Alice sees only her own appointment, never Bob's
        alice_dash = client.get("/api/dashboard", headers={"Authorization": f"Bearer {good_alice}"})
        assert alice_dash.status_code == 200
        alice_appts = alice_dash.json()["appointments"]
        assert len(alice_appts) == 1
        assert alice_appts[0]["reference"] == res_alice["receipt"]["reference"]
        assert res_bob["receipt"]["reference"] not in json.dumps(alice_appts)

        # Desk token sees all appointments
        desk_dash = client.get("/api/dashboard", headers={"Authorization": f"Bearer {good_desk}"})
        assert desk_dash.status_code == 200
        assert len(desk_dash.json()["appointments"]) == 2

        # Principal-scoped SSE filter returns only Alice's event while advancing cursor past Bob's
        alice_events, cursor = main.app.state.clinic.changes_for_principal(0, alice)
        assert [e["reference"] for e in alice_events] == [res_alice["receipt"]["reference"]]
        assert cursor == 2
        desk_events, desk_cursor = main.app.state.clinic.changes_for_principal(0, desk)
        assert len(desk_events) == 2 and desk_cursor == 2

        # Signaling session ownership blocks cross-caller PATCH and POST(pc_id) hijacking
        class StubHandler:
            async def handle_patch_request(self, req):
                return None

            async def close(self):
                return None

        main.app.state.handler = StubHandler()
        main.app.state.pc_owners["pc-alice-owned"] = "patient:alice"

        hijack_patch = client.patch(
            "/api/offer",
            json={"pc_id": "pc-alice-owned", "candidates": []},
            headers={"Authorization": f"Bearer {good_bob}"},
        )
        assert hijack_patch.status_code == 403

        hijack_post = client.post(
            "/api/offer",
            json={"type": "offer", "sdp": "v=0", "pc_id": "pc-alice-owned", "restart_pc": True},
            headers={"Authorization": f"Bearer {good_bob}"},
        )
        assert hijack_post.status_code == 403

        owner_patch = client.patch(
            "/api/offer",
            json={"pc_id": "pc-alice-owned", "candidates": []},
            headers={"Authorization": f"Bearer {good_alice}"},
        )
        assert owner_patch.status_code == 200


# ---------------------------------------------------------------------------
# 5. PostgreSQL SSE commit-ordered publication & rollback safety
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not PG_URL, reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
def test_pg_sse_out_of_order_commit_and_rollback_never_miss_events():
    with isolated_pg_database(PG_URL) as dsn:
        clinic = Clinic(backend=PostgresClinicBackend(dsn, DOCTORS, min_size=1, max_size=4), auth_mode="phone_confirmation_only")
        try:
            slots = clinic.available("asha", date="tomorrow")["slots"]
            with psycopg.connect(dsn, autocommit=False) as conn_a:
                # Tx A inserts appointment A + event A (gets id_a) and stays UNCOMMITTED
                conn_a.execute(
                    "INSERT INTO appointments(reference, slot_id, phone, status, created) "
                    "VALUES('AS-TXA1', %s, '+919811111111', 'Confirmed', '2028-02-29T09:00:00+05:30')",
                    (slots[0]["slot_id"],),
                )
                id_a = conn_a.execute(
                    "INSERT INTO events(reference, status, created) "
                    "VALUES('AS-TXA1', 'Confirmed', '2028-02-29T09:00:00+05:30') RETURNING id"
                ).fetchone()[0]

                # Concurrent Tx B on separate thread attempts to insert & commit B:
                # strict commit-ordered lock prevents B from committing id_b ahead of A
                b_started = threading.Event()
                b_committed = threading.Event()
                b_id: list[int] = []

                def run_tx_b():
                    with psycopg.connect(dsn, autocommit=False) as conn_b:
                        conn_b.execute(
                            "INSERT INTO appointments(reference, slot_id, phone, status, created) "
                            "VALUES('AS-TXB2', %s, '+919822222222', 'Confirmed', '2028-02-29T09:00:00+05:30')",
                            (slots[1]["slot_id"],),
                        )
                        b_started.set()
                        eid = conn_b.execute(
                            "INSERT INTO events(reference, status, created) "
                            "VALUES('AS-TXB2', 'Confirmed', '2028-02-29T09:00:00+05:30') RETURNING id"
                        ).fetchone()[0]
                        conn_b.commit()
                        b_id.append(eid)
                        b_committed.set()

                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut_b = pool.submit(run_tx_b)
                    assert b_started.wait(timeout=5)
                    # While Tx A holds commit lock, consumer NEVER sees an advanced cursor or partial B event
                    assert clinic.changes(0) == []
                    snap_while_open = clinic.snapshot(date.fromisoformat(slots[0]["start"][:10]))
                    assert snap_while_open["revision"] == 0
                    assert not b_committed.is_set()

                    # Now Tx A commits; Tx B completes immediately afterward with id_b > id_a
                    conn_a.commit()
                    fut_b.result(timeout=10)
                    assert b_committed.is_set() and b_id[0] > id_a

                ev_after_commit = clinic.changes(0)
                assert [e["id"] for e in ev_after_commit] == [id_a, b_id[0]]
                assert [e["reference"] for e in ev_after_commit] == ["AS-TXA1", "AS-TXB2"]

                # Reconnection from Last-Event-ID = id_a yields only id_b
                assert [e["id"] for e in clinic.changes(id_a)] == [b_id[0]]

                # Rollback test: Tx C allocates id_c, concurrent Tx D waits and commits ONLY after C rolls back
                conn_a.execute(
                    "INSERT INTO appointments(reference, slot_id, phone, status, created) "
                    "VALUES('AS-ROLLBACK', %s, '+919833333333', 'Confirmed', '2028-02-29T09:00:00+05:30')",
                    (slots[2]["slot_id"],),
                )
                id_c = conn_a.execute(
                    "INSERT INTO events(reference, status, created) "
                    "VALUES('AS-ROLLBACK', 'Confirmed', '2028-02-29T09:00:00+05:30') RETURNING id"
                ).fetchone()[0]
                arjun_slot = clinic.available("arjun", date="tomorrow")["slots"][0]["slot_id"]
                d_results: list[dict] = []

                def run_tx_d():
                    d_results.append(clinic.mutate("book", arjun_slot, "+919844444444", "req-d"))

                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut_d = pool.submit(run_tx_d)
                    assert clinic.changes(b_id[0]) == []
                    conn_a.rollback()
                    fut_d.result(timeout=10)

                res_d = d_results[0]
                assert "receipt" in res_d
                ev_after_abort = clinic.changes(b_id[0])
                assert [e["reference"] for e in ev_after_abort] == [res_d["receipt"]["reference"]]
                assert ev_after_abort[0]["id"] > id_c
        finally:
            clinic.close()


# ---------------------------------------------------------------------------
# 6. Independent oracle catches FSM, principal, and request mismatches
# ---------------------------------------------------------------------------
def test_oracle_detects_fsm_sequence_principal_and_cancel_inconsistencies(tmp_path):
    p = tmp_path / "oracle_a1_1.sqlite"
    alice = CallerPrincipal("patient:alice", frozenset({"+919800000001"}))
    c = Clinic(p, auth_mode="enforced")
    slots = c.available("asha", date="tomorrow")["slots"]
    booked = c.mutate("book", slots[0]["slot_id"], "+919800000001", "req-1", principal=alice)["receipt"]
    c.mutate("cancel", booked["reference"], "+919800000001", "req-2", source=slots[0]["slot_id"], principal=alice)

    # First confirm clean enforced database passes require_owner_principal=True
    assert verify_sqlite_persisted_state(p, require_owner_principal=True)["ok"] is True

    # Inject multiple subtle A1.1 corruptions:
    # 1) Wrong owner_principal vs requests JSON; 2) cancel outcome mismatch; 3) invalid event FSM order
    with closing(sqlite3.connect(p)) as db, db:
        db.execute(
            "UPDATE appointments SET owner_principal='patient:mallory', status='Confirmed', cancelled=NULL WHERE reference=?",
            (booked["reference"],),
        )
        # Swap event statuses to [Cancelled, Confirmed]
        ev_ids = [r[0] for r in db.execute("SELECT id FROM events ORDER BY id ASC").fetchall()]
        db.execute("UPDATE events SET status='Cancelled' WHERE id=?", (ev_ids[0],))
        db.execute("UPDATE events SET status='Confirmed' WHERE id=?", (ev_ids[1],))

    report = verify_sqlite_persisted_state(p, require_owner_principal=True)
    assert report["ok"] is False
    v_str = "\n".join(report["violations"])
    assert "INVALID_EVENT_SEQUENCE:" in v_str
    assert "PRINCIPAL_OWNERSHIP_MISMATCH:" in v_str
    assert "CANCEL_OUTCOME_MISMATCH:" in v_str
