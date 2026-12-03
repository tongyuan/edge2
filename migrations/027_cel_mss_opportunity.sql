ALTER TABLE cel_publication ADD COLUMN recorded_at TIMESTAMPTZ;
ALTER TABLE cel_publication ALTER COLUMN recorded_at SET DEFAULT clock_timestamp();

CREATE TABLE cel_mss_scope (
    epoch_id UUID PRIMARY KEY REFERENCES cel_pivot_scope,
    enabled_after BIGINT NOT NULL,
    FOREIGN KEY (epoch_id, enabled_after) REFERENCES cel_publication (epoch_id, publication_no)
);

ALTER TABLE cel_pivot_consumption ADD UNIQUE (pivot_id, epoch_id, publication_no);

CREATE TABLE cel_mss (
    pivot_id UUID PRIMARY KEY,
    epoch_id UUID NOT NULL,
    publication_no BIGINT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('BUY', 'SELL')),
    occurred_at TIMESTAMPTZ NOT NULL,
    ipda_location TEXT,
    FOREIGN KEY (pivot_id, epoch_id, publication_no)
        REFERENCES cel_pivot_consumption (pivot_id, epoch_id, publication_no)
);

-- One decision per instrument and seal. A new formation also records the
-- disposition of the preceding lifecycle without rewriting its old decisions.
CREATE TABLE cel_opportunity_state (
    instrument_id UUID NOT NULL REFERENCES cel_instrument,
    epoch_id UUID NOT NULL,
    publication_no BIGINT NOT NULL,
    formation_id UUID NOT NULL REFERENCES cel_mss,
    reference_id UUID NOT NULL REFERENCES cel_mss,
    action TEXT NOT NULL CHECK (action IN ('formed', 'refreshed', 'invalidated', 'reconciliation')),
    prior_formation_id UUID REFERENCES cel_mss,
    reason TEXT NOT NULL,
    migration_version_id UUID REFERENCES cel_version,
    PRIMARY KEY (instrument_id, epoch_id, publication_no),
    FOREIGN KEY (epoch_id, publication_no) REFERENCES cel_publication (epoch_id, publication_no),
    CHECK (prior_formation_id IS NULL OR (action = 'formed' AND prior_formation_id <> formation_id)),
    CHECK ((action = 'reconciliation') = (migration_version_id IS NULL))
);
CREATE INDEX cel_mss_publication ON cel_mss (epoch_id, publication_no);
CREATE INDEX cel_opportunity_history ON cel_opportunity_state (formation_id, publication_no);

DO $$
DECLARE relation_name TEXT;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY['cel_mss_scope', 'cel_mss', 'cel_opportunity_state']
    LOOP
        EXECUTE format('CREATE TRIGGER cel_append_only BEFORE UPDATE OR DELETE ON %I '
                       'FOR EACH ROW EXECUTE FUNCTION cel_protect_journal()', relation_name);
    END LOOP;
    FOREACH relation_name IN ARRAY ARRAY['cel_mss', 'cel_opportunity_state']
    LOOP
        EXECUTE format('CREATE TRIGGER cel_mss_seal BEFORE INSERT ON %I '
                       'FOR EACH ROW EXECUTE FUNCTION cel_require_pivot_seal()', relation_name);
    END LOOP;
END;
$$;

CREATE FUNCTION cel_require_mss_lifecycle() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM cel_mss_scope s
               WHERE s.epoch_id = NEW.epoch_id AND s.enabled_after < NEW.publication_no)
       AND NOT EXISTS (
           SELECT 1 FROM cel_mss m JOIN cel_pivot p ON p.pivot_id = m.pivot_id
           JOIN cel_opportunity_state o ON o.reference_id = m.pivot_id
             AND o.instrument_id = p.instrument_id AND o.epoch_id = m.epoch_id
             AND o.publication_no = m.publication_no AND o.action IN ('formed', 'refreshed')
           WHERE m.pivot_id = NEW.pivot_id
       )
    THEN
        RAISE EXCEPTION 'Integrated pivot consumption requires MSS and opportunity evidence' USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER cel_mss_lifecycle_complete AFTER INSERT ON cel_pivot_consumption
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION cel_require_mss_lifecycle();
