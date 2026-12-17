from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import unittest

from app.config import Settings
from app.db import apply_migrations, transaction
from app.notifications import NotificationRepository
from app.repository import observation_from_row
from app.state_engine import replay_symbol
from psycopg2.extras import RealDictCursor
from scripts.recover_observation_batch import assert_isolated
from tests import test_cel as cel_fixtures
from tests.dhr_reconciliation_analysis import analyze, near_miss_changes, transition_delta, transition_projection
from tests.test_reconciliation import BASE_TIME, payload


def fixture_observation(index, price, *, observed_seconds=None, ipda_low="100", ipda_high="200"):
    packet = payload(index, price, symbol="DHRBQA", ipda_low=ipda_low, ipda_high=ipda_high)
    occurred = BASE_TIME + timedelta(seconds=observed_seconds) if observed_seconds is not None else packet.observed_at
    return observation_from_row({
        **packet.model_dump(), "id": index, "observed_at": occurred,
        "received_at": occurred + timedelta(seconds=1), "observation_price_tick": packet.price_tick({}),
    })


def compare(before, after):
    return transition_delta(transition_projection(replay_symbol(before), before),
                            transition_projection(replay_symbol(after), after))


class DiagnosticHistoryTests(unittest.TestCase):
    def test_observation_outside_active_zone_does_not_create_a_migration(self):
        baseline = tuple(fixture_observation(i, price) for i, price in enumerate(("110", "110.2", "110.4", "110.6"), 1))
        result = compare(baseline, (*baseline, fixture_observation(5, "130")))
        self.assertEqual(result, {"removed": [], "added": [], "changed": []})

    def test_missing_observation_creates_only_a_diagnostic_near_miss(self):
        prices = ("941.52", "941.52", "941.52", "949.89")
        all_observations = tuple(fixture_observation(i, price, ipda_low="800", ipda_high="1600")
                                 for i, price in enumerate(prices, 1))
        old, candidate = all_observations[:-1], all_observations[-1]
        self.assertIsNone(replay_symbol(all_observations).active_mrz)
        change, = near_miss_changes(old, candidate, None)
        self.assertEqual(change["baseline"], [])
        episode, = change["counterfactual"]
        self.assertIn(candidate.event_id, episode["supporting_observation_ids"])

    def test_earlier_qualification_changes_activation_origin_and_geometry(self):
        observations = tuple(fixture_observation(i, price) for i, price in
                             enumerate(("109.9", "110.1", "110.3", "110.5", "110.7"), 1))
        without = (observations[0], *observations[2:])
        old = replay_symbol(without).active_mrz
        earlier = replay_symbol(observations).active_mrz
        self.assertLess(earlier.activated_at, old.activated_at)
        self.assertNotEqual(earlier.activation_event_id, old.activation_event_id)
        self.assertNotEqual((earlier.core_mrz_lower, earlier.core_mrz_upper), (old.core_mrz_lower, old.core_mrz_upper))
        self.assertEqual(len(compare(without, observations)["removed"]), 1)
        self.assertEqual(len(compare(without, observations)["added"]), 1)

    def test_earlier_migration_diagnostic_does_not_replace_its_activation(self):
        prices = ("110", "110.2", "110.4", "110.6", "120", "120.2", "120.4", "120.6", "120.8")
        all_observations = tuple(fixture_observation(i, price) for i, price in enumerate(prices, 1))
        without = (*all_observations[:4], *all_observations[5:])
        a, b = replay_symbol(without), replay_symbol(all_observations)
        self.assertEqual(a.transitions[0], b.transitions[0])
        self.assertLess(b.transitions[1].occurred_at, a.transitions[1].occurred_at)
        result = compare(without, all_observations)
        self.assertEqual(result["removed"], [a.transitions[1].event_key])
        self.assertEqual(result["added"], [b.transitions[1].event_key])


class ArchivedDiagnosticTests(unittest.TestCase):
    def test_four_event_projection_is_repeatable_and_keeps_checkpoint_fingerprints(self):
        dsn = os.environ.get("DHR_1B_RESTORE_DSN")
        archive = os.environ.get("DHR_1B_EVIDENCE_DIRECTORY")
        if not dsn or not archive:
            self.skipTest("Requires the isolated COS Audit #001 restore and private verified evidence directory")
        settings = Settings("test", dsn, None, False, {}, 32768, "CRITICAL")
        result = analyze(settings, Path(archive))
        repeated = analyze(settings, Path(archive))
        self.assertEqual(result["checkpoint"], repeated["checkpoint"])
        self.assertEqual(result["protected_fingerprints"], repeated["protected_fingerprints"])
        self.assertEqual(len(result["plan_blockers"]), 4)
        for item in result["symbols"]:
            source, a, b, c = (item[key] for key in ("source", "path_a", "path_b", "path_c"))
            with self.subTest(event=source["event_id"]):
                self.assertFalse(any(b["delta_from_persisted"].values()))
                self.assertFalse(any(b["delta_from_control"].values()))
                self.assertFalse(any(c["delta_from_counterfactual"].values()))
                self.assertFalse(b["near_miss_prefix_changes"])
                self.assertEqual(b["mss_before"], b["mss_after"])
                self.assertEqual(b["structure_before"], b["structure_after"])
                self.assertEqual(len(a["verified_mss_and_lifecycles"]["mss_history"]), 0)
                self.assertFalse(c["map_overlay_visibility"]["visible_before"])
                self.assertTrue(c["map_overlay_visibility"]["existing_mrz_unchanged"])
                overlay = c["map_overlay_visibility"]["at_boundary"]
                self.assertEqual(datetime.fromisoformat(overlay["effective_at"]), datetime.fromisoformat(source["observed_at"]))
                self.assertEqual(datetime.fromisoformat(overlay["known_at"]), c["simulated_recovery_knowledge_at"])
                self.assertIsNone(c["new_receipt_or_publication"])
                self.assertEqual({k: v["status"] for k, v in c["stdev_tags"].items()}, {"D": "VALID", "W": "VALID"})
                if source["source_ticker"] == "BATS:ASTS":
                    delta, = b["support_changes"]
                    self.assertEqual(delta["formation_before"], delta["formation_after"])
                    self.assertEqual(set(delta["decision_after"]) - set(delta["decision_before"]), {source["event_id"]})
                    self.assertEqual(len(set(delta["decision_before"]) - set(delta["decision_after"])), 1)
                    sealed, = (row for row in a["sealed_structural_versions"] if row["decision_observations"])
                    self.assertEqual(list(delta["decision_before"]), sealed["decision_observations"])
                    self.assertEqual(sealed["verification"], "partial")
                else:
                    self.assertEqual(b["support_changes"], [])

    def test_support_only_correction_revises_cel_without_retiming_native_history(self):
        dsn = os.environ.get("DHR_1B_SUPPORT_FIXTURE_DSN")
        if not dsn:
            self.skipTest("Requires a separate disposable socket-only DHR support fixture database")
        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            assert_isolated(cursor, {"system_identifier": ""}, dsn)
        apply_migrations(dsn)
        fixture = cel_fixtures.CanonicalEvidenceLedgerTests()
        fixture.url = dsn
        fixture.setUp()
        fixture.ledger.start_baseline()
        prices = {**dict(enumerate(("110", "110.2", "110.4", "110.6"), 1)),
                  **{index: str(125 + 2 * (index - 5)) for index in range(5, 26) if index != 20},
                  **dict(enumerate(("190", "190.2", "190.4", "190.6"), 26))}
        for index, price in sorted(prices.items()):
            fixture.ingest(index, price, symbol="DHRBQA", ipda_high="600")
        before = fixture.drain()
        native = fixture.repository.audit_events("DHRBQA")
        initial, migration = fixture.ledger.mrz_states(before, "DHRBQA")
        inbox = NotificationRepository(dsn)
        inbox.reconcile_notifiable_events()
        event = payload(20, "155", symbol="DHRBQA", ipda_high="600")
        self.assertTrue(fixture.recover_observation(event))
        after = fixture.drain()
        unchanged, revised = fixture.ledger.mrz_states(after, "DHRBQA")

        self.assertEqual(fixture.repository.audit_events("DHRBQA"), native)
        self.assertEqual(fixture.ledger.mrz_states(before, "DHRBQA"), [initial, migration])
        self.assertEqual(unchanged, initial)
        self.assertEqual(revised["evidence_id"], migration["evidence_id"])
        self.assertEqual(revised["parent_version_id"], migration["version_id"])
        self.assertEqual(revised["effect"], "revise")
        self.assertEqual(revised["occurred_at"], migration["occurred_at"])
        self.assertEqual(revised["payload"], migration["payload"])
        added = fixture.ledger.read(after, symbol="DHRBQA", kind="OBSERVATION")
        recovered, = (row for row in added if row["observation_event_id"] == event.event_id)
        self.assertGreater(recovered["payload"]["received_at"], event.observed_at)
        self.assertIn(recovered["version_id"], [item["support_version_id"] for item in revised["supports"]
                                                if item["role"] == "decision_observation"])
        self.assertFalse(fixture.recover_observation(event))
        self.assertIsNone(fixture.ledger.publish_next())
        self.assertEqual(inbox.reconcile_notifiable_events(), [])
        self.assertEqual(inbox.reconcile_mss_notifications(), [])
