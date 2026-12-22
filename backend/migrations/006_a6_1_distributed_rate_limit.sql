-- Phase A6.1: Shared PostgreSQL rate-limiting state across replicas.

CREATE TABLE IF NOT EXISTS rate_limits (
    bucket_key TEXT PRIMARY KEY,
    window_start TIMESTAMPTZ NOT NULL,
    hits INTEGER NOT NULL CHECK (hits >= 1)
);
