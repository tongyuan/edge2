from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import unittest
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.db import apply_migrations, transaction
from app.notifications import NotificationRepository, PushSubscriptionPayload
from app.stdev_evidence import exact_json
from tests.test_stdev_tracker import evidence, settings
from tests.test_stdev_evidence import fixture_rows
from tests.test_notifications import PRIVATE_KEY, PUBLIC_KEY, RecordingSender, SUBSCRIPTION


class StdevNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.getenv("STDEV_NOTIFICATION_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("STDEV notification fixture is not configured")
        if urlsplit(cls.url).path != "/edge_stdev4_test":
            raise RuntimeError("Use the disposable STDEV notification database")
        apply_migrations(cls.url)

    def setUp(self):
        self.run_id = uuid4().hex[:8]
        self.repository = NotificationRepository(self.url)
        self.settings = replace(settings(self.url), web_push_vapid_public_key=PUBLIC_KEY,
                                web_push_vapid_private_key=PRIVATE_KEY, web_push_vapid_subject="mailto:qa@example.test")
        self.app = create_app(self.settings)
        self.client = TestClient(self.app)
        self.sender = RecordingSender()
        self.app.state.notification_service.sender = self.sender
        self.prefs(False)

    def prefs(self, enabled, route="all", timeframe="W", depth=2, scope="ALL_SYMBOLS"):
        result = self.client.put("/api/notifications/preferences", json={
            "alert_scope": scope, "activation_enabled": False, "migration_enabled": False,
            "pressure_enabled": False, "near_miss_enabled": False, "stdev_enabled": enabled,
            "stdev_route": route, "stdev_timeframe": timeframe, "stdev_depth": depth,
        })
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def packet(self, key, daily, weekly, *, route="BTD", at=None, symbol="QAST4B"):
        when = at or datetime.now(timezone.utc)
        price = Decimal("42.85") if route == "BTD" else Decimal("82.45")
        payload = {"schema_version": "4.3", "event_id": f"stdev4-{self.run_id}-{key}", "symbol": symbol,
                   "route": route, "observation_type": "reclaim" if route == "BTD" else "rejection",
                   "observation_price": str(price), "ipda_20w_high": "100", "ipda_20w_low": "10",
                   "observed_at": when.isoformat()}
        if daily is not None or weekly is not None:
            payload["htf_sd"] = evidence(when, price, daily, None if weekly == "invalid" else weekly)
            if weekly == "invalid":
                payload["htf_sd"]["weekly"] = {"timeframe": "W", "sd": 0}
        return payload

    def post(self, payload):
        response = self.client.post("/webhook/tradingview", content=exact_json(payload),
                                    headers={"content-type": "application/json"})
        self.assertIn(response.status_code, (200, 201), response.text)
        return response

    def queued(self, key):
        with transaction(self.url) as db, db.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM web_push_notifications WHERE source_event_key=%s",
                           (f"stdev:stdev4-{self.run_id}-{key}",))
            return cursor.fetchone()[0]

    def test_live_matrix_and_preference_changes(self):
        for key, enabled, route_filter, timeframe, daily, weekly, route, expected in (
            ("off", False, "all", "W", "-3", "-3", "BTD", 0),
            ("btd-only", True, "BTD", "W", "3", "3", "STR", 0),
            ("str-only", True, "STR", "W", "-3", "-3", "BTD", 0),
            ("weekly-miss", True, "all", "W", "-3", "-0.8", "BTD", 0),
            ("weekly", True, "all", "W", "-0.6", "-2.5", "BTD", 1),
            ("both-miss", True, "all", "both", "-1.5", "-3", "BTD", 0),
            ("both", True, "all", "both", "-2", "-3", "BTD", 1),
            ("invalid", True, "all", "W", "-3", "invalid", "BTD", 0),
            ("unavailable", True, "all", "W", "unavailable", "-2", "BTD", 1),
            ("daily", True, "all", "D", "2", "0.6", "STR", 1),
            ("either", True, "all", "any", "0.6", "2", "STR", 1),
        ):
            with self.subTest(key=key):
                self.prefs(enabled, route_filter, timeframe)
                self.post(self.packet(key, daily, weekly, route=route, symbol="QAST4B" if route == "BTD" else "QAST4S"))
                self.assertEqual(self.queued(key), expected)
        prefs = self.prefs(True, timeframe="any", depth=1)
        self.assertEqual(prefs["stdev_depth"], 1)
        self.app.state.notification_service.recover()
        self.assertEqual(self.queued("weekly-miss"), 0)
        self.assertEqual(self.queued("off"), 0)
        self.assertEqual(NotificationRepository(self.url).notification_preferences()["stdev_timeframe"], "any")

    def test_scope_recovery_and_concurrent_duplicates(self):
        self.prefs(True, scope="TRACKED_GROUPS_ONLY")
        symbol = f"QAX{self.run_id.upper()}"
        self.post(self.packet("untracked", "-3", "-3", symbol=symbol))
        self.assertEqual(self.queued("untracked"), 0)
        for name in ("STDEV4 overlap A", "STDEV4 overlap B"):
            response = self.client.post("/api/groups", json={"name": f"{name} {self.run_id}", "members": [symbol]})
            self.assertEqual(response.status_code, 201, response.text)
        packet = self.packet("overlap", "-3", "-3", symbol=symbol)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.post, [packet] * 4))
        self.assertEqual(self.queued("overlap"), 1)
        self.post(self.packet("next", "-3", "-3", symbol=symbol))
        self.assertEqual(self.queued("next"), 1)
        old = self.packet("old", "-3", "-3", at=datetime.now(timezone.utc)-timedelta(days=2), symbol=symbol)
        self.post(old)
        self.assertEqual(self.queued("old"), 0)
        legacy = self.packet("legacy", None, None, symbol=symbol)
        self.post(legacy)
        incoming = self.packet("legacy", "-3", "-3", at=datetime.fromisoformat(legacy["observed_at"]), symbol=symbol)
        self.post(incoming)
        self.app.state.notification_service.recover()
        self.assertEqual(self.queued("legacy"), 0)
        self.assertEqual(self.queued("untracked"), 0)

    def test_mocked_push_retries_keep_original_eligibility_and_exact_link(self):
        sub = {**SUBSCRIPTION, "endpoint": SUBSCRIPTION["endpoint"] + f"-stdev4-{self.run_id}"}
        self.repository.upsert_subscription(PushSubscriptionPayload.model_validate(sub))
        self.prefs(True, timeframe="both")
        self.sender.outcomes = [503, None]
        self.post(self.packet("push", "-2", "-3"))
        self.assertEqual(len(self.sender.calls), 1)
        payload = json.loads(self.sender.calls[0]["data"])
        self.assertEqual(payload["event_id"], f"stdev:stdev4-{self.run_id}-push")
        self.assertEqual(payload["body"], "D −2.00SD · W −3.00SD · Price 42.85")
        self.prefs(True, timeframe="D", depth=4)
        self.app.state.notification_service.recover()
        self.assertEqual(len(self.sender.calls), 2)
        self.assertEqual(json.loads(self.sender.calls[1]["data"]), payload)
        self.app.state.notification_service.recover()
        self.assertEqual(len(self.sender.calls), 2)
        link = urlsplit(payload["destination"])
        symbol = self.client.get("/api/opportunities/QAST4B?" + link.query)
        self.assertEqual(symbol.status_code, 200, symbol.text)
        self.assertIn(payload["event_id"], {row["event_id"] for row in symbol.json()["stdev"]["records"]})
        box = self.client.get("/api/notifications/inbox").json()["items"]
        item = next(item for item in box if item["event_id"] == payload["event_id"])
        self.assertEqual(item["destination"], payload["destination"])
        self.assertTrue(self.repository.mark_read_by_source_event_key(payload["event_id"]))
        self.assertTrue(self.repository.dismiss(item["id"]))
        self.repository.disable_subscription(sub["endpoint"])

    def test_cat_history_and_replay_do_not_create_alerts(self):
        ledger = CanonicalEvidenceLedger(self.url)
        baseline = ledger.start_baseline()
        self.prefs(True, timeframe="any", depth=1)
        for packet in fixture_rows():
            self.post(packet)
            with transaction(self.url) as db, db.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM web_push_notifications WHERE source_event_key=%s",
                               (f"stdev:{packet['event_id']}",))
                self.assertEqual(cursor.fetchone()[0], 0)
        while ledger.publish_next():
            pass
        head = ledger.current_checkpoint()
        self.assertGreater(head.publication_no, baseline.publication_no)
        response = self.client.get("/api/symbols/CAT/evidence-checkpoints")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(head.token, response.json()["checkpoints"])
        for checkpoint, expected in ((baseline, 0), (head, 3)):
            response = self.client.get("/api/opportunities/CAT", params={"checkpoint": checkpoint.token})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(response.json()["stdev"]["records"]), expected)
        self.assertEqual(self.sender.calls, [])
