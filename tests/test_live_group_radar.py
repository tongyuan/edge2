from datetime import datetime, timedelta, timezone
from time import sleep
from unittest import TestCase

from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.db import transaction
from tests.db_support import migrate_and_clean, require_test_database


class LiveGroupRadarTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database_url = require_test_database(cls)
        migrate_and_clean(cls.database_url)

    def test_native_migrations_expire_without_ingestion_in_all_three_windows(self):
        client = TestClient(create_app(
            Settings("test", self.database_url, None, False, {}, 32768, "CRITICAL"),
        ))
        fixtures = {"24H": (1, "RADAR24"), "5D": (5, "RADAR5"), "20D": (20, "RADAR20")}
        reference = datetime.now(timezone.utc) + timedelta(seconds=3)
        with transaction(self.database_url) as connection, connection.cursor() as cursor:
            cursor.execute("INSERT INTO saved_symbol_groups(name, member_symbols) VALUES ('Expiry QA', %s)",
                           ([symbol for _, symbol in fixtures.values()],))
            for days, symbol in fixtures.values():
                occurred_at = reference - timedelta(days=days)
                cursor.execute("""
                    INSERT INTO observations (
                        event_id, schema_version, symbol, route, observation_type, observation_price,
                        observation_price_tick, ipda_20w_high, ipda_20w_low, observed_at, received_at, raw_payload
                    ) VALUES (%s, '4.3', %s, 'BTD', 'reclaim', 100, .01, 150, 80, %s, %s, '{}')
                """, (symbol, symbol, occurred_at, occurred_at))
                cursor.execute("""
                    INSERT INTO mrz_events (
                        event_key, sequence, event_type, symbol, route_owner, previous_route_owner, occurred_at,
                        trigger_event_id, old_core_mrz_lower, old_core_mrz_upper, new_core_mrz_lower,
                        new_core_mrz_upper, new_core_mrz_midpoint, structural_location, confirming_observation_count,
                        created_at, new_supporting_observation_count, activation_source
                    ) VALUES (
                        %s, 2, 'MRZ_MIGRATED', %s, 'BTD', 'BTD', %s, %s, 110, 111, 100, 101, 100.5,
                        'deep_discount_core_mrz', 4, %s, 4, 'PRODUCTION_QUALIFIED'
                    )
                """, (symbol + ":native", symbol, occurred_at, symbol, occurred_at))

        def read(window):
            response = client.get("/api/group-radar", params={"window": window})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("no-store", response.headers["Cache-Control"])
            data = response.json()
            self.assertIsNone(data["breadth"])
            self.assertIsNone(data["opportunities"])
            self.assertIsNone(data["freshness"]["cel"]["checkpoint"])
            self.assertEqual(data["overview"]["scope_totals"]["unique_members"], 3)
            self.assertEqual(datetime.fromisoformat(data["overview"]["window"]["as_of"]),
                             datetime.fromisoformat(data["freshness"]["evaluated_at"]))
            return {item["symbol"] for item in data["overview"]["radar_tracker"]["records"]}

        named = client.get("/api/group-radar", params={"window": "24H", "group_id": 1}).json()
        self.assertEqual(named["overview"]["group"]["name"], "Expiry QA")
        self.assertEqual(named["overview"]["scope"], "named_group")
        self.assertEqual(datetime.fromisoformat(named["overview"]["window"]["as_of"]),
                         datetime.fromisoformat(named["freshness"]["evaluated_at"]))
        symbol = client.get("/api/symbols/RADAR24/live-workspace").json()
        self.assertEqual(symbol["detail"]["symbol"], "RADAR24")
        self.assertEqual(symbol["history"]["migrations"][0]["event_key"], "RADAR24:native")
        self.assertEqual(datetime.fromisoformat(symbol["intelligence"]["as_known_at"]),
                         datetime.fromisoformat(symbol["freshness"]["evaluated_at"]))
        self.assertIsNone(symbol["unified"])
        before = {window: read(window) for window in fixtures}
        sleep(max(0, (reference - datetime.now(timezone.utc)).total_seconds()) + .1)
        for window, (_, symbol) in fixtures.items():
            with self.subTest(window=window):
                self.assertEqual(before[window] - read(window), {symbol})
        with transaction(self.database_url) as connection, connection.cursor() as cursor:
            cursor.execute("""
                SELECT (SELECT count(*) FROM observations),
                       (SELECT count(*) FROM mrz_events),
                       (SELECT count(*) FROM web_push_notifications)
            """)
            self.assertEqual(cursor.fetchone(), (3, 3, 0))
