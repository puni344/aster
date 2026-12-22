"""Regression tests for bugs & prompt findings uncovered during live Gemini evaluation (A6.2)."""

from datetime import datetime
from types import SimpleNamespace

from backend import clinic as domain
from backend.clinic import Clinic
from backend.prompts import DEFAULT_PROMPT_VERSION, PROMPT_REGISTRY, get_system_prompt
from backend.session import Conversation
from backend.voice import SPECS


def test_a62_wrapped_slot_and_cancel_confirmation_still_arm_challenge(tmp_path):
    orig = domain.clinic_now
    domain.clinic_now = lambda: datetime(2028, 2, 28, 10, 2, tzinfo=domain.ZONE)
    try:
        clinic = Clinic(tmp_path / "clinic.sqlite")
        conv = Conversation(clinic)
        conv.user("My mobile number is 9876543210")
        conv.assistant("Let me read that back: 9 8 7 6 5 4 3 2 1 0. Is that correct?")
        conv.user("Yes, that is correct.")
        assert conv.phone == "+919876543210"

        avail = conv.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "req-avail")
        slot_id = avail["slots"][0]["slot_id"]

        gate = conv.invoke("book_appointment", {"slot_id": slot_id}, "req-book-1")
        assert gate["error"] == "CONFIRM_SLOT"
        server_q = gate["question"]

        # Unrelated chatter without the server question must NOT arm slot consent.
        conv.assistant("Would you like me to proceed with something else?")
        assert conv.challenge is None

        # Natural Gemini preamble + exact server confirmation question MUST arm slot consent.
        conv.assistant(f"Thank you for confirming your mobile number. {server_q}")
        assert conv.challenge == "slot"

        conv.user("Yes, that is correct.")
        committed = conv.invoke("book_appointment", {"slot_id": slot_id}, "req-book-2")
        assert "receipt" in committed

        # Same resilience for wrapped cancel_appointment confirmation question.
        ref = committed["receipt"]["reference"]
        c_gate = conv.invoke("cancel_appointment", {"reference": ref}, "req-cancel-1")
        assert c_gate["error"] == "CONFIRMATION_REQUIRED"
        conv.assistant(f"Sure, I found your booking. {c_gate['question']} Let me know.")
        assert conv.challenge == "cancel"

        conv.user("Yes, cancel it.")
        cancelled = conv.invoke("cancel_appointment", {"reference": ref}, "req-cancel-2")
        assert cancelled["receipt"]["status"].lower() == "cancelled"
        clinic.close()
    finally:
        domain.clinic_now = orig


def test_a62_prompt_v3_and_tool_schema_guard_phone_as_reference():
    assert DEFAULT_PROMPT_VERSION == "v2"
    v2 = PROMPT_REGISTRY["v2"]
    v3 = PROMPT_REGISTRY["v3"]
    assert v2.sha256 != v3.sha256
    assert "AS-" in get_system_prompt("v3")
    assert "+44" in get_system_prompt("v3")

    ref_descs = {
        name: fields.get("reference", "")
        for name, _, fields, _ in SPECS
        if "reference" in fields
    }
    assert "never" in ref_descs["cancel_appointment"].lower()
    assert "never" in ref_descs["reschedule_appointment"].lower()


def test_a62_invalid_phone_eval_mode_grades_rejection_not_readback():
    from evals.live_eval_suite import _build_plan

    sc = SimpleNamespace(
        scenario_id="B-DEV-017",
        partition="dev",
        category="B",
        family="phone_country",
        title="UK mobile +44 invalid",
        spec={"kind": "phone_normalize", "text": "+44 98765 43210"},
        expected={"normalized": "invalid"},
        metric_group="entity_extraction",
    )
    plan = _build_plan(sc)
    assert plan["eval_mode"] == "phone_entity"
    assert plan["expected_normalized"] == "invalid"
