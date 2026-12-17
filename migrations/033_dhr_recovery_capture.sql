SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
SET LOCAL search_path = pg_catalog, public, pg_temp;

CREATE SCHEMA dhr;
REVOKE ALL ON SCHEMA dhr FROM PUBLIC;

ALTER TABLE public.cel_capture
    DROP CONSTRAINT cel_capture_origin_check,
    ADD CONSTRAINT cel_capture_origin_check
        CHECK (origin IN ('baseline','forward','late','promotion','reconcile','stdev','recovery')) NOT VALID;

CREATE TABLE dhr.approved_batch (
    batch_id uuid PRIMARY KEY,
    target_host text NOT NULL,
    target_database name NOT NULL,
    target_system_identifier text NOT NULL,
    target_release text NOT NULL CHECK (target_release ~ '^[a-f0-9]{40}$'),
    target_schema text NOT NULL CHECK (target_schema = '033_dhr_recovery_capture.sql'),
    epoch_id uuid NOT NULL,
    starting_publication bigint NOT NULL,
    source_sha256 bytea NOT NULL CHECK (octet_length(source_sha256) = 32),
    manifest_sha256 bytea NOT NULL CHECK (octet_length(manifest_sha256) = 32),
    plan_sha256 bytea NOT NULL CHECK (octet_length(plan_sha256) = 32),
    rehearsal_sha256 bytea NOT NULL CHECK (octet_length(rehearsal_sha256) = 32),
    backup_sha256 bytea NOT NULL CHECK (octet_length(backup_sha256) = 32),
    approval_sha256 bytea NOT NULL UNIQUE CHECK (octet_length(approval_sha256) = 32),
    signature_sha256 bytea NOT NULL CHECK (octet_length(signature_sha256) = 32),
    impact jsonb NOT NULL CHECK (jsonb_typeof(impact) = 'object'),
    approved_principal text NOT NULL CHECK (btrim(approved_principal) <> ''),
    event_count integer NOT NULL CHECK (event_count > 0),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    CHECK (expires_at > registered_at AND expires_at <= registered_at + interval '24 hours'),
    FOREIGN KEY (epoch_id, starting_publication)
        REFERENCES public.cel_publication (epoch_id, publication_no)
);

CREATE TABLE dhr.approved_event (
    batch_id uuid NOT NULL,
    event_id text NOT NULL CHECK (btrim(event_id) <> ''),
    instrument_id uuid NOT NULL REFERENCES public.cel_instrument (instrument_id),
    alert_id text NOT NULL CHECK (btrim(alert_id) <> ''),
    source_ticker text NOT NULL CHECK (position(':' IN source_ticker) > 1),
    occurred_at timestamptz NOT NULL,
    delivery_at timestamptz NOT NULL CHECK (delivery_at >= occurred_at),
    delivery_class text NOT NULL CHECK (delivery_class ~ '^(timeout|http_[45][0-9]{2}|other_failure)$'),
    original_utf8 bytea NOT NULL,
    payload_sha256 bytea NOT NULL CHECK (sha256(original_utf8) = payload_sha256),
    canonical_raw jsonb NOT NULL CHECK (jsonb_typeof(canonical_raw) = 'object'),
    price_tick numeric NOT NULL CHECK (price_tick > 0),
    prior_revision bigint NOT NULL CHECK (prior_revision > 0),
    projection_digest text NOT NULL CHECK (projection_digest ~ '^[a-f0-9]{64}$'),
    reconciliation_class text NOT NULL CHECK (reconciliation_class IN ('A','B')),
    decision_diffs jsonb NOT NULL CHECK (jsonb_typeof(decision_diffs) = 'array'),
    stdev_sha256 bytea CHECK (octet_length(stdev_sha256) = 32),
    stdev_tags jsonb,
    PRIMARY KEY (batch_id, event_id),
    FOREIGN KEY (batch_id) REFERENCES dhr.approved_batch (batch_id)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK (jsonb_typeof(convert_from(original_utf8, 'UTF8')::jsonb) = 'object'),
    CHECK ((convert_from(original_utf8, 'UTF8')::jsonb ->> 'event_id') IS NOT DISTINCT FROM event_id),
    CHECK ((convert_from(original_utf8, 'UTF8')::jsonb ->> 'observed_at')::timestamptz
           IS NOT DISTINCT FROM occurred_at),
    CHECK ((reconciliation_class = 'B') = (jsonb_array_length(decision_diffs) > 0)),
    CHECK ((convert_from(original_utf8, 'UTF8')::jsonb ? 'htf_sd') = (stdev_sha256 IS NOT NULL)),
    CHECK (
        (stdev_sha256 IS NULL AND stdev_tags IS NULL)
        OR (stdev_sha256 IS NOT NULL AND stdev_tags IS NOT NULL
            AND jsonb_typeof(stdev_tags) = 'object'
            AND stdev_tags ?& ARRAY['D','W']
            AND COALESCE(stdev_tags #>> '{D,status}', '') IN ('VALID','UNAVAILABLE','NOT_SUPPLIED')
            AND COALESCE(stdev_tags #>> '{W,status}', '') IN ('VALID','UNAVAILABLE','NOT_SUPPLIED')
            AND (stdev_tags #>> '{D,status}' <> 'NOT_SUPPLIED'
                 OR stdev_tags #>> '{W,status}' <> 'NOT_SUPPLIED'))
    )
);
CREATE INDEX dhr_approved_event_by_source ON dhr.approved_event (event_id);

CREATE TABLE dhr.committed_batch (
    batch_id uuid PRIMARY KEY REFERENCES dhr.approved_batch (batch_id),
    capture_id uuid NOT NULL UNIQUE REFERENCES public.cel_capture (capture_id),
    recovered_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE dhr.verified_batch (
    batch_id uuid PRIMARY KEY REFERENCES dhr.committed_batch (batch_id),
    epoch_id uuid NOT NULL,
    publication_no bigint NOT NULL,
    verification_sha256 bytea NOT NULL CHECK (octet_length(verification_sha256) = 32),
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (epoch_id, publication_no) REFERENCES public.cel_publication (epoch_id, publication_no)
);

CREATE FUNCTION dhr.registration_gate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('dhr-approval:' || NEW.batch_id, 0));
    IF TG_TABLE_NAME = 'approved_event' THEN
        IF EXISTS (SELECT 1 FROM dhr.approved_batch b WHERE b.batch_id = NEW.batch_id) THEN
            RAISE EXCEPTION 'DHR approval membership is already closed' USING ERRCODE = '55000';
        END IF;
    ELSE
        NEW.registered_at := clock_timestamp();
        IF NEW.target_database <> current_database()
           OR (SELECT count(*) FROM dhr.approved_event e WHERE e.batch_id = NEW.batch_id) <> NEW.event_count THEN
            RAISE EXCEPTION 'DHR approval target or membership mismatch' USING ERRCODE = '55000';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER dhr_register_item BEFORE INSERT ON dhr.approved_event
FOR EACH ROW EXECUTE FUNCTION dhr.registration_gate();
CREATE TRIGGER dhr_close_approval BEFORE INSERT ON dhr.approved_batch
FOR EACH ROW EXECUTE FUNCTION dhr.registration_gate();

-- Deliberately require explicit membership of the actual login. The generic
-- privilege predicate treats superusers as members of every role.
CREATE FUNCTION dhr.has_login_role(required_role name) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
        JOIN pg_roles login ON login.oid = m.member
        WHERE r.rolname = required_role AND login.rolname = session_user AND m.inherit_option
    );
$$;

CREATE FUNCTION dhr.guard_capture() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT dhr.has_login_role('edge_dhr_writer') AND NEW.origin <> 'recovery' THEN
        RETURN NEW;
    END IF;
    IF NEW.origin <> 'recovery'
       OR NOT dhr.has_login_role('edge_dhr_writer')
       OR NEW.source_xid IS DISTINCT FROM pg_current_xact_id()
       OR NOT EXISTS (
            SELECT 1 FROM pg_locks
            WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND granted
              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND objsubid = 2 AND classid = 4542548 AND objid = 2 AND mode = 'ExclusiveLock'
       )
       OR NOT EXISTS (
            SELECT 1 FROM dhr.approved_batch b JOIN public.cel_epoch e USING (epoch_id)
            WHERE NEW.operation_key = 'dhr:' || b.batch_id::text AND NEW.epoch_id = b.epoch_id
              AND b.target_database = current_database() AND b.expires_at > clock_timestamp()
              AND e.active AND e.head = b.starting_publication
              AND NOT EXISTS (SELECT 1 FROM dhr.committed_batch k WHERE k.batch_id = b.batch_id)
              AND NOT EXISTS (
                  SELECT 1 FROM public.cel_capture pending
                  LEFT JOIN public.cel_publication p USING (capture_id)
                  WHERE pending.epoch_id = e.epoch_id AND p.capture_id IS NULL
              )
       ) THEN
        RAISE EXCEPTION 'Unapproved or stale DHR capture' USING ERRCODE = '55000';
    END IF;
    LOCK TABLE public.ingestion_rejections IN SHARE MODE NOWAIT;
    RETURN NEW;
END;
$$;
CREATE TRIGGER dhr_capture_role BEFORE INSERT ON public.cel_capture
FOR EACH ROW EXECUTE FUNCTION dhr.guard_capture();

CREATE FUNCTION dhr.bind_capture() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT dhr.has_login_role('edge_dhr_writer')
       OR NOT EXISTS (
            SELECT 1 FROM public.cel_capture c
            JOIN dhr.approved_batch b ON b.epoch_id = c.epoch_id
            WHERE b.batch_id = NEW.batch_id AND c.capture_id = NEW.capture_id
              AND c.operation_key = 'dhr:' || b.batch_id::text AND c.origin = 'recovery'
              AND c.source_xid = pg_current_xact_id()
       ) THEN
        RAISE EXCEPTION 'DHR allocation lacks its authorized source capture' USING ERRCODE = '55000';
    END IF;
    NEW.recovered_at := clock_timestamp();
    RETURN NEW;
END;
$$;
CREATE TRIGGER dhr_allocate_capture BEFORE INSERT ON dhr.committed_batch
FOR EACH ROW EXECUTE FUNCTION dhr.bind_capture();

CREATE FUNCTION dhr.guard_source_insert() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    k dhr.committed_batch%ROWTYPE;
    valid boolean := false;
BEGIN
    IF NOT dhr.has_login_role('edge_dhr_writer') THEN
        RETURN NEW;
    END IF;
    SELECT k1.* INTO STRICT k FROM dhr.committed_batch k1
    JOIN public.cel_capture c USING (capture_id)
    WHERE c.origin = 'recovery' AND c.source_xid = pg_current_xact_id();
    IF TG_TABLE_NAME = 'observations' THEN
        SELECT EXISTS (
            SELECT 1 FROM dhr.approved_event a
            JOIN public.cel_instrument i USING (instrument_id)
            CROSS JOIN LATERAL (SELECT convert_from(a.original_utf8, 'UTF8')::jsonb AS p) src
            WHERE a.batch_id = k.batch_id AND a.event_id = NEW.event_id AND i.symbol = NEW.symbol
              AND a.occurred_at = NEW.observed_at AND NEW.received_at = k.recovered_at
              AND a.price_tick = NEW.observation_price_tick AND a.canonical_raw = NEW.raw_payload
              AND src.p ->> 'symbol' = NEW.symbol AND src.p ->> 'schema_version' = NEW.schema_version
              AND src.p ->> 'route' = NEW.route AND src.p ->> 'observation_type' = NEW.observation_type
              AND (src.p ->> 'observation_price')::numeric = NEW.observation_price
              AND (src.p ->> 'ipda_20w_low')::numeric = NEW.ipda_20w_low
              AND (src.p ->> 'ipda_20w_high')::numeric = NEW.ipda_20w_high
              AND NOT EXISTS (
                  SELECT 1 FROM public.ingestion_rejections j
                  WHERE j.event_id = a.event_id OR j.sanitized_payload ->> 'event_id' = a.event_id
              )
        ) INTO valid;
    ELSIF TG_TABLE_NAME = 'cel_revision' THEN
        SELECT EXISTS (
            SELECT 1 FROM dhr.approved_event a
            JOIN dhr.approved_batch b USING (batch_id)
            JOIN public.cel_revision previous ON previous.epoch_id = b.epoch_id
                AND previous.instrument_id = a.instrument_id AND previous.revision_no = a.prior_revision
            JOIN public.cel_publication p ON p.capture_id = previous.capture_id AND p.epoch_id = b.epoch_id
            WHERE a.batch_id = k.batch_id AND NEW.capture_id = k.capture_id AND NEW.epoch_id = b.epoch_id
              AND a.instrument_id = NEW.instrument_id AND NEW.prior_revision = a.prior_revision
              AND NEW.revision_no = a.prior_revision + 1 AND p.publication_no <= b.starting_publication
              AND NEW.projection_digest = a.projection_digest AND previous.projection_digest = a.projection_digest
              AND NEW.coverage = previous.coverage
              AND NOT EXISTS (
                  SELECT 1 FROM public.cel_epoch_exclusion x
                  JOIN public.cel_instrument i ON i.instrument_id = a.instrument_id
                  WHERE x.epoch_id = b.epoch_id AND x.symbol = i.symbol
              )
        ) INTO valid;
    ELSIF TG_TABLE_NAME = 'cel_evidence' THEN
        SELECT EXISTS (
            SELECT 1 FROM dhr.approved_event a WHERE a.batch_id = k.batch_id
              AND a.instrument_id = NEW.instrument_id AND a.event_id = NEW.origin_key
              AND NEW.kind = 'OBSERVATION'
        ) INTO valid;
    ELSIF TG_TABLE_NAME = 'cel_version' THEN
        SELECT EXISTS (
            SELECT 1 FROM dhr.approved_event a
            JOIN public.cel_evidence e ON e.instrument_id = a.instrument_id AND e.origin_key = a.event_id
            JOIN public.cel_revision r ON r.capture_id = k.capture_id AND r.instrument_id = a.instrument_id
            WHERE a.batch_id = k.batch_id AND a.event_id = NEW.observation_event_id
              AND a.instrument_id = NEW.instrument_id AND e.evidence_id = NEW.evidence_id
              AND e.kind = 'OBSERVATION' AND r.epoch_id = NEW.epoch_id AND r.revision_no = NEW.revision_no
              AND NEW.effect = 'assert' AND NEW.occurred_at = a.occurred_at
              AND NEW.verification = 'prospective' AND NEW.producer_version = 'edge-observation/4.3'
              AND NEW.digest ~ '^[a-f0-9]{64}$'
        ) INTO valid;
    END IF;
    IF NOT valid THEN
        RAISE EXCEPTION 'DHR source row lies outside approved capture membership' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['observations','cel_revision','cel_evidence','cel_version']
    LOOP
        EXECUTE format(
            'CREATE TRIGGER dhr_only_approved_source BEFORE INSERT ON public.%I
             FOR EACH ROW EXECUTE FUNCTION dhr.guard_source_insert()', target);
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION public.stdev_freeze_capture_membership() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF dhr.has_login_role('edge_dhr_writer') THEN
        IF NOT EXISTS (
            SELECT 1 FROM public.cel_capture c
            JOIN dhr.committed_batch k USING (capture_id)
            JOIN dhr.approved_event a ON a.batch_id = k.batch_id AND a.event_id = NEW.event_id
            JOIN public.cel_revision r ON r.capture_id = c.capture_id AND r.instrument_id = a.instrument_id
            JOIN public.cel_version v ON v.epoch_id = r.epoch_id AND v.instrument_id = r.instrument_id
                AND v.revision_no = r.revision_no
            JOIN public.observations o ON o.event_id = v.observation_event_id
            WHERE c.capture_id = NEW.capture_id AND c.origin = 'recovery'
              AND c.source_xid = pg_current_xact_id() AND o.event_id = a.event_id
              AND a.stdev_sha256 IS NOT NULL AND NEW.source_hash = encode(a.stdev_sha256, 'hex')
              AND sha256(convert_to(NEW.source_json, 'UTF8')) = a.stdev_sha256
              AND NEW.source_json::jsonb = (convert_from(a.original_utf8, 'UTF8')::jsonb -> 'htf_sd')
              AND NEW.timeframes = a.stdev_tags
              AND NEW.observation_price = o.observation_price AND NEW.observed_at = o.observed_at
              AND NEW.received_at = k.recovered_at AND NEW.first_known_at >= k.recovered_at
        ) THEN
            RAISE EXCEPTION 'STDEV receipt lies outside approved DHR capture membership' USING ERRCODE = '55000';
        END IF;
        RETURN NEW;
    END IF;

    -- Unchanged 032 decision for ordinary callers, including the CAT exception.
    IF NEW.capture_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM public.cel_capture c
        WHERE c.capture_id = NEW.capture_id AND c.source_xid = pg_current_xact_id()
          AND (
              (c.origin = 'stdev' AND NOT EXISTS (
                  SELECT 1 FROM public.stdev_observation_receipt s WHERE s.capture_id = c.capture_id
              ))
              OR (c.origin = 'late' AND c.operation_key ~ '^cat-recovery:[a-f0-9]{64}$' AND EXISTS (
                  SELECT 1 FROM public.cel_revision r
                  JOIN public.cel_version v USING (epoch_id, instrument_id, revision_no)
                  JOIN public.observations o ON o.event_id = v.observation_event_id
                  WHERE r.capture_id = c.capture_id AND o.symbol = 'CAT' AND o.event_id = NEW.event_id
              ))
          )
    ) THEN
        RAISE EXCEPTION 'STDEV receipt must be staged with its capture';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION dhr.require_complete_capture() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    k dhr.committed_batch%ROWTYPE;
BEGIN
    SELECT * INTO STRICT k FROM dhr.committed_batch WHERE capture_id = NEW.capture_id;
    IF NOT EXISTS (
        SELECT 1 FROM dhr.approved_batch b WHERE b.batch_id = k.batch_id AND b.expires_at > clock_timestamp()
    ) OR EXISTS (
        SELECT 1 FROM dhr.approved_event a WHERE a.batch_id = k.batch_id
          AND (NOT EXISTS (
              SELECT 1 FROM public.cel_revision r
              JOIN public.cel_version v USING (epoch_id, instrument_id, revision_no)
              WHERE r.capture_id = NEW.capture_id AND r.instrument_id = a.instrument_id
                AND v.observation_event_id = a.event_id
          ) OR ((a.stdev_sha256 IS NOT NULL) IS DISTINCT FROM EXISTS (
              SELECT 1 FROM public.stdev_observation_receipt s
              WHERE s.capture_id = NEW.capture_id AND s.event_id = a.event_id
          )))
    ) THEN
        RAISE EXCEPTION 'Incomplete DHR observation or STDEV membership' USING ERRCODE = '55000';
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER dhr_complete_before_commit
AFTER INSERT ON public.cel_capture DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.origin = 'recovery') EXECUTE FUNCTION dhr.require_complete_capture();

CREATE FUNCTION dhr.bind_verification() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT dhr.has_login_role('edge_dhr_verifier')
       OR NOT EXISTS (
            SELECT 1 FROM dhr.committed_batch k JOIN public.cel_publication p USING (capture_id)
            WHERE k.batch_id = NEW.batch_id AND p.epoch_id = NEW.epoch_id
              AND p.publication_no = NEW.publication_no
       ) THEN
        RAISE EXCEPTION 'DHR verification does not name the committed seal' USING ERRCODE = '55000';
    END IF;
    NEW.verified_at := clock_timestamp();
    RETURN NEW;
END;
$$;
CREATE TRIGGER dhr_verify_capture BEFORE INSERT ON dhr.verified_batch
FOR EACH ROW EXECUTE FUNCTION dhr.bind_verification();

DO $$
DECLARE target text;
BEGIN
    FOREACH target IN ARRAY ARRAY['approved_batch','approved_event','committed_batch','verified_batch']
    LOOP
        EXECUTE format(
            'CREATE TRIGGER dhr_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON dhr.%I
             FOR EACH STATEMENT EXECUTE FUNCTION public.cel_protect_journal()', target);
    END LOOP;
END;
$$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA dhr FROM PUBLIC;
REVOKE ALL ON FUNCTION public.stdev_freeze_capture_membership() FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA dhr FROM PUBLIC;

GRANT USAGE ON SCHEMA dhr TO edge_dhr_authorizer, edge_dhr_writer, edge_dhr_verifier, edge_dhr_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA dhr TO edge_dhr_authorizer, edge_dhr_writer, edge_dhr_verifier;
GRANT SELECT (batch_id, epoch_id, starting_publication, manifest_sha256, plan_sha256, event_count)
    ON dhr.approved_batch TO edge_dhr_reader;
GRANT SELECT (batch_id, event_id, instrument_id, reconciliation_class, decision_diffs)
    ON dhr.approved_event TO edge_dhr_reader;
GRANT SELECT ON dhr.committed_batch, dhr.verified_batch TO edge_dhr_reader;
GRANT INSERT ON dhr.approved_batch, dhr.approved_event TO edge_dhr_authorizer;
GRANT INSERT (batch_id, capture_id) ON dhr.committed_batch TO edge_dhr_writer;
GRANT INSERT (batch_id, epoch_id, publication_no, verification_sha256)
    ON dhr.verified_batch TO edge_dhr_verifier;

GRANT INSERT (capture_id, epoch_id, origin, operation_key) ON public.cel_capture TO edge_dhr_writer;
GRANT INSERT ON public.cel_revision, public.cel_evidence, public.cel_version TO edge_dhr_writer;
GRANT INSERT (event_id, schema_version, symbol, route, observation_type, observation_price,
              observation_price_tick, ipda_20w_high, ipda_20w_low, observed_at, received_at, raw_payload)
    ON public.observations TO edge_dhr_writer;
GRANT INSERT (event_id,source_hash,source_json,evidence_version,reference_policy,methodology,
              observation_price,observed_at,received_at,timeframes,capture_id)
    ON public.stdev_observation_receipt TO edge_dhr_writer;
GRANT USAGE ON SEQUENCE public.observations_id_seq TO edge_dhr_writer;

GRANT SELECT ON public.observations, public.stdev_observation_receipt, public.ingestion_rejections,
    public.cel_epoch, public.cel_epoch_exclusion, public.cel_capture, public.cel_revision,
    public.cel_instrument, public.cel_evidence, public.cel_version, public.cel_support,
    public.cel_source_alias, public.cel_baseline_ref, public.cel_publication,
    public.instruments, public.active_mrz, public.mrz_events, public.operator_mrz_promotions,
    public.current_production_near_miss_episodes, public.structural_developments,
    public.structural_transitions, public.saved_symbol_groups, public.notification_preferences,
    public.cel_pivot, public.cel_pivot_version, public.cel_pivot_consumption, public.cel_mss,
    public.cel_opportunity_state, public.cel_pivot_scope, public.cel_mss_scope,
    public.schema_migrations TO edge_dhr_writer, edge_dhr_verifier;
GRANT SELECT (id, source_event_key, source_trigger_event_id, event_type, created_at)
    ON public.web_push_notifications TO edge_dhr_verifier;
GRANT SELECT (id, notification_id, attempted_at) ON public.web_push_delivery_attempts TO edge_dhr_verifier;

-- Read-side projection. Native reads and writes deliberately use different
-- search paths. The underlying source and evidence rows remain append-only.
CREATE SCHEMA dhr_read;
REVOKE ALL ON SCHEMA dhr_read FROM PUBLIC;
CREATE VIEW dhr_read.observations AS
SELECT o.* FROM public.observations o
WHERE NOT EXISTS (
    SELECT 1 FROM dhr.approved_event a
    JOIN dhr.committed_batch k USING (batch_id)
    LEFT JOIN public.cel_publication p USING (capture_id)
    WHERE a.event_id = o.event_id AND p.capture_id IS NULL
);
CREATE VIEW dhr_read.stdev_observation_receipt AS
SELECT s.* FROM public.stdev_observation_receipt s
WHERE NOT EXISTS (
    SELECT 1 FROM dhr.committed_batch k
    LEFT JOIN public.cel_publication p USING (capture_id)
    WHERE k.capture_id = s.capture_id AND p.capture_id IS NULL
);
GRANT USAGE ON SCHEMA dhr_read TO edge_dhr_reader;
GRANT SELECT ON dhr_read.observations, dhr_read.stdev_observation_receipt TO edge_dhr_reader;
GRANT SELECT (occurred_at, canonical_raw, prior_revision, projection_digest, price_tick, stdev_sha256, stdev_tags,
              payload_sha256)
    ON dhr.approved_event TO edge_dhr_reader;
