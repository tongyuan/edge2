from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.config import Settings
from app.db import apply_migrations, transaction
from app.stdev_evidence import StdevEvidenceRepository, validate_evidence, zone_for
from app.validation import ObservationPayload
from tests.db_support import clean
from tests.test_api import webhook_payload


FIXTURE = Path(__file__).parent / "fixtures" / "stdev_cat_recovered.json"
NOW = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
REFERENCE_MS = int(NOW.timestamp() * 1000)


def evidence_record(timeframe="D", **updates):
    return {"timeframe": timeframe, "reference_close_ms": REFERENCE_MS, "eqm": 108,
            "sd": 2, "z": 1, "zone": "+1SD_TO_+2SD", **updates}


def envelope(**updates):
    return {"version": "1.0", "reference_policy": "LAST_CONFIRMED", "daily": evidence_record(), **updates}


def fixture_rows():
    return json.loads(FIXTURE.read_text())


class StdevArithmeticTests(unittest.TestCase):
    def test_every_boundary_and_both_adjacent_intervals(self):
        expected = [
            ("-4SD_OR_LESS", "-4SD_OR_LESS", "-4SD_TO_-3SD"),
            ("-4SD_TO_-3SD", "-4SD_TO_-3SD", "-3SD_TO_-2SD"),
            ("-3SD_TO_-2SD", "-3SD_TO_-2SD", "-2SD_TO_-1SD"),
            ("-2SD_TO_-1SD", "-2SD_TO_-1SD", "-1SD_TO_EQM"),
            ("-1SD_TO_EQM", "EQM_TO_+1SD", "EQM_TO_+1SD"),
            ("EQM_TO_+1SD", "+1SD_TO_+2SD", "+1SD_TO_+2SD"),
            ("+1SD_TO_+2SD", "+2SD_TO_+3SD", "+2SD_TO_+3SD"),
            ("+2SD_TO_+3SD", "+3SD_TO_+4SD", "+3SD_TO_+4SD"),
            ("+3SD_TO_+4SD", "+4SD_OR_MORE", "+4SD_OR_MORE"),
        ]
        epsilon = Decimal("0.00000000001")
        for boundary, zones in zip(range(-4, 5), expected, strict=True):
            self.assertEqual(tuple(zone_for(Decimal(boundary) + offset)
                                   for offset in (-epsilon, 0, epsilon)), zones)

    def test_low_price_precision_and_rounding_ambiguity(self):
        low_tick = evidence_record(eqm=Decimal("0.000000000021234567"),
                                   sd=Decimal("0.000000000001000000"),
                                   z=Decimal("1.500000000000"), zone="+1SD_TO_+2SD")
        result = validate_evidence(envelope(daily=low_tick), NOW, Decimal("0.000000000022734567"))
        self.assertEqual(result["D"]["status"], "VALID")
        self.assertEqual(result["D"]["validated_zone"], "+1SD_TO_+2SD")
        near = evidence_record(zone="EQM_TO_+1SD")
        result = validate_evidence(envelope(daily=near), NOW, Decimal("110"))
        self.assertIsNone(result["D"]["validated_zone"])
        self.assertEqual(result["D"]["reason"], "precision_boundary_ambiguous")
        exact = validate_evidence(envelope(), NOW, Decimal("110"))["D"]
        self.assertEqual(exact["status"], "VALID")
        self.assertEqual(exact["supplied_zone"], "+1SD_TO_+2SD")
        self.assertIsNone(exact["validated_zone"])

    def test_invalid_and_unavailable_timeframes_are_independent(self):
        for bad in (
            evidence_record("W", sd=0),
            evidence_record("W", z=Decimal("NaN")),
            evidence_record("W", reference_close_ms=REFERENCE_MS+1),
            evidence_record("W", z=3, zone="+3SD_TO_+4SD"),
            evidence_record("W", zone="-1SD_TO_EQM"),
            evidence_record("D"),
        ):
            with self.subTest(bad=bad):
                result = validate_evidence(envelope(weekly=bad), NOW, Decimal("110"))
                self.assertEqual((result["D"]["status"], result["W"]["status"]), ("VALID", "INVALID"))
        missing = validate_evidence(envelope(), NOW, Decimal("110"))
        self.assertEqual(missing["W"]["status"], "NOT_SUPPLIED")
        self.assertEqual(validate_evidence(envelope(weekly=None), NOW, Decimal("110"))["W"]["status"], "UNAVAILABLE")
        placeholder = evidence_record("W", reference_close_ms=0, eqm=0, sd=0, z=0, zone="UNAVAILABLE")
        self.assertEqual(validate_evidence(envelope(weekly=placeholder), NOW, Decimal("110"))["W"]["status"], "UNAVAILABLE")
        self.assertEqual(validate_evidence(envelope(version="2.0"), NOW, Decimal("110"))["D"]["reason"], "unsupported_version")
        self.assertEqual(validate_evidence(envelope(reference_policy="LIVE"), NOW, Decimal("110"))["D"]["reason"],
                         "unsupported_reference_policy")


class StdevIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.environ.get("STDEV_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("STDEV_TEST_DATABASE_URL is not configured")
        if cls.url == os.environ.get("TEST_DATABASE_URL"):
            raise RuntimeError("STDEV tests require a separate disposable database")
        apply_migrations(cls.url)

    def setUp(self):
        with transaction(self.url) as db, db.cursor() as cursor:
            # Disposable fixture reset only; re-enable journal guards before exercising behavior.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute("TRUNCATE cel_epoch, cel_instrument CASCADE")
            cursor.execute("SET LOCAL session_replication_role = origin")
        clean(self.url)
        self.settings = Settings("test", self.url, "test-webhook-secret", True, {}, 32768, "CRITICAL", cel_replay_enabled=True)
        self.client = TestClient(create_app(self.settings))
        self.evidence = StdevEvidenceRepository(self.url)
        self.ledger = CanonicalEvidenceLedger(self.url)

    def post(self, data):
        return self.client.post("/webhook/tradingview", json=data, headers={"x-edge2-webhook-secret": "test-webhook-secret"})

    def drain(self):
        while self.ledger.publish_next():
            pass
        return self.ledger.current_checkpoint()

    def test_actual_cat_packets_rejected_by_original_schema_and_persist_after_restart(self):
        self.ledger.start_baseline()
        for packet in fixture_rows():
            with self.assertRaises(ValidationError) as failure:
                ObservationPayload.model_validate(packet)
            self.assertEqual(failure.exception.errors()[0]["loc"], ("htf_sd",))
            result = self.post(packet)
            self.assertEqual(result.status_code, 201, result.text)
            self.assertEqual(result.json()["event_id"], packet["event_id"])
            self.assertEqual([result.json()["stdev"][tf]["status"] for tf in ("D", "W")], ["VALID", "VALID"])
            self.assertTrue(self.post(packet).json()["stdev"]["duplicate"])
        seal = self.drain()
        with TestClient(create_app(self.settings)) as restarted:
            self.assertEqual(restarted.get("/health").status_code, 200)
        for packet in fixture_rows():
            evidence = StdevEvidenceRepository(self.url).read(packet["event_id"], checkpoint=seal)
            self.assertEqual(len(evidence["receipts"]), 1)
            self.assertEqual(evidence["effective"]["D"]["status"], "VALID")
            self.assertEqual(evidence["effective"]["W"]["status"], "VALID")
            self.assertGreater(evidence["receipts"][0]["first_known_at"], evidence["receipts"][0]["observed_at"])
        self.assertFalse(any(row["event_type"] == "MSS" for row in self.client.get("/api/notifications/inbox").json()["items"]))

    def test_legacy_and_late_enrichment_concurrent_duplicate_and_conflicts(self):
        self.ledger.start_baseline()
        base = webhook_payload()
        self.assertEqual(self.post(base).status_code, 201)
        self.assertEqual(self.post(base).status_code, 200)
        sealed_observation = self.drain()
        late = {**base, "htf_sd": envelope()}
        with ThreadPoolExecutor(max_workers=4) as pool:
            deliver = list(pool.map(self.post, [late] * 4))
        self.assertTrue(all(item.status_code == 200 for item in deliver))
        self.assertEqual(sum(not item.json()["stdev"]["duplicate"] for item in deliver), 1)
        self.assertEqual(self.evidence.read(base["event_id"], checkpoint=sealed_observation)["receipts"], [])
        enriched_seal = self.drain()
        self.assertEqual(self.evidence.read(base["event_id"], checkpoint=enriched_seal)["effective"]["D"]["status"], "VALID")
        self.assertEqual(self.post(base).status_code, 200)
        contradiction = {**base, "htf_sd": envelope(daily=evidence_record(eqm=106, z=2, zone="+2SD_TO_+3SD"),
                                                  weekly=evidence_record("W"))}
        response = self.post(contradiction)
        self.assertEqual(response.json()["stdev"]["D"]["status"], "CONFLICTING")
        self.assertEqual(response.json()["stdev"]["W"]["status"], "VALID")
        effective = self.evidence.read(base["event_id"], checkpoint=self.drain())
        self.assertEqual(effective["effective"]["D"]["supplied_z"], "1")
        self.assertEqual(len(effective["receipts"]), 2)
        first_known = effective["receipts"][0]["first_known_at"]
        self.assertEqual(self.evidence.read(base["event_id"], as_known_at=first_known-timedelta(microseconds=1))["receipts"], [])
        self.assertEqual(self.post({**late, "observation_price": "112"}).status_code, 409)
        with transaction(self.url) as db, db.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM observations")
            self.assertEqual(cursor.fetchone()[0], 1)
            cursor.execute("SELECT count(*) FROM cel_revision WHERE prior_revision IS NOT NULL")
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_partial_invalid_and_storage_failure_retry(self):
        base = webhook_payload(3)
        malformed = {**base, "htf_sd": "bad"}
        response = self.post(malformed)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["stdev"]["D"]["status"], "INVALID")
        invalid_base = {**webhook_payload(4), "unknown_top_level": 1, "htf_sd": envelope()}
        self.assertEqual(self.post(invalid_base).status_code, 400)
        self.assertEqual(self.evidence.read(invalid_base["event_id"])["receipts"], [])
        enriched = {**webhook_payload(5), "htf_sd": envelope(weekly=evidence_record("W", sd=0))}
        with patch.object(StdevEvidenceRepository, "record", side_effect=RuntimeError("isolated failure")):
            failed = self.post(enriched)
        self.assertEqual(failed.status_code, 503)
        self.assertTrue(failed.json()["canonical_committed"])
        self.assertEqual(self.evidence.read(enriched["event_id"])["receipts"], [])
        retry = self.post(enriched)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.json()["duplicate"])
        self.assertEqual([retry.json()["stdev"][tf]["status"] for tf in ("D", "W")], ["VALID", "INVALID"])
        with transaction(self.url) as db, db.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM observations")
            self.assertEqual(cursor.fetchone()[0], 2)
            cursor.execute("SELECT reason_code FROM ingestion_rejections WHERE event_id=%s", (enriched["event_id"],))
            self.assertEqual(cursor.fetchone()[0], "stdev_storage_failed")

    def test_late_evidence_preserves_mrz_and_near_miss_records(self):
        self.ledger.start_baseline()
        self.drain()
        observations = [webhook_payload(i, price) for i, price in enumerate(
            ("110.0", "110.2", "110.4", "110.6"), 1)]
        observations += [webhook_payload(
            i, price, symbol="MU", route="STR", observation_type="rejection",
            ipda_20w_low="200", ipda_20w_high="1020.5882352941176470588235294",
        ) for i, price in enumerate(("941.52", "941.52", "941.52", "949.89"), 5)]
        for item in observations:
            self.assertEqual(self.post(item).status_code, 201)
        self.drain()
        with transaction(self.url) as db, db.cursor() as cursor:
            def snapshot():
                cursor.execute("""
                    SELECT (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id) FROM mrz_events t),
                           (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.symbol) FROM active_mrz t),
                           (SELECT jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text)
                            FROM current_production_near_miss_episodes t)
                """)
                return cursor.fetchone()

            before = snapshot()
            self.assertTrue(all(before))
            for item in observations:
                response = self.post({**item, "htf_sd": envelope()})
                self.assertEqual(response.status_code, 200, response.text)
            self.drain()
            self.assertEqual(snapshot(), before)
