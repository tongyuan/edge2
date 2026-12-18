from __future__ import annotations

import os
import unittest

from app.db import apply_migrations, transaction


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "").strip()


def require_test_database(_test_case: object) -> str:
    if not TEST_DATABASE_URL:
        raise unittest.SkipTest("TEST_DATABASE_URL is not configured")
    return TEST_DATABASE_URL


def migrate_and_clean(database_url: str) -> None:
    apply_migrations(database_url)
    clean(database_url)


def clean(database_url: str) -> None:
    with transaction(database_url) as connection:
        with connection.cursor() as cursor:
            # Disposable fixture cleanup only. Runtime assertions execute with all guards.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute(
                """
                TRUNCATE TABLE
                    tradedesk_trade_results,
                    tradedesk_entry_attempts,
                    tradedesk_lifecycle_events,
                    tradedesk_setups,
                    saved_symbol_groups,
                    web_push_delivery_attempts,
                    web_push_notifications,
                    web_push_subscriptions,
                    post_activation_pressure_states,
                    current_pressure_events,
                    current_pressure_states,
                    current_production_near_miss_episodes,
                    mrz_production_confirmations,
                    mrz_events,
                    active_mrz,
                    operator_mrz_promotions,
                    instruments,
                    observations,
                    ingestion_rejections
                RESTART IDENTITY CASCADE
                """
            )
            cursor.execute("SET LOCAL session_replication_role = origin")
            cursor.execute(
                """
                UPDATE ingestion_metrics
                SET accepted_payload_count = 0,
                    rejected_payload_count = 0,
                    duplicate_payload_count = 0,
                    latest_accepted_webhook_at = NULL
                WHERE singleton = TRUE
                """
            )
            cursor.execute(
                """
                INSERT INTO notification_preferences (
                    singleton, alert_scope, activation_enabled,
                    migration_enabled, pressure_enabled, near_miss_enabled,
                    structural_transition_enabled, structural_development_enabled
                ) VALUES (TRUE, 'ALL_SYMBOLS', TRUE, TRUE, TRUE, TRUE, TRUE, FALSE)
                ON CONFLICT (singleton) DO UPDATE SET
                    alert_scope = 'ALL_SYMBOLS',
                    activation_enabled = TRUE,
                    migration_enabled = TRUE,
                    pressure_enabled = TRUE,
                    near_miss_enabled = TRUE,
                    structural_transition_enabled = TRUE,
                    structural_development_enabled = FALSE,
                    structural_development_enabled_at = NULL,
                    updated_at = clock_timestamp()
                """
            )
            cursor.execute(
                """
                UPDATE structural_development_alert_release
                SET available = TRUE,
                    detector_version = 'SI-1.0.0',
                    live_after = clock_timestamp(),
                    validated_at = clock_timestamp(),
                    updated_at = clock_timestamp()
                WHERE singleton = TRUE
                """
            )
