"""Phase A2.1 targeted correctness hardening tests: originating inference, ambiguous mutations, PG SSE, and resource bounds."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import psycopg
import pytest
from pipecat.frames.frames import FunctionCallFromLLM
from pipecat.pipeline.worker import PipelineWorker
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

from backend import voice
from backend.clinic import DOCTORS, Clinic
from backend.lifecycle import CallState, SessionRegistry, VoiceTelemetry, VoiceTimeouts
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import PostgresClinicBackend
from backend.session import Conversation
from backend.store import (
    OUTCOME_DEFINITIVE_ROLLBACK,
    OUTCOME_DEFINITIVE_SUCCESS,
    OUTCOME_UNKNOWN,
    CallerPrincipal,
    StorageUnavailableError,
    sign_caller_token,
    verify_caller_token,
)
from tests.helpers_pg import get_pg_test_url, isolated_pg_database
from tests.test_clinic import confirm

PG_URL = get_pg_test_url()


# ---------------------------------------------------------------------------
# 1. Originating inference generation binding (A2.1 Item 1)
# ---------------------------------------------------------------------------
def test_delayed_turn_n_callback_cannot_inherit_turn_n_plus_1_authorization(tmp_path, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline")
    monkeypatch.setenv("GEMINI_API_KEY", "offline")

    async def _noop_async(*a, **kw):
        return None

    monkeypatch.setattr(voice.ElevenLabsRealtimeSTTService, "_connect", _noop_async)
    monkeypatch.setattr(voice.ElevenLabsTTSService, "_connect", _noop_async)

    def _offline_google_client(self, *a, **kw):
        async def _aclose():
            return None

        self._client = type("OfflineGenAIClient", (), {"aio": type("Aio", (), {"aclose": _aclose})()})()

    monkeypatch.setattr(GoogleLLMService, "create_client", _offline_google_client)

    db_path = tmp_path / "orig_gen.sqlite"
    clinic = Clinic(db_path)

    captured_llms: list[GoogleLLMService] = []
    registered: dict[str, object] = {}
    orig_reg = GoogleLLMService.register_function

    def cap_reg(self, name, fn, *a, **kw):
        captured_llms.append(self)
        registered[name] = fn
        return orig_reg(self, name, fn, *a, **kw)

    monkeypatch.setattr(GoogleLLMService, "register_function", cap_reg)

    async def run_schedule():
        peer = SmallWebRTCConnection(ice_servers=[])
        reg = SessionRegistry(telemetry=VoiceTelemetry())
        sess = reg.create_session(owner_key=None, pc_id="pc-orig")
        sess.add_cleanup(peer.disconnect)
        coro = voice.build_call(peer, clinic, session=sess, telemetry=reg.telemetry, registry=reg)
        task = asyncio.create_task(coro)
        reg.attach_pc(sess.session_id, "pc-orig", task=task)
        try:
            sess.transition(CallState.ACTIVE)
            await asyncio.sleep(0.05)

            llm = captured_llms[-1]
            cells = [c.cell_contents for c in (registered["book_appointment"].__closure__ or ())]
            state = next(c for c in cells if isinstance(c, Conversation))
            worker = next(c for c in cells if isinstance(c, PipelineWorker))
            worker.rtvi.send_server_message = AsyncMock()

            state.user("9876543210")
            state.assistant("Is 9876543210 correct?")
            state.user("yes")
            slots = state.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"]
            s0, s1 = slots[0]["slot_id"], slots[1]["slot_id"]

            # Schedule:
            # Step 1: Turn N starts LLM inference (paused mid-stream on asyncio Event)
            stream_started = asyncio.Event()
            release_stream = asyncio.Event()
            stream_calls = 0

            async def paused_stream(ctx):
                nonlocal stream_calls
                stream_calls += 1
                if stream_calls > 1:
                    return
                stream_started.set()
                await release_stream.wait()
                fc_obj = type(
                    "FakeFunctionCall",
                    (),
                    {"id": "tc-turn-n", "name": "book_appointment", "args": {"slot_id": s0}},
                )()
                part = type(
                    "FakePart",
                    (),
                    {
                        "text": None,
                        "thought": False,
                        "thought_signature": None,
                        "function_call": fc_obj,
                        "inline_data": None,
                    },
                )()
                cand = type(
                    "FakeCand",
                    (),
                    {
                        "content": type("FakeContent", (), {"parts": [part]})(),
                        "grounding_metadata": None,
                        "finish_reason": None,
                    },
                )()
                yield type("FakeChunk", (), {"usage_metadata": None, "candidates": [cand]})()

            monkeypatch.setattr(llm, "_stream_response", paused_stream)

            # Capture Turn N while agreed=None
            state.user("Book the first morning slot")
            inf_task = asyncio.create_task(llm._process_context(None))
            await stream_started.wait()

            # Step 2 & 3: Caller interrupts and establishes a NEW confirmation context in Turn N+1!
            state.interrupt("barge_in")
            q = state.invoke("book_appointment", {"slot_id": s1}, "turn-n1-prompt")
            assert q["error"] == "CONFIRM_SLOT"
            state.assistant(q["question"])
            state.user("yes")
            assert state.agreed is not None  # Turn N+1 now has live slot consent!

            # Wait for paused Turn N inference to emit tool call -> binds tc-turn-n to Turn N
            release_stream.set()
            await asyncio.wait_for(inf_task, 5)
            # Allow spawned Pipecat function-call task from Turn N to finish cleanly before checks
            await asyncio.sleep(0.05)

            # Even invoking the registered callback directly with Turn N's tc-turn-n
            # MUST see originating Turn N generation and reject with STALE_TURN!
            for variant_args in ({"slot_id": s0}, {"slot_id": s1}):
                cb = AsyncMock()
                p = type(
                    "Params",
                    (),
                    {
                        "function_name": "book_appointment",
                        "arguments": variant_args,
                        "tool_call_id": "tc-turn-n",
                        "result_callback": cb,
                    },
                )()
                await registered["book_appointment"](p)
                assert cb.await_args.args[0]["error"] == "STALE_TURN"

            # Untrusted generation identifiers supplied inside LLM arguments MUST fail schema allowlist
            cb_spoof = AsyncMock()
            await registered["book_appointment"](
                type(
                    "Params",
                    (),
                    {
                        "function_name": "book_appointment",
                        "arguments": {"slot_id": s1, "expected_turn_id": state.snapshot_turn_id()},
                        "tool_call_id": "tc-spoof",
                        "result_callback": cb_spoof,
                    },
                )()
            )
            assert cb_spoof.await_args.args[0] == {"error": "INVALID_ARGUMENT"}

            # Reconnect generation bump rejects callback originating from earlier generation
            p_gen1 = FunctionCallFromLLM(context=None, tool_call_id="tc-gen1", function_name="book_appointment", arguments={"slot_id": s1})
            async def bind_only():
                await llm.run_function_calls([p_gen1])
            await bind_only()
            state.bind_session_generation(2)
            cb_gen1 = AsyncMock()
            await registered["book_appointment"](
                type(
                    "Params",
                    (),
                    {
                        "function_name": "book_appointment",
                        "arguments": {"slot_id": s1},
                        "tool_call_id": "tc-gen1",
                        "result_callback": cb_gen1,
                    },
                )()
            )
            assert cb_gen1.await_args.args[0]["error"] == "STALE_TURN"

            assert verify_sqlite_persisted_state(db_path)["counts"]["confirmed"] == 0
        finally:
            await reg.cleanup_all()

    asyncio.run(asyncio.wait_for(run_schedule(), 15))


# ---------------------------------------------------------------------------
# 2. Ambiguous mutation outcomes, in-flight retry, reconnect reconciliation (A2.1 Item 2)
# ---------------------------------------------------------------------------
def test_ambiguous_mutation_outcomes_and_reconnect_reconciliation(tmp_path, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline")
    monkeypatch.setenv("GEMINI_API_KEY", "offline")

    db_path = tmp_path / "ambiguous.sqlite"
    clinic = Clinic(db_path)

    registered: dict[str, object] = {}
    orig_reg = GoogleLLMService.register_function

    def cap_reg(self, name, fn, *a, **kw):
        registered[name] = fn
        return orig_reg(self, name, fn, *a, **kw)

    monkeypatch.setattr(GoogleLLMService, "register_function", cap_reg)

    async def scenario():
        peer = SmallWebRTCConnection(ice_servers=[])
        reg = SessionRegistry(telemetry=VoiceTelemetry())
        sess = reg.create_session(owner_key=None, pc_id="pc-ambig")
        reg.attach_pc(sess.session_id, "pc-ambig")
        sess.transition(CallState.ACTIVE)
        coro = voice.build_call(
            peer,
            clinic,
            session=sess,
            telemetry=reg.telemetry,
            timeouts=VoiceTimeouts(db_tool_secs=0.05),
            registry=reg,
        )

        cells = [c.cell_contents for c in (registered["book_appointment"].__closure__ or ())]
        state = next(c for c in cells if isinstance(c, Conversation))
        worker = next(c for c in cells if isinstance(c, PipelineWorker))
        worker.rtvi.send_server_message = AsyncMock()

        state.user("9876543210")
        state.assistant("Is 9876543210 correct?")
        state.user("yes")
        slots = state.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"]
        s0, s1 = slots[0]["slot_id"], slots[1]["slot_id"]

        # Case A: Pre-authorization / lookup timeout -> DEFINITIVE_ROLLBACK (no DB mutation started)
        orig_avail = clinic.available
        monkeypatch.setattr(clinic, "available", lambda **kw: (time.sleep(0.12), orig_avail(**kw))[1])
        cb_pre = AsyncMock()
        await registered["check_doctor_availability"](
            type("P", (), {"function_name": "check_doctor_availability", "arguments": {"date": "tomorrow"}, "tool_call_id": "t-pre", "result_callback": cb_pre})()
        )
        assert cb_pre.await_args.args[0]["error"] == "CLINIC_UNAVAILABLE"
        assert cb_pre.await_args.args[0]["outcome_status"] == OUTCOME_DEFINITIVE_ROLLBACK
        monkeypatch.setattr(clinic, "available", orig_avail)

        # Case B: Timeout DURING authorized mutate() transaction -> OUTCOME_UNKNOWN + non-misleading instruction!
        orig_mutate = clinic.mutate
        entered_db = threading.Event()
        release_db = threading.Event()

        def gated_mutate(*args, **kwargs):
            entered_db.set()
            release_db.wait(timeout=5)
            return orig_mutate(*args, **kwargs)

        monkeypatch.setattr(clinic, "mutate", gated_mutate)
        # Confirm s0
        cb_ask = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": s0}, "tool_call_id": "t-ambig", "result_callback": cb_ask})()
        )
        state.assistant(cb_ask.await_args.args[0]["question"])
        state.user("yes")

        cb_unk = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": s0}, "tool_call_id": "t-ambig", "result_callback": cb_unk})()
        )
        res_unk = cb_unk.await_args.args[0]
        assert res_unk["error"] == "CLINIC_UNAVAILABLE"
        assert res_unk["outcome_status"] == OUTCOME_UNKNOWN
        assert res_unk["reconcile_key"]
        assert "Do NOT say it failed" in res_unk["instruction"]

        # Retry while original transaction is STILL in flight reports OUTCOME_UNKNOWN + in_flight=True (zero duplicate DB write)
        rec_inflight = state.reconcile("t-ambig")
        assert rec_inflight is not None and rec_inflight["outcome_status"] == OUTCOME_UNKNOWN
        assert rec_inflight["in_flight"] is True

        # Now underlying worker thread finishes COMMIT!
        release_db.set()
        for _ in range(50):
            rec_done = state.reconcile("t-ambig")
            if rec_done and rec_done.get("outcome_status") == OUTCOME_DEFINITIVE_SUCCESS:
                break
            await asyncio.sleep(0.02)
        assert rec_done is not None and rec_done["outcome_status"] == OUTCOME_DEFINITIVE_SUCCESS
        committed_ref = rec_done["receipt"]["reference"]

        # Same-session WebRTC reconnect preserves conversation_id & durable reconcile_request lookup
        tag, code, existing = reg.validate_offer(pc_id="pc-ambig", owner_key=None, restart_pc=True, expected_generation=1)
        assert (tag, code) == ("reuse", 200) and existing is not None
        assert existing.conversation_id == state.id
        reconciled_from_disk = clinic.reconcile_request(res_unk["reconcile_key"], "+919876543210")
        assert reconciled_from_disk["receipt"]["reference"] == committed_ref

        # Case C: Pool timeout on StorageUnavailableError -> DEFINITIVE_ROLLBACK
        monkeypatch.setattr(
            clinic,
            "mutate",
            lambda *a, **kw: (_ for _ in ()).throw(StorageUnavailableError("pool full", code="POOL_TIMEOUT")),
        )
        cb_q2 = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": s1}, "tool_call_id": "t-pool", "result_callback": cb_q2})()
        )
        state.assistant(cb_q2.await_args.args[0]["question"])
        state.user("yes")
        cb_pool = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": s1}, "tool_call_id": "t-pool", "result_callback": cb_pool})()
        )
        assert cb_pool.await_args.args[0]["outcome_status"] == OUTCOME_DEFINITIVE_ROLLBACK

        coro.close()
        await reg.cleanup_all()
        await peer.disconnect()

    asyncio.run(scenario())
    assert verify_sqlite_persisted_state(db_path)["counts"]["confirmed"] == 1


# ---------------------------------------------------------------------------
# 3. Adversarial PG16 SSE review: unrelated open tx, least-privilege role, multi-event, 2PC (A2.1 Item 3)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not PG_URL, reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
def test_pg_sse_adversarial_unrelated_tx_least_privilege_and_multi_event():
    with isolated_pg_database(PG_URL) as dsn:
        # Boot schema cleanly as admin
        boot = PostgresClinicBackend(dsn, DOCTORS, min_size=1, max_size=2)
        boot.init()
        boot.close()

        # Provision least-privilege PostgreSQL role (no pg_read_all_stats / superuser!)
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("DROP ROLE IF EXISTS aster_sse_least")
            admin.execute("CREATE ROLE aster_sse_least LOGIN PASSWORD 'leastpw'")
            admin.execute("GRANT USAGE ON SCHEMA public TO aster_sse_least")
            admin.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO aster_sse_least")
            admin.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO aster_sse_least")

        least_dsn = dsn.replace("aster_test:aster_test_pw", "aster_sse_least:leastpw")
        clinic_least = Clinic(
            backend=PostgresClinicBackend(least_dsn, DOCTORS, min_size=1, max_size=6, auto_migrate=False)
        )
        try:
            slots = clinic_least.available("asha", date="tomorrow")["slots"]
            # Hold a long-running UNRELATED write transaction open in a separate session (older XID!)
            with psycopg.connect(dsn, autocommit=False) as unrelated_tx:
                unrelated_tx.execute(
                    "CREATE TEMP TABLE unrelated_work (v INT); INSERT INTO unrelated_work VALUES (1);"
                )
                # 1) Measure whether unrelated open tx stalls least-privilege commits or SSE delivery -> 0 stall!
                t0 = time.perf_counter()
                r1 = clinic_least.mutate("book", slots[0]["slot_id"], "+919800000011", "u1")
                r2 = clinic_least.mutate("book", slots[1]["slot_id"], "+919800000012", "u2")
                elapsed = time.perf_counter() - t0
                assert "receipt" in r1 and "receipt" in r2 and elapsed < 2.0

                delivered = clinic_least.changes(0)
                assert [d["reference"] for d in delivered] == [
                    r1["receipt"]["reference"],
                    r2["receipt"]["reference"],
                ]
                unrelated_tx.rollback()

            # 2) Three concurrent writers inserting multiple events commit in deterministic contiguous sequence order
            arjun_slots = clinic_least.available("arjun", date="tomorrow")["slots"]
            meera_slots = clinic_least.available("meera", date="tomorrow")["slots"]
            dev_slots = clinic_least.available("dev", date="tomorrow")["slots"]
            targets = [arjun_slots[0]["slot_id"], meera_slots[0]["slot_id"], dev_slots[0]["slot_id"]]
            barrier = threading.Barrier(3)

            def concurrent_book(idx: int):
                barrier.wait(timeout=10)
                return clinic_least.mutate("book", targets[idx], f"+9198111100{idx:02d}", f"c3-{idx}")

            with ThreadPoolExecutor(max_workers=3) as pool:
                outs = list(pool.map(concurrent_book, range(3)))
            assert all("receipt" in o for o in outs)

            stream_all = clinic_least.changes(delivered[-1]["id"])
            assert len(stream_all) == 3
            assert [e["id"] for e in stream_all] == sorted(e["id"] for e in stream_all)

            # 3) Multi-event atomic transaction preserves commit order
            with psycopg.connect(least_dsn, autocommit=False) as multi:
                multi.execute(
                    "INSERT INTO appointments(reference, slot_id, phone, status, created) "
                    "VALUES('AS-MULTI1', %s, '+919855555551', 'Confirmed', '2028-02-29T09:00:00+05:30')",
                    (slots[2]["slot_id"],),
                )
                id1 = multi.execute(
                    "INSERT INTO events(reference, status, created) VALUES('AS-MULTI1', 'Confirmed', '2028-02-29T09:00:00+05:30') RETURNING id"
                ).fetchone()[0]
                id2 = multi.execute(
                    "INSERT INTO events(reference, status, created) VALUES('AS-MULTI1', 'Rescheduled', '2028-02-29T09:00:00+05:30') RETURNING id"
                ).fetchone()[0]
                multi.commit()
                assert id2 == id1 + 1

            last_cursor = stream_all[-1]["id"]
            assert [e["id"] for e in clinic_least.changes(last_cursor)] == [id1, id2]
            assert verify_postgres_persisted_state(dsn)["ok"] is True
        finally:
            clinic_least.close()
            with psycopg.connect(dsn, autocommit=True) as admin:
                admin.execute("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM aster_sse_least")
                admin.execute("REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM aster_sse_least")
                admin.execute("REVOKE ALL PRIVILEGES ON SCHEMA public FROM aster_sse_least")
                admin.execute("DROP ROLE IF EXISTS aster_sse_least")


# ---------------------------------------------------------------------------
# 4. Bounded caches, DB executor saturation isolation & mid-call token expiry (A2.1 Item 4)
# ---------------------------------------------------------------------------
def test_bounded_caches_db_pool_saturation_and_midcall_token_expiry(tmp_path):
    clinic = Clinic(tmp_path / "bounds.sqlite", auth_mode="enforced")
    # 1) Token expiry enforced mid-call before authorizing a mutation
    secret = "a21-exp-secret"
    soon_tok = sign_caller_token("patient:exp", ["+919800000001"], secret, ttl_seconds=-5, now_epoch=int(time.time()))
    assert verify_caller_token(soon_tok, secret) is None

    expired_principal = CallerPrincipal("patient:exp", frozenset({"+919800000001"}), expires_at=int(time.time()) - 1)
    call = confirm(Conversation(clinic, principal=expired_principal), "9800000001")
    slot = call.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"][0]["slot_id"]
    assert call.invoke("book_appointment", {"slot_id": slot}, "b-exp")["error"] == "TOKEN_EXPIRED"
    assert clinic.mutate("book", slot, "+919800000001", "b-exp-2", principal=expired_principal)["error"] == "TOKEN_EXPIRED"

    # 2) SessionRegistry bounds ended PCs & terminal sessions and isolates hung DB executor
    reg = SessionRegistry(telemetry=VoiceTelemetry(), max_ended_history=5, max_sessions=5, max_db_concurrency=2)
    for i in range(12):
        rec = reg.create_session(owner_key="p", pc_id=f"pc-{i}")
        asyncio.run(reg.cleanup_session(rec.session_id, terminal_state=CallState.CLOSED, reason="done"))
    assert len(reg._ended_lookup) <= 5
    assert len(reg._sessions) == 0

    # Hung DB calls saturate only the bounded aster-db pool (max_db_concurrency=2), never hanging callers
    async def saturate_pool():
        gate = threading.Event()
        entered = threading.Barrier(2)

        def hung_db():
            entered.wait(timeout=5)
            gate.wait(timeout=5)

        t1 = asyncio.create_task(reg.run_db(hung_db, timeout=2.0))
        t2 = asyncio.create_task(reg.run_db(hung_db, timeout=2.0))
        await asyncio.sleep(0.05)
        with pytest.raises(TimeoutError):
            await reg.run_db(lambda: 42, timeout=0.2)
        gate.set()
        await asyncio.gather(t1, t2)
        await reg.cleanup_all()

    asyncio.run(saturate_pool())
    assert reg.telemetry.snapshot()["counters"].get("db.executor_saturated", 0) >= 1
