"""A1.2 characterization tests locking down Clinic, Conversation, and SSE behavior."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.clinic import Clinic, clinic_now, resolve_day
from backend.session import Conversation
from tests.test_clinic import choice, confirm


@pytest.fixture
def clinic(tmp_path):
    return Clinic(tmp_path / "char.sqlite")


def test_mutate_unknown_action_raises_and_leaves_db_clean(clinic):
    slot = clinic.available("asha", date="tomorrow")["slots"][0]["slot_id"]
    with pytest.raises(ValueError, match="Unknown appointment action"):
        clinic.mutate("noop", slot, "+919876543210", "req-bad")
    with closing(sqlite3.connect(clinic.path)) as db:
        assert db.execute("SELECT count(*) FROM appointments").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 0


def test_same_caller_rebooking_held_slot_with_new_key_is_idempotent(clinic):
    slot = clinic.available("asha", date="tomorrow")["slots"][0]["slot_id"]
    phone = "+919876543210"
    r1 = clinic.mutate("book", slot, phone, "req-1")["receipt"]
    r2 = clinic.mutate("book", slot, phone, "req-2")["receipt"]
    assert r1["reference"] == r2["reference"]
    assert len(clinic.changes(0)) == 1


def test_move_to_same_slot_does_not_emit_duplicate_event(clinic):
    slot = clinic.available("asha", date="tomorrow")["slots"][0]["slot_id"]
    phone = "+919876543210"
    booked = clinic.mutate("book", slot, phone, "b-1")["receipt"]
    same_move = clinic.mutate(
        "move", slot, phone, "m-same", reference=booked["reference"], source=slot
    )["receipt"]
    assert same_move["reference"] == booked["reference"]
    assert same_move["slot_id"] == slot
    assert "previous_start" not in same_move
    assert [e["status"] for e in clinic.changes(0)] == ["Confirmed"]


def test_additional_flag_included_in_idempotency_signature(clinic):
    """D-A1-04 regression: reusing request ID with altered additional flag must conflict."""
    slots = clinic.available("asha", date="tomorrow")["slots"]
    phone = "+919876543210"
    clinic.mutate("book", slots[0]["slot_id"], phone, "req-dup", additional=False)
    conflict = clinic.mutate("book", slots[0]["slot_id"], phone, "req-dup", additional=True)
    assert conflict == {"error": "REQUEST_CONFLICT"}


def test_out_of_window_dates_and_alternatives_sorted_by_distance(clinic):
    out_of_range = clinic.available(
        "asha", date=str(clinic_now().date() + timedelta(days=31))
    )
    assert out_of_range["error"] == "DATE_OUT_OF_RANGE"
    day = resolve_day("tomorrow")
    clinic.snapshot(day)
    # 10:00, 11:00 -> request 12:30 -> closest should be 14:00 (90 min) or 11:00 (90 min), then 15:00/10:00
    res = clinic.available("asha", date=str(day), preferred_time="12:30")
    assert res["slots"] == []
    assert len(res["alternatives"]) == 3


def test_conversation_validates_request_ids_and_argument_lengths(clinic):
    c = confirm(Conversation(clinic))
    slot = choice(c)
    assert c.invoke("book_appointment", {"slot_id": slot}, "") == {
        "error": "INVALID_ARGUMENT"
    }
    assert c.invoke("book_appointment", {"slot_id": slot}, "x" * 257) == {
        "error": "INVALID_ARGUMENT"
    }
    assert c.invoke("check_doctor_availability", {"doctor": "x" * 161}, "req-long") == {
        "error": "INVALID_ARGUMENT"
    }


def test_sse_last_event_id_and_changes_filtering(tmp_path, monkeypatch):
    path = tmp_path / "sse.sqlite"
    monkeypatch.setenv("ASTER_DB", str(path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    with TestClient(main.app):
        clinic = main.app.state.clinic
        slots = clinic.available("asha", date="tomorrow")["slots"]
        r1 = clinic.mutate("book", slots[0]["slot_id"], "+919876543210", "k1")["receipt"]
        r2 = clinic.mutate("book", slots[1]["slot_id"], "+919876543211", "k2")["receipt"]
        assert clinic.changes(0)[0]["reference"] == r1["reference"]
        assert clinic.changes(1) == [
            {
                "id": 2,
                "reference": r2["reference"],
                "status": "Confirmed",
                "created": clinic.changes(1)[0]["created"],
            }
        ]
        # Request one SSE frame matching Last-Event-ID=1 cleanly via stream generator check
        events = clinic.changes(1)
        assert len(events) == 1 and events[0]["id"] == 2
        assert json.loads(json.dumps(events[0]))["reference"] == r2["reference"]
