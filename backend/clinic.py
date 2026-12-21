"""Clinic scheduling rules, authorization boundary, and persistence delegation."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from .sqlite_backend import VISITS, SqliteClinicBackend, latest_sqlite_receipt
from .sqlite_backend import mask_visit as public
from .store import CallerPrincipal, ClinicBackend

ZONE = ZoneInfo("Asia/Kolkata")
DOCTORS = [
    ("asha", "Dr Asha Menon", "General medicine", 20),
    ("arjun", "Dr Arjun Rao", "Cardiology", 30),
    ("meera", "Dr Meera Shah", "Dermatology", 20),
    ("kabir", "Dr Kabir Sen", "Pediatrics", 20),
    ("nisha", "Dr Nisha Iyer", "Orthopedics", 30),
    ("dev", "Dr Dev Malhotra", "ENT", 20),
]
SLOT_HOURS = (9, 10, 11, 14, 15, 16)
AUTH_MODES = {"phone_confirmation_only", "enforced"}


def clinic_now():
    return datetime.now(ZONE)


def resolve_day(value):
    today = clinic_now().date()
    if not value or value.lower() == "today":
        return today
    if value.lower() == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(value)


def latest_receipt(db, reference, phone):
    return latest_sqlite_receipt(db, reference, phone)


class Clinic:
    """Domain orchestrator separated from SQLite/PostgreSQL storage mechanics."""

    def __init__(
        self,
        path_or_backend: Any = None,
        *,
        backend: ClinicBackend | None = None,
        auth_mode: str = "phone_confirmation_only",
    ):
        if auth_mode not in AUTH_MODES:
            raise ValueError(f"Unsupported auth_mode: {auth_mode}")
        self.auth_mode = auth_mode
        if backend is not None:
            self.backend: ClinicBackend = backend
            self.path = getattr(backend, "path", None)
        else:
            self.path = path_or_backend
            self.backend = SqliteClinicBackend(path_or_backend, DOCTORS, owner=self)
        self.backend.init()

    @property
    def backend_name(self) -> str:
        return self.backend.backend_name

    def connect(self):
        if not hasattr(self.backend, "connect"):
            raise RuntimeError(f"Backend {self.backend_name} does not expose raw sqlite3 connections")
        return self.backend.connect()

    @contextmanager
    def transaction(self, write=False):
        if not hasattr(self.backend, "connect"):
            raise RuntimeError(f"Backend {self.backend_name} does not use sqlite3 transactions")
        from contextlib import closing

        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def close(self) -> None:
        self.backend.close()

    def health_check(self) -> dict[str, Any]:
        return self.backend.health_check()

    def _authorize(
        self, principal: CallerPrincipal | None, phone: str
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Distinguish authenticated caller identity from spoken phone confirmation."""
        if principal is None:
            if self.auth_mode == "enforced":
                return None, {
                    "error": "UNAUTHORIZED_CALLER",
                    "instruction": "Caller identity could not be verified. Check with the clinic desk.",
                }
            return None, None
        if not isinstance(principal, CallerPrincipal):
            return None, {
                "error": "UNAUTHORIZED_CALLER",
                "instruction": "Caller identity could not be verified. Check with the clinic desk.",
            }
        if principal.is_expired():
            return None, {
                "error": "TOKEN_EXPIRED",
                "instruction": "Your session verification has expired. Please start a fresh call to re-authenticate.",
            }
        if not principal.permits_phone(phone):
            return None, {
                "error": "UNAUTHORIZED_CALLER",
                "instruction": "This phone number is not authorized for the active caller session.",
            }
        return principal.subject, None

    def seed(self, day):
        self.backend.ensure_day_slots(day, SLOT_HOURS, ZONE, DOCTORS, clinic_now)

    def snapshot(self, day, *, principal: CallerPrincipal | None = None):
        self.seed(day)
        now = clinic_now().isoformat()
        scope_owner: str | None = None
        if principal is not None and principal.role != "desk":
            scope_owner = principal.subject
        rows = self.backend.fetch_snapshot_rows(day, now, owner_principal=scope_owner)
        return {
            "date": str(day),
            "today": str(clinic_now().date()),
            "doctors": rows["doctors"],
            "appointments": rows["appointments"],
            "revision": rows["revision"],
        }

    def changes(self, after):
        return self.backend.changes(after)

    def changes_for_principal(self, after: int, principal: CallerPrincipal) -> tuple[list[dict[str, Any]], int]:
        if principal.role == "desk":
            rows = self.backend.changes(after)
            cursor = int(rows[-1]["id"]) if rows else after
            return rows, cursor
        return self.backend.changes_for_principal(after, principal.subject)

    def available(self, doctor="", specialty="", date="", preferred_time=""):
        try:
            day = resolve_day(date)
        except ValueError:
            return {"error": "INVALID_DATE"}

        today = clinic_now().date()
        if day < today or day > today + timedelta(days=30):
            return {
                "error": "DATE_OUT_OF_RANGE",
                "first_date": str(today),
                "last_date": str(today + timedelta(days=30)),
            }
        if preferred_time and not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", preferred_time
        ):
            return {"error": "INVALID_TIME"}

        def name_key(value):
            return " ".join(
                token
                for token in re.findall(r"[a-z]+", value.casefold())
                if token not in {"doctor", "dr"}
            )

        query = name_key(doctor)

        def matches(day):
            return [
                d
                for d in self.snapshot(day)["doctors"]
                if query in name_key(d["name"])
                and specialty.strip().lower() in d["specialty"].lower()
            ]

        doctors = matches(day)
        if not doctors:
            return {"error": "DOCTOR_NOT_FOUND", "specialties": [d[2] for d in DOCTORS]}
        if doctor and len(doctors) > 1:
            return {
                "error": "AMBIGUOUS_DOCTOR",
                "choices": [d["name"] for d in doctors],
            }

        def choices(doctors):
            return [
                {"slot_id": s["id"], "start": s["start"], "doctor": d["name"]}
                for d in doctors
                for s in d["slots"]
                if s["status"] == "Open"
            ]

        slots = choices(doctors)
        if preferred_time and slots:
            selected = [s for s in slots if s["start"][11:16] == preferred_time]
            requested = time.fromisoformat(preferred_time)
            minute = requested.hour * 60 + requested.minute

            def distance(slot):
                stamp = datetime.fromisoformat(slot["start"])
                return abs(stamp.hour * 60 + stamp.minute - minute)

            return {
                "slots": selected[:3],
                "alternatives": [] if selected else sorted(slots, key=distance)[:3],
            }
        return {
            "slots": slots[:3],
            "alternatives": []
            if slots
            else choices(matches(max(day, clinic_now().date()) + timedelta(days=1)))[
                :3
            ],
        }

    def receipt(self, reference, phone, *, principal: CallerPrincipal | None = None):
        owner_principal, denied = self._authorize(principal, phone)
        if denied:
            return None
        return self.backend.receipt(reference, phone, owner_principal=owner_principal)

    def reconcile_request(
        self,
        storage_request: str,
        phone: str,
        *,
        principal: CallerPrincipal | None = None,
    ) -> dict[str, Any] | None:
        """Query durable request ledger directly to resolve ambiguous outcomes."""
        owner_principal, denied = self._authorize(principal, phone)
        if denied:
            return denied
        lookup_fn = getattr(self.backend, "lookup_request", None)
        if not callable(lookup_fn):
            return None
        saved = lookup_fn(storage_request)
        if not saved:
            return None
        if saved.get("owner_principal") != owner_principal:
            return {"error": "UNAUTHORIZED_CALLER"}
        receipt = saved.get("receipt")
        if not isinstance(receipt, dict) or not receipt.get("reference"):
            return None
        current = self.backend.receipt(
            receipt["reference"], phone, owner_principal=owner_principal
        )
        if not current:
            return {"error": "APPOINTMENT_NOT_FOUND"}
        if current.get("revision") != receipt.get("revision"):
            return {"receipt": current}
        return {"receipt": receipt}

    def owned(self, phone, *, principal: CallerPrincipal | None = None):
        owner_principal, denied = self._authorize(principal, phone)
        if denied:
            return []
        return self.backend.owned(
            phone, clinic_now().isoformat(), owner_principal=owner_principal
        )

    def mutate(
        self,
        action,
        target,
        phone,
        request,
        *,
        reference=None,
        source=None,
        additional=False,
        principal: CallerPrincipal | None = None,
    ):
        owner_principal, denied = self._authorize(principal, phone)
        if denied:
            return denied
        now_iso = clinic_now().isoformat()
        # Hash all security & semantic parameters including `additional` and `owner_principal` (D-A1-04).
        signature = hashlib.sha256(
            json.dumps(
                [
                    action,
                    target,
                    phone,
                    reference,
                    source,
                    bool(additional),
                    owner_principal,
                ]
            ).encode()
        ).hexdigest()
        # Scope authenticated principals' idempotency namespaces to avoid cross-tenant
        # key collisions or request-key probing while keeping anonymous mode unchanged.
        storage_request = (
            f"p:{len(owner_principal)}:{owner_principal}:{request}"
            if owner_principal is not None
            else request
        )
        return self.backend.mutate(
            action,
            target,
            phone,
            storage_request,
            now_iso=now_iso,
            signature=signature,
            reference=reference,
            source=source,
            additional=bool(additional),
            owner_principal=owner_principal,
            make_reference=lambda: "AS-" + uuid4().hex[:8].upper(),
        )


__all__ = [
    "DOCTORS",
    "VISITS",
    "ZONE",
    "Clinic",
    "clinic_now",
    "latest_receipt",
    "public",
    "resolve_day",
]
