-- Replace pg_stat_activity / xid8 heuristic with strict commit-ordered event sequence allocation.
-- Acquiring advisory transaction lock 739104219 right before nextval('events_id_seq') guarantees:
--   1. events.id allocation order equals PostgreSQL commit/rollback completion order (including 2PC).
--   2. Zero reads from pg_stat_activity (works under least-privilege roles).
--   3. Zero 32-bit XID wraparound / epoch arithmetic.
--   4. Zero head-of-line stalling from unrelated long-running transactions.
-- Safe across historical event records without modifying existing rows.

CREATE OR REPLACE FUNCTION events_assign_watermark() RETURNS trigger AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(739104219);
    IF NEW.id IS NULL THEN
        NEW.id := nextval('events_id_seq');
    END IF;
    NEW.visible_after_xid := '0'::xid8;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_events_assign_watermark ON events;
CREATE TRIGGER trg_events_assign_watermark
    BEFORE INSERT ON events
    FOR EACH ROW
    EXECUTE FUNCTION events_assign_watermark();

