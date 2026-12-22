"""Phase A4 observability, liveness/readiness, shutdown drain, and ICE configuration tests."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from backend import main
from backend.observability import parse_ice_servers_from_env, structured_log
from backend.store import sign_caller_token


def test_a4_health_ready_metrics_prometheus_and_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(tmp_path / "a4_obs.sqlite"))
    monkeypatch.setenv("ASTER_AUTH_MODE", "phone_confirmation_only")
    monkeypatch.setenv("ASTER_INSTANCE_ID", "aster-unit-1")
    monkeypatch.delenv("ASTER_CALLER_SECRET", raising=False)
    monkeypatch.setenv("ASTER_STUN_URLS", "stun:stun.l.google.com:19302")
    monkeypatch.setenv("ASTER_TURN_URL", "turns:turn.example.invalid:443?transport=tcp")
    monkeypatch.setenv("ASTER_TURN_USERNAME", "turn-user")
    monkeypatch.setenv("ASTER_TURN_CREDENTIAL", "turn-pass")

    with TestClient(main.app) as client:
        h = client.get("/api/health", headers={"X-Request-ID": "cid-check-1"})
        assert h.status_code == 200
        assert h.json()["status"] == "live"
        assert h.headers["X-Request-ID"] == "cid-check-1"
        assert h.headers["X-Aster-Replica"] == "aster-unit-1"

        r = client.get("/api/ready")
        assert r.status_code == 200 and r.json()["ok"] is True

        # Simulated draining shutdown marks /api/ready 503 while /api/health reports draining
        main.app.state.shutting_down = True
        assert client.get("/api/ready").status_code == 503
        assert client.get("/api/health").json()["status"] == "draining"
        main.app.state.shutting_down = False

        rtc = client.get("/api/rtc-config")
        assert rtc.status_code == 200
        servers = rtc.json()["iceServers"]
        assert len(servers) == 2
        assert servers[0]["urls"] == ["stun:stun.l.google.com:19302"]
        assert servers[1]["username"] == "turn-user"

        prom = client.get("/api/metrics/prometheus")
        assert prom.status_code == 200
        assert "aster_up 1" in prom.text
        assert "aster_db_ready 1" in prom.text
        assert "aster_http_requests_total" in prom.text


def test_a4_rtc_config_and_metrics_require_auth_in_enforced_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(tmp_path / "a4_enforced.sqlite"))
    monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
    monkeypatch.setenv("ASTER_CALLER_SECRET", "a4-secret-test")

    with TestClient(main.app) as client:
        assert client.get("/api/rtc-config").status_code == 401
        assert client.get("/api/metrics/prometheus").status_code == 401
        tok = sign_caller_token("alice", ["+919876543210"], "a4-secret-test")
        assert client.get("/api/rtc-config", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
        assert client.get("/api/metrics/prometheus", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_a4_structured_log_redacts_pii_and_ice_json_validation(capsys, monkeypatch):
    monkeypatch.setenv("ASTER_JSON_LOGS", "1")
    structured_log("info", "test.ev", phone="+919876543210", secret="s3cr3t", safe="visible")
    err = capsys.readouterr().err.strip().splitlines()[-1]
    parsed = json.loads(err)
    assert parsed["phone"] == "[REDACTED]"
    assert parsed["secret"] == "[REDACTED]"
    assert parsed["safe"] == "visible"

    monkeypatch.setenv("ASTER_ICE_SERVERS_JSON", '[{"urls":["stun:stun.example.invalid:3478"]}]')
    assert parse_ice_servers_from_env() == [{"urls": ["stun:stun.example.invalid:3478"]}]
