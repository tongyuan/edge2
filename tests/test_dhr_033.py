"""DHR-1C integration on an expressly disposable PostgreSQL 16 database."""
from __future__ import annotations

import csv
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2 import Error
from psycopg2.extensions import make_dsn
from psycopg2.extras import RealDictCursor

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.cel_opportunities import OpportunityEvidence
from app.cel_capture import GATE, CelIntegrityError, json_text, open_capture
from app.config import Settings
from app.db import apply_migrations, transaction
from app.notifications import NotificationPreferencesPayload, NotificationRepository
from app.reconciliation import DerivedStateReconciler, ReconciliationError
from app.repository import EdgeRepository
from app.stdev_evidence import StdevEvidenceRepository
from app.validation import ObservationPayload
from scripts import dhr_recovery as runner
from scripts.recovery_manifest import VERSION, approval_payload, load_batch, source_entries
from tests.test_cel_opportunities import BEARISH, BULLISH
from tests.test_dhr_recovery import sign
from tests.test_reconciliation import payload


def packet(symbol, at, price, enriched=False):
    ticker = f"NASDAQ:{symbol}"
    body = {"schema_version": "4.3", "event_id": f"{ticker}|4.3|BTD|reclaim|{int(at.timestamp() * 1000)}",
            "symbol": symbol, "route": "BTD", "observation_type": "reclaim", "observation_price": str(price),
            "ipda_20w_low": "100", "ipda_20w_high": "600", "observed_at": at.isoformat()}
    if enriched:
        item = {"reference_close_ms": int(at.timestamp() * 1000) - 3_600_000, "eqm": int(price) + 4,
                "sd": 2, "z": -2, "zone": "-3SD_TO_-2SD"}
        body["htf_sd"] = {"version": "1.0", "reference_policy": "LAST_CONFIRMED",
                          "daily": {**item, "timeframe": "D"}, "weekly": {**item, "timeframe": "W"}}
    return body


class DhrVerificationAuditTests(unittest.TestCase):
    def test_integrity_hold_receipts_are_separate_and_owner_only(self):
        with TemporaryDirectory() as directory:
            audit = Path(directory)
            batch_id, capture_id = uuid4(), uuid4()
            hold = runner.VerificationHold("fixture-check", capture_id)
            for _ in range(2):
                receipt = runner.write_hold(audit, str(batch_id), hold)
                self.assertEqual(receipt["status"], "integrity_hold")
                self.assertEqual(receipt["capture_id"], str(capture_id))
            files = list(audit.glob(f"{batch_id}.{capture_id}.*.hold.json"))
            self.assertEqual(len(files), 2)
            self.assertTrue(all(file.stat().st_mode & 0o777 == 0o600 for file in files))


class Dhr033Integration(unittest.TestCase):
    def test_role_separated_atomic_batch_and_decision_witness(self):
        dsn = os.environ.get("DHR_033_TEST_DSN")
        if not dsn:
            self.skipTest("DHR_033_TEST_DSN must name a new socket-only PostgreSQL 16 fixture")
        owner = Settings("test", dsn, None, False, {}, 32768, "CRITICAL")
        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            runner.assert_isolated(cursor, {"system_identifier": ""}, dsn)
            cursor.execute("SHOW server_version_num")
            self.assertTrue(cursor.fetchone()["server_version_num"].startswith("16"))
            cursor.execute("SELECT to_regclass('observations') AS existing")
            self.assertIsNone(cursor.fetchone()["existing"], "Use a fresh test database")
            target = {**runner.identity(cursor), "host": "isolated-pg16", "release": "a" * 40}
            target = {key: target[key] for key in ("host", "database", "system_identifier", "release")}
        apply_migrations(dsn)
        with transaction(dsn) as conn, conn.cursor() as cursor:
            cursor.execute("ALTER TABLE cel_capture VALIDATE CONSTRAINT cel_capture_origin_check")

        def service(role, database=dsn):
            return replace(owner, database_url=make_dsn(database, user=f"dhr_fixture_{role}"))

        at = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0)
        symbol = "DHR033QA"
        repo = EdgeRepository(dsn)
        ledger = CanonicalEvidenceLedger(dsn)
        ledger.start_baseline()
        ledger.enable_pivot_journal()
        ledger.enable_mss_opportunities()
        prices = {**dict(enumerate(("110", "110.2", "110.4", "110.6"), 1)),
                  **{index: str(125 + 2 * (index - 5)) for index in range(5, 26) if index != 20},
                  **dict(enumerate(("190", "190.2", "190.4", "190.6"), 26))}
        for index, price in sorted(prices.items()):
            base = ObservationPayload.model_validate(packet(symbol, at + timedelta(seconds=index), price))
            repo.ingest(base, base.price_tick({}))
        while ledger.publish_next():
            pass
        with transaction(dsn) as conn, conn.cursor() as cursor:
            cursor.execute("INSERT INTO saved_symbol_groups (name, member_symbols) VALUES ('DHR QA', %s::text[])", ([symbol],))
        client = TestClient(create_app(replace(owner, cel_replay_enabled=True)))
        workspace = f"/api/symbols/{symbol}/live-workspace"
        radar = "/api/group-radar"
        normal_stdev = packet("DHRLIVEDEV", at, 150, enriched=True)
        response = client.post("/webhook/tradingview", json=normal_stdev)
        self.assertEqual(response.status_code, 201, response.text)
        while ledger.publish_next():
            pass
        self.assertEqual(StdevEvidenceRepository(dsn).read(normal_stdev["event_id"],
                         checkpoint=ledger.current_checkpoint())["effective"]["D"]["status"], "VALID")
        def prospective_block(instrument, index, price, *, live=False):
            for slot in range(1, 5):
                observation = payload(index * 4 + slot, str(Decimal(price) + Decimal(slot) / 10),
                                      symbol=instrument, ipda_high="1000")
                if live:
                    observation = observation.model_copy(update={"observed_at": datetime.now(timezone.utc)})
                self.assertTrue(repo.ingest(observation, observation.price_tick({})).accepted)
            while ledger.publish_next():
                pass

        for instrument, levels in (("DHRBUY", (*BULLISH, 148)), ("DHRSELL", (*BEARISH, 112)),
                                   ("DHRFUTURE", BEARISH)):
            for index, price in enumerate(levels):
                prospective_block(instrument, index, price)
        before = ledger.current_checkpoint()
        def stable_history(checkpoint, instrument):
            view = OpportunityEvidence(ledger, checkpoint).symbol(instrument)
            return (view["mss_history"], [
                {key: value for key, value in row.items() if key not in {"age_seconds", "seconds_since_latest_refresh"}}
                for row in view["opportunity_history"]
            ])

        lifecycle = {}
        for instrument, direction in (("DHRBUY", "BUY"), ("DHRSELL", "SELL")):
            view = OpportunityEvidence(ledger, before).symbol(instrument)
            self.assertEqual(view["current_opportunity"]["direction"], direction)
            lifecycle[instrument] = stable_history(before, instrument)

        original = ledger.mrz_states(before, symbol)
        native = repo.audit_events(symbol)
        inbox = NotificationRepository(dsn)
        inbox.reconcile_notifiable_events()
        originals = [packet(symbol, at + timedelta(seconds=index), price, True)
                     for index, price in [(20, 155), (30, 230)]]
        def fixture_batch(bodies):
            export = io.StringIO()
            writer = csv.DictWriter(export, ["Description", "Ticker", "Alert ID", "Name", "Time", "Webhook status"])
            writer.writeheader()
            for body in bodies:
                writer.writerow({"Description": json.dumps(body), "Ticker": body["event_id"].split("|")[0],
                                 "Alert ID": "synthetic", "Name": "EDGE_BOT QA", "Time": body["observed_at"],
                                 "Webhook status": "Webhook delivery failed — 404 Not Found"})
            source = export.getvalue().encode()
            event_ids = [body["event_id"] for body in bodies]
            spec = {"version": VERSION, "batch_id": str(uuid4()), "reason": "Synthetic DHR-1C fixture",
                    "audit_period": {"start": (at - timedelta(minutes=1)).isoformat(),
                                     "end": (at + timedelta(minutes=1)).isoformat()},
                    "target": target, "authorization": "detached-operator-signature",
                    "source_sha256": sha256(source).hexdigest(),
                    "events": [p.entry for p in source_entries(source, event_ids)]}
            return load_batch(json_text(spec).encode(), source)

        ids = [body["event_id"] for body in originals]
        batch = fixture_batch(originals)
        class_c = fixture_batch([packet(symbol, at + timedelta(seconds=offset), price)
                                 for offset, price in ((.1, "111"), (.2, "111.1"), (.3, "111.2"), (.4, "111.3"))])
        self.assertEqual(runner.read_plan(owner, class_c)["impact"][symbol]["class"], "C")
        class_d = fixture_batch([packet(symbol, at + timedelta(seconds=5), "226")])
        with self.assertRaisesRegex(ValueError, "Class D"):
            runner.read_plan(owner, class_d)
        plan = runner.read_plan(owner, batch)
        self.assertEqual(plan["status"], "ready", plan["impact"])
        self.assertEqual([item["reconciliation_class"] for item in plan["items"]], ["B", "A"])
        pin, = plan["items"][0]["decision_diffs"]
        self.assertEqual(len(pin["before_event_ids"]), 20)
        self.assertEqual(sum(edge["role"] == "formation_member" for edge in original[-1]["supports"]), 4)
        self.assertEqual(pin["original_version_id"], original[-1]["version_id"])
        with TemporaryDirectory() as temp:
            trial_dsn = os.environ.get("DHR_033_REHEARSAL_DSN")
            self.assertTrue(trial_dsn, "Supply a second isolated PostgreSQL 16 cluster for the rehearsal")
            archive = Path(temp) / "fixture.dump"
            subprocess.run(["pg_dump", "-Fc", "-f", str(archive), dsn], check=True, env={**os.environ, "TZ": "UTC"})
            backup_sha = sha256(archive.read_bytes()).hexdigest()
            subprocess.run(["pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
                            "--dbname", trial_dsn, str(archive)], check=True)
            trial = runner.local_rehearsal(replace(owner, database_url=trial_dsn), service("authorizer", trial_dsn),
                                          service("writer", trial_dsn), service("verifier", trial_dsn),
                                          batch, plan, archive, backup_sha)
            rehearsal = json_text(trial).encode()
            approval = json_text(approval_payload(batch, plan, rehearsal,
                                 (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())).encode()
            signers, signature = sign(temp, approval)
            with self.assertRaisesRegex(ValueError, "signature"):
                runner.register(service("authorizer"), batch, plan, rehearsal, approval, b"bad",
                                signers, "operator", backup_sha)
            changed = {**plan, "items": [{**plan["items"][0], "decision_diffs": []}, *plan["items"][1:]]}
            with self.assertRaisesRegex(ValueError, "reviewed digest"):
                runner.register(service("authorizer"), batch, changed, rehearsal, approval, signature,
                                signers, "operator", backup_sha)
            runner.register(service("authorizer"), batch, plan, rehearsal, approval, signature,
                            signers, "operator", backup_sha)
        with self.assertRaises(Error):
            runner.execute(owner, batch, plan)
        with transaction(dsn) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock_shared(%s,%s)", GATE)
            with self.assertRaisesRegex(ValueError, "writes or another recovery"):
                runner.execute(service("writer"), batch, plan)
        denied = (
            ("writer", "INSERT INTO cel_capture(epoch_id,origin,operation_key) VALUES (%s,'reconcile','invalid')", (plan["epoch"],)),
            ("reader", "DELETE FROM dhr.approved_batch", ()),
            ("authorizer", "UPDATE dhr.approved_batch SET expires_at=clock_timestamp()", ()),
            ("authorizer", "INSERT INTO web_push_notifications DEFAULT VALUES", ()),
            ("verifier", "INSERT INTO dhr.verified_batch(batch_id,epoch_id,publication_no,verification_sha256) VALUES (%s,%s,%s,%s)",
             (batch.manifest["batch_id"], plan["epoch"], plan["checkpoint"], bytes(32))),
        )
        for role, sql, params in denied:
            with self.subTest(role=role), self.assertRaises(Error):
                with transaction(service(role).database_url) as conn, conn.cursor() as cursor:
                    cursor.execute(sql, params)

        for barrier in ("allocated", "observation", "revision", "receipt"):
            def abort(stage):
                if stage == barrier:
                    raise RuntimeError(stage)
            with self.subTest(barrier=barrier), self.assertRaisesRegex(RuntimeError, barrier):
                runner.execute(service("writer"), batch, plan, interrupt=abort)
            with transaction(dsn) as conn, conn.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM observations WHERE event_id=ANY(%s)", (ids,))
                self.assertEqual(cursor.fetchone()[0], 0)
        for missing in ("insert_observation", "stage_observation_revision", "insert_receipt"):
            with self.subTest(missing=missing), patch.object(runner, missing), patch.object(runner, "check_recovery_capture", return_value=None):
                with self.assertRaises(Error):
                    runner.execute(service("writer"), batch, plan)

        # Direct writer transaction tests the deferred SQL gate, without invoking precommit validation.
        with self.assertRaisesRegex(Error, "Incomplete DHR"):
            with transaction(service("writer").database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                runner.assert_fence(cursor)
                cap = open_capture(cursor, plan["epoch"], "recovery", f"dhr:{batch.manifest['batch_id']}")
                cursor.execute("INSERT INTO dhr.committed_batch(batch_id,capture_id) VALUES (%s,%s)",
                               (batch.manifest["batch_id"], cap.capture_id))
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        with self.assertRaisesRegex(Error, "approved capture membership"):
            with transaction(service("writer").database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                runner.assert_fence(cursor)
                cap = open_capture(cursor, plan["epoch"], "recovery", f"dhr:{batch.manifest['batch_id']}")
                cursor.execute("INSERT INTO dhr.committed_batch(batch_id,capture_id) VALUES (%s,%s) RETURNING recovered_at",
                               (batch.manifest["batch_id"], cap.capture_id))
                recovered_at = cursor.fetchone()["recovered_at"]
                runner.insert_observation(cursor, class_c.packets[0], {}, recovered_at)

        pending = runner.execute(service("writer"), batch, plan)
        self.assertEqual(pending["status"], "committed_awaiting_seal")
        self.assertEqual(runner.execute(service("writer"), batch, plan), pending)
        self.assertEqual(runner.verify(service("verifier"), batch, plan)["status"], "committed_awaiting_seal")
        self.assertFalse(set(ids) & {item.event_id for item in repo.schema_43_observations()})
        evidence = StdevEvidenceRepository(dsn)
        self.assertEqual(evidence.read(ids[0])["receipts"], [])
        self.assertEqual(inbox.reconcile_notifiable_events(), [])
        for path in (workspace, radar):
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(all(key not in response.text for key in ids))
        with self.assertRaisesRegex(CelIntegrityError, "committed recovery"):
            ledger.close_epoch(before.epoch_id)
        with patch("app.dhr_capture.check_recovery_capture", return_value="injected independent digest failure"):
            self.assertIsNone(ledger.publish_next())
        forward = ObservationPayload.model_validate(packet(symbol, at + timedelta(seconds=31), "191"))
        future_result = repo.ingest(forward, forward.price_tick({}))
        self.assertTrue(future_result.accepted)
        self.assertFalse(future_result.reconciliation_hold)
        self.assertTrue(all(key not in client.get(workspace).text for key in ids))
        # Publish in a separate process, with no in-memory state from the writer.
        result = subprocess.run(
            [sys.executable, "-c", "import os; from app.cel import CanonicalEvidenceLedger; "
             "print(CanonicalEvidenceLedger(os.environ['DHR_033_TEST_DSN']).publish_next().token)"],
            check=True, capture_output=True, text=True,
        )
        ledger = CanonicalEvidenceLedger(dsn)
        after = ledger.current_checkpoint()
        self.assertEqual(result.stdout.strip(), after.token)
        for instrument, expected in lifecycle.items():
            self.assertEqual(stable_history(after, instrument), expected)

        self.assertEqual(after.publication_no, before.publication_no + 1)
        self.assertEqual(set(ids) & {item.event_id for item in repo.schema_43_observations()}, set(ids))
        self.assertEqual(evidence.read(ids[0], checkpoint=before)["receipts"], [])
        self.assertEqual(evidence.read(ids[0], checkpoint=after)["effective"]["W"]["status"], "VALID")
        self.assertTrue(all(key in client.get(workspace).text for key in ids))
        with patch.object(runner, "check_recovery_capture", return_value="injected independent verification failure"):
            with self.assertRaisesRegex(ValueError, "Integrity hold"):
                runner.verify(service("verifier"), batch, plan)
        self.assertEqual(runner.execute(service("writer"), batch, plan)["status"], "sealed_awaiting_verification")
        self.assertEqual(runner.verify(service("verifier"), batch, plan)["status"], "verified_complete")
        self.assertEqual(repo.audit_events(symbol), native)
        self.assertEqual(ledger.mrz_states(after, symbol), original)
        while ledger.publish_next():
            pass
        self.assertEqual(ledger.mrz_states(ledger.current_checkpoint(), symbol), original)
        transitions = []
        for attempt in range(3):
            stale_batch = fixture_batch([packet(symbol, at + timedelta(seconds=32 + attempt), "191")])
            stale_plan = runner.read_plan(owner, stale_batch)
            self.assertEqual(stale_plan["status"], "ready")
            # The actual signed restore was already exercised. Seed independent
            # pending registrations here to measure only head-invalidation behaviour.
            registration = json_text({"expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                                      "trial": attempt}).encode()
            with transaction(service("authorizer").database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                runner._register(cursor, stale_batch, stale_plan, registration, registration, registration,
                                 "isolated-contention-fixture", backup_sha)
            live = ObservationPayload.model_validate(packet("DHR033LIVE", at + timedelta(seconds=40 + attempt), "195"))
            self.assertTrue(repo.ingest(live, live.price_tick({})).accepted)
            with self.assertRaisesRegex(ValueError, "without pending captures"):
                runner.execute(service("writer"), stale_batch, stale_plan)
            head = ledger.publish_next()
            self.assertEqual(head.publication_no, stale_plan["checkpoint"] + 1)
            with self.assertRaisesRegex(ValueError, "Recovery baseline changed"):
                runner.execute(service("writer"), stale_batch, stale_plan)
            transitions.append(head.publication_no)
        self.assertEqual(len(transitions), 3)
        conflict = fixture_batch([originals[0]])
        with self.assertRaisesRegex(ValueError, "Class D"):
            runner.read_plan(owner, conflict)
        for index, price in ((32, "191"), (19.5, "160")):
            update = ObservationPayload.model_validate(packet(symbol, at + timedelta(seconds=index), price))
            result = repo.ingest(update, update.price_tick({}))
            self.assertTrue(result.accepted)
            self.assertEqual(result.reconciliation_hold, index == 19.5)
            while ledger.publish_next():
                pass
            self.assertEqual(ledger.mrz_states(ledger.current_checkpoint(), symbol)[-1]["version_id"],
                             original[-1]["version_id"])
        inbound = ObservationPayload.model_validate({k: v for k, v in originals[0].items() if k != "htf_sd"})
        self.assertTrue(repo.ingest(inbound, inbound.price_tick({})).recovered_source)
        self.assertEqual(ledger.mrz_states(before, symbol), original)
        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""SELECT o.observed_at,o.received_at,c.operation_key FROM public.observations o
                               JOIN cel_version v ON v.observation_event_id=o.event_id
                               JOIN cel_revision r USING(epoch_id,instrument_id,revision_no)
                               JOIN cel_capture c USING(capture_id) WHERE o.event_id=%s""", (update.event_id,))
            held = cursor.fetchone()
            self.assertEqual(held["observed_at"], update.observed_at)
            self.assertGreater(held["received_at"], held["observed_at"])
            self.assertEqual(held["operation_key"], f"dhr-hold:{update.event_id}")
        self.assertEqual(inbox.reconcile_mss_notifications(), [])
        reconciler = DerivedStateReconciler(dsn)
        issue = reconciler.dry_run([symbol])["symbols"][0]
        self.assertTrue(issue["recovery_reconciliation_hold"])
        with self.assertRaises(ReconciliationError):
            reconciler.apply([symbol])
        prefs = inbox.update_notification_preferences(NotificationPreferencesPayload(
            alert_scope="ALL_SYMBOLS", activation_enabled=False, migration_enabled=False,
            near_miss_enabled=False, pressure_enabled=False, structural_development_enabled=False,
            mss_enabled=True,
        ))
        self.assertFalse(prefs["stdev_enabled"])
        prospective_block("DHRFUTURE", 6, 112, live=True)
        # Schema 034+ records prospective MSS eligibility transactionally
        # during the forward publication; the legacy sweep must stay idle.
        self.assertEqual(inbox.reconcile_mss_notifications(), [])
        matches = [row for row in inbox.inbox()["items"] if row["event_type"] == "MSS"]
        self.assertEqual([row["symbol"] for row in matches], ["DHRFUTURE"])
        for instrument, expected in lifecycle.items():
            self.assertEqual(stable_history(before, instrument), expected)
        self.assertTrue(ledger.close_epoch(after.epoch_id))
        rebased = CanonicalEvidenceLedger(dsn).start_baseline(timeout_ms=30_000)
        retained = ledger.mrz_states(rebased, symbol)
        self.assertEqual([(row["version_id"], row["digest"], row["supports"]) for row in original],
                         [(row["version_id"], row["digest"], row["supports"]) for row in retained])
        self.assertEqual(evidence.read(ids[0], checkpoint=rebased)["effective"]["W"]["status"], "VALID")
        recovered, = [row for row in ledger.read(rebased, symbol=symbol) if row["observation_event_id"] == ids[0]]
        self.assertEqual(recovered["capture_origin"], "recovery")
        first, = [row for row in ledger.read(after, symbol=symbol) if row["observation_event_id"] == ids[0]]
        self.assertEqual(recovered["version_id"], first["version_id"])
        self.assertEqual(recovered["payload"]["received_at"], first["payload"]["received_at"])
        self.assertEqual(inbox.reconcile_mss_notifications(), [])
