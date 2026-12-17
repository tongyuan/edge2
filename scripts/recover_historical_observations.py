#!/usr/bin/env python3
"""Apply a reviewed, observation-first historical batch on the trusted admin host."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import io
import json
from pathlib import Path
import sys

from psycopg2 import sql
from psycopg2.extras import Json, RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.activation_feasibility import current_production_near_misses
from app.cel_capture import capture_revision, open_capture, writer_epoch
from app.config import Settings
from app.db import transaction
from app.domain import Observation
from app.repository import EdgeRepository, observation_from_row
from app.state_engine import replay_symbol
from app.stdev_evidence import StdevEvidenceRepository
from app.validation import ObservationPayload
from scripts.recover_cat_observations import (
    EXPECTED_DELIVERIES, IDENTITY, Packet, _json, _plan as plan_cat, validate_cat_rows,
)


MANIFEST_VERSION = "EDGE2-HISTORICAL-OBSERVATIONS-1"
NEAR_FIELDS = (
    "canonical_candidate_identity", "canonical_candidate_event_id", "canonical_candidate_lower",
    "canonical_candidate_upper", "canonical_minimum_required_allowance_pct",
    "canonical_supporting_observation_ids",
)
CLOSED_STATE_TABLES = (
    "active_mrz", "mrz_events", "operator_mrz_promotions", "structural_developments", "structural_transitions",
)


def load_batch(source_path: Path, manifest_path: Path):
    source = source_path.read_bytes()
    manifest = manifest_path.read_bytes()
    source_sha = sha256(source).hexdigest()
    manifest_sha = sha256(manifest).hexdigest()
    review = json.loads(manifest)
    if review.get("version") != MANIFEST_VERSION or review.get("source_sha256") != source_sha:
        raise ValueError("Recovery manifest version or original CSV checksum does not match")
    entries = review["events"]
    targets = {row["event_id"]: row for row in entries}
    if not entries or len(targets) != len(entries) or not EXPECTED_DELIVERIES.keys() <= targets.keys():
        raise ValueError("Manifest must include one entry per event, including the exact CAT batch")
    by_id = {eid: [] for eid in targets}
    for row in csv.DictReader(io.StringIO(source.decode("utf-8-sig"), newline="")):
        payload = json.loads(row["Description"], parse_float=Decimal)
        event = payload.get("event_id")
        if event in by_id:
            by_id[event].append((row, payload))
    if any(len(values) != 1 for values in by_id.values()):
        raise ValueError("Every selected event must have one exact, unambiguous source occurrence")

    cat = validate_cat_rows(by_id[event][0][0] for event in EXPECTED_DELIVERIES)
    packets = {packet.base.event_id: packet for packet in cat}
    provenance = []
    for event, entry in targets.items():
        row, original = by_id[event][0]
        if sha256(row["Description"].encode()).hexdigest() != entry["description_sha256"]:
            raise ValueError(f"Original payload differs from manifest for {event}")
        if any(row[column] != entry[field] for column, field in (
            ("Ticker", "source_ticker"), ("Alert ID", "source_alert_id"), ("Time", "delivery_utc"),
            ("Webhook status", "delivery_status"),
        )):
            raise ValueError(f"Delivery provenance differs from manifest for {event}")
        if event not in packets:
            base = ObservationPayload.model_validate(original)
            delta = base.observed_at - datetime(1970, 1, 1, tzinfo=timezone.utc)
            millis = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
            qualified = row["Ticker"].split(",", 1)[0].strip()
            expected_id = f"{qualified}|4.3|{base.route.value}|{base.observation_type.value}|{millis}"
            if base.symbol == "CAT" or event != expected_id or qualified.split(":")[-1] != base.symbol:
                raise ValueError(f"Canonical identifier does not match the approved qualified source for {event}")
            packets[event] = Packet(original, base, row["Time"], {})
        if packets[event].base.symbol != entry["symbol"]:
            raise ValueError(f"Symbol differs from manifest for {event}")
        provenance.append({**entry, "original_description": row["Description"], "alert_name": row["Name"]})
    packets = sorted(packets.values(), key=lambda item: (item.base.symbol, item.base.observed_at, item.base.event_id))
    return packets, cat, provenance, review, source_sha, manifest_sha


def _rows(cursor, table, symbol):
    cursor.execute(
        sql.SQL("SELECT * FROM {} WHERE symbol=%s ORDER BY to_jsonb({})::text").format(
            sql.Identifier(table), sql.Identifier(table),
        ),
        (symbol,),
    )
    return [dict(row) for row in cursor.fetchall()]


def _near_signatures(rows):
    return [{key: str(row[key]) if isinstance(row[key], Decimal) else row[key] for key in NEAR_FIELDS}
            for row in rows]


def _snapshot(cursor, symbol):
    for table in CLOSED_STATE_TABLES:
        if _rows(cursor, table, symbol):
            raise ValueError(f"{symbol} has existing MRZ or structural evidence in {table}; use a separate reviewed reconciliation")
    cursor.execute(
        """SELECT
          (SELECT count(*) FROM cel_pivot p JOIN cel_instrument i USING (instrument_id) WHERE i.symbol=%s)
          + (SELECT count(*) FROM cel_opportunity_state o JOIN cel_instrument i USING (instrument_id) WHERE i.symbol=%s)
          + (SELECT count(*) FROM cel_evidence v JOIN cel_instrument i USING (instrument_id)
             WHERE i.symbol=%s AND kind IN ('MRZ_ACTIVATED','MRZ_MIGRATED')) AS structural""",
        (symbol, symbol, symbol),
    )
    if cursor.fetchone()["structural"]:
        raise ValueError(f"{symbol} has sealed structural evidence; use a separate reviewed reconciliation")
    return {
        "observations": _rows(cursor, "observations", symbol),
        "episodes": _rows(cursor, "current_production_near_miss_episodes", symbol),
    }


def _plan(cursor, packets, cat, source_sha, manifest_sha, review, settings):
    cat_plan, _ = plan_cat(cursor, cat, source_sha, settings.symbol_ticks)
    epoch = cat_plan["epoch"]
    cursor.execute("SELECT e.head FROM cel_epoch e WHERE epoch_id=%s", (epoch,))
    head = cursor.fetchone()["head"]
    cursor.execute(
        """SELECT EXISTS (
             SELECT 1 FROM cel_capture c LEFT JOIN cel_publication p USING(capture_id)
             WHERE c.epoch_id=%s AND p.capture_id IS NULL
           ) AS pending""", (epoch,),
    )
    if cursor.fetchone()["pending"]:
        raise ValueError("Seal pending captures before reviewing a historical batch")
    cursor.execute("SELECT stdev_enabled FROM notification_preferences")
    preferences = cursor.fetchone()
    if preferences is None:
        raise ValueError("Notification preferences are unavailable")
    inputs = {}
    by_symbol = {}
    projected_near = {}
    for packet in packets:
        by_symbol.setdefault(packet.base.symbol, []).append(packet)
    expected_near = review["expected_near_miss_additions"]
    if set(expected_near) != set(by_symbol):
        raise ValueError("Manifest must specify expected Near Miss additions for every selected symbol")
    for symbol, current in by_symbol.items():
        baseline = _snapshot(cursor, symbol)
        rows = baseline["observations"]
        if symbol != "CAT":
            cursor.execute(
                """SELECT c.instrument_id, EXISTS (
                    SELECT 1 FROM cel_epoch_exclusion x WHERE x.epoch_id=%s AND x.symbol=%s
                ) AS excluded FROM instruments i JOIN cel_instrument c USING(symbol) WHERE i.symbol=%s""",
                (epoch, symbol, symbol),
            )
            identity = cursor.fetchone()
            source_tickers = {row["event_id"].split("|", 1)[0] for row in rows}
            if not identity or identity["excluded"] or len(source_tickers) != 1 or any(
                p.base.event_id.split("|", 1)[0] not in source_tickers for p in current
            ):
                raise ValueError(f"{symbol} no longer has the reviewed qualified CEL identity")
            baseline["instrument_id"] = identity["instrument_id"]

        observations = [observation_from_row(row) for row in rows]
        now = datetime.now(timezone.utc)
        last_id = max((obs.id for obs in observations), default=0)
        for offset, packet in enumerate(current, 1):
            existing = next((obs for obs in observations if obs.event_id == packet.base.event_id), None)
            if existing:
                if any(getattr(existing, field) != getattr(packet.base, field) for field in IDENTITY):
                    raise ValueError(f"Conflicting canonical observation: {packet.base.event_id}")
                raise ValueError(f"Observation already present outside this approved batch: {packet.base.event_id}")
            observations.append(Observation(
                id=last_id + offset, received_at=now,
                observation_price_tick=packet.base.price_tick(settings.symbol_ticks),
                **{key: getattr(packet.base, key) for key in IDENTITY},
            ))
            projection = replay_symbol(observations)
            if projection.transitions or projection.active_mrz:
                raise ValueError(f"{symbol} would create MRZ or structural evidence; further reconciliation required")

        possible = {candidate["candidate_identity"] for candidate in current_production_near_misses(
            observations, active_symbols=set(), limit=None,
        )}
        requested = {addition["canonical_candidate_identity"] for addition in expected_near[symbol]}
        if not requested <= possible:
            raise ValueError(f"{symbol} no longer has its reviewed Near Miss candidate")
        inputs[symbol] = baseline
        projected_near[symbol] = sorted(possible)
    stdev_enabled = preferences["stdev_enabled"]
    digest = sha256(_json([source_sha, manifest_sha, epoch, head, stdev_enabled,
                           cat_plan["plan_digest"], inputs]).encode()).hexdigest()
    return {
        "plan_digest": digest, "source_sha256": source_sha, "manifest_sha256": manifest_sha,
        "epoch": epoch, "starting_checkpoint": head, "event_ids": [p.base.event_id for p in packets],
        "stdev_alerts_enabled_at_plan": stdev_enabled,
        "expected_near_miss_additions": expected_near, "projected_current_near_miss_ids": projected_near,
        "existing_observations_by_symbol": {name: len(state["observations"]) for name, state in inputs.items()},
        "cat_rejection_provenance": cat_plan["provenance"],
    }, inputs


def recover_history(settings, source: Path, manifest: Path, *, expected_digest=None):
    packets, cat, provenance, review, source_sha, manifest_sha = load_batch(source, manifest)
    symbols = sorted({packet.base.symbol for packet in packets})
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        if expected_digest is None:
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        else:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            if not writer_epoch(cursor):
                raise ValueError("An active canonical evidence epoch is required")
            for symbol in symbols:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (symbol,))
            cursor.execute(
                """SELECT impact, recorded_at FROM cat_historical_recovery_audit
                   WHERE plan_digest=%s AND source_sha256=%s""", (expected_digest, source_sha),
            )
            prior = cursor.fetchone()
            if prior:
                ids = [packet.base.event_id for packet in packets]
                if prior["impact"].get("manifest_sha256") != manifest_sha or prior["impact"].get("event_ids") != ids:
                    raise ValueError("A different historical batch already used this audit digest")
                cursor.execute("SELECT * FROM observations WHERE event_id=ANY(%s)", (ids,))
                existing = {row["event_id"]: row for row in cursor.fetchall()}
                if any(packet.base.event_id not in existing or any(
                    existing[packet.base.event_id][field] != getattr(packet.base, field) for field in IDENTITY
                ) for packet in packets):
                    raise ValueError("Previously audited batch no longer matches canonical observations")
                return {"mode": "no-op", **prior["impact"], "audit_recorded_at": prior["recorded_at"]}

        plan, inputs = _plan(cursor, packets, cat, source_sha, manifest_sha, review, settings)
        if expected_digest is None:
            return {"mode": "dry-run", **plan}
        if expected_digest != plan["plan_digest"]:
            raise ValueError("Recovery inputs changed; review a fresh dry run")
        if settings.app_env == "production" and plan["stdev_alerts_enabled_at_plan"]:
            raise ValueError("Production STDEV notifications must be off before recovery")
        repo = EdgeRepository(settings.database_url)
        stdev = StdevEvidenceRepository(settings.database_url)
        capture = open_capture(cursor, plan["epoch"], "late", f"cat-recovery:{expected_digest}")
        for symbol in symbols:
            selected = [p for p in packets if p.base.symbol == symbol]
            for packet in selected:
                result = repo._ingest(packet.base, packet.base.price_tick(settings.symbol_ticks),
                                      connection=conn, historical_recovery=True)
                if not result.accepted or result.replay.transitions or result.replay.active_mrz:
                    raise ValueError(f"Receipt or MRZ result changed during recovery: {packet.base.event_id}")
            final = _snapshot(cursor, symbol)
            before = {row["id"]: row for row in inputs[symbol]["episodes"]}
            after = {row["id"]: row for row in final["episodes"]}
            added = [row for key, row in after.items() if key not in before]
            if (any(after.get(key) != row for key, row in before.items())
                or any(row["deliverable"] for row in added)
                or sorted(map(_json, _near_signatures(added))) !=
                    sorted(map(_json, plan["expected_near_miss_additions"][symbol]))):
                raise ValueError(f"Near Miss evidence differs from reviewed scope for {symbol}")
            capture_revision(
                cursor, capture, symbol, tuple(observation_from_row(row) for row in final["observations"]),
                result.replay, None, recovered_observation_ids=tuple(p.base.event_id for p in selected),
            )
        for packet in cat:
            result = stdev._record(packet.base, packet.original["htf_sd"], datetime.now(timezone.utc),
                                   connection=conn, recovery_capture_id=capture.capture_id)
            if any(result[tf]["status"] != "VALID" for tf in ("D", "W")):
                raise ValueError(f"Original CAT supplement changed during recovery: {packet.base.event_id}")
        plan["capture_id"] = capture.capture_id
        cursor.execute(
            """INSERT INTO cat_historical_recovery_audit
               (plan_digest,source_sha256,packets,excluded_mrz_event_keys,impact)
               VALUES (%s,%s,%s,%s,%s) RETURNING recorded_at""",
            (expected_digest, source_sha, Json(provenance, dumps=_json), [], Json(plan, dumps=_json)),
        )
        return {"mode": "applied", **plan, "audit_recorded_at": cursor.fetchone()["recorded_at"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("manifest", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-plan-digest")
    parser.add_argument("--confirm-reviewed-batch", action="store_true")
    args = parser.parse_args()
    if args.apply != bool(args.expected_plan_digest and args.confirm_reviewed_batch):
        parser.error("Apply requires the reviewed digest and --confirm-reviewed-batch")
    if args.dry_run and (args.expected_plan_digest or args.confirm_reviewed_batch):
        parser.error("Write confirmations are only valid in apply mode")
    try:
        result = recover_history(Settings.from_env(), args.source, args.manifest,
                                 expected_digest=args.expected_plan_digest)
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, default=str, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
