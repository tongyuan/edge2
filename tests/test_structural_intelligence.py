from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.structural_intelligence import (
    DETECTOR_VERSION,
    ROUTE_HYPOTHESIS_LABELS,
    classify_structural_history,
    meaningful_development,
    persisted_route_hypothesis,
)


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def history(
    midpoints: list[float],
    *,
    route: str = "BTD",
    routes: list[str] | None = None,
    known_delay: int = 0,
    symbol: str = "TEST",
) -> list[dict]:
    rows = []
    for index, midpoint in enumerate(midpoints, start=1):
        occurred = BASE + timedelta(days=index)
        rows.append({
            "event_key": f"e{index}",
            "sequence": index,
            "event_type": "MRZ_ACTIVATED" if index == 1 else "MRZ_MIGRATED",
            "symbol": symbol,
            "route_owner": routes[index - 1] if routes else route,
            "occurred_at": occurred,
            "created_at": occurred + timedelta(hours=known_delay),
            "new_core_mrz_lower": Decimal(str(midpoint - .5)),
            "new_core_mrz_upper": Decimal(str(midpoint + .5)),
            "new_core_mrz_midpoint": Decimal(str(midpoint)),
            "instrument_tick": Decimal("0.01"),
        })
    return rows


def xcuusd_history() -> list[dict]:
    canonical = (
        (1, "STR", "6.53162", "6.53508", "6.53335", "2026-09-30T19:21:00Z", "2026-11-12T21:42:21.436160Z"),
        (2, "STR", "6.47938", "6.4858", "6.48259", "2026-10-02T12:41:00Z", "2026-11-12T21:42:21.437268Z"),
        (3, "STR", "6.53162", "6.53864", "6.53513", "2026-10-05T14:05:00Z", "2026-11-12T21:42:21.437886Z"),
        (4, "STR", "6.49607", "6.50162", "6.498845", "2026-10-27T01:06:00Z", "2026-11-12T21:42:21.438512Z"),
        (5, "STR", "6.5365", "6.54492", "6.54071", "2026-10-27T14:29:00Z", "2026-11-12T21:42:21.439158Z"),
        (6, "STR", "6.45416", "6.4613", "6.45773", "2026-11-02T13:47:00Z", "2026-11-12T21:42:21.439771Z"),
        (7, "BTD", "6.32982", "6.33814", "6.33398", "2026-11-05T12:48:00Z", "2026-11-12T21:42:21.440413Z"),
    )
    return [
        {
            "event_key": f"XCUUSD:{sequence}",
            "sequence": sequence,
            "event_type": "MRZ_ACTIVATED" if sequence == 1 else "MRZ_MIGRATED",
            "symbol": "XCUUSD",
            "route_owner": route,
            "occurred_at": occurred_at,
            "first_known_at": first_known_at,
            "new_core_mrz_lower": Decimal(lower),
            "new_core_mrz_upper": Decimal(upper),
            "new_core_mrz_midpoint": Decimal(midpoint),
            "instrument_tick": Decimal("0.00001"),
        }
        for sequence, route, lower, upper, midpoint, occurred_at, first_known_at in canonical
    ]


class StructuralIntelligenceTests(unittest.TestCase):
    def test_detector_version_advances_for_terminal_extension_lifecycle(self):
        self.assertEqual(DETECTOR_VERSION, "SI-1.1.0")

    def test_clear_descending_structure_and_route(self):
        result = classify_structural_history(history([100, 96, 92, 88], route="STR"))
        self.assertEqual(result["migration_structure"], "descending")
        self.assertEqual(result["route_hypothesis"], "STR_SUPPORTIVE")
        self.assertEqual(result["route_hypothesis_label"], "STR-supportive")
        self.assertEqual(result["migration_alignment"], "reinforced")

    def test_clear_ascending_structure_and_route(self):
        result = classify_structural_history(history([88, 92, 96, 100]))
        self.assertEqual(result["migration_structure"], "ascending")
        self.assertEqual(result["route_hypothesis"], "BTD_SUPPORTIVE")
        self.assertEqual(result["route_hypothesis_label"], "BTD-supportive")

    def test_single_opposite_migration_does_not_establish_reversal(self):
        result = classify_structural_history(history([100, 96, 92, 88, 90]))
        self.assertNotEqual(result["migration_structure"], "ascending")
        self.assertEqual(result["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")

    def test_confirmed_higher_low(self):
        result = classify_structural_history(history([100, 90, 95, 92, 97]))
        self.assertIn("HL", [item["type"] for item in result["pivots"]])
        pivot = next(item for item in result["pivots"] if item["type"] == "HL")
        self.assertEqual(pivot["maturity"], "confirmed")
        self.assertIsNotNone(pivot["confirmation_time"])
        self.assertEqual(pivot["first_known_time"], pivot["confirmation_time"])

    def test_developing_higher_low_is_not_confirmed(self):
        result = classify_structural_history(history([100, 90, 95, 92]))
        self.assertEqual(result["latest_development"]["type"], "HL")
        self.assertEqual(result["latest_development"]["maturity"], "developing")
        self.assertIsNone(result["latest_development"]["confirmation_time"])

    def test_confirmed_lower_high(self):
        result = classify_structural_history(history([90, 100, 95, 98, 92]))
        self.assertIn("LH", [item["type"] for item in result["pivots"]])

    def test_developing_lower_high_is_not_confirmed(self):
        result = classify_structural_history(history([90, 100, 95, 98]))
        self.assertEqual(result["latest_development"]["type"], "LH")
        self.assertEqual(result["latest_development"]["maturity"], "developing")

    def test_meaningful_higher_high_and_lower_low_extensions(self):
        higher = classify_structural_history(history([100, 90, 95, 92, 97, 101]))
        lower = classify_structural_history(history([90, 100, 95, 98, 92, 88]))
        self.assertEqual(higher["latest_development"]["type"], "HH")
        self.assertEqual(higher["latest_development"]["maturity"], "confirmed")
        self.assertEqual(lower["latest_development"]["type"], "LL")
        self.assertEqual(lower["latest_development"]["maturity"], "confirmed")

    def test_established_ascending_followed_by_confirmed_ll_is_transitional(self):
        rows = history(
            [100, 90, 110, 95, 120, 85, 80],
            routes=["STR", "STR", "STR", "STR", "STR", "STR", "BTD"],
        )
        established = classify_structural_history(rows[:-1])
        deteriorating = classify_structural_history(rows)
        self.assertEqual(established["migration_structure"], "ascending")
        self.assertEqual(established["route_hypothesis"], "STR_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(deteriorating["latest_development"]["type"], "LL")
        self.assertEqual(deteriorating["latest_development"]["maturity"], "confirmed")
        self.assertEqual(deteriorating["migration_structure"], "transitional")
        self.assertEqual(deteriorating["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(deteriorating["recent_sequence"][-1], "LL")
        self.assertEqual(deteriorating["recent_sequence_details"][-1]["maturity"], "confirmed")

    def test_high_low_lh_ll_establishes_descending_without_future_pivot(self):
        result = classify_structural_history(
            history([90, 110, 95, 105, 90, 80], route="STR")
        )
        self.assertEqual(result["recent_sequence"][-2:], ["LH", "LL"])
        self.assertEqual(result["migration_structure"], "descending")
        self.assertEqual(result["route_hypothesis"], "STR_SUPPORTIVE")

    def test_descending_followed_by_confirmed_hl_is_transitional(self):
        rows = history([90, 110, 95, 105, 80, 85, 82, 90], route="STR")
        established = classify_structural_history(rows[:6])
        improving = classify_structural_history(rows)
        self.assertEqual(established["migration_structure"], "descending")
        self.assertEqual(improving["latest_development"]["type"], "HL")
        self.assertEqual(improving["latest_development"]["maturity"], "confirmed")
        self.assertEqual(improving["migration_structure"], "transitional")
        self.assertEqual(improving["route_hypothesis"], "STR_SUPPORTIVE_PROVISIONAL")

    def test_aligned_developing_pivot_does_not_invalidate_established_structure(self):
        ascending = classify_structural_history(history([100, 90, 110, 95, 120, 115, 100]))
        descending = classify_structural_history(history([90, 110, 95, 105, 80, 85]))
        self.assertEqual(ascending["latest_development"]["type"], "HL")
        self.assertEqual(ascending["latest_development"]["maturity"], "developing")
        self.assertEqual(ascending["migration_structure"], "ascending")
        self.assertEqual(descending["latest_development"]["type"], "LH")
        self.assertEqual(descending["latest_development"]["maturity"], "developing")
        self.assertEqual(descending["migration_structure"], "descending")

    def test_xcuusd_terminal_ll_updates_structure_sequence_and_route_hypothesis(self):
        rows = xcuusd_history()
        before = classify_structural_history(rows[:-1])
        current = classify_structural_history(rows)
        self.assertEqual(before["recent_sequence"], ["LOW", "HIGH", "HL", "HH"])
        self.assertEqual(before["migration_structure"], "ascending")
        self.assertEqual(current["latest_development"]["type"], "LL")
        self.assertEqual(current["latest_development"]["maturity"], "confirmed")
        self.assertEqual(current["migration_structure"], "transitional")
        self.assertEqual(current["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(current["recent_sequence"], ["HIGH", "HL", "HH", "LL"])
        self.assertEqual(current["recent_sequence_details"][-1]["migration_sequence"], 7)

    def test_xcuusd_historical_replay_uses_first_known_cutoff(self):
        rows = xcuusd_history()
        before_final_known = datetime.fromisoformat("2026-11-12T21:42:21.440000+00:00")
        after_final_known = datetime.fromisoformat("2026-11-12T21:42:21.441000+00:00")
        established = classify_structural_history(rows, as_known_at=before_final_known)
        deteriorated = classify_structural_history(rows, as_known_at=after_final_known)
        self.assertEqual(established["history_state_count"], 6)
        self.assertEqual(established["migration_structure"], "ascending")
        self.assertEqual(deteriorated["history_state_count"], 7)
        self.assertEqual(deteriorated["migration_structure"], "transitional")
        self.assertFalse(any(item["migration_sequence"] == 7 for item in established["recent_sequence_details"]))

    def test_confirmed_lifecycle_has_a_distinct_stable_identity(self):
        developing = classify_structural_history(history([100, 90, 95, 92]))
        confirmed = classify_structural_history(history([100, 90, 95, 92, 97]))
        self.assertNotEqual(
            developing["latest_development"]["development_id"],
            confirmed["latest_development"]["development_id"],
        )
        self.assertEqual(
            developing["latest_development"]["pivot_event_key"],
            confirmed["latest_development"]["pivot_event_key"],
        )
        self.assertIsNotNone(meaningful_development(developing, confirmed))

    def test_equal_levels_respect_canonical_tick(self):
        result = classify_structural_history(history([100, 100.004, 100, 100.003]))
        self.assertEqual(result["migration_structure"], "undetermined")

    def test_insufficient_and_missing_history(self):
        self.assertEqual(classify_structural_history(history([100, 101]))["migration_structure"], "undetermined")
        self.assertEqual(classify_structural_history([])["route_hypothesis"], "UNRESOLVED")

    def test_route_alignment_matrix_uses_route_identity_not_direction(self):
        ascending_btd = classify_structural_history(history([88, 92, 96, 100], route="BTD"))
        descending_btd = classify_structural_history(history([100, 96, 92, 88], route="BTD"))
        descending_str = classify_structural_history(history([100, 96, 92, 88], route="STR"))
        ascending_str = classify_structural_history(history([88, 92, 96, 100], route="STR"))
        self.assertEqual(ascending_btd["route_hypothesis"], "BTD_SUPPORTIVE")
        self.assertEqual(descending_btd["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(descending_str["route_hypothesis"], "STR_SUPPORTIVE")
        self.assertEqual(ascending_str["route_hypothesis"], "STR_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(descending_btd["eligible_route"], "BTD")
        self.assertEqual(ascending_str["eligible_route"], "STR")

    def test_no_or_one_migration_keeps_valid_route_provisional(self):
        cases = (
            (history([100], route="BTD"), "BTD_SUPPORTIVE_PROVISIONAL"),
            (history([100], route="STR"), "STR_SUPPORTIVE_PROVISIONAL"),
            (history([100, 110], route="BTD"), "BTD_SUPPORTIVE_PROVISIONAL"),
            (history([100, 90], route="BTD"), "BTD_SUPPORTIVE_PROVISIONAL"),
            (history([100, 90], route="STR"), "STR_SUPPORTIVE_PROVISIONAL"),
            (history([100, 110], route="STR"), "STR_SUPPORTIVE_PROVISIONAL"),
        )
        for rows, expected in cases:
            with self.subTest(expected=expected, midpoints=[row["new_core_mrz_midpoint"] for row in rows]):
                result = classify_structural_history(rows)
                self.assertEqual(result["migration_structure"], "undetermined")
                self.assertEqual(result["route_hypothesis"], expected)

    def test_mixed_history_is_provisional_and_structure_stays_independent(self):
        btd = classify_structural_history(history([100, 110, 95, 105], route="BTD"))
        str_result = classify_structural_history(history([100, 110, 95, 105], route="STR"))
        self.assertIn(btd["migration_structure"], {"transitional", "undetermined"})
        self.assertEqual(btd["migration_structure"], str_result["migration_structure"])
        self.assertEqual(btd["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(str_result["route_hypothesis"], "STR_SUPPORTIVE_PROVISIONAL")

    def test_invalid_route_is_unresolved_and_exactly_five_statuses_exist(self):
        invalid = classify_structural_history(history([100, 110, 120, 130], route="MIXED"))
        self.assertEqual(invalid["route_hypothesis"], "UNRESOLVED")
        self.assertIsNone(invalid["eligible_route"])
        self.assertEqual(
            set(ROUTE_HYPOTHESIS_LABELS),
            {
                "BTD_SUPPORTIVE",
                "BTD_SUPPORTIVE_PROVISIONAL",
                "STR_SUPPORTIVE",
                "STR_SUPPORTIVE_PROVISIONAL",
                "UNRESOLVED",
            },
        )

    def test_9988_downward_migration_remains_btd_provisional(self):
        result = classify_structural_history(
            history([110.00, 106.40], route="BTD", symbol="9988.HK")
        )
        self.assertEqual(result["symbol"], "9988.HK")
        self.assertEqual(result["migration_structure"], "undetermined")
        self.assertEqual(result["eligible_route"], "BTD")
        self.assertEqual(result["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")
        self.assertEqual(result["route_hypothesis_label"], "BTD-supportive (Provisional)")

    def test_route_status_uses_latest_canonical_route_without_rewriting_history(self):
        rows = history([100, 96, 92, 88], routes=["STR", "STR", "STR", "BTD"])
        result = classify_structural_history(rows)
        self.assertEqual([state["route"] for state in result["states"]], ["STR", "STR", "STR", "BTD"])
        self.assertEqual(result["migration_structure"], "descending")
        self.assertEqual(result["route_hypothesis"], "BTD_SUPPORTIVE_PROVISIONAL")

    def test_legacy_persistence_mapping_requires_no_schema_or_data_change(self):
        self.assertEqual(persisted_route_hypothesis("BTD_SUPPORTIVE"), "BTD_DOMINANT")
        self.assertEqual(persisted_route_hypothesis("BTD_SUPPORTIVE_PROVISIONAL"), "BTD_DOMINANT")
        self.assertEqual(persisted_route_hypothesis("STR_SUPPORTIVE"), "STR_DOMINANT")
        self.assertEqual(persisted_route_hypothesis("STR_SUPPORTIVE_PROVISIONAL"), "STR_DOMINANT")
        self.assertEqual(persisted_route_hypothesis("UNRESOLVED"), "UNRESOLVED")

    def test_no_future_knowledge_leakage(self):
        rows = history([100, 90, 95, 92, 97], known_delay=12)
        cutoff = rows[3]["occurred_at"] + timedelta(hours=13)
        result = classify_structural_history(rows, as_known_at=cutoff)
        self.assertLess(result["history_state_count"], len(rows))
        self.assertFalse(any(item["pivot_event_key"] == "e4" and item["maturity"] == "confirmed" for item in result["pivots"]))

    def test_equal_development_requires_confirmation(self):
        for kind in ("EH", "EL"):
            confirmed = {"latest_development": {"type": kind, "maturity": "confirmed", "development_id": kind}}
            developing = {"latest_development": {"type": kind, "maturity": "developing", "development_id": kind + "-dev"}}
            self.assertEqual(meaningful_development(None, confirmed), confirmed["latest_development"])
            self.assertIsNone(meaningful_development(None, developing))
            self.assertIsNone(meaningful_development(confirmed, confirmed))

    def test_meaningful_development_deduplicates_lifecycle_identity(self):
        current = classify_structural_history(history([100, 90, 95, 92]))
        self.assertIsNotNone(meaningful_development(None, current))
        self.assertIsNone(meaningful_development(current, current))


if __name__ == "__main__":
    unittest.main()
