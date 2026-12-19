from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import os
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import psycopg2
from psycopg2.extras import RealDictCursor

from app import cel
from app import cel_capture
from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_capture import CelIntegrityError, capture_revision, open_capture, writer_epoch
from app.db import apply_migrations, transaction
from app.domain import Route
from app.reconciliation import DerivedStateReconciler
from app.notifications import NotificationRepository
from app.repository import EdgeRepository, observation_from_row
from app.state_engine import replay_symbol
from tests.db_support import clean
from tests.test_operator_promotion import NEAR_MISS_PRICES
from tests.test_reconciliation import BASE_TIME, payload


class CanonicalEvidenceLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.getenv("CEL_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("CEL_TEST_DATABASE_URL must point to a designated disposable database")
        if cls.url == os.getenv("TEST_DATABASE_URL"):
            raise RuntimeError("CEL tests require a separate disposable database")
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

    def scalar(self, sql, params=()):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()[0]

    def ingest(self, index, price="110", *, symbol="CELTEST", route="BTD", observed_at=None,
               ipda_low="100", ipda_high="200"):
        row = payload(index, price, symbol=symbol, route=route, ipda_low=ipda_low, ipda_high=ipda_high)
        if observed_at:
            row = row.model_copy(update={"observed_at": observed_at})
        return self.repository.ingest(row, Decimal("0.01"))

    def drain(self):
        result = self.ledger.current_checkpoint()
        while checkpoint := self.ledger.publish_next():
            result = checkpoint
        return result

    def activation(self, *, symbol="CELTEST"):
        for index, price in enumerate(("110", "110.2", "110.4", "110.6"), 1):
            self.ingest(index, price, symbol=symbol)

    def test_checkpoints_survive_rebuild_and_late_canonical_correction(self):
        baseline = self.ledger.start_baseline()
        self.activation()
        activated = self.drain()
        before_activation = self.ledger.mrz_states(activated, "CELTEST")[0]
        self.assertEqual(before_activation["verification"], "prospective")
        self.assertEqual(sum(ref["role"] == "formation_member" for ref in before_activation["supports"]), 4)
        self.assertEqual(self.ledger.mrz_states(baseline, "CELTEST"), [])
        native_activation = self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events WHERE sequence = 1")
        for index, price in enumerate(("110.3", "110.5", "120", "120.2", "120.4", "120.6"), 5):
            self.ingest(index, price)
        before = self.drain()
        states = self.ledger.mrz_states(before, "CELTEST")
        self.assertEqual(native_activation, self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events WHERE sequence = 1"))
        native_migration_id = self.scalar("SELECT id FROM mrz_events WHERE sequence = 2")
        migration_known_at = self.scalar("SELECT created_at FROM mrz_events WHERE sequence = 2")
        self.assertEqual(states[0], before_activation)
        self.assertEqual(states[1]["payload"]["native"]["old_supporting_observation_count"], 6)
        self.assertEqual(states[1]["payload"]["state"]["instrument_tick"], "0.01")
        self.assertTrue(any(ref["support_version_id"] == states[0]["version_id"] for ref in states[1]["supports"]))
        self.ingest(99, "110.25", observed_at=BASE_TIME + timedelta(seconds=4.5))
        after = self.drain()
        self.assertEqual(native_activation, self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events WHERE sequence = 1"))
        self.assertEqual(native_migration_id, self.scalar("SELECT id FROM mrz_events WHERE sequence = 2"))
        self.assertGreater(self.scalar("SELECT created_at FROM mrz_events WHERE sequence = 2"), migration_known_at)
        migration = self.ledger.mrz_states(after, "CELTEST")[1]
        self.assertEqual(migration["evidence_id"], states[1]["evidence_id"])
        self.assertEqual(migration["parent_version_id"], states[1]["version_id"])
        self.assertEqual(migration["effect"], "revise")
        self.assertEqual(migration["payload"]["native"]["old_supporting_observation_count"], 7)
        self.assertEqual(self.ledger.read(before, version_id=migration["version_id"]), [])
        self.assertEqual(self.ledger.mrz_states(before, "CELTEST"), states)
        self.assertEqual(states[1]["capture_origin"], "forward")
        self.assertEqual(migration["capture_origin"], "late")
        self.assertEqual(self.ledger.resolve_alias(before, "CELTEST:2:MRZ_MIGRATED:CELTEST-event-10"),
                         (states[1]["evidence_id"],))
        support = self.ledger.read(after, version_id=migration["supports"][0]["support_version_id"])[0]
        self.assertEqual(support["kind"], "OBSERVATION")
        self.assertEqual(self.ledger.reconcile()["source_mismatches"], [])

    def test_renumbering_preserves_native_identity_and_knowledge_time(self):
        self.ledger.start_baseline()
        self.activation()
        before = self.drain()
        row = self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events")
        old_evidence = self.ledger.mrz_states(before, "CELTEST")
        with transaction(self.url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            epoch = writer_epoch(cursor, "CELTEST")
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('CELTEST', 0))")
            cursor.execute("SELECT * FROM observations WHERE symbol='CELTEST'")
            observations = tuple(map(observation_from_row, cursor.fetchall()))
            original = replay_symbol(observations)
            renumbered = replace(original, transitions=(replace(original.transitions[0], sequence=2),))
            self.repository._replace_derived_state(cursor, renumbered)
            capture = open_capture(cursor, epoch, "reconcile", "reconcile:test-renumbering")
            capture_revision(cursor, capture, "CELTEST", observations, renumbered, None)
        self.assertEqual(self.scalar("SELECT sequence FROM mrz_events"), 2)
        self.assertEqual(row, self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events"))
        self.assertEqual(self.ledger.mrz_states(self.drain(), "CELTEST"), old_evidence)

    def recover_observation(self, packet, *, interrupt=False):
        with transaction(self.url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            epoch = writer_epoch(cursor, packet.symbol)
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (packet.symbol,))
            outcome = self.repository._ingest(
                packet, Decimal("0.01"), connection=conn, historical_recovery=True,
            )
            if outcome.duplicate:
                return False
            cursor.execute("SELECT * FROM observations WHERE symbol=%s", (packet.symbol,))
            observations = tuple(map(observation_from_row, cursor.fetchall()))
            capture = open_capture(cursor, epoch, "late", f"historical-rehearsal:{packet.event_id}")
            capture_revision(cursor, capture, packet.symbol, observations, outcome.replay, None,
                             recovered_observation_ids=(packet.event_id,))
            if interrupt:
                raise RuntimeError("interrupted historical recovery")
        return True

    def test_historical_observation_retimes_migration_without_replacing_its_activation(self):
        self.ledger.start_baseline()
        self.activation()
        for index, price in enumerate(("120.2", "120.4", "120.6", "120.8"), 6):
            self.ingest(index, price)
        before = self.drain()
        activation, later_migration = self.ledger.mrz_states(before, "CELTEST")
        old_activation_row = self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events WHERE sequence=1")
        inbox = NotificationRepository(self.url)
        inbox.reconcile_notifiable_events()
        packet = payload(5, "120", symbol="CELTEST")
        self.assertTrue(self.recover_observation(packet))
        after = self.drain()
        same_activation, earlier_migration = self.ledger.mrz_states(after, "CELTEST")
        self.assertEqual(activation, same_activation)
        self.assertEqual(self.scalar("SELECT ROW(id, created_at)::text FROM mrz_events WHERE sequence=1"), old_activation_row)
        self.assertLess(earlier_migration["occurred_at"], later_migration["occurred_at"])
        self.assertNotEqual(earlier_migration["evidence_id"], later_migration["evidence_id"])
        self.assertEqual(self.ledger.read(after, evidence_id=later_migration["evidence_id"])[0]["effect"], "retract")
        self.assertEqual(self.ledger.mrz_states(before, "CELTEST"), [activation, later_migration])
        self.assertEqual(inbox.reconcile_notifiable_events(), [])

    def test_historical_near_miss_is_recorded_without_notification(self):
        self.ledger.start_baseline()
        for index, price in enumerate(NEAR_MISS_PRICES[:3], 1):
            self.ingest(index, price, ipda_low="800", ipda_high="1600")
        self.drain()
        packet = payload(4, NEAR_MISS_PRICES[3], symbol="CELTEST", ipda_low="800", ipda_high="1600")
        self.assertTrue(self.recover_observation(packet))
        self.drain()
        self.assertEqual(self.scalar("SELECT count(*) FROM mrz_events"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM current_production_near_miss_episodes WHERE NOT deliverable"), 1)
        self.assertEqual(NotificationRepository(self.url).reconcile_notifiable_events(), [])

    def test_historical_mrz_capture_is_not_notifiable_before_or_after_publication(self):
        baseline = self.ledger.start_baseline()
        for index, price in enumerate(("110", "110.2", "110.4"), 1):
            self.ingest(index, price)
        self.drain()
        historical = payload(4, "110.6", symbol="CELTEST")

        with self.assertRaisesRegex(RuntimeError, "interrupted historical recovery"):
            self.recover_observation(historical, interrupt=True)
        self.assertEqual(self.scalar("SELECT count(*) FROM observations"), 3)
        self.assertIsNone(self.ledger.publish_next())
        self.assertTrue(self.recover_observation(historical))
        self.assertFalse(self.recover_observation(historical))
        inbox = NotificationRepository(self.url)
        self.assertEqual(inbox.reconcile_notifiable_events(), [])
        self.assertEqual(inbox.reconcile_notifiable_events(historical.event_id), [])
        seal = self.drain()
        self.assertEqual(self.ledger.mrz_states(baseline, "CELTEST"), [])
        self.assertEqual(len(self.ledger.mrz_states(seal, "CELTEST")), 1)
        self.assertEqual(inbox.reconcile_notifiable_events(), [])
        self.assertEqual(inbox.reconcile_mss_notifications(), [])
        self.assertEqual(self.scalar("SELECT count(*) FROM web_push_delivery_attempts"), 0)
        self.activation(symbol="LIVE")
        self.assertEqual(len(inbox.reconcile_notifiable_events()), 1)
        self.assertEqual(self.scalar("SELECT symbol FROM web_push_notifications"), "LIVE")

    def test_late_replay_can_retract_an_obsolete_origin(self):
        self.ledger.start_baseline()
        self.activation()
        first = self.drain()
        old = self.ledger.mrz_states(first, "CELTEST")[0]
        self.ingest(0, "110.3")
        second = self.drain()
        replacement = self.ledger.mrz_states(second, "CELTEST")[0]
        self.assertNotEqual(old["evidence_id"], replacement["evidence_id"])
        retired = self.ledger.read(second, evidence_id=old["evidence_id"])[0]
        self.assertEqual(retired["effect"], "retract")
        self.assertEqual(retired["parent_version_id"], old["version_id"])
        self.assertEqual(self.ledger.mrz_states(first, "CELTEST"), [old])

    def test_reinstatement_and_producer_upgrade_keep_version_lineage(self):
        self.ledger.start_baseline()
        self.activation()
        first = self.drain()
        old = self.ledger.mrz_states(first, "CELTEST")[0]

        def withdrawn(*args, **kwargs):
            replay = replay_symbol(*args, **kwargs)
            return replace(replay, active_mrz=None, transitions=())

        # Emulate an authoritative withdrawal and its subsequent reversal in
        # the writer, without introducing a production correction rule.
        with patch("app.repository.replay_symbol", side_effect=withdrawn):
            self.ingest(5)
        second = self.drain()
        retraction = self.ledger.read(second, evidence_id=old["evidence_id"])[0]
        self.ingest(6)
        third = self.drain()
        reinstated = self.ledger.mrz_states(third, "CELTEST")[0]
        self.assertEqual(retraction["effect"], "retract")
        self.assertEqual(reinstated["effect"], "reinstate")
        self.assertEqual(reinstated["parent_version_id"], retraction["version_id"])
        self.assertEqual(reinstated["digest"], old["digest"])
        self.assertNotEqual(reinstated["version_id"], old["version_id"])
        with patch.object(cel_capture, "PRODUCER_VERSION", "edge-mrz.capture.fixture-upgrade"):
            self.ingest(7)
        upgraded = self.ledger.mrz_states(self.drain(), "CELTEST")[0]
        self.assertEqual(upgraded["evidence_id"], old["evidence_id"])
        self.assertEqual(upgraded["parent_version_id"], reinstated["version_id"])
        self.assertNotEqual(upgraded["producer_version"], old["producer_version"])
        self.assertEqual(self.ledger.mrz_states(first, "CELTEST"), [old])

    def test_ambiguous_cross_lifecycle_change_aborts_without_reparenting(self):
        self.ledger.start_baseline()
        self.activation()
        for index, price in enumerate(("120", "120.2", "120.4", "120.6"), 5):
            self.ingest(index, price)
        checkpoint = self.drain()
        before = self.ledger.mrz_states(checkpoint, "CELTEST")
        with self.assertRaisesRegex(CelIntegrityError, "cross-lifecycle"):
            self.ingest(0, "110.3")
        self.assertEqual(self.scalar("SELECT count(*) FROM observations"), 8)
        self.assertEqual(self.ledger.mrz_states(checkpoint, "CELTEST"), before)
        self.assertIsNone(self.ledger.publish_next())

    def test_ambiguous_provider_origin_aborts_enrollment_of_that_input(self):
        self.ledger.start_baseline()
        first = payload(1, "110", symbol="CELTEST").model_copy(update={"event_id": "ONE:CELTEST|4.3|1"})
        second = payload(2, "110", symbol="CELTEST").model_copy(update={"event_id": "TWO:CELTEST|4.3|2"})
        self.assertTrue(self.repository.ingest(first, Decimal("0.01")).accepted)
        with self.assertRaisesRegex(CelIntegrityError, "Ambiguous canonical instrument origin"):
            self.repository.ingest(second, Decimal("0.01"))
        self.assertEqual(self.scalar("SELECT count(*) FROM observations"), 1)
        self.assertEqual(len(self.ledger.read(self.drain())), 1)

    def test_duplicate_and_concurrent_publish_are_idempotent(self):
        self.ledger.start_baseline()
        with ThreadPoolExecutor(4) as pool:
            outcomes = list(pool.map(lambda _: self.ingest(1), range(4)))
        self.assertEqual(sum(outcome.accepted for outcome in outcomes), 1)
        with ThreadPoolExecutor(4) as pool:
            checkpoints = list(pool.map(lambda _: CanonicalEvidenceLedger(self.url).publish_next(), range(4)))
        self.assertEqual(sum(item is not None for item in checkpoints), 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM cel_publication"), 2)
        self.assertEqual(self.scalar("SELECT count(*) FROM cel_version"), 1)

    def test_concurrent_distinct_ingest_keeps_per_instrument_publication_order(self):
        self.ledger.start_baseline()
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda i: self.ingest(i, symbol=f"CEL{i % 2}"), range(1, 13)))
        self.assertTrue(all(item.accepted for item in results))
        with ThreadPoolExecutor(5) as pool:
            results = list(pool.map(lambda _: CanonicalEvidenceLedger(self.url).publish_next(), range(14)))
        self.assertEqual(sum(item is not None for item in results), 12)
        self.assertTrue(self.scalar(
            """SELECT bool_and(prev_p.publication_no < p.publication_no)
               FROM cel_revision r JOIN cel_revision prev
                 ON prev.epoch_id = r.epoch_id AND prev.instrument_id = r.instrument_id
                AND prev.revision_no = r.prior_revision
               JOIN cel_publication prev_p ON prev_p.capture_id = prev.capture_id
               JOIN cel_publication p ON p.capture_id = r.capture_id"""
        ))

    def test_equal_occurrence_times_are_ordered_by_published_causality(self):
        self.ledger.start_baseline()
        prices = ("110", "110.2", "110.4", "110.6", "120", "120.2", "120.4", "120.6")
        for index, price in enumerate(prices, 1):
            self.ingest(index, price, observed_at=BASE_TIME)
        states = self.ledger.mrz_states(self.drain(), "CELTEST")
        self.assertEqual([state["kind"] for state in states], ["MRZ_ACTIVATED", "MRZ_MIGRATED"])
        self.assertEqual(states[0]["occurred_at"], states[1]["occurred_at"])
        self.assertLess(states[0]["publication_no"], states[1]["publication_no"])
        self.assertEqual(len(self.ledger.mrz_states(Checkpoint(states[0]["epoch_id"], states[0]["publication_no"]),
                                                    "CELTEST")), 1)

    def test_source_and_seal_failure_recover_on_restart(self):
        baseline = self.ledger.start_baseline()
        with patch.object(self.repository, "_sync_near_miss_episodes", side_effect=RuntimeError("source aborted")):
            with self.assertRaisesRegex(RuntimeError, "source aborted"):
                self.ingest(1)
        self.assertEqual(self.scalar("SELECT count(*) FROM observations"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM cel_capture"), 1)
        self.ingest(1)
        self.assertEqual(self.ledger.read(baseline), [])
        self.assertEqual(len(self.ledger.reconcile()["pending"]), 1)

        def fail_after_marker(*args):
            original(*args)
            raise RuntimeError("seal aborted")

        original = cel._seal
        with patch.object(cel, "_seal", side_effect=fail_after_marker):
            with self.assertRaisesRegex(RuntimeError, "seal aborted"):
                CanonicalEvidenceLedger(self.url).publish_next()
        self.assertEqual(self.ledger.current_checkpoint(), baseline)
        recovered = CanonicalEvidenceLedger(self.url).publish_next()
        self.assertIsNone(CanonicalEvidenceLedger(self.url).publish_next())
        self.assertEqual(len(self.ledger.read(recovered)), 1)
        self.assertEqual(self.ledger.read(baseline), [])

    def test_process_exit_before_and_after_source_and_seal_commit(self):
        baseline = self.ledger.start_baseline()
        child = """
import os, sys
from decimal import Decimal
from unittest.mock import patch
from app import cel
from app.repository import EdgeRepository
from tests.test_reconciliation import payload
url = os.environ['CEL_TEST_DATABASE_URL']
repository = EdgeRepository(url)
ledger = cel.CanonicalEvidenceLedger(url)
action = sys.argv[1]
if action == 'source_before':
    with patch.object(repository, '_sync_near_miss_episodes', side_effect=lambda *args, **kwargs: os._exit(22)):
        repository.ingest(payload(1, '110', symbol='CELCRASH'), Decimal('0.01'))
elif action == 'source_after':
    repository.ingest(payload(1, '110', symbol='CELCRASH'), Decimal('0.01'))
elif action == 'seal_before':
    original = cel._seal
    def interrupted(*args):
        original(*args)
        os._exit(22)
    with patch.object(cel, '_seal', side_effect=interrupted):
        ledger.publish_next()
else:
    ledger.publish_next()
os._exit(22)
"""

        def stop(action):
            result = subprocess.run([sys.executable, "-c", child, action], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 22, result.stderr.decode())

        stop("source_before")
        self.assertEqual(self.scalar("SELECT count(*) FROM observations"), 0)
        stop("source_after")
        self.assertEqual(len(self.ledger.reconcile()["pending"]), 1)
        stop("seal_before")
        self.assertEqual(self.ledger.current_checkpoint(), baseline)
        stop("seal_after")
        checkpoint = self.ledger.current_checkpoint()
        self.assertEqual(checkpoint.publication_no, 2)
        self.assertEqual(len(self.ledger.read(checkpoint)), 1)
        self.assertIsNone(self.ledger.publish_next())

    def test_publisher_keeps_invalid_capture_unsealed_with_diagnostic(self):
        first = self.ledger.start_baseline()
        with transaction(self.url) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            capture = open_capture(cursor, writer_epoch(cursor), "reconcile", "incomplete-fixture")
        self.ingest(1)
        completed = self.drain()
        pending = self.ledger.reconcile()["pending"]
        self.assertEqual(completed.publication_no, first.publication_no + 1)
        self.assertEqual(pending[0]["capture_id"], capture.capture_id)
        self.assertEqual(pending[0]["problem"], "capture has no instrument revision")
        self.assertIsNone(self.ledger.publish_next())

    def test_missing_support_in_committed_capture_blocks_only_its_chain(self):
        self.ledger.start_baseline()
        for index in (1, 2, 3):
            self.ingest(index)
        prior = self.drain()
        write_state = cel_capture._write_state

        def omit_formation_edge(cursor, capture, instrument, revision, evidence, lifecycle,
                                previous, occurred_at, state, supports, verification, **kwargs):
            # Simulate a capture bug before the first commit, with a valid source outcome.
            supports = [edge for edge in supports if edge[:2] != ("formation_member", 0)]
            return write_state(cursor, capture, instrument, revision, evidence, lifecycle,
                               previous, occurred_at, state, supports, verification, **kwargs)

        with patch.object(cel_capture, "_write_state", side_effect=omit_formation_edge):
            self.assertTrue(self.ingest(4).accepted)
        self.ingest(5)
        self.ingest(1, symbol="CELINDEPENDENT")
        checkpoint = self.drain()
        pending = self.ledger.reconcile()["pending"]
        self.assertEqual(checkpoint.publication_no, prior.publication_no + 1)
        self.assertTrue(any(item["problem"].startswith("incomplete MRZ formation support") for item in pending))
        self.assertTrue(any(item["problem"] == "waiting for prior instrument revision" for item in pending))
        self.assertEqual(self.ledger.mrz_states(checkpoint, "CELTEST"), [])
        self.assertEqual(len(self.ledger.read(checkpoint, symbol="CELINDEPENDENT")), 1)

    def test_preserves_original_trigger_tick_separately_from_formation_tick(self):
        self.ledger.start_baseline()
        for index, price in enumerate(("110", "110.2", "110.4", "110.6"), 1):
            self.repository.ingest(payload(index, price, symbol="CELTICK"),
                                   Decimal("0.01" if index == 1 else "0.1"))
        checkpoint = self.drain()
        state = self.ledger.mrz_states(checkpoint, "CELTICK")[0]
        trigger = next(edge["support_version_id"] for edge in state["supports"] if edge["role"] == "trigger")
        self.assertEqual(state["payload"]["state"]["instrument_tick"], "0.01")
        self.assertEqual(self.ledger.read(checkpoint, version_id=trigger)[0]["payload"]["observation_price_tick"],
                         Decimal("0.1"))

    def test_cutover_snapshot_queues_writer_and_preserves_legacy_distinction(self):
        self.activation()
        entered = Event()
        proceed = Event()
        original = cel.capture_revision

        def hold_baseline(*args, **kwargs):
            if args[1].origin == "baseline":
                entered.set()
                self.assertTrue(proceed.wait(2))
            return original(*args, **kwargs)

        with patch.object(cel, "capture_revision", side_effect=hold_baseline), ThreadPoolExecutor(2) as pool:
            baseline_task = pool.submit(self.ledger.start_baseline)
            self.assertTrue(entered.wait(2))
            write_task = pool.submit(self.ingest, 5)
            try:
                deadline = monotonic() + 1
                while monotonic() < deadline:
                    if self.scalar("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                                   "AND NOT granted AND classid = 4542548 AND objid = 2)"):
                        break
                    sleep(0.01)
                else:
                    self.fail("Canonical writer did not queue on the cutover fence")
                self.assertFalse(write_task.done())
            finally:
                proceed.set()
            baseline = baseline_task.result(3)
            self.assertTrue(write_task.result(3).accepted)
        self.assertEqual(self.ledger.start_baseline(), baseline)
        before = self.ledger.mrz_states(baseline, "CELTEST")
        self.assertEqual(before[0]["verification"], "partial")
        self.assertEqual(len(self.ledger.read(baseline, kind="OBSERVATION")), 4)
        self.assertEqual(len(self.ledger.read(self.drain(), kind="OBSERVATION")), 5)
        self.assertEqual(self.ledger.mrz_states(self.ledger.current_checkpoint(), "CELTEST"), before)
        self.assertEqual(self.scalar("SELECT count(*) FROM web_push_notifications"), 0)
        with self.assertRaises(KeyError):
            self.ledger.read(Checkpoint(baseline.epoch_id, 999))

    def test_baseline_interruption_rolls_back_and_releases_fence(self):
        self.ingest(1)
        with patch.object(cel, "_seal", side_effect=RuntimeError("cutover aborted")):
            with self.assertRaisesRegex(RuntimeError, "cutover aborted"):
                self.ledger.start_baseline()
        self.assertIsNone(self.ledger.current_checkpoint())
        self.assertEqual(self.scalar("SELECT count(*) FROM cel_capture"), 0)
        self.ingest(2)
        checkpoint = self.ledger.start_baseline()
        self.assertEqual(len(self.ledger.read(checkpoint)), 2)
        self.assertEqual(self.ledger.start_baseline(), checkpoint)

    def test_cutover_lock_wait_is_bounded(self):
        with transaction(self.url) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            writer_epoch(cursor)
            with self.assertRaises(psycopg2.errors.LockNotAvailable):
                self.ledger.start_baseline(timeout_ms=50)
        self.assertIsNotNone(self.ledger.start_baseline())

    def test_guard_and_admin_reconciliation_preserve_published_version(self):
        self.ledger.start_baseline()
        self.activation()
        before = self.drain()
        original = self.ledger.mrz_states(before, "CELTEST")
        with self.assertRaisesRegex(psycopg2.Error, "missing CEL capture"):
            with transaction(self.url) as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE mrz_events SET new_core_mrz_midpoint = 110.01")
        with self.assertRaisesRegex(psycopg2.Error, "observation source is immutable"):
            with transaction(self.url) as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE observations SET observation_price = 155")
        with self.assertRaisesRegex(psycopg2.Error, "append-only"):
            with transaction(self.url) as connection, connection.cursor() as cursor:
                cursor.execute("UPDATE cel_version SET digest = 'forged'")
        # Simulate damage caused by a privileged bypass in the disposable DB.
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL session_replication_role = 'replica'")
            cursor.execute("UPDATE mrz_events SET new_core_mrz_midpoint = 110.01")
        self.assertEqual(self.ledger.reconcile()["source_mismatches"], ["CELTEST"])
        result = DerivedStateReconciler(self.url).apply(["CELTEST"])
        self.assertEqual(result["applied_symbol_count"], 1)
        after = self.drain()
        self.assertEqual(self.ledger.mrz_states(after, "CELTEST"), original)
        self.assertEqual(self.ledger.reconcile()["source_mismatches"], [])
        self.assertEqual(DerivedStateReconciler(self.url).apply(["CELTEST"])["applied_symbol_count"], 0)

    def test_missing_support_rolls_back_canonical_write(self):
        self.ledger.start_baseline()
        for index in (1, 2, 3):
            self.ingest(index)
        with patch("app.cel_capture._observations", return_value={}):
            with self.assertRaisesRegex(CelIntegrityError, "Incomplete canonical MRZ support"):
                self.ingest(4)
        self.assertEqual(self.scalar("SELECT count(*) FROM observations"), 3)
        self.assertEqual(self.scalar("SELECT count(*) FROM active_mrz"), 0)
        self.assertTrue(self.ingest(4).accepted)
        self.assertEqual(len(self.ledger.mrz_states(self.drain(), "CELTEST")), 1)

    def test_promotion_support_and_route_change_count(self):
        self.ledger.start_baseline()
        for index, price in enumerate(NEAR_MISS_PRICES, 1):
            self.ingest(index, price, symbol="MU", route="STR", ipda_low="170", ipda_high="990")
        candidate = self.scalar("SELECT canonical_candidate_identity FROM current_production_near_miss_episodes")
        self.assertIsNotNone(candidate)
        self.repository.promote_current_near_miss("MU", Route.STR, candidate)
        promoted = self.ledger.mrz_states(self.drain(), "MU")[0]
        self.assertIn("promotion", promoted["payload"])
        self.assertEqual(sum(item["role"] == "formation_member" for item in promoted["supports"]), 4)
        self.assertTrue(self.repository.promote_current_near_miss("MU", Route.STR, candidate).duplicate)
        self.activation()
        for index, price in enumerate(("180", "180.2", "180.4", "180.6"), 5):
            self.ingest(index, price, route="STR")
        self.assertEqual(self.scalar("SELECT count(*) FROM mrz_events WHERE symbol = 'CELTEST'"), 3)
        self.assertEqual(len(self.ledger.mrz_states(self.drain(), "CELTEST")), 2)

    def test_rebaseline_preserves_prior_tokens_and_stable_observation_versions(self):
        first = self.ledger.start_baseline()
        self.ingest(1)
        first = self.drain()
        old = self.ledger.read(first)[0]
        self.assertTrue(self.ledger.close_epoch(first.epoch_id))
        second = self.ledger.start_baseline()
        self.assertNotEqual(second.epoch_id, first.epoch_id)
        self.assertEqual(self.ledger.read(second)[0]["version_id"], old["version_id"])
        self.assertEqual(self.ledger.read(first), [old])
