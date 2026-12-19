from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import json
from urllib.parse import parse_qs, urlsplit
from fastapi.testclient import TestClient
from psycopg2.errors import CheckViolation
from psycopg2.extras import RealDictCursor
from app.api import create_app
import unittest

from app.cel import CanonicalEvidenceLedger
from app.config import Settings
from app.db import apply_migrations, transaction
from app.notifications import NotificationPreferencesPayload, NotificationRepository, NotificationService, PushSubscriptionPayload
from app.repository import EdgeRepository
from scripts.publish_cel_opportunities import project_notifications
from tests.db_support import clean, require_test_database
from tests.test_notifications import PRIVATE_KEY, PUBLIC_KEY, RecordingSender, SUBSCRIPTION
from tests.test_reconciliation import payload


CUTOVER = Path("scripts/authorize_structural_development_si_1_1.sql").read_text()
EQUAL_CUTOVER = Path("scripts/authorize_equal_structural_development.sql").read_text()


class StructuralDevelopmentReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = require_test_database(cls)
        apply_migrations(cls.url)

    def setUp(self):
        with transaction(self.url) as conn, conn.cursor() as cursor:
            # Fixture reset only. Subsequent writes use all CEL guards.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute("TRUNCATE cel_epoch, cel_instrument RESTART IDENTITY CASCADE")
        clean(self.url)
        self.sql("UPDATE structural_development_alert_release SET equal_levels_live_after=NULL")
        self.repo = EdgeRepository(self.url)
        self.ledger = CanonicalEvidenceLedger(self.url)
        self.notifications = NotificationRepository(self.url)

    def sql(self, statement, parameters=None):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute(statement, parameters)
            return cursor.fetchall() if cursor.description else []

    def block(self, symbol, index, price, *, live=False):
        observations = {}
        for slot in range(1, 5):
            observation = payload(index * 4 + slot, str(Decimal(price) + Decimal(slot - 1) / 10),
                                  symbol=symbol, ipda_high="1000")
            if live:
                observation = observation.model_copy(update={"observed_at": datetime.now(timezone.utc)})
            self.repo.ingest(observation, Decimal("0.01"))
            observations[observation.event_id] = observation
        return observations

    def seal(self):
        while self.ledger.publish_next():
            pass

    def preferences(self, *, enabled=True):
        self.notifications.update_notification_preferences(NotificationPreferencesPayload(
            alert_scope="TRACKED_GROUPS_ONLY", activation_enabled=False, migration_enabled=True,
            near_miss_enabled=False, pressure_enabled=False, structural_development_enabled=enabled,
        ))

    def test_confirmed_pivots_require_forward_seal_and_authorization(self):
        # Each prefix ends with an unconfirmed anchor. Its next live MRZ
        # confirms the turn while CEL still carries partial baseline lineage.
        cases = {
            "QAHH": ([110, 150, 115, 160], 120, "HH"),
            "QAHL": ([150, 110, 145, 120], 140, "HL"),
            "QALH": ([110, 150, 115, 140], 120, "LH"),
            "QALL": ([150, 115, 145, 110], 130, "LL"),
            "QAOLD": ([150, 110, 145, 120], 140, "HL"),
        }
        for symbol, (series, _, _) in cases.items():
            for index, price in enumerate(series):
                self.block(symbol, index, price)
        self.ledger.start_baseline()
        self.repo.create_saved_group("Tracked", [name for name in cases if name != "QALH"])
        self.preferences()
        self.notifications.upsert_subscription(PushSubscriptionPayload.model_validate(SUBSCRIPTION))
        before = self.sql("SELECT to_jsonb(p) FROM notification_preferences p")
        cutoff = self.sql(CUTOVER)
        self.assertEqual(cutoff, self.sql(CUTOVER))
        self.assertEqual(before, self.sql("SELECT to_jsonb(p) FROM notification_preferences p"))

        # Forward relative to the baseline but market time predates cutover.
        self.block("QAOLD", 4, 140)
        self.seal()
        self.assertEqual(self.notifications.reconcile_sealed_structural_developments(), [])

        for symbol, (_, price, expected) in cases.items():
            if symbol == "QAOLD":
                continue
            with self.subTest(symbol=symbol):
                observations = self.block(symbol, 4, price, live=True)
                (trigger,), = self.sql(
                    "SELECT source_trigger_event_id FROM structural_developments WHERE symbol=%s AND live_eligible",
                    (symbol,),
                )
                observation = observations[trigger]
                self.notifications.reconcile_notifiable_events(observation.event_id)
                assert_count = self.sql(
                    "SELECT event_type FROM web_push_notifications WHERE source_trigger_event_id=%s",
                    (observation.event_id,),
                )
                self.assertEqual(assert_count, [("MRZ_MIGRATED",)])
                self.seal()
                ids = self.notifications.reconcile_sealed_structural_developments()
                self.assertEqual(len(ids), 1)
                self.assertEqual(self.sql(
                    "SELECT structural_development_type FROM web_push_notifications WHERE id=%s", (ids[0],),
                ), [(expected,)])
                eligible = self.sql(
                    "SELECT count(*) FROM structural_developments WHERE symbol=%s AND live_eligible", (symbol,),
                )
                self.assertEqual(eligible, [(1,)])
                self.assertTrue(self.repo.ingest(observation, Decimal("0.01")).duplicate)
                self.assertEqual(self.notifications.reconcile_notifiable_events(observation.event_id), [])
        self.assertEqual(self.notifications.reconcile_sealed_structural_developments(), [])
        self.assertEqual(self.sql("SELECT count(*) FROM web_push_notifications WHERE event_type='STRUCTURAL_DEVELOPMENT'"),
                         [(4,)])
        visible = {row["symbol"] for row in self.notifications.inbox()["items"]
                   if row["event_type"] == "STRUCTURAL_DEVELOPMENT"}
        self.assertEqual(visible, {"QAHH", "QAHL", "QALL"})

        # Simulate fresh publisher/service instances against the same outbox.
        sender = RecordingSender()
        sender.outcomes = [503] * 12
        settings = Settings(
            "test", self.url, None, False, {}, 32768, "CRITICAL",
            web_push_vapid_public_key=PUBLIC_KEY, web_push_vapid_private_key=PRIVATE_KEY,
            web_push_vapid_subject="mailto:qa@example.test",
        )
        for _ in range(12):
            self.assertTrue(project_notifications(
                NotificationService(settings, NotificationRepository(self.url), sender=sender), managed=True,
            ))
        self.assertEqual(self.sql("""
            SELECT n.symbol, count(*), max(a.attempt_number)
            FROM web_push_delivery_attempts a JOIN web_push_notifications n ON n.id=a.notification_id
            WHERE n.event_type='STRUCTURAL_DEVELOPMENT' GROUP BY n.symbol ORDER BY n.symbol
        """), [("QAHH", 3, 3), ("QAHL", 3, 3), ("QALL", 3, 3)])


    def test_equal_level_alerts_are_prospective_neutral_exact_and_deduplicated(self):
        low = [150, 130, 145, 115, 140, 115]
        high = [110, 130, 115, 145, 120, 145]
        cases = {
            "QAEL": (low, 148), "QAEH": (high, 112), "QAPRE": (low, 148),
            "QAOLD": (high, 112), "QADISABLED": (low, 148), "QAOUT": (high, 112),
            "QATOGGLE": (low, 148),
        }
        for symbol, (series, _) in cases.items():
            for index, price in enumerate(series):
                self.block(symbol, index, price)
        self.ledger.start_baseline()
        self.repo.create_saved_group("Tracked", [name for name in cases if name != "QAOUT"])
        self.preferences()
        self.notifications.upsert_subscription(PushSubscriptionPayload.model_validate(SUBSCRIPTION))
        self.sql(CUTOVER)
        release = self.sql("SELECT to_jsonb(r)-'equal_levels_live_after' FROM structural_development_alert_release r")
        self.assertEqual(self.sql("SELECT count(*) FROM structural_developments WHERE development_type IN ('EH','EL')"), [(0,)])
        self.block("QAPRE", 6, 148, live=True)
        self.seal()
        self.assertFalse(self.notifications.reconcile_sealed_structural_developments())
        cutoff = self.sql(EQUAL_CUTOVER)
        self.assertEqual(cutoff, self.sql(EQUAL_CUTOVER))
        self.assertEqual(release, self.sql("SELECT to_jsonb(r)-'equal_levels_live_after' FROM structural_development_alert_release r"))
        self.block("QAOLD", 6, 112)
        self.seal()
        self.preferences(enabled=False)
        self.block("QADISABLED", 6, 148, live=True)
        self.seal()
        self.preferences()
        self.block("QAOUT", 6, 112, live=True)
        self.seal()
        self.repo.create_saved_group("Later member", ["QAOUT"])
        self.block("QATOGGLE", 6, 148, live=True)
        self.preferences(enabled=False)
        self.preferences()
        self.seal()
        self.assertFalse(self.notifications.reconcile_sealed_structural_developments())
        for symbol, expected in (("QAEL", "EL"), ("QAEH", "EH")):
            observations = self.block(symbol, 6, cases[symbol][1], live=True)
            (source,), = self.sql("SELECT source_trigger_event_id FROM structural_developments WHERE symbol=%s AND development_type=%s AND live_eligible", (symbol, expected))
            self.notifications.reconcile_notifiable_events(source)
            self.assertEqual(self.sql("SELECT event_type FROM web_push_notifications WHERE source_trigger_event_id=%s", (source,)), [("MRZ_MIGRATED",)])
            self.seal()
            self.assertEqual(len(self.notifications.reconcile_sealed_structural_developments()), 1)
            self.assertTrue(self.repo.ingest(observations[source], Decimal("0.01")).duplicate)
        self.assertEqual(self.notifications.reconcile_sealed_structural_developments(), [])
        rows = [r for r in self.notifications.inbox()["items"] if r["event_type"]=="STRUCTURAL_DEVELOPMENT" and r["development_type"] in ("EH","EL")]
        self.assertEqual({row["symbol"] for row in rows}, {"QAEL", "QAEH"})
        settings = Settings("test", self.url, None, False, {}, 32768, "CRITICAL", cel_replay_enabled=True,
                            web_push_vapid_public_key=PUBLIC_KEY, web_push_vapid_private_key=PRIVATE_KEY, web_push_vapid_subject="mailto:qa@example.test")
        client = TestClient(create_app(settings))
        for row in rows:
            kind = row["development_type"]
            self.assertIn("Equal Low (EL)" if kind == "EL" else "Equal High (EH)", row["title"])
            self.assertIn("Pivot", row["body"])
            params = parse_qs(urlsplit(row["destination"]).query)
            self.assertEqual(params["event"], params["development"])
            self.assertEqual(params["event_kind"], [f"STRUCTURAL_{kind}_CONFIRMED"])
            response = client.get(f'/api/symbols/{row["symbol"]}/structural-intelligence', params={"checkpoint":params["checkpoint"][0]})
            self.assertEqual(response.status_code, 200)
            match, = [p for p in response.json()["pivots"] if p["development_id"] == params["development"][0]]
            self.assertEqual(match["type"], kind)
            self.assertEqual(Decimal(match["midpoint"]), Decimal(row["pivot_midpoint"]))
        sender = RecordingSender()
        sender.outcomes = [503] * 4 + [None] * 2
        for _ in range(5):
            NotificationService(settings, NotificationRepository(self.url), sender=sender).dispatch_pending(event_type="STRUCTURAL_DEVELOPMENT")
        messages = [json.loads(call["data"]) for call in sender.calls]
        self.assertEqual({message["event_id"] for message in messages}, {row["event_id"] for row in rows})
        self.assertEqual({message["destination"] for message in messages}, {row["destination"] for row in rows})
        self.assertEqual(self.sql("SELECT count(*) FROM web_push_notifications WHERE structural_development_type IN ('EH','EL')"), [(2,)])
        self.assertEqual(self.notifications.reconcile_sealed_structural_developments(), [])
        # Exercise the capture-origin gate directly on a disposable confirmed
        # pivot. No raw observation or journal guard is bypassed, and the
        # original fixture development is restored by the savepoint.
        with transaction(self.url) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT source_trigger_event_id FROM structural_developments WHERE symbol='QATOGGLE' AND development_type='EL'")
            source = cursor.fetchone()["source_trigger_event_id"]
            for origin in ("recovery", "reconcile", "late"):
                cursor.execute("SAVEPOINT equal_replay")
                cursor.execute("DELETE FROM structural_developments WHERE symbol='QATOGGLE' AND development_type='EL'")
                self.repo._record_structural_development(cursor, symbol="QATOGGLE", source_trigger_event_id=source, capture_origin=origin)
                cursor.execute("SELECT live_eligible FROM structural_developments WHERE symbol='QATOGGLE' AND development_type='EL'")
                self.assertFalse(cursor.fetchone()["live_eligible"])
                cursor.execute("ROLLBACK TO SAVEPOINT equal_replay")
            for sql in (
                "UPDATE structural_developments SET maturity='developing', confirmation_time=NULL WHERE symbol='QATOGGLE' AND development_type='EL'",
                "UPDATE web_push_notifications SET structural_development_maturity='developing' WHERE structural_development_type='EH'",
            ):
                cursor.execute("SAVEPOINT equal_maturity")
                with self.assertRaises(CheckViolation):
                    cursor.execute(sql)
                cursor.execute("ROLLBACK TO SAVEPOINT equal_maturity")
        self.preferences(enabled=False)
        self.assertFalse(any(row.get("development_type") in ("EH","EL") for row in self.notifications.inbox()["items"]))
