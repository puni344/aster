"""Fail-closed clinic backend and auth configuration factory."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .clinic import DOCTORS, Clinic
from .postgres_backend import PostgresClinicBackend
from .store import StorageUnavailableError

ROOT = Path(__file__).resolve().parents[1]


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    return int(raw)


def create_clinic_from_env() -> Clinic:
    """Build Clinic from environment without silently falling back on Postgres failure."""
    backend_kind = os.getenv("ASTER_BACKEND", "sqlite").strip().lower()
    auth_mode = os.getenv("ASTER_AUTH_MODE", "phone_confirmation_only").strip().lower()
    if auth_mode not in {"phone_confirmation_only", "enforced"}:
        raise ValueError(f"Unsupported ASTER_AUTH_MODE: {auth_mode}")

    if backend_kind == "sqlite":
        db_path = os.getenv("ASTER_DB", str(ROOT / "aster.sqlite"))
        return Clinic(db_path, auth_mode=auth_mode)

    if backend_kind == "postgres":
        dsn = os.getenv("DATABASE_URL") or os.getenv("ASTER_DATABASE_URL") or ""
        if not dsn:
            raise StorageUnavailableError(
                "DATABASE_URL is required when ASTER_BACKEND=postgres",
                code="MISSING_DSN",
            )
        pg_backend: Any = PostgresClinicBackend(
            dsn,
            DOCTORS,
            min_size=_int_env("ASTER_PG_POOL_MIN", 1),
            max_size=_int_env("ASTER_PG_POOL_MAX", 10),
            connect_timeout=_int_env("ASTER_PG_CONNECT_TIMEOUT", 5),
            statement_timeout_ms=_int_env("ASTER_PG_STATEMENT_TIMEOUT_MS", 5000),
            auto_migrate=os.getenv("ASTER_PG_AUTO_MIGRATE", "1") != "0",
        )
        return Clinic(backend=pg_backend, auth_mode=auth_mode)

    raise ValueError(f"Unsupported ASTER_BACKEND: {backend_kind}")
