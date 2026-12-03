ALTER TABLE cel_capture DROP CONSTRAINT cel_capture_origin_check;
ALTER TABLE cel_capture ADD CONSTRAINT cel_capture_origin_check
    CHECK (origin IN ('baseline', 'forward', 'late', 'promotion', 'reconcile', 'stdev'));

-- One immutable atomic receipt contains both independent timeframe decisions.
-- Exact decimals use strings in the validation projection. Original sanitized
-- supplementary JSON is text so even oversized numeric exponents are auditable.
CREATE TABLE stdev_observation_receipt (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES observations (event_id),
    source_hash TEXT NOT NULL,
    source_json TEXT NOT NULL,
    evidence_version TEXT,
    reference_policy TEXT,
    methodology TEXT NOT NULL,
    observation_price NUMERIC NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    first_known_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    timeframes JSONB NOT NULL,
    capture_id UUID UNIQUE REFERENCES cel_capture (capture_id),
    UNIQUE (event_id, source_hash),
    CHECK (first_known_at >= received_at),
    CHECK (jsonb_typeof(timeframes) = 'object' AND timeframes ?& ARRAY['D','W'])
);
CREATE INDEX stdev_observation_receipt_event_order ON stdev_observation_receipt (event_id, id);
CREATE TRIGGER stdev_receipt_append_only BEFORE UPDATE OR DELETE ON stdev_observation_receipt
    FOR EACH ROW EXECUTE FUNCTION cel_protect_journal();

CREATE FUNCTION stdev_freeze_capture_membership() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.capture_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM cel_capture WHERE capture_id = NEW.capture_id
            AND origin = 'stdev' AND source_xid = pg_current_xact_id()
    ) THEN
        RAISE EXCEPTION 'STDEV receipt must be staged with its capture';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER stdev_receipt_freeze BEFORE INSERT ON stdev_observation_receipt
    FOR EACH ROW EXECUTE FUNCTION stdev_freeze_capture_membership();
