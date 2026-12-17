from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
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
