"""Read-only DHR-1B experiment against an isolated backup restore.

This module has no write mode. Counterfactual observations and transitions exist
only in memory. The archived packet is validated from its original CSV.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import sys

from psycopg2.extras import RealDictCursor

from app.activation_feasibility import current_production_near_misses
from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_capture import digest, json_text
from app.cel_opportunities import OpportunityEvidence
from app.config import Settings
from app.db import transaction
from app.domain import Observation
from app.mrz_evidence import build_post_activation_evidence
from app.opportunity_intelligence import build_canonical_opportunity_evidence
from app.pressure import derive_current_pressure_regime
from app.reconciliation import DerivedStateReconciler, active_payload, compare_derived_state
from app.repository import transition_signature
from app.state_engine import replay_symbol
from app.stdev_evidence import METHODOLOGY, validate_evidence
from app.stdev_tracker import resolve_timeframes
from app.structure_breadth import StructureBreadth
from app.structural_intelligence import classify_structural_history
from app.unified_mss import UnifiedMssEvidence, aggregate_mss_groups, project_instrument
from scripts.recover_observation_batch import assert_isolated, inventory, plan_batch
from scripts.recovery_manifest import Batch, IDENTITY, read_json, source_entries


def archived_batch(directory):
    checksums = (directory / "SHA256SUMS").read_text().splitlines()
    artifacts = {}
    for line in checksums:
        expected, name = line.split("  ", 1)
        if Path(name).name != name or name in artifacts:
            raise ValueError("Invalid archive entry")
        raw = (directory / name).read_bytes()
        if sha256(raw).hexdigest() != expected:
            raise ValueError(f"Archive checksum differs: {name}")
        artifacts[name] = raw
    receipt_bytes = artifacts["evidence-verification.json"]
    receipt = read_json(receipt_bytes)
    csv_bytes = artifacts["tradingview-all-symbols.csv"]
    source_sha = sha256(csv_bytes).hexdigest()
    entries = {row["event_id"]: row for row in receipt["events"]}
    packets = source_entries(csv_bytes, list(entries))
    for packet in packets:
        archived = entries[packet.base.event_id]
        assert artifacts[archived["payload_file"]] == packet.entry["payload"].encode()
        assert archived["payload_sha256"] == packet.entry["payload_sha256"]
        assert packet.entry["supplement_status"] == {"D": "VALID", "W": "VALID"}
    return Batch({"batch_id": "dhr-1b-diagnostic-read-only", "source_sha256": source_sha,
                  "target": {"database": "isolated restore only"}}, sha256(receipt_bytes).hexdigest(), packets)


def transition_projection(replay, observations):
    by_id = {obs.event_id: obs for obs in observations}
    return [{**transition_signature(item),
             "instrument_tick": by_id[item.trigger_event_id].observation_price_tick,
             "received_at": by_id[item.trigger_event_id].received_at}
            for item in replay.transitions]


def transition_delta(before, after):
    def origins(rows):
        return {(row["event_type"], row["trigger_event_id"], row["activation_source"]): row for row in rows}

    a, b = origins(before), origins(after)
    return {
        "removed": [a[key]["event_key"] for key in sorted(a.keys() - b.keys())],
        "added": [b[key]["event_key"] for key in sorted(b.keys() - a.keys())],
        "changed": [
            {"origin": key, "fields": {field: [a[key][field], b[key][field]] for field in b[key]
                                     if field not in {"received_at", "instrument_tick"}
                                     and a[key].get(field) != b[key][field]}}
            for key in sorted(a.keys() & b.keys())
            if any(a[key].get(field) != b[key][field] for field in b[key]
                   if field not in {"received_at", "instrument_tick"})
        ],
    }


def support_delta(before, after):
    def origin(item):
        return item.event_type, item.trigger_event_id, item.new_mrz.activation_source

    baseline = {origin(item): item for item in before.transitions}
    changes = []
    for right in after.transitions:
        left = baseline.get(origin(right))
        if left and (left.formation_event_ids, left.decision_event_ids) != (right.formation_event_ids, right.decision_event_ids):
            changes.append({"origin": left.event_key, "formation_before": left.formation_event_ids,
                            "formation_after": right.formation_event_ids, "decision_before": left.decision_event_ids,
                            "decision_after": right.decision_event_ids})
    return changes


def pressure_projection(active, observations):
    evidence = build_post_activation_evidence(active, observations)
    state = derive_current_pressure_regime(evidence)
    return {"total": evidence.total_observation_count, "inside": evidence.inside_mrz_count,
            "above": evidence.above_mrz_count, "below": evidence.below_mrz_count,
            "external_up": evidence.above_envelope_count, "external_down": evidence.below_envelope_count,
            "qualified_events": [row.observation.event_id for row in evidence.external_observations],
            "current": asdict(state.state), "since": state.current_pressure_since,
            "last_evidence": state.latest_pressure_observed_at,
            "recent": [(row.observation.event_id, row.direction) for row in state.recent_evidence]}


def near_miss_changes(ordered, candidate, promote):
    """Find changed candidate sets across affected pre-activation prefixes."""
    comparison = []
    old = [obs for obs in ordered if obs.order_key < candidate.order_key]
    new = [*old, candidate]
    boundaries = [(candidate, True), *((obs, False) for obs in ordered if obs.order_key > candidate.order_key)]
    for boundary, inserted in boundaries:
        if not inserted:
            old.append(boundary)
            new.append(boundary)
        before = replay_symbol(old, promoted_activation=promote)
        after = replay_symbol(new, promoted_activation=promote)
        if before.active_mrz and after.active_mrz:
            # The active-history promotion gate suppresses both candidate sets.
            break
        a = current_production_near_misses(old, active_symbols={candidate.symbol} if before.active_mrz else set())
        b = current_production_near_misses(new, active_symbols={candidate.symbol} if after.active_mrz else set())
        if a != b:
            comparison.append({"cutoff": boundary.observed_at, "baseline": a, "counterfactual": b})
    return comparison


def observation_visibility(symbol, events, episodes, observations, candidate):
    by_id = {obs.event_id: obs for obs in observations}
    native_mrz = [{**row, "trigger_received_at": by_id[row["trigger_event_id"]].received_at,
                   "instrument_tick": by_id[row["trigger_event_id"]].observation_price_tick} for row in events]
    inputs = {"mrz_events": native_mrz, "near_miss_episodes": episodes, "observations": (*observations, candidate)}
    before = build_canonical_opportunity_evidence(inputs, symbol, candidate.received_at - timedelta(microseconds=1))
    at = build_canonical_opportunity_evidence(inputs, symbol, candidate.received_at)
    return {"visible_before": any(row["canonical_event_id"] == candidate.event_id
                                  for row in (before or {}).get("observation_events", ())),
            "at_boundary": next(row for row in at["observation_events"] if row["canonical_event_id"] == candidate.event_id),
            "existing_mrz_unchanged": (before or {}).get("lifecycles", []) == at["lifecycles"]}


def per_symbol(cursor, ledger, checkpoint, packet, actual_unified, recovery_clock, settings):
    base = packet.base
    snapshot = DerivedStateReconciler._read_symbol(cursor, base.symbol)
    actual = snapshot.observations
    tick = base.price_tick(settings.symbol_ticks)
    counterfactual = Observation(id=max(obs.id for obs in actual) + 1, received_at=base.observed_at,
                                 observation_price_tick=tick, **{key: getattr(base, key) for key in IDENTITY})
    candidate = replace(counterfactual, received_at=recovery_clock)
    control = replay_symbol(actual, promoted_activation=snapshot.promoted_activation)
    with_insert = (*actual, counterfactual)
    chronological = replay_symbol(with_insert, promoted_activation=snapshot.promoted_activation)
    knowledge = replay_symbol((*actual, candidate), promoted_activation=snapshot.promoted_activation)
    a_rows = transition_projection(control, actual)
    b_rows = transition_projection(chronological, with_insert)
    c_rows = transition_projection(knowledge, (*actual, candidate))
    instrument = actual_unified["canonical_instrument_id"]
    b_structure = classify_structural_history(b_rows, checkpoint_ordered=True)
    a_structure = classify_structural_history(a_rows, checkpoint_ordered=True)
    a_mss = project_instrument(base.symbol, instrument, a_rows, include_regime=True)
    b_mss = project_instrument(base.symbol, instrument, b_rows, include_regime=True)

    cursor.execute("""SELECT epoch_id, publication_no, recorded_at FROM cel_publication
                      WHERE recorded_at < %s ORDER BY recorded_at DESC LIMIT 1""", (base.observed_at,))
    prior = cursor.fetchone()
    historical = ledger.read(Checkpoint(prior["epoch_id"], prior["publication_no"]),
                             symbol=base.symbol, _publication_cursor=cursor) if prior else []
    sealed = ledger.read(checkpoint, symbol=base.symbol, history=True, _publication_cursor=cursor)
    sources = {row["version_id"]: row["observation_event_id"] for row in sealed if row["kind"] == "OBSERVATION"}
    sealed_structural = [{**{key: row[key] for key in (
        "evidence_id", "version_id", "digest", "publication_no", "effect", "occurred_at", "verification",
    )}, "roles": dict(Counter(edge["role"] for edge in row["supports"])),
        "decision_observations": [sources[edge["support_version_id"]] for edge in row["supports"]
                                  if edge["role"] == "decision_observation"]}
        for row in sealed if row["kind"] != "OBSERVATION"]
    operational = OpportunityEvidence(ledger, checkpoint).symbol(base.symbol, cursor=cursor)
    cursor.execute("""SELECT to_jsonb(p) AS pivot, v.versions, to_jsonb(c) AS consumption
                      FROM cel_pivot p LEFT JOIN cel_pivot_consumption c USING(pivot_id)
                      LEFT JOIN LATERAL (SELECT jsonb_agg(to_jsonb(v) ORDER BY v.publication_no) AS versions
                                         FROM cel_pivot_version v WHERE v.pivot_id=p.pivot_id) v ON true
                      WHERE p.instrument_id=%s ORDER BY p.pivot_id""", (instrument,))
    journal = cursor.fetchall()
    cursor.execute("SELECT * FROM current_production_near_miss_episodes WHERE symbol=%s ORDER BY id", (base.symbol,))
    episodes = cursor.fetchall()
    cursor.execute("SELECT count(*) AS count FROM stdev_observation_receipt s JOIN observations o USING(event_id) WHERE o.symbol=%s",
                   (base.symbol,))
    receipt_count = cursor.fetchone()["count"]
    original = read_json(packet.entry["payload"], exact=True)["htf_sd"]
    tags = validate_evidence(original, base.observed_at, base.observation_price)
    simulated_receipt = {"timeframes": tags, "methodology": METHODOLOGY, "evidence_version": original["version"],
                         "reference_policy": original["reference_policy"], "first_known_at": recovery_clock}
    stdev = resolve_timeframes([simulated_receipt], base.route, base.observation_price)

    return {
        "source": {key: val for key, val in packet.entry.items() if key != "payload"},
        "position": {"observations": len(actual), "occurrence_before": sum(obs.observed_at < base.observed_at for obs in actual),
                     "known_before": sum(obs.received_at < base.observed_at and obs.observed_at < base.observed_at for obs in actual),
                     "ties": [asdict(obs) for obs in actual if obs.observed_at == base.observed_at],
                     "previous": [asdict(obs) for obs in actual if obs.observed_at < base.observed_at][-2:],
                     "following": [asdict(obs) for obs in actual if obs.observed_at > base.observed_at]},
        "path_a": {"current_mrz": active_payload(snapshot.active_mrz), "native_events": snapshot.events,
                   "near_miss_episodes": episodes, "promotion_origin": active_payload(snapshot.promoted_activation),
                   "known_prior": {"checkpoint": prior, "visible": dict(Counter(row["kind"] for row in historical)),
                                   "active_states": [row["payload"]["native"] for row in historical if row["kind"] in
                                                     {"MRZ_ACTIVATED", "MRZ_MIGRATED"}], "sha256": digest(historical)},
                   "sealed_current_sha256": digest(sealed), "sealed_structural_versions": sealed_structural,
                   "pivot_journal": journal, "verified_mss_and_lifecycles": operational,
                   "current_unified": actual_unified, "stdev_receipt_count": receipt_count,
                   "native_reconcile_control": compare_derived_state(snapshot, control),
                   "pressure": pressure_projection(snapshot.active_mrz, actual)},
        "path_b": {"delta_from_persisted": transition_delta(snapshot.events, b_rows),
                   "delta_from_control": transition_delta(a_rows, b_rows),
                   "active_before": active_payload(control.active_mrz), "active_after": active_payload(chronological.active_mrz),
                   "support_changes": support_delta(control, chronological),
                   "near_miss_prefix_changes": near_miss_changes(actual, counterfactual, snapshot.promoted_activation),
                   "structure_before": a_structure, "structure_after": b_structure,
                   "mss_before": a_mss, "mss_after": b_mss,
                   "pressure_before": pressure_projection(control.active_mrz, actual),
                   "pressure_after": pressure_projection(chronological.active_mrz, with_insert)},
        "path_c": {"status": "diagnostic_only", "simulated_recovery_knowledge_at": recovery_clock,
                   "map_overlay_visibility": observation_visibility(base.symbol, snapshot.events, episodes, actual, candidate),
                   "delta_from_counterfactual": transition_delta(b_rows, c_rows),
                   "pressure_preserving_latest_authority": pressure_projection(snapshot.active_mrz, (*actual, candidate)),
                   "stdev_tags": stdev, "new_receipt_or_publication": None},
    }


def analyze(settings, directory):
    batch = archived_batch(directory)
    ledger = CanonicalEvidenceLedger(settings.database_url)
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        identity = assert_isolated(cursor, {"system_identifier": ""}, settings.database_url)
        cursor.execute("SELECT head, epoch_id, clock_timestamp() AS test_clock FROM cel_epoch WHERE active")
        current = cursor.fetchone()
        checkpoint = Checkpoint(current["epoch_id"], current["head"])
        sealed = OpportunityEvidence(ledger, checkpoint, live=True)
        cursor.execute("SELECT recorded_at FROM cel_publication WHERE epoch_id=%s AND publication_no=%s",
                       (checkpoint.epoch_id, checkpoint.publication_no))
        as_of = cursor.fetchone()["recorded_at"]
        cursor.execute("SELECT id, name, member_symbols FROM saved_symbol_groups ORDER BY id")
        groups = cursor.fetchall()
        group_symbols = sorted(set(batch.symbols).union(s for group in groups for s in group["member_symbols"]))
        states = UnifiedMssEvidence(ledger).project(cursor, sealed, sealed._scope(cursor), group_symbols, include_regime=True)
        starting_fingerprints = inventory(cursor)
        items = [per_symbol(cursor, ledger, checkpoint, packet, states[packet.base.symbol], current["test_clock"], settings)
                 for packet in batch.packets]
        plan = plan_batch(cursor, batch, settings)
        aggregates = {window: aggregate_mss_groups(groups, states, window, as_of) for window in ("24H", "5D", "20D")}
        breadth = StructureBreadth(ledger, checkpoint, live=False).read(as_of, cursor=cursor)
        assert inventory(cursor) == starting_fingerprints
        return {"mode": "isolated-read-only-diagnostic", "restore_database": identity["database"],
                "checkpoint": checkpoint.token, "checkpoint_recorded_at": as_of, "plan_blockers": plan["blockers"],
                "protected_fingerprints": {name: digest(sorted(rows.items())) for name, rows in starting_fingerprints.items()},
                "baseline_mss_breadth": aggregates, "baseline_structure_breadth": breadth["windows"], "symbols": items}


if __name__ == "__main__":
    print(json_text(analyze(Settings.from_env(), Path(sys.argv[1]))))
