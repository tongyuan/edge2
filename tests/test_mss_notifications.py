from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import unittest
from urllib.parse import parse_qs, urlsplit

from app.cel_opportunities import OpportunityEvidence
from app.config import Settings
from app.db import apply_migrations
from app.notifications import (
    NotificationPreferencesPayload,
    NotificationRepository,
    NotificationService,
    PushSubscriptionPayload,
)
from app.unified_mss_notifications import notification_event
from tests import test_cel_pivots as lineage
from tests.test_cel_opportunities import BEARISH, BULLISH
from tests.test_notifications import PRIVATE_KEY, PUBLIC_KEY, RecordingSender, SUBSCRIPTION
from tests.test_reconciliation import BASE_TIME, payload


class MssNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.environ.get("MSS_NOTIFICATION_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("MSS_NOTIFICATION_TEST_DATABASE_URL is not configured")
        if cls.url in {os.getenv("TEST_DATABASE_URL"), os.getenv("CEL_MSS_TEST_DATABASE_URL")}:
            raise RuntimeError("MSS notifications require a dedicated disposable database")
        apply_migrations(cls.url)

    def setUp(self):
        self.fixture = lineage.CelPivotLineageTests()
        self.fixture.url = self.url
        self.fixture.setUp()
        self.fixture.ledger.enable_mss_opportunities()
        self.notifications = NotificationRepository(self.url)
        self.prefs(False)

    def prefs(self, enabled, scope="ALL_SYMBOLS"):
        return self.notifications.update_notification_preferences(NotificationPreferencesPayload(
            alert_scope=scope, activation_enabled=False, migration_enabled=False,
            near_miss_enabled=False, pressure_enabled=False,
            structural_development_enabled=False, mss_enabled=enabled,
        ))

    def block(self, symbol, index, price, *, live=True):
        if not live:
            return self.fixture.block(index, price, symbol)
        for slot in range(1, 5):
            row = payload(index * 4 + slot, str(Decimal(price) + Decimal(slot - 1) / 10),
                          symbol=symbol, ipda_high="1000")
            row = row.model_copy(update={"observed_at": datetime.now(timezone.utc)})
            self.fixture.repository.ingest(row, Decimal("0.01"))
            self.last_live_observation = row
        return self.fixture.seal()

    def series(self, symbol, prices, *, start=0, live=True):
        for index, price in enumerate(prices, start):
            head = self.block(symbol, index, price, live=live)
        return head

    def test_inbox_scope_exact_checkpoint_persistence_and_mocked_push_retry(self):
        self.series("QAUP", (*BULLISH, 148), live=False)
        self.series("QACLOSED", BEARISH, live=False)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        prefs = self.prefs(True, "TRACKED_GROUPS_ONLY")
        self.assertTrue(prefs["mss_enabled"])
        self.assertFalse(prefs["migration_enabled"])
        self.assertFalse(prefs["structural_development_enabled"])
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.fixture.repository.create_saved_group("First", ["QAUP"])
        self.fixture.repository.create_saved_group("Second", ["QAUP"])
        settings = Settings(
            "test", self.url, None, False, {}, 32768, "CRITICAL",
            cel_replay_enabled=True, web_push_vapid_public_key=PUBLIC_KEY,
            web_push_vapid_private_key=PRIVATE_KEY, web_push_vapid_subject="mailto:qa@example.test",
        )
        sender = RecordingSender()
        sender.outcomes = [503, None, None, None, None]
        service = NotificationService(settings, self.notifications, sender=sender)
        for subscription in (SUBSCRIPTION, {**SUBSCRIPTION, "endpoint": SUBSCRIPTION["endpoint"] + "-two"}):
            self.notifications.upsert_subscription(PushSubscriptionPayload.model_validate(subscription))
        self.series("QAUP", (200, 165, 185, 167, 205), start=7)
        head = self.block("QACLOSED", 6, 112)
        reader = OpportunityEvidence(self.fixture.ledger, head)
        buy = reader.symbol("QAUP")["mss_history"][0]
        sell = reader.symbol("QACLOSED")["mss_history"][0]
        self.assertTrue(self.fixture.repository.ingest(self.last_live_observation, Decimal("0.01")).duplicate)
        self.assertIsNone(self.fixture.ledger.publish_next())
        service.recover()
        self.assertEqual(len(sender.calls), 2)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.assertTrue(NotificationRepository(self.url).notification_preferences()["mss_enabled"])
        inbox = self.notifications.inbox()
        item, = [item for item in inbox["items"] if item["event_type"] == "MSS"]
        self.assertEqual(item["symbol"], "QAUP")
        self.assertFalse(item["is_read"])
        self.assertEqual(item["body"], "Broken LH 185.15 · BUY · Deep Discount")
        query = parse_qs(urlsplit(item["destination"]).query)
        self.assertEqual(query["checkpoint"], [buy["checkpoint"]])
        self.assertEqual(query["event_kind"], ["BULLISH_MSS"])
        proof = notification_event(self.fixture.ledger, "QAUP", query["event"][0][4:], buy["checkpoint"])
        self.assertEqual(proof["event"]["provenance"]["basis"], "sealed_proof")
        self.assertEqual(datetime.fromisoformat(item["occurred_at"]), datetime.fromisoformat(buy["occurred_at"]))
        self.assertNotIn("route_owner", item)
        self.assertNotIn("mrz_lower", item)
        self.assertNotIn("mss_broken_pivot_price", item)
        service.recover()
        self.assertEqual(len(sender.calls), 3, "retry only the failed device")
        self.assertEqual(json.loads(sender.calls[0]["data"]), json.loads(sender.calls[2]["data"]))
        self.prefs(True)
        service.recover()
        self.assertEqual(len(sender.calls), 3)
        self.assertEqual(sell["direction"], "SELL")
        self.assertEqual([row["symbol"] for row in self.notifications.inbox()["items"]
                          if row["event_type"] == "MSS"], ["QAUP"])
        unread = self.notifications.inbox()["unread_count"]
        self.assertTrue(self.notifications.mark_read_by_source_event_key(item["source_event_key"]))
        self.assertEqual(self.notifications.inbox()["unread_count"], unread - 1)
        self.assertTrue(self.notifications.dismiss(item["id"]))
        service.recover()
        self.assertEqual([item["symbol"] for item in self.notifications.inbox()["items"]
                          if item["event_type"] == "MSS"], [])
        self.assertEqual(len(sender.calls), 3)

    def test_opt_in_excludes_prior_and_delayed_events_and_allows_same_direction_refresh(self):
        self.series("QAUP", BULLISH, live=False)
        self.block("QAUP", 6, 148)
        self.prefs(True)
        # Recorded after opt-in, but occurred before it.
        self.series("QALATE", (*BEARISH, 112), live=False)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.series("QAUP", (200, 165, 185, 167, 205), start=7)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.assertEqual(self.notifications.inbox()["items"][0]["broken_pivot_price"], "185.15")
        self.prefs(False)
        self.prefs(True)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.assertEqual(self.notifications.inbox()["items"], [])

    def test_reconciliation_has_no_alert_and_does_not_block_independent_mss(self):
        self.series("QAINDEPENDENT", BEARISH, live=False)
        self.prefs(True)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        first = self.block("QAINDEPENDENT", 6, 112)
        self.assertEqual(sum(row["event_type"] == "MSS" for row in self.notifications.inbox()["items"]), 1)
        late = payload(90, "120", symbol="QAINDEPENDENT", ipda_high="1000")
        late = late.model_copy(update={"observed_at": BASE_TIME + timedelta(seconds=16.5)})
        self.fixture.repository.ingest(late, Decimal("0.01"))
        corrected = self.fixture.seal()
        reader = OpportunityEvidence(self.fixture.ledger, corrected)
        self.assertEqual(reader.symbol("QAINDEPENDENT")["coverage"]["status"], "reconciliation")
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.series("QAINDEPENDENT", (160, 125, 170, 110), start=7)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        items = [row for row in self.notifications.inbox()["items"] if row["event_type"] == "MSS"]
        self.assertEqual([item["opportunity"] for item in items], ["SELL", "SELL"])
        self.assertNotEqual(items[0]["event_id"], items[1]["event_id"])
        self.assertEqual(len(OpportunityEvidence(self.fixture.ledger, first)
                             .symbol("QAINDEPENDENT")["mss_history"]), 1)
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
