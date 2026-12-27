"""Explicit Role-Based Access Control (RBAC) policy and multi-clinic authorization."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .store import CallerPrincipal

ROLES: tuple[str, ...] = (
    "patient",
    "receptionist",
    "doctor",
    "clinic_admin",
    "platform_admin",
)

ROLE_ALIASES: dict[str, str] = {
    "desk": "receptionist",
}

ROLE_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "patient": (
        "auth:self",
        "availability:read",
        "appointments:book_own",
        "appointments:read_own",
        "appointments:reschedule_own",
        "appointments:cancel_own",
        "events:stream_own",
        "voice:session",
    ),
    "receptionist": (
        "auth:self",
        "availability:read",
        "appointments:book_clinic",
        "appointments:read_clinic",
        "appointments:reschedule_clinic",
        "appointments:cancel_clinic",
        "dashboard:view_clinic",
        "events:stream_clinic",
        "voice:session",
    ),
    "doctor": (
        "auth:self",
        "availability:read",
        "appointments:read_assigned",
        "dashboard:view_assigned",
        "doctors:manage_own",
        "events:stream_assigned",
    ),
    "clinic_admin": (
        "auth:self",
        "availability:read",
        "appointments:book_clinic",
        "appointments:read_clinic",
        "appointments:reschedule_clinic",
        "appointments:cancel_clinic",
        "dashboard:view_clinic",
        "doctors:manage_clinic",
        "events:stream_clinic",
        "audit:read_clinic",
        "metrics:read",
        "auth:revoke_clinic",
    ),
    "platform_admin": (
        "auth:self",
        "availability:read",
        "appointments:book_clinic",
        "appointments:read_clinic",
        "appointments:reschedule_clinic",
        "appointments:cancel_clinic",
        "dashboard:view_clinic",
        "doctors:manage_clinic",
        "events:stream_clinic",
        "audit:read_all",
        "metrics:read",
        "clinics:manage",
        "auth:revoke_any",
    ),
}


def normalize_role(role: str | None) -> str:
    raw = (role or "patient").strip().lower()
    return ROLE_ALIASES.get(raw, raw)


def permissions_for_role(role: str | None) -> tuple[str, ...]:
    canonical = normalize_role(role)
    return ROLE_PERMISSIONS.get(canonical, ())


def has_permission(principal: CallerPrincipal | None, permission: str) -> bool:
    if principal is None or not isinstance(principal, CallerPrincipal):
        return False
    if principal.is_expired():
        return False
    return permission in permissions_for_role(principal.role)


def is_clinic_staff(principal: CallerPrincipal | None) -> bool:
    return normalize_role(getattr(principal, "role", None)) in {
        "receptionist",
        "clinic_admin",
        "platform_admin",
    }


def can_access_clinic(principal: CallerPrincipal | None, clinic_id: str) -> bool:
    if principal is None or principal.is_expired():
        return False
    role = normalize_role(principal.role)
    if role == "platform_admin":
        return True
    return (principal.clinic_id or "clinic-default") == clinic_id


@dataclass(frozen=True)
class AuthzDecision:
    allowed: bool
    error_code: str = ""
    http_status: int = 200
    reason: str = ""


def authorize_http_action(
    principal: CallerPrincipal | None,
    permission: str,
    *,
    clinic_id: str | None = None,
) -> AuthzDecision:
    """Enforce role permission and tenant clinic boundary for HTTP endpoints."""
    if principal is None or not isinstance(principal, CallerPrincipal):
        return AuthzDecision(False, "UNAUTHORIZED_CALLER", 401, "Valid authentication token required")
    if principal.is_expired():
        return AuthzDecision(False, "TOKEN_EXPIRED", 401, "Authentication token expired")
    if not has_permission(principal, permission):
        return AuthzDecision(
            False,
            "FORBIDDEN_ROLE",
            403,
            f"Role '{normalize_role(principal.role)}' lacks permission '{permission}'",
        )
    if clinic_id is not None and not can_access_clinic(principal, clinic_id):
        return AuthzDecision(
            False,
            "FORBIDDEN_CLINIC_SCOPE",
            403,
            f"Cross-clinic access to '{clinic_id}' is denied",
        )
    return AuthzDecision(True)


def rbac_matrix_document() -> dict[str, Any]:
    """Return canonical role-permission matrix and isolation rules for UI/API inspection."""
    return {
        "roles": list(ROLES),
        "aliases": dict(ROLE_ALIASES),
        "permissions": {role: list(perms) for role, perms in ROLE_PERMISSIONS.items()},
        "isolation": {
            "patient": "Subject-bound own appointments & authorized phone verification within clinic_id",
            "receptionist": "Clinic-wide scheduling, lookup, and voice assistance scoped to clinic_id",
            "doctor": "Read-only assigned doctor schedule and appointments scoped to doctor_id & clinic_id",
            "clinic_admin": "Clinic-wide scheduling, staff/clinic audit logs, and clinic token revocation scoped to clinic_id",
            "platform_admin": "Cross-clinic administration, global audit log inspection, and platform token revocation",
        },
    }
