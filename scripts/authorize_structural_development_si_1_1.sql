-- Run once, explicitly, after schema 034 and the revised app and publisher are active.
-- This is release authorization and does not change the schema or operator preferences.
BEGIN;
SET LOCAL lock_timeout = '3s';
DO $$
DECLARE
    release public.structural_development_alert_release%ROWTYPE;
    boundary timestamptz;
BEGIN
    IF COALESCE((SELECT max(version) FROM public.schema_migrations), '') NOT IN
        ('034_unified_mss_notifications.sql', '035_independent_mss_invalidation_notifications.sql', '036_equal_structural_developments.sql') THEN
        RAISE EXCEPTION 'Structural Development cutover requires a validated schema 034, 035 or 036';
    END IF;
    SELECT * INTO STRICT release FROM public.structural_development_alert_release
    WHERE singleton FOR UPDATE;
    IF release.available AND release.detector_version = 'SI-1.1.0' THEN
        RETURN;
    END IF;
    IF NOT release.available OR release.detector_version <> 'SI-1.0.0' THEN
        RAISE EXCEPTION 'Unexpected Structural Development release state';
    END IF;
    boundary := clock_timestamp();
    UPDATE public.structural_development_alert_release
    SET detector_version = 'SI-1.1.0', live_after = boundary,
        validated_at = boundary, updated_at = boundary
    WHERE singleton;
END
$$;
COMMIT;
SELECT detector_version, available, live_after, validated_at
FROM public.structural_development_alert_release WHERE singleton;
