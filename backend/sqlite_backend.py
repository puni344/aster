"""SQLite reference persistence adapter preserving Aster's single-file behavior."""

from __future__ import annotations

import json
import sqlite3
import time as _epoch_time
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta
from typing import Any

DOCTORS_QUERY = "SELECT * FROM doctors ORDER BY rowid"
VISITS = (
    "SELECT a.reference,a.status,a.phone,a.clinic_id,s.doctor AS doctor_id,s.start,s.id AS slot_id,d.name,d.specialty "
    "FROM appointments a JOIN slots s ON a.slot_id=s.id JOIN doctors d ON s.doctor=d.id"
)


def mask_visit(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["phone"] = "•••• " + result["phone"][-4:]
    return result


def latest_sqlite_receipt(
    db: sqlite3.Connection,
    reference: str,
    phone: str,
    *,
    owner_principal: str | None = None,
    clinic_id: str | None = "clinic-default",
    staff_override: bool = False,
) -> dict[str, Any] | None:
    clinic_clause = "" if clinic_id == "*" or clinic_id is None else " AND a.clinic_id=?"
    clinic_args: tuple[Any, ...] = () if clinic_id == "*" or clinic_id is None else (clinic_id,)
    if staff_override:
        row = db.execute(
            VISITS + " WHERE a.reference=? AND a.phone=?" + clinic_clause,
            (reference, phone, *clinic_args),
        ).fetchone()
    elif owner_principal is None:
        row = db.execute(
            VISITS + " WHERE a.reference=? AND a.phone=? AND a.owner_principal IS NULL" + clinic_clause,
            (reference, phone, *clinic_args),
        ).fetchone()
    else:
        row = db.execute(
            VISITS + " WHERE a.reference=? AND a.phone=? AND a.owner_principal=?" + clinic_clause,
            (reference, phone, owner_principal, *clinic_args),
        ).fetchone()
    if not row:
        return None
    result = mask_visit(row)
    result["revision"] = db.execute(
        "SELECT coalesce(max(id),0) FROM events WHERE reference=?", (reference,)
    ).fetchone()[0]
    return result


class SqliteClinicBackend:
    """Synchronous SQLite implementation of ClinicBackend."""

    backend_name = "sqlite"

    def __init__(self, path: Any, doctors: list[tuple[str, str, str, int]], *, owner: Any = None):
        self.path = path
        self._doctors = doctors
        self._owner = owner
        self._closed = False

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _connect(self) -> sqlite3.Connection:
        if self._owner is not None:
            return self._owner.connect()
        return self.connect()

    @contextmanager
    def transaction(self, write: bool = False):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @contextmanager
    def _tx(self, write: bool = False):
        if self._owner is not None:
            with self._owner.transaction(write) as db:
                yield db
        else:
            with self.transaction(write) as db:
                yield db

    def init(self) -> None:
        with closing(self._connect()) as db:
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS doctors(id TEXT PRIMARY KEY,name TEXT,specialty TEXT,duration INTEGER);
                CREATE TABLE IF NOT EXISTS slots(id TEXT PRIMARY KEY,doctor TEXT REFERENCES doctors,start TEXT);
                CREATE TABLE IF NOT EXISTS appointments(reference TEXT PRIMARY KEY,slot_id TEXT REFERENCES slots,
                    phone TEXT NOT NULL,status TEXT CHECK(status IN ('Confirmed','Cancelled')),created TEXT,cancelled TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS held_slot ON appointments(slot_id) WHERE status='Confirmed';
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, reference TEXT, status TEXT, created TEXT);
                CREATE INDEX IF NOT EXISTS events_reference ON events(reference,id);
                CREATE TABLE IF NOT EXISTS clinics(id TEXT PRIMARY KEY, name TEXT NOT NULL, timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata');
                CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS revoked_tokens(jti TEXT PRIMARY KEY, subject TEXT NOT NULL, clinic_id TEXT NOT NULL DEFAULT 'clinic-default', revoked_at TEXT NOT NULL, expires_at INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS audit_logs(id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL, clinic_id TEXT NOT NULL DEFAULT 'clinic-default', actor_subject TEXT NOT NULL, actor_role TEXT NOT NULL, action TEXT NOT NULL, resource_ref TEXT, outcome TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS rate_limits(bucket_key TEXT PRIMARY KEY, window_start REAL NOT NULL, hits INTEGER NOT NULL);
                """
            )
            cols = {r["name"] for r in db.execute("PRAGMA table_info(appointments)").fetchall()}
            if "owner_principal" not in cols:
                db.execute("ALTER TABLE appointments ADD COLUMN owner_principal TEXT")
            if "clinic_id" not in cols:
                db.execute("ALTER TABLE appointments ADD COLUMN clinic_id TEXT NOT NULL DEFAULT 'clinic-default'")
            slot_cols = {r["name"] for r in db.execute("PRAGMA table_info(slots)").fetchall()}
            if "clinic_id" not in slot_cols:
                db.execute("ALTER TABLE slots ADD COLUMN clinic_id TEXT NOT NULL DEFAULT 'clinic-default'")
            ev_cols = {r["name"] for r in db.execute("PRAGMA table_info(events)").fetchall()}
            if "clinic_id" not in ev_cols:
                db.execute("ALTER TABLE events ADD COLUMN clinic_id TEXT NOT NULL DEFAULT 'clinic-default'")
            db.execute(
                "CREATE INDEX IF NOT EXISTS appointments_phone_status ON appointments(phone, status)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS appointments_clinic_status ON appointments(clinic_id, status)"
            )
            db.executemany("INSERT OR IGNORE INTO doctors VALUES(?,?,?,?)", self._doctors)
            db.executemany(
                "INSERT OR IGNORE INTO clinics(id, name, timezone) VALUES(?,?,?)",
                [
                    ("clinic-default", "Aster Main Clinic", "Asia/Kolkata"),
                    ("clinic-north", "Aster North Wing", "Asia/Kolkata"),
                ],
            )
            db.commit()

    def close(self) -> None:
        self._closed = True

    def health_check(self) -> dict[str, Any]:
        if self._closed:
            return {"ok": False, "backend": self.backend_name, "error": "store closed"}
        try:
            with closing(self._connect()) as db:
                db.execute("SELECT 1").fetchone()
                doctors = db.execute("SELECT count(*) FROM doctors").fetchone()[0]
            return {
                "ok": True,
                "backend": self.backend_name,
                "schema_version": 1,
                "doctors": doctors,
            }
        except sqlite3.Error as exc:
            return {"ok": False, "backend": self.backend_name, "error": str(exc)}

    def ensure_day_slots(
        self, day, hours, zone, doctors, now_fn, *, clinic_id: str = "clinic-default"
    ) -> None:
        if not now_fn().date() <= day <= now_fn().date() + timedelta(days=30):
            return
        with self._tx() as db:
            if db.execute(
                "SELECT 1 FROM slots WHERE clinic_id=? AND start LIKE ? LIMIT 1",
                (clinic_id, f"{day}%"),
            ).fetchone():
                return
        prefix = "" if clinic_id == "clinic-default" else f"{clinic_id}:"
        with self._tx(True) as db:
            for index, (doctor, _, _, _) in enumerate(doctors):
                for hour in hours:
                    start = datetime.combine(day, time(hour, (index % 3) * 10), zone)
                    db.execute(
                        "INSERT OR IGNORE INTO slots(id, doctor, start, clinic_id) VALUES(?,?,?,?)",
                        (f"{prefix}{doctor}-{day}-{hour}", doctor, start.isoformat(), clinic_id),
                    )

    def fetch_snapshot_rows(
        self,
        day,
        now_iso: str,
        *,
        owner_principal: str | None = None,
        clinic_id: str | None = "clinic-default",
        doctor_id: str | None = None,
    ) -> dict[str, Any]:
        slot_clinic = "clinic-default" if not clinic_id or clinic_id == "*" else clinic_id
        with self._tx() as db:
            doctors = [dict(r) for r in db.execute(DOCTORS_QUERY)]
            for doctor in doctors:
                doctor["slots"] = [
                    dict(r)
                    for r in db.execute(
                        """SELECT s.id,s.start,
                        CASE WHEN a.reference IS NOT NULL THEN 'Booked' WHEN s.start<=? THEN 'Past' ELSE 'Open' END AS status
                        FROM slots s LEFT JOIN appointments a ON a.slot_id=s.id AND a.status='Confirmed'
                        WHERE s.doctor=? AND s.clinic_id=? AND s.start LIKE ? ORDER BY s.start""",
                        (now_iso, doctor["id"], slot_clinic, f"{day}%"),
                    )
                ]
            clauses: list[str] = []
            params: list[Any] = []
            if clinic_id and clinic_id != "*":
                clauses.append("a.clinic_id=?")
                params.append(clinic_id)
            if owner_principal is not None:
                clauses.append("a.owner_principal=?")
                params.append(owner_principal)
            if doctor_id is not None:
                clauses.append("s.doctor=?")
                params.append(doctor_id)
            where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            visits = [
                mask_visit(r)
                for r in db.execute(VISITS + where_sql + " ORDER BY s.start,a.created", params)
            ]
            revision = db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
            return {"doctors": doctors, "appointments": visits, "revision": revision}

    def changes(self, after: int) -> list[dict[str, Any]]:
        with self._tx() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id, reference, status, created FROM events WHERE id>? ORDER BY id LIMIT 100",
                    (after,),
                )
            ]

    def changes_for_principal(
        self,
        after: int,
        owner_principal: str | None,
        *,
        clinic_id: str | None = "clinic-default",
        doctor_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._tx() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    """
                    SELECT e.id, e.reference, e.status, e.created, e.clinic_id,
                           a.owner_principal AS _owner, s.doctor AS _doctor
                    FROM events e
                    LEFT JOIN appointments a ON a.reference = e.reference
                    LEFT JOIN slots s ON s.id = a.slot_id
                    WHERE e.id > ?
                    ORDER BY e.id
                    LIMIT 100
                    """,
                    (after,),
                )
            ]
            cursor = rows[-1]["id"] if rows else after
            filtered = []
            for r in rows:
                if clinic_id and clinic_id != "*" and (r["clinic_id"] or "clinic-default") != clinic_id:
                    continue
                if owner_principal is not None and r["_owner"] != owner_principal:
                    continue
                if doctor_id is not None and r["_doctor"] != doctor_id:
                    continue
                filtered.append(
                    {
                        "id": r["id"],
                        "reference": r["reference"],
                        "status": r["status"],
                        "created": r["created"],
                        "clinic_id": r["clinic_id"] or "clinic-default",
                    }
                )
            return filtered, cursor

    def receipt(
        self,
        reference: str,
        phone: str,
        *,
        owner_principal: str | None = None,
        clinic_id: str | None = "clinic-default",
        staff_override: bool = False,
    ) -> dict[str, Any] | None:
        with self._tx() as db:
            return latest_sqlite_receipt(
                db,
                reference,
                phone,
                owner_principal=owner_principal,
                clinic_id=clinic_id,
                staff_override=staff_override,
            )

    def lookup_visit_by_reference(
        self, reference: str, *, clinic_id: str | None = "clinic-default"
    ) -> dict[str, Any] | None:
        with self._tx() as db:
            if clinic_id and clinic_id != "*":
                row = db.execute(
                    "SELECT a.reference,a.phone,a.clinic_id,a.owner_principal,a.status,a.slot_id,s.doctor AS doctor_id "
                    "FROM appointments a JOIN slots s ON a.slot_id=s.id WHERE a.reference=? AND a.clinic_id=?",
                    (reference, clinic_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT a.reference,a.phone,a.clinic_id,a.owner_principal,a.status,a.slot_id,s.doctor AS doctor_id "
                    "FROM appointments a JOIN slots s ON a.slot_id=s.id WHERE a.reference=?",
                    (reference,),
                ).fetchone()
            return dict(row) if row else None

    def revoke_token(
        self, jti: str, subject: str, clinic_id: str, revoked_at: str, expires_at: int
    ) -> None:
        with self._tx(True) as db:
            db.execute(
                "INSERT OR IGNORE INTO revoked_tokens(jti, subject, clinic_id, revoked_at, expires_at) VALUES(?,?,?,?,?)",
                (jti, subject, clinic_id, revoked_at, int(expires_at)),
            )

    def is_token_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        with self._tx() as db:
            return (
                db.execute("SELECT 1 FROM revoked_tokens WHERE jti=?", (jti,)).fetchone()
                is not None
            )

    def record_audit(
        self,
        *,
        created: str,
        clinic_id: str,
        actor_subject: str,
        actor_role: str,
        action: str,
        resource_ref: str | None,
        outcome: str,
        detail: str,
    ) -> None:
        with self._tx(True) as db:
            db.execute(
                """INSERT INTO audit_logs(created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail),
            )

    def list_audit_logs(
        self, *, clinic_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        with self._tx() as db:
            if clinic_id and clinic_id != "*":
                rows = db.execute(
                    "SELECT id, created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail "
                    "FROM audit_logs WHERE clinic_id=? ORDER BY id DESC LIMIT ?",
                    (clinic_id, capped),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT id, created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail "
                    "FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (capped,),
                ).fetchall()
            return [dict(r) for r in rows]

    def list_clinics(self) -> list[dict[str, Any]]:
        with self._tx() as db:
            return [
                dict(r)
                for r in db.execute("SELECT id, name, timezone FROM clinics ORDER BY id").fetchall()
            ]

    def lookup_request(self, request: str) -> dict[str, Any] | None:
        with self._tx() as db:
            row = db.execute("SELECT result FROM requests WHERE id=?", (request,)).fetchone()
            return json.loads(row[0]) if row else None

    def owned(
        self,
        phone: str,
        now_iso: str,
        *,
        owner_principal: str | None = None,
        clinic_id: str | None = "clinic-default",
        staff_override: bool = False,
    ) -> list[dict[str, Any]]:
        clinic_clause = "" if clinic_id == "*" or clinic_id is None else " AND a.clinic_id=?"
        clinic_args: tuple[Any, ...] = () if clinic_id == "*" or clinic_id is None else (clinic_id,)
        with self._tx() as db:
            if staff_override:
                rows = db.execute(
                    VISITS
                    + " WHERE a.phone=? AND a.status='Confirmed' AND s.start>?" + clinic_clause + " ORDER BY s.start",
                    (phone, now_iso, *clinic_args),
                )
            elif owner_principal is None:
                rows = db.execute(
                    VISITS
                    + " WHERE a.phone=? AND a.owner_principal IS NULL AND a.status='Confirmed' AND s.start>?" + clinic_clause + " ORDER BY s.start",
                    (phone, now_iso, *clinic_args),
                )
            else:
                rows = db.execute(
                    VISITS
                    + " WHERE a.phone=? AND a.owner_principal=? AND a.status='Confirmed' AND s.start>?" + clinic_clause + " ORDER BY s.start",
                    (phone, owner_principal, now_iso, *clinic_args),
                )
            return [mask_visit(r) for r in rows]

    def mutate(
        self,
        action: str,
        target: str,
        phone: str,
        request: str,
        *,
        now_iso: str,
        signature: str,
        reference: str | None = None,
        source: str | None = None,
        additional: bool = False,
        owner_principal: str | None = None,
        clinic_id: str = "clinic-default",
        staff_override: bool = False,
        make_reference: Any = None,
    ) -> dict[str, Any]:
        with self._tx(True) as db:
            previous = db.execute(
                "SELECT result FROM requests WHERE id=?", (request,)
            ).fetchone()
            if previous:
                saved = json.loads(previous[0])
                if saved.get("signature") != signature:
                    return {"error": "REQUEST_CONFLICT"}
                original = saved["receipt"]
                current = latest_sqlite_receipt(
                    db,
                    original["reference"],
                    phone,
                    owner_principal=saved.get("owner_principal", owner_principal),
                    clinic_id=clinic_id,
                    staff_override=staff_override,
                )
                if not current:
                    return {"error": "APPOINTMENT_NOT_FOUND"}
                if current["revision"] != original.get("revision"):
                    return {"receipt": current}
                return {"receipt": original}

            record_owner = owner_principal
            previous_start = None
            if action in {"book", "move"}:
                slot = db.execute(
                    "SELECT * FROM slots WHERE id=? AND clinic_id=? AND start>?",
                    (target, clinic_id, now_iso),
                ).fetchone()
                if not slot:
                    return {"error": "SLOT_UNAVAILABLE"}
                taken = db.execute(
                    "SELECT reference,phone,owner_principal,clinic_id FROM appointments WHERE slot_id=? AND status='Confirmed'",
                    (target,),
                ).fetchone()
                if action == "move":
                    ref = reference
                    if staff_override:
                        visit = db.execute(
                            VISITS
                            + " WHERE a.reference=? AND a.phone=? AND a.clinic_id=? AND a.status='Confirmed' AND s.start>?",
                            (ref, phone, clinic_id, now_iso),
                        ).fetchone()
                    elif owner_principal is None:
                        visit = db.execute(
                            VISITS
                            + " WHERE a.reference=? AND a.phone=? AND a.clinic_id=? AND a.owner_principal IS NULL AND a.status='Confirmed' AND s.start>?",
                            (ref, phone, clinic_id, now_iso),
                        ).fetchone()
                    else:
                        visit = db.execute(
                            VISITS
                            + " WHERE a.reference=? AND a.phone=? AND a.clinic_id=? AND a.owner_principal=? AND a.status='Confirmed' AND s.start>?",
                            (ref, phone, clinic_id, owner_principal, now_iso),
                        ).fetchone()
                    if not visit:
                        return {"error": "APPOINTMENT_NOT_FOUND"}
                    if staff_override:
                        owner_row = db.execute(
                            "SELECT owner_principal FROM appointments WHERE reference=?",
                            (ref,),
                        ).fetchone()
                        if owner_row is not None:
                            record_owner = owner_row["owner_principal"]
                    changed = visit["slot_id"] != target
                    if changed and visit["slot_id"] != source:
                        return {
                            "error": "APPOINTMENT_CHANGED",
                            "instruction": "Look up the current visit and confirm which time to move.",
                        }
                    if taken and taken["reference"] != ref:
                        return {"error": "SLOT_UNAVAILABLE"}
                    if changed:
                        previous_start = visit["start"]
                        db.execute(
                            "UPDATE appointments SET slot_id=? WHERE reference=?",
                            (target, ref),
                        )
                else:
                    if taken and (
                        taken["clinic_id"] != clinic_id
                        or taken["phone"] != phone
                        or (not staff_override and taken["owner_principal"] != owner_principal)
                    ):
                        return {"error": "SLOT_UNAVAILABLE"}
                    if not taken and not additional:
                        if staff_override:
                            existing = db.execute(
                                VISITS
                                + " WHERE a.phone=? AND a.clinic_id=? AND a.status='Confirmed' AND s.doctor=? AND substr(s.start,1,10)=?",
                                (phone, clinic_id, slot["doctor"], slot["start"][:10]),
                            ).fetchall()
                        elif owner_principal is None:
                            existing = db.execute(
                                VISITS
                                + " WHERE a.phone=? AND a.clinic_id=? AND a.owner_principal IS NULL AND a.status='Confirmed' AND s.doctor=? AND substr(s.start,1,10)=?",
                                (phone, clinic_id, slot["doctor"], slot["start"][:10]),
                            ).fetchall()
                        else:
                            existing = db.execute(
                                VISITS
                                + " WHERE a.phone=? AND a.clinic_id=? AND a.owner_principal=? AND a.status='Confirmed' AND s.doctor=? AND substr(s.start,1,10)=?",
                                (phone, clinic_id, owner_principal, slot["doctor"], slot["start"][:10]),
                            ).fetchall()
                        if existing:
                            return {
                                "error": "EXISTING_VISIT",
                                "choices": [mask_visit(v) for v in existing],
                                "instruction": "If moving the existing visit use reschedule_appointment. For a separate visit ask the caller to say they want an additional appointment.",
                            }
                    ref = taken["reference"] if taken else make_reference()
                    changed = not taken
                    if changed:
                        db.execute(
                            "INSERT INTO appointments(reference,slot_id,phone,owner_principal,clinic_id,status,created,cancelled) VALUES(?,?,?,?,?,'Confirmed',?,NULL)",
                            (ref, target, phone, owner_principal, clinic_id, now_iso),
                        )
                    elif taken and staff_override:
                        record_owner = taken["owner_principal"]
            elif action == "cancel":
                ref = target
                if staff_override:
                    owner_row = db.execute(
                        "SELECT owner_principal FROM appointments WHERE reference=? AND clinic_id=?",
                        (ref, clinic_id),
                    ).fetchone()
                    if owner_row is not None:
                        record_owner = owner_row["owner_principal"]
                    changed = db.execute(
                        """UPDATE appointments SET status='Cancelled',cancelled=? WHERE reference=? AND phone=? AND clinic_id=?
                           AND status='Confirmed' AND (? IS NULL OR slot_id=?) AND slot_id IN (SELECT id FROM slots WHERE start>?)""",
                        (now_iso, ref, phone, clinic_id, source, source, now_iso),
                    ).rowcount
                elif owner_principal is None:
                    changed = db.execute(
                        """UPDATE appointments SET status='Cancelled',cancelled=? WHERE reference=? AND phone=? AND clinic_id=? AND owner_principal IS NULL
                           AND status='Confirmed' AND (? IS NULL OR slot_id=?) AND slot_id IN (SELECT id FROM slots WHERE start>?)""",
                        (now_iso, ref, phone, clinic_id, source, source, now_iso),
                    ).rowcount
                else:
                    changed = db.execute(
                        """UPDATE appointments SET status='Cancelled',cancelled=? WHERE reference=? AND phone=? AND clinic_id=? AND owner_principal=?
                           AND status='Confirmed' AND (? IS NULL OR slot_id=?) AND slot_id IN (SELECT id FROM slots WHERE start>?)""",
                        (now_iso, ref, phone, clinic_id, owner_principal, source, source, now_iso),
                    ).rowcount
                if not changed:
                    return {"error": "APPOINTMENT_NOT_FOUND"}
            else:
                raise ValueError("Unknown appointment action")

            if changed:
                db.execute(
                    "INSERT INTO events(reference,status,created,clinic_id) VALUES(?,?,?,?)",
                    (
                        ref,
                        "Rescheduled"
                        if previous_start
                        else "Cancelled"
                        if action == "cancel"
                        else "Confirmed",
                        now_iso,
                        clinic_id,
                    ),
                )
            receipt = latest_sqlite_receipt(
                db,
                ref,
                phone,
                owner_principal=record_owner,
                clinic_id=clinic_id,
                staff_override=staff_override,
            )
            if previous_start:
                receipt["previous_start"] = previous_start
            result = {"receipt": receipt}
            db.execute(
                "INSERT INTO requests VALUES(?,?)",
                (
                    request,
                    json.dumps(
                        {
                            **result,
                            "signature": signature,
                            "owner_principal": record_owner,
                            "clinic_id": clinic_id,
                        }
                    ),
                ),
            )
        return result

    def check_rate_limit(
        self,
        bucket: str,
        actor_key: str,
        *,
        limit: int,
        window_seconds: int = 60,
    ) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = _epoch_time.time()
        bucket_key = f"{bucket}:{actor_key}"
        with self._tx(True) as db:
            row = db.execute(
                "SELECT window_start, hits FROM rate_limits WHERE bucket_key=?",
                (bucket_key,),
            ).fetchone()
            if row is None or (now - float(row["window_start"])) >= float(window_seconds):
                db.execute(
                    "INSERT OR REPLACE INTO rate_limits(bucket_key, window_start, hits) VALUES(?,?,1)",
                    (bucket_key, now),
                )
                return True, 0
            new_hits = int(row["hits"]) + 1
            if new_hits > limit:
                retry_after = max(1, int(window_seconds - (now - float(row["window_start"]))) + 1)
                return False, retry_after
            db.execute(
                "UPDATE rate_limits SET hits=? WHERE bucket_key=?",
                (new_hits, bucket_key),
            )
            return True, 0
