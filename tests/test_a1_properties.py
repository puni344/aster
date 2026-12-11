"""A1.7 Hypothesis stateful property verification across SQLite and PostgreSQL 16."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from backend.clinic import DOCTORS, Clinic
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import PostgresClinicBackend
from backend.session import Conversation
from backend.store import CallerPrincipal
from tests.helpers_pg import get_pg_test_url, isolated_pg_database

PHONES = ["+919800000001", "+919800000002", "+919800000003"]
PRINCIPALS = [
    CallerPrincipal("patient:0", frozenset({PHONES[0]})),
    CallerPrincipal("patient:1", frozenset({PHONES[1]})),
    CallerPrincipal("patient:2", frozenset({PHONES[2]})),
]


class ScheduleMachine(RuleBasedStateMachine):
    backend_kind = "sqlite"
    _shared_pg_dsn: str | None = None

    def __init__(self):
        super().__init__()
        self._folder = TemporaryDirectory()
        self._pg_cm = None
        self._pg_dsn = None
        if self.backend_kind == "postgres":
            pg_url = get_pg_test_url()
            assert pg_url is not None
            if type(self)._shared_pg_dsn:
                self._pg_dsn = type(self)._shared_pg_dsn
                with psycopg.connect(self._pg_dsn, autocommit=True, connect_timeout=15) as conn:
                    conn.execute(
                        "TRUNCATE requests, events, appointments, slots RESTART IDENTITY CASCADE"
                    )
                self.clinic = Clinic(
                    backend=PostgresClinicBackend(
                        self._pg_dsn, DOCTORS, max_size=4, connect_timeout=15, auto_migrate=False
                    ),
                    auth_mode="enforced",
                )
            else:
                self._pg_cm = isolated_pg_database(pg_url)
                self._pg_dsn = self._pg_cm.__enter__()
                self.clinic = Clinic(
                    backend=PostgresClinicBackend(self._pg_dsn, DOCTORS, max_size=4, connect_timeout=15),
                    auth_mode="enforced",
                )
        else:
            self._db_path = Path(self._folder.name) / "prop_a1.sqlite"
            self.clinic = Clinic(self._db_path, auth_mode="enforced")

        self.slots = [
            s["slot_id"]
            for doc in ("asha", "arjun")
            for s in self.clinic.available(doc, date="tomorrow")["slots"][:2]
        ]
        self.held_by_slot: dict[str, tuple[str, str, str]] = {}  # slot -> (phone, ref, subject)
        self.req_history: dict[str, tuple[tuple, str]] = {}  # req -> (sig_tuple, ref)
        self.cancelled_refs: set[str] = set()
        self.event_count = 0
        self.seq = 0

    @rule(slot_idx=st.integers(0, 3), caller_idx=st.integers(0, 2))
    def book_new(self, slot_idx, caller_idx):
        self.seq += 1
        slot = self.slots[slot_idx]
        phone = PHONES[caller_idx]
        principal = PRINCIPALS[caller_idx]
        req = f"b-{self.seq}"
        res = self.clinic.mutate("book", slot, phone, req, additional=True, principal=principal)
        if slot in self.held_by_slot:
            held_ph, held_ref, held_sub = self.held_by_slot[slot]
            if held_ph == phone and held_sub == principal.subject:
                assert res["receipt"]["reference"] == held_ref
                self.req_history[req] = (("book", slot, phone, None, None, True, principal.subject), held_ref)
            else:
                assert res == {"error": "SLOT_UNAVAILABLE"}
        else:
            ref = res["receipt"]["reference"]
            self.held_by_slot[slot] = (phone, ref, principal.subject)
            self.req_history[req] = (("book", slot, phone, None, None, True, principal.subject), ref)
            self.event_count += 1

    @rule(caller_idx=st.integers(0, 2), conflict_extra=st.booleans())
    def replay_request(self, caller_idx, conflict_extra):
        if not self.req_history:
            return
        req, (sig_tuple, ref) = next(iter(reversed(self.req_history.items())))
        action, target, phone, r_arg, src, additional, sub = sig_tuple
        principal = next(p for p in PRINCIPALS if p.subject == sub)
        if conflict_extra:
            res = self.clinic.mutate(
                action,
                target,
                phone,
                req,
                reference=r_arg,
                source=src,
                additional=not additional,
                principal=principal,
            )
            assert res == {"error": "REQUEST_CONFLICT"}
        else:
            res = self.clinic.mutate(
                action,
                target,
                phone,
                req,
                reference=r_arg,
                source=src,
                additional=additional,
                principal=principal,
            )
            assert res["receipt"]["reference"] == ref
            expected_status = "Cancelled" if ref in self.cancelled_refs else "Confirmed"
            assert res["receipt"]["status"] == expected_status

    @rule(src_idx=st.integers(0, 3), dst_idx=st.integers(0, 3))
    def reschedule_move(self, src_idx, dst_idx):
        src_slot = self.slots[src_idx]
        dst_slot = self.slots[dst_idx]
        if src_slot not in self.held_by_slot:
            return
        phone, ref, sub = self.held_by_slot[src_slot]
        principal = next(p for p in PRINCIPALS if p.subject == sub)
        self.seq += 1
        req = f"m-{self.seq}"
        res = self.clinic.mutate("move", dst_slot, phone, req, reference=ref, source=src_slot, principal=principal)
        if dst_slot != src_slot and dst_slot in self.held_by_slot:
            assert res == {"error": "SLOT_UNAVAILABLE"}
            return
        assert res["receipt"]["reference"] == ref
        assert res["receipt"]["slot_id"] == dst_slot
        if dst_slot != src_slot:
            del self.held_by_slot[src_slot]
            self.held_by_slot[dst_slot] = (phone, ref, sub)
            self.event_count += 1
        self.req_history[req] = (("move", dst_slot, phone, ref, src_slot, False, sub), ref)

    @rule(slot_idx=st.integers(0, 3), wrong_caller=st.booleans())
    def cancel_visit(self, slot_idx, wrong_caller):
        slot = self.slots[slot_idx]
        if slot not in self.held_by_slot:
            return
        phone, ref, sub = self.held_by_slot[slot]
        self.seq += 1
        req = f"c-{self.seq}"
        if wrong_caller:
            other = next(p for p in PRINCIPALS if p.subject != sub)
            res = self.clinic.mutate("cancel", ref, phone, req, principal=other)
            assert res["error"] in {"UNAUTHORIZED_CALLER", "APPOINTMENT_NOT_FOUND"}
            return
        principal = next(p for p in PRINCIPALS if p.subject == sub)
        res = self.clinic.mutate("cancel", ref, phone, req, source=slot, principal=principal)
        assert res["receipt"]["status"] == "Cancelled"
        del self.held_by_slot[slot]
        self.cancelled_refs.add(ref)
        self.event_count += 1
        self.req_history[req] = (("cancel", ref, phone, None, slot, False, sub), ref)

    @rule(slot_idx=st.integers(0, 3))
    def interrupted_voice_consent_blocks_booking(self, slot_idx):
        slot = self.slots[slot_idx]
        call = Conversation(self.clinic, principal=PRINCIPALS[0])
        digits = PHONES[0][3:]
        call.user(digits)
        call.assistant(f"Is {digits} correct?")
        call.user("yes")
        call.offered[slot] = {"slot_id": slot, "start": "2028-02-29T09:00:00+05:30", "doctor": "Dr Asha Menon"}
        p = call.invoke("book_appointment", {"slot_id": slot}, f"iv-{self.seq}")
        if p.get("error") == "CONFIRM_SLOT":
            call.assistant(p["question"], interrupted=True)
            call.user("yes")
            again = call.invoke("book_appointment", {"slot_id": slot}, f"iv2-{self.seq}")
            assert again["error"] == "CONFIRM_SLOT"

    @rule()
    def reopen_clinic(self):
        self.clinic.close()
        if self.backend_kind == "postgres":
            assert self._pg_dsn is not None
            self.clinic = Clinic(
                backend=PostgresClinicBackend(
                    self._pg_dsn, DOCTORS, min_size=1, max_size=2, connect_timeout=15, auto_migrate=False
                ),
                auth_mode="enforced",
            )
        else:
            self.clinic = Clinic(self._db_path, auth_mode="enforced")

    @invariant()
    def persisted_oracle_matches_reference_model(self):
        report = (
            verify_postgres_persisted_state(self._pg_dsn)
            if self.backend_kind == "postgres"
            else verify_sqlite_persisted_state(self._db_path)
        )
        assert report["ok"] is True, report["violations"]
        assert report["counts"]["confirmed"] == len(self.held_by_slot)
        assert report["counts"]["events"] == self.event_count
        assert len(self.clinic.changes(0)) == self.event_count

    def teardown(self):
        self.clinic.close()
        if self._pg_cm is not None:
            self._pg_cm.__exit__(None, None, None)
        self._folder.cleanup()


class PostgresScheduleMachine(ScheduleMachine):
    backend_kind = "postgres"


TestSqliteScheduleMachine = ScheduleMachine.TestCase
TestSqliteScheduleMachine.settings = settings(
    max_examples=80, stateful_step_count=25, deadline=None, derandomize=True
)

PG_URL = get_pg_test_url()
if PG_URL:
    def _make_pg_test_case():
        class TestPostgresScheduleMachine(PostgresScheduleMachine.TestCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                cls._suite_pg_cm = isolated_pg_database(PG_URL)
                dsn = cls._suite_pg_cm.__enter__()
                boot = PostgresClinicBackend(dsn, DOCTORS, min_size=1, max_size=2, connect_timeout=15)
                boot.init()
                boot.close()
                PostgresScheduleMachine._shared_pg_dsn = dsn

            @classmethod
            def tearDownClass(cls):
                PostgresScheduleMachine._shared_pg_dsn = None
                cls._suite_pg_cm.__exit__(None, None, None)
                super().tearDownClass()

        return TestPostgresScheduleMachine

    TestPostgresScheduleMachine = _make_pg_test_case()
    TestPostgresScheduleMachine.settings = settings(
        max_examples=35, stateful_step_count=15, deadline=None, derandomize=True
    )
else:

    @pytest.mark.skip(reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
    def test_postgres_stateful_machine_requires_url():
        pass
