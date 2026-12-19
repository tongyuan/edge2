from datetime import timedelta
from unittest import TestCase

from app.unified_mss import replay_mss_lifecycle, hold_material_lifecycle, project_instrument
from tests.test_unified_mss import fixture_event, migration_rows


class IndependentMssLifecycleTests(TestCase):
    def test_opposing_breaks_and_individual_invalidations(self):
        rows = migration_rows([100, 140, 130, 120, 125, 145, 145, 90, 150])
        buy = fixture_event(rows[1], 110, "BUY", 1)
        sell = fixture_event(rows[3], 135, "SELL", 2)
        bullish_two = fixture_event(rows[5], 130, "BUY", 3)
        both = replay_mss_lifecycle(rows[:4], [buy, sell])
        self.assertEqual(both["intact_counts"], {"BUY": 1, "SELL": 1})
        result = replay_mss_lifecycle(rows[:6], [buy, sell, bullish_two])
        self.assertEqual(result["intact_counts"], {"BUY": 2, "SELL": 0})
        invalidation, = result["invalidation_events"]
        self.assertEqual(invalidation["mss_id"], sell["mss_id"])
        self.assertEqual(invalidation["trigger"]["sequence"], 6)
        self.assertEqual(invalidation["lifecycle_duration_seconds"], 2 * 86400)
        final = replay_mss_lifecycle(rows, [buy, sell, bullish_two])
        self.assertEqual(final["intact_counts"], {"BUY": 0, "SELL": 0})
        self.assertEqual(len(final["invalidation_events"]), 3)
        self.assertEqual(final["invalidation_events"][0], invalidation)
        self.assertTrue(all(e["validity"] == "INVALIDATED" for e in final["mss_history"]))
        self.assertEqual([e["trigger"]["sequence"] for e in final["invalidation_events"][1:]], [8, 8])
        self.assertEqual(final, replay_mss_lifecycle(rows, [buy, sell, bullish_two]))

    def test_equality_no_expiry_no_ordinary_observation_and_unresolved(self):
        rows = migration_rows([100, 140, 125, 110, 110, 109, 160])
        event = fixture_event(rows[1], 110, "BUY", 1)
        equality = replay_mss_lifecycle(rows[:5], [event], as_of=rows[-1]["occurred_at"] + timedelta(days=1000))
        self.assertEqual(equality["intact_counts"], {"BUY": 1, "SELL": 0})
        ordinary = {**rows[5], "event_type": "OBSERVATION"}
        self.assertEqual(replay_mss_lifecycle([*rows[:5], ordinary], [event])["intact_counts"]["BUY"], 1)
        held = replay_mss_lifecycle(rows[:5], [event], reasons=("pending_canonical_publication",))
        self.assertEqual(held["mss_history"][0]["validity"], "UNRESOLVED")
        self.assertEqual(held["invalidation_events"], [])
        self.assertEqual(held["intact_counts"], {"BUY": 0, "SELL": 0})
        first = replay_mss_lifecycle(rows[:6], [event])["invalidation_events"][0]
        self.assertEqual(replay_mss_lifecycle(rows, [event])["invalidation_events"], [first])

    def test_multiple_bearish_references_and_same_migration_new_break(self):
        rows = migration_rows([150, 115, 118, 110, 140])
        a = fixture_event(rows[1], 130, "SELL", 1)
        b = fixture_event(rows[3], 125, "SELL", 2)
        c = fixture_event(rows[4], 135, "BUY", 3)
        self.assertEqual(replay_mss_lifecycle(rows[:4], [a, b])["intact_counts"]["SELL"], 2)
        result = replay_mss_lifecycle(rows, [a,b,c])
        self.assertEqual(result["intact_counts"], {"BUY": 1, "SELL": 0})
        self.assertEqual(len(result["invalidation_events"]), 2)
        self.assertTrue(all(event["trigger"]["sequence"] == 5 for event in result["invalidation_events"]))

    def test_material_correction_preserves_original_invalidation_and_holds_uncertain_new_events(self):
        rows = migration_rows([100, 140, 130, 115, 90, 150])
        buy = fixture_event(rows[1], 110, "BUY", 1)
        sell = fixture_event(rows[3], 135, "SELL", 2)
        prior = replay_mss_lifecycle(rows[:5], [buy, sell])
        original, = prior["invalidation_events"]
        corrected = [*rows[:4], {**rows[4], "new_core_mrz_midpoint": 120}, rows[5]]
        held = hold_material_lifecycle(replay_mss_lifecycle(corrected, [buy, sell]), prior)
        self.assertEqual(held["invalidation_events"], [original])
        self.assertEqual(held["intact_counts"], {"BUY": 0, "SELL": 0})
        self.assertEqual({event["mss_id"]: event["validity"] for event in held["mss_history"]},
                         {buy["mss_id"]: "INVALIDATED", sell["mss_id"]: "UNRESOLVED"})

    def test_all_six_originating_anchor_types_equality_and_first_strict_crossing(self):
        for high, high_type, low_type in ((115, "LH", "HL"), (125, "HH", "LL"), (120, "EH", "EL")):
            bearish = [110, 100, 120, 105, high, 100, 108, high, high + 1, 110]
            for direction, series, kind, anchor_price in (
                ("SELL", bearish, high_type, str(high)),
                ("BUY", [250 - value for value in bearish], low_type, str(250 - high)),
            ):
                with self.subTest(direction=direction, kind=kind):
                    rows = migration_rows(series)
                    qualified, = project_instrument("FIX", "instrument", rows[:6])["mss_history"]
                    self.assertEqual(qualified["direction"], direction)
                    self.assertEqual(qualified["broken_pivot"]["classification"], "HL" if direction == "SELL" else "LH")
                    anchor = qualified["invalidation_pivot"]
                    self.assertEqual((anchor["classification"], anchor["sequence"], anchor["midpoint"]), (kind, 5, anchor_price))
                    self.assertEqual(anchor["confirmation"]["sequence"], 6)
                    equal = replay_mss_lifecycle(rows[:8], [qualified])
                    self.assertEqual(equal["intact_counts"][direction], 1)
                    self.assertFalse(equal["invalidation_events"])
                    crossed = replay_mss_lifecycle(rows, [qualified])
                    invalidation, = crossed["invalidation_events"]
                    self.assertEqual(invalidation["trigger"]["sequence"], 9)
                    self.assertEqual(invalidation["invalidation_pivot"], anchor)
                    self.assertEqual(crossed["intact_counts"][direction], 0)
                    self.assertEqual(crossed["mss_history"][0]["validity"], "INVALIDATED")
                    self.assertEqual(
                        replay_mss_lifecycle(rows[:9], [qualified])["invalidation_events"],
                        crossed["invalidation_events"],
                    )

    def test_ineligible_latest_swing_missing_turn_and_unverified_reference(self):
        # #7 is a blocked equal high. The eligible HH #5 must not be substituted.
        # A plateau at #5/#6 also lacks a confirmed turning swing.
        cases = [
            ([110, 100, 120, 105, 125, 105, 125, 100], 8, {"blocked_anchors": {"FIX:observation:7"}}),
            ([110, 100, 120, 105, 125, 125, 100], 7, {}),
            ([110, 100, 120, 105, 125, 100], 6, {"blocked_anchors": {"FIX:observation:5"}}),
        ]
        for prices, trigger, options in cases:
            with self.subTest(prices=prices, options=options):
                rows = migration_rows(prices + [108, 130, 90])
                original = next(event for event in project_instrument("FIX", "instrument", rows[:trigger], **options)["mss_history"]
                                if event["trigger"]["sequence"] == trigger)
                self.assertIsNone(original["invalidation_pivot"])
                self.assertEqual(original["validity"], "UNRESOLVED")
                final = next(event for event in project_instrument("FIX", "instrument", rows, **options)["mss_history"]
                             if event["mss_id"] == original["mss_id"])
                self.assertIsNone(final["invalidation_pivot"])
                self.assertEqual(final["validity"], "UNRESOLVED")
                self.assertIsNone(final["invalidation"])

    def test_equal_swing_never_qualifies_as_the_broken_reference(self):
        # The newest confirmed high is EH rather than LH, and the path has
        # not broken any confirmed LH. Mirror for EL and bearish qualification.
        prices = [110, 100, 120, 105, 120, 110, 125]
        for series in (prices, [250 - price for price in prices]):
            with self.subTest(series=series):
                result = project_instrument("FIX", "instrument", migration_rows(series))
                self.assertEqual(result["mss_history"], [])

    def test_spxusdt_equal_low_confirmed_then_invalidated_at_13(self):
        # Exact canonical migration midpoints from the frozen snapshot,
        # omitting route-only records that share the preceding geometry.
        prices = ["0.5346", "0.60265", "0.5341", "0.4884", "0.46495",
                  "0.4884", "0.46495", "0.48875", "0.46195"]
        sequences = [1, 2, 3, 4, 5, 7, 9, 11, 13]
        rows = migration_rows(prices, symbol="SPXUSDT")
        from decimal import Decimal
        for position, (row, sequence) in enumerate(zip(rows, sequences), 1):
            row["sequence"] = sequence
            row["canonical_position"] = position
            row["instrument_tick"] = Decimal("0.0001")
        original, = project_instrument("SPXUSDT", "fixture", rows[:-1])["mss_history"]
        self.assertEqual(original["broken_pivot"]["sequence"], 7)
        self.assertEqual(original["invalidation_pivot"]["classification"], "EL")
        self.assertEqual(original["invalidation_pivot"]["sequence"], 9)
        self.assertEqual(original["invalidation_pivot"]["midpoint"], "0.46495")
        self.assertEqual(original["trigger"]["sequence"], 11)
        self.assertEqual(original["validity"], "INTACT")
        result = project_instrument("SPXUSDT", "fixture", rows)
        invalidation, = result["invalidation_events"]
        self.assertEqual(invalidation["mss_id"], original["mss_id"])
        self.assertEqual((invalidation["trigger"]["sequence"], invalidation["trigger"]["midpoint"]), (13, "0.46195"))

    def test_originating_hh_requires_original_publication_order(self):
        rows = migration_rows([110, 100, 120, 105, 125, 100])
        for row in rows:
            row["version_id"] = row["event_key"]
            row["publication_no"] = row["sequence"]
        result = project_instrument("FIX", "instrument", rows, require_published=True)
        self.assertEqual(result["mss_history"][0]["invalidation_pivot"]["classification"], "HH")
        rows[4]["publication_no"] = 7
        held = project_instrument("FIX", "instrument", rows, require_published=True)
        original, = held["mss_history"]
        self.assertEqual(original["mss_id"], result["mss_history"][0]["mss_id"])
        self.assertIsNone(original["invalidation_pivot"])
        self.assertEqual(original["validity"], "UNRESOLVED")

    def test_ethusdt_26_above_the_frozen_originating_hl(self):
        # The local production-derived preview ends at #25. Model #26 in
        # memory only, retaining the actual #23–#25 canonical midpoint values.
        rows = migration_rows(["1475.99", "1431.88", "1481.32", "1432.845"], symbol="ETHUSDT")
        for sequence, row in enumerate(rows, 23):
            row["sequence"] = sequence
        event = fixture_event(rows[2], "1475.99", "BUY", 25)
        event["broken_pivot"]["classification"] = "LH"
        event["broken_pivot"]["sequence"] = 23
        event["invalidation_pivot"] = {"classification": "HL", "midpoint": "1431.88",
                                        "sequence": 24, "native_key": rows[1]["event_key"]}
        result = replay_mss_lifecycle(rows, [event])
        self.assertEqual(result["intact_counts"]["BUY"], 1)
        self.assertEqual(result["mss_history"][0]["invalidation_pivot"], event["invalidation_pivot"])
        self.assertEqual(result["invalidation_events"], [])
