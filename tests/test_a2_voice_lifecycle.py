"""Phase A2 real-time voice lifecycle, interruption, timeout, concurrency, and resource cleanup tests."""

from __future__ import annotations

import asyncio
import gc
import json
import time
import tracemalloc
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from pipecat.frames.frames import (
    CancelFrame,
    ErrorFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection

from backend import main, voice
from backend.clinic import DOCTORS, Clinic
from backend.lifecycle import (
    CallState,
    InvalidTransitionError,
    SessionRegistry,
    TurnPhase,
    VoiceTelemetry,
    VoiceTimeouts,
)
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import PostgresClinicBackend
from backend.session import Conversation
from backend.store import (
    CallerPrincipal,
    StorageUnavailableError,
    sign_caller_token,
)
from tests.helpers_pg import get_pg_test_url, isolated_pg_database
from tests.test_clinic import confirm, perform

PG_URL = get_pg_test_url()


# ---------------------------------------------------------------------------
# 1 & 6. Formal call lifecycle FSM, generations, grace window & cleanup
# ---------------------------------------------------------------------------
def test_call_lifecycle_fsm_generations_reconnect_and_idempotent_cleanup():
    now = 1000.0
    clock = lambda: now
    tel = VoiceTelemetry()
    reg = SessionRegistry(telemetry=tel, reconnect_grace_secs=15.0, clock=clock)

    s = reg.create_session(owner_key="patient:alice", pc_id="pc-a1")
    assert s.state == CallState.CREATED
    with pytest.raises(InvalidTransitionError):
        s.transition(CallState.RECONNECTING)

    reg.attach_pc(s.session_id, "pc-a1")
    assert s.state == CallState.CONNECTING
    s.transition(CallState.ACTIVE)
    assert reg.active_count() == 1

    # Wrong caller or stale generation cannot hijack or reconnect
    assert reg.validate_offer(pc_id="pc-a1", owner_key="patient:bob")[1] == 403
    assert reg.validate_patch(pc_id="pc-a1", owner_key="patient:bob")[1] == 403
    assert reg.validate_offer(pc_id="pc-a1", owner_key="patient:alice", expected_generation=0)[1] == 409
    assert reg.validate_patch(pc_id="pc-a1", owner_key="patient:alice", expected_generation=0)[1] == 409

    # Restart within 15s grace window advances generation and moves ACTIVE -> RECONNECTING -> ACTIVE
    tag, code, rec = reg.validate_offer(pc_id="pc-a1", owner_key="patient:alice", restart_pc=True, expected_generation=1)
    assert (tag, code) == ("reuse", 200)
    assert rec is s and s.generation == 2 and s.state == CallState.RECONNECTING
    s.transition(CallState.ACTIVE)

    # Generation 1 is now permanently stale
    assert reg.validate_offer(pc_id="pc-a1", owner_key="patient:alice", expected_generation=1)[1] == 409
    assert reg.validate_patch(pc_id="pc-a1", owner_key="patient:alice", expected_generation=1)[1] == 409

    # Expired grace window rejects reconnect with 410
    now += 20.0
    assert reg.validate_offer(pc_id="pc-a1", owner_key="patient:alice", restart_pc=True, expected_generation=2)[1] == 410

    # Idempotent repeated cleanup runs hooks exactly once and rejects terminal resurrection
    cleaned_calls = 0

    def hook():
        nonlocal cleaned_calls
        cleaned_calls += 1

    s.add_cleanup(hook)
    asyncio.run(reg.cleanup_session(s.session_id, terminal_state=CallState.CLOSED, reason="hangup"))
    asyncio.run(reg.cleanup_session(s.session_id, terminal_state=CallState.CLOSED, reason="repeat"))
    assert cleaned_calls == 1
    assert s.state == CallState.CLOSED
    assert reg.active_count() == 0
    assert reg.validate_offer(pc_id="pc-a1", owner_key="patient:alice")[1] == 410
    with pytest.raises(InvalidTransitionError):
        s.transition(CallState.ACTIVE)


# ---------------------------------------------------------------------------
# 2 & 3. Turn lifecycle, barge-in InterruptionFrame, stale turn & TTS separation
# ---------------------------------------------------------------------------
def test_barge_in_interruption_clears_consent_and_rejects_stale_turn(tmp_path):
    db_path = tmp_path / "bargein.sqlite"
    clinic = Clinic(db_path)
    state = Conversation(clinic)
    notify = AsyncMock()
    tel = VoiceTelemetry()
    tap = voice.SpokenIdentity(state, notify, telemetry=tel)
    tap.push_frame = AsyncMock()

    async def send(frame):
        await tap.process_frame(frame, FrameDirection.DOWNSTREAM)

    async def scenario():
        # Partial speech does not increment turn or notify
        await send(InterimTranscriptionFrame("98765", "caller", "t0"))
        assert state.turn_phase == TurnPhase.PARTIAL_TRANSCRIPT
        assert notify.await_count == 0

        # Confirm phone via committed STT
        await send(
            TranscriptionFrame("9876543210", "caller", "t1", result={"message_type": "committed_transcript"}, finalized=True)
        )
        state.assistant("Is 9876543210 correct?")
        await send(
            TranscriptionFrame("yes", "caller", "t2", result={"message_type": "committed_transcript"}, finalized=True)
        )
        # Duplicate final transcript does NOT re-trigger notification
        await send(
            TranscriptionFrame("yes", "caller", "t2", result={"message_type": "committed_transcript"}, finalized=True)
        )
        assert notify.await_count == 2

        slots = state.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"]
        q = state.invoke("book_appointment", {"slot_id": slots[0]["slot_id"]}, "b1")
        assert q["error"] == "CONFIRM_SLOT"
        state.assistant(q["question"])
        await send(
            TranscriptionFrame("yes", "caller", "t3", result={"message_type": "committed_transcript"}, finalized=True)
        )
        stale_turn = state.snapshot_turn_id()

        # Caller interrupts via barge-in BEFORE LLM tool completes!
        await send(InterruptionFrame())
        assert state.turn_phase == TurnPhase.INTERRUPTED
        assert state.snapshot_turn_id() > stale_turn
        assert state.agreed is None
        # Verify InterruptionFrame propagated downstream to stop queued TTS audio
        assert any(isinstance(call.args[0], InterruptionFrame) for call in tap.push_frame.await_args_list)

        # Stale LLM tool proposal from before interruption is rejected!
        assert state.invoke("book_appointment", {"slot_id": slots[0]["slot_id"]}, "b1", expected_turn_id=stale_turn) == {
            "error": "STALE_TURN",
            "instruction": "The caller spoke or interrupted; respond to the newest turn.",
        }
        # Even without expected_turn_id, invalidated agreed forces fresh confirmation
        assert state.invoke("book_appointment", {"slot_id": slots[0]["slot_id"]}, "b1")["error"] == "CONFIRM_SLOT"
        assert verify_sqlite_persisted_state(db_path)["counts"]["confirmed"] == 0

        # Now book slots[1] cleanly, then interrupt RIGHT AFTER commit -> booking stays truthfully committed!
        booked = perform(state, "book_appointment", {"slot_id": slots[1]["slot_id"]}, "b2")["receipt"]
        await send(InterruptionFrame())
        assert booked["reference"] in state.committed_references
        assert clinic.receipt(booked["reference"], "+919876543210")["status"] == "Confirmed"

        # CancelFrame closes conversation cleanly
        await send(CancelFrame())
        assert state.is_closed() is True

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5 & 8. Offline WebRTC pipeline harness: DB timeouts, delayed callbacks & TTS error post-commit
# ---------------------------------------------------------------------------
def test_offline_webrtc_pipeline_db_timeout_tts_error_and_delayed_callback(tmp_path, monkeypatch):
    from pipecat.services.google.llm import GoogleLLMService
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline-test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "offline-test-key")

    db_path = tmp_path / "offline_pipe.sqlite"
    clinic = Clinic(db_path)
    registered = {}
    orig_reg = GoogleLLMService.register_function

    def capture_reg(self, fn_name, cb, *a, **kw):
        registered[fn_name] = cb
        return orig_reg(self, fn_name, cb, *a, **kw)

    monkeypatch.setattr(GoogleLLMService, "register_function", capture_reg)

    tel = VoiceTelemetry()
    reg = SessionRegistry(telemetry=tel)
    timeouts = VoiceTimeouts(db_tool_secs=0.06, idle_secs=30.0)

    async def scenario():
        peer = SmallWebRTCConnection(ice_servers=[])
        session = reg.create_session(owner_key=None, pc_id="pc-off")
        reg.attach_pc(session.session_id, "pc-off")
        session.transition(CallState.ACTIVE)
        coro = voice.build_call(peer, clinic, session=session, telemetry=tel, timeouts=timeouts)

        cells = [c.cell_contents for c in (registered["book_appointment"].__closure__ or ())]
        state = next(c for c in cells if isinstance(c, Conversation))
        from pipecat.pipeline.worker import PipelineWorker

        worker = next(c for c in cells if isinstance(c, PipelineWorker))
        worker.rtvi.send_server_message = AsyncMock()

        state.user("9876543210")
        state.assistant("Is 9876543210 correct?")
        state.user("yes")
        slots = state.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"]

        # 1) Hung / slow DB tool call times out at 60ms without retrying under new request ID
        orig_available = clinic.available

        def slow_available(**kwargs):
            time.sleep(0.15)
            return orig_available(**kwargs)

        monkeypatch.setattr(clinic, "available", slow_available)
        cb_to = AsyncMock()
        p_to = type("P", (), {"function_name": "check_doctor_availability", "arguments": {"date": "tomorrow"}, "tool_call_id": "t-to", "result_callback": cb_to})()
        await registered["check_doctor_availability"](p_to)
        assert cb_to.await_args.args[0]["error"] == "CLINIC_UNAVAILABLE"
        monkeypatch.setattr(clinic, "available", orig_available)

        # 1b) StorageUnavailableError maps to CLINIC_UNAVAILABLE without crashing
        orig_mutate = clinic.mutate

        def fail_storage(*a, **kw):
            raise StorageUnavailableError("simulated db outage", code="OUTAGE")

        monkeypatch.setattr(clinic, "mutate", fail_storage)
        cb_q0 = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": slots[0]["slot_id"]}, "tool_call_id": "t-out0", "result_callback": cb_q0})()
        )
        assert cb_q0.await_args.args[0]["error"] == "CONFIRM_SLOT"
        state.assistant(cb_q0.await_args.args[0]["question"])
        state.user("yes")
        cb_out = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": slots[0]["slot_id"]}, "tool_call_id": "t-out0", "result_callback": cb_out})()
        )
        assert cb_out.await_args.args[0]["error"] == "CLINIC_UNAVAILABLE"
        monkeypatch.setattr(clinic, "mutate", orig_mutate)

        # 2) Normal booking commits, then TTS provider fails afterwards -> DB booking stays intact!
        cb_q = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": slots[0]["slot_id"]}, "tool_call_id": "t-b1", "result_callback": cb_q})()
        )
        assert cb_q.await_args.args[0]["error"] == "CONFIRM_SLOT"
        state.assistant(cb_q.await_args.args[0]["question"])
        state.user("yes")
        cb_ok = AsyncMock()
        await registered["book_appointment"](
            type("P", (), {"function_name": "book_appointment", "arguments": {"slot_id": slots[0]["slot_id"]}, "tool_call_id": "t-b1", "result_callback": cb_ok})()
        )
        booked = cb_ok.await_args.args[0]["receipt"]
        assert booked["status"] == "Confirmed"

        # Simulate TTS failure via pipeline error handler (runs as event task; wait for handler tasks)
        tts_proc = Mock(spec=voice.ElevenLabsTTSService)
        await worker._call_event_handler("on_pipeline_error", ErrorFrame(error="TTS socket drop", processor=tts_proc))
        pending_evt = [t for _, t in getattr(worker, "_event_tasks", ())]
        if pending_evt:
            await asyncio.gather(*pending_evt, return_exceptions=True)
        assert session.state == CallState.FAILED
        assert state.is_closed() is True

        # 3) Delayed callback arriving after termination is rejected safely before touching RTVI or result_callback
        rtvi_calls_before = worker.rtvi.send_server_message.await_count
        cb_late = AsyncMock()
        await registered["cancel_appointment"](
            type("P", (), {"function_name": "cancel_appointment", "arguments": {}, "tool_call_id": "t-late", "result_callback": cb_late})()
        )
        cb_late.assert_not_awaited()
        assert worker.rtvi.send_server_message.await_count == rtvi_calls_before

        snap = tel.snapshot(active_calls=reg.active_count())
        assert snap["counters"].get("tool.timeout", 0) == 1
        assert snap["counters"].get("tool.storage_error", 0) == 1
        assert snap["counters"].get("provider.error", 0) == 1
        assert snap["counters"].get("callback.stale_rejected", 0) == 1
        assert "9876543210" not in json.dumps(snap)

        coro.close()
        await reg.cleanup_session(session.session_id, terminal_state=CallState.FAILED, reason="tts_error")
        await peer.disconnect()

    asyncio.run(scenario())
    # Committed appointment survived the TTS crash cleanly
    oracle = verify_sqlite_persisted_state(db_path)
    assert oracle["ok"] is True
    assert oracle["counts"]["confirmed"] == 1


# ---------------------------------------------------------------------------
# 6 & 11. Offer setup timeout + privacy-conscious /api/metrics + telemetry redaction
# ---------------------------------------------------------------------------
def test_offer_setup_timeout_and_sanitized_metrics_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(tmp_path / "metrics.sqlite"))
    monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
    monkeypatch.setenv("ASTER_CALLER_SECRET", "a2-metrics-secret")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-only")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    monkeypatch.setenv("ASTER_SETUP_TIMEOUT_SECS", "0.05")

    with TestClient(main.app) as client:
        assert client.get("/api/metrics").status_code == 401
        tok = sign_caller_token("staff:desk", ["+919876543210"], "a2-metrics-secret", role="desk")

        # Simulate hung SmallWebRTCRequestHandler -> 504 without leaking tasks or secrets
        class SlowHandler:
            async def handle_web_request(self, req, start):
                await asyncio.sleep(0.25)
                return {"sdp": "v=0", "type": "answer", "pc_id": "x"}

            async def close(self):
                return None

        main.app.state.handler = SlowHandler()
        resp = client.post(
            "/api/offer",
            json={"type": "offer", "sdp": "v=0"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert resp.status_code == 504

        # Verify telemetry sanitization drops phone numbers, transcripts & secrets
        main.app.state.telemetry.record(
            "audit.probe",
            detail={"phone": "+919876543210", "transcript": "sensitive text", "secret": "s3cr3t", "tool": "book"},
        )
        m = client.get("/api/metrics", headers={"Authorization": f"Bearer {tok}"})
        assert m.status_code == 200
        body = json.dumps(m.json())
        assert "9876543210" not in body
        assert "sensitive text" not in body
        assert "s3cr3t" not in body
        assert m.json()["counters"].get("signaling.offer_timeout", 0) == 1


# ---------------------------------------------------------------------------
# 10. Multi-session concurrent isolation against real PostgreSQL 16
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not PG_URL, reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
def test_pg_concurrent_multi_session_voice_isolation():
    with isolated_pg_database(PG_URL) as dsn:
        clinic = Clinic(backend=PostgresClinicBackend(dsn, DOCTORS, min_size=2, max_size=8), auth_mode="enforced")
        try:
            alice = CallerPrincipal("patient:alice", frozenset({"+919800000001"}))
            bob = CallerPrincipal("patient:bob", frozenset({"+919800000002"}))
            carol = CallerPrincipal("patient:carol", frozenset({"+919800000003"}))

            c_alice = confirm(Conversation(clinic, principal=alice), "9800000001")
            c_bob = confirm(Conversation(clinic, principal=bob), "9800000002")
            c_carol = confirm(Conversation(clinic, principal=carol), "9800000003")

            shared_slot = c_alice.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"][0]["slot_id"]
            c_bob.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")
            carol_slot = c_carol.invoke("check_doctor_availability", {"doctor": "arjun", "date": "tomorrow"}, "l1")["slots"][0]["slot_id"]

            # Pre-confirm target slot per independent Conversation
            for conv, target_slot, req in [
                (c_alice, shared_slot, "book-1"),
                (c_bob, shared_slot, "book-1"),
                (c_carol, carol_slot, "book-1"),
            ]:
                q = conv.invoke("book_appointment", {"slot_id": target_slot}, req)
                conv.assistant(q["question"])
                conv.user("yes")

            async def run_session(conv: Conversation, target_slot: str):
                return await asyncio.to_thread(conv.invoke, "book_appointment", {"slot_id": target_slot}, "book-1")

            async def race_all():
                return await asyncio.gather(
                    run_session(c_alice, shared_slot),
                    run_session(c_bob, shared_slot),
                    run_session(c_carol, carol_slot),
                )

            r_alice, r_bob, r_carol = asyncio.run(race_all())

            # Alice vs Bob on shared_slot -> strictly 1 winner; Carol on arjun -> wins independently
            winners = [("alice", r_alice), ("bob", r_bob)]
            assert sum("receipt" in r for _, r in winners) == 1
            assert sum(r.get("error") == "SLOT_UNAVAILABLE" for _, r in winners) == 1
            assert "receipt" in r_carol
            assert verify_postgres_persisted_state(dsn, require_owner_principal=True)["ok"] is True
            # No phone or confirmation leakage between independent Conversations
            assert c_alice.masked.endswith("0001") and c_bob.masked.endswith("0002") and c_carol.masked.endswith("0003")
        finally:
            clinic.close()


# ---------------------------------------------------------------------------
# 8. Real local aiortc WebRTC PCM + live PipelineWorker offline test
# ---------------------------------------------------------------------------
def test_offline_realtime_webrtc_pcm_and_identity_pipeline(tmp_path, monkeypatch):
    from aiortc import (
        AudioStreamTrack,
        RTCConfiguration,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    from pipecat.services.google.llm import GoogleLLMService
    from pipecat.transports.smallwebrtc.request_handler import (
        SmallWebRTCRequest,
        SmallWebRTCRequestHandler,
    )

    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline-test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "offline-test-key")
    monkeypatch.setattr("aioice.ice.get_host_addresses", lambda **_: ["127.0.0.1"])

    async def _noop_async(*a, **kw):
        return None

    monkeypatch.setattr(voice.ElevenLabsRealtimeSTTService, "_connect", _noop_async)
    monkeypatch.setattr(voice.ElevenLabsTTSService, "_connect", _noop_async)

    def _offline_google_client(self, *a, **kw):
        async def _aclose():
            return None

        self._client = type("OfflineGenAIClient", (), {"aio": type("Aio", (), {"aclose": _aclose})()})()

    async def _empty_stream(self, _ctx):
        if False:
            yield None

    monkeypatch.setattr(GoogleLLMService, "create_client", _offline_google_client)
    monkeypatch.setattr(GoogleLLMService, "_stream_response", _empty_stream)

    clinic = Clinic(tmp_path / "rt_offline.sqlite")
    tel = VoiceTelemetry()
    reg = SessionRegistry(telemetry=tel)
    captured = {}
    orig_reg = GoogleLLMService.register_function

    def capture_reg(self, fn_name, cb, *a, **kw):
        captured[fn_name] = cb
        return orig_reg(self, fn_name, cb, *a, **kw)

    monkeypatch.setattr(GoogleLLMService, "register_function", capture_reg)

    async def run_live_local_webrtc():
        browser = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        handler = SmallWebRTCRequestHandler(ice_servers=[])
        connected_ev = asyncio.Event()
        sessions = []

        async def on_peer(peer):
            sess = reg.create_session(owner_key=None, pc_id=peer.pc_id)
            task = asyncio.create_task(voice.build_call(peer, clinic, session=sess, telemetry=tel))
            reg.attach_pc(sess.session_id, peer.pc_id, task=task)
            sess.transition(CallState.ACTIVE)
            sessions.append(sess)

            @peer.event_handler("connected")
            async def _on_conn(*_):
                connected_ev.set()

        try:
            browser.addTrack(AudioStreamTrack())
            browser.addTransceiver("video", direction="recvonly")
            browser.createDataChannel("chat")
            await browser.setLocalDescription(await browser.createOffer())
            ans = await handler.handle_web_request(
                SmallWebRTCRequest(browser.localDescription.sdp, "offer"), on_peer
            )
            await browser.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type="answer"))
            await asyncio.wait_for(connected_ev.wait(), 12)
            # Send synthetic committed STT frames directly through real pipeline input -> SpokenIdentity -> Conversation
            cells = [c.cell_contents for c in (captured["book_appointment"].__closure__ or ())]
            state = next(c for c in cells if isinstance(c, Conversation))
            from pipecat.pipeline.worker import PipelineWorker

            worker = next(c for c in cells if isinstance(c, PipelineWorker))
            worker.rtvi.send_server_message = AsyncMock()
            await worker.queue_frame(
                TranscriptionFrame("9876543210", "caller", "rt-1", result={"message_type": "committed_transcript"}, finalized=True)
            )
            for _ in range(120):
                if state.pending == "+919876543210":
                    break
                await asyncio.sleep(0.025)
            assert state.pending == "+919876543210"
            state.assistant("Is 9876543210 correct?")
            await worker.queue_frame(
                TranscriptionFrame("yes", "caller", "rt-2", result={"message_type": "committed_transcript"}, finalized=True)
            )
            for _ in range(120):
                if state.phone == "+919876543210":
                    break
                await asyncio.sleep(0.025)
            assert state.phone == "+919876543210"
            slots = state.invoke("check_doctor_availability", {"doctor": "asha", "date": "tomorrow"}, "l1")["slots"]
            booked = perform(state, "book_appointment", {"slot_id": slots[0]["slot_id"]}, "b1")["receipt"]
            assert booked["status"] == "Confirmed"
        finally:
            await asyncio.wait_for(browser.close(), 5)
            await reg.cleanup_all()
            await asyncio.wait_for(handler.close(), 5)

    asyncio.run(asyncio.wait_for(run_live_local_webrtc(), 30))
    assert verify_sqlite_persisted_state(tmp_path / "rt_offline.sqlite")["counts"]["confirmed"] == 1


# ---------------------------------------------------------------------------
# 7. Bounded repeated-session resource cleanup campaign (15 full WebRTC pipeline cycles)
# ---------------------------------------------------------------------------
def test_repeated_session_resource_cleanup_campaign(tmp_path, monkeypatch):
    from pipecat.services.google.llm import GoogleLLMService
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

    monkeypatch.setenv("ELEVENLABS_API_KEY", "offline-test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "offline-test-key")

    async def _noop_async(*a, **kw):
        return None

    monkeypatch.setattr(voice.ElevenLabsRealtimeSTTService, "_connect", _noop_async)
    monkeypatch.setattr(voice.ElevenLabsTTSService, "_connect", _noop_async)

    def _offline_google_client(self, *a, **kw):
        async def _aclose():
            return None

        self._client = type("OfflineGenAIClient", (), {"aio": type("Aio", (), {"aclose": _aclose})()})()

    async def _empty_stream(self, _ctx):
        if False:
            yield None

    monkeypatch.setattr(GoogleLLMService, "create_client", _offline_google_client)
    monkeypatch.setattr(GoogleLLMService, "_stream_response", _empty_stream)

    clinic = Clinic(tmp_path / "cycles.sqlite")
    tel = VoiceTelemetry()
    reg = SessionRegistry(telemetry=tel)

    async def campaign():
        gc.collect()
        baseline_tasks = len(asyncio.all_tasks())
        cycles = 15
        tracemalloc.start(1)
        try:
            snap_before = tracemalloc.take_snapshot()
            for i in range(cycles):
                peer = SmallWebRTCConnection(ice_servers=[])
                pc_id = f"cycle-pc-{i}"
                session = reg.create_session(owner_key=f"p:{i % 3}", pc_id=pc_id)
                session.add_cleanup(peer.disconnect)
                coro = voice.build_call(peer, clinic, session=session, telemetry=tel)
                task = asyncio.create_task(coro)
                reg.attach_pc(session.session_id, pc_id, task=task)
                session.transition(CallState.ACTIVE)
                await asyncio.sleep(0.05)
                await reg.cleanup_session(
                    session.session_id,
                    terminal_state=CallState.FAILED if i % 4 == 0 else CallState.CLOSED,
                    reason="cycle",
                    cancel_task=True,
                )

            gc.collect()
            snap_after = tracemalloc.take_snapshot()
            current_b, peak_b = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        after_tasks = len(asyncio.all_tasks())
        assert reg.active_count() == 0
        assert after_tasks <= baseline_tasks
        stats = snap_after.compare_to(snap_before, "lineno")
        assert tel.snapshot()["counters"].get("session.cleanup_completed") == cycles
        assert peak_b > 0 and isinstance(stats, list)
        print(
            f"\nREPEATED_SESSION_METRICS cycles={cycles} baseline_tasks={baseline_tasks} "
            f"after_tasks={after_tasks} current_kb={current_b / 1024:.1f} peak_kb={peak_b / 1024:.1f}"
        )

    asyncio.run(campaign())
