-- Audit and narrowly scoped notification exclusions for the approved CAT batch.
CREATE TABLE cat_historical_recovery_audit (
    plan_digest TEXT PRIMARY KEY,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    source_sha256 TEXT NOT NULL,
    packets JSONB NOT NULL,
    excluded_mrz_event_keys TEXT[] NOT NULL,
    impact JSONB NOT NULL
);

CREATE TRIGGER cat_historical_recovery_audit_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON cat_historical_recovery_audit
    FOR EACH STATEMENT EXECUTE FUNCTION cel_protect_journal();

-- A recovery is one committed late revision. Its observation receipts seal with
-- that revision. Ordinary STDEV captures remain one receipt per transaction.
ALTER TABLE stdev_observation_receipt
    DROP CONSTRAINT stdev_observation_receipt_capture_id_key,
    ADD CONSTRAINT stdev_capture_event_unique UNIQUE (capture_id, event_id);

CREATE OR REPLACE FUNCTION stdev_freeze_capture_membership() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.capture_id IS NOT NULL AND NOT EXISTS (
        SELECT 1
        FROM cel_capture c
        WHERE c.capture_id = NEW.capture_id AND c.source_xid = pg_current_xact_id()
          AND (
              (c.origin = 'stdev' AND NOT EXISTS (
                  SELECT 1 FROM stdev_observation_receipt r WHERE r.capture_id = c.capture_id
              ))
              OR (c.origin = 'late' AND c.operation_key ~ '^cat-recovery:[a-f0-9]{64}$' AND EXISTS (
                  SELECT 1 FROM cel_revision r
                  JOIN cel_version v USING (epoch_id, instrument_id, revision_no)
                  JOIN observations o ON o.event_id = v.observation_event_id
                  WHERE r.capture_id = c.capture_id AND o.symbol = 'CAT' AND o.event_id = NEW.event_id
              ))
          )
    ) THEN
        RAISE EXCEPTION 'STDEV receipt must be staged with its capture';
    END IF;
    RETURN NEW;
END;
$$;
