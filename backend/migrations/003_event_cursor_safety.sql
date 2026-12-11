-- Prevent out-of-order PostgreSQL BIGSERIAL commit visibility from skipping SSE events.
-- Before sequence allocation, assign the transaction XID so pg_snapshot_xmax() strictly
-- bounds every older in-flight transaction that may hold a smaller events.id.

ALTER TABLE events
    ADD COLUMN IF NOT EXISTS visible_after_xid xid8 NOT NULL DEFAULT '0'::xid8;

ALTER TABLE events
    ALTER COLUMN id DROP DEFAULT;

CREATE OR REPLACE FUNCTION events_assign_watermark() RETURNS trigger AS $$
DECLARE
    max_active xid8;
BEGIN
    PERFORM pg_current_xact_id();
    IF NEW.id IS NULL THEN
        NEW.id := nextval('events_id_seq');
    END IF;
    SELECT MAX(backend_xid::text::xid8) INTO max_active
    FROM pg_stat_activity
    WHERE datname = current_database()
      AND backend_xid IS NOT NULL;
    NEW.visible_after_xid := GREATEST(pg_current_xact_id(), COALESCE(max_active, pg_current_xact_id()));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_events_assign_watermark ON events;
CREATE TRIGGER trg_events_assign_watermark
    BEFORE INSERT ON events
    FOR EACH ROW
    EXECUTE FUNCTION events_assign_watermark();
