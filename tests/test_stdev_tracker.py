from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import unittest

from fastapi.testclient import TestClient

from app.api import create_app
from app.cel import CanonicalEvidenceLedger
from app.config import Settings
from app.db import apply_migrations, transaction
from app.stdev_evidence import exact_json, validate_evidence, zone_for
from app.stdev_tracker import _timeframe
from tests.db_support import clean


def evidence(at, price, daily=None, weekly=None):
    value = {"version": "1.0", "reference_policy": "LAST_CONFIRMED"}
    for name, timeframe, z in (("daily", "D", daily), ("weekly", "W", weekly)):
        if z is None:
            continue
        if z == "unavailable":
            value[name] = None
            continue
        z = Decimal(z)
        value[name] = {"timeframe": timeframe, "reference_close_ms": int((at - timedelta(hours=10)).timestamp() * 1000),
                       "eqm": price - Decimal(2) * z, "sd": 2, "z": z, "zone": zone_for(z)}
    return value


def settings(url):
    return Settings("test", url, None, False, {}, 32768, "ERROR", cel_replay_enabled=True)


def seed(url, client):
    ledger = CanonicalEvidenceLedger(url)
    ledger.start_baseline()
    ledger.enable_pivot_journal()
    ledger.enable_mss_opportunities()
    now = datetime.now(timezone.utc)
    core = (
        ("daily", "QAEX1", "BTD", "-1.35", "-0.65", 7),
        ("weekly", "QAEX1", "BTD", "-0.65", "-3.25", 8),
        ("both", "QAEX1", "BTD", "-2.15", "-3.20", 9),
        ("inconsistent", "QAEX1", "BTD", "+2", "-4", 10),
        ("str-daily", "QAEX2", "STR", "1.75", "0.7", 7),
        ("str-weekly", "QAEX2", "STR", "-3", "2.4", 8),
        ("str-both", "QAEX2", "STR", "4", "3", 9),
        ("flat", "QAFLAT", "BTD", "-0.44", "-0.75", 3),
        ("legacy", "QALEGACY", "BTD", None, None, 0),
        ("available-unknown", "QALEGACY", "STR", "unavailable", None, 0),
        ("partial", "QAEX1", "BTD", "-1", "invalid", 11),
        ("conflict", "QAEX1", "BTD", "-2", "-1", 12),
        ("late", "QAEX1", "BTD", None, None, 13),
        ("out-of-window", "QAEX1", "BTD", "-4", "-4", 21),
    )
    boundary_cases = tuple(
        (f"boundary-{route}-{boundary}-{position}", "QATHRESH", route,
         str(sign * (Decimal(boundary) + Decimal(offset))), None, 22)
        for route, sign in (("BTD", -1), ("STR", 1))
        for boundary in range(1, 5)
        for position, offset in (("below", "-0.0000001"), ("exact", "0"), ("above", "0.0000001"))
    )
    packets = {}
    def post(data):
        response = client.post("/webhook/tradingview", content=exact_json(data),
                               headers={"content-type": "application/json"})
        assert response.status_code in {200, 201}, (data["event_id"], response.text)
        return response
    indexed = enumerate(core + boundary_cases, 1)
    chronological = sorted(indexed, key=lambda item: (item[1][-1], item[0]), reverse=True)
    for index, (key, symbol, route, daily, weekly, age) in chronological:
        price = Decimal("42.85") if route == "BTD" else Decimal("82.45")
        at = now - timedelta(days=age, hours=3, minutes=index)
        base = {"schema_version": "4.3", "event_id": f"stdev-qa-{key}", "symbol": symbol, "route": route,
                "observation_type": "reclaim" if route == "BTD" else "rejection", "observation_price": str(price),
                "ipda_20w_high": "100", "ipda_20w_low": "10", "observed_at": at.isoformat()}
        packets[key] = (base, at, price)
        if daily is not None or weekly is not None:
            base["htf_sd"] = evidence(at, price, daily, None if weekly == "invalid" else weekly)
            if weekly == "invalid":
                base["htf_sd"]["weekly"] = {"timeframe": "W", "sd": 0}
        assert post(base).status_code == 201
        if key == "daily":
            assert post(base).json()["duplicate"]
    for name, members in (
        ("STDEV QA Core", ["QAEX1", "QAEX2", "QAFLAT"]),
        ("STDEV QA Overlap", ["QAEX1", "QALEGACY"]),
        ("STDEV QA No qualifiers", ["QAFLAT"]),
        ("STDEV QA Unavailable", ["QALEGACY"]),
        ("STDEV QA Boundaries", ["QATHRESH"]),
    ):
        response = client.post("/api/groups", json={"name": name, "members": members})
        assert response.status_code == 201, response.text

    def seal():
        while ledger.publish_next():
            pass
        return ledger.current_checkpoint()
    before = seal()
    base, at, price = packets["late"]
    enriched = post({**base, "htf_sd": evidence(at, price, "-1.5", "-1.9")})
    assert enriched.json()["duplicate"]
    after_enrichment = seal()
    base, at, price = packets["conflict"]
    conflict = post({**base, "htf_sd": evidence(at, price, "-2.5", "-1")})
    assert conflict.json()["stdev"]["D"]["status"] == "CONFLICTING"
    return {"before": before.token, "enriched": after_enrichment.token, "after": seal().token}


class StdevThresholdTests(unittest.TestCase):
    def test_exact_and_unrounded_adjacent_thresholds(self):
        at = datetime.now(timezone.utc)
        for route, sign in (("BTD", -1), ("STR", 1)):
            for boundary in range(1, 5):
                for epsilon, expected in (("-0.0000001", boundary - 1), ("0", boundary), ("0.0000001", boundary)):
                    z = sign * (Decimal(boundary) + Decimal(epsilon))
                    with self.subTest(route=route, boundary=boundary, epsilon=epsilon):
                        price = Decimal("42.85")
                        entry = evidence(at, price, str(z))
                        row = {"timeframes": validate_evidence(entry, at, price), "methodology": "qa",
                               "first_known_at": at, "evidence_version": "1.0", "reference_policy": "LAST_CONFIRMED"}
                        self.assertEqual(_timeframe([row], "D", route, price)["depth"], expected)

    def test_ambiguous_rounding_cannot_promote_depth(self):
        at = datetime.now(timezone.utc)
        price = Decimal("42.85")
        entry = evidence(at, price, "-1.99999999999")
        entry["daily"]["z"] = Decimal("-2")
        tag = validate_evidence(entry, at, price)
        row = {"timeframes": tag, "methodology": "qa", "first_known_at": at,
               "evidence_version": "1.0", "reference_policy": "LAST_CONFIRMED"}
        result = _timeframe([row], "D", "BTD", price)
        self.assertEqual(result["depth"], 1)
        self.assertEqual(result["ambiguous_depths"], [2])


class StdevTrackerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = os.environ.get("STDEV_TRACKER_TEST_DATABASE_URL")
        if not cls.url:
            raise unittest.SkipTest("STDEV_TRACKER_TEST_DATABASE_URL is not configured")
        if not cls.url.endswith("/edge_stdev3ab_qa"):
            raise RuntimeError("STDEV tracker fixtures require the dedicated QA database")
        apply_migrations(cls.url)
        with transaction(cls.url) as connection, connection.cursor() as cursor:
            # Disposable fixture reset only; re-enable journal guards before exercising behavior.
            cursor.execute("SET LOCAL session_replication_role = replica")
            cursor.execute("TRUNCATE cel_epoch, cel_instrument RESTART IDENTITY CASCADE")
            cursor.execute("SET LOCAL session_replication_role = origin")
        clean(cls.url)
        cls.client = TestClient(create_app(settings(cls.url)))
        cls.checkpoints = seed(cls.url, cls.client)

    def test_counts_reconcile_across_periods_overlapping_groups_and_members(self):
        for period, count in (("24H", None), ("5D", 0), ("20D", 10)):
            response = self.client.get("/api/group-evidence", params={"window": period})
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            rollup = payload["radar_stdev"]
            self.assertEqual(rollup["count"], count)
        self.assertEqual(rollup["routes"], {"BTD": 7, "STR": 3})
        self.assertEqual(rollup["qualifying_timeframes"], {"daily": 6, "weekly": 7, "both": 3})
        self.assertEqual(len({row["event_id"] for row in rollup["records"]}), 10)
        group_counts = {g["name"]: rollup["groups"][str(g["id"])]["count"] for g in payload["groups"]}
        self.assertEqual(group_counts, {"STDEV QA Core": 10, "STDEV QA Overlap": 7,
                                      "STDEV QA No qualifiers": 0, "STDEV QA Unavailable": None,
                                      "STDEV QA Boundaries": None})
        self.assertEqual(rollup["symbols"]["QAEX1"]["count"], 7)
        self.assertEqual(rollup["symbols"]["QAEX2"]["count"], 3)
        self.assertEqual(rollup["symbols"]["QALEGACY"]["coverage"]["not_supplied"], 1)
        by_id = {row["observation_id"]: row for row in rollup["records"]}
        self.assertEqual(by_id["stdev-qa-weekly"]["timeframes"]["D"]["supplied_z"], "-0.65")
        self.assertEqual(by_id["stdev-qa-conflict"]["timeframes"]["D"]["status"], "CONFLICTING")
        self.assertEqual(by_id["stdev-qa-conflict"]["timeframes"]["W"]["depth"], 1)
        self.assertNotIn("stdev-qa-out-of-window", by_id)

    def test_replay_excludes_later_receipts_and_conflicts(self):
        for phase, expected in (("before", False), ("enriched", True), ("after", True)):
            with self.subTest(phase=phase):
                checkpoint = self.checkpoints[phase]
                response = self.client.get("/api/opportunities/QAEX1", params={"checkpoint": checkpoint})
                self.assertEqual(response.status_code, 200, response.text)
                rows = {row["observation_id"]: row for row in response.json()["stdev"]["records"]}
                self.assertEqual("stdev-qa-late" in rows, expected)
                self.assertEqual(rows["stdev-qa-conflict"]["timeframes"]["D"]["status"],
                                 "CONFLICTING" if phase == "after" else "VALID")
                radar = self.client.get("/api/group-evidence", params={"window": "20D", "checkpoint": checkpoint})
                self.assertEqual(radar.json()["radar_stdev"]["count"], 9 + expected)
        listing = self.client.get("/api/symbols/QAEX1/evidence-checkpoints").json()
        self.assertIn(self.checkpoints["enriched"], listing["checkpoints"])

    def test_boundary_observations_are_preserved_in_the_running_fixture(self):
        response = self.client.get("/api/opportunities/QATHRESH")
        self.assertEqual(response.status_code, 200, response.text)
        tracker = response.json()["stdev"]
        self.assertEqual(tracker["coverage"]["observations"], 24)
        self.assertEqual(tracker["count"], 22)
        rows = {row["observation_id"]: row for row in tracker["records"]}
        for route in ("BTD", "STR"):
            for depth in range(1, 5):
                prefix = f"stdev-qa-boundary-{route}-{depth}"
                self.assertEqual(rows[f"{prefix}-exact"]["timeframes"]["D"]["depth"], depth)
                self.assertEqual(rows[f"{prefix}-above"]["timeframes"]["D"]["depth"], depth)
                if depth > 1:
                    self.assertEqual(rows[f"{prefix}-below"]["timeframes"]["D"]["depth"], depth - 1)
                else:
                    self.assertNotIn(f"{prefix}-below", rows)

    def test_native_scope_respects_the_receipt_first_known_time(self):
        with transaction(self.url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT first_known_at FROM stdev_observation_receipt WHERE event_id = 'stdev-qa-late'")
            known, = cursor.fetchone()
        for cutoff, present in ((known - timedelta(microseconds=1), False), (known, True)):
            response = self.client.get("/api/opportunities/QAEX1", params={"as_known_at": cutoff.isoformat()})
            self.assertEqual(response.status_code, 200, response.text)
            scope = response.json()["stdev"]
            self.assertEqual(scope["scope"], "native")
            self.assertEqual(any(row["observation_id"] == "stdev-qa-late" for row in scope["records"]), present)
