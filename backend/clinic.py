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

from .rbac import can_access_clinic, is_clinic_staff, normalize_role
from .security import redact_audit_detail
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

    def _effective_clinic(
        self, principal: CallerPrincipal | None, clinic_id: str | None = None
    ) -> str:
        if clinic_id and clinic_id.strip():
            return clinic_id.strip()
        if principal is not None and principal.clinic_id:
            return principal.clinic_id
        return "clinic-default"

    def _authorize(
        self,
        principal: CallerPrincipal | None,
        phone: str,
        *,
        clinic_id: str | None = None,
        is_mutation: bool = False,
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
        target_clinic = self._effective_clinic(principal, clinic_id)
        if not can_access_clinic(principal, target_clinic):
            return None, {
                "error": "FORBIDDEN_CLINIC_SCOPE",
                "instruction": "Caller cannot access appointments outside their assigned clinic.",
            }
        role = normalize_role(principal.role)
        if is_mutation and role == "doctor":
            return None, {
                "error": "FORBIDDEN_ROLE",
                "instruction": "Clinician accounts are read-only for patient bookings; ask reception or clinic admin.",
            }
        if is_clinic_staff(principal):
            return principal.subject, None
        if role == "doctor":
            return principal.subject, None
        if not principal.permits_phone(phone):
            return None, {
                "error": "UNAUTHORIZED_CALLER",
                "instruction": "This phone number is not authorized for the active caller session.",
            }
        return principal.subject, None

    def seed(self, day, *, clinic_id: str = "clinic-default"):
        self.backend.ensure_day_slots(day, SLOT_HOURS, ZONE, DOCTORS, clinic_now, clinic_id=clinic_id)

    def snapshot(
        self,
        day,
        *,
        principal: CallerPrincipal | None = None,
        clinic_id: str | None = None,
    ):
        target_clinic = clinic_id or (principal.clinic_id if principal is not None else "clinic-default")
        if principal is not None and normalize_role(principal.role) == "platform_admin" and clinic_id == "*":
            self.seed(day, clinic_id="clinic-default")
            target_clinic = "*"
        else:
            if principal is not None and not can_access_clinic(principal, target_clinic):
                raise PermissionError("FORBIDDEN_CLINIC_SCOPE")
            self.seed(day, clinic_id=target_clinic)
        now = clinic_now().isoformat()
        scope_owner: str | None = None
        doctor_scope: str | None = None
        if principal is not None:
            role = normalize_role(principal.role)
            if role == "patient":
                scope_owner = principal.subject
            elif role == "doctor":
                doctor_scope = principal.doctor_id or "__none__"
        rows = self.backend.fetch_snapshot_rows(
            day,
            now,
            owner_principal=scope_owner,
            clinic_id=target_clinic,
            doctor_id=doctor_scope,
        )
        return {
            "date": str(day),
            "today": str(clinic_now().date()),
            "clinic_id": target_clinic,
            "doctors": rows["doctors"],
            "appointments": rows["appointments"],
            "revision": rows["revision"],
        }

    def changes(self, after):
        return self.backend.changes(after)

    def changes_for_principal(
        self,
        after: int,
        principal: CallerPrincipal,
        *,
        clinic_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        role = normalize_role(principal.role)
        target_clinic = (
            "*"
            if (role == "platform_admin" and (clinic_id is None or clinic_id == "*"))
            else (clinic_id or principal.clinic_id or "clinic-default")
        )
        if role in {"receptionist", "clinic_admin"}:
            return self.backend.changes_for_principal(
                after, None, clinic_id=target_clinic
            )
        if role == "platform_admin":
            if target_clinic == "*":
                rows = self.backend.changes(after)
                cursor = int(rows[-1]["id"]) if rows else after
                return rows, cursor
            return self.backend.changes_for_principal(after, None, clinic_id=target_clinic)
        if role == "doctor":
            return self.backend.changes_for_principal(
                after,
                None,
                clinic_id=target_clinic,
                doctor_id=principal.doctor_id or "__none__",
            )
        return self.backend.changes_for_principal(
            after, principal.subject, clinic_id=target_clinic
        )

    def available(self, doctor="", specialty="", date="", preferred_time="", *, clinic_id="clinic-default"):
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
                for d in self.snapshot(day, clinic_id=clinic_id)["doctors"]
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

    def receipt(
        self,
        reference,
        phone,
        *,
        principal: CallerPrincipal | None = None,
        clinic_id: str | None = None,
    ):
        target_clinic = self._effective_clinic(principal, clinic_id)
        owner_principal, denied = self._authorize(principal, phone, clinic_id=target_clinic)
        if denied:
            return None
        return self.backend.receipt(
            reference,
            phone,
            owner_principal=owner_principal,
            clinic_id=target_clinic,
            staff_override=is_clinic_staff(principal),
        )

    def _scope_request_key(
        self, request: str, owner_principal: str | None, clinic_id: str
    ) -> str:
        if owner_principal is None:
            return request
        return f"p:{len(clinic_id)}:{clinic_id}:{len(owner_principal)}:{owner_principal}:{request}"

    def reconcile_request(
        self,
        storage_request: str,
        phone: str,
        *,
        principal: CallerPrincipal | None = None,
        clinic_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Query durable request ledger directly to resolve ambiguous outcomes."""
        target_clinic = self._effective_clinic(principal, clinic_id)
        owner_principal, denied = self._authorize(principal, phone, clinic_id=target_clinic)
        if denied:
            return denied
        lookup_fn = getattr(self.backend, "lookup_request", None)
        if not callable(lookup_fn):
            return None
        scoped = self._scope_request_key(storage_request, owner_principal, target_clinic)
        saved = lookup_fn(scoped) or lookup_fn(storage_request)
        if not saved:
            return None
        staff = is_clinic_staff(principal)
        if not staff and saved.get("owner_principal") != owner_principal:
            return {"error": "UNAUTHORIZED_CALLER"}
        if saved.get("clinic_id") and saved.get("clinic_id") != target_clinic and normalize_role(getattr(principal, "role", None)) != "platform_admin":
            return {"error": "FORBIDDEN_CLINIC_SCOPE"}
        receipt = saved.get("receipt")
        if not isinstance(receipt, dict) or not receipt.get("reference"):
            return None
        current = self.backend.receipt(
            receipt["reference"],
            phone,
            owner_principal=saved.get("owner_principal", owner_principal),
            clinic_id=saved.get("clinic_id", target_clinic),
            staff_override=staff,
        )
        if not current:
            return {"error": "APPOINTMENT_NOT_FOUND"}
        if current.get("revision") != receipt.get("revision"):
            return {"receipt": current}
        return {"receipt": receipt}

    def owned(
        self,
        phone,
        *,
        principal: CallerPrincipal | None = None,
        clinic_id: str | None = None,
    ):
        target_clinic = self._effective_clinic(principal, clinic_id)
        owner_principal, denied = self._authorize(principal, phone, clinic_id=target_clinic)
        if denied:
            return []
        return self.backend.owned(
            phone,
            clinic_now().isoformat(),
            owner_principal=owner_principal,
            clinic_id=target_clinic,
            staff_override=is_clinic_staff(principal),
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
        clinic_id: str | None = None,
    ):
        target_clinic = self._effective_clinic(principal, clinic_id)
        owner_principal, denied = self._authorize(
            principal, phone, clinic_id=target_clinic, is_mutation=True
        )
        if denied:
            return denied
        staff = is_clinic_staff(principal)
        now_iso = clinic_now().isoformat()
        # Hash all security & semantic parameters including clinic_id, additional, and owner_principal.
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
                    target_clinic,
                ]
            ).encode()
        ).hexdigest()
        # Scope authenticated principals' idempotency namespaces to avoid cross-tenant
        # key collisions or request-key probing while keeping anonymous mode unchanged.
        storage_request = self._scope_request_key(request, owner_principal, target_clinic)
        result = self.backend.mutate(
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
            clinic_id=target_clinic,
            staff_override=staff,
            make_reference=lambda: "AS-" + uuid4().hex[:8].upper(),
        )
        if principal is not None:
            outcome = "success" if "receipt" in result else f"error:{result.get('error', 'unknown')}"
            ref_id = result.get("receipt", {}).get("reference") if isinstance(result.get("receipt"), dict) else (reference or target)
            self.record_audit(
                principal=principal,
                action=f"appointment.{action}",
                resource_ref=ref_id,
                outcome=outcome,
                detail={"slot_id": target, "clinic_id": target_clinic, "phone": phone},
                clinic_id=target_clinic,
            )
        return result

    def is_token_revoked(self, jti: str) -> bool:
        fn = getattr(self.backend, "is_token_revoked", None)
        return bool(fn(jti)) if callable(fn) else False

    def revoke_token(
        self,
        *,
        jti: str,
        subject: str,
        clinic_id: str,
        expires_at: int,
    ) -> None:
        fn = getattr(self.backend, "revoke_token", None)
        if callable(fn):
            fn(jti, subject, clinic_id, clinic_now().isoformat(), expires_at)

    def record_audit(
        self,
        *,
        principal: CallerPrincipal | None,
        action: str,
        resource_ref: str | None = None,
        outcome: str = "success",
        detail: dict[str, Any] | None = None,
        clinic_id: str | None = None,
    ) -> None:
        fn = getattr(self.backend, "record_audit", None)
        if not callable(fn):
            return
        actor_sub = principal.subject if principal is not None else "anonymous"
        actor_role = normalize_role(principal.role) if principal is not None else "anonymous"
        eff_clinic = self._effective_clinic(principal, clinic_id)
        fn(
            created=clinic_now().isoformat(),
            clinic_id=eff_clinic,
            actor_subject=actor_sub,
            actor_role=actor_role,
            action=action,
            resource_ref=resource_ref,
            outcome=outcome,
            detail=redact_audit_detail(detail),
        )

    def list_audit_logs(
        self, *, clinic_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        fn = getattr(self.backend, "list_audit_logs", None)
        return fn(clinic_id=clinic_id, limit=limit) if callable(fn) else []

    def list_clinics(self) -> list[dict[str, Any]]:
        fn = getattr(self.backend, "list_clinics", None)
        return fn() if callable(fn) else [{"id": "clinic-default", "name": "Aster Main Clinic", "timezone": "Asia/Kolkata"}]

    def lookup_visit_by_reference(
        self, reference: str, *, clinic_id: str | None = "clinic-default"
    ) -> dict[str, Any] | None:
        fn = getattr(self.backend, "lookup_visit_by_reference", None)
        return fn(reference, clinic_id=clinic_id) if callable(fn) else None

    def check_rate_limit(
        self,
        bucket: str,
        actor_key: str,
        *,
        limit: int,
        window_seconds: int = 60,
    ) -> tuple[bool, int] | None:
        fn = getattr(self.backend, "check_rate_limit", None)
        if callable(fn):
            return fn(bucket, actor_key, limit=limit, window_seconds=window_seconds)
        return None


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
