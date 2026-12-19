from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase

from app.cel_pivots import IneligibleCrossing, PivotJournal
from app.unified_mss import aggregate_mss_groups, aggregate_groups, project_instrument, replay_opportunities, scan_mss


START = datetime(2026, 10, 1, tzinfo=timezone.utc)


def migration_rows(prices, *, symbol="FIX"):
    rows = []
    for n, price in enumerate(prices, 1):
        mid = Decimal(str(price))
        previous = rows[-1] if rows else None
        rows.append({
            "symbol": symbol, "sequence": n, "event_key": f"{symbol}:state:{n}",
            "trigger_event_id": f"{symbol}:observation:{n}", "route_owner": "STR",
            "previous_route_owner": "STR" if previous else None,
            "event_type": "MRZ_MIGRATED" if previous else "MRZ_ACTIVATED",
            "occurred_at": START + timedelta(days=n),
            "new_core_mrz_midpoint": mid,
            "new_core_mrz_lower": mid - Decimal(".10"), "new_core_mrz_upper": mid + Decimal(".10"),
            "old_core_mrz_lower": previous["new_core_mrz_lower"] if previous else None,
            "old_core_mrz_upper": previous["new_core_mrz_upper"] if previous else None,
            "instrument_tick": Decimal(".01"),
        })
    return rows


def fixture_event(row, reference, direction, n):
    return {
        "mss_id": f"mss-{n}", "canonical_instrument_id": "instrument", "symbol": row["symbol"],
        "direction": direction, "occurred_at": row["occurred_at"].isoformat(),
        "trigger": {"native_key": row["event_key"]},
        "broken_pivot": {"midpoint": str(reference), "tick": ".01"},
        "invalidation_pivot": {"midpoint": str(reference), "classification": "HL" if direction == "BUY" else "LH"},
    }


def lifecycle_counter_fixtures(primary="SOLUSDT", other="SUIUSDT", start=START):
    rows = migration_rows([140, 110, 105, 124, 116, 106, 120, 135], symbol=primary)
    peer_rows = migration_rows([140, 110], symbol=other)
    for row in rows + peer_rows:
        row["occurred_at"] += start - START

    def event(row, reference, direction, event_id):
        result = fixture_event(row, reference, direction, event_id)
        result["canonical_instrument_id"] = row["symbol"]
        result["broken_pivot"]["classification"] = "LH" if direction == "BUY" else "HL"
        result["trigger"]["midpoint"] = str(row["new_core_mrz_midpoint"])
        return result

    def projection(symbol, migrations, events):
        _, active = replay_opportunities(migrations, events)
        return {"canonical_instrument_id": symbol, "current_opportunity": active,
                "coverage": {"status": "available"}, "mss_history": events}

    events = [event(rows[index], price, direction, index) for index, price, direction in [
        (1, 130, "SELL"), (2, 120, "SELL"), (4, 112, "BUY"), (7, 130, "BUY"),
    ]]
    groups = [{"id": 2, "name": "Crypto", "member_symbols": [primary, other]},
              {"id": 5, "name": "Overlap", "member_symbols": [primary]}]
    peer = projection(other, peer_rows, [event(peer_rows[1], 150, "SELL", "peer")])
    for prefix in range(1, len(rows) + 1):
        seen = [item for item in events if datetime.fromisoformat(item["occurred_at"]) <= rows[prefix - 1]["occurred_at"]]
        yield groups, {primary: projection(primary, rows[:prefix], seen), other: peer if prefix >= 2 else projection(other, [], [])}, rows[prefix - 1]["occurred_at"]


class UnifiedMssTests(TestCase):
    def test_active_bias_and_tracker_reconcile_at_every_lifecycle_transition(self):
        expected = [
            (0, 0, 0, 0, 0, 0, None),    # No MSS has occurred yet.
            (0, 2, 0, 2, 0, 2, 1),       # Establish bearish bias in both groups.
            (0, 2, 0, 2, 0, 3, 2),       # Reinforce without incrementing symbols.
            (0, 2, 0, 2, 0, 3, 1),       # One support invalidates.
            (1, 1, 2, 1, 1, 3, 1),       # Replace bearish with bullish. Crypto retains the peer.
            (0, 1, 0, 1, 1, 3, None),    # Complete invalidation without opposing MSS.
            (0, 1, 0, 1, 1, 3, None),    # Superseded and invalidated biases cannot revive.
            (1, 1, 2, 1, 2, 3, 1),       # Fresh bullish MSS establishes new bias.
        ]
        fixtures = list(lifecycle_counter_fixtures())
        for (groups, projections, cutoff), facts in zip(fixtures, expected, strict=True):
            buy, sell, buy_groups, sell_groups, buy_signals, sell_signals, support = facts
            active = projections["SOLUSDT"]["current_opportunity"]
            with self.subTest(cutoff=cutoff):
                readout = aggregate_groups(groups, projections, "20D", cutoff)
                self.assertEqual([readout[k] for k in ["buy_unique_symbols", "sell_unique_symbols",
                                                       "buy_groups", "sell_groups"]],
                                 [buy, sell, buy_groups, sell_groups])
                self.assertEqual(readout["mss_count"], buy_signals + sell_signals)
                self.assertEqual(sum(event["direction"] == "BUY" for event in readout["mss_events"]), buy_signals)
                self.assertEqual(active["intact_support_count"] if active else None, support)
                for group, expected_member_count in zip(readout["groups"], (2, 1), strict=True):
                    self.assertEqual(group["member_count"], expected_member_count)
                    for direction in ("BUY", "SELL"):
                        contributors = group["qualifying_members"][direction]
                        self.assertEqual(len(contributors), group["opportunity_counts"][direction])
                        matching = [row for row in contributors if row["symbol"] == "SOLUSDT"]
                        self.assertEqual(bool(matching), bool(active and active["direction"] == direction))
                        if matching:
                            self.assertEqual(matching[0]["opportunity_id"], active["opportunity_id"])
                            self.assertEqual(matching[0]["intact_support_count"], support)

        groups, projections, cutoff = fixtures[-1]
        for period, signals in [("24H", 1), ("5D", 2), ("20D", 5)]:
            readout = aggregate_groups(groups, projections, period, cutoff)
            self.assertEqual(readout["mss_count"], signals)
            self.assertEqual((readout["buy_unique_symbols"], readout["sell_unique_symbols"]), (1, 1))
            expired = aggregate_groups(groups, projections, period, cutoff + timedelta(days=20))
            self.assertEqual(expired["mss_count"], 0)
            self.assertEqual((expired["buy_unique_symbols"], expired["sell_unique_symbols"]), (1, 1))


    def test_bearish_and_bullish_exact_prefix_extensions(self):
        for direction, prices in [
            ("SELL", [110, 100, 120, 105, 115, 100, 95]),
            ("BUY", [130, 140, 120, 135, 125, 140, 145]),
        ]:
            with self.subTest(direction=direction):
                rows = migration_rows(prices)
                result = project_instrument("FIX", "instrument", rows)
                event, = result["mss_history"]
                self.assertEqual(event["direction"], direction)
                self.assertEqual(event["confirmation"]["sequence"], 5)
                self.assertEqual(event["trigger"]["sequence"], 6)
                self.assertEqual(event["preceding_migration"]["sequence"], 5)
                self.assertEqual(project_instrument("FIX", "instrument", rows), result)

    def test_equality_developing_and_wrong_order(self):
        self.assertEqual(scan_mss("FIX", "instrument", migration_rows([110, 100, 120, 105, 99]))[0], [])
        equality = migration_rows([110, 100, 120, 105, 115, 105, 100])
        self.assertEqual(scan_mss("FIX", "instrument", equality)[0][0]["trigger"]["sequence"], 7)
        equality[5]["occurred_at"] = equality[4]["occurred_at"]
        result = project_instrument("FIX", "instrument", equality)
        self.assertIn("ambiguous_migration_order", result["coverage"]["reasons"])
        self.assertEqual(sum(result["intact_counts"].values()), 0)

    def test_a_complete_bearish_invalidation_and_no_revival(self):
        rows = migration_rows([2600, 2445, 2398, "2493.72", 2510, 2460])
        a = fixture_event(rows[1], "2493.72", "SELL", 1)
        for prefix_size in (2, 3, 4):
            self.assertIsNotNone(replay_opportunities(rows[:prefix_size], [a])[1])
        lifecycles, active = replay_opportunities(rows, [a])
        self.assertIsNone(active)
        self.assertEqual(lifecycles[0]["closure"]["migration"]["sequence"], 5)
        self.assertEqual(lifecycles[0]["supporting_mss_ids"], ["mss-1"])

    def test_b_c_independent_bearish_and_symmetric_bullish_support(self):
        for direction, prices, refs in [
            ("SELL", [2600, 2445, 2300, 2400, 2510], ("2493.72", "2350")),
            ("BUY", [95, 105, 125, 110, 95], ("100", "120")),
        ]:
            with self.subTest(direction=direction):
                rows = migration_rows(prices)
                events = [fixture_event(rows[i], refs[i - 1], direction, i) for i in (1, 2)]
                _, partial = replay_opportunities(rows[:4], events)
                self.assertEqual(partial["intact_support_count"], 1)
                self.assertEqual(partial["commenced_at"], events[0]["occurred_at"])
                self.assertIsNone(partial["supports"][0]["invalidation"])
                self.assertEqual(partial["supports"][1]["invalidation"]["sequence"], 4)
                history, active = replay_opportunities(rows, events)
                self.assertIsNone(active)
                self.assertEqual(history[0]["closure"]["invalidated_mss_ids"], ["mss-1"])

    def test_d_replacement_retires_support_without_revival(self):
        rows = migration_rows([140, 110, 105, 114, 106])
        events = [fixture_event(rows[i], bound, direction, i) for i, bound, direction in [
            (1, 130, "SELL"), (2, 120, "SELL"), (3, 112, "BUY"),
        ]]
        history, active = replay_opportunities(rows, events)
        self.assertEqual(history[0]["closure"]["reason"], "opposing_mss")
        self.assertTrue(all(s["structurally_intact"] for s in history[0]["supports"]))
        self.assertTrue(all(not s["active_lifecycle_eligible"] for s in history[0]["supports"]))
        self.assertIsNone(active)
        self.assertEqual(history[1]["closure"]["reason"], "structural_invalidation")

    def test_e_g_recross_after_invalidation_and_new_independent_anchor(self):
        rows = migration_rows([110, 100, 120, 105, 115, 100, 108, 99, 120, 105, 122, 98])
        before_fresh = project_instrument("FIX", "instrument", rows[:8])
        self.assertEqual([e["trigger"]["sequence"] for e in before_fresh["mss_history"]], [6])
        self.assertEqual(sum(before_fresh["intact_counts"].values()), 1)
        self.assertEqual(before_fresh["mss_history"][0]["invalidation_pivot"]["midpoint"], "115")
        all_rows = project_instrument("FIX", "instrument", rows)
        bearish = [e for e in all_rows["mss_history"] if e["direction"] == "SELL"]
        self.assertEqual([e["trigger"]["sequence"] for e in bearish], [6, 12])
        self.assertEqual(bearish[0]["broken_pivot"]["midpoint"], bearish[1]["broken_pivot"]["midpoint"])
        self.assertNotEqual(bearish[0]["broken_pivot"]["trigger_origin"], bearish[1]["broken_pivot"]["trigger_origin"])
        self.assertEqual(bearish[0]["invalidation"]["trigger"]["sequence"], 9)
        self.assertEqual(bearish[1]["occurred_at"], rows[11]["occurred_at"].isoformat())
        self.assertEqual(bearish[1]["validity"], "INTACT")
        self.assertEqual(bearish[1]["invalidation_pivot"]["classification"], "HH")
        self.assertEqual(bearish[1]["invalidation_pivot"]["midpoint"], "122")

    def test_live_sealed_gate_rejects_a_recross_without_importing_historical_consumption(self):
        rows = migration_rows([110, 100, 120, 105, 115, 100, 108, 99])
        for row in rows:
            row["activation_event_key"] = "root"
            row["evidence"] = {"publication_no": 2}
        reference = {"pivot_event_key": rows[3]["event_key"], "confirmation_event_key": rows[4]["event_key"]}
        view = SimpleNamespace(
            rows=rows[:7], checkpoint=SimpleNamespace(epoch_id="epoch", publication_no=10),
            positions={r["event_key"]: n for n, r in enumerate(rows[:7])},
            lookup={r["event_key"]: r["evidence"] for r in rows[:7]},
        )
        armed = {"version_id": "current", "epoch_id": "epoch", "publication_no": 6, "eligibility": "armed",
                 "superseded_by": None, "lifecycle_id": "root", "pivot_type": "HL",
                 "anchor_id": rows[3]["event_key"], "midpoint": Decimal("105")}
        with self.assertRaisesRegex(IneligibleCrossing, "already crossed"):
            PivotJournal.prove_crossing(view, (rows[6], rows[7]), armed, "current", references={"HL": reference})

    def test_h_i_simultaneous_invalidations_and_same_migration_transition(self):
        rows = migration_rows([140, 115, 110, 140])
        events = [fixture_event(rows[1], 130, "SELL", 1), fixture_event(rows[2], 120, "SELL", 2)]
        history, active = replay_opportunities(rows, events)
        self.assertIsNone(active)
        self.assertEqual(len(history), 1)
        self.assertCountEqual(history[0]["closure"]["invalidated_mss_ids"], ["mss-1", "mss-2"])
        for direction, reason in [("SELL", "structural_invalidation"), ("BUY", "opposing_mss")]:
            # The same-direction combination deliberately tests reducer ordering in isolation.
            fresh = fixture_event(rows[3], 142 if direction == "SELL" else 139, direction, 3)
            history, active = replay_opportunities(rows, [*events, fresh])
            self.assertEqual(history[0]["closure"]["reason"], reason)
            self.assertEqual(active["commenced_at"], rows[3]["occurred_at"].isoformat())
            self.assertNotEqual(history[0]["opportunity_id"], active["opportunity_id"])

    def test_f_and_group_counts_are_independent_of_activity_window(self):
        rows = migration_rows([110, 100, 120, 105, 115, 100, 95])
        result = project_instrument("FIX", "instrument", rows)
        groups = [{"id": 1, "name": "A", "member_symbols": ["FIX"]},
                  {"id": 2, "name": "B", "member_symbols": ["FIX", "FIX"]}]
        for age, expected in [(0, 1), (150, 0)]:
            payload = aggregate_mss_groups(groups, {"FIX": result}, "5D", rows[-1]["occurred_at"] + timedelta(days=age))
            self.assertEqual(payload["intact_unique_symbols"]["SELL"], 1)
            self.assertEqual(payload["intact_groups"]["SELL"], 2)
            self.assertEqual(payload["tracker_total"], expected)
        self.assertEqual(sum(result["intact_counts"].values()), 1)

    def test_exact_support_invalidation_and_ordinary_price_does_not_invalidate(self):
        rows = migration_rows([110, 105, "109.999", "110.001"])
        event = fixture_event(rows[1], 110, "SELL", 1)
        observation = {**rows[3], "event_type": "OBSERVATION"}
        _, active = replay_opportunities([*rows[:3], observation], [event])
        self.assertIsNotNone(active)
        self.assertIsNone(replay_opportunities(rows, [event])[1])

    def test_sealed_dedup_uses_exact_origins_and_withholds_ambiguous_support(self):
        rows = migration_rows([110, 100, 120, 105, 115, 100])
        native = project_instrument("FIX", "instrument", rows)
        original, = native["mss_history"]
        seal = {"direction": "SELL", "trigger_origin": rows[5]["trigger_event_id"],
                "anchor_origin": rows[3]["trigger_event_id"], "confirmation_origin": rows[4]["trigger_event_id"],
                "proof": {"checkpoint": "epoch:26", "migration_midpoint": "100",
                          "broken_reference": {"midpoint": "105"},
                          "occurred_at": rows[5]["occurred_at"].isoformat()}}
        joined = project_instrument("FIX", "instrument", rows, verified=[seal])
        event, = joined["mss_history"]
        self.assertEqual(event["mss_id"], original["mss_id"])
        self.assertEqual(event["provenance"]["basis"], "sealed_proof")
        competing = {
            **seal, "anchor_origin": "older-anchor",
            "proof": {"checkpoint": "epoch:26", "migration_midpoint": "100", "symbol": "FIX",
                      "direction": "SELL", "event_type": "BEARISH_MSS", "occurred_at": seal["proof"]["occurred_at"],
                      "trigger_evidence": {"evidence_id": "trigger", "version_id": "trigger-version"},
                      "broken_reference": {"midpoint": "111", "type": "HL", "confirmation_version_id": "confirm",
                                           "input_versions": []},
                      "previous_migration_version_id": "previous"},
        }
        conflict = project_instrument("FIX", "instrument", rows, verified=[competing])
        authoritative, = conflict["mss_history"]
        self.assertEqual(authoritative["broken_pivot"]["trigger_origin"], "older-anchor")
        self.assertEqual(authoritative["provenance"]["sealed_proof"], competing["proof"])
        self.assertEqual(len(conflict["unresolved"]), 1)
        self.assertEqual(sum(conflict["intact_counts"].values()), 0)
        hold = project_instrument("FIX", "instrument", rows, blocked_anchors={rows[3]["trigger_event_id"]})
        self.assertEqual(hold["mss_history"], [])
        self.assertEqual(len(hold["unresolved"]), 1)
        self.assertEqual(sum(hold["intact_counts"].values()), 0)
