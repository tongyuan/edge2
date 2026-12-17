SET LOCAL lock_timeout = '3s';

SELECT pg_catalog.pg_advisory_xact_lock(4542548, 2);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM dhr.committed_batch c LEFT JOIN dhr.verified_batch v USING (batch_id)
               WHERE v.batch_id IS NULL) THEN
        RAISE EXCEPTION 'Complete independent verification of committed DHR batches before schema 034'
            USING ERRCODE = '55000';
    END IF;
END;
$$;

ALTER TABLE dhr.approved_batch DROP CONSTRAINT approved_batch_target_schema_check,
    ADD CONSTRAINT approved_batch_target_schema_check CHECK (
        target_schema IN ('033_dhr_recovery_capture.sql', '034_unified_mss_notifications.sql')
    );

CREATE FUNCTION dhr.guard_recovery_schema() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    approved_schema text;
    installed_schema text;
BEGIN
    PERFORM pg_advisory_xact_lock_shared(4542548, 2);
    IF TG_TABLE_NAME = 'approved_batch' THEN
        approved_schema := NEW.target_schema;
    ELSE
        SELECT b.target_schema INTO approved_schema FROM dhr.approved_batch b WHERE b.batch_id = NEW.batch_id;
    END IF;
    SELECT max(version) INTO installed_schema FROM public.schema_migrations;
    IF installed_schema IS DISTINCT FROM '034_unified_mss_notifications.sql'
       OR approved_schema IS DISTINCT FROM installed_schema THEN
        RAISE EXCEPTION 'DHR approval schema does not match the validated target' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION dhr.guard_recovery_schema() FROM PUBLIC;
CREATE TRIGGER dhr_assert_registration_schema BEFORE INSERT ON dhr.approved_batch
FOR EACH ROW EXECUTE FUNCTION dhr.guard_recovery_schema();
CREATE TRIGGER dhr_assert_allocation_schema BEFORE INSERT ON dhr.committed_batch
FOR EACH ROW EXECUTE FUNCTION dhr.guard_recovery_schema();

CREATE TABLE public.unified_mss_notification_cutover (
    singleton boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    enabled_at timestamptz NOT NULL
);
INSERT INTO public.unified_mss_notification_cutover VALUES (TRUE, clock_timestamp());

CREATE TABLE public.unified_mss_notification_eligibility (
    mss_id uuid PRIMARY KEY,
    instrument_id uuid NOT NULL REFERENCES public.cel_instrument (instrument_id),
    direction text NOT NULL CHECK (direction IN ('BUY', 'SELL')),
    occurred_at timestamptz NOT NULL,
    trigger_event_id text NOT NULL UNIQUE REFERENCES public.observations (event_id),
    migration_version_id uuid NOT NULL UNIQUE REFERENCES public.cel_version (version_id),
    pivot_origin text NOT NULL,
    pivot_version_id uuid NOT NULL REFERENCES public.cel_version (version_id),
    confirmation_version_id uuid NOT NULL REFERENCES public.cel_version (version_id),
    epoch_id uuid NOT NULL,
    publication_no bigint NOT NULL,
    eligibility text NOT NULL CHECK (eligibility = 'eligible_forward_capture'),
    event_proof jsonb NOT NULL CHECK (jsonb_typeof(event_proof) = 'object'),
    UNIQUE (instrument_id, direction, pivot_origin),
    FOREIGN KEY (epoch_id, publication_no) REFERENCES public.cel_publication (epoch_id, publication_no)
);

ALTER TABLE public.web_push_notifications
    ADD COLUMN unified_mss_id uuid UNIQUE REFERENCES public.unified_mss_notification_eligibility (mss_id),
    DROP CONSTRAINT web_push_notifications_mss_payload_check,
    ADD CONSTRAINT web_push_notifications_mss_payload_check CHECK (
        CASE WHEN event_type = 'MSS' THEN
            num_nonnulls(mss_id, unified_mss_id) = 1
            AND mss_instrument_id IS NOT NULL AND mss_epoch_id IS NOT NULL
            AND mss_publication_no IS NOT NULL AND mss_opportunity IS NOT NULL
            AND mss_opportunity IN ('BUY', 'SELL') AND mss_broken_pivot_price IS NOT NULL
            AND route_owner IS NULL AND core_mrz_lower IS NULL AND core_mrz_upper IS NULL
        WHEN event_type = 'STDEV' THEN mss_id IS NULL AND unified_mss_id IS NULL
        ELSE mss_id IS NULL AND unified_mss_id IS NULL AND route_owner IS NOT NULL
            AND core_mrz_lower IS NOT NULL AND structural_location IS NOT NULL AND core_mrz_upper IS NOT NULL
        END
    );
