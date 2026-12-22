"""Application security controls: rate limiting, redaction, synthetic demo auth directory."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from typing import Any

from .rbac import normalize_role, permissions_for_role
from .store import sign_caller_token

_SECRET_PATTERN = re.compile(
    r"(?:sk_[0-9a-fA-F]{16,}|AQ\.[\w-]{16,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[\w]{20,}|Bearer\s+[A-Za-z0-9._-]+)"
)
_PHONE_PATTERN = re.compile(r"\+\d{6,15}")

CLINIC_DIRECTORY: tuple[dict[str, str], ...] = (
    {"id": "clinic-default", "name": "Aster Main Clinic", "city": "Bengaluru", "timezone": "Asia/Kolkata"},
    {"id": "clinic-north", "name": "Aster North Wing", "city": "Bengaluru", "timezone": "Asia/Kolkata"},
)

# Strictly synthetic demo onboarding profiles for local verification and UI workflows.
# Passcode hashes use deterministic PBKDF2-HMAC-SHA256 digests without plaintext secrets in responses.
_DEMO_SALT = b"aster-synthetic-demo-v1"


def _hash_passcode(passcode: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), _DEMO_SALT, 12000).hex()


def verify_passcode(candidate: str, digest_hex: str) -> bool:
    computed = _hash_passcode(candidate)
    return hmac.compare_digest(computed, digest_hex)


SYNTHETIC_ACCOUNTS: dict[str, dict[str, Any]] = {
    "patient-demo": {
        "subject": "patient:ananya-sharma",
        "display_name": "Ananya Sharma (Synthetic Patient)",
        "role": "patient",
        "clinic_id": "clinic-default",
        "phones": ["+919876543210"],
        "doctor_id": None,
        "passcode_hash": _hash_passcode("aster-patient-demo"),
    },
    "patient-north": {
        "subject": "patient:rohan-verma",
        "display_name": "Rohan Verma (Synthetic North Patient)",
        "role": "patient",
        "clinic_id": "clinic-north",
        "phones": ["+919876543211"],
        "doctor_id": None,
        "passcode_hash": _hash_passcode("aster-north-demo"),
    },
    "receptionist-demo": {
        "subject": "staff:front-desk-main",
        "display_name": "Meenakshi K (Main Receptionist)",
        "role": "receptionist",
        "clinic_id": "clinic-default",
        "phones": [],
        "doctor_id": None,
        "passcode_hash": _hash_passcode("aster-desk-demo"),
    },
    "doctor-asha": {
        "subject": "doctor:asha",
        "display_name": "Dr Asha Menon (General Medicine)",
        "role": "doctor",
        "clinic_id": "clinic-default",
        "phones": [],
        "doctor_id": "asha",
        "passcode_hash": _hash_passcode("aster-doctor-demo"),
    },
    "clinic-admin-demo": {
        "subject": "admin:clinic-default",
        "display_name": "Kavita Nair (Clinic Admin - Main)",
        "role": "clinic_admin",
        "clinic_id": "clinic-default",
        "phones": [],
        "doctor_id": None,
        "passcode_hash": _hash_passcode("aster-clinic-admin-demo"),
    },
    "platform-admin-demo": {
        "subject": "admin:platform-root",
        "display_name": "Vikram Rao (Platform Admin)",
        "role": "platform_admin",
        "clinic_id": "clinic-default",
        "phones": [],
        "doctor_id": None,
        "passcode_hash": _hash_passcode("aster-platform-demo"),
    },
}


def redact_sensitive_text(value: str | None) -> str:
    """Redact API keys, bearer tokens, and full E.164 phone numbers before auditing/logging."""
    if not value:
        return ""
    masked = _SECRET_PATTERN.sub("[REDACTED_SECRET]", str(value))
    masked = _PHONE_PATTERN.sub(lambda m: "••••" + m.group(0)[-4:], masked)
    return masked


def redact_audit_detail(detail: dict[str, Any] | None) -> str:
    if not detail:
        return "{}"
    sanitized: dict[str, Any] = {}
    for k, v in detail.items():
        kl = str(k).lower()
        if any(word in kl for word in ("secret", "token", "password", "passcode", "key", "auth")):
            sanitized[k] = "[REDACTED]"
        elif kl == "phone" and isinstance(v, str) and len(v) >= 4:
            sanitized[k] = "•••• " + v[-4:]
        elif isinstance(v, str):
            sanitized[k] = redact_sensitive_text(v)
        else:
            sanitized[k] = v
    return json.dumps(sanitized, sort_keys=True)


class SlidingWindowRateLimiter:
    """Thread-safe in-process sliding-window rate limiter keyed by endpoint bucket + actor."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def check(
        self,
        bucket: str,
        actor_key: str,
        *,
        limit: int,
        window_seconds: int = 60,
        now_monotonic: float | None = None,
    ) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        cutoff = now - float(window_seconds)
        key = (bucket, actor_key)
        with self._lock:
            q = self._buckets[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry_after = max(1, int(window_seconds - (now - q[0])) + 1)
                return False, retry_after
            q.append(now)
            # Bound bucket dictionary growth against high-cardinality keys.
            if len(self._buckets) > 4096:
                stale = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
                for k in stale[:1024]:
                    self._buckets.pop(k, None)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def is_demo_login_enabled() -> bool:
    """Disable synthetic demo login by default when ASTER_ENV=production."""
    if os.getenv("ASTER_DISABLE_DEMO_LOGIN", "").strip().lower() in {"1", "true", "yes"}:
        return False
    env_name = os.getenv("ASTER_ENV", "development").strip().lower()
    if env_name in {"prod", "production"}:
        return os.getenv("ASTER_ENABLE_DEMO_LOGIN", "").strip().lower() in {"1", "true", "yes"}
    return True


def authenticate_synthetic_account(
    *,
    account_id: str | None = None,
    role: str | None = None,
    clinic_id: str | None = None,
    phone: str | None = None,
    passcode: str | None = None,
    secret: str,
    ttl_seconds: int = 900,
) -> dict[str, Any] | None:
    """Issue a signed synthetic caller token for demo or test onboarding."""
    if not is_demo_login_enabled():
        return None
    profile: dict[str, Any] | None = None
    if account_id and account_id in SYNTHETIC_ACCOUNTS:
        profile = SYNTHETIC_ACCOUNTS[account_id]
        if passcode is not None and not verify_passcode(passcode, profile["passcode_hash"]):
            return None
    elif role:
        canonical = normalize_role(role)
        target_clinic = (clinic_id or "clinic-default").strip() or "clinic-default"
        for candidate in SYNTHETIC_ACCOUNTS.values():
            if candidate["role"] == canonical and (
                canonical == "platform_admin" or candidate["clinic_id"] == target_clinic
            ):
                profile = candidate
                break
        if profile is None and canonical == "patient" and phone and re.fullmatch(r"\+91[6-9]\d{9}", phone):
            # Allow synthetic patient registration inside valid clinics
            profile = {
                "subject": f"patient:{phone[-4:]}:{target_clinic}",
                "display_name": f"Patient •••• {phone[-4:]}",
                "role": "patient",
                "clinic_id": target_clinic,
                "phones": [phone],
                "doctor_id": None,
            }
        elif profile is None and canonical in {"receptionist", "doctor", "clinic_admin"}:
            profile = {
                "subject": f"{canonical}:{target_clinic}",
                "display_name": f"{canonical.replace('_', ' ').title()} ({target_clinic})",
                "role": canonical,
                "clinic_id": target_clinic,
                "phones": [],
                "doctor_id": "asha" if canonical == "doctor" else None,
            }
    if profile is None:
        return None

    chosen_clinic = (clinic_id or profile["clinic_id"]).strip() or "clinic-default"
    phones = list(profile.get("phones") or [])
    if phone and re.fullmatch(r"\+91[6-9]\d{9}", phone) and phone not in phones and profile["role"] == "patient":
        phones.append(phone)

    token = sign_caller_token(
        profile["subject"],
        phones,
        secret,
        role=profile["role"],
        ttl_seconds=ttl_seconds,
        clinic_id=chosen_clinic,
        doctor_id=profile.get("doctor_id"),
    )
    return {
        "token": token,
        "subject": profile["subject"],
        "display_name": profile["display_name"],
        "role": profile["role"],
        "permissions": list(permissions_for_role(profile["role"])),
        "clinic_id": chosen_clinic,
        "doctor_id": profile.get("doctor_id"),
        "phones": ["•••• " + p[-4:] for p in phones],
        "raw_phones": phones,
        "expires_in": int(ttl_seconds),
    }
