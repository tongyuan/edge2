SET LOCAL lock_timeout = '3s';

SELECT pg_catalog.pg_advisory_xact_lock(4542548, 2);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM dhr.committed_batch c LEFT JOIN dhr.verified_batch v USING (batch_id)
               WHERE v.batch_id IS NULL) THEN
        RAISE EXCEPTION 'Complete independent verification of committed DHR batches before schema 035'
            USING ERRCODE = '55000';
    END IF;
END;
$$;

ALTER TABLE dhr.approved_batch DROP CONSTRAINT approved_batch_target_schema_check,
    ADD CONSTRAINT approved_batch_target_schema_check CHECK (
        target_schema IN ('033_dhr_recovery_capture.sql', '034_unified_mss_notifications.sql', '035_independent_mss_invalidation_notifications.sql')
    );

CREATE OR REPLACE FUNCTION dhr.guard_recovery_schema() RETURNS trigger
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
    IF installed_schema IS DISTINCT FROM '035_independent_mss_invalidation_notifications.sql'
       OR approved_schema IS DISTINCT FROM installed_schema THEN
        RAISE EXCEPTION 'DHR approval schema does not match the validated target' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION dhr.guard_recovery_schema() FROM PUBLIC;
CREATE TABLE public.mss_invalidation_notification_cutover (
    singleton boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    enabled_at timestamptz NOT NULL
);
-- Installed during a separately approved future cutover; no historical sweep.
INSERT INTO public.mss_invalidation_notification_cutover VALUES (TRUE, clock_timestamp());

CREATE TABLE public.mss_invalidation_notification_eligibility (
    invalidation_id uuid PRIMARY KEY,
    original_mss_id uuid NOT NULL UNIQUE,
    instrument_id uuid NOT NULL REFERENCES public.cel_instrument (instrument_id),
    direction text NOT NULL CHECK (direction IN ('BUY','SELL')),
    occurred_at timestamptz NOT NULL,
    trigger_event_id text NOT NULL REFERENCES public.observations (event_id),
    migration_version_id uuid NOT NULL REFERENCES public.cel_version (version_id),
    original_trigger_version_id uuid NOT NULL REFERENCES public.cel_version (version_id),
    broken_pivot_version_id uuid NOT NULL REFERENCES public.cel_version (version_id),
    epoch_id uuid NOT NULL,
    publication_no bigint NOT NULL,
    event_proof jsonb NOT NULL CHECK (jsonb_typeof(event_proof) = 'object'),
    FOREIGN KEY (epoch_id, publication_no) REFERENCES public.cel_publication (epoch_id, publication_no)
);

CREATE TRIGGER mss_invalidation_alert_immutable
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.mss_invalidation_notification_eligibility
FOR EACH STATEMENT EXECUTE FUNCTION public.cel_protect_journal();

ALTER TABLE public.web_push_notifications
    ADD COLUMN mss_invalidation_id uuid UNIQUE REFERENCES public.mss_invalidation_notification_eligibility(invalidation_id),
    ADD COLUMN mss_invalidation_context jsonb,
    DROP CONSTRAINT web_push_notifications_event_type_check,
    DROP CONSTRAINT web_push_notifications_mss_payload_check,
    ADD CONSTRAINT web_push_notifications_event_type_check CHECK (
        event_type IN ('MRZ_ACTIVATED','MRZ_MIGRATED','ROUTE_CHANGED','MRZ_NEAR_MISS',
            'POST_ACTIVATION_PRESSURE_CHANGED','STRUCTURAL_TRANSITION','STRUCTURAL_DEVELOPMENT',
            'MSS','MSS_INVALIDATED','STDEV')
    ),
    ADD CONSTRAINT web_push_notifications_mss_payload_check CHECK (
        CASE WHEN event_type IN ('MSS','MSS_INVALIDATED') THEN
            ((event_type = 'MSS' AND num_nonnulls(mss_id, unified_mss_id) = 1 AND mss_invalidation_id IS NULL
              AND mss_invalidation_context IS NULL)
             OR (event_type = 'MSS_INVALIDATED' AND mss_id IS NULL AND unified_mss_id IS NULL
                 AND mss_invalidation_id IS NOT NULL AND mss_invalidation_context IS NOT NULL))
            AND mss_instrument_id IS NOT NULL AND mss_epoch_id IS NOT NULL AND mss_publication_no IS NOT NULL
            AND mss_opportunity IS NOT NULL AND mss_opportunity IN ('BUY','SELL')
            AND mss_broken_pivot_price IS NOT NULL AND route_owner IS NULL
            AND core_mrz_lower IS NULL AND core_mrz_upper IS NULL
        WHEN event_type = 'STDEV' THEN mss_id IS NULL AND unified_mss_id IS NULL
            AND mss_invalidation_id IS NULL AND mss_invalidation_context IS NULL
        ELSE mss_id IS NULL AND unified_mss_id IS NULL AND mss_invalidation_id IS NULL
            AND mss_invalidation_context IS NULL AND route_owner IS NOT NULL
            AND core_mrz_lower IS NOT NULL AND structural_location IS NOT NULL AND core_mrz_upper IS NOT NULL
        END
    );
