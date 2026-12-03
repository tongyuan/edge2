from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import psycopg2

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.cel_opportunities import OpportunityEvidence, OpportunityPublisher
from app.cel_replay import CanonicalReplay
from app.config import Settings
from app.db import apply_migrations, transaction
from app.stdev_evidence import StdevEvidenceRepository
from tests import test_cel_pivots as lineage
from tests.test_reconciliation import BASE_TIME, payload


BULLISH = (150, 130, 145, 115, 140, 110)
BEARISH = (110, 130, 115, 145, 120, 150)


class CelOpportunityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.getenv("CEL_MSS_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("CEL_MSS_TEST_DATABASE_URL is not configured")
        if cls.url in {os.getenv(name) for name in (
            "TEST_DATABASE_URL", "CEL_TEST_DATABASE_URL", "CEL_REPLAY_TEST_DATABASE_URL", "CEL_PIVOT_TEST_DATABASE_URL",
        )}:
            raise RuntimeError("MSS tests require a dedicated disposable database")
        apply_migrations(cls.url)

    def setUp(self):
        self.fixture = lineage.CelPivotLineageTests()
        self.fixture.url = self.url
        self.fixture.setUp()
        self.ledger = self.fixture.ledger
        self.symbol = self.fixture.symbol
        self.assertEqual(self.ledger.enable_mss_opportunities(), self.fixture.baseline)

    def ingest(self, index, price, *, symbol=None, second=None, route="BTD",
               low="100", high="1000"):
        row = payload(index, str(price), symbol=symbol or self.symbol, route=route, ipda_low=low, ipda_high=high)
        if second is not None:
            row = row.model_copy(update={"observed_at": BASE_TIME + timedelta(seconds=second)})
        return self.fixture.repository.ingest(row, Decimal("0.01"))

    def blocks(self, prices, *, start=0, symbol=None):
        for index, price in enumerate(prices, start):
            head = self.fixture.block(index, price, symbol)
        return head

    def reader(self, checkpoint=None):
        return OpportunityEvidence(self.ledger, checkpoint or self.ledger.current_checkpoint())

    def view(self, checkpoint=None, symbol=None):
        return self.reader(checkpoint).symbol(symbol or self.symbol)

    def form(self, direction, *, symbol=None):
        prior = self.blocks(BULLISH if direction == "BUY" else BEARISH, symbol=symbol)
        head = self.blocks((148 if direction == "BUY" else 112,), start=6, symbol=symbol)
        view = self.view(head, symbol)
        self.assertEqual(view["current_opportunity"]["direction"], direction)
        self.assertEqual(len(view["mss_history"]), 1)
        self.assertEqual(self.view(prior, symbol)["mss_history"], [])
        return head, view["current_opportunity"]

    def test_automatic_bullish_and_bearish_mss_and_checkpoint_api(self):
        checkpoint, buy = self.form("BUY")
        sell_cp, sell = self.form("SELL", symbol="OTHER")
        self.assertEqual(buy["formation"]["broken_reference"]["midpoint"], "142.65")
        self.assertEqual(sell["formation"]["broken_reference"]["midpoint"], "117.5")
        self.assertFalse(buy["formation"]["notification_enabled"])
        self.assertTrue(self.ingest(25, 148).duplicate)
        self.assertIsNone(self.ledger.publish_next())
        settings = Settings("test", self.url, None, False, {}, 32768, "ERROR", cel_replay_enabled=True)
        with TestClient(create_app(settings)) as client:
            route = f"/api/symbols/{self.symbol}/opportunity-evidence"
            response = client.get(route, params={"checkpoint": checkpoint.token})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["current_opportunity"], buy)
            source = client.get(f"/api/symbols/{self.symbol}/canonical-evidence",
                                params=buy["formation"]["trigger_evidence"])
            self.assertEqual(source.status_code, 200, source.text)
            self.assertEqual(source.json()["records"][0]["kind"], "MRZ_MIGRATED")
            self.assertEqual(client.get("/api/group-opportunities").json()["checkpoint"], sell_cp.token)
        self.assertEqual(self.view(sell_cp)["current_opportunity"]["opportunity_id"], buy["opportunity_id"])

    def test_ordinary_failed_break_invalidates_each_direction(self):
        for label, direction, levels in (("BUYTEST", "BUY", (105,)), ("SELLTEST", "SELL", (160,))):
            with self.subTest(direction=direction):
                prior, active = self.form(direction, symbol=label)
                cp = self.blocks(levels, start=7, symbol=label)
                view = self.view(cp, label)
                self.assertIsNone(view["current_opportunity"])
                self.assertEqual(view["coverage"]["status"], "verified_inactive")
                closed, = view["opportunity_history"]
                self.assertEqual(closed["status"], "invalidated")
                self.assertEqual(closed["formation"], active["formation"])
                self.assertEqual(len(view["mss_history"]), 1)
                self.assertIsNotNone(self.view(prior, label)["current_opportunity"])
        self.blocks((112,), start=8, symbol="SELLTEST")
        self.assertEqual(len(self.view(symbol="SELLTEST")["mss_history"]), 1)
        self.assertIsNone(self.view(symbol="SELLTEST")["current_opportunity"])

    def test_observation_stdev_publication_preserves_confirmed_mss_and_opportunity(self):
        checkpoint, current = self.form("BUY")
        before = self.view(checkpoint)
        observation = payload(25, "148", symbol=self.symbol, ipda_high="1000")
        evidence = StdevEvidenceRepository(self.url)
        result = evidence.record(observation, {
            "version": "1.0",
            "reference_policy": "LAST_CONFIRMED",
            "daily": {"timeframe": "D", "reference_close_ms": int(BASE_TIME.timestamp() * 1000),
                      "eqm": 145, "sd": 2, "z": Decimal("1.5"), "zone": "+1SD_TO_+2SD"},
        }, observation.observed_at + timedelta(minutes=1))
        self.assertEqual(result["D"]["status"], "VALID")
        self.assertEqual(evidence.read(observation.event_id, checkpoint=checkpoint)["receipts"], [])
        enriched = self.fixture.seal()
        self.assertEqual(evidence.read(observation.event_id, checkpoint=enriched)["effective"]["D"]["status"], "VALID")
        self.assertEqual(self.view(enriched)["current_opportunity"], current)
        self.assertEqual(self.view(enriched)["mss_history"], before["mss_history"])

    def test_correction_holds_original_then_independent_opposite_forms(self):
        original, old = self.form("SELL")
        self.assertTrue(self.ingest(90, 120, second=16.5).accepted)
        corrected = self.fixture.seal()
        held = self.view(corrected)
        self.assertEqual(held["coverage"]["status"], "reconciliation")
        self.assertIsNone(held["current_opportunity"])
        self.assertEqual(held["mss_history"], self.view(original)["mss_history"])
        self.blocks((140, 105, 155), start=7)
        after = self.view()
        self.assertEqual(after["current_opportunity"]["direction"], "BUY")
        current, historical = after["opportunity_history"]
        self.assertEqual(historical["status"], "superseded_unresolved")
        self.assertEqual(historical["superseded_by"], current["opportunity_id"])
        self.assertEqual(historical["formation"], old["formation"])
        self.assertIsNone(historical["closure"])
        self.assertEqual(historical["reconciliation"]["checkpoint"], corrected.token)
        self.assertEqual(self.view(corrected), held)
        self.ingest(91, "110.15", second=4.5)
        self.fixture.seal()
        later = self.view()
        self.assertEqual(later["current_opportunity"]["opportunity_id"], current["opportunity_id"])
        self.assertEqual(later["opportunity_history"][1]["status"], "superseded_unresolved")

    def test_fresh_same_direction_starts_new_lifecycle_after_reconciliation(self):
        _, old = self.form("SELL")
        self.ingest(90, 120, second=16.5)
        self.fixture.seal()
        self.blocks((160, 125, 170, 110), start=7)
        new, previous = self.view()["opportunity_history"]
        self.assertEqual(new["direction"], "SELL")
        self.assertNotEqual(new["opportunity_id"], old["opportunity_id"])
        self.assertIsNone(new["latest_refresh"])
        self.assertEqual(previous["status"], "superseded_unresolved")
        self.assertEqual(previous["superseded_by"], new["opportunity_id"])

    def test_failed_publish_rolls_back_then_concurrent_restart_publishes_once(self):
        prior = self.blocks(BEARISH)
        self.ingest(25, 112)
        with patch.object(OpportunityPublisher, "_append", side_effect=RuntimeError("fixture interruption")):
            with self.assertRaisesRegex(RuntimeError, "fixture interruption"):
                self.ledger.publish_next()
        with patch.object(OpportunityPublisher, "_append"):
            with self.assertRaisesRegex(psycopg2.Error, "requires MSS and opportunity evidence"):
                self.ledger.publish_next()
        self.assertEqual(self.ledger.current_checkpoint(), prior)
        with transaction(self.url) as conn, conn.cursor() as cursor:
            for table in ("cel_pivot_consumption", "cel_mss", "cel_opportunity_state"):
                cursor.execute(f"SELECT count(*) FROM {table}")
                self.assertEqual(cursor.fetchone()[0], 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: CanonicalEvidenceLedger(self.url).publish_next(), range(2)))
        self.assertEqual(sum(receipt is not None for receipt in outcomes), 1)
        self.assertEqual(len(self.view()["mss_history"]), 1)
        self.assertIsNone(self.ledger.publish_next())

    def test_groups_share_deduplicated_current_evidence_and_partial_coverage(self):
        self.form("BUY", symbol="BUYTEST")
        self.form("SELL", symbol="SELLTEST")
        self.form("SELL", symbol="HOLD")
        self.ingest(90, 120, second=16.5, symbol="HOLD")
        self.ingest(1, 110, symbol="WARM")
        self.fixture.seal()
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.executemany("INSERT INTO saved_symbol_groups (name, member_symbols) VALUES (%s, %s)",
                               [("Mixed", ["BUYTEST", "SELLTEST", "HOLD", "WARM", "MISSING"]),
                                ("Overlap", ["BUYTEST", "HOLD"])])
        groups = self.reader().groups()
        self.assertEqual((groups["buy_groups"], groups["sell_groups"]), (2, 1))
        self.assertEqual((groups["buy_unique_symbols"], groups["sell_unique_symbols"]), (1, 1))
        mixed, overlap = groups["groups"]
        self.assertEqual(mixed["member_count"], 5)
        self.assertEqual(mixed["coverage"], dict(verified_active=2, verified_inactive=0, warming_up=1,
                                                unavailable=1, reconciliation=1))
        self.assertFalse(mixed["breadth"]["BUY"]["coverage_complete"])
        self.assertEqual(overlap["qualifying_members"]["BUY"], mixed["qualifying_members"]["BUY"])
        settings = Settings("test", self.url, None, False, {}, 32768, "ERROR", cel_replay_enabled=True)
        with TestClient(create_app(settings)) as client:
            token = groups["checkpoint"]
            for window in ("24H", "5D", "20D"):
                response = client.get("/api/group-opportunities", params={"checkpoint": token, "window": window})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), groups)

    def test_radar_reads_sealed_tracker_and_deduplicated_contributors_independently(self):
        historical, original = self.form("SELL", symbol="HISTORY")
        self.blocks((160,), start=7, symbol="HISTORY")
        self.form("BUY", symbol="ACTIVE")
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.executemany("INSERT INTO saved_symbol_groups (name, member_symbols) VALUES (%s, %s)",
                               [("Radar One", ["HISTORY", "ACTIVE"]), ("Radar Two", ["ACTIVE"])])
        head = self.ledger.current_checkpoint()
        reader = self.reader(head)
        as_of = BASE_TIME + timedelta(days=6)
        short = reader.groups(radar_window="5D", radar_as_of=as_of)
        long = reader.groups(radar_window="20D", radar_as_of=as_of)
        self.assertEqual(short["tracker"]["count"], 0)
        self.assertEqual(long["tracker"]["count"], 2)
        self.assertEqual(short["unique_symbols"], long["unique_symbols"])
        [active] = short["unique_symbols"]["BUY"]
        self.assertEqual(len(active["groups"]), 2)
        self.assertEqual(short["groups"][0]["breadth"]["BUY"]["percentage"], 50)
        tracker = next(row for row in long["tracker"]["records"] if row["symbol"] == "HISTORY")
        self.assertEqual(tracker["mss_id"], original["formation"]["mss_id"])
        self.assertEqual(tracker["trigger_evidence"]["checkpoint"].split(":")[0], historical.epoch_id)
        self.assertEqual((tracker["pivot_type"], tracker["pivot_midpoint"], tracker["migration_midpoint"]),
                         ("HL", "117.5", "116.15"))
        self.assertFalse(long["unique_symbols"]["SELL"])

    def test_structure_breadth_reads_pinned_support_and_withholds_ambiguous_replacement(self):
        original, _ = self.form("SELL")
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.executemany("INSERT INTO saved_symbol_groups (name, member_symbols) VALUES (%s, %s)",
                               [("Breadth One", [self.symbol, "UNOBSERVED"]), ("Breadth Two", [self.symbol])])
        settings = Settings("test", self.url, None, False, {}, 32768, "ERROR", cel_replay_enabled=True)
        with TestClient(create_app(settings)) as client:
            params = {"checkpoint": original.token, "as_of": (BASE_TIME + timedelta(hours=1)).isoformat()}
            uri = "/api/group-structure-breadth"
            before = client.get(uri, params=params)
            self.assertEqual(before.status_code, 200, before.text)
            window = before.json()["windows"]["24H"]
            [member] = window["summary"]["contributors"]["HH"]
            self.assertEqual(window["summary"]["member_count"], 2)
            self.assertEqual(window["summary"]["counts"]["unavailable"], 1)
            self.assertEqual({group["percentages"]["HH"] for group in window["groups"].values()}, {50, 100})
            event = window["members"][member]["latest"]
            self.assertEqual(event["provenance"], "verified_prospective")
            self.assertEqual(window["members"][member]["outcome"], "HH")
            self.assertEqual(self.view(original)["current_opportunity"]["direction"], "SELL")
            exact = client.get(f"/api/symbols/{self.symbol}/canonical-evidence", params=event["confirmation"])
            self.assertEqual(exact.json()["records"][0]["version_id"], event["confirmation"]["version_id"])
            self.ingest(90, "110.15", second=4.5)
            restored = self.fixture.seal()
            after = client.get(uri, params={**params, "checkpoint": restored.token}).json()["windows"]["24H"]
            self.assertEqual(after["members"][member]["outcome"], "HH")
            self.ingest(91, 120, second=16.5)
            correction = self.fixture.seal()
            changed = client.get(uri, params={**params, "checkpoint": correction.token}).json()["windows"]["24H"]
            self.assertEqual(changed["members"][member]["reason"], "ambiguous_replacement")
            self.assertEqual(changed["summary"]["contributors"]["HH"], [])
            self.assertEqual(client.get(uri, params=params).json(), before.json())

    def test_same_direction_refresh_preserves_formation_and_replaces_only_reference(self):
        _, initial = self.form("BUY")
        final = self.blocks((200, 165, 185, 167, 205), start=7)
        view = self.view(final)
        latest = view["current_opportunity"]
        self.assertEqual(len(view["mss_history"]), 2)
        self.assertEqual(latest["opportunity_id"], initial["opportunity_id"])
        self.assertEqual(latest["formation"], initial["formation"])
        self.assertEqual(latest["active_reference"]["midpoint"], "185.15")
        self.assertEqual(latest["latest_refresh"], view["mss_history"][0])
        self.assertEqual([row["action"] for row in latest["transitions"]], ["formed", "refreshed"])

    def test_opposing_crossing_precedes_failed_break_and_replaces_verified_lifecycle(self):
        self.blocks((110, 150, 115, 140, 120, 138, 112))
        original = self.view()["current_opportunity"]
        self.assertEqual(original["direction"], "SELL")
        self.blocks((155,), start=7)
        result = self.view()
        new, closed = result["opportunity_history"]
        self.assertEqual(new["direction"], "BUY")
        self.assertEqual(closed["status"], "replaced")
        self.assertEqual(closed["superseded_by"], new["opportunity_id"])
        self.assertEqual(closed["closure"]["checkpoint"], new["formation"]["checkpoint"])
        self.assertEqual(closed["closure"]["reason"], "opposing_mss")
        self.assertEqual(new["formation"]["broken_reference"]["midpoint"], "139.15")

    def test_ambiguous_buy_can_be_superseded_by_fresh_bearish_evidence(self):
        prior, original = self.form("BUY")
        self.ingest(90, 140, second=16.5)
        correction = self.fixture.seal()
        self.assertIsNone(self.view(correction)["current_opportunity"])
        self.blocks((120, 155, 100), start=7)
        replacement, before = self.view()["opportunity_history"]
        self.assertEqual(replacement["direction"], "SELL")
        self.assertEqual(before["status"], "superseded_unresolved")
        self.assertEqual(before["formation"], original["formation"])
        self.assertEqual(self.view(prior)["current_opportunity"], original)

    def test_equality_and_developing_pivots_do_not_trigger(self):
        self.blocks(BULLISH)
        self.ingest(25, "145.3")
        equality = self.fixture.seal()
        self.assertEqual(CanonicalReplay(self.ledger, self.symbol, equality).history()["states"][-1]["midpoint"], "142.65")
        self.assertEqual(self.view(equality)["mss_history"], [])
        developing = self.blocks(BEARISH[:5], symbol="DEVELOP")
        result = CanonicalReplay(self.ledger, "DEVELOP", developing).intelligence()["latest_development"]
        self.assertEqual((result["type"], result["maturity"]), ("HL", "developing"))
        lower = self.blocks((102,), start=5, symbol="DEVELOP")
        self.assertLess(Decimal(CanonicalReplay(self.ledger, "DEVELOP", lower).history()["states"][-1]["midpoint"]),
                        Decimal("117.5"))
        self.assertEqual(self.view(lower, "DEVELOP")["mss_history"], [])

    def test_location_only_observation_and_elapsed_time_preserve_active_opportunity(self):
        before, active = self.form("BUY")
        self.ingest(29, 1000, second=21 * 86400, low="500", high="1100")
        later = self.fixture.seal()
        result = self.view(later)
        self.assertLess(len(self.view(before)["mss_history"]), 2)
        self.assertEqual(result["current_opportunity"]["opportunity_id"], active["opportunity_id"])
        self.assertGreater(result["current_opportunity"]["age_seconds"], 20 * 86400)
        self.assertNotEqual(result["current_ipda_location"], active["formation"]["formation_ipda_location"])
        self.assertEqual(len(CanonicalReplay(self.ledger, self.symbol, later).rows),
                         len(CanonicalReplay(self.ledger, self.symbol, before).rows))

    def test_shared_confirmation_blocks_both_old_references(self):
        self.blocks((110, 150, 115, 140, 120, 145))
        initial = self.view()
        self.assertEqual(initial["current_opportunity"]["direction"], "BUY")
        self.ingest(90, 120, second=16.5)
        fixed = self.fixture.seal()
        statuses = {(row["pivot_type"], row["eligibility"]) for row in self.fixture.journal(fixed)}
        self.assertTrue({("LH", "material"), ("HL", "ambiguous")} <= statuses)
        self.blocks((112,), start=6)
        result = self.view()
        self.assertEqual(result["coverage"]["status"], "reconciliation")
        self.assertEqual(result["mss_history"], initial["mss_history"])

    def test_same_anchor_correction_and_detector_restamp_keep_original_opportunity(self):
        formation, original = self.form("SELL")
        self.ingest(90, "110.15", second=4.5)
        self.fixture.seal()
        with (
            patch("app.structural_intelligence.DETECTOR_VERSION", "SI-INTEGRATION-FIXTURE"),
            patch("app.cel_capture.PRODUCER_VERSION", "cel-integration-fixture-restamp"),
        ):
            self.ingest(91, "112.15")
            self.fixture.seal()
        view = self.view()
        self.assertEqual(view["current_opportunity"]["opportunity_id"], original["opportunity_id"])
        self.assertEqual(view["mss_history"], self.view(formation)["mss_history"])
        self.assertEqual(len(view["opportunity_history"]), 1)

    def test_concurrent_correction_and_crossing_are_resolved_at_seal_order(self):
        self.blocks(BEARISH)
        with ThreadPoolExecutor(max_workers=2) as pool:
            correction = pool.submit(self.ingest, 90, 120, second=16.5)
            crossing = pool.submit(self.ingest, 25, 112)
            self.assertTrue(correction.result().accepted)
            self.assertTrue(crossing.result().accepted)
        head = self.fixture.seal()
        with transaction(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """SELECT c.operation_key FROM cel_publication p JOIN cel_capture c USING (capture_id)
                   WHERE c.operation_key = ANY(%s) ORDER BY p.publication_no""",
                ([f"observation:{self.symbol}-event-{index}" for index in (25, 90)],),
            )
            crossing_first = cursor.fetchone()[0].endswith("25")
        result = self.view(head)
        self.assertEqual(len(result["mss_history"]), int(crossing_first))
        self.assertIsNone(result["current_opportunity"])
        self.assertEqual(result["coverage"]["status"], "reconciliation")

    def test_worker_exit_during_lifecycle_transaction_recovers_from_source_capture(self):
        head = self.blocks(BEARISH)
        self.ingest(25, 112)
        child = subprocess.run(
            [sys.executable, "-c", """
import os
from unittest.mock import patch
from app.cel import CanonicalEvidenceLedger
from app.cel_opportunities import OpportunityPublisher
with patch.object(OpportunityPublisher, '_append', side_effect=lambda *a, **k: os._exit(41)):
    CanonicalEvidenceLedger(os.environ['CEL_MSS_TEST_DATABASE_URL']).publish_next()
"""],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(child.returncode, 41, child.stderr)
        self.assertEqual(self.ledger.current_checkpoint(), head)
        restarted = CanonicalEvidenceLedger(self.url)
        after = restarted.publish_next()
        self.assertEqual(self.view(after)["current_opportunity"]["direction"], "SELL")
        self.assertIsNone(restarted.publish_next())

    def test_each_ipda_context_is_accepted_for_both_directions(self):
        contexts = (
            ("deep_premium", "STR", -720, 180),
            ("shallow_premium", "STR", -470, 430),
            ("at_eqm", "BTD", 100, 1000),
            ("shallow_discount", "BTD", -200, 700),
            ("deep_discount", "BTD", 100, 1000),
            (None, "BTD", 100, 1000),
        )
        for direction, prices, trigger in (("BUY", BULLISH, 148), ("SELL", BEARISH, 112)):
            for index, (expected, route, low, high) in enumerate(contexts):
                with self.subTest(direction=direction, location=expected):
                    if expected == "at_eqm" and direction == "SELL":
                        route, low, high = "STR", -470, 430
                    symbol = f"{direction}{index}"
                    for block, price in enumerate(prices):
                        for offset in range(4):
                            self.ingest(block * 4 + offset + 1, Decimal(price) + Decimal(offset) / 10,
                                        symbol=symbol, route=route, low=str(low), high=str(high))
                        self.fixture.seal()
                    if expected == "at_eqm":
                        low, high = trigger - 450, trigger + 450
                    self.ingest(25, trigger, symbol=symbol, route=route, low=str(low), high=str(high))
                    if expected is None:
                        # The webhook requires valid IPDA bounds. Exercise an
                        # unavailable contextual reader with real CEL inputs.
                        with patch("app.cel_opportunities.location", return_value=None):
                            checkpoint = self.fixture.seal()
                    else:
                        checkpoint = self.fixture.seal()
                    active = self.view(checkpoint, symbol)["current_opportunity"]
                    self.assertEqual(active["direction"], direction)
                    self.assertEqual(active["formation"]["formation_ipda_location"], expected)
