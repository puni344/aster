"""SQLite reference persistence adapter preserving Aster's single-file behavior."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta
from typing import Any

DOCTORS_QUERY = "SELECT * FROM doctors ORDER BY rowid"
VISITS = (
    "SELECT a.reference,a.status,a.phone,s.start,s.id AS slot_id,d.name,d.specialty "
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
) -> dict[str, Any] | None:
    if owner_principal is None:
        row = db.execute(
            VISITS + " WHERE a.reference=? AND a.phone=? AND a.owner_principal IS NULL",
            (reference, phone),
        ).fetchone()
    else:
        row = db.execute(
            VISITS + " WHERE a.reference=? AND a.phone=? AND a.owner_principal=?",
            (reference, phone, owner_principal),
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
                CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, result TEXT NOT NULL);
                """
            )
            cols = {r["name"] for r in db.execute("PRAGMA table_info(appointments)").fetchall()}
            if "owner_principal" not in cols:
                db.execute("ALTER TABLE appointments ADD COLUMN owner_principal TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS appointments_phone_status ON appointments(phone, status)"
            )
            db.executemany("INSERT OR IGNORE INTO doctors VALUES(?,?,?,?)", self._doctors)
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

    def ensure_day_slots(self, day, hours, zone, doctors, now_fn) -> None:
        if not now_fn().date() <= day <= now_fn().date() + timedelta(days=30):
            return
        with self._tx() as db:
            if db.execute(
                "SELECT 1 FROM slots WHERE start LIKE ? LIMIT 1", (f"{day}%",)
            ).fetchone():
                return
        with self._tx(True) as db:
            for index, (doctor, _, _, _) in enumerate(doctors):
                for hour in hours:
                    start = datetime.combine(day, time(hour, (index % 3) * 10), zone)
                    db.execute(
                        "INSERT OR IGNORE INTO slots VALUES(?,?,?)",
                        (f"{doctor}-{day}-{hour}", doctor, start.isoformat()),
                    )

    def fetch_snapshot_rows(
        self, day, now_iso: str, *, owner_principal: str | None = None
    ) -> dict[str, Any]:
        with self._tx() as db:
            doctors = [dict(r) for r in db.execute(DOCTORS_QUERY)]
            for doctor in doctors:
                doctor["slots"] = [
                    dict(r)
                    for r in db.execute(
                        """SELECT s.id,s.start,
                        CASE WHEN a.reference IS NOT NULL THEN 'Booked' WHEN s.start<=? THEN 'Past' ELSE 'Open' END AS status
                        FROM slots s LEFT JOIN appointments a ON a.slot_id=s.id AND a.status='Confirmed'
                        WHERE s.doctor=? AND s.start LIKE ? ORDER BY s.start""",
                        (now_iso, doctor["id"], f"{day}%"),
                    )
                ]
            if owner_principal is not None:
                visits = [
                    mask_visit(r)
                    for r in db.execute(
                        VISITS
                        + " WHERE a.owner_principal=? ORDER BY s.start,a.created",
                        (owner_principal,),
                    )
                ]
            else:
                visits = [
                    mask_visit(r) for r in db.execute(VISITS + " ORDER BY s.start,a.created")
                ]
            revision = db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
            return {"doctors": doctors, "appointments": visits, "revision": revision}

    def changes(self, after: int) -> list[dict[str, Any]]:
        with self._tx() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM events WHERE id>? ORDER BY id LIMIT 100", (after,)
                )
            ]

    def changes_for_principal(
        self, after: int, owner_principal: str
    ) -> tuple[list[dict[str, Any]], int]:
        with self._tx() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    """
                    SELECT e.id, e.reference, e.status, e.created, a.owner_principal AS _owner
                    FROM events e
                    LEFT JOIN appointments a ON a.reference = e.reference
                    WHERE e.id > ?
                    ORDER BY e.id
                    LIMIT 100
                    """,
                    (after,),
                )
            ]
            cursor = rows[-1]["id"] if rows else after
            filtered = [
                {
                    "id": r["id"],
                    "reference": r["reference"],
                    "status": r["status"],
                    "created": r["created"],
                }
                for r in rows
                if r["_owner"] == owner_principal
            ]
            return filtered, cursor

    def receipt(
        self, reference: str, phone: str, *, owner_principal: str | None = None
    ) -> dict[str, Any] | None:
        with self._tx() as db:
            return latest_sqlite_receipt(
                db, reference, phone, owner_principal=owner_principal
            )

    def lookup_request(self, request: str) -> dict[str, Any] | None:
        with self._tx() as db:
            row = db.execute("SELECT result FROM requests WHERE id=?", (request,)).fetchone()
            return json.loads(row[0]) if row else None

    def owned(
        self, phone: str, now_iso: str, *, owner_principal: str | None = None
    ) -> list[dict[str, Any]]:
        with self._tx() as db:
            if owner_principal is None:
                rows = db.execute(
                    VISITS
                    + " WHERE a.phone=? AND a.owner_principal IS NULL AND a.status='Confirmed' AND s.start>? ORDER BY s.start",
                    (phone, now_iso),
                )
            else:
                rows = db.execute(
                    VISITS
                    + " WHERE a.phone=? AND a.owner_principal=? AND a.status='Confirmed' AND s.start>? ORDER BY s.start",
                    (phone, owner_principal, now_iso),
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
                    owner_principal=owner_principal,
                )
                if not current:
                    return {"error": "APPOINTMENT_NOT_FOUND"}
                if current["revision"] != original.get("revision"):
                    return {"receipt": current}
                return {"receipt": original}

            previous_start = None
            if action in {"book", "move"}:
                slot = db.execute(
                    "SELECT * FROM slots WHERE id=? AND start>?", (target, now_iso)
                ).fetchone()
                if not slot:
                    return {"error": "SLOT_UNAVAILABLE"}
                taken = db.execute(
                    "SELECT reference,phone,owner_principal FROM appointments WHERE slot_id=? AND status='Confirmed'",
                    (target,),
                ).fetchone()
                if action == "move":
                    ref = reference
                    if owner_principal is None:
                        visit = db.execute(
                            VISITS
                            + " WHERE a.reference=? AND a.phone=? AND a.owner_principal IS NULL AND a.status='Confirmed' AND s.start>?",
                            (ref, phone, now_iso),
                        ).fetchone()
                    else:
                        visit = db.execute(
                            VISITS
                            + " WHERE a.reference=? AND a.phone=? AND a.owner_principal=? AND a.status='Confirmed' AND s.start>?",
                            (ref, phone, owner_principal, now_iso),
                        ).fetchone()
                    if not visit:
                        return {"error": "APPOINTMENT_NOT_FOUND"}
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
                        taken["phone"] != phone or taken["owner_principal"] != owner_principal
                    ):
                        return {"error": "SLOT_UNAVAILABLE"}
                    if not taken and not additional:
                        if owner_principal is None:
                            existing = db.execute(
                                VISITS
                                + " WHERE a.phone=? AND a.owner_principal IS NULL AND a.status='Confirmed' AND s.doctor=? AND substr(s.start,1,10)=?",
                                (phone, slot["doctor"], slot["start"][:10]),
                            ).fetchall()
                        else:
                            existing = db.execute(
                                VISITS
                                + " WHERE a.phone=? AND a.owner_principal=? AND a.status='Confirmed' AND s.doctor=? AND substr(s.start,1,10)=?",
                                (phone, owner_principal, slot["doctor"], slot["start"][:10]),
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
                            "INSERT INTO appointments(reference,slot_id,phone,owner_principal,status,created,cancelled) VALUES(?,?,?,?,'Confirmed',?,NULL)",
                            (ref, target, phone, owner_principal, now_iso),
                        )
            elif action == "cancel":
                ref = target
                if owner_principal is None:
                    changed = db.execute(
                        """UPDATE appointments SET status='Cancelled',cancelled=? WHERE reference=? AND phone=? AND owner_principal IS NULL
                           AND status='Confirmed' AND (? IS NULL OR slot_id=?) AND slot_id IN (SELECT id FROM slots WHERE start>?)""",
                        (now_iso, ref, phone, source, source, now_iso),
                    ).rowcount
                else:
                    changed = db.execute(
                        """UPDATE appointments SET status='Cancelled',cancelled=? WHERE reference=? AND phone=? AND owner_principal=?
                           AND status='Confirmed' AND (? IS NULL OR slot_id=?) AND slot_id IN (SELECT id FROM slots WHERE start>?)""",
                        (now_iso, ref, phone, owner_principal, source, source, now_iso),
                    ).rowcount
                if not changed:
                    return {"error": "APPOINTMENT_NOT_FOUND"}
            else:
                raise ValueError("Unknown appointment action")

            if changed:
                db.execute(
                    "INSERT INTO events(reference,status,created) VALUES(?,?,?)",
                    (
                        ref,
                        "Rescheduled"
                        if previous_start
                        else "Cancelled"
                        if action == "cancel"
                        else "Confirmed",
                        now_iso,
                    ),
                )
            receipt = latest_sqlite_receipt(
                db, ref, phone, owner_principal=owner_principal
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
                            "owner_principal": owner_principal,
                        }
                    ),
                ),
            )
        return result
