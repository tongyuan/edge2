ALTER TABLE notification_preferences
    ADD COLUMN stdev_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN stdev_enabled_at TIMESTAMPTZ,
    ADD COLUMN stdev_policy_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    ADD COLUMN stdev_route TEXT NOT NULL DEFAULT 'all' CHECK (stdev_route IN ('all','BTD','STR')),
    ADD COLUMN stdev_timeframe TEXT NOT NULL DEFAULT 'W' CHECK (stdev_timeframe IN ('any','D','W','both')),
    ADD COLUMN stdev_depth SMALLINT NOT NULL DEFAULT 2 CHECK (stdev_depth BETWEEN 1 AND 4),
    ADD CONSTRAINT notification_preferences_stdev_opt_in CHECK (stdev_enabled = (stdev_enabled_at IS NOT NULL));

ALTER TABLE web_push_notification_cutovers
    DROP CONSTRAINT web_push_notification_cutovers_event_type_check,
    ADD CONSTRAINT web_push_notification_cutovers_event_type_check CHECK (
        event_type IN ('MRZ_MIGRATED', 'POST_ACTIVATION_PRESSURE_CHANGED', 'MSS', 'STDEV')
    );
INSERT INTO web_push_notification_cutovers (event_type, enabled_at) VALUES ('STDEV', clock_timestamp());

ALTER TABLE web_push_notifications
    ADD COLUMN stdev_receipt_id BIGINT REFERENCES stdev_observation_receipt(id) ON DELETE CASCADE,
    ADD COLUMN stdev_context JSONB,
    DROP CONSTRAINT web_push_notifications_event_type_check,
    DROP CONSTRAINT web_push_notifications_mss_payload_check,
    ADD CONSTRAINT web_push_notifications_event_type_check CHECK (
        event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED', 'ROUTE_CHANGED', 'MRZ_NEAR_MISS',
            'POST_ACTIVATION_PRESSURE_CHANGED', 'STRUCTURAL_TRANSITION', 'STRUCTURAL_DEVELOPMENT', 'MSS', 'STDEV')
    ),
    ADD CONSTRAINT web_push_notifications_mss_payload_check CHECK (
        CASE WHEN event_type = 'MSS' THEN
            mss_id IS NOT NULL AND mss_instrument_id IS NOT NULL
            AND mss_epoch_id IS NOT NULL AND mss_publication_no IS NOT NULL
            AND mss_opportunity IS NOT NULL AND mss_opportunity IN ('BUY', 'SELL')
            AND mss_broken_pivot_price IS NOT NULL
            AND route_owner IS NULL AND core_mrz_lower IS NULL AND core_mrz_upper IS NULL
        WHEN event_type = 'STDEV' THEN mss_id IS NULL
        ELSE
            mss_id IS NULL AND route_owner IS NOT NULL AND structural_location IS NOT NULL
            AND core_mrz_lower IS NOT NULL AND core_mrz_upper IS NOT NULL
        END
    ),
    ADD CONSTRAINT web_push_notifications_stdev_payload_check CHECK (
        CASE WHEN event_type = 'STDEV' THEN
            stdev_receipt_id IS NOT NULL AND stdev_context IS NOT NULL
            AND route_owner IS NOT NULL AND structural_location IS NULL
            AND core_mrz_lower IS NULL AND core_mrz_upper IS NULL
        ELSE stdev_receipt_id IS NULL AND stdev_context IS NULL
        END
    );
