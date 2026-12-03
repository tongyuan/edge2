-- Capture and reconcile historical attributes before dropping operational columns.
LOCK TABLE tradedesk_lifecycle_events, tradedesk_entry_attempts, tradedesk_setups
    IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM tradedesk_lifecycle_events WHERE rr_source = 'OTE')
        OR EXISTS (SELECT 1 FROM tradedesk_setups WHERE rr_source = 'OTE') THEN
        RAISE EXCEPTION 'Unexpected OTE RR source needs explicit archival reconciliation';
    END IF;
END;
$$;

CREATE TABLE legacy_tradedesk_ote_archive (
    source_table TEXT NOT NULL CHECK (source_table IN ('tradedesk_lifecycle_events','tradedesk_entry_attempts')),
    source_record_id TEXT NOT NULL,
    event_id TEXT,
    entry_id TEXT,
    setup_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    canonical_instrument_id UUID,
    source_event_at TIMESTAMPTZ NOT NULL,
    ote_top NUMERIC,
    ote_bottom NUMERIC,
    ote_confirmed_at TIMESTAMPTZ,
    ote_required BOOLEAN,
    archived_at TIMESTAMPTZ NOT NULL DEFAULT transaction_timestamp(),
    source_fingerprint TEXT NOT NULL,
    PRIMARY KEY (source_table, source_record_id)
);

CREATE TEMP VIEW expected_tradedesk_ote_archive AS
SELECT 'tradedesk_lifecycle_events'::text AS source_table, l.id::text AS source_record_id,
       l.event_id, l.entry_id, l.setup_id, l.symbol,
       i.instrument_id AS canonical_instrument_id, l.event_at AS source_event_at,
       l.ote_top, l.ote_bottom, l.ote_confirmed_at, l.ote_required
FROM tradedesk_lifecycle_events l LEFT JOIN cel_instrument i USING (symbol)
WHERE l.ote_top IS NOT NULL OR l.ote_bottom IS NOT NULL OR l.ote_confirmed_at IS NOT NULL OR l.ote_required IS NOT NULL
UNION ALL
SELECT 'tradedesk_entry_attempts', a.entry_id, NULL, a.entry_id, a.setup_id, s.symbol,
       i.instrument_id, a.touched_at, a.ote_top, a.ote_bottom, a.ote_confirmed_at, a.ote_required
FROM tradedesk_entry_attempts a JOIN tradedesk_setups s USING (setup_id)
LEFT JOIN cel_instrument i ON i.symbol = s.symbol
WHERE a.ote_top IS NOT NULL OR a.ote_bottom IS NOT NULL OR a.ote_confirmed_at IS NOT NULL OR a.ote_required IS NOT NULL;

INSERT INTO legacy_tradedesk_ote_archive (
    source_table, source_record_id, event_id, entry_id, setup_id, symbol, canonical_instrument_id,
    source_event_at, ote_top, ote_bottom, ote_confirmed_at, ote_required, source_fingerprint
)
SELECT expected.*, encode(sha256(convert_to(
    (to_jsonb(expected) - 'source_event_at' - 'ote_confirmed_at' ||
        jsonb_build_object('source_event_at', extract(epoch FROM source_event_at),
                           'ote_confirmed_at', extract(epoch FROM ote_confirmed_at)))::text, 'UTF8')), 'hex')
FROM expected_tradedesk_ote_archive expected;

DO $$
BEGIN
    IF EXISTS (
        (SELECT to_jsonb(expected) FROM expected_tradedesk_ote_archive expected
         EXCEPT ALL
         SELECT to_jsonb(archived) - 'archived_at' - 'source_fingerprint'
         FROM legacy_tradedesk_ote_archive archived)
        UNION ALL
        (SELECT to_jsonb(archived) - 'archived_at' - 'source_fingerprint'
         FROM legacy_tradedesk_ote_archive archived
         EXCEPT ALL
         SELECT to_jsonb(expected) FROM expected_tradedesk_ote_archive expected)
    ) THEN
        RAISE EXCEPTION 'OTE archive does not reconcile with source rows';
    END IF;
END;
$$;
DROP VIEW expected_tradedesk_ote_archive;

CREATE TRIGGER legacy_tradedesk_ote_read_only BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
    ON legacy_tradedesk_ote_archive FOR EACH STATEMENT EXECUTE FUNCTION cel_protect_journal();

ALTER TABLE tradedesk_lifecycle_events
    DROP COLUMN ote_top, DROP COLUMN ote_bottom, DROP COLUMN ote_confirmed_at, DROP COLUMN ote_required;
ALTER TABLE tradedesk_entry_attempts
    DROP COLUMN ote_top, DROP COLUMN ote_bottom, DROP COLUMN ote_confirmed_at, DROP COLUMN ote_required;

CREATE OR REPLACE FUNCTION reject_tradedesk_entry_attempt_identity_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.entry_id, NEW.setup_id, NEW.attempt_no, NEW.source, NEW.confirmation_method,
        NEW.zone_top, NEW.zone_bottom, NEW.range_low, NEW.range_high, NEW.range_third,
        NEW.touched_at, NEW.target_price)
       IS DISTINCT FROM
       (OLD.entry_id, OLD.setup_id, OLD.attempt_no, OLD.source, OLD.confirmation_method,
        OLD.zone_top, OLD.zone_bottom, OLD.range_low, OLD.range_high, OLD.range_third,
        OLD.touched_at, OLD.target_price) THEN
        RAISE EXCEPTION 'TradeDesk entry attempt identity and frozen geometry are immutable';
    END IF;
    RETURN NEW;
END;
$$;

ALTER TABLE tradedesk_lifecycle_events ADD CONSTRAINT tradedesk_lifecycle_rr_source_check
    CHECK (rr_source IN ('SB','BISI','SIBI','VI','IFVG','BREAKER'));
ALTER TABLE tradedesk_setups ADD CONSTRAINT tradedesk_setup_rr_source_check
    CHECK (rr_source IN ('SB','BISI','SIBI','VI','IFVG','BREAKER'));
