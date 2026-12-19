from __future__ import annotations

import os
import unittest
from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.cel_capture import CelIntegrityError
from app.config import Settings
from app.db import apply_migrations, transaction
from app.repository import EdgeRepository
from tests.db_support import clean
from tests.test_reconciliation import BASE_TIME, payload


class CelReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.getenv("CEL_REPLAY_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("CEL_REPLAY_TEST_DATABASE_URL is not configured")
        if cls.url == os.getenv("TEST_DATABASE_URL"):
            raise RuntimeError("CEL replay tests require a separate disposable database")
        apply_migrations(cls.url)

    def setUp(self):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            # Disposable fixture reset only; re-enable journal guards before exercising behavior.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute("TRUNCATE cel_epoch, cel_instrument RESTART IDENTITY CASCADE")
            cursor.execute("SET LOCAL session_replication_role = origin")
        clean(self.url)
        self.repository = EdgeRepository(self.url)
        self.ledger = CanonicalEvidenceLedger(self.url)
        self.client = self.make_client()
        self.symbol = "CELREPLAY"

    def make_client(self, *, enabled=True, environment="test"):
        settings = Settings(environment, self.url, None, False, {}, 32768, "ERROR", cel_replay_enabled=enabled)
        client = TestClient(create_app(settings))
        self.addCleanup(client.close)
        return client

    def ingest(self, index, price, *, occurrence=None, tick="0.01"):
        value = payload(index, price, symbol=self.symbol, ipda_high="1000")
        if occurrence:
            value = value.model_copy(update={"observed_at": occurrence})
        return self.repository.ingest(value, Decimal(tick))

    def seal(self):
        current = self.ledger.current_checkpoint()
        while checkpoint := self.ledger.publish_next():
            current = checkpoint
        return current

    def consumers(self, checkpoint):
        paths = (f"/api/opportunities/{self.symbol}", f"/api/symbols/{self.symbol}/structural-intelligence",
                 f"/api/symbols/{self.symbol}/history")
        results = []
        for path in paths:
            response = self.client.get(path, params={"checkpoint": checkpoint.token})
            self.assertEqual(response.status_code, 200, response.text)
            results.append(response.json())
        opportunity, intelligence, history = results
        manifests = [view["canonical_mrz_evidence"] for view in results]
        self.assertEqual(manifests[0], manifests[1])
        self.assertEqual(manifests[0], manifests[2])
        shape = lambda states: [(item["evidence_id"], item["version_id"], item["supporting_evidence"]) for item in states]
        self.assertEqual(shape(manifests[0]), shape(opportunity["mrz_lifecycles"]))
        self.assertEqual(shape(manifests[0]), shape(intelligence["states"]))
        self.assertEqual(shape(manifests[0]), shape(history["states"]))
        self.assertTrue(all(view["evidence_snapshot"]["verified_checkpoint"] == checkpoint.token for view in results))
        instruments = {view["evidence_snapshot"]["instrument_id"] for view in results}
        self.assertEqual(len(instruments), 1)
        if manifests[0]:
            reference = manifests[0][-1]
            response = self.client.get(f"/api/symbols/{self.symbol}/canonical-evidence", params={
                "checkpoint": checkpoint.token, "evidence_id": reference["evidence_id"],
                "version_id": reference["version_id"],
            })
            self.assertEqual(response.status_code, 200, response.text)
            [record] = response.json()["records"]
            self.assertEqual(instruments, {record["instrument_id"]})
        return opportunity, intelligence, history

    def test_sealed_replay_closes_zones_only_after_visible_successor_and_keeps_corrections(self):
        empty = self.ledger.start_baseline()
        self.assertEqual(self.consumers(empty)[0]["mrz_lifecycles"], [])
        for index, price in enumerate(("110", "110.2", "110.4", "110.6"), 1):
            self.ingest(index, price)
        first = self.seal()
        original = self.consumers(first)[0]
        self.assertIsNone(original["mrz_lifecycles"][0]["ended_effective_at"])
        self.assertIsNone(original["as_known_at"])
        for index, price in enumerate(("140", "140.2", "140.4", "140.6"), 5):
            self.ingest(index, price)
        self.assertEqual(self.consumers(first)[0], original)
        migrated = self.seal()
        opportunity, _, history = self.consumers(migrated)
        self.assertEqual(len(opportunity["mrz_lifecycles"]), 2)
        self.assertEqual(history["symbol_context"]["core_mrz_lower"], "140")
        activation, migration = opportunity["mrz_lifecycles"]
        legacy = self.client.get(f"/api/opportunities/{self.symbol}").json()["mrz_lifecycles"][-1]
        native_key = legacy["canonical_event_id"]
        evidence_path = f"/api/symbols/{self.symbol}/canonical-evidence"
        query = {"native_key": native_key, "kind": "MRZ_MIGRATED"}
        by_alias = self.client.get(evidence_path, params={**query, "checkpoint": migrated.token})
        self.assertEqual(by_alias.status_code, 200, by_alias.text)
        resolved, = by_alias.json()["records"]
        self.assertEqual(resolved["evidence_id"], migration["evidence_id"])
        self.assertEqual(resolved["version_id"], migration["version_id"])
        before_alias = self.client.get(evidence_path, params={**query, "checkpoint": first.token})
        self.assertEqual(before_alias.json()["records"], [])
        history_path = f"/api/symbols/{self.symbol}/history"
        scoped_aliases = self.client.get(history_path, params={
            "checkpoint": migrated.token, "native_references": True,
        })
        self.assertEqual(scoped_aliases.status_code, 200, scoped_aliases.text)
        self.assertEqual(scoped_aliases.json()["native_mrz_references"][native_key], resolved["evidence_id"])
        older_aliases = self.client.get(history_path, params={"checkpoint": first.token, "native_references": True})
        self.assertEqual(older_aliases.status_code, 200, older_aliases.text)
        self.assertNotIn(native_key, older_aliases.json()["native_mrz_references"])
        wrong_kind = self.client.get(evidence_path, params={**query, "kind": "MRZ_ACTIVATED", "checkpoint": migrated.token})
        self.assertEqual(wrong_kind.json()["records"], [])
        self.assertEqual(activation["ended_effective_at"], migration["effective_at"])
        self.assertEqual(activation["ended_publication_no"], migration["publication_no"])
        self.assertIsNone(migration["known_at"])
        self.assertIsNone(activation["ended_known_at"])

        self.ingest(99, "110.25", occurrence=BASE_TIME + timedelta(seconds=4.5))
        self.assertEqual(self.consumers(migrated)[0], opportunity)
        corrected = self.seal()
        revised = self.consumers(corrected)[0]["mrz_lifecycles"][1]
        self.assertEqual(revised["evidence_id"], migration["evidence_id"])
        self.assertNotEqual(revised["version_id"], migration["version_id"])
        self.assertEqual(revised["previous_version_id"], migration["version_id"])
        self.assertEqual(revised["capture_origin"], "late")
        path = f"/api/symbols/{self.symbol}/canonical-evidence"
        future = self.client.get(path, params={"checkpoint": migrated.token, "version_id": revised["version_id"]})
        self.assertEqual(future.json()["records"], [])
        record = self.client.get(path, params={"checkpoint": corrected.token, "evidence_id": revised["evidence_id"], "history": True})
        self.assertEqual([item["version_id"] for item in record.json()["records"]], [migration["version_id"], revised["version_id"]])

    def test_baseline_and_wall_clock_reconstruction_have_distinct_verification(self):
        for index in range(1, 5):
            self.ingest(index, "110", tick="0.1" if index == 4 else "0.01")
        baseline = self.ledger.start_baseline()
        opportunity, derived, history = self.consumers(baseline)
        self.assertEqual(derived["evidence_snapshot"]["mode"], "cutover_baseline")
        self.assertEqual(history["evidence_snapshot"]["verification_status"], "partial")
        self.assertFalse(history["evidence_snapshot"]["wall_clock_publication_verified"])
        self.assertEqual(history["evidence_snapshot"]["unavailable_at_checkpoint"][0], "near_miss")
        self.assertIsNone(history["states"][0]["first_known_at"])
        self.assertEqual(history["states"][0]["verification"], "partial")
        legacy_map = self.client.get(f"/api/opportunities/{self.symbol}").json()
        for parameter in ("lower_migration_boundary", "upper_migration_boundary"):
            self.assertEqual(opportunity["mrz_lifecycles"][0][parameter], legacy_map["mrz_lifecycles"][0][parameter])
        path = f"/api/symbols/{self.symbol}/history"
        legacy = self.client.get(path, params={"as_known_at": "2026-11-12T21:42:21.440000Z"}).json()
        self.assertEqual(legacy["evidence_snapshot"]["mode"], "legacy_reconstruction")
        self.assertEqual(legacy["evidence_snapshot"]["verification_status"], "unverified")
        self.assertEqual(self.client.get(path, params={"checkpoint": baseline.token, "as_known_at": BASE_TIME.isoformat()}).status_code, 400)
        self.assertEqual(self.client.get(path, params={"checkpoint": "not-a-token"}).status_code, 400)
        self.assertEqual(self.client.get(path, params={"checkpoint": f"{baseline.epoch_id}:999"}).status_code, 404)
        self.assertEqual(self.make_client(enabled=False).get(path, params={"checkpoint": baseline.token}).status_code, 404)
        self.assertEqual(self.make_client(environment="production").get(path, params={"checkpoint": baseline.token}).status_code, 404)

    def test_forward_fixture_confirms_opposing_pivot_before_later_crossing(self):
        self.ledger.start_baseline()
        snapshots = []
        # Seven price blocks all lie in the existing BTD range. The last move
        # crosses a previously confirmed HL. No MSS detector runs here.
        for block, lower in enumerate((110, 130, 115, 145, 120, 150, 112)):
            for position in range(1, 5):
                self.ingest(block * 4 + position, str(Decimal(lower) + Decimal(position - 1) / 10),
                            tick="0.01" if position < 4 else "0.1")
            snapshots.append(self.seal())
        before, confirmed, after = [self.consumers(snapshots[index])[1] for index in (4, 5, 6)]
        self.assertEqual([len(view["states"]) for view in (before, confirmed, after)], [5, 6, 7])
        self.assertFalse(any(pivot["type"] == "HL" for pivot in before["pivots"]))
        reference = next(pivot for pivot in confirmed["pivots"] if pivot["type"] == "HL")
        developing = before["latest_development"]
        later_reference = next(pivot for pivot in after["pivots"] if pivot["type"] == "HL")
        self.assertEqual(developing["maturity"], "developing")
        self.assertEqual(reference["pivot_logical_ref"], developing["pivot_logical_ref"])
        self.assertEqual(reference["development_id"], later_reference["development_id"])
        self.assertEqual(reference["confirmation_version_id"], confirmed["states"][-1]["version_id"])
        self.assertLess(reference["publication_no"], after["states"][-1]["publication_no"])
        self.assertEqual(reference["supporting_versions"], later_reference["supporting_versions"])
        self.assertGreater(Decimal(confirmed["states"][-1]["midpoint"]), Decimal(reference["midpoint"]))
        self.assertLess(Decimal(after["states"][-1]["midpoint"]), Decimal(reference["midpoint"]))
        self.assertEqual(after["states"][-1]["capture_origin"], "forward")
        self.assertEqual(after["states"][0]["trigger_price_tick"], "0.1")
        self.assertEqual(after["states"][0]["formation_price_tick"], "0.01")
        migration = after["states"][-1]
        trigger = next(ref for ref in migration["supporting_evidence"] if ref["role"] == "trigger")
        original = self.client.get(f"/api/symbols/{self.symbol}/canonical-evidence", params={
            "checkpoint": snapshots[-1].token, "version_id": trigger["support_version_id"],
        }).json()["records"][0]
        self.assertEqual(migration["trigger_price_tick"], original["payload"]["observation_price_tick"])
        self.assertEqual(after["states"][-1]["operation_key"], f"observation:{after['states'][-1]['canonical_evidence_ref']}")
        self.assertIsNone(reference["confirmation_time"])

    def test_explicit_epoch_exclusion_preserves_legacy_and_marks_checkpoint_unavailable(self):
        for index, provider in enumerate(("ONE", "TWO"), 1):
            row = payload(index, "110", symbol=self.symbol).model_copy(
                update={"event_id": f"{provider}:{self.symbol}|4.3|{index}"}
            )
            self.repository.ingest(row, Decimal("0.01"))
        with self.assertRaisesRegex(CelIntegrityError, "Ambiguous canonical instrument origin"):
            self.ledger.start_baseline()
        reason = "Unresolved provider identity"
        checkpoint = self.ledger.start_baseline(excluded_symbols={self.symbol: reason})
        self.assertEqual(self.consumers(checkpoint)[0]["evidence_snapshot"]["coverage_exclusion"], reason)
        self.assertEqual(self.consumers(checkpoint)[0]["evidence_snapshot"]["verification_status"], "unavailable")
        self.ingest(3, "110")
        self.assertEqual(self.ledger.current_checkpoint(), checkpoint)
        self.assertIsNone(self.ledger.publish_next())
        self.assertEqual(self.ledger.reconcile()["excluded_symbols"], {self.symbol: reason})
        self.assertEqual(len(self.client.get(f"/api/opportunities/{self.symbol}").json()["observations"]), 3)
        self.assertEqual(self.consumers(checkpoint)[0]["observations"], [])
        with self.assertRaisesRegex(CelIntegrityError, "cannot change"):
            self.ledger.start_baseline(excluded_symbols={self.symbol: "Different declaration"})
