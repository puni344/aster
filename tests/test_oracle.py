"""A1.6 Independent persisted-state oracle verification on SQLite and PostgreSQL 16."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import psycopg
import pytest

from backend.clinic import DOCTORS, Clinic
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import PostgresClinicBackend
from backend.session import Conversation
from tests.consent import perform
from tests.helpers_pg import get_pg_test_url, isolated_pg_database
from tests.test_clinic import confirm


def test_oracle_accepts_valid_sqlite_multi_step_lifecycle(tmp_path):
    db_path = tmp_path / "oracle_ok.sqlite"
    clinic = Clinic(db_path)
    call = confirm(Conversation(clinic))
    slots = call.invoke(
        "check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1"
    )["slots"]
    booked = perform(call, "book_appointment", {"slot_id": slots[0]["slot_id"]}, "b1")[
        "receipt"
    ]
    call.user("Reschedule my visit")
    moved = perform(
        call,
        "reschedule_appointment",
        {
            "reference": booked["reference"],
            "slot_id": slots[1]["slot_id"],
            "source_slot_id": slots[0]["slot_id"],
        },
        "m1",
    )["receipt"]
    call.user("Cancel my visit")
    q = call.invoke("cancel_appointment", {"reference": moved["reference"]}, "c1-ask")
    call.assistant(q["question"])
    call.user("yes")
    cancelled = call.invoke(
        "cancel_appointment", {"reference": moved["reference"]}, "c1-done"
    )["receipt"]
    assert cancelled["status"] == "Cancelled"
    report = verify_sqlite_persisted_state(db_path)
    assert report["ok"] is True
    assert report["violations"] == []
    assert report["counts"]["appointments"] == 1
    assert report["counts"]["cancelled"] == 1
    assert report["counts"]["events"] == 3


def test_oracle_detects_deliberately_corrupted_sqlite_states(tmp_path):
    # 1) Double-booked slot (index dropped intentionally in disposable copy)
    p1 = tmp_path / "c1.sqlite"
    c1 = Clinic(p1)
    s1 = c1.available("asha", date="tomorrow")["slots"][0]["slot_id"]
    c1.mutate("book", s1, "+919876543210", "r1")
    with closing(sqlite3.connect(p1)) as db, db:
        db.execute("DROP INDEX held_slot")
        db.execute(
            "INSERT INTO appointments(reference, slot_id, phone, owner_principal, status, created, cancelled) "
            "VALUES('AS-DUP1',?,'+919876543211',NULL,'Confirmed','2026-12-12T00:00:00+05:30',NULL)",
            (s1,),
        )
    v1 = verify_sqlite_persisted_state(p1)["violations"]
    assert any(v.startswith(f"DOUBLE_BOOKED_SLOT:{s1}:2") for v in v1)

    # 2) Cancelled appointment missing cancelled timestamp + missing cancel event
    p2 = tmp_path / "c2.sqlite"
    c2 = Clinic(p2)
    s2 = c2.available("asha", date="tomorrow")["slots"][0]["slot_id"]
    ref2 = c2.mutate("book", s2, "+919876543210", "r2")["receipt"]["reference"]
    with closing(sqlite3.connect(p2)) as db, db:
        db.execute("UPDATE appointments SET status='Cancelled', cancelled=NULL WHERE reference=?", (ref2,))
    v2 = verify_sqlite_persisted_state(p2)["violations"]
    assert f"CANCELLED_MISSING_TIMESTAMP:{ref2}" in v2
    assert f"CANCELLED_EVENT_COUNT_MISMATCH:{ref2}:0" in v2

    # 3) Orphan event + corrupt request JSON + confirmed missing event
    p3 = tmp_path / "c3.sqlite"
    c3 = Clinic(p3)
    s3 = c3.available("asha", date="tomorrow")["slots"][0]["slot_id"]
    ref3 = c3.mutate("book", s3, "+919876543210", "r3")["receipt"]["reference"]
    with closing(sqlite3.connect(p3)) as db, db:
        db.execute("INSERT INTO events(reference,status,created) VALUES('AS-GHOST','Confirmed','2026-12-12T00:00:00+05:30')")
        db.execute("UPDATE requests SET result='{not-json' WHERE id='r3'")
        db.execute("DELETE FROM events WHERE reference=?", (ref3,))
    v3 = verify_sqlite_persisted_state(p3)["violations"]
    assert any(v.startswith("ORPHAN_EVENT:") for v in v3)
    assert "CORRUPT_REQUEST_JSON:r3" in v3
    assert f"INVALID_CONFIRMED_EVENT_COUNT:{ref3}:0" in v3

    # 4) Invalid slot FK reference (when FK pragma bypassed by external writer)
    p4 = tmp_path / "c4.sqlite"
    c4 = Clinic(p4)
    c4.available("asha", date="tomorrow")
    with closing(sqlite3.connect(p4)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "INSERT INTO appointments(reference, slot_id, phone, owner_principal, status, created, cancelled) "
            "VALUES('AS-BADSLOT','nonexistent-slot','+919876543210',NULL,'Confirmed','2026-12-12T00:00:00+05:30',NULL)"
        )
    v4 = verify_sqlite_persisted_state(p4)["violations"]
    assert "INVALID_SLOT_REFERENCE:AS-BADSLOT:nonexistent-slot" in v4


PG_URL = get_pg_test_url()


@pytest.mark.skipif(not PG_URL, reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
def test_oracle_pg_valid_and_corrupted_states():
    assert PG_URL is not None
    with isolated_pg_database(PG_URL) as dsn:
        backend = PostgresClinicBackend(dsn, DOCTORS)
        clinic = Clinic(backend=backend)
        try:
            s1 = clinic.available("asha", date="tomorrow")["slots"][0]["slot_id"]
            booked = clinic.mutate("book", s1, "+919876543210", "pg-r1")["receipt"]
            assert verify_postgres_persisted_state(dsn)["ok"] is True

            # DB constraints prevent orphan slot FK directly
            with (
                psycopg.connect(dsn) as conn,
                pytest.raises(psycopg.errors.ForeignKeyViolation),
            ):
                conn.execute(
                    "INSERT INTO appointments VALUES ('AS-BAD','no-slot','+919',NULL,'Confirmed',NOW(),NULL)"
                )

            # Corrupt event transition parity directly to verify PG oracle detection
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute(
                    "UPDATE appointments SET status='Cancelled', cancelled=NULL WHERE reference=%s",
                    (booked["reference"],),
                )
            report = verify_postgres_persisted_state(dsn)
            assert report["ok"] is False
            assert f"CANCELLED_MISSING_TIMESTAMP:{booked['reference']}" in report["violations"]
            assert f"CANCELLED_EVENT_COUNT_MISMATCH:{booked['reference']}:0" in report["violations"]
        finally:
            clinic.close()
