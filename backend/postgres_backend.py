"""PostgreSQL 16 persistence adapter with versioned migrations, pooling, and row locking."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager, suppress
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from .store import StorageUnavailableError

ZONE = ZoneInfo("Asia/Kolkata")
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATION_LOCK_KEY = 739104218

VISITS = (
    "SELECT a.reference, a.status, a.phone, a.clinic_id, s.doctor AS doctor_id, s.start, s.id AS slot_id, d.name, d.specialty "
    "FROM appointments a JOIN slots s ON a.slot_id = s.id JOIN doctors d ON s.doctor = d.id"
)

TRANSIENT_SQLSTATES = {"57014", "57P01", "57P02", "57P03", "08000", "08001", "08003", "08006"}


def _iso_ist(value: datetime | str) -> str:
    if isinstance(value, str):
        return value
    return value.astimezone(ZONE).isoformat()


def _mask_pg_visit(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["phone"] = "•••• " + out["phone"][-4:]
    if "start" in out and out["start"] is not None:
        out["start"] = _iso_ist(out["start"])
    return out


def _map_pg_error(exc: Exception) -> Exception:
    if isinstance(exc, StorageUnavailableError):
        return exc
    if isinstance(exc, PoolTimeout):
        return StorageUnavailableError("PostgreSQL pool timeout exceeded", code="POOL_TIMEOUT", cause=exc)
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(exc, psycopg.OperationalError) or sqlstate in TRANSIENT_SQLSTATES:
        return StorageUnavailableError(
            f"PostgreSQL unavailable ({sqlstate or type(exc).__name__})",
            code=sqlstate or "PG_UNAVAILABLE",
            cause=exc,
        )
    return exc


def _load_migrations(migrations_dir: Path = MIGRATIONS_DIR) -> list[tuple[int, str, str, str]]:
    files: list[tuple[int, str, str, str]] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        m = re.match(r"^(\d+)_(.+)\.sql$", path.name)
        if not m:
            continue
        sql = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        files.append((int(m.group(1)), path.name, sql, checksum))
    return sorted(files, key=lambda item: item[0])


def run_pg_migrations(
    conn: psycopg.Connection,
    migrations_dir: Path = MIGRATIONS_DIR,
    *,
    migration_statement_timeout_ms: int = 30000,
    migration_lock_timeout_ms: int = 15000,
) -> int:
    """Apply versioned SQL migrations cleanly under advisory lock with isolated timeout."""
    migrations = _load_migrations(migrations_dir)
    prev_timeout: str | None = None
    prev_lock_timeout: str | None = None
    lock_held = False
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW statement_timeout")
            row = cur.fetchone()
            prev_timeout = row[0] if isinstance(row, tuple) else row["statement_timeout"]
            cur.execute("SHOW lock_timeout")
            lrow = cur.fetchone()
            prev_lock_timeout = lrow[0] if isinstance(lrow, tuple) else lrow["lock_timeout"]
            cur.execute(
                "SELECT set_config('statement_timeout', %s, false)",
                (str(int(migration_statement_timeout_ms)),),
            )
            cur.execute(
                "SELECT set_config('lock_timeout', %s, false)",
                (str(int(migration_lock_timeout_ms)),),
            )
            cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
            lock_held = True
            conn.commit()

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            conn.commit()

            cur.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version ASC")
            applied = {
                int(r[0] if isinstance(r, tuple) else r["version"]): (
                    r[1] if isinstance(r, tuple) else r["name"],
                    r[2] if isinstance(r, tuple) else r["checksum"],
                )
                for r in cur.fetchall()
            }
            conn.commit()
            disk = {ver: (name, checksum) for ver, name, _, checksum in migrations}
            for ver, (name, checksum) in applied.items():
                if ver not in disk:
                    raise RuntimeError(f"Unknown applied migration version {ver} ({name})")
                if disk[ver][1] != checksum:
                    raise RuntimeError(f"Migration checksum mismatch for {ver} ({name})")

            for ver, name, sql, checksum in migrations:
                if ver in applied:
                    continue
                with conn.transaction():
                    cur.execute(sql)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                        (ver, name, checksum),
                    )
        return migrations[-1][0] if migrations else 0
    finally:
        if lock_held:
            with suppress(psycopg.Error):
                conn.rollback()
            with suppress(psycopg.Error):
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
                conn.commit()
        if prev_lock_timeout is not None:
            with suppress(psycopg.Error):
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('lock_timeout', %s, false)", (prev_lock_timeout,))
                conn.commit()
        if prev_timeout is not None:
            with suppress(psycopg.Error):
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('statement_timeout', %s, false)", (prev_timeout,))
                conn.commit()


def _latest_pg_receipt(
    cur: psycopg.Cursor[dict[str, Any]],
    reference: str,
    phone: str,
    *,
    owner_principal: str | None = None,
    clinic_id: str | None = "clinic-default",
    staff_override: bool = False,
) -> dict[str, Any] | None:
    clinic_clause = "" if clinic_id == "*" or clinic_id is None else " AND a.clinic_id = %s"
    clinic_args: tuple[Any, ...] = () if clinic_id == "*" or clinic_id is None else (clinic_id,)
    if staff_override:
        cur.execute(
            VISITS + " WHERE a.reference = %s AND a.phone = %s" + clinic_clause,
            (reference, phone, *clinic_args),
        )
    else:
        cur.execute(
            VISITS
            + " WHERE a.reference = %s AND a.phone = %s AND a.owner_principal IS NOT DISTINCT FROM %s"
            + clinic_clause,
            (reference, phone, owner_principal, *clinic_args),
        )
    row = cur.fetchone()
    if not row:
        return None
    result = _mask_pg_visit(row)
    cur.execute("SELECT COALESCE(MAX(id), 0) AS rev FROM events WHERE reference = %s", (reference,))
    rev_row = cur.fetchone()
    result["revision"] = int(rev_row["rev"] if rev_row else 0)
    return result


class PostgresClinicBackend:
    """PostgreSQL 16 implementation of ClinicBackend backed by psycopg_pool."""

    backend_name = "postgres"

    def __init__(
        self,
        dsn: str,
        doctors: list[tuple[str, str, str, int]],
        *,
        min_size: int = 1,
        max_size: int = 10,
        connect_timeout: int = 5,
        statement_timeout_ms: int = 5000,
        auto_migrate: bool = True,
        migrations_dir: Path = MIGRATIONS_DIR,
    ):
        if not dsn:
            raise StorageUnavailableError("DATABASE_URL is required for PostgreSQL backend", code="MISSING_DSN")
        self.dsn = dsn
        self._doctors = doctors
        self.min_size = min_size
        self.max_size = max_size
        self.connect_timeout = connect_timeout
        self.statement_timeout_ms = statement_timeout_ms
        self.auto_migrate = auto_migrate
        self.migrations_dir = migrations_dir
        self._closed = False
        self._schema_version = 0
        self.pool = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=float(connect_timeout),
            open=False,
            kwargs={
                "connect_timeout": int(connect_timeout),
                "options": f"-c statement_timeout={int(statement_timeout_ms)}",
                "row_factory": dict_row,
            },
        )

    @contextmanager
    def _connection(self):
        if self._closed:
            raise StorageUnavailableError("PostgreSQL backend is closed", code="STORE_CLOSED")
        try:
            with self.pool.connection(timeout=float(self.connect_timeout)) as conn:
                yield conn
        except Exception as exc:
            mapped = _map_pg_error(exc)
            if mapped is exc:
                raise
            raise mapped from exc

    def init(self) -> None:
        try:
            self.pool.open(wait=True, timeout=float(self.connect_timeout))
            with self._connection() as conn:
                if self.auto_migrate:
                    self._schema_version = run_pg_migrations(conn, self.migrations_dir)
                else:
                    expected = _load_migrations(self.migrations_dir)
                    with conn.cursor() as cur:
                        cur.execute("SELECT MAX(version) AS v FROM schema_migrations")
                        row = cur.fetchone()
                        self._schema_version = int(row["v"] or 0) if row else 0
                    conn.commit()
                    if expected and self._schema_version < expected[-1][0]:
                        raise StorageUnavailableError("PostgreSQL schema migrations are pending", code="PENDING_MIGRATIONS")
                with conn.transaction(), conn.cursor() as cur:
                    for doc in self._doctors:
                        cur.execute(
                            "INSERT INTO doctors(id, name, specialty, duration) VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                            doc,
                        )
        except Exception as exc:
            with suppress(OSError, psycopg.Error):
                self.pool.close()
            mapped = _map_pg_error(exc)
            if mapped is exc:
                raise
            raise mapped from exc

    def close(self) -> None:
        self._closed = True
        with suppress(OSError, psycopg.Error):
            self.pool.close()

    def health_check(self) -> dict[str, Any]:
        if self._closed:
            return {"ok": False, "backend": self.backend_name, "error": "store closed"}
        try:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.execute("SELECT COALESCE(MAX(version), 0) AS ver FROM schema_migrations")
                ver = int(cur.fetchone()["ver"])
                cur.execute("SELECT COUNT(*) AS n FROM doctors")
                doctors = int(cur.fetchone()["n"])
            return {
                "ok": True,
                "backend": self.backend_name,
                "schema_version": ver,
                "doctors": doctors,
            }
        except (StorageUnavailableError, psycopg.Error, OSError) as exc:
            return {"ok": False, "backend": self.backend_name, "error": str(exc)}

    def ensure_day_slots(
        self, day, hours, zone, doctors, now_fn, *, clinic_id: str = "clinic-default"
    ) -> None:
        if not now_fn().date() <= day <= now_fn().date() + timedelta(days=30):
            return
        day_start = datetime.combine(day, time(0, 0), zone)
        day_end = day_start + timedelta(days=1)
        prefix = "" if clinic_id == "clinic-default" else f"{clinic_id}:"
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM slots WHERE clinic_id = %s AND start >= %s AND start < %s LIMIT 1",
                (clinic_id, day_start, day_end),
            )
            if cur.fetchone():
                return
            rows = []
            for index, (doctor, _, _, _) in enumerate(doctors):
                for hour in hours:
                    start = datetime.combine(day, time(hour, (index % 3) * 10), zone)
                    rows.append((f"{prefix}{doctor}-{day}-{hour}", doctor, start, clinic_id))
            rows.sort(key=lambda item: item[0])
            cur.executemany(
                "INSERT INTO slots(id, doctor, start, clinic_id) VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                rows,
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
        now_dt = datetime.fromisoformat(now_iso)
        day_start = datetime.combine(day, time(0, 0), ZONE)
        day_end = day_start + timedelta(days=1)
        slot_clinic = "clinic-default" if not clinic_id or clinic_id == "*" else clinic_id
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT id, name, specialty, duration FROM doctors ORDER BY id ASC")
            # Preserve deterministic DOCTORS order in snapshot matching SQLite order
            order = {doc_id: idx for idx, (doc_id, *_rest) in enumerate(self._doctors)}
            doctors = sorted(cur.fetchall(), key=lambda d: order.get(d["id"], 999))
            for doctor in doctors:
                cur.execute(
                    """
                    SELECT s.id, s.start,
                        CASE
                            WHEN a.reference IS NOT NULL THEN 'Booked'
                            WHEN s.start <= %s THEN 'Past'
                            ELSE 'Open'
                        END AS status
                    FROM slots s
                    LEFT JOIN appointments a ON a.slot_id = s.id AND a.status = 'Confirmed'
                    WHERE s.doctor = %s AND s.clinic_id = %s AND s.start >= %s AND s.start < %s
                    ORDER BY s.start ASC
                    """,
                    (now_dt, doctor["id"], slot_clinic, day_start, day_end),
                )
                doctor["slots"] = [
                    {"id": r["id"], "start": _iso_ist(r["start"]), "status": r["status"]}
                    for r in cur.fetchall()
                ]
            clauses: list[str] = []
            params: list[Any] = []
            if clinic_id and clinic_id != "*":
                clauses.append("a.clinic_id = %s")
                params.append(clinic_id)
            if owner_principal is not None:
                clauses.append("a.owner_principal = %s")
                params.append(owner_principal)
            if doctor_id is not None:
                clauses.append("s.doctor = %s")
                params.append(doctor_id)
            where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            cur.execute(VISITS + where_sql + " ORDER BY s.start ASC, a.created ASC", tuple(params))
            visits = [_mask_pg_visit(r) for r in cur.fetchall()]
            cur.execute("SELECT COALESCE(MAX(id), 0) AS rev FROM events")
            revision = int(cur.fetchone()["rev"])
        return {"doctors": doctors, "appointments": visits, "revision": revision}

    def changes(self, after: int) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, reference, status, created
                FROM events
                WHERE id > %s
                ORDER BY id ASC
                LIMIT 100
                """,
                (after,),
            )
            return [
                {
                    "id": int(r["id"]),
                    "reference": r["reference"],
                    "status": r["status"],
                    "created": _iso_ist(r["created"]),
                }
                for r in cur.fetchall()
            ]

    def changes_for_principal(
        self,
        after: int,
        owner_principal: str | None,
        *,
        clinic_id: str | None = "clinic-default",
        doctor_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.id, e.reference, e.status, e.created, e.clinic_id,
                       a.owner_principal AS _owner, s.doctor AS _doctor
                FROM events e
                LEFT JOIN appointments a ON a.reference = e.reference
                LEFT JOIN slots s ON s.id = a.slot_id
                WHERE e.id > %s
                ORDER BY e.id ASC
                LIMIT 100
                """,
                (after,),
            )
            rows = cur.fetchall()
            cursor = int(rows[-1]["id"]) if rows else after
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
                        "id": int(r["id"]),
                        "reference": r["reference"],
                        "status": r["status"],
                        "created": _iso_ist(r["created"]),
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
        with self._connection() as conn, conn.cursor() as cur:
            return _latest_pg_receipt(
                cur,
                reference,
                phone,
                owner_principal=owner_principal,
                clinic_id=clinic_id,
                staff_override=staff_override,
            )

    def lookup_visit_by_reference(
        self, reference: str, *, clinic_id: str | None = "clinic-default"
    ) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
            if clinic_id and clinic_id != "*":
                cur.execute(
                    "SELECT a.reference, a.phone, a.clinic_id, a.owner_principal, a.status, a.slot_id, s.doctor AS doctor_id "
                    "FROM appointments a JOIN slots s ON a.slot_id = s.id WHERE a.reference = %s AND a.clinic_id = %s",
                    (reference, clinic_id),
                )
            else:
                cur.execute(
                    "SELECT a.reference, a.phone, a.clinic_id, a.owner_principal, a.status, a.slot_id, s.doctor AS doctor_id "
                    "FROM appointments a JOIN slots s ON a.slot_id = s.id WHERE a.reference = %s",
                    (reference,),
                )
            row = cur.fetchone()
            return dict(row) if row else None

    def revoke_token(
        self, jti: str, subject: str, clinic_id: str, revoked_at: str, expires_at: int
    ) -> None:
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO revoked_tokens(jti, subject, clinic_id, revoked_at, expires_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (jti) DO NOTHING
                """,
                (jti, subject, clinic_id, datetime.fromisoformat(revoked_at), int(expires_at)),
            )

    def is_token_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM revoked_tokens WHERE jti = %s", (jti,))
            return cur.fetchone() is not None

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
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO audit_logs(created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    datetime.fromisoformat(created),
                    clinic_id,
                    actor_subject,
                    actor_role,
                    action,
                    resource_ref,
                    outcome,
                    detail,
                ),
            )

    def list_audit_logs(
        self, *, clinic_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        with self._connection() as conn, conn.cursor() as cur:
            if clinic_id and clinic_id != "*":
                cur.execute(
                    """
                    SELECT id, created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail
                    FROM audit_logs
                    WHERE clinic_id = %s
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (clinic_id, capped),
                )
            else:
                cur.execute(
                    """
                    SELECT id, created, clinic_id, actor_subject, actor_role, action, resource_ref, outcome, detail
                    FROM audit_logs
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    (capped,),
                )
            return [
                {
                    "id": int(r["id"]),
                    "created": _iso_ist(r["created"]),
                    "clinic_id": r["clinic_id"],
                    "actor_subject": r["actor_subject"],
                    "actor_role": r["actor_role"],
                    "action": r["action"],
                    "resource_ref": r["resource_ref"],
                    "outcome": r["outcome"],
                    "detail": r["detail"],
                }
                for r in cur.fetchall()
            ]

    def list_clinics(self) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, name, timezone FROM clinics ORDER BY id ASC")
            return [dict(r) for r in cur.fetchall()]

    def lookup_request(self, request: str) -> dict[str, Any] | None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT result FROM requests WHERE id = %s", (request,))
            row = cur.fetchone()
            if not row:
                return None
            saved = row["result"]
            return json.loads(saved) if isinstance(saved, str) else dict(saved)

    def owned(
        self,
        phone: str,
        now_iso: str,
        *,
        owner_principal: str | None = None,
        clinic_id: str | None = "clinic-default",
        staff_override: bool = False,
    ) -> list[dict[str, Any]]:
        now_dt = datetime.fromisoformat(now_iso)
        clinic_clause = "" if clinic_id == "*" or clinic_id is None else " AND a.clinic_id = %s"
        clinic_args: tuple[Any, ...] = () if clinic_id == "*" or clinic_id is None else (clinic_id,)
        with self._connection() as conn, conn.cursor() as cur:
            if staff_override:
                cur.execute(
                    VISITS
                    + " WHERE a.phone = %s AND a.status = 'Confirmed' AND s.start > %s"
                    + clinic_clause
                    + " ORDER BY s.start ASC",
                    (phone, now_dt, *clinic_args),
                )
            else:
                cur.execute(
                    VISITS
                    + " WHERE a.phone = %s AND a.owner_principal IS NOT DISTINCT FROM %s"
                    + " AND a.status = 'Confirmed' AND s.start > %s"
                    + clinic_clause
                    + " ORDER BY s.start ASC",
                    (phone, owner_principal, now_dt, *clinic_args),
                )
            return [_mask_pg_visit(r) for r in cur.fetchall()]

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
        now_dt = datetime.fromisoformat(now_iso)
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (request,))
            cur.execute("SELECT result FROM requests WHERE id = %s", (request,))
            previous = cur.fetchone()
            if previous:
                saved = previous["result"]
                if isinstance(saved, str):
                    saved = json.loads(saved)
                if saved.get("signature") != signature:
                    return {"error": "REQUEST_CONFLICT"}
                original = saved["receipt"]
                current = _latest_pg_receipt(
                    cur,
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
                lock_ids = sorted({s for s in (target, source) if s})
                if lock_ids:
                    cur.execute(
                        "SELECT id, doctor, start FROM slots WHERE id = ANY(%s) ORDER BY id ASC FOR UPDATE",
                        (lock_ids,),
                    )
                    cur.fetchall()
                cur.execute(
                    "SELECT id, doctor, start FROM slots WHERE id = %s AND clinic_id = %s AND start > %s",
                    (target, clinic_id, now_dt),
                )
                slot = cur.fetchone()
                if not slot:
                    return {"error": "SLOT_UNAVAILABLE"}
                cur.execute(
                    "SELECT reference, phone, owner_principal, clinic_id FROM appointments WHERE slot_id = %s AND status = 'Confirmed' FOR UPDATE",
                    (target,),
                )
                taken = cur.fetchone()

                if action == "move":
                    ref = reference
                    if staff_override:
                        cur.execute(
                            VISITS
                            + " WHERE a.reference = %s AND a.phone = %s AND a.clinic_id = %s"
                            + " AND a.status = 'Confirmed' AND s.start > %s FOR UPDATE OF a",
                            (ref, phone, clinic_id, now_dt),
                        )
                    else:
                        cur.execute(
                            VISITS
                            + " WHERE a.reference = %s AND a.phone = %s AND a.owner_principal IS NOT DISTINCT FROM %s AND a.clinic_id = %s"
                            + " AND a.status = 'Confirmed' AND s.start > %s FOR UPDATE OF a",
                            (ref, phone, owner_principal, clinic_id, now_dt),
                        )
                    visit = cur.fetchone()
                    if not visit:
                        return {"error": "APPOINTMENT_NOT_FOUND"}
                    if staff_override:
                        cur.execute(
                            "SELECT owner_principal FROM appointments WHERE reference = %s",
                            (ref,),
                        )
                        owner_row = cur.fetchone()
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
                        previous_start = _iso_ist(visit["start"])
                        try:
                            with conn.transaction():
                                cur.execute(
                                    "UPDATE appointments SET slot_id = %s WHERE reference = %s",
                                    (target, ref),
                                )
                        except psycopg.errors.UniqueViolation:
                            return {"error": "SLOT_UNAVAILABLE"}
                else:
                    if taken and (
                        taken["clinic_id"] != clinic_id
                        or taken["phone"] != phone
                        or (not staff_override and taken["owner_principal"] != owner_principal)
                    ):
                        return {"error": "SLOT_UNAVAILABLE"}
                    if not taken and not additional:
                        slot_day = _iso_ist(slot["start"])[:10]
                        if staff_override:
                            cur.execute(
                                VISITS
                                + " WHERE a.phone = %s AND a.clinic_id = %s"
                                + " AND a.status = 'Confirmed' AND s.doctor = %s"
                                + " AND to_char(s.start AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD') = %s",
                                (phone, clinic_id, slot["doctor"], slot_day),
                            )
                        else:
                            cur.execute(
                                VISITS
                                + " WHERE a.phone = %s AND a.owner_principal IS NOT DISTINCT FROM %s AND a.clinic_id = %s"
                                + " AND a.status = 'Confirmed' AND s.doctor = %s"
                                + " AND to_char(s.start AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD') = %s",
                                (phone, owner_principal, clinic_id, slot["doctor"], slot_day),
                            )
                        existing = cur.fetchall()
                        if existing:
                            return {
                                "error": "EXISTING_VISIT",
                                "choices": [_mask_pg_visit(v) for v in existing],
                                "instruction": "If moving the existing visit use reschedule_appointment. For a separate visit ask the caller to say they want an additional appointment.",
                            }
                    ref = taken["reference"] if taken else make_reference()
                    changed = not taken
                    if changed:
                        try:
                            with conn.transaction():
                                cur.execute(
                                    "INSERT INTO appointments(reference, slot_id, phone, owner_principal, clinic_id, status, created, cancelled) VALUES (%s, %s, %s, %s, %s, 'Confirmed', %s, NULL)",
                                    (ref, target, phone, owner_principal, clinic_id, now_dt),
                                )
                        except psycopg.errors.UniqueViolation:
                            return {"error": "SLOT_UNAVAILABLE"}
                    elif taken and staff_override:
                        record_owner = taken["owner_principal"]
            elif action == "cancel":
                ref = target
                if staff_override:
                    cur.execute(
                        """
                        SELECT a.reference, a.owner_principal
                        FROM appointments a
                        JOIN slots s ON a.slot_id = s.id
                        WHERE a.reference = %s
                          AND a.phone = %s
                          AND a.clinic_id = %s
                          AND a.status = 'Confirmed'
                          AND (%s::text IS NULL OR a.slot_id = %s)
                          AND s.start > %s
                        FOR UPDATE OF a
                        """,
                        (ref, phone, clinic_id, source, source, now_dt),
                    )
                else:
                    cur.execute(
                        """
                        SELECT a.reference, a.owner_principal
                        FROM appointments a
                        JOIN slots s ON a.slot_id = s.id
                        WHERE a.reference = %s
                          AND a.phone = %s
                          AND a.owner_principal IS NOT DISTINCT FROM %s
                          AND a.clinic_id = %s
                          AND a.status = 'Confirmed'
                          AND (%s::text IS NULL OR a.slot_id = %s)
                          AND s.start > %s
                        FOR UPDATE OF a
                        """,
                        (ref, phone, owner_principal, clinic_id, source, source, now_dt),
                    )
                target_row = cur.fetchone()
                if not target_row:
                    return {"error": "APPOINTMENT_NOT_FOUND"}
                if staff_override:
                    record_owner = target_row["owner_principal"]
                cur.execute(
                    "UPDATE appointments SET status = 'Cancelled', cancelled = %s WHERE reference = %s",
                    (now_dt, ref),
                )
                changed = cur.rowcount
            else:
                raise ValueError("Unknown appointment action")

            receipt = _latest_pg_receipt(
                cur,
                ref,
                phone,
                owner_principal=record_owner,
                clinic_id=clinic_id,
                staff_override=staff_override,
            )
            if previous_start:
                receipt["previous_start"] = previous_start
            result = {"receipt": receipt}
            if changed:
                ev_status = (
                    "Rescheduled"
                    if previous_start
                    else "Cancelled"
                    if action == "cancel"
                    else "Confirmed"
                )
                payload_json = json.dumps(
                    {
                        **result,
                        "signature": signature,
                        "owner_principal": record_owner,
                        "clinic_id": clinic_id,
                    }
                )
                cur.execute(
                    """
                    WITH ev AS (
                        INSERT INTO events(reference, status, created, clinic_id)
                        VALUES (%s, %s, %s, %s)
                        RETURNING id
                    ),
                    req AS (
                        INSERT INTO requests(id, result)
                        SELECT %s, jsonb_set(%s::jsonb, '{receipt,revision}', to_jsonb(ev.id))
                        FROM ev
                    )
                    SELECT id AS rev FROM ev
                    """,
                    (ref, ev_status, now_dt, clinic_id, request, payload_json),
                )
                receipt["revision"] = int(cur.fetchone()["rev"])
            else:
                cur.execute(
                    "INSERT INTO requests(id, result) VALUES (%s, %s::jsonb)",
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
        bucket_key = f"{bucket}:{actor_key}"
        secs = float(window_seconds)
        with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO rate_limits(bucket_key, window_start, hits)
                VALUES (%s, NOW(), 1)
                ON CONFLICT (bucket_key) DO UPDATE SET
                    hits = CASE
                        WHEN rate_limits.window_start <= NOW() - make_interval(secs => %s) THEN 1
                        ELSE rate_limits.hits + 1
                    END,
                    window_start = CASE
                        WHEN rate_limits.window_start <= NOW() - make_interval(secs => %s) THEN NOW()
                        ELSE rate_limits.window_start
                    END
                RETURNING hits, GREATEST(
                    1,
                    CEIL(EXTRACT(EPOCH FROM (window_start + make_interval(secs => %s) - NOW())))
                )::INTEGER AS retry_after
                """,
                (bucket_key, secs, secs, secs),
            )
            row = cur.fetchone()
            hits = int(row["hits"])
            retry_after = int(row["retry_after"])
            if hits > limit:
                return False, retry_after
            return True, 0
