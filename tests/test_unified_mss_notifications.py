from datetime import datetime, timezone
from decimal import Decimal
import json
import os
import unittest
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from psycopg2.extras import RealDictCursor

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.cel_opportunities import OpportunityEvidence
from app.config import Settings
from app.db import apply_migrations, transaction
from app.notifications import NotificationPreferencesPayload, NotificationRepository, NotificationService, PushSubscriptionPayload
from app.unified_mss import UnifiedMssEvidence, scan_mss
from app.unified_mss_notifications import notification_event
from scripts.dhr_recovery import recovery_schema
from tests.db_support import clean
from tests.test_cel_opportunities import BEARISH, BULLISH
from tests.test_notifications import PRIVATE_KEY, PUBLIC_KEY, RecordingSender, SUBSCRIPTION
from tests.test_reconciliation import payload
from tests.test_unified_mss import migration_rows


class XauusdNotificationEvidenceTests(unittest.TestCase):
    def test_xauusd_native_sequences_and_exact_midpoints(self):
        # Preserve the audited #21–26 states and use a synthetic earlier prefix.
        prices = [str(3500 + 4 * index) for index in range(20)]
        rows = migration_rows(prices + ["3666.795", "3631.800", "3763.3425",
                                         "3662.385", "3703.3325", "3661.80"], symbol="XAUUSD")
        for row in rows:
            row["version_id"] = row["event_key"]
            row["publication_no"] = row["sequence"]
        events, _, reasons, _, _ = scan_mss("XAUUSD", "audit-fixture", rows, require_published=True)
        self.assertEqual(reasons, [])
        event, = [event for event in events if event["trigger"]["sequence"] == 26]
        self.assertEqual(event["direction"], "SELL")
        self.assertEqual(event["trigger"]["midpoint"], "3661.80")
        self.assertEqual((event["broken_pivot"]["classification"], event["broken_pivot"]["sequence"],
                          event["broken_pivot"]["midpoint"]), ("HL", 24, "3662.385"))
        self.assertEqual(event["confirmation"]["sequence"], 25)
        self.assertEqual(event["invalidation_pivot"]["midpoint"], "3703.3325")
        self.assertEqual(event["invalidation_pivot"]["confirmation"]["sequence"], 26)
        self.assertEqual(event["provenance"]["basis"], "chronological_projection")
        self.assertIsNone(event["provenance"]["sealed_proof"])
        rows[24]["version_id"] = None
        gated, _, reasons, _, _ = scan_mss("XAUUSD", "audit-fixture", rows, require_published=True)
        self.assertIn("unpublished_notification_reference", reasons)
        self.assertFalse(any(event["trigger"]["sequence"] == 26 for event in gated))


class UnifiedMssNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.environ.get("UNIFIED_MSS_NOTIFICATION_TEST_DSN")
        if not cls.url:
            raise unittest.SkipTest("A dedicated local UNIFIED_MSS_NOTIFICATION_TEST_DSN is required")
        from psycopg2.extensions import parse_dsn
        db = parse_dsn(cls.url)
        if db.get("host") not in {"127.0.0.1", "localhost"} or db.get("dbname") != "edgeqa_unified_mss":
            raise RuntimeError("Expected the isolated edgeqa_unified_mss fixture")
        apply_migrations(cls.url)

    def setUp(self):
        from app.repository import EdgeRepository

        with transaction(self.url) as conn, conn.cursor() as cursor:
            # Fixture reset only. Subsequent writes use all CEL guards.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute("TRUNCATE cel_epoch, cel_instrument RESTART IDENTITY CASCADE")
        clean(self.url)
        self.repo = EdgeRepository(self.url)
        self.ledger = CanonicalEvidenceLedger(self.url)
        self.notifications = NotificationRepository(self.url)
        self.prefs(False)
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("UPDATE mss_invalidation_notification_cutover SET enabled_at=clock_timestamp()")
        self.latest = None

    def prefs(self, mss, scope="ALL_SYMBOLS"):
        self.notifications.update_notification_preferences(NotificationPreferencesPayload(
            alert_scope=scope, activation_enabled=False, migration_enabled=True, near_miss_enabled=False,
            pressure_enabled=False, structural_development_enabled=False, mss_enabled=mss,
        ))

    def block(self, symbol, index, price, *, live=True, seal=True, reconcile_migration=False):
        for slot in range(1, 5):
            event = payload(index * 4 + slot, str(Decimal(price) + Decimal(slot - 1) / 10),
                            symbol=symbol, ipda_high="1000")
            if live:
                event = event.model_copy(update={"observed_at": datetime.now(timezone.utc)})
            self.repo.ingest(event, Decimal("0.01"))
            self.latest = event
            if reconcile_migration:
                self.notifications.reconcile_notifiable_events(event.event_id)
        if seal:
            self.seal()

    def seal(self):
        while self.ledger.publish_next():
            pass

    def enable(self):
        self.ledger.start_baseline()
        self.ledger.enable_pivot_journal()
        self.ledger.enable_mss_opportunities()

    def get_notifications(self):
        return [row for row in self.notifications.inbox()["items"] if row["event_type"] == "MSS"]

    def test_dhr_authorization_accepts_036_but_rejects_an_old_plan_or_future_schema(self):
        with transaction(self.url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""SELECT EXISTS (SELECT 1 FROM schema_migrations
                                             WHERE version='033_dhr_recovery_capture.sql') AS installed""")
            self.assertTrue(cursor.fetchone()["installed"])
            self.assertEqual(recovery_schema(cursor), "036_equal_structural_developments.sql")
            with self.assertRaisesRegex(ValueError, "approval targets another schema"):
                recovery_schema(cursor, {"schema": "033_dhr_recovery_capture.sql"})
            cursor.execute("SAVEPOINT future_schema")
            cursor.execute("INSERT INTO schema_migrations(version) VALUES ('037_unsupported_fixture.sql')")
            with self.assertRaisesRegex(ValueError, "outside the validated DHR contract"):
                recovery_schema(cursor)
            cursor.execute("ROLLBACK TO SAVEPOINT future_schema")

    def test_partial_bullish_and_bearish_keep_independent_migration_alerts(self):
        for symbol, series in [("QAUP", BULLISH), ("QACLOSED", BEARISH), ("QAOUT", BULLISH)]:
            for index, price in enumerate(series):
                self.block(symbol, index, price, live=False, seal=False)
        self.enable()
        self.assertEqual(self.get_notifications(), [])
        self.repo.create_saved_group("Tracked", ["QAUP", "QACLOSED"])
        self.repo.create_saved_group("Overlap", ["QAUP"])
        self.prefs(True, "TRACKED_GROUPS_ONLY")
        settings = Settings(
            "test", self.url, None, False, {}, 32768, "CRITICAL",
            web_push_vapid_public_key=PUBLIC_KEY, web_push_vapid_private_key=PRIVATE_KEY,
            web_push_vapid_subject="mailto:qa@example.test",
        )
        sender = RecordingSender()
        sender.outcomes = [503, None, None, None, None]
        self.notifications.upsert_subscription(PushSubscriptionPayload.model_validate(SUBSCRIPTION))
        service = NotificationService(settings, self.notifications, sender=sender)
        for symbol, price in [("QAUP", 148), ("QACLOSED", 112), ("QAOUT", 148)]:
            self.block(symbol, 6, price, reconcile_migration=True)
        inbox = {row["symbol"]: row for row in self.get_notifications()}
        self.assertEqual(set(inbox), {"QAUP", "QACLOSED"})
        self.repo.create_saved_group("Added later", ["QAOUT"])
        for symbol, direction in [("QAUP", "BUY"), ("QACLOSED", "SELL")]:
            item = inbox[symbol]
            query = parse_qs(urlsplit(item["destination"]).query)
            checkpoint = query["checkpoint"][0]
            mss_id = query["event"][0].removeprefix("mss:")
            saved = notification_event(self.ledger, symbol, mss_id, checkpoint)
            self.assertEqual(saved["event"]["direction"], direction)
            self.assertEqual(saved["event"]["provenance"]["basis"], "chronological_projection")
            self.assertIsNone(saved["event"]["provenance"]["sealed_proof"])
            self.assertIsNone(notification_event(self.ledger, "QAOUT", mss_id, checkpoint))
            shift = UnifiedMssEvidence(self.ledger).read(symbol)["mss_history"][-1]
            self.assertEqual(shift["mss_id"], mss_id)
            client = TestClient(create_app(Settings(
                "test", self.url, None, False, {}, 32768, "CRITICAL", cel_replay_enabled=True,
            )))
            exact = client.get(f"/api/mss-intelligence/{symbol}/events/{mss_id}", params={"checkpoint": checkpoint})
            self.assertEqual(exact.status_code, 200)
            self.assertEqual(exact.json()["event"], saved["event"])
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("""
                SELECT count(*) FROM web_push_notifications m JOIN web_push_notifications a USING (source_trigger_event_id)
                WHERE m.event_type='MSS' AND a.event_type='MRZ_MIGRATED' AND m.source_event_key <> a.source_event_key
            """)
            self.assertEqual(cursor.fetchone()[0], 2)
            cursor.execute("SELECT count(*) FROM cel_mss")
            self.assertEqual(cursor.fetchone()[0], 0)
        service.dispatch_pending(event_type="MSS")
        self.assertEqual(len(sender.calls), 2)
        restarted = NotificationService(settings, NotificationRepository(self.url), sender=sender)
        restarted.dispatch_pending(event_type="MSS")
        self.assertEqual(len(sender.calls), 3)
        self.assertEqual(json.loads(sender.calls[0]["data"]), json.loads(sender.calls[-1]["data"]))
        restarted.dispatch_pending(event_type="MSS")
        self.assertEqual(len(sender.calls), 3)
        self.assertEqual(len(self.get_notifications()), 2)

    def test_fully_sealed_forward_and_pre_cutover_or_recross_excluded(self):
        self.enable()
        self.prefs(True)
        for index, price in enumerate(BEARISH):
            self.block("QAOLD", index, price)
            self.block("QAFULL", index, price)
        self.block("QAOLD", 6, 112, seal=False)
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("UPDATE unified_mss_notification_cutover SET enabled_at=clock_timestamp()")
        self.seal()
        self.assertEqual(self.get_notifications(), [])
        self.block("QAFULL", 6, 112)
        self.block("QAFULL", 7, 108)
        self.assertIsNone(CanonicalEvidenceLedger(self.url).publish_next())
        alert, = self.get_notifications()
        self.assertEqual(alert["symbol"], "QAFULL")
        head = self.ledger.current_checkpoint()
        self.assertTrue(OpportunityEvidence(self.ledger, head).symbol("QAFULL")["mss_history"])
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])

    def test_forward_invalidation_is_independent_and_restart_safe(self):
        for index, price in enumerate((150,130,145,115,140,120)):
            self.block("QAUP", index, price, live=False, seal=False)
        self.enable()
        self.repo.create_saved_group("Tracked", ["QAUP"])
        self.prefs(True, "TRACKED_GROUPS_ONLY")
        self.notifications.upsert_subscription(PushSubscriptionPayload.model_validate(SUBSCRIPTION))
        self.block("QAUP", 6, 148, reconcile_migration=True)
        prior = UnifiedMssEvidence(self.ledger).read("QAUP")
        original, = prior["intact_mss"]
        self.assertEqual(original["direction"], "BUY")
        self.assertEqual(prior["invalidation_events"], [])
        self.assertEqual(original["invalidation_pivot"]["classification"], "HL")
        self.block("QAUP", 7, 130, reconcile_migration=True)
        self.assertFalse(UnifiedMssEvidence(self.ledger).read("QAUP")["invalidation_events"])
        self.assertFalse(any(row["event_type"] == "MSS_INVALIDATED" for row in self.notifications.inbox()["items"]))
        self.block("QAUP", 8, 100, reconcile_migration=True)
        current = UnifiedMssEvidence(self.ledger).read("QAUP")
        invalidation, = current["invalidation_events"]
        self.assertEqual(invalidation["mss_id"], original["mss_id"])
        items = [row for row in self.notifications.inbox()["items"] if row["event_type"] == "MSS_INVALIDATED"]
        item, = items
        params = parse_qs(urlsplit(item["destination"]).query)
        self.assertEqual(params["event"][0], "mss-invalidation:" + invalidation["event_id"])
        saved = notification_event(self.ledger, "QAUP", invalidation["event_id"], params["checkpoint"][0])
        self.assertEqual(saved["event"]["mss_id"], original["mss_id"])
        self.assertEqual(saved["event"]["invalidation_pivot"], original["invalidation_pivot"])
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("""SELECT count(*) FROM web_push_notifications i JOIN web_push_notifications m
                              USING(source_trigger_event_id) WHERE i.event_type='MSS_INVALIDATED'
                              AND m.event_type='MRZ_MIGRATED' AND i.source_event_key<>m.source_event_key""")
            self.assertEqual(cursor.fetchone()[0], 1)
        sender = RecordingSender()
        sender.outcomes = [503, 503, 503]
        settings = Settings("test", self.url, None, False, {}, 32768, "CRITICAL",
                            web_push_vapid_public_key=PUBLIC_KEY, web_push_vapid_private_key=PRIVATE_KEY,
                            web_push_vapid_subject="mailto:qa@example.test")
        for _ in range(5):
            NotificationService(settings, NotificationRepository(self.url), sender=sender).dispatch_pending(event_type="MSS_INVALIDATED")
        self.assertEqual(len(sender.calls), 3)
        self.assertIsNone(CanonicalEvidenceLedger(self.url).publish_next())
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.assertEqual(len([row for row in self.notifications.inbox()["items"] if row["event_type"] == "MSS_INVALIDATED"]), 1)


    def test_forward_ll_hh_el_eh_invalidation_use_originating_swing(self):
        cases = [("QAUP", BULLISH, 148, 100, "BUY", "LL"),
                 ("QACLOSED", BEARISH, 112, 165, "SELL", "HH"),
                 ("QAEL", (150, 130, 145, 115, 140, 115), 148, 100, "BUY", "EL"),
                 ("QAEH", (110, 130, 115, 145, 120, 145), 112, 165, "SELL", "EH")]
        for symbol, series, *_ in cases:
            for index, price in enumerate(series):
                self.block(symbol, index, price, live=False, seal=False)
        self.enable()
        self.prefs(True)
        self.assertEqual(self.get_notifications(), [])
        for symbol, _, trigger, crossing, direction, kind in cases:
            with self.subTest(symbol=symbol):
                self.block(symbol, 6, trigger, reconcile_migration=True)
                original, = UnifiedMssEvidence(self.ledger).read(symbol)["intact_mss"]
                self.assertEqual(original["direction"], direction)
                self.assertEqual(original["invalidation_pivot"]["classification"], kind)
                self.block(symbol, 7, crossing, reconcile_migration=True)
                evaluation = UnifiedMssEvidence(self.ledger).read(symbol)
                invalidation, = evaluation["invalidation_events"]
                self.assertEqual(invalidation["mss_id"], original["mss_id"])
                self.assertEqual(invalidation["invalidation_pivot"], original["invalidation_pivot"])
                item, = [row for row in self.notifications.inbox()["items"]
                         if row["event_type"] == "MSS_INVALIDATED" and row["symbol"] == symbol]
                params = parse_qs(urlsplit(item["destination"]).query)
                self.assertEqual(params["event"], ["mss-invalidation:" + invalidation["event_id"]])
                saved = notification_event(self.ledger, symbol, invalidation["event_id"], params["checkpoint"][0])
                self.assertEqual(saved["event"]["invalidation_pivot"]["classification"], kind)
                self.assertEqual(saved["event"]["event_id"], invalidation["event_id"])
        self.assertIsNone(self.ledger.publish_next())
        self.assertEqual(self.notifications.reconcile_mss_notifications(), [])
        self.assertEqual(len([row for row in self.notifications.inbox()["items"]
                              if row["event_type"] == "MSS_INVALIDATED"]), len(cases))

    def test_invalidation_cutover_suppresses_pre_release_and_restart_recovery(self):
        for index, price in enumerate((150,130,145,115,140,120)):
            self.block("QAUP", index, price, live=False, seal=False)
        self.enable()
        self.prefs(True)
        self.block("QAUP", 6, 148)
        self.block("QAUP", 7, 100, seal=False)
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("UPDATE mss_invalidation_notification_cutover SET enabled_at=clock_timestamp()")
        self.seal()
        self.assertTrue(UnifiedMssEvidence(self.ledger).read("QAUP")["invalidation_events"])
        self.assertFalse(any(row["event_type"] == "MSS_INVALIDATED" for row in self.notifications.inbox()["items"]))
        self.notifications.reconcile_mss_notifications()
        self.assertIsNone(CanonicalEvidenceLedger(self.url).publish_next())
        self.assertFalse(any(row["event_type"] == "MSS_INVALIDATED" for row in self.notifications.inbox()["items"]))
