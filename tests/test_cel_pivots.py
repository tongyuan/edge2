from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import os
import unittest
from unittest.mock import patch

import psycopg2

from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_capture import CelIntegrityError
from app.cel_pivots import PivotConsumptionWitness, PivotJournal
from app.cel_replay import CanonicalReplay
from app.db import apply_migrations, transaction
from app.repository import EdgeRepository
from tests.db_support import clean
from tests.test_reconciliation import BASE_TIME, payload


class CelPivotLineageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.getenv("CEL_PIVOT_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("CEL_PIVOT_TEST_DATABASE_URL is not configured")
        if cls.url in {os.getenv(key) for key in (
            "TEST_DATABASE_URL", "CEL_TEST_DATABASE_URL", "CEL_REPLAY_TEST_DATABASE_URL",
        )}:
            raise RuntimeError("Pivot tests require a separate disposable database")
        apply_migrations(cls.url)

    def setUp(self):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            # Disposable fixture reset only; production journal guards stay enabled.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute("TRUNCATE cel_epoch, cel_instrument RESTART IDENTITY CASCADE")
        clean(self.url)
        self.ledger = CanonicalEvidenceLedger(self.url)
        self.repository = EdgeRepository(self.url)
        self.baseline = self.ledger.start_baseline()
        self.assertEqual(self.ledger.enable_pivot_journal(), self.baseline)
        self.symbol = "PIVOTGATE"

    def ingest(self, index, price, *, second=None, symbol=None):
        item = payload(index, str(price), symbol=symbol or self.symbol, ipda_high="1000")
        if second is not None:
            item = item.model_copy(update={"observed_at": BASE_TIME + timedelta(seconds=second)})
        return self.repository.ingest(item, Decimal("0.01"))

    def seal(self):
        head = self.ledger.current_checkpoint()
        while checkpoint := self.ledger.publish_next():
            head = checkpoint
        return head

    def block(self, block, price, symbol=None):
        for slot in range(1, 5):
            self.ingest(block * 4 + slot, Decimal(price) + Decimal(slot - 1) / 10, symbol=symbol)
        return self.seal()

    def confirm(self):
        checkpoints = [self.block(index, price) for index, price in enumerate((110, 130, 115, 145, 120, 150))]
        return checkpoints[-2], checkpoints[-1]

    def journal(self, checkpoint, symbol=None, *, history=False):
        return PivotJournal.read(self.ledger, checkpoint, symbol or self.symbol, history=history)["pivots"]

    def pending_migration(self, index, symbol=None):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT v.version_id FROM cel_version v
                   JOIN cel_revision r USING (epoch_id, instrument_id, revision_no)
                   JOIN cel_evidence e USING (evidence_id)
                   JOIN cel_capture c ON c.capture_id = r.capture_id
                   WHERE e.kind = 'MRZ_MIGRATED' AND v.effect = 'assert' AND c.operation_key = %s""",
                (f"observation:{symbol or self.symbol}-event-{index}",),
            )
            return cursor.fetchone()[0]

    def notification_count(self):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM web_push_notifications")
            return cursor.fetchone()[0]

    def crossing(self):
        _, confirmed = self.confirm()
        pivot, = self.journal(confirmed)
        self.ingest(25, "112")
        witness = PivotConsumptionWitness(pivot["pivot_id"], pivot["version_id"], self.pending_migration(25))
        return confirmed, pivot, witness

    def test_consumption_is_atomic_idempotent_and_precedes_late_replacement(self):
        before, confirmed = self.confirm()
        self.assertEqual(self.journal(before), [])
        pivot, = self.journal(confirmed)
        self.assertEqual(pivot["eligibility"], "armed")
        self.assertEqual(pivot["midpoint"], Decimal("117.5"))
        self.assertEqual(pivot["publication_no"], 22)
        self.assertIsNone(pivot["consumption"])
        original_view = CanonicalReplay(self.ledger, self.symbol, confirmed).intelligence()
        self.ingest(25, "112")
        witness = PivotConsumptionWitness(pivot["pivot_id"], pivot["version_id"], self.pending_migration(25))
        notification_count = self.notification_count()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.ledger.publish_next(pivot_witness=witness), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertGreater(results[0].publication_no, pivot["publication_no"])
        self.assertIsNone(self.journal(confirmed)[0]["consumption"])
        consumed, = self.journal(results[0])
        self.assertEqual(consumed["consumption"]["trigger_migration_version_id"], witness.trigger_migration_version_id)
        self.assertEqual(consumed["consumption"]["pivot_version_id"], pivot["version_id"])
        self.assertEqual(self.notification_count(), notification_count)

        for index, price in enumerate(("112.1", "112.2", "112.3"), 26):
            self.ingest(index, price)
        original = self.seal()
        crossing = self.ledger.mrz_states(original, self.symbol)[-1]
        self.assertTrue(self.ingest(90, "120", second=16.5).accepted)
        notification_count = self.notification_count()
        corrected = self.seal()
        self.assertEqual(self.notification_count(), notification_count)
        old, replacement = sorted(self.journal(corrected), key=lambda row: row["eligibility"] != "removed")
        self.assertEqual(old["pivot_id"], pivot["pivot_id"])
        self.assertEqual(old["eligibility"], "removed")
        self.assertEqual(old["consumption"], consumed["consumption"])
        self.assertEqual(replacement["eligibility"], "ambiguous")
        self.assertEqual(replacement["reason"], "no_authoritative_replacement_lineage")
        self.assertEqual(replacement["lifecycle_id"], old["lifecycle_id"])
        self.assertEqual(replacement["midpoint"], old["midpoint"])
        self.assertNotEqual(replacement["anchor_id"], old["anchor_id"])
        self.assertNotEqual(replacement["pivot_id"], old["pivot_id"])
        self.assertEqual(self.ledger.mrz_states(corrected, self.symbol)[-1]["evidence_id"], crossing["evidence_id"])
        self.assertEqual(CanonicalReplay(self.ledger, self.symbol, confirmed).intelligence(), original_view)
        old_anchor, = self.ledger.read(corrected, evidence_id=old["anchor_id"])
        new_anchor, = self.ledger.read(corrected, evidence_id=replacement["anchor_id"])
        self.assertEqual((old_anchor["effect"], new_anchor["capture_origin"]), ("retract", "late"))
        self.assertIsNone(new_anchor["parent_version_id"])
        self.assertTrue(self.ingest(90, "120", second=16.5).duplicate)
        self.assertEqual(self.seal(), corrected)
        self.assertEqual(self.ledger.publish_next(pivot_witness=witness), results[0])
        with self.assertRaisesRegex(ValueError, "already been consumed"):
            self.ledger.publish_next(pivot_witness=PivotConsumptionWitness(
                replacement["pivot_id"], replacement["version_id"], witness.trigger_migration_version_id,
            ))

    def test_equivalent_correction_and_version_upgrade_keep_consumption(self):
        confirmed, pivot, witness = self.crossing()
        triggering = self.ledger.publish_next(pivot_witness=witness)
        self.assertTrue(self.ingest(90, "110.15", second=4.5).accepted)
        corrected = self.seal()
        version, = self.journal(corrected)
        self.assertEqual(version["pivot_id"], pivot["pivot_id"])
        self.assertNotEqual(version["version_id"], pivot["version_id"])
        self.assertEqual(version["previous_version_id"], pivot["version_id"])
        self.assertEqual(version["reason"], "same_logical_anchor_and_confirmation_lineage")
        self.assertEqual(version["consumption"]["publication_no"], triggering.publication_no)
        with patch("app.structural_intelligence.DETECTOR_VERSION", "SI-PIVOT-GATE-UPGRADE"):
            self.ingest(91, "112.1")
            # An existing MRZ transition is revised by an approved CEL producer restamp.
            with patch("app.cel_capture.PRODUCER_VERSION", "edge-pivot-fixture-upgrade"):
                self.ingest(92, "112.2")
                upgraded = self.seal()
        restarted = CanonicalEvidenceLedger(self.url)
        after, = PivotJournal.read(restarted, upgraded, self.symbol)["pivots"]
        self.assertEqual(after["pivot_id"], pivot["pivot_id"])
        self.assertEqual(after["detector_version"], "SI-PIVOT-GATE-UPGRADE")
        self.assertEqual(after["consumption"], version["consumption"])
        self.assertEqual(restarted.publish_next(pivot_witness=witness), triggering)
        self.assertEqual(self.journal(confirmed), [pivot])

    def test_invalid_witness_rolls_back_the_seal(self):
        _, pivot, witness = self.crossing()
        before = self.ledger.current_checkpoint()
        wrong = PivotConsumptionWitness(pivot["pivot_id"], pivot["anchor_version_id"], witness.trigger_migration_version_id)
        with self.assertRaisesRegex(ValueError, "not eligible"):
            self.ledger.publish_next(pivot_witness=wrong)
        self.assertEqual(self.ledger.current_checkpoint(), before)
        self.assertIsNone(self.journal(before)[0]["consumption"])
        self.assertIsNotNone(self.ledger.publish_next(pivot_witness=witness))

    def assert_material_correction(self, late_price, expected_midpoint, expected_type):
        confirmed, pivot, witness = self.crossing()
        crossing = self.ledger.publish_next(pivot_witness=witness)
        for index, price in enumerate(("112.1", "112.2", "112.3"), 26):
            self.ingest(index, price)
        self.seal()
        self.assertTrue(self.ingest(90, late_price, second=4.5).accepted)
        corrected = self.seal()
        changed = next(row for row in self.journal(corrected) if row["pivot_id"] == pivot["pivot_id"])
        self.assertEqual(changed["eligibility"], "material")
        self.assertEqual(changed["anchor_id"], pivot["anchor_id"])
        self.assertEqual(changed["previous_version_id"], pivot["version_id"])
        self.assertEqual(changed["midpoint"], Decimal(expected_midpoint))
        self.assertEqual(changed["pivot_type"], expected_type)
        self.assertEqual(changed["consumption"]["publication_no"], crossing.publication_no)
        self.assertEqual(self.journal(confirmed), [pivot])

    def test_changed_midpoint_with_the_same_anchor_is_material(self):
        self.assert_material_correction("113", "116.5", "HL")

    def test_reclassification_with_the_same_anchor_is_material(self):
        self.assert_material_correction("125", "117.5", "LOW")

    def test_a_recross_cannot_be_used_after_the_first_crossing_was_sealed(self):
        _, pivot, _ = self.crossing()
        for index, price in enumerate(("112.1", "112.2", "112.3"), 26):
            self.ingest(index, price)
        self.block(7, 160)
        self.ingest(33, "112")
        witness = PivotConsumptionWitness(pivot["pivot_id"], pivot["version_id"], self.pending_migration(33))
        with self.assertRaisesRegex(ValueError, "already crossed"):
            self.ledger.publish_next(pivot_witness=witness)

    def test_new_prospective_reference_supersedes_consumed_reference(self):
        _, old, witness = self.crossing()
        self.ledger.publish_next(pivot_witness=witness)
        for index, price in enumerate(("112.1", "112.2", "112.3"), 26):
            self.ingest(index, price)
        for index, price in enumerate((160, 125, 170), 7):
            head = self.block(index, price)
        references = self.journal(head)
        prior = next(row for row in references if row["pivot_id"] == old["pivot_id"])
        successor = next(row for row in references if row["pivot_id"] == prior["superseded_by"])
        self.assertEqual(successor["pivot_type"], old["pivot_type"])
        self.assertEqual(successor["reason"], "prospective_confirmation")
        self.assertIsNotNone(prior["consumption"])
        self.assertIsNone(successor["consumption"])
        self.assertEqual(successor["lifecycle_id"], old["lifecycle_id"])

    def test_concurrent_correction_leaves_other_instrument_eligible(self):
        _, confirmed = self.confirm()
        for index, price in enumerate((110, 130, 115, 145, 120, 150)):
            other = self.block(index, price, "PIVOTOTHER")
        pivot, = self.journal(other, "PIVOTOTHER")
        with ThreadPoolExecutor(max_workers=2) as pool:
            correction = pool.submit(self.ingest, 90, "120", second=16.5)
            crossing = pool.submit(self.ingest, 25, "112", symbol="PIVOTOTHER")
            self.assertTrue(correction.result().accepted)
            self.assertTrue(crossing.result().accepted)
        witness = PivotConsumptionWitness(
            pivot["pivot_id"], pivot["version_id"], self.pending_migration(25, "PIVOTOTHER"),
        )
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT operation_key FROM cel_capture c LEFT JOIN cel_publication p USING (capture_id)
                   WHERE p.capture_id IS NULL ORDER BY c.source_xid, c.capture_id""",
            )
            correction_is_first = cursor.fetchone()[0] == f"observation:{self.symbol}-event-90"
        if correction_is_first:
            self.ledger.publish_next()
        self.assertIsNotNone(self.ledger.publish_next(pivot_witness=witness))
        corrected = self.seal()
        self.assertIn("ambiguous", {row["eligibility"] for row in self.journal(corrected)})
        self.assertIsNone(self.journal(confirmed)[0]["consumption"])
        self.assertIsNotNone(self.journal(corrected, "PIVOTOTHER")[0]["consumption"])

    def test_concurrent_same_instrument_correction_and_migration_follow_seal_order(self):
        _, confirmed = self.confirm()
        old, = self.journal(confirmed)
        with ThreadPoolExecutor(max_workers=2) as pool:
            correction = pool.submit(self.ingest, 90, "120", second=16.5)
            crossing = pool.submit(self.ingest, 25, "112")
            self.assertTrue(correction.result().accepted)
            self.assertTrue(crossing.result().accepted)
        witness = PivotConsumptionWitness(old["pivot_id"], old["version_id"], self.pending_migration(25))
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT operation_key FROM cel_capture c JOIN cel_revision r USING (capture_id)
                   LEFT JOIN cel_publication p USING (capture_id)
                   WHERE p.capture_id IS NULL ORDER BY r.revision_no""",
            )
            correction_is_first = cursor.fetchone()[0] == f"observation:{self.symbol}-event-90"
        if correction_is_first:
            self.ledger.publish_next()
            with self.assertRaisesRegex(ValueError, "not eligible"):
                self.ledger.publish_next(pivot_witness=witness)
        else:
            self.assertIsNotNone(self.ledger.publish_next(pivot_witness=witness))
        latest = {row["eligibility"]: row for row in self.journal(self.seal())}
        self.assertIsNone(latest["ambiguous"]["consumption"])
        self.assertEqual(latest["removed"]["consumption"] is None, correction_is_first)

    def test_reconstruction_and_cross_lifecycle_guard_leave_no_retroactive_use(self):
        committed, pivot, witness = self.crossing()
        crossing = self.ledger.publish_next(pivot_witness=witness)
        with self.assertRaisesRegex(CelIntegrityError, "cross-lifecycle"):
            self.ingest(92, "110.02", second=0.5)
        self.assertIsNone(self.ledger.publish_next())
        self.assertEqual(self.ledger.current_checkpoint(), crossing)
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM observations WHERE event_id = %s", (f"{self.symbol}-event-92",))
            self.assertEqual(cursor.fetchone()[0], 0)
            with self.assertRaisesRegex(psycopg2.Error, "active CEL sealing transaction"):
                cursor.execute(
                    """INSERT INTO cel_pivot_version SELECT gen_random_uuid(), pivot_id,
                              epoch_id, %s, version_id, anchor_version_id, confirmation_version_id,
                              pivot_type, midpoint, input_refs, detector_version, eligibility, reason, superseded_by
                       FROM cel_pivot_version WHERE version_id = %s""",
                    (crossing.publication_no, pivot["version_id"]),
                )
        self.assertTrue(self.ledger.close_epoch(crossing.epoch_id))
        self.assertEqual(self.ledger.publish_next(pivot_witness=witness), crossing)
        new = self.ledger.start_baseline()
        self.assertEqual(self.ledger.enable_pivot_journal(), new)
        self.assertEqual(self.journal(new), [])
        self.assertIsNotNone(self.journal(crossing)[0]["consumption"])
        self.assertIsNone(self.journal(committed)[0]["consumption"])


if __name__ == "__main__":
    unittest.main()
