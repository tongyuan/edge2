-- Closed by default until the operator opts in. Applying this migration
-- records a forward-only boundary and does not scan or enqueue CEL history.
ALTER TABLE notification_preferences
    ADD COLUMN mss_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN mss_enabled_at TIMESTAMPTZ,
    ADD CONSTRAINT notification_preferences_mss_opt_in_check
        CHECK (mss_enabled = (mss_enabled_at IS NOT NULL));

ALTER TABLE web_push_notification_cutovers
    DROP CONSTRAINT web_push_notification_cutovers_event_type_check,
    ADD CONSTRAINT web_push_notification_cutovers_event_type_check CHECK (
        event_type IN ('MRZ_MIGRATED', 'POST_ACTIVATION_PRESSURE_CHANGED', 'MSS')
    );

INSERT INTO web_push_notification_cutovers (event_type, enabled_at)
VALUES ('MSS', clock_timestamp());

ALTER TABLE web_push_notifications
    DROP CONSTRAINT web_push_notifications_event_type_check,
    ADD CONSTRAINT web_push_notifications_event_type_check CHECK (
        event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED', 'ROUTE_CHANGED',
            'MRZ_NEAR_MISS', 'POST_ACTIVATION_PRESSURE_CHANGED',
            'STRUCTURAL_TRANSITION', 'STRUCTURAL_DEVELOPMENT', 'MSS')
    ),
    ALTER COLUMN route_owner DROP NOT NULL,
    ALTER COLUMN structural_location DROP NOT NULL,
    ALTER COLUMN core_mrz_lower DROP NOT NULL,
    ALTER COLUMN core_mrz_upper DROP NOT NULL,
    ADD COLUMN mss_id UUID REFERENCES cel_mss (pivot_id),
    ADD COLUMN mss_instrument_id UUID REFERENCES cel_instrument (instrument_id),
    ADD COLUMN mss_epoch_id UUID,
    ADD COLUMN mss_publication_no BIGINT,
    ADD COLUMN mss_opportunity TEXT,
    ADD COLUMN mss_broken_pivot_price NUMERIC,
    ADD FOREIGN KEY (mss_epoch_id, mss_publication_no)
        REFERENCES cel_publication (epoch_id, publication_no),
    ADD CONSTRAINT web_push_notifications_mss_payload_check CHECK (
        CASE WHEN event_type = 'MSS' THEN
            mss_id IS NOT NULL AND mss_instrument_id IS NOT NULL
            AND mss_epoch_id IS NOT NULL AND mss_publication_no IS NOT NULL
            AND mss_opportunity IS NOT NULL AND mss_opportunity IN ('BUY', 'SELL')
            AND mss_broken_pivot_price IS NOT NULL
            AND route_owner IS NULL AND core_mrz_lower IS NULL AND core_mrz_upper IS NULL
        ELSE
            mss_id IS NULL AND route_owner IS NOT NULL AND structural_location IS NOT NULL
            AND core_mrz_lower IS NOT NULL AND core_mrz_upper IS NOT NULL
        END
    );
