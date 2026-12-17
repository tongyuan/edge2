from __future__ import annotations

import csv
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from psycopg2 import errors
from psycopg2.extras import RealDictCursor

from app.cel import CanonicalEvidenceLedger, Checkpoint, _check_capture
from app.cel_capture import GATE, capture_revision, json_text, open_capture
from app.config import Settings
from app.db import apply_migrations, transaction
from app.repository import EdgeRepository, observation_from_row
from app.validation import ObservationPayload
from scripts import recover_observation_batch as runner
from scripts.recovery_manifest import (
    NAMESPACE, SOURCE_COLUMNS, VERSION, approval_payload, file_hash, load_batch,
    source_entries, verify_approval,
)


def observation(at, price="949.89"):
    ticker = "NASDAQ:DHRQA"
    return {"schema_version": "4.3", "event_id": f"{ticker}|4.3|STR|rejection|{int(at.timestamp() * 1000)}",
            "symbol": "DHRQA", "route": "STR", "observation_type": "rejection", "observation_price": price,
            "ipda_20w_low": "200", "ipda_20w_high": "1020.5882352941176470588235294", "observed_at": at.isoformat()}


def csv_source(payload):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, SOURCE_COLUMNS)
    writer.writeheader()
    writer.writerow({"Description": json.dumps(payload), "Ticker": "NASDAQ:DHRQA, 5m", "Alert ID": "fixture-source",
                     "Name": "EDGE_BOT QA", "Time": payload["observed_at"], "Webhook status":
                     "Webhook delivery failed — 404 Not Found."})
    return stream.getvalue().encode()


def manifest_for(source, event_id, target, now):
    return {"version": VERSION, "batch_id": str(uuid4()), "reason": "Isolated recovery test",
            "audit_period": {"start": (now - timedelta(days=1)).isoformat(), "end": now.isoformat()},
            "target": target, "authorization": "detached-operator-signature",
            "source_sha256": sha256(source).hexdigest(), "events": [p.entry for p in source_entries(source, [event_id])]}


class DhrManifestTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        at = (self.now - timedelta(hours=1)).replace(microsecond=0)
        self.event = observation(at)
        self.source = csv_source(self.event)
        self.target = {"host": "fixture", "database": "dhr_seed", "system_identifier": "111", "release": "1" * 40}
        self.spec = manifest_for(self.source, self.event["event_id"], self.target, self.now)

    def batch(self):
        return load_batch(json_text(self.spec).encode(), self.source)

    def test_original_csv_must_contain_selected_event(self):
        with self.assertRaisesRegex(ValueError, "unique original CSV row"):
            source_entries(self.source, ["invalid-id"])
        with self.assertRaisesRegex(ValueError, "unique"):
            source_entries(self.source, [self.event["event_id"]] * 2)

    def test_malformed_original_and_altered_identity(self):
        self.event["event_id"] = self.event["event_id"].replace("NASDAQ", "NYSE")
        with self.assertRaisesRegex(ValueError, "canonical event identity"):
            source_entries(csv_source(self.event), [self.event["event_id"]])

    def test_payload_checksum_drift(self):
        self.spec["events"][0]["payload_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "Payload checksum"):
            self.batch()

    def test_signature_is_batch_specific(self):
        batch = self.batch()
        plan = {"plan_digest": "c" * 64}
        trial = b'{"status":"passed"}'
        approval = json_text(approval_payload(batch, plan, trial, (self.now + timedelta(hours=1)).isoformat())).encode()
        with TemporaryDirectory() as temp:
            signers, sig = sign(temp, approval)
            verify_approval(batch, plan, trial, approval, sig, signers, "operator", self.now)
            self.spec["reason"] = "Different reason"
            with self.assertRaisesRegex(ValueError, "does not match"):
                verify_approval(self.batch(), plan, trial, approval, sig, signers, "operator", self.now)
            for tamper in (b"", sig.replace(b"SSH SIGNATURE", b"FOO")):
                with self.assertRaisesRegex(ValueError, "signature verification failed"):
                    verify_approval(batch, plan, trial, approval, tamper, signers, "operator", self.now)

    def test_backup_checksum_and_failed_rehearsal_are_blockers(self):
        with TemporaryDirectory() as temp:
            archive = Path(temp) / "backup.dump"
            archive.write_bytes(b"invalid database dump")
            with self.assertRaisesRegex(ValueError, "checksum"):
                runner.verify_archive(archive, "0" * 64, self.target)
            with self.assertRaises(subprocess.CalledProcessError):
                runner.verify_archive(archive, file_hash(archive), self.target)
        with self.assertRaisesRegex(ValueError, "successful rehearsal"):
            runner.verify_rehearsal(self.batch(), {"mode": "production-plan", "status": "ready"}, b'{"status":"failed"}')


def sign(temp, approval):
    key = Path(temp) / "operator"
    allowed = Path(temp) / "allowed"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    allowed.write_text("operator " + key.with_suffix(".pub").read_text())
    doc = Path(temp) / "approval"
    doc.write_bytes(approval)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(doc)],
                   check=True, capture_output=True)
    return allowed, doc.with_suffix(".sig").read_bytes()


class DhrDatabaseTests(unittest.TestCase):
    def test_schema_032_atomic_stdev_recovery_boundary(self):
        dsn = os.getenv("DHR_TEST_SCHEMA_DSN")
        if not dsn:
            self.skipTest("A new disposable socket-only DHR schema test database is required")
        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            runner.assert_isolated(cursor, {"system_identifier": ""}, dsn)
            cursor.execute("SELECT to_regclass('observations') AS observations")
            self.assertIsNone(cursor.fetchone()["observations"], "Use a new empty schema test database")
        apply_migrations(dsn)
        ledger = CanonicalEvidenceLedger(dsn)
        baseline = ledger.start_baseline()
        repo = EdgeRepository(dsn)
        at = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)

        def stage_observation(cursor, symbol, origin, key):
            payload = observation(at)
            payload["symbol"] = symbol
            payload["event_id"] = payload["event_id"].replace("DHRQA", symbol)
            event = ObservationPayload.model_validate(payload)
            capture = open_capture(cursor, baseline.epoch_id, origin, key)
            outcome = repo._ingest(event, event.price_tick({}), connection=cursor.connection, historical_recovery=True)
            self.assertTrue(outcome.accepted)
            cursor.execute("SELECT * FROM observations WHERE event_id=%s", (event.event_id,))
            stored = observation_from_row(cursor.fetchone())
            capture_revision(cursor, capture, symbol, (stored,), outcome.replay, None,
                             recovered_observation_ids=(event.event_id,))
            return event.event_id, capture.capture_id

        def insert_receipt(cursor, event_id, capture_id):
            # Insert directly so a refusal can only come from PostgreSQL, not DHR planning.
            cursor.execute("""INSERT INTO stdev_observation_receipt
                              (event_id, source_hash, source_json, methodology, observation_price,
                               observed_at, received_at, timeframes, capture_id)
                              SELECT event_id, 'schema-test', '{}', 'schema-test', observation_price,
                               observed_at, received_at, '{"D":{},"W":{}}', %s
                              FROM observations WHERE event_id=%s""", (capture_id, event_id))
            self.assertEqual(cursor.rowcount, 1)

        for symbol, key in (("DHRQA", "dhr:schema-test"), ("DHRQA", "cat-recovery:" + "1" * 64),
                            ("CAT", "dhr:schema-test")):
            with self.subTest(symbol=symbol, key=key):
                with self.assertRaises(errors.RaiseException) as failure:
                    with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                        event_id, capture_id = stage_observation(cursor, symbol, "late", key)
                        insert_receipt(cursor, event_id, capture_id)
                self.assertIn("STDEV receipt must be staged with its capture", failure.exception.diag.message_primary)
                self.assertIn("stdev_freeze_capture_membership", failure.exception.diag.context)

        with self.assertRaises(errors.UniqueViolation) as failure:
            with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                stage_observation(cursor, "DHRQA", "late", "dhr:two-captures")
                open_capture(cursor, baseline.epoch_id, "stdev", "stdev:same-transaction")
        self.assertEqual(failure.exception.diag.constraint_name, "cel_capture_epoch_id_source_xid_key")

        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            self.assertEqual(runner.select_events(cursor, [event_id]), {})
            cursor.execute("SELECT count(*) AS count FROM cel_capture")
            self.assertEqual(cursor.fetchone()["count"], 1, "Only the original baseline capture survives")
            cursor.execute("SELECT count(*) AS count FROM stdev_observation_receipt")
            self.assertEqual(cursor.fetchone()["count"], 0)
            event_id, capture_id = stage_observation(cursor, "DHRQA", "stdev", "stdev:combined")
            insert_receipt(cursor, event_id, capture_id)
            self.assertEqual(_check_capture(cursor, capture_id, origin="stdev"),
                             "STDEV capture cannot carry instrument revisions")
            conn.rollback()

        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cat_id, cat_capture = stage_observation(cursor, "CAT", "late", "cat-recovery:" + "2" * 64)
            insert_receipt(cursor, cat_id, cat_capture)
        self.assertEqual(ledger.publish_next().publication_no, baseline.publication_no + 1)

        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            event_id, _ = stage_observation(cursor, "DHRQA", "late", "dhr:observation-only")
        with transaction(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            receipt_capture = open_capture(cursor, baseline.epoch_id, "stdev", "stdev:separate")
            insert_receipt(cursor, event_id, receipt_capture.capture_id)
            self.assertEqual(_check_capture(cursor, receipt_capture.capture_id, origin="stdev"),
                             "STDEV capture has no sealed source observation")
        observation_seal = ledger.publish_next()
        receipt_seal = ledger.publish_next()
        self.assertEqual(receipt_seal.publication_no, observation_seal.publication_no + 1)

    def test_restore_approval_write_rollback_and_reconciliation(self):
        seed_dsn = os.getenv("DHR_TEST_SOURCE_DSN")
        trial_dsn = os.getenv("DHR_TEST_RESTORE_DSN")
        if not seed_dsn or not trial_dsn:
            self.skipTest("Two disposable socket-only DHR test databases are required")
        settings = Settings("test", seed_dsn, None, False, {}, 32768, "CRITICAL")
        with transaction(seed_dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            seed_identity = runner.assert_isolated(cursor, {"system_identifier": ""}, seed_dsn)
            cursor.execute("SELECT to_regclass('observations') AS observations")
            self.assertIsNone(cursor.fetchone()["observations"], "Use a new empty seed database")
        apply_migrations(seed_dsn)
        now = datetime.now(timezone.utc)
        at = (now - timedelta(hours=1)).replace(microsecond=0)
        for i in range(3):
            base = ObservationPayload.model_validate(observation(at + timedelta(seconds=i), "941.52"))
            EdgeRepository(seed_dsn).ingest(base, base.price_tick({}))
        with transaction(seed_dsn) as conn, conn.cursor() as cursor:
            cursor.execute("INSERT INTO saved_symbol_groups (name, member_symbols) VALUES ('DHR QA', ARRAY['DHRQA'])")
        ledger = CanonicalEvidenceLedger(seed_dsn)
        baseline = ledger.start_baseline()
        ledger.enable_pivot_journal()
        ledger.enable_mss_opportunities()
        old_versions = ledger.read(baseline, symbol="DHRQA")
        self.assertEqual(len(old_versions), 3)

        event = observation(at + timedelta(seconds=3))
        source = csv_source(event)
        target = {"host": "fixture", "database": seed_identity["database"],
                  "system_identifier": seed_identity["system_identifier"], "release": "1" * 40}
        spec = manifest_for(source, event["event_id"], target, now)
        batch = load_batch(json_text(spec).encode(), source)
        with transaction(seed_dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            plan = {**runner.plan_batch(cursor, batch, settings), "mode": "production-plan"}
            self.assertEqual(plan["status"], "ready")
            with self.assertRaisesRegex(ValueError, "separate, socket-only"):
                runner.assert_isolated(cursor, target, seed_dsn)
            with self.assertRaisesRegex(ValueError, "not the authoritative"):
                runner.production_identity(cursor, settings, target)

        with TemporaryDirectory() as temp:
            archive = Path(temp) / "seed.dump"
            subprocess.run(["pg_dump", "-Fc", "-f", str(archive), seed_dsn], capture_output=True, check=True,
                           env={**os.environ, "TZ": "UTC"})
            trial_settings = replace(settings, database_url=trial_dsn)
            trial = runner.rehearse(trial_settings, batch, archive, file_hash(archive), plan)
            report = json_text(trial).encode()
            self.assertEqual(trial["status"], "passed")
            self.assertEqual(trial["evidence"]["observations"]["added"], 1)
            self.assertEqual(trial["evidence"]["cel_publication"]["added"], 1)
            self.assertEqual(trial["evidence"]["web_push_notifications"]["added"], 0)
            self.assertEqual(trial["evidence"]["web_push_delivery_attempts"]["added"], 0)
            self.assertEqual(trial["evidence"]["current_production_near_miss_episodes"]["added"], 1)
            self.assertEqual(set(trial["intelligence"]["after"]["structure_breadth"]), {"24H", "5D", "20D"})
            self.assertEqual(trial["intelligence"]["after"]["mss_and_current_opportunities"]["24H"]["groups"][0]
                             ["member_count"], 1)
            self.assertEqual(runner.verify(trial_settings, batch, True)["status"], "sealed")

            approval = json_text(approval_payload(batch, plan, report, (now + timedelta(hours=1)).isoformat())).encode()
            allowed, sig = sign(temp, approval)
            policy = {"allowed_signers": str(allowed), "principal": "operator"}
            with patch.object(runner, "production_identity", return_value=policy), patch.object(
                runner, "protected_file", side_effect=lambda path: path
            ):
                args = (settings, batch, plan, report, approval, sig, archive)
                with self.assertRaisesRegex(ValueError, "signature"):
                    runner.execute(*args[:-2], b"", archive)
                with transaction(seed_dsn) as conn, conn.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock_shared(%s,%s)", GATE)
                    with self.assertRaisesRegex(ValueError, "writes or another recovery"):
                        runner.execute(*args)

                with patch.object(runner, "capture_revision", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        runner.execute(*args)
                self.assertEqual(runner.verify(settings, batch, False)["status"], "uncommitted")

                original = EdgeRepository._ingest

                def unexpected(repo, *args, **kwargs):
                    outcome = original(repo, *args, **kwargs)
                    with kwargs["connection"].cursor() as cursor:
                        cursor.execute("UPDATE observations SET received_at = received_at + interval '1 second' "
                                       "WHERE event_id <> %s", (event["event_id"],))
                    return outcome

                with patch.object(EdgeRepository, "_ingest", unexpected):
                    with self.assertRaisesRegex(ValueError, "Existing evidence changed in observations"):
                        runner.execute(*args)
                self.assertEqual(runner.verify(settings, batch, False)["status"], "uncommitted")

                with transaction(seed_dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute("""INSERT INTO ingestion_rejections
                                      (event_id,reason_code,diagnostics,payload_fingerprint,sanitized_payload)
                                      VALUES (%s,'fixture','{}','dhr-fixture','{}')""", batch.ids)
                    self.assertIn("existing_rejection", runner.plan_batch(cursor, batch, settings)["blockers"][batch.ids[0]])
                    conn.rollback()
                applied = runner.execute(*args)
                self.assertEqual(applied["status"], "awaiting-managed-publication")
                self.assertEqual(runner.execute(*args)["mode"], "no-op")
                published = ledger.publish_next()
                self.assertEqual(runner.verify(settings, batch, False)["status"], "sealed")

                self.assertEqual(ledger.read(baseline, symbol="DHRQA"), old_versions)
                sealed_records = ledger.read(Checkpoint(published.epoch_id, published.publication_no), symbol="DHRQA")
                self.assertEqual(len(sealed_records), 4)
                self.assertEqual(applied["observations"][batch.ids[0]]["occurred_at"], at + timedelta(seconds=3))
                self.assertGreater(applied["observations"][batch.ids[0]]["received_at"], now)
                with transaction(seed_dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                    self.assertEqual(runner.plan_batch(cursor, batch, settings)["blockers"][batch.ids[0]], ["already_present"])
