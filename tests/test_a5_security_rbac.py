"""Phase A5 tests: 5-role RBAC matrix, multi-clinic isolation, revocation, rate limits, redaction, and PG16 parity."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.clinic import DOCTORS, Clinic
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import PostgresClinicBackend
from backend.rbac import ROLES, authorize_http_action, rbac_matrix_document
from backend.store import CallerPrincipal, sign_caller_token, verify_caller_token
from tests.helpers_pg import isolated_pg_database

PG_URL = os.getenv("ASTER_PG_TEST_URL") or os.getenv("TEST_DATABASE_URL")


def _book_slot(clinic: Clinic, phone: str, *, principal: CallerPrincipal | None = None, req: str = "seed-1", clinic_id: str = "clinic-default"):
    slots = clinic.available("asha", date="tomorrow", clinic_id=clinic_id)["slots"]
    res = clinic.mutate("book", slots[0]["slot_id"], phone, req, principal=principal, clinic_id=clinic_id)
    assert "receipt" in res, res
    return res["receipt"], slots


def test_a5_rbac_matrix_five_roles_and_multi_clinic_isolation(tmp_path, monkeypatch):
    db_path = tmp_path / "rbac.sqlite"
    secret = "a5-rbac-signing-secret"
    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(db_path))
    monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
    monkeypatch.setenv("ASTER_CALLER_SECRET", secret)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-only")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")

    matrix = rbac_matrix_document()
    assert tuple(matrix["roles"]) == ROLES

    tok_patient_main = sign_caller_token(
        "patient:alice", ["+919800000010"], secret, role="patient", clinic_id="clinic-default"
    )
    tok_patient_north = sign_caller_token(
        "patient:north", ["+919800000011"], secret, role="patient", clinic_id="clinic-north"
    )
    tok_reception = sign_caller_token(
        "staff:frontdesk", [], secret, role="receptionist", clinic_id="clinic-default"
    )
    tok_desk_alias = sign_caller_token(
        "staff:legacy", [], secret, role="desk", clinic_id="clinic-default"
    )
    tok_doctor = sign_caller_token(
        "doctor:asha", [], secret, role="doctor", clinic_id="clinic-default", doctor_id="asha"
    )
    tok_clinic_admin = sign_caller_token(
        "admin:main", [], secret, role="clinic_admin", clinic_id="clinic-default"
    )
    tok_platform_admin = sign_caller_token(
        "admin:platform", [], secret, role="platform_admin", clinic_id="clinic-default"
    )

    # Pure unit checks for authorize_http_action and domain Clinic._authorize boundaries
    p_doc = verify_caller_token(tok_doctor, secret)
    assert p_doc is not None and p_doc.doctor_id == "asha"
    assert authorize_http_action(p_doc, "appointments:book_clinic", clinic_id="clinic-default").http_status == 403
    assert authorize_http_action(p_doc, "availability:read", clinic_id="clinic-north").http_status == 403
    domain_clinic = Clinic(tmp_path / "doc_domain.sqlite", auth_mode="enforced")
    try:
        doc_slots = domain_clinic.available("asha", date="tomorrow")["slots"]
        doc_book = domain_clinic.mutate("book", doc_slots[0]["slot_id"], "+919800000010", "doc-direct-1", principal=p_doc)
        assert doc_book["error"] == "FORBIDDEN_ROLE"
    finally:
        domain_clinic.close()

    with TestClient(main.app) as client:
        # Unauthenticated fails closed across protected endpoints
        assert client.get("/api/dashboard").status_code == 401
        assert client.get("/api/audit").status_code == 401
        assert client.get("/api/appointments").status_code == 401

        # 1. Patient books own slot in clinic-default
        main_slots = client.get(
            "/api/doctors", headers={"Authorization": f"Bearer {tok_patient_main}"}
        ).json()["doctors"][0]["slots"]
        main_open = [s for s in main_slots if s["status"] == "Open"]
        if not main_open:
            from datetime import timedelta

            from backend.clinic import clinic_now
            tmr = str(clinic_now().date() + timedelta(days=1))
            main_slots = client.get(
                f"/api/doctors?day={tmr}", headers={"Authorization": f"Bearer {tok_patient_main}"}
            ).json()["doctors"][0]["slots"]
            main_open = [s for s in main_slots if s["status"] == "Open"]
            day_param = tmr
        else:
            day_param = str(client.get("/api/doctors", headers={"Authorization": f"Bearer {tok_patient_main}"}).json()["date"])

        book_main = client.post(
            "/api/appointments",
            headers={"Authorization": f"Bearer {tok_patient_main}"},
            json={"slot_id": main_open[0]["id"], "phone": "+919800000010", "request_id": "req-alice-1"},
        )
        assert book_main.status_code == 200, book_main.text
        ref_main = book_main.json()["receipt"]["reference"]

        # Patient in clinic-default CANNOT access clinic-north
        assert (
            client.get(
                f"/api/dashboard?day={day_param}&clinic_id=clinic-north",
                headers={"Authorization": f"Bearer {tok_patient_main}"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/appointments",
                headers={"Authorization": f"Bearer {tok_patient_main}"},
                json={
                    "slot_id": main_open[1]["id"],
                    "phone": "+919800000010",
                    "clinic_id": "clinic-north",
                    "request_id": "req-cross-clinic",
                },
            ).status_code
            == 403
        )

        # 2. Patient in clinic-north books cleanly & sees ONLY clinic-north data
        north_docs = client.get(
            f"/api/doctors?day={day_param}&clinic_id=clinic-north",
            headers={"Authorization": f"Bearer {tok_patient_north}"},
        ).json()["doctors"]
        north_open = [s for s in north_docs[0]["slots"] if s["status"] == "Open"]
        book_north = client.post(
            "/api/appointments",
            headers={"Authorization": f"Bearer {tok_patient_north}"},
            json={
                "slot_id": north_open[0]["id"],
                "phone": "+919800000011",
                "clinic_id": "clinic-north",
                "request_id": "req-north-1",
            },
        )
        assert book_north.status_code == 200, book_north.text
        ref_north = book_north.json()["receipt"]["reference"]
        assert north_open[0]["id"].startswith("clinic-north:")

        # Patient cannot view audit log or revoke tokens
        assert client.get("/api/audit", headers={"Authorization": f"Bearer {tok_patient_main}"}).status_code == 403
        assert (
            client.post(
                "/api/auth/revoke",
                headers={"Authorization": f"Bearer {tok_patient_main}"},
                json={"jti": "any-jti"},
            ).status_code
            == 403
        )

        # 3. Receptionist (and legacy desk alias) see main clinic appointments, cannot see north, cannot read audit
        desk_appts = client.get(
            f"/api/appointments?day={day_param}",
            headers={"Authorization": f"Bearer {tok_reception}"},
        ).json()["appointments"]
        assert [a["reference"] for a in desk_appts] == [ref_main]
        alias_appts = client.get(
            f"/api/appointments?day={day_param}",
            headers={"Authorization": f"Bearer {tok_desk_alias}"},
        ).json()["appointments"]
        assert [a["reference"] for a in alias_appts] == [ref_main]
        assert (
            client.get(
                f"/api/appointments?day={day_param}&clinic_id=clinic-north",
                headers={"Authorization": f"Bearer {tok_reception}"},
            ).status_code
            == 403
        )
        assert client.get("/api/audit", headers={"Authorization": f"Bearer {tok_reception}"}).status_code == 403

        # 4. Doctor role: sees assigned doctor visits, CANNOT book/cancel/voice/audit
        doc_appts = client.get(
            f"/api/appointments?day={day_param}",
            headers={"Authorization": f"Bearer {tok_doctor}"},
        ).json()["appointments"]
        assert [a["reference"] for a in doc_appts] == [ref_main]
        assert (
            client.post(
                f"/api/appointments/{ref_main}/cancel",
                headers={"Authorization": f"Bearer {tok_doctor}"},
                json={"request_id": "req-doc-cancel"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/offer",
                headers={"Authorization": f"Bearer {tok_doctor}"},
                json={"type": "offer", "sdp": "v=0"},
            ).status_code
            == 403
        )
        assert client.get("/api/audit", headers={"Authorization": f"Bearer {tok_doctor}"}).status_code == 403

        # 5. Receptionist reschedules patient booking in main clinic; Clinic Admin inspects clinic audit log
        resched = client.post(
            f"/api/appointments/{ref_main}/reschedule",
            headers={"Authorization": f"Bearer {tok_reception}"},
            json={"slot_id": main_open[1]["id"], "request_id": "req-desk-move"},
        )
        assert resched.status_code == 200, resched.text
        assert resched.json()["receipt"]["slot_id"] == main_open[1]["id"]

        admin_audit = client.get("/api/audit", headers={"Authorization": f"Bearer {tok_clinic_admin}"})
        assert admin_audit.status_code == 200
        logs = admin_audit.json()["logs"]
        assert all(row["clinic_id"] == "clinic-default" for row in logs)
        # Raw phone numbers must never appear in audit logs
        serialized = json.dumps(logs)
        assert "+919800000010" not in serialized
        assert "+919800000011" not in serialized

        # Clinic admin CANNOT inspect north clinic audit or revoke north clinic tokens
        assert (
            client.get(
                "/api/audit?clinic_id=clinic-north",
                headers={"Authorization": f"Bearer {tok_clinic_admin}"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/auth/revoke",
                headers={"Authorization": f"Bearer {tok_clinic_admin}"},
                json={"token": tok_patient_north},
            ).status_code
            == 403
        )

        # 6. Platform admin inspects BOTH clinics and revokes north clinic token
        plat_all = client.get(
            f"/api/appointments?day={day_param}&clinic_id=*",
            headers={"Authorization": f"Bearer {tok_platform_admin}"},
        )
        assert plat_all.status_code == 200
        refs_all = {a["reference"] for a in plat_all.json()["appointments"]}
        assert {ref_main, ref_north} <= refs_all

        rev = client.post(
            "/api/auth/revoke",
            headers={"Authorization": f"Bearer {tok_platform_admin}"},
            json={"token": tok_patient_north},
        )
        assert rev.status_code == 200
        # Revoked north token fails closed immediately
        assert (
            client.get(
                f"/api/appointments?day={day_param}&clinic_id=clinic-north",
                headers={"Authorization": f"Bearer {tok_patient_north}"},
            ).status_code
            == 401
        )

    assert verify_sqlite_persisted_state(db_path)["ok"] is True


def test_a5_demo_login_cookie_logout_and_rate_limiting(tmp_path, monkeypatch):
    db_path = tmp_path / "login_rate.sqlite"
    secret = "a5-login-secret"
    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(db_path))
    monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
    monkeypatch.setenv("ASTER_CALLER_SECRET", secret)
    monkeypatch.setenv("ASTER_RATE_LIMIT_AUTH", "3")
    monkeypatch.setenv("ASTER_RATE_LIMIT_MUTATE", "2")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-only")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")

    with TestClient(main.app) as client:
        # Wrong passcode returns 401 and audits failed login
        bad = client.post(
            "/api/auth/login",
            json={"account_id": "clinic-admin-demo", "passcode": "wrong-pass"},
        )
        assert bad.status_code == 401

        # Valid login sets HTTPOnly cookie + works on /api/auth/me without Bearer header
        good = client.post(
            "/api/auth/login",
            json={"account_id": "clinic-admin-demo", "passcode": "aster-clinic-admin-demo"},
        )
        assert good.status_code == 200
        assert "aster_session" in good.cookies
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["canonical_role"] == "clinic_admin"

        # Rate limiting kicks in after 3 auth attempts -> 429 with Retry-After
        _ = client.post("/api/auth/login", json={"account_id": "receptionist-demo"})
        limited = client.post("/api/auth/login", json={"account_id": "receptionist-demo"})
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers

        # Logout revokes jti AND clears session cookie; cookie auth enforces X-CSRF-Token
        assert client.post("/api/auth/logout").status_code == 403
        csrf_tok = client.cookies.get("aster_csrf") or good.json()["csrf_token"]
        out = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf_tok})
        assert out.status_code == 200
        assert client.get("/api/auth/me").status_code == 401
        bearer = good.json()["token"]
        assert client.post("/api/auth/logout", headers={"Authorization": f"Bearer {bearer}"}).status_code == 200
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {bearer}"}).status_code == 401


@pytest.mark.skipif(not PG_URL, reason="ASTER_PG_TEST_URL / TEST_DATABASE_URL not set")
def test_a5_postgres16_multi_clinic_isolation_revocation_and_race_safety(tmp_path, monkeypatch):
    with isolated_pg_database(PG_URL) as dsn:
        secret = "a5-pg16-secret"
        monkeypatch.setenv("ASTER_BACKEND", "postgres")
        monkeypatch.setenv("DATABASE_URL", dsn)
        monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
        monkeypatch.setenv("ASTER_CALLER_SECRET", secret)
        monkeypatch.setenv("ASTER_RATE_LIMIT_MUTATE", "100")

        backend = PostgresClinicBackend(dsn, DOCTORS, min_size=1, max_size=6)
        clinic = Clinic(backend=backend, auth_mode="enforced")
        try:
            # Verify schema version 6 + clinics + revocation + audit logs persisted in PG16
            assert clinic.health_check()["schema_version"] == 6
            tok_main = sign_caller_token("p:main", ["+919876543210"], secret, clinic_id="clinic-default")
            tok_north = sign_caller_token("p:north", ["+919876543210"], secret, clinic_id="clinic-north")
            p_main = verify_caller_token(tok_main, secret)
            p_north = verify_caller_token(tok_north, secret)
            assert p_main is not None and p_north is not None

            # Same doctor slot at same time in two clinics can both be booked cleanly inside their own clinic
            slots_main = clinic.available("asha", date="tomorrow", clinic_id="clinic-default")["slots"]
            slots_north = clinic.available("asha", date="tomorrow", clinic_id="clinic-north")["slots"]
            r1 = clinic.mutate("book", slots_main[0]["slot_id"], "+919876543210", "pg-c1", principal=p_main, clinic_id="clinic-default")
            r2 = clinic.mutate("book", slots_north[0]["slot_id"], "+919876543210", "pg-c2", principal=p_north, clinic_id="clinic-north")
            assert "receipt" in r1 and "receipt" in r2
            assert r1["receipt"]["clinic_id"] == "clinic-default"
            assert r2["receipt"]["clinic_id"] == "clinic-north"

            # Concurrent race on 2nd slot inside clinic-default allows strictly 1 winner
            target_slot = slots_main[1]["slot_id"]
            outcomes = []
            lock = threading.Lock()

            def race(idx: int):
                p = CallerPrincipal(f"p:r{idx}", frozenset({f"+9198765432{idx:02d}"}), clinic_id="clinic-default")
                res = clinic.mutate("book", target_slot, f"+9198765432{idx:02d}", f"race-{idx}", principal=p, clinic_id="clinic-default")
                with lock:
                    outcomes.append(res)

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(race, range(6)))
            winners = [o for o in outcomes if "receipt" in o]
            assert len(winners) == 1

            # Revocation persisted in PostgreSQL
            clinic.revoke_token(jti=p_main.jti, subject=p_main.subject, clinic_id="clinic-default", expires_at=9999999999)
            assert clinic.is_token_revoked(p_main.jti) is True
            assert len(clinic.list_audit_logs(clinic_id="clinic-default")) >= 1
        finally:
            clinic.close()

        assert verify_postgres_persisted_state(dsn)["ok"] is True


def test_a6_1_csrf_secure_cookies_prod_demo_default_and_shared_rate_limit(tmp_path, monkeypatch):
    db_path = tmp_path / "a6_1_sec.sqlite"
    secret = "a6-1-csrf-secret"
    monkeypatch.setenv("ASTER_BACKEND", "sqlite")
    monkeypatch.setenv("ASTER_DB", str(db_path))
    monkeypatch.setenv("ASTER_AUTH_MODE", "enforced")
    monkeypatch.setenv("ASTER_CALLER_SECRET", secret)
    monkeypatch.setenv("ASTER_RATE_LIMIT_AUTH", "20")
    monkeypatch.setenv("ASTER_RATE_LIMIT_MUTATE", "20")

    with TestClient(main.app, base_url="https://testserver") as client:
        # 1. Production mode disables demo login by default -> 403
        monkeypatch.setenv("ASTER_ENV", "production")
        monkeypatch.delenv("ASTER_ENABLE_DEMO_LOGIN", raising=False)
        prod_denied = client.post("/api/auth/login", json={"account_id": "receptionist-demo"})
        assert prod_denied.status_code == 403

        # Opt-in outside production succeeds with HTTPS/Secure cookie flag + CSRF cookie
        monkeypatch.setenv("ASTER_ENV", "development")
        login_res = client.post(
            "/api/auth/login",
            json={"account_id": "receptionist-demo"},
        )
        assert login_res.status_code == 200
        set_cookies = login_res.headers.get_list("set-cookie")
        assert any("aster_session=" in h and "HttpOnly" in h and "Secure" in h for h in set_cookies)
        assert any("aster_csrf=" in h and "Secure" in h for h in set_cookies)
        csrf_tok = login_res.json()["csrf_token"]

        # 2. Cookie-authenticated unsafe requests WITHOUT X-CSRF-Token fail closed with 403
        slots = client.get("/api/doctors").json()["doctors"][0]["slots"]
        open_slot = [s for s in slots if s["status"] == "Open"]
        if not open_slot:
            from datetime import timedelta

            from backend.clinic import clinic_now

            tmr = str(clinic_now().date() + timedelta(days=1))
            slots = client.get(f"/api/doctors?day={tmr}").json()["doctors"][0]["slots"]
            open_slot = [s for s in slots if s["status"] == "Open"]
        no_csrf = client.post(
            "/api/appointments",
            json={"slot_id": open_slot[0]["id"], "phone": "+919800000010", "request_id": "csrf-miss-1"},
        )
        assert no_csrf.status_code == 403
        assert client.post("/api/auth/logout").status_code == 403

        # With valid X-CSRF-Token header, cookie-authenticated mutation & logout succeed
        with_csrf = client.post(
            "/api/appointments",
            headers={"X-CSRF-Token": csrf_tok},
            json={"slot_id": open_slot[0]["id"], "phone": "+919800000010", "request_id": "csrf-hit-1"},
        )
        assert with_csrf.status_code == 200
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf_tok}).status_code == 200

    # 3. Distributed rate limiting across independent PostgreSQL backends (when PG configured)
    if PG_URL:
        with isolated_pg_database(PG_URL) as dsn:
            b1 = PostgresClinicBackend(dsn, DOCTORS, min_size=1, max_size=2)
            b2 = PostgresClinicBackend(dsn, DOCTORS, min_size=1, max_size=2)
            c1 = Clinic(backend=b1, auth_mode="enforced")
            c2 = Clinic(backend=b2, auth_mode="enforced")
            try:
                assert c1.check_rate_limit("auth.login", "ip:10.0.0.9", limit=2, window_seconds=60)[0] is True
                assert c2.check_rate_limit("auth.login", "ip:10.0.0.9", limit=2, window_seconds=60)[0] is True
                allowed, retry = c1.check_rate_limit("auth.login", "ip:10.0.0.9", limit=2, window_seconds=60)
                assert allowed is False and retry >= 1
            finally:
                c1.close()
                c2.close()
