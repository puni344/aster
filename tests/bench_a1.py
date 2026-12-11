"""A1.8 Reproducible SQLite vs PostgreSQL 16 booking throughput & latency harness.

Measures direct persistence/service transaction latency only (NOT end-to-end STT/LLM/TTS voice latency).
"""

from __future__ import annotations

import json
import math
import os
import platform
import sqlite3
import subprocess
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg

from backend.clinic import DOCTORS, Clinic, clinic_now
from backend.oracle import (
    verify_postgres_persisted_state,
    verify_sqlite_persisted_state,
)
from backend.postgres_backend import PostgresClinicBackend
from backend.store import StorageUnavailableError
from tests.helpers_pg import get_pg_test_url, isolated_pg_database

ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = ROOT / "docs" / "qa" / "a1-performance.json"


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(pct * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 3)


def _seed_days(clinic: Clinic, days: int = 30) -> list[str]:
    slots: list[str] = []
    start_day = clinic_now().date() + timedelta(days=1)
    for offset in range(days):
        snap = clinic.snapshot(start_day + timedelta(days=offset))
        for doc in snap["doctors"]:
            for s in doc["slots"]:
                if s["status"] == "Open":
                    slots.append(s["id"])
    return slots


def _run_trial(
    clinic: Clinic,
    slots: list[str],
    *,
    workers: int,
    ops_count: int,
    trial_tag: str,
) -> dict:
    latencies: list[float] = []
    succeeded = 0
    conflicts = 0
    unexpected = 0

    def task(i: int) -> tuple[float, str]:
        slot = slots[i % len(slots)]
        phone = f"+9198{i % 10:01d}{i:07d}"[:13]
        req = f"{trial_tag}-{i}"
        t0 = time.perf_counter()
        try:
            res = clinic.mutate("book", slot, phone, req, additional=True)
        except (sqlite3.Error, StorageUnavailableError, psycopg.Error):
            return (time.perf_counter() - t0) * 1000.0, "error"
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if "receipt" in res:
            return dt_ms, "ok"
        if res.get("error") in {"SLOT_UNAVAILABLE", "REQUEST_CONFLICT", "EXISTING_VISIT"}:
            return dt_ms, "conflict"
        return dt_ms, "error"

    tracemalloc.start()
    wall0 = time.perf_counter()
    if workers == 1:
        outcomes = [task(i) for i in range(ops_count)]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(task, range(ops_count)))
    wall_s = time.perf_counter() - wall0
    _, peak_mem_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    for dt_ms, kind in outcomes:
        latencies.append(dt_ms)
        if kind == "ok":
            succeeded += 1
        elif kind == "conflict":
            conflicts += 1
        else:
            unexpected += 1
    latencies.sort()
    return {
        "attempted": ops_count,
        "succeeded": succeeded,
        "expected_conflicts": conflicts,
        "unexpected_errors": unexpected,
        "wall_seconds": round(wall_s, 4),
        "throughput_ops_s": round(ops_count / max(wall_s, 1e-6), 2),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "p99_ms": _percentile(latencies, 0.99),
        "peak_python_heap_mb": round(peak_mem_bytes / (1024 * 1024), 3),
    }


def _median_summary(trials: list[dict]) -> dict:
    keys = ["throughput_ops_s", "p50_ms", "p95_ms", "p99_ms", "unexpected_errors"]
    return {
        k: sorted(t[k] for t in trials)[len(trials) // 2]
        for k in keys
    }


def run_benchmark() -> dict:
    pg_url = get_pg_test_url()
    if not pg_url:
        raise RuntimeError("ASTER_PG_TEST_URL / TEST_DATABASE_URL must be set")

    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    with psycopg.connect(pg_url, connect_timeout=5) as conn:
        pg_version = conn.execute("SELECT version()").fetchone()[0]

    results = {"sqlite": {}, "postgres": {}}

    for workload_name, workers, ops in [("seq_1w_120ops", 1, 120), ("conc_8w_160ops", 8, 160)]:
        sqlite_trials = []
        pg_trials = []
        for t_idx in range(3):
            # SQLite trial
            with TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "bench.sqlite"
                sc = Clinic(db_path)
                try:
                    slots = _seed_days(sc, 30)
                    tr = _run_trial(sc, slots, workers=workers, ops_count=ops, trial_tag=f"sq-{t_idx}")
                    oracle = verify_sqlite_persisted_state(db_path)
                    tr["oracle_ok"] = oracle["ok"]
                    sqlite_trials.append(tr)
                finally:
                    sc.close()

            # PostgreSQL 16 trial
            with isolated_pg_database(pg_url) as dsn:
                pg = Clinic(backend=PostgresClinicBackend(dsn, DOCTORS, min_size=2, max_size=10))
                try:
                    slots = _seed_days(pg, 30)
                    tr = _run_trial(pg, slots, workers=workers, ops_count=ops, trial_tag=f"pg-{t_idx}")
                    oracle = verify_postgres_persisted_state(dsn)
                    tr["oracle_ok"] = oracle["ok"]
                    pg_trials.append(tr)
                finally:
                    pg.close()

        results["sqlite"][workload_name] = {
            "trials": sqlite_trials,
            "median": _median_summary(sqlite_trials),
            "dataset_slots": len(slots),
        }
        results["postgres"][workload_name] = {
            "trials": pg_trials,
            "median": _median_summary(pg_trials),
            "dataset_slots": len(slots),
            "pool": {"min_size": 2, "max_size": 10, "connect_timeout_s": 5, "statement_timeout_ms": 5000},
        }

    report = {
        "scope_note": "Measures direct persistence/transaction booking latency only; NOT end-to-end voice turn latency (STT/LLM/TTS excluded).",
        "commit_sha": sha,
        "environment": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "sqlite_version": sqlite3.sqlite_version,
            "postgres_version": pg_version,
        },
        "results": results,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2))
