SET LOCAL lock_timeout = '3s';

SELECT pg_catalog.pg_advisory_xact_lock(4542548, 2);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM dhr.committed_batch c LEFT JOIN dhr.verified_batch v USING (batch_id)
               WHERE v.batch_id IS NULL) THEN
        RAISE EXCEPTION 'Complete independent verification of committed DHR batches before schema 036'
            USING ERRCODE = '55000';
    END IF;
END;
$$;

ALTER TABLE dhr.approved_batch DROP CONSTRAINT approved_batch_target_schema_check,
    ADD CONSTRAINT approved_batch_target_schema_check CHECK (
        target_schema IN ('033_dhr_recovery_capture.sql', '034_unified_mss_notifications.sql', '035_independent_mss_invalidation_notifications.sql', '036_equal_structural_developments.sql')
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
    IF installed_schema IS DISTINCT FROM '036_equal_structural_developments.sql'
       OR approved_schema IS DISTINCT FROM installed_schema THEN
        RAISE EXCEPTION 'DHR approval schema does not match the validated target' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION dhr.guard_recovery_schema() FROM PUBLIC;

-- Expand the existing confirmed development vocabulary without rewriting rows.
ALTER TABLE public.structural_developments
    DROP CONSTRAINT structural_developments_development_type_check,
    ADD CONSTRAINT structural_developments_development_type_check CHECK (
        development_type IN ('HH', 'HL', 'LH', 'LL', 'EH', 'EL')
        AND (development_type NOT IN ('EH', 'EL') OR maturity = 'confirmed')
    );

ALTER TABLE public.web_push_notifications
    DROP CONSTRAINT web_push_notifications_development_payload_check,
    ADD CONSTRAINT web_push_notifications_development_payload_check CHECK (
        event_type <> 'STRUCTURAL_DEVELOPMENT'
        OR (
            structural_development_id IS NOT NULL
            AND structural_development_type IN ('HH', 'HL', 'LH', 'LL', 'EH', 'EL')
            AND structural_development_maturity IN ('developing', 'confirmed')
            AND (structural_development_type NOT IN ('EH', 'EL') OR structural_development_maturity = 'confirmed')
            AND migration_structure IN ('ascending', 'descending', 'transitional', 'undetermined')
            AND route_hypothesis IS NOT NULL
        )
    );

-- A separate explicit cutover leaves every existing release field untouched.
ALTER TABLE public.structural_development_alert_release
    ADD COLUMN equal_levels_live_after TIMESTAMPTZ;
