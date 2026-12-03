-- Scoped confirmed-pivot projection. All evidence and publication tokens come from CEL.
CREATE TABLE cel_pivot_scope (
    epoch_id UUID PRIMARY KEY,
    enabled_after BIGINT NOT NULL,
    FOREIGN KEY (epoch_id, enabled_after) REFERENCES cel_publication (epoch_id, publication_no)
);

CREATE TABLE cel_pivot (
    pivot_id UUID PRIMARY KEY,
    instrument_id UUID NOT NULL,
    lifecycle_id UUID NOT NULL,
    anchor_id UUID NOT NULL,
    family TEXT NOT NULL CHECK (family IN ('high', 'low')),
    UNIQUE (instrument_id, lifecycle_id, anchor_id, family),
    FOREIGN KEY (anchor_id, instrument_id) REFERENCES cel_evidence (evidence_id, instrument_id),
    FOREIGN KEY (lifecycle_id, instrument_id) REFERENCES cel_evidence (evidence_id, instrument_id)
);

CREATE TABLE cel_pivot_version (
    version_id UUID PRIMARY KEY,
    pivot_id UUID NOT NULL REFERENCES cel_pivot,
    epoch_id UUID NOT NULL,
    publication_no BIGINT NOT NULL,
    previous_version_id UUID,
    anchor_version_id UUID NOT NULL REFERENCES cel_version,
    confirmation_version_id UUID NOT NULL REFERENCES cel_version,
    pivot_type TEXT NOT NULL,
    midpoint NUMERIC NOT NULL,
    input_refs JSONB NOT NULL,
    detector_version TEXT NOT NULL,
    eligibility TEXT NOT NULL CHECK (eligibility IN ('armed', 'withheld', 'ambiguous', 'material', 'removed')),
    reason TEXT NOT NULL,
    superseded_by UUID REFERENCES cel_pivot,
    UNIQUE (version_id, pivot_id),
    UNIQUE (pivot_id, epoch_id, publication_no),
    FOREIGN KEY (previous_version_id, pivot_id) REFERENCES cel_pivot_version (version_id, pivot_id),
    FOREIGN KEY (epoch_id, publication_no) REFERENCES cel_publication (epoch_id, publication_no),
    CHECK (superseded_by IS DISTINCT FROM pivot_id)
);

CREATE TABLE cel_pivot_consumption (
    pivot_id UUID PRIMARY KEY REFERENCES cel_pivot,
    pivot_version_id UUID NOT NULL,
    epoch_id UUID NOT NULL,
    publication_no BIGINT NOT NULL,
    previous_migration_version_id UUID NOT NULL REFERENCES cel_version,
    trigger_migration_id UUID NOT NULL UNIQUE REFERENCES cel_evidence,
    trigger_migration_version_id UUID NOT NULL UNIQUE REFERENCES cel_version,
    FOREIGN KEY (pivot_version_id, pivot_id) REFERENCES cel_pivot_version (version_id, pivot_id),
    FOREIGN KEY (epoch_id, publication_no) REFERENCES cel_publication (epoch_id, publication_no)
);

-- A pivot version or use is visible at the seal that committed it.
-- Prevent later writers from changing the meaning of an existing checkpoint.
CREATE FUNCTION cel_require_pivot_seal() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM cel_publication
        WHERE epoch_id = NEW.epoch_id AND publication_no = NEW.publication_no
          AND xmin::text::bigint = (pg_current_xact_id()::text::bigint % 4294967296)
    ) THEN
        RAISE EXCEPTION 'Pivot evidence requires the active CEL sealing transaction' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

DO $$
DECLARE relation_name TEXT;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY[
        'cel_pivot_scope', 'cel_pivot', 'cel_pivot_version', 'cel_pivot_consumption'
    ]
    LOOP
        EXECUTE format('CREATE TRIGGER cel_append_only BEFORE UPDATE OR DELETE ON %I '
                       'FOR EACH ROW EXECUTE FUNCTION cel_protect_journal()', relation_name);
    END LOOP;
    FOREACH relation_name IN ARRAY ARRAY['cel_pivot_version', 'cel_pivot_consumption']
    LOOP
        EXECUTE format('CREATE TRIGGER cel_pivot_seal BEFORE INSERT ON %I '
                       'FOR EACH ROW EXECUTE FUNCTION cel_require_pivot_seal()', relation_name);
    END LOOP;
END;
$$;
