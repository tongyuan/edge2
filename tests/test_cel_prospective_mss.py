from __future__ import annotations

from decimal import Decimal
import unittest

from app.cel import CanonicalEvidenceLedger
from app.cel_pivots import PivotConsumptionWitness, PivotJournal
from app.cel_replay import CanonicalReplay
from app.unified_mss import UnifiedMssEvidence
from tests import test_cel_pivots as lineage


class CelProspectiveMssChecks(unittest.TestCase):
    """Exercise the publisher's explicit integrity proof without enabling an MSS detector."""

    @classmethod
    def setUpClass(cls):
        lineage.CelPivotLineageTests.setUpClass()

    def setUp(self):
        self.fixture = lineage.CelPivotLineageTests()
        self.fixture.setUp()
        self.ledger = self.fixture.ledger
        self.symbol = self.fixture.symbol

    def publish_crossing(self, reference, event_index):
        witness = self.witness(reference, event_index)
        crossed = self.ledger.publish_next(pivot_witness=witness)
        self.assertEqual(self.ledger.publish_next(pivot_witness=witness), crossed)
        current = next(row for row in self.fixture.journal(crossed) if row["pivot_id"] == reference["pivot_id"])
        self.assertEqual(current["consumption"]["trigger_migration_version_id"], witness.trigger_migration_version_id)
        return crossed, current["consumption"]

    def witness(self, reference, event_index):
        return PivotConsumptionWitness(reference["pivot_id"], reference["version_id"],
                                       self.fixture.pending_migration(event_index))

    def test_verified_bullish_crossing_uses_a_previously_sealed_lower_high(self):
        for index, price in enumerate((150, 130, 145, 115, 140, 110)):
            prior = self.fixture.block(index, price)
        reference, = self.fixture.journal(prior)
        self.assertEqual((reference["pivot_type"], reference["midpoint"], reference["eligibility"]),
                         ("LH", Decimal("142.65"), "armed"))
        self.assertIsNone(reference["consumption"])
        self.fixture.ingest(25, 148)
        crossed, receipt = self.publish_crossing(reference, 25)
        before = CanonicalReplay(self.ledger, self.symbol, prior).intelligence()
        after = CanonicalReplay(self.ledger, self.symbol, crossed).intelligence()
        self.assertEqual((before["states"][-1]["midpoint"], after["states"][-1]["midpoint"]), ("112.65", "144"))
        self.assertEqual((reference["publication_no"], receipt["publication_no"]), (22, 26))
        self.assertEqual(self.fixture.journal(prior), [reference])

    def test_ambiguous_reference_cannot_claim_a_new_crossing_but_fresh_reference_can(self):
        _, original = self.fixture.confirm()
        old, = self.fixture.journal(original)
        self.fixture.ingest(90, 120, second=16.5)
        corrected = self.fixture.seal()
        held = next(row for row in self.fixture.journal(corrected) if row["eligibility"] == "ambiguous")
        self.fixture.ingest(25, 112)
        with self.assertRaisesRegex(ValueError, "not eligible"):
            self.ledger.publish_next(pivot_witness=self.witness(held, 25))
        self.assertEqual(self.ledger.current_checkpoint(), corrected)
        for index, price in enumerate(("112.1", "112.2", "112.3"), 26):
            self.fixture.ingest(index, price)
        no_crossing = self.fixture.seal()
        self.assertTrue(all(row["consumption"] is None for row in self.fixture.journal(no_crossing)))

        for index, price in enumerate((160, 125, 170), 7):
            confirmed = self.fixture.block(index, price)
        fixture_rows = self.fixture.journal(confirmed)
        successor, = [row for row in fixture_rows if row["eligibility"] == "armed" and not row["superseded_by"]]
        self.assertEqual((successor["pivot_type"], successor["midpoint"]), ("HL", Decimal("122.5")))
        self.assertGreater(successor["publication_no"], corrected.publication_no)
        updated = next(row for row in fixture_rows if row["pivot_id"] == held["pivot_id"])
        self.assertEqual(updated["superseded_by"], successor["pivot_id"])
        self.assertNotEqual(successor["pivot_id"], old["pivot_id"])
        self.assertNotEqual(successor["pivot_id"], held["pivot_id"])
        self.fixture.ingest(41, 110)
        crossed, receipt = self.publish_crossing(successor, 41)
        before = CanonicalReplay(self.ledger, self.symbol, confirmed).intelligence()
        after = CanonicalReplay(self.ledger, self.symbol, crossed).intelligence()
        self.assertEqual((before["states"][-1]["midpoint"], after["states"][-1]["midpoint"]), ("170.15", "111.15"))
        self.assertGreater(receipt["publication_no"], successor["publication_no"])
        restored_view = PivotJournal.read(CanonicalEvidenceLedger(self.fixture.url), crossed, self.symbol)
        self.assertEqual(restored_view["pivots"], self.fixture.journal(crossed))

    def test_replaced_low_anchor_can_also_remove_verification_of_the_lower_high(self):
        for index, price in enumerate((110, 150, 115, 140, 120, 145)):
            prior = self.fixture.block(index, price)
        old = {row["pivot_type"]: row for row in self.fixture.journal(prior)}
        self.assertEqual({key: row["eligibility"] for key, row in old.items()}, {"HL": "armed", "LH": "armed"})
        self.assertEqual(old["LH"]["confirmation_version_id"], old["HL"]["anchor_version_id"])
        self.fixture.ingest(90, 120, second=16.5)
        corrected = self.fixture.seal()
        references = self.fixture.journal(corrected)
        lower_high, = [row for row in references if row["pivot_type"] == "LH"]
        current_low, = [row for row in references if row["eligibility"] == "ambiguous"]
        self.assertEqual(lower_high["anchor_id"], old["LH"]["anchor_id"])
        self.assertEqual(lower_high["eligibility"], "material")
        self.assertEqual(lower_high["confirmation_version_id"], current_low["anchor_version_id"])
        self.assertEqual(current_low["midpoint"], old["HL"]["midpoint"])
        self.assertTrue(all(row["eligibility"] != "armed" for row in references))

    def test_affected_formation_proof_requires_reconciliation_after_anchor_replacement(self):
        prior, pivot, witness = self.fixture.crossing()
        forming_seal = self.ledger.publish_next(pivot_witness=witness)
        original, = self.fixture.journal(forming_seal)
        forming = original["consumption"]
        before = CanonicalReplay(self.ledger, self.symbol, forming_seal).intelligence()
        self.assertEqual((pivot["pivot_type"], before["states"][-1]["midpoint"]), ("HL", "116.15"))

        self.fixture.ingest(90, "110.15", second=4.5)
        equivalent = self.fixture.seal()
        current, = self.fixture.journal(equivalent)
        self.assertEqual(current["eligibility"], "armed")
        self.assertEqual(current["consumption"], forming)
        self.assertEqual(self.ledger.publish_next(pivot_witness=witness), forming_seal)
        self.fixture.ingest(91, 120, second=16.5)
        corrected = self.fixture.seal()
        old, = [row for row in self.fixture.journal(corrected) if row["pivot_id"] == pivot["pivot_id"]]
        self.assertEqual(old["eligibility"], "removed")
        self.assertEqual(old["consumption"], forming)
        self.assertEqual(self.fixture.journal(forming_seal), [original])
        self.assertEqual(self.fixture.journal(prior), [pivot])
        current_crossing, = self.ledger.read(corrected, evidence_id=forming["trigger_migration_id"])
        self.assertNotEqual(current_crossing["version_id"], forming["trigger_migration_version_id"])
        self.assertTrue(any(row["eligibility"] == "ambiguous" for row in self.fixture.journal(corrected)))
        unified = UnifiedMssEvidence(self.ledger)
        before_correction = unified.read_checkpoint(self.symbol, forming_seal)
        after_correction = unified.read_checkpoint(self.symbol, corrected)
        self.assertEqual(before_correction["mss_history"][0]["direction"], "SELL")
        self.assertEqual(before_correction["mss_history"][0]["validity"], "INTACT")
        self.assertEqual(before_correction["mss_history"][0]["invalidation_pivot"]["classification"], "HH")
        self.assertEqual(after_correction["intact_counts"], {"BUY": 0, "SELL": 0})
        self.assertEqual(after_correction["coverage"]["status"], "reconciliation_required")
        self.assertEqual(after_correction["invalidation_events"], [])
        self.assertEqual(unified.read_checkpoint(self.symbol, forming_seal), before_correction)

        for index, price in enumerate(("112.1", "112.2", "112.3"), 26):
            self.fixture.ingest(index, price)
        self.fixture.block(7, 140)
        confirmed = self.fixture.block(8, 105)
        fresh, = [row for row in self.fixture.journal(confirmed) if row["eligibility"] == "armed"]
        self.assertEqual((fresh["pivot_type"], fresh["midpoint"]), ("LH", Decimal("142.65")))
        self.fixture.ingest(37, 155)
        with self.assertRaisesRegex(ValueError, "already been consumed"):
            self.ledger.publish_next(pivot_witness=self.witness(old, 37))
        self.assertEqual(self.ledger.current_checkpoint(), confirmed)
        crossed, fresh_receipt = self.publish_crossing(fresh, 37)
        current = CanonicalReplay(self.ledger, self.symbol, crossed).intelligence()
        self.assertEqual(current["states"][-1]["midpoint"], "152.5")
        self.assertNotEqual(fresh_receipt["pivot_id"], forming["pivot_id"])
        affected = next(row for row in self.fixture.journal(crossed) if row["pivot_id"] == pivot["pivot_id"])
        self.assertEqual((affected["eligibility"], affected["consumption"]), ("removed", forming))
