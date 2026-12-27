"""Phase A2 Hypothesis model-based voice lifecycle & conversation state machine."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from backend.clinic import Clinic
from backend.lifecycle import CallState, SessionRegistry, TurnPhase, VoiceTelemetry
from backend.oracle import verify_sqlite_persisted_state
from backend.session import Conversation
from backend.store import CallerPrincipal

PRINCIPALS = [
    CallerPrincipal("patient:alice", frozenset({"+919800000001"})),
    CallerPrincipal("patient:bob", frozenset({"+919800000002"})),
]
PHONES = ["9800000001", "9800000002"]


class VoiceLifecycleMachine(RuleBasedStateMachine):
    """Drives connect, reconnect, transcripts, interrupts, tools, failures, and hangups."""

    def __init__(self):
        super().__init__()
        self._dir = TemporaryDirectory()
        self._db_path = Path(self._dir.name) / "a2_model.sqlite"
        self.clinic = Clinic(self._db_path, auth_mode="enforced")
        self.now = 1000.0
        self.tel = VoiceTelemetry()
        self.reg = SessionRegistry(telemetry=self.tel, reconnect_grace_secs=10.0, clock=lambda: self.now)

        self.slots = [
            s["slot_id"]
            for s in self.clinic.available("asha", date="tomorrow")["slots"][:3]
        ]

        # Active single-session model + reference mirrors
        self.session = None
        self.conv = None
        self.caller_idx = 0
        self.ref_held_slots: dict[str, str] = {}  # slot_id -> reference
        self.ref_turn_min = 0
        self.seq = 0
        self.stale_turn_candidate: int | None = None
        self.pending_booked_slot: str | None = None

    @rule(caller_idx=st.integers(0, 1))
    def connect(self, caller_idx):
        self.now += 0.5
        if self.session is not None:
            return
        self.caller_idx = caller_idx
        pc_id = f"pc-{self.seq}"
        self.seq += 1
        principal = PRINCIPALS[caller_idx]
        self.session = self.reg.create_session(owner_key=principal.subject, pc_id=pc_id)
        self.reg.attach_pc(self.session.session_id, pc_id)
        self.session.transition(CallState.ACTIVE)
        self.conv = Conversation(self.clinic, principal=principal)
        self.ref_turn_min = self.conv.snapshot_turn_id()
        self.pending_booked_slot = None

    @rule(wrong_owner=st.booleans(), stale_gen=st.booleans(), advance_secs=st.floats(0.0, 15.0))
    def reconnect(self, wrong_owner, stale_gen, advance_secs):
        if self.session is None:
            return
        self.now += advance_secs
        elapsed = self.now - self.session.last_activity_mono
        owner = PRINCIPALS[1 - self.caller_idx].subject if wrong_owner else self.session.owner_key
        gen = 0 if stale_gen else self.session.generation
        tag, code, _ = self.reg.validate_offer(
            pc_id=self.session.pc_id,
            owner_key=owner,
            restart_pc=True,
            expected_generation=gen,
        )
        if wrong_owner:
            assert code == 403
        elif stale_gen:
            assert code == 409
        elif elapsed > 10.0:
            assert code == 410
        else:
            assert (tag, code) == ("reuse", 200)
            if self.session.state == CallState.RECONNECTING:
                self.session.transition(CallState.ACTIVE)

    @rule()
    def partial_transcript(self):
        if self.conv is None:
            return
        before_phone = self.conv.phone
        before_turn = self.conv.snapshot_turn_id()
        self.conv.partial("uh maybe tomorrow")
        assert self.conv.phone == before_phone
        assert self.conv.snapshot_turn_id() == before_turn
        assert self.conv.turn_phase == TurnPhase.PARTIAL_TRANSCRIPT

    @rule(say_yes=st.booleans())
    def confirm_phone_or_say_yes(self, say_yes):
        if self.conv is None:
            return
        self.stale_turn_candidate = self.conv.snapshot_turn_id()
        if self.conv.phone is None and self.conv.pending is None:
            ph = PHONES[self.caller_idx]
            self.conv.user(ph)
            self.conv.assistant(f"Is {ph} correct?")
        if say_yes:
            self.conv.user("yes")
        else:
            self.conv.user("no")

    @rule()
    def interruption_barge_in(self):
        if self.conv is None:
            return
        old_turn = self.conv.snapshot_turn_id()
        self.stale_turn_candidate = old_turn
        new_turn = self.conv.interrupt("barge_in")
        assert new_turn > old_turn
        assert self.conv.agreed is None
        assert self.conv.cancel_ok is False
        assert self.conv.turn_phase == TurnPhase.INTERRUPTED

    @rule(slot_idx=st.integers(0, 2), use_stale_turn=st.booleans())
    def propose_and_commit_book(self, slot_idx, use_stale_turn):
        if self.conv is None or self.conv.phone is None:
            return
        self.seq += 1
        req = f"req-{self.seq}"
        self.conv.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, f"chk-{self.seq}")
        slot = self.slots[slot_idx]
        captured_turn = (
            self.stale_turn_candidate
            if use_stale_turn and self.stale_turn_candidate is not None and self.stale_turn_candidate != self.conv.snapshot_turn_id()
            else self.conv.snapshot_turn_id()
        )
        res1 = self.conv.invoke("book_appointment", {"slot_id": slot}, req, expected_turn_id=captured_turn)
        if captured_turn != self.conv.snapshot_turn_id():
            assert res1["error"] == "STALE_TURN"
            return
        if res1.get("error") == "CONFIRM_SLOT":
            self.conv.assistant(res1["question"])
            self.conv.user("yes")
            res2 = self.conv.invoke("book_appointment", {"slot_id": slot}, req, expected_turn_id=self.conv.snapshot_turn_id())
            if "receipt" in res2:
                self.ref_held_slots[slot] = res2["receipt"]["reference"]
            elif slot in self.ref_held_slots:
                assert res2.get("error") in {"SLOT_UNAVAILABLE", "EXISTING_VISIT"}

    @rule(fail_mode=st.booleans())
    def hangup_or_provider_failure(self, fail_mode):
        if self.session is None:
            return
        import asyncio

        target = CallState.FAILED if fail_mode else CallState.CLOSED
        if self.conv is not None:
            self.conv.close()
        asyncio.run(self.reg.cleanup_session(self.session.session_id, terminal_state=target, reason="model_stop"))
        assert self.session.is_terminal is True
        self.session = None
        self.conv = None

    @invariant()
    def persisted_and_lifecycle_invariants_hold(self):
        oracle = verify_sqlite_persisted_state(self._db_path, require_owner_principal=True)
        assert oracle["ok"] is True, oracle["violations"]
        assert oracle["counts"]["confirmed"] == len(self.ref_held_slots)
        if self.session is not None:
            assert self.reg.active_count() == 1
            assert self.conv is not None
            assert self.conv.snapshot_turn_id() >= self.ref_turn_min
            self.ref_turn_min = self.conv.snapshot_turn_id()
        else:
            assert self.reg.active_count() == 0

    def teardown(self):
        if self.session is not None:
            import asyncio

            asyncio.run(self.reg.cleanup_session(self.session.session_id, terminal_state=CallState.CLOSED, reason="teardown"))
        self.clinic.close()
        self._dir.cleanup()


TestVoiceLifecycleMachine = VoiceLifecycleMachine.TestCase
TestVoiceLifecycleMachine.settings = settings(
    max_examples=70, stateful_step_count=20, deadline=None, derandomize=True
)
