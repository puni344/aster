"""Disposable PostgreSQL 16 database isolation helpers for A1 verification."""

from __future__ import annotations

import os
from contextlib import contextmanager
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import psycopg


def get_pg_test_url() -> str | None:
    return os.getenv("ASTER_PG_TEST_URL") or os.getenv("TEST_DATABASE_URL") or None


def _replace_db_name(dsn: str, db_name: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


@contextmanager
def isolated_pg_database(admin_dsn: str):
    """Create a fresh temporary PostgreSQL database and drop it cleanly afterwards."""
    db_name = f"aster_iso_{uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as admin:
        admin.execute(f'CREATE DATABASE "{db_name}"')
    iso_dsn = _replace_db_name(admin_dsn, db_name)
    try:
        yield iso_dsn
    finally:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            admin.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
