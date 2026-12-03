CREATE TABLE cel_epoch (
    epoch_id UUID PRIMARY KEY,
    generation BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    head BIGINT NOT NULL DEFAULT 0 CHECK (head >= 0)
);
CREATE UNIQUE INDEX cel_one_active_epoch ON cel_epoch (active) WHERE active;

CREATE TABLE cel_instrument (
    instrument_id UUID PRIMARY KEY,
    symbol TEXT NOT NULL UNIQUE
);

CREATE TABLE cel_capture (
    capture_id UUID PRIMARY KEY,
    epoch_id UUID NOT NULL REFERENCES cel_epoch,
    source_xid XID8 NOT NULL DEFAULT pg_current_xact_id(),
    origin TEXT NOT NULL CHECK (origin IN ('baseline', 'forward', 'late', 'promotion', 'reconcile')),
    operation_key TEXT NOT NULL,
    UNIQUE (epoch_id, operation_key),
    UNIQUE (epoch_id, capture_id),
    UNIQUE (epoch_id, source_xid)
);

CREATE TABLE cel_revision (
    epoch_id UUID NOT NULL,
    instrument_id UUID NOT NULL REFERENCES cel_instrument,
    revision_no BIGINT NOT NULL CHECK (revision_no >= 1),
    prior_revision BIGINT,
    capture_id UUID NOT NULL,
    input_digest TEXT NOT NULL,
    projection_digest TEXT NOT NULL,
    coverage TEXT NOT NULL CHECK (coverage IN ('complete', 'partial')),
    PRIMARY KEY (epoch_id, instrument_id, revision_no),
    UNIQUE (capture_id, instrument_id),
    FOREIGN KEY (epoch_id, capture_id) REFERENCES cel_capture (epoch_id, capture_id),
    FOREIGN KEY (epoch_id, instrument_id, prior_revision) REFERENCES cel_revision,
    CHECK ((revision_no = 1 AND prior_revision IS NULL) OR
           (prior_revision IS NOT NULL AND prior_revision = revision_no - 1))
);

CREATE TABLE cel_evidence (
    evidence_id UUID PRIMARY KEY,
    instrument_id UUID NOT NULL REFERENCES cel_instrument,
    kind TEXT NOT NULL CHECK (kind IN ('OBSERVATION', 'MRZ_ACTIVATED', 'MRZ_MIGRATED')),
    origin_key TEXT NOT NULL,
    UNIQUE (kind, origin_key),
    UNIQUE (evidence_id, instrument_id)
);
CREATE INDEX cel_evidence_instrument_kind ON cel_evidence (instrument_id, kind);

CREATE TABLE cel_version (
    version_id UUID PRIMARY KEY,
    evidence_id UUID NOT NULL,
    instrument_id UUID NOT NULL,
    epoch_id UUID NOT NULL,
    revision_no BIGINT NOT NULL,
    parent_version_id UUID,
    lifecycle_id UUID REFERENCES cel_evidence,
    effect TEXT NOT NULL CHECK (effect IN ('assert', 'revise', 'retract', 'reinstate')),
    verification TEXT NOT NULL CHECK (verification IN ('baseline', 'partial', 'prospective')),
    occurred_at TIMESTAMPTZ NOT NULL,
    producer_version TEXT NOT NULL,
    digest TEXT NOT NULL,
    observation_event_id TEXT REFERENCES observations(event_id) ON DELETE RESTRICT,
    payload JSONB,
    UNIQUE (version_id, evidence_id),
    UNIQUE (evidence_id, epoch_id, revision_no),
    FOREIGN KEY (evidence_id, instrument_id) REFERENCES cel_evidence (evidence_id, instrument_id),
    FOREIGN KEY (epoch_id, instrument_id, revision_no) REFERENCES cel_revision,
    FOREIGN KEY (parent_version_id, evidence_id) REFERENCES cel_version (version_id, evidence_id),
    CHECK ((effect = 'assert') = (parent_version_id IS NULL)),
    CHECK ((observation_event_id IS NOT NULL AND payload IS NULL AND lifecycle_id IS NULL AND effect = 'assert') OR
           (observation_event_id IS NULL AND payload IS NOT NULL AND lifecycle_id IS NOT NULL))
);
CREATE INDEX cel_version_revision ON cel_version (epoch_id, instrument_id, revision_no);
CREATE UNIQUE INDEX cel_version_observation ON cel_version (observation_event_id) WHERE observation_event_id IS NOT NULL;

CREATE TABLE cel_support (
    version_id UUID NOT NULL REFERENCES cel_version,
    role TEXT NOT NULL CHECK (role IN ('trigger', 'formation_member', 'decision_observation', 'previous_state')),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    support_version_id UUID NOT NULL REFERENCES cel_version,
    PRIMARY KEY (version_id, role, ordinal),
    UNIQUE (version_id, role, support_version_id),
    CHECK (version_id <> support_version_id)
);
CREATE INDEX cel_support_reverse ON cel_support (support_version_id);

CREATE TABLE cel_source_alias (
    epoch_id UUID NOT NULL,
    instrument_id UUID NOT NULL,
    revision_no BIGINT NOT NULL,
    native_key TEXT NOT NULL,
    evidence_id UUID NOT NULL,
    PRIMARY KEY (epoch_id, native_key, evidence_id),
    FOREIGN KEY (epoch_id, instrument_id, revision_no) REFERENCES cel_revision,
    FOREIGN KEY (evidence_id, instrument_id) REFERENCES cel_evidence (evidence_id, instrument_id)
);

CREATE TABLE cel_publication (
    epoch_id UUID NOT NULL,
    publication_no BIGINT NOT NULL CHECK (publication_no > 0),
    capture_id UUID NOT NULL UNIQUE,
    PRIMARY KEY (epoch_id, publication_no),
    FOREIGN KEY (epoch_id, capture_id) REFERENCES cel_capture (epoch_id, capture_id)
);

-- Only a later, explicitly witnessed epoch can re-admit prior immutable versions.
CREATE TABLE cel_baseline_ref (
    epoch_id UUID NOT NULL,
    instrument_id UUID NOT NULL,
    revision_no BIGINT NOT NULL CHECK (revision_no = 1),
    evidence_id UUID NOT NULL,
    version_id UUID NOT NULL,
    PRIMARY KEY (epoch_id, evidence_id),
    FOREIGN KEY (epoch_id, instrument_id, revision_no) REFERENCES cel_revision,
    FOREIGN KEY (version_id, evidence_id) REFERENCES cel_version (version_id, evidence_id),
    FOREIGN KEY (evidence_id, instrument_id) REFERENCES cel_evidence (evidence_id, instrument_id)
);

CREATE FUNCTION cel_protect_journal() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'CEL journal rows are append-only' USING ERRCODE = '55000';
END;
$$;

DO $$
DECLARE relation_name TEXT;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY['cel_instrument', 'cel_capture', 'cel_revision',
        'cel_evidence', 'cel_version', 'cel_support', 'cel_source_alias', 'cel_publication', 'cel_baseline_ref']
    LOOP
        EXECUTE format('CREATE TRIGGER cel_append_only BEFORE UPDATE OR DELETE ON %I '
                       'FOR EACH ROW EXECUTE FUNCTION cel_protect_journal()', relation_name);
    END LOOP;
END;
$$;

CREATE FUNCTION cel_freeze_capture_membership() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE capture_xid XID8;
BEGIN
    IF TG_TABLE_NAME = 'cel_revision' THEN
        SELECT source_xid INTO capture_xid FROM cel_capture WHERE capture_id = NEW.capture_id;
    ELSIF TG_TABLE_NAME = 'cel_support' THEN
        SELECT c.source_xid INTO capture_xid FROM cel_version v
        JOIN cel_revision r USING (epoch_id, instrument_id, revision_no)
        JOIN cel_capture c USING (capture_id) WHERE v.version_id = NEW.version_id;
    ELSE
        SELECT c.source_xid INTO capture_xid FROM cel_revision r JOIN cel_capture c USING (capture_id)
        WHERE r.epoch_id = NEW.epoch_id AND r.instrument_id = NEW.instrument_id AND r.revision_no = NEW.revision_no;
    END IF;
    IF capture_xid IS DISTINCT FROM pg_current_xact_id() THEN
        RAISE EXCEPTION 'CEL capture membership must be staged in its source transaction' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

DO $$
DECLARE relation_name TEXT;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY['cel_revision', 'cel_version', 'cel_support',
        'cel_source_alias', 'cel_baseline_ref']
    LOOP
        EXECUTE format('CREATE TRIGGER cel_freeze_membership BEFORE INSERT ON %I FOR EACH ROW '
                       'EXECUTE FUNCTION cel_freeze_capture_membership()', relation_name);
    END LOOP;
END;
$$;

-- All normal writers take this same gate before their per-symbol lock. The
-- statement guard also fences direct SQL and older binaries at cutover.
CREATE FUNCTION cel_fence_source() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock_shared(4542548, 2);
    IF TG_OP = 'TRUNCATE' AND EXISTS (SELECT 1 FROM cel_epoch) THEN
        RAISE EXCEPTION 'CEL source history cannot be truncated' USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION cel_check_source_capture() RETURNS TRIGGER LANGUAGE plpgsql AS $$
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
    IF current_epoch IS NULL THEN RETURN NULL; END IF;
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

DO $$
DECLARE relation_name TEXT;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY['observations', 'mrz_events', 'active_mrz', 'operator_mrz_promotions']
    LOOP
        EXECUTE format('CREATE TRIGGER cel_fence_source BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I '
                       'FOR EACH STATEMENT EXECUTE FUNCTION cel_fence_source()', relation_name);
        EXECUTE format('CREATE CONSTRAINT TRIGGER cel_source_requires_capture AFTER INSERT OR UPDATE OR DELETE ON %I '
                       'DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION cel_check_source_capture()', relation_name);
    END LOOP;
END;
$$;
