-- Run once after schema 036 and the reviewed app and publisher are active.
-- Never reset the original SI-1.1.0 cutoff or operator preferences.
BEGIN;
SET LOCAL lock_timeout = '3s';
DO $$
BEGIN
    IF COALESCE((SELECT max(version) FROM public.schema_migrations), '') <>
        '036_equal_structural_developments.sql' THEN
        RAISE EXCEPTION 'Equal structural development cutover requires schema 036';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.structural_development_alert_release
        WHERE singleton AND available AND detector_version = 'SI-1.1.0' FOR UPDATE
    ) THEN
        RAISE EXCEPTION 'Existing SI-1.1.0 Structural Development release is unavailable';
    END IF;
    UPDATE public.structural_development_alert_release
    SET equal_levels_live_after = clock_timestamp()
    WHERE singleton AND equal_levels_live_after IS NULL;
END
$$;
COMMIT;
SELECT equal_levels_live_after
FROM public.structural_development_alert_release WHERE singleton;
