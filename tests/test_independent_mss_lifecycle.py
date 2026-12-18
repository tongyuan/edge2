from datetime import timedelta
from unittest import TestCase

from app.unified_mss import replay_mss_lifecycle, hold_material_lifecycle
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
