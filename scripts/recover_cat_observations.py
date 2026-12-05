#!/usr/bin/env python3
"""Reconcile the three original CAT packets using the supported evidence writers."""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import io
import json
import sys
from pathlib import Path

from psycopg2.extras import Json, RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.cel_capture import capture_revision, open_capture, writer_epoch
from app.config import Settings
from app.db import MIGRATIONS_DIR, transaction
from app.domain import Observation
from app.repository import EdgeRepository, observation_from_row, promoted_active_from_row
from app.state_engine import replay_symbol
from app.stdev_evidence import StdevEvidenceRepository, validate_evidence
from app.stdev_tracker import resolve_timeframes
from app.validation import ObservationPayload

SOURCE = ROOT / "tests/fixtures/stdev_cat_recovered.json"
EXPECTED_DELIVERIES = {
    "BATS:CAT|4.3|BTD|reclaim|1795531020000": "2026-11-24T14:37:03Z",
    "BATS:CAT|4.3|BTD|reclaim|1795552740000": "2026-11-24T20:39:04Z",
    "BATS:CAT|4.3|BTD|reclaim|1796225460000": "2026-12-02T15:31:01Z",
}
IDENTITY = ("event_id", "schema_version", "symbol", "route", "observation_type",
            "observation_price", "observed_at", "ipda_20w_low", "ipda_20w_high")


@dataclass(frozen=True)
class Packet:
    original: dict
    base: ObservationPayload
    tradingview_time: str
    tags: dict


def load_packets(path: Path):
    content = path.read_bytes()
    return validate_cat_rows(csv.DictReader(io.StringIO(content.decode("utf-8-sig")))), sha256(content).hexdigest()


def validate_cat_rows(rows):
    originals = {item["event_id"]: item for item in json.loads(SOURCE.read_text(), parse_float=Decimal)}
    packets = {}
    for row in rows:
        original = json.loads(row["Description"], parse_float=Decimal)
        event_id = original["event_id"]
        if (event_id in packets or original != originals.get(event_id)
            or row["Ticker"] != "BATS:CAT, 1m" or row["Alert ID"] != "6126391874"
            or row["Webhook status"] != "Webhook delivery failed — 400 Bad Request"
            or row["Time"] != EXPECTED_DELIVERIES.get(event_id)):
            raise ValueError("CSV contains an unexpected or modified CAT packet")
        base = ObservationPayload.model_validate({k: v for k, v in original.items() if k != "htf_sd"})
        tags = validate_evidence(original["htf_sd"], base.observed_at, base.observation_price)
        if any(tag["status"] != "VALID" for tag in tags.values()):
            raise ValueError(f"Original HTF evidence failed validation for {event_id}")
        packets[event_id] = Packet(original, base, row["Time"], tags)
    if set(packets) != EXPECTED_DELIVERIES.keys():
        raise ValueError("CSV must contain the three exact, approved original deliveries")
    return sorted(packets.values(), key=lambda item: item.base.observed_at)


def _json(value):
    return json.dumps(value, default=str, sort_keys=True)


def _read_state(cursor):
    cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
    applied = {row["version"] for row in cursor.fetchall()}
    if {path.name for path in MIGRATIONS_DIR.glob("*.sql")} - applied:
        raise ValueError("Apply candidate migrations before rehearsing CAT recovery")
    cursor.execute("SELECT * FROM observations WHERE symbol='CAT' ORDER BY observed_at,received_at,id")
    observations = cursor.fetchall()
    cursor.execute("SELECT * FROM operator_mrz_promotions WHERE symbol='CAT'")
    promotion = cursor.fetchone()
    cursor.execute("""SELECT e.epoch_id FROM cel_epoch e JOIN cel_mss_scope s USING (epoch_id)
                      WHERE e.active AND e.head > 0
                        AND NOT EXISTS (SELECT 1 FROM cel_epoch_exclusion x WHERE x.epoch_id=e.epoch_id AND x.symbol='CAT')""")
    epoch = cursor.fetchone()
    if not epoch:
        raise ValueError("An active CEL checkpoint with MSS enabled and CAT in scope is required")
    cursor.execute("""SELECT max(r.revision_no) revision FROM cel_revision r JOIN cel_instrument i USING (instrument_id)
                      WHERE r.epoch_id=%s AND i.symbol='CAT'""", (epoch["epoch_id"],))
    revision = cursor.fetchone()["revision"]
    return observations, promotion, str(epoch["epoch_id"]), revision


def _plan(cursor, packets, source_sha, ticks):
    observations, promotion, epoch, revision = _read_state(cursor)
    cursor.execute("""SELECT event_id,schema_version,symbol,route,observation_type,observation_price,
                             observed_at,ipda_20w_low,ipda_20w_high
                      FROM observations WHERE event_id=ANY(%s)""", (list(EXPECTED_DELIVERIES),))
    existing = {row["event_id"]: row for row in cursor.fetchall()}
    provenance, missing = [], []
    for packet in packets:
        base = packet.base
        cursor.execute(
            """SELECT id,received_at,payload_fingerprint,reason_code,diagnostics,sanitized_payload::text AS payload
               FROM ingestion_rejections WHERE event_id=%s AND reason_code='schema_validation_failed'
               ORDER BY received_at,id""", (base.event_id,),
        )
        matches = []
        for row in cursor.fetchall():
            recorded = json.loads(row["payload"] or "null", parse_float=Decimal)
            if (isinstance(recorded, dict) and all(recorded.get(k) == v for k, v in packet.original.items())
                    and any(error.get("location") == ["htf_sd"] and error.get("type") == "extra_forbidden"
                            for error in row["diagnostics"].get("errors", ()))):
                matches.append({k: row[k] for k in ("id", "received_at", "payload_fingerprint", "reason_code")})
        if not matches:
            raise ValueError(f"Retained rejection does not corroborate {base.event_id}")
        stored = existing.get(base.event_id)
        if stored and any(stored[key] != getattr(base, key) for key in IDENTITY):
            raise ValueError(f"Conflicting canonical identity: {base.event_id}")
        if not stored:
            missing.append(packet)
        tags = resolve_timeframes(
            [{"timeframes": packet.tags, "methodology": None, "evidence_version": "1.0",
              "reference_policy": "LAST_CONFIRMED", "first_known_at": base.observed_at}],
            base.route.value, base.observation_price,
        )
        provenance.append({
            "event_id": base.event_id, "ticker": "BATS:CAT", "tradingview_delivery": packet.tradingview_time,
            "original_packet": packet.original, "receiver_rejections": matches,
            "observation_already_present": bool(stored),
            "tick": base.price_tick(ticks), "stdev_depths": {tf: tag["depth"] for tf, tag in tags.items()},
        })
    prior = [observation_from_row(row) for row in observations]
    now = datetime.now(timezone.utc)
    last_id = max((row.id for row in prior), default=0)
    projected = [Observation(
        id=last_id + offset, received_at=now, observation_price_tick=p.base.price_tick(ticks),
        **{key: getattr(p.base, key) for key in IDENTITY},
    ) for offset, p in enumerate(missing, 1)]
    promoted = promoted_active_from_row(promotion)
    before = replay_symbol(prior, promoted_activation=promoted)
    after = replay_symbol(prior + projected, promoted_activation=promoted)
    digest = sha256(_json([source_sha, observations, promotion, epoch, revision, provenance,
                           sorted(_mrz_keys(cursor))]).encode()).hexdigest()
    return {
        "plan_digest": digest, "source_sha256": source_sha, "epoch": epoch, "cat_revision": revision,
        "existing_cat_observations": len(prior), "expected_cat_observations": len(prior) + len(projected),
        "missing": [p.base.event_id for p in missing], "provenance": provenance,
        "native_projection": {
            "before_event_keys": [event.event_key for event in before.transitions],
            "after_event_keys": [event.event_key for event in after.transitions],
            "active_mrz_changed": before.active_mrz != after.active_mrz,
            "structural_transitions_changed": before.transitions != after.transitions,
        },
    }, missing


def _mrz_keys(cursor):
    cursor.execute("SELECT event_key FROM mrz_events WHERE symbol='CAT'")
    return {row["event_key"] for row in cursor.fetchall()}


def recover(settings, path, *, expected_digest=None):
    packets, source_sha = load_packets(path)
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        if expected_digest is None:
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        else:
            writer_epoch(cursor, "CAT")
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('CAT', 0))")
        plan, missing = _plan(cursor, packets, source_sha, settings.symbol_ticks)
        if expected_digest is None:
            return {"mode": "dry-run", **plan}
        if not missing:
            cursor.execute("""SELECT 1 FROM cat_historical_recovery_audit
                              WHERE plan_digest=%s AND source_sha256=%s""", (expected_digest, source_sha))
            if cursor.fetchone() or expected_digest == plan["plan_digest"]:
                return {"mode": "no-op", **plan}
        if expected_digest != plan["plan_digest"]:
            raise ValueError("CAT or packet provenance changed since dry-run. Review a new plan.")

        mrz_before = _mrz_keys(cursor)
        repository = EdgeRepository(settings.database_url)
        evidence = StdevEvidenceRepository(settings.database_url)
        for packet in missing:
            outcome = repository._ingest(
                packet.base, packet.base.price_tick(settings.symbol_ticks), connection=conn, historical_recovery=True,
            )
            if not outcome.accepted:
                raise ValueError(f"Canonical receipt changed during recovery: {packet.base.event_id}")
        observations, promotion, epoch, _ = _read_state(cursor)
        capture = open_capture(cursor, epoch, "late", f"cat-recovery:{expected_digest}")
        capture_revision(
            cursor, capture, "CAT", tuple(observation_from_row(row) for row in observations),
            outcome.replay, promotion, recovered_observation_ids=tuple(packet.base.event_id for packet in missing),
        )
        for packet in missing:
            result = evidence._record(
                packet.base, packet.original["htf_sd"], datetime.now(timezone.utc), connection=conn,
                recovery_capture_id=capture.capture_id,
            )
            if any(result[tf]["status"] != "VALID" for tf in ("D", "W")):
                raise ValueError(f"Supplementary result changed during recovery: {packet.base.event_id}")
        mrz_after = _mrz_keys(cursor)
        if mrz_after != set(plan["native_projection"]["after_event_keys"]):
            raise ValueError("Canonical replay result differed from the reviewed dry-run")
        exclusions = sorted(mrz_after - mrz_before)
        cursor.execute(
            """INSERT INTO cat_historical_recovery_audit
               (plan_digest,source_sha256,packets,excluded_mrz_event_keys,impact)
               VALUES (%s,%s,%s,%s,%s) RETURNING recorded_at""",
            (expected_digest, source_sha, Json(plan["provenance"], dumps=_json),
             exclusions, Json(plan["native_projection"])),
        )
        return {"mode": "applied", **plan, "audit_recorded_at": cursor.fetchone()["recorded_at"],
                "excluded_mrz_event_keys": exclusions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-plan-digest")
    parser.add_argument("--confirm-cat-batch", action="store_true")
    args = parser.parse_args()
    if args.apply and (not args.expected_plan_digest or not args.confirm_cat_batch):
        parser.error("--apply requires --expected-plan-digest and --confirm-cat-batch")
    if args.dry_run and (args.expected_plan_digest or args.confirm_cat_batch):
        parser.error("write confirmations are only valid in --apply mode")
    try:
        result = recover(Settings.from_env(), args.csv, expected_digest=args.expected_plan_digest)
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, default=str, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
