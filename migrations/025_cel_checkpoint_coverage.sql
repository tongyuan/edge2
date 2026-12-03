-- A witnessed epoch can explicitly leave an ambiguous instrument on legacy
-- reads while continuing to capture the other canonical instruments.
CREATE TABLE cel_epoch_exclusion (
    epoch_id UUID NOT NULL REFERENCES cel_epoch,
    symbol TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (btrim(reason) <> ''),
    PRIMARY KEY (epoch_id, symbol)
);

CREATE TRIGGER cel_append_only BEFORE UPDATE OR DELETE ON cel_epoch_exclusion
FOR EACH ROW EXECUTE FUNCTION cel_protect_journal();

CREATE FUNCTION cel_freeze_epoch_exclusion() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM cel_epoch e JOIN cel_capture c USING (epoch_id)
        WHERE e.epoch_id = NEW.epoch_id AND e.head = 0 AND c.origin = 'baseline'
          AND c.source_xid = pg_current_xact_id()
    ) THEN
        RAISE EXCEPTION 'CEL exclusions must be recorded in the baseline transaction' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER cel_freeze_epoch_exclusion BEFORE INSERT ON cel_epoch_exclusion
FOR EACH ROW EXECUTE FUNCTION cel_freeze_epoch_exclusion();

CREATE OR REPLACE FUNCTION cel_check_source_capture() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE current_epoch UUID;
DECLARE source_symbol TEXT;
DECLARE source_event TEXT;
DECLARE matched_capture UUID;
BEGIN
    IF TG_OP = 'DELETE' THEN source_symbol := OLD.symbol;
    ELSE source_symbol := NEW.symbol;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.symbol <> NEW.symbol AND EXISTS (SELECT 1 FROM cel_epoch) THEN
        RAISE EXCEPTION 'CEL source instrument identity cannot change' USING ERRCODE = '55000';
    END IF;
    IF TG_TABLE_NAME = 'observations' AND TG_OP <> 'INSERT' AND EXISTS (SELECT 1 FROM cel_epoch) THEN
        RAISE EXCEPTION 'CEL observation source is immutable' USING ERRCODE = '55000';
    END IF;
    SELECT epoch_id INTO current_epoch FROM cel_epoch WHERE active;
    IF current_epoch IS NULL OR EXISTS (
        SELECT 1 FROM cel_epoch_exclusion WHERE epoch_id = current_epoch AND symbol = source_symbol
    ) THEN RETURN NULL; END IF;
    SELECT c.capture_id INTO matched_capture
    FROM cel_capture c JOIN cel_revision r USING (capture_id)
    JOIN cel_instrument i USING (instrument_id)
    WHERE c.epoch_id = current_epoch AND c.source_xid = pg_current_xact_id()
      AND i.symbol = source_symbol;
    IF matched_capture IS NULL THEN
        RAISE EXCEPTION 'missing CEL capture for % on %', TG_TABLE_NAME, source_symbol USING ERRCODE = '55000';
    END IF;
    IF TG_TABLE_NAME = 'observations' THEN
        source_event := NEW.event_id;
        IF NOT EXISTS (
            SELECT 1 FROM cel_version v JOIN cel_revision r USING (epoch_id, instrument_id, revision_no)
            WHERE r.capture_id = matched_capture AND v.observation_event_id = source_event
        ) THEN
            RAISE EXCEPTION 'missing CEL observation version for %', source_event USING ERRCODE = '55000';
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
