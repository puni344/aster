"""Minimal persistence contract, caller principal model, and storage error types."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Protocol


class StorageUnavailableError(RuntimeError):
    """Raised when the configured persistence backend is unavailable or timed out."""

    def __init__(self, message: str, *, code: str = "STORAGE_UNAVAILABLE", cause: Exception | None = None):
        super().__init__(message)
        self.code = code
        self.cause = cause


OUTCOME_DEFINITIVE_SUCCESS = "DEFINITIVE_SUCCESS"
OUTCOME_DEFINITIVE_REJECTION = "DEFINITIVE_REJECTION"
OUTCOME_DEFINITIVE_ROLLBACK = "DEFINITIVE_ROLLBACK"
OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


@dataclass(frozen=True)
class CallerPrincipal:
    """Verified caller identity distinct from spoken conversational readback."""

    subject: str
    authorized_phones: frozenset[str] = frozenset()
    role: str = "patient"
    expires_at: int | None = None
    clinic_id: str = "clinic-default"
    doctor_id: str | None = None
    jti: str = ""

    def is_expired(self, now_epoch: int | None = None) -> bool:
        if self.expires_at is None:
            return False
        now = int(time.time()) if now_epoch is None else int(now_epoch)
        return self.expires_at < now

    def permits_phone(self, phone: str, *, now_epoch: int | None = None) -> bool:
        if not self.subject or self.is_expired(now_epoch):
            return False
        if self.role in {"desk", "receptionist", "clinic_admin", "platform_admin"}:
            return True
        if not self.authorized_phones:
            return False
        return phone in self.authorized_phones


VALID_TOKEN_ROLES = frozenset(
    {"patient", "desk", "receptionist", "doctor", "clinic_admin", "platform_admin"}
)


def sign_caller_token(
    subject: str,
    phones: list[str] | tuple[str, ...] | set[str],
    secret: str,
    *,
    role: str = "patient",
    ttl_seconds: int = 900,
    now_epoch: int | None = None,
    clinic_id: str = "clinic-default",
    doctor_id: str | None = None,
    jti: str | None = None,
) -> str:
    """Create an HMAC-SHA256 caller token for signaling and REST authentication."""
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    payload: dict[str, Any] = {
        "sub": subject,
        "phones": sorted(set(phones)),
        "exp": now + int(ttl_seconds),
        "jti": jti or secrets.token_hex(12),
    }
    if role != "patient":
        payload["role"] = role
    if clinic_id != "clinic-default":
        payload["clinic"] = clinic_id
    if doctor_id:
        payload["doc"] = doctor_id
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_caller_token(
    token: str | None, secret: str, *, now_epoch: int | None = None
) -> CallerPrincipal | None:
    """Verify HMAC-SHA256 caller token and return CallerPrincipal or None."""
    if not token or not secret or "." not in token:
        return None
    b64, sig = token.split(".", 1)
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    sub = payload.get("sub")
    phones = payload.get("phones")
    exp = payload.get("exp")
    role = payload.get("role", "patient")
    clinic_id = payload.get("clinic", "clinic-default")
    doctor_id = payload.get("doc")
    jti = payload.get("jti", "")
    now = int(time.time()) if now_epoch is None else int(now_epoch)
    if (
        not isinstance(sub, str)
        or not sub.strip()
        or not isinstance(phones, list)
        or not all(isinstance(p, str) for p in phones)
        or isinstance(exp, bool)
        or not isinstance(exp, int)
        or exp < now
        or role not in VALID_TOKEN_ROLES
        or not isinstance(clinic_id, str)
        or not clinic_id.strip()
        or (doctor_id is not None and not isinstance(doctor_id, str))
        or not isinstance(jti, str)
    ):
        return None
    return CallerPrincipal(
        subject=sub.strip(),
        authorized_phones=frozenset(phones),
        role=role,
        expires_at=exp,
        clinic_id=clinic_id.strip(),
        doctor_id=doctor_id,
        jti=jti,
    )


class ClinicBackend(Protocol):
    """Explicit persistence interface separated from domain and conversation logic."""

    backend_name: str

    def init(self) -> None: ...

    def close(self) -> None: ...

    def health_check(self) -> dict[str, Any]: ...

    def ensure_day_slots(self, day: Any, hours: tuple[int, ...], zone: Any, doctors: list[tuple[str, str, str, int]], now_fn: Any) -> None: ...

    def fetch_snapshot_rows(self, day: Any, now_iso: str, *, owner_principal: str | None = None) -> dict[str, Any]: ...

    def changes(self, after: int) -> list[dict[str, Any]]: ...

    def changes_for_principal(self, after: int, owner_principal: str) -> tuple[list[dict[str, Any]], int]: ...

    def receipt(self, reference: str, phone: str, *, owner_principal: str | None = None) -> dict[str, Any] | None: ...

    def lookup_request(self, request: str) -> dict[str, Any] | None: ...

    def owned(self, phone: str, now_iso: str, *, owner_principal: str | None = None) -> list[dict[str, Any]]: ...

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
    ) -> dict[str, Any]: ...
