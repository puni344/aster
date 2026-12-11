"""Independent persisted-state verification oracle reading raw tables directly."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from typing import Any

import psycopg
from psycopg.rows import dict_row


def _evaluate_raw_tables(
    doctors: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    appointments: list[dict[str, Any]],
    events: list[dict[str, Any]],
    requests: list[dict[str, Any]],
    *,
    require_owner_principal: bool = False,
) -> dict[str, Any]:
    """Verify structural and semantic invariants purely from raw persisted rows."""
    violations: list[str] = []

    doctor_ids = {d["id"] for d in doctors}
    slot_map = {s["id"]: s for s in slots}
    for s in slots:
        if s["doctor"] not in doctor_ids:
            violations.append(f"INVALID_DOCTOR_REFERENCE:{s['id']}:{s['doctor']}")

    confirmed_by_slot: Counter[str] = Counter()
    appt_map: dict[str, dict[str, Any]] = {}
    for a in appointments:
        ref = a["reference"]
        appt_map[ref] = a
        slot_id = a["slot_id"]
        if slot_id not in slot_map:
            violations.append(f"INVALID_SLOT_REFERENCE:{ref}:{slot_id}")
        status = a["status"]
        if status not in {"Confirmed", "Cancelled"}:
            violations.append(f"INVALID_APPOINTMENT_STATUS:{ref}:{status}")
        if not a.get("created"):
            violations.append(f"APPOINTMENT_MISSING_CREATED_TIMESTAMP:{ref}")
        if require_owner_principal and not a.get("owner_principal"):
            violations.append(f"MISSING_OWNER_PRINCIPAL:{ref}")
        if status == "Confirmed":
            confirmed_by_slot[slot_id] += 1
            if a.get("cancelled") is not None:
                violations.append(f"CONFIRMED_HAS_CANCELLED_TIMESTAMP:{ref}")
        elif status == "Cancelled" and not a.get("cancelled"):
            violations.append(f"CANCELLED_MISSING_TIMESTAMP:{ref}")

    for slot_id, count in confirmed_by_slot.items():
        if count > 1:
            violations.append(f"DOUBLE_BOOKED_SLOT:{slot_id}:{count}")

    events_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in events:
        ref = ev["reference"]
        if ref not in appt_map:
            violations.append(f"ORPHAN_EVENT:{ev['id']}:{ref}")
        if ev["status"] not in {"Confirmed", "Rescheduled", "Cancelled"}:
            violations.append(f"INVALID_EVENT_STATUS:{ev['id']}:{ev['status']}")
        events_by_ref[ref].append(ev)

    for ref, a in appt_map.items():
        ev_list = sorted(events_by_ref.get(ref, []), key=lambda e: int(e["id"]))
        statuses = [e["status"] for e in ev_list]
        confirmed_events = sum(1 for st in statuses if st == "Confirmed")
        cancelled_events = sum(1 for st in statuses if st == "Cancelled")
        if confirmed_events != 1:
            violations.append(f"INVALID_CONFIRMED_EVENT_COUNT:{ref}:{confirmed_events}")
        valid_seq = bool(statuses) and statuses[0] == "Confirmed"
        if valid_seq:
            if a["status"] == "Confirmed":
                valid_seq = all(st == "Rescheduled" for st in statuses[1:])
            elif a["status"] == "Cancelled":
                valid_seq = (
                    statuses[-1] == "Cancelled"
                    and all(st == "Rescheduled" for st in statuses[1:-1])
                )
            else:
                valid_seq = False
        if not valid_seq and confirmed_events == 1:
            violations.append(f"INVALID_EVENT_SEQUENCE:{ref}:{statuses}")
        if a["status"] == "Confirmed":
            if cancelled_events != 0:
                violations.append(f"CONFIRMED_HAS_CANCEL_EVENT:{ref}:{cancelled_events}")
            if not statuses or statuses[-1] not in {"Confirmed", "Rescheduled"}:
                violations.append(f"CONFIRMED_LAST_EVENT_MISMATCH:{ref}:{statuses}")
        elif a["status"] == "Cancelled":
            if cancelled_events != 1:
                violations.append(f"CANCELLED_EVENT_COUNT_MISMATCH:{ref}:{cancelled_events}")
            if not statuses or statuses[-1] != "Cancelled":
                violations.append(f"CANCELLED_LAST_EVENT_MISMATCH:{ref}:{statuses}")

    seen_rev_states: dict[tuple[str, int], tuple[str, str]] = {}
    for req in requests:
        req_id = req["id"]
        raw = req["result"]
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError, json.JSONDecodeError):
            violations.append(f"CORRUPT_REQUEST_JSON:{req_id}")
            continue
        if not isinstance(parsed, dict) or not isinstance(parsed.get("receipt"), dict):
            violations.append(f"REQUEST_MISSING_RECEIPT:{req_id}")
            continue
        receipt = parsed["receipt"]
        ref = receipt.get("reference")
        if ref not in appt_map:
            violations.append(f"REQUEST_ORPHAN_RECEIPT:{req_id}:{ref}")
        else:
            appt = appt_map[ref]
            if "owner_principal" in parsed and parsed.get("owner_principal") != appt.get("owner_principal"):
                violations.append(
                    f"PRINCIPAL_OWNERSHIP_MISMATCH:{req_id}:{ref}:{parsed.get('owner_principal')}:{appt.get('owner_principal')}"
                )
            masked_expected = "•••• " + appt["phone"][-4:]
            if receipt.get("phone") != masked_expected:
                violations.append(f"REQUEST_PHONE_MISMATCH:{req_id}:{ref}")
            ev_list = events_by_ref.get(ref, [])
            max_rev = max((int(e["id"]) for e in ev_list), default=0)
            rev = receipt.get("revision")
            if isinstance(rev, bool) or not isinstance(rev, int) or rev <= 0 or rev > max_rev:
                violations.append(f"REQUEST_INVALID_REVISION:{req_id}:{ref}:{rev}")
            else:
                state_sig = (str(receipt.get("status")), str(receipt.get("slot_id")))
                prev_sig = seen_rev_states.get((ref, rev))
                if prev_sig is not None and prev_sig != state_sig:
                    violations.append(f"REQUEST_REVISION_CONFLICT:{req_id}:{ref}:{rev}")
                else:
                    seen_rev_states[(ref, rev)] = state_sig
            if receipt.get("status") == "Cancelled" and appt["status"] != "Cancelled":
                violations.append(f"CANCEL_OUTCOME_MISMATCH:{req_id}:{ref}:{appt['status']}")
        if not isinstance(parsed.get("signature"), str) or not parsed["signature"]:
            violations.append(f"REQUEST_MISSING_SIGNATURE:{req_id}")

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "counts": {
            "doctors": len(doctors),
            "slots": len(slots),
            "appointments": len(appointments),
            "confirmed": sum(1 for a in appointments if a["status"] == "Confirmed"),
            "cancelled": sum(1 for a in appointments if a["status"] == "Cancelled"),
            "events": len(events),
            "requests": len(requests),
        },
    }


def verify_sqlite_persisted_state(
    db_path: Any, *, require_owner_principal: bool = False
) -> dict[str, Any]:
    """Inspect SQLite database tables directly without calling Clinic."""
    with closing(sqlite3.connect(db_path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        doctors = [dict(r) for r in db.execute("SELECT * FROM doctors").fetchall()]
        slots = [dict(r) for r in db.execute("SELECT * FROM slots").fetchall()]
        appointments = [dict(r) for r in db.execute("SELECT * FROM appointments").fetchall()]
        events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id ASC").fetchall()]
        requests = [dict(r) for r in db.execute("SELECT * FROM requests").fetchall()]
    return _evaluate_raw_tables(
        doctors,
        slots,
        appointments,
        events,
        requests,
        require_owner_principal=require_owner_principal,
    )


def verify_postgres_persisted_state(
    dsn: str, *, require_owner_principal: bool = False
) -> dict[str, Any]:
    """Inspect PostgreSQL tables directly over an independent psycopg connection."""
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM doctors")
        doctors = cur.fetchall()
        cur.execute("SELECT * FROM slots")
        slots = cur.fetchall()
        cur.execute("SELECT * FROM appointments")
        appointments = cur.fetchall()
        cur.execute("SELECT * FROM events ORDER BY id ASC")
        events = cur.fetchall()
        cur.execute("SELECT * FROM requests")
        requests = cur.fetchall()
    return _evaluate_raw_tables(
        doctors,
        slots,
        appointments,
        events,
        requests,
        require_owner_principal=require_owner_principal,
    )
