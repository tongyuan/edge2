from datetime import timedelta
from unittest import TestCase

from app.migration_regime import reconstruct_regime
from app.structural_intelligence import classify_structural_history
from app.unified_mss import project_instrument, replay_mss_lifecycle
from tests.test_unified_mss import fixture_event, migration_rows


class MigrationRegimeTests(TestCase):
    descending = [150, 130, 145, 115, 140, 110, 138]

    def project(self, prices):
        return project_instrument("FIX", "fixture", migration_rows(prices), include_regime=True)

    def test_initial_pairs_lone_pivots_and_developing_opposition(self):
        self.assertEqual(self.project(self.descending[:5])["migration_regime"]["code"], "undetermined")
        for prices, expected, developed in [
            (self.descending + [112], "descending", "HL"),
            ([300 - p for p in self.descending + [112]], "ascending", "LH"),
        ]:
            with self.subTest(expected=expected):
                rows = migration_rows(prices)
                self.assertEqual(classify_structural_history(rows)["latest_development"]["type"], developed)
                self.assertEqual(self.project(prices)["migration_regime"]["code"], expected)
                self.assertEqual(self.project([*prices, 120 if expected == "descending" else 180])
                                 ["migration_regime"]["code"], expected)

    def test_first_crossing_and_post_trigger_maturity_in_both_directions(self):
        prices = self.descending + [148, 142, 155, 144]
        for series, transitional, mature, first, second in (
            (prices, "transitional_improving", "ascending", "HL", "HH"),
            ([300 - price for price in prices], "transitional_deteriorating", "descending", "LH", "LL"),
        ):
            with self.subTest(mature=mature):
                during = self.project(series[:-1])["migration_regime"]
                self.assertEqual(during["code"], transitional)
                self.assertEqual([p["type"] for p in during["transition"]["maturity_evidence"]], [first])
                accepted = self.project(series)
                regime = accepted["migration_regime"]
                self.assertEqual(regime["code"], mature)
                self.assertEqual([p["type"] for p in regime["establishment"]], [first, second])
                later = migration_rows(series + [100 if mature == "ascending" else 200])
                existing_mss = accepted["mss_history"]
                validity = replay_mss_lifecycle(later, existing_mss)['invalidation_events']
                self.assertEqual(reconstruct_regime(later, existing_mss, validity)["code"], mature)
                plain = project_instrument("FIX", "fixture", migration_rows(series))
                self.assertEqual({k:v for k,v in accepted.items() if k != "migration_regime"}, plain)

    def test_initial_regime_and_opposing_mss_share_the_confirmation_boundary(self):
        for prices, previous, transitional, broken, completing in (
            ([110, 100, 120, 105, 125, 100, 95], "ascending", "transitional_deteriorating", "HL", "HH"),
            ([130, 140, 120, 135, 115, 140, 145], "descending", "transitional_improving", "LH", "LL"),
        ):
            with self.subTest(previous=previous):
                earlier = self.project(prices[:5])
                self.assertEqual(earlier["migration_regime"]["code"], "undetermined")
                self.assertEqual(earlier["mss_history"], [])

                at_boundary = self.project(prices[:6])
                mss, = at_boundary["mss_history"]
                regime = at_boundary["migration_regime"]
                establishment, = regime["history"]
                transition = regime["transition"]
                self.assertEqual(regime["code"], transitional)
                self.assertEqual(establishment["code"], previous)
                self.assertEqual(establishment["commencement"]["sequence"], 6)
                self.assertEqual(transition["commencement"], establishment["commencement"])
                self.assertEqual(transition["triggering_mss"]["mss_id"], mss["mss_id"])
                self.assertEqual([pivot["type"] for pivot in establishment["pivots"]], [broken, completing])
                self.assertEqual([pivot["confirmation_event_key"] for pivot in establishment["pivots"]],
                                 ["FIX:state:5", "FIX:state:6"])
                self.assertEqual(mss["broken_pivot"]["sequence"], 4)
                self.assertEqual(mss["confirmation"]["sequence"], 5)
                self.assertEqual(transition["maturity_evidence"], [])
                self.assertEqual(self.project(prices)["migration_regime"]["code"], transitional)
                spaced = migration_rows(prices)
                spaced[-1]["occurred_at"] += timedelta(days=730)
                after_inactivity = project_instrument("FIX", "fixture", spaced, include_regime=True)
                self.assertEqual(after_inactivity["migration_regime"], self.project(prices)["migration_regime"])

    def test_independent_support_eligibility_and_failure(self):
        rows = migration_rows(self.descending + [148, 149, 142, 139])
        events = [fixture_event(rows[7], 140, "BUY", 8), fixture_event(rows[8], 147, "BUY", 9)]
        lifecycles = replay_mss_lifecycle(rows[:10], events)['invalidation_events']
        ongoing = reconstruct_regime(rows[:10], events, lifecycles)
        self.assertEqual(ongoing["code"], "transitional_improving")
        self.assertIsNone(ongoing["transition"]["supporting_mss"][0]["invalidation"])
        self.assertEqual(ongoing["transition"]["supporting_mss"][1]["invalidation"]["sequence"], 10)
        lifecycles = replay_mss_lifecycle(rows, events)['invalidation_events']
        failed = reconstruct_regime(rows, events, lifecycles)
        self.assertEqual(failed["code"], "descending")
        self.assertEqual(failed["history"][-1]["outcome"], "support_invalidated")
        self.assertEqual(failed["commencement"]["sequence"], 6)

    def test_opposing_mss_restores_prior_regime_before_maturity(self):
        rows = migration_rows(self.descending + [148, 145])
        events = [fixture_event(rows[7], 140, "BUY", 8), fixture_event(rows[8], 146, "SELL", 9)]
        lifecycles = replay_mss_lifecycle(rows, events)['invalidation_events']
        result = reconstruct_regime(rows, events, lifecycles)
        self.assertEqual(result["code"], "descending")
        self.assertEqual(result["history"][-1]["opposing_mss"]["mss_id"], "mss-9")
        self.assertEqual(result["history"][-1]["outcome"], "opposing_mss")

    def test_same_migration_failure_precedes_maturity_in_both_directions(self):
        improving = self.descending + [148, 142, 155]
        for prefix, mature_price, failure_price, original, mature, next_transition, second in (
            (improving, 144, 139, "descending", "ascending", "transitional_deteriorating", "HH"),
            ([300 - price for price in improving], 156, 161, "ascending", "descending", "transitional_improving", "LL"),
        ):
            with self.subTest(original=original):
                failed_rows = migration_rows(prefix + [failure_price])
                pivot = classify_structural_history(failed_rows, checkpoint_ordered=True)["pivots"][-1]
                self.assertEqual((pivot["type"], pivot["confirmation_event_key"]), (second, "FIX:state:11"))
                failed = self.project(prefix + [failure_price])
                regime = failed["migration_regime"]
                closing = regime["history"][-1]
                self.assertEqual(regime["code"], original)
                self.assertIsNone(regime["transition"])
                self.assertEqual(closing["outcome"], "support_invalidated")
                self.assertEqual(closing["supporting_mss"][0]["invalidation"]["sequence"], 11)
                self.assertEqual(closing["opposing_mss"]["mss_id"], failed["mss_history"][-1]["mss_id"])

                later_price = 130 if original == "descending" else 170
                matured = self.project(prefix + [mature_price, later_price])["migration_regime"]
                self.assertEqual(matured["history"][-1]["outcome"], "matured")
                self.assertEqual(matured["code"], next_transition)
                self.assertEqual(matured["transition"]["previous_established_regime"], mature)
                self.assertEqual(matured["transition"]["commencement"]["sequence"], 12)

    def test_restoring_structure_without_new_mss_leaves_opportunity_closed(self):
        improving = self.descending + [148, 135]
        for prices, original in (
            (improving, "descending"),
            ([300 - price for price in improving], "ascending"),
        ):
            with self.subTest(original=original):
                result = self.project(prices)
                self.assertEqual(len(result["mss_history"]), 1)
                self.assertEqual(result["migration_regime"]["code"], original)
                self.assertEqual(sum(result["intact_counts"].values()), 0)
                self.assertTrue(result["invalidation_events"])

    def test_retained_canonical_history_can_establish_once_its_pair_confirms(self):
        retained = migration_rows(self.descending)
        for row in retained:
            row["occurred_at"] += timedelta(days=3650)
        insufficient = project_instrument("FIX", "fixture", retained[:5], include_regime=True)["migration_regime"]
        self.assertEqual(insufficient["coverage"]["reason"], "no_coherent_confirmed_pivot_pair")
        sufficient = project_instrument("FIX", "fixture", retained, include_regime=True)["migration_regime"]
        self.assertEqual(sufficient["code"], "descending")
        self.assertEqual(sufficient["commencement"]["sequence"], 6)

        missing_ancestry = project_instrument("FIX", "fixture", retained[1:], include_regime=True)["migration_regime"]
        self.assertEqual(missing_ancestry["code"], "undetermined")
        self.assertIn("missing_or_ambiguous_native_sequence", missing_ancestry["coverage"]["limitations"])

    def test_reconstruction_uses_exact_canonical_order_and_withholds_conflicts(self):
        rows = migration_rows(self.descending + [148])
        before = project_instrument("FIX", "fixture", rows, include_regime=True)
        self.assertEqual(project_instrument("FIX", "fixture", rows, include_regime=True), before)
        corrected = [*rows[:-1], {**rows[-1], "material_conflict": True}]
        after = project_instrument("FIX", "fixture", corrected, include_regime=True)
        self.assertEqual(after["migration_regime"]["code"], "undetermined")
        self.assertIn("native_and_sealed_evidence_disagree", after["migration_regime"]["coverage"]["limitations"])
