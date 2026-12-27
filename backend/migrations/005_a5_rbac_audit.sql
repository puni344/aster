-- Phase A5: Clinics, clinic isolation columns, token revocation list, and security audit log.

CREATE TABLE IF NOT EXISTS clinics (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata'
);

INSERT INTO clinics (id, name, timezone) VALUES
    ('clinic-default', 'Aster Main Clinic', 'Asia/Kolkata'),
    ('clinic-north', 'Aster North Wing', 'Asia/Kolkata')
ON CONFLICT (id) DO NOTHING;

ALTER TABLE slots ADD COLUMN IF NOT EXISTS clinic_id TEXT NOT NULL DEFAULT 'clinic-default';
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS clinic_id TEXT NOT NULL DEFAULT 'clinic-default';
ALTER TABLE events ADD COLUMN IF NOT EXISTS clinic_id TEXT NOT NULL DEFAULT 'clinic-default';

CREATE INDEX IF NOT EXISTS idx_slots_clinic_doctor_start
    ON slots(clinic_id, doctor, start);

CREATE INDEX IF NOT EXISTS idx_appointments_clinic_status
    ON appointments(clinic_id, status);

CREATE INDEX IF NOT EXISTS idx_events_clinic_id
    ON events(clinic_id, id);

CREATE TABLE IF NOT EXISTS revoked_tokens (
    jti TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    clinic_id TEXT NOT NULL DEFAULT 'clinic-default',
    revoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGSERIAL PRIMARY KEY,
    created TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    clinic_id TEXT NOT NULL DEFAULT 'clinic-default',
    actor_subject TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_ref TEXT NULL,
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_clinic_id
    ON audit_logs(clinic_id, id DESC);
