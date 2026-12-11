CREATE TABLE IF NOT EXISTS doctors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    specialty TEXT NOT NULL,
    duration INTEGER NOT NULL CHECK (duration > 0)
);

CREATE TABLE IF NOT EXISTS slots (
    id TEXT PRIMARY KEY,
    doctor TEXT NOT NULL REFERENCES doctors(id),
    start TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS appointments (
    reference TEXT PRIMARY KEY,
    slot_id TEXT NOT NULL REFERENCES slots(id),
    phone TEXT NOT NULL,
    owner_principal TEXT NULL,
    status TEXT NOT NULL CHECK (status IN ('Confirmed', 'Cancelled')),
    created TIMESTAMPTZ NOT NULL,
    cancelled TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS held_slot
    ON appointments(slot_id)
    WHERE status = 'Confirmed';

CREATE TABLE IF NOT EXISTS events (
    id BIGSERIAL PRIMARY KEY,
    reference TEXT NOT NULL REFERENCES appointments(reference),
    status TEXT NOT NULL CHECK (status IN ('Confirmed', 'Rescheduled', 'Cancelled')),
    created TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS events_reference ON events(reference, id);

CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    result JSONB NOT NULL,
    created TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
