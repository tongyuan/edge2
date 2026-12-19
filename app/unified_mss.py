"""Authoritative unified MSS lifecycle projection.

CEL's append-only publisher and historical replay remain the authority for
sealed evidence. This read model never publishes, consumes or queues anything.
"""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5
import json

from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_opportunities import OpportunityEvidence
from app.cel_replay import CanonicalReplay
from app.migration_regime import reconstruct_regime
from app.mss_rules import first_crossing
from app.repository import LOCATION_HISTORY_WINDOWS
from app.structural_intelligence import classify_structural_history
from app.validation import normalize_symbol


MIGRATION = "MRZ_MIGRATED"
ACTIVATION = "MRZ_ACTIVATED"
LIFECYCLE_VERSION = "MSS-LIFECYCLE-4"
ANCHOR_UNAVAILABLE = "unavailable_originating_invalidation_pivot"


def stable_id(kind, *parts):
    return str(uuid5(NAMESPACE_URL, f"edge/{kind}/" + json.dumps(parts, separators=(",", ":"))))


def state_ref(state):
    return {
        "native_key": state["event_key"], "trigger_origin": state["trigger_event_id"],
        "sequence": state["sequence"], "occurred_at": state["occurred_at"].isoformat(),
        "type": state["event_type"], "midpoint": str(state["new_core_mrz_midpoint"]),
        "tick": str(state["instrument_tick"]),
        "lower": str(state["new_core_mrz_lower"]), "upper": str(state["new_core_mrz_upper"]),
        "evidence_id": state.get("evidence_id"), "version_id": state.get("version_id"),
        "publication_no": state.get("publication_no"),
        "native_recorded_at": state["created_at"].isoformat() if state.get("created_at") else None,
        "publication_recorded_at": state["publication_recorded_at"].isoformat() if state.get("publication_recorded_at") else None,
        "source_received_at": state["received_at"].isoformat() if state.get("received_at") else None,
    }


def chain_problem(row, previous, position):
    if row.get("canonical_position", row["sequence"]) != position:
        return "missing_or_ambiguous_native_sequence"
    if row["event_type"] == "ROUTE_CHANGED":
        if (previous and previous["event_type"] == MIGRATION
                and row["trigger_event_id"] == previous["trigger_event_id"]
                and row["occurred_at"] == previous["occurred_at"]
                and row["new_core_mrz_midpoint"] == previous["new_core_mrz_midpoint"]):
            return None
        return "orphan_route_change"
    if not row["instrument_tick"] or row["instrument_tick"] <= 0:
        return "missing_trigger_tick"
    if row["new_core_mrz_midpoint"] != (row["new_core_mrz_lower"] + row["new_core_mrz_upper"]) / 2:
        return "invalid_canonical_midpoint"
    if not previous:
        return None if row["event_type"] == ACTIVATION else "missing_activation"
    if row["event_type"] != MIGRATION:
        return "unresolved_activation_lineage"
    if row["occurred_at"] <= previous["occurred_at"]:
        return "ambiguous_migration_order"
    if (row["old_core_mrz_lower"], row["old_core_mrz_upper"], row["previous_route_owner"]) != (
            previous["new_core_mrz_lower"], previous["new_core_mrz_upper"], previous["route_owner"]):
        return "missing_or_mismatched_predecessor"
    return None


def originating_invalidation_pivot(prefix, current, positions, broken, direction, blocked_anchors, require_published):
    """Freeze the actual originating swing, including confirmation at the break.

    The immediately preceding swing of the requisite side must be an eligible
    confirmed HL/LL/EL or LH/HH/EH after the broken pivot. Never search past an
    intervening ineligible swing to manufacture an anchor.
    """
    eligible = {"HL", "LL", "EL"} if direction == "BUY" else {"LH", "HH", "EH"}
    side = {"LOW", "HL", "LL", "EL"} if direction == "BUY" else {"HIGH", "HH", "LH", "EH"}
    chain = [*prefix, current]
    indexed = {**positions, current["event_key"]: len(prefix)}
    turns = classify_structural_history(chain, checkpoint_ordered=True)["pivots"]
    swing = next((pivot for pivot in reversed(turns) if pivot["type"] in side and
                  pivot["maturity"] == "confirmed" and indexed[pivot["pivot_event_key"]] > positions[broken["event_key"]]), None)
    if not swing or swing["type"] not in eligible:
        return None
    anchor = chain[indexed[swing["pivot_event_key"]]]
    confirmation = chain[indexed[swing["confirmation_event_key"]]]
    if anchor["trigger_event_id"] in blocked_anchors:
        return None
    if require_published:
        publications = [row.get("publication_no") for row in (anchor, confirmation, current)]
        if not all(publications) or not publications[0] <= publications[1] <= publications[2]:
            return None
    return {**state_ref(anchor), "classification": swing["type"], "confirmation": state_ref(confirmation)}


def scan_mss(symbol, instrument_id, rows, *, verified=(), blocked_anchors=frozenset(), require_published=False):
    """Replay strictly preceding prefixes using the canonical pivot classifier."""
    prefix = []
    positions = {}
    events = []
    consumed = set()
    seen_origins = set()
    reasons = set()
    verified_by_origin = {
        (event["direction"], event["trigger_origin"], event["anchor_origin"]): event for event in verified
    }
    remaining = set(verified_by_origin)
    sealed_triggers = {event["trigger_origin"] for event in verified}
    unresolved = []
    for position, current in enumerate(rows, 1):
        previous = prefix[-1] if prefix else None
        if problem := chain_problem(current, previous, position):
            reasons.add(problem)
            break
        if current["event_type"] == "ROUTE_CHANGED":
            continue
        if require_published and not current.get("version_id"):
            reasons.add("unpublished_notification_reference")
            break
        origin_key = (current["event_type"], current["trigger_event_id"])
        if origin_key in seen_origins:
            reasons.add("ambiguous_migration_identity")
            break
        seen_origins.add(origin_key)
        if current.get("material_conflict"):
            reasons.add("native_and_sealed_evidence_disagree")
            break
        if current["event_type"] == MIGRATION and previous["event_type"] == MIGRATION:
            movement = current["new_core_mrz_midpoint"] - previous["new_core_mrz_midpoint"]
            if movement:
                direction = "BUY" if movement > 0 else "SELL"
                target = "LH" if direction == "BUY" else "HL"
                pivots = classify_structural_history(prefix, checkpoint_ordered=True)["pivots"]
                opposing = [pivot for pivot in pivots if pivot["type"] == target and pivot["maturity"] == "confirmed"]
                if opposing:
                    pivot = opposing[-1]
                    anchor = prefix[positions[pivot["pivot_event_key"]]]
                    confirmation_index = positions[pivot["confirmation_event_key"]]
                    confirmation = prefix[confirmation_index]
                    consumption_key = (direction, anchor["trigger_event_id"])
                    proof = first_crossing(previous, current, anchor, direction, prefix[confirmation_index + 1:])
                    if proof.qualifying and consumption_key not in consumed:
                        origin = (direction, current["trigger_event_id"], anchor["trigger_event_id"])
                        seal = verified_by_origin.get(origin)
                        sealed_mismatch = seal and (
                            seal["confirmation_origin"] != confirmation["trigger_event_id"]
                            or Decimal(seal["proof"]["migration_midpoint"]) != current["new_core_mrz_midpoint"]
                            or Decimal(seal["proof"]["broken_reference"]["midpoint"]) != anchor["new_core_mrz_midpoint"]
                            or datetime.fromisoformat(seal["proof"]["occurred_at"]) != current["occurred_at"]
                        )
                        competing_reference = seal is None and current["trigger_event_id"] in sealed_triggers
                        blocked = anchor["trigger_event_id"] in blocked_anchors or sealed_mismatch or competing_reference
                        if blocked:
                            reasons.add("unresolved_pivot_lineage")
                            unresolved.append({"direction": direction, "trigger": state_ref(current),
                                               "broken_pivot": state_ref(anchor), "reason": "unresolved_pivot_lineage"})
                        else:
                            consumed.add(consumption_key)
                            remaining.discard(origin)
                            comparison = positions[pivot["comparison_event_key"]]
                            start = max(0, min(comparison - 1, positions[pivot["pivot_event_key"]] - 1))
                            invalidation_pivot = originating_invalidation_pivot(prefix, current, positions, anchor, direction, blocked_anchors, require_published)
                            event = {
                                "mss_id": stable_id("unified-mss", instrument_id, direction, origin[1], origin[2]),
                                "symbol": symbol, "canonical_instrument_id": instrument_id,
                                "direction": direction,
                                "event_type": "BULLISH_MSS" if direction == "BUY" else "BEARISH_MSS",
                                "occurred_at": current["occurred_at"].isoformat(),
                                "trigger": state_ref(current), "confirmation": state_ref(confirmation),
                                "preceding_migration": state_ref(previous),
                                "broken_pivot": {**state_ref(anchor), "classification": target},
                                "invalidation_pivot": invalidation_pivot,
                                "lifecycle_version": LIFECYCLE_VERSION,
                                "comparison_pivot": state_ref(prefix[comparison]),
                                "supporting_sequence": [state_ref(row) for row in prefix[start:]] + [state_ref(current)],
                                "first_crossing": {
                                    "previous_side": proof.previous_side, "trigger_side": proof.trigger_side,
                                    "movement": str(proof.movement), "earlier_crossings": list(proof.earlier_crossings),
                                },
                                "coverage": "available_canonical_prefix",
                                "provenance": {
                                    "basis": "sealed_proof" if seal else "chronological_projection",
                                    "original_knowledge_time": None, "detector_version": pivot["detector_version"],
                                    "sealed_proof": seal["proof"] if seal else None,
                                },
                            }
                            events.append(event)
        positions[current["event_key"]] = len(prefix)
        prefix.append(current)
    # The existing immutable event stays accessible even if the current path no
    # longer establishes the same break. Its support cannot initialize a state.
    if remaining:
        reasons.add("sealed_event_not_reconciled_to_current_chain")
    retained = [retained_event(instrument_id, verified_by_origin[key]) for key in sorted(remaining)]
    return events, prefix, sorted(reasons), unresolved, retained


def retained_event(instrument_id, event):
    """Keep immutable verified evidence inspectable during a current-source hold."""
    seal = event["proof"]
    return {
        **seal,
        "mss_id": stable_id("unified-mss", instrument_id, event["direction"],
                            event["trigger_origin"], event["anchor_origin"]),
        "trigger": {**seal["trigger_evidence"], "trigger_origin": event["trigger_origin"],
                    "occurred_at": seal["occurred_at"], "midpoint": seal["migration_midpoint"]},
        "broken_pivot": {**seal["broken_reference"], "trigger_origin": event["anchor_origin"],
                         "classification": seal["broken_reference"]["type"]},
        "confirmation": {"trigger_origin": event["confirmation_origin"],
                         "version_id": seal["broken_reference"]["confirmation_version_id"]},
        "preceding_migration": {"version_id": seal["previous_migration_version_id"]},
        "supporting_sequence": seal["broken_reference"]["input_versions"],
        "first_crossing": None,
        "coverage": "retained_sealed_proof_current_chain_unresolved",
        "invalidation_pivot": None, "lifecycle_version": LIFECYCLE_VERSION,
        "provenance": {"basis": "sealed_proof", "sealed_proof": seal, "original_knowledge_time": None},
    }


def replay_mss_lifecycle(states, events, *, retained=(), reasons=(), as_of=None):
    """One validity fold over canonical migrations, with no directional authority.

    The first invalidation is permanent. Held evidence retains its break
    identity but cannot claim a currently intact reference.
    """
    events_by_trigger = defaultdict(list)
    for event in events:
        events_by_trigger[event["trigger"]["native_key"]].append(event)
    records = {}
    intact = {}
    invalidations = []
    for migration in states:
        if migration["event_type"] != MIGRATION:
            continue
        midpoint = Decimal(migration["new_core_mrz_midpoint"])
        for mss_id, event in list(intact.items()):
            threshold = Decimal(event["invalidation_pivot"]["midpoint"])
            invalid = midpoint < threshold if event["direction"] == "BUY" else midpoint > threshold
            if not invalid:
                continue
            reference = state_ref(migration)
            elapsed = (migration["occurred_at"] - datetime.fromisoformat(event["occurred_at"])).total_seconds()
            invalidation = {
                # Retain the existing identity namespace across rule refinements.
                "event_id": stable_id("unified-mss-invalidation-v2", mss_id),
                "lifecycle_version": LIFECYCLE_VERSION,
                "mss_id": mss_id, "symbol": event["symbol"],
                "canonical_instrument_id": event["canonical_instrument_id"],
                "direction": event["direction"],
                "event_type": ("BULLISH_MSS_INVALIDATED" if event["direction"] == "BUY"
                               else "BEARISH_MSS_INVALIDATED"),
                "occurred_at": reference["occurred_at"], "original_occurred_at": event["occurred_at"],
                "broken_pivot": event["broken_pivot"], "invalidation_pivot": event["invalidation_pivot"],
                "original_trigger": event["trigger"],
                "trigger": reference, "lifecycle_duration_seconds": elapsed,
                "provenance": {
                    "basis": "canonical_migration_projection",
                    "publication_recorded_at": reference["publication_recorded_at"],
                    "original_knowledge_time": None,
                },
            }
            event.update(validity="INVALIDATED", invalidation=invalidation, lifecycle_duration_seconds=elapsed)
            invalidations.append(invalidation)
            del intact[mss_id]
        for event in events_by_trigger.get(migration["event_key"], ()):
            anchor = event.get("invalidation_pivot")
            record = {**event, "lifecycle_version": LIFECYCLE_VERSION,
                      "validity": "INTACT" if anchor else "UNRESOLVED", "invalidation": None}
            records[event["mss_id"]] = record
            if anchor:
                intact[event["mss_id"]] = record
            else:
                record.update(validity_reason=ANCHOR_UNAVAILABLE, lifecycle_duration_seconds=None)

    boundary = as_of if as_of is not None else states[-1]["occurred_at"] if states else None
    for event in intact.values():
        event["lifecycle_duration_seconds"] = max(
            0, (boundary - datetime.fromisoformat(event["occurred_at"])).total_seconds()
        ) if boundary else None
        if reasons:
            event["validity"] = "UNRESOLVED"
    for event in retained:
        records[event["mss_id"]] = {**event, "validity": "UNRESOLVED",
                                    "invalidation": None, "lifecycle_duration_seconds": None}

    history = sorted(records.values(), key=event_order)
    confirmed_intact = [event for event in history if event["validity"] == "INTACT"]
    return {
        "mss_history": history, "invalidation_events": sorted(
            invalidations, key=lambda event: (event["occurred_at"], event["event_id"])),
        "intact_mss": confirmed_intact,
        "intact_counts": {key: sum(event["direction"] == key for event in confirmed_intact)
                          for key in ("BUY", "SELL")},
        "evaluated_through": boundary.isoformat() if boundary else None,
        "lifecycle_version": LIFECYCLE_VERSION,
    }


def hold_material_lifecycle(lifecycle, prior):
    """Retain pre-correction invalidations and explicitly hold revised evidence."""
    records = {event["mss_id"]: {**event, "validity": "UNRESOLVED", "invalidation": None}
               for event in lifecycle["mss_history"]}
    invalidations = []
    if prior:
        invalidations = prior["invalidation_events"]
        for original in prior["mss_history"]:
            if original["validity"] == "INVALIDATED":
                records[original["mss_id"]] = original
            elif original["mss_id"] not in records:
                records[original["mss_id"]] = {**original, "validity": "UNRESOLVED", "invalidation": None}
    return {**lifecycle, "mss_history": sorted(records.values(), key=event_order),
            "invalidation_events": invalidations, "intact_mss": [], "intact_counts": {"BUY": 0, "SELL": 0}}


def replay_opportunities(states, events, lifecycle=None):
    """Legacy presentation compatibility. Validity is supplied by the MSS fold."""
    if lifecycle is None:
        lifecycle = replay_mss_lifecycle(states, events)
    by_trigger = {event["trigger"]["native_key"]: event for event in events}
    invalidations = defaultdict(list)
    for event in lifecycle["invalidation_events"]:
        invalidations[event["trigger"]["native_key"]].append(event)
    lifecycles = []
    active = None
    supports = {}
    for migration in states:
        if migration["event_type"] != MIGRATION:
            continue
        event = by_trigger.get(migration["event_key"])
        invalidated = []
        for invalidation in invalidations[migration["event_key"]]:
            support = supports[invalidation["mss_id"]]
            support["invalidation"] = invalidation["trigger"]
            support["structurally_intact"] = False
            invalidated.append(support)

        if active:
            affected = [item["mss_id"] for item in invalidated if item["opportunity_id"] == active["opportunity_id"]]
            if affected:
                active["transitions"].append({"action": "support_invalidated", "migration": state_ref(migration),
                                              "mss_ids": affected})
            opposite = event and event["direction"] != active["direction"]
            if opposite or not any(item["structurally_intact"] for item in active["supports"]):
                active["closure"] = {"reason": "opposing_mss" if opposite else "structural_invalidation",
                                     "migration": state_ref(migration), "invalidated_mss_ids": affected,
                                     "opposing_mss_id": event["mss_id"] if opposite else None}
                active = None

        if event:
            if active is None:
                active = {
                    "opportunity_id": stable_id("unified-opportunity", event["mss_id"]),
                    "direction": event["direction"], "commenced_at": event["occurred_at"],
                    "forming_mss_id": event["mss_id"], "supports": [], "transitions": [], "closure": None,
                }
                lifecycles.append(active)
            action = "reinforced" if active["supports"] else "formed"
            active["latest_supporting_mss_id"] = event["mss_id"]
            support = {
                "mss_id": event["mss_id"], "opportunity_id": active["opportunity_id"],
                "direction": event["direction"], "reference": event.get("invalidation_pivot"),
                "structurally_intact": True, "invalidation": None,
            }
            active["supports"].append(support)
            supports[event["mss_id"]] = support
            active["transitions"].append({"action": action, "mss_id": event["mss_id"], "migration": state_ref(migration)})

    for lifecycle in lifecycles:
        for support in lifecycle["supports"]:
            support["active_lifecycle_eligible"] = lifecycle is active and support["structurally_intact"]
        lifecycle["intact_support_count"] = sum(item["structurally_intact"] for item in lifecycle["supports"])
        lifecycle["supporting_mss_ids"] = [item["mss_id"] for item in lifecycle["supports"]]
    return lifecycles, active


def project_instrument(symbol, instrument_id, rows, *, verified=(), blocked_anchors=frozenset(),
                       limitations=(), include_regime=False,
                       require_published=False, as_of=None, prior_lifecycle=None):
    events, usable_states, reasons, unresolved, retained = scan_mss(
        symbol, instrument_id, rows if instrument_id else (), verified=verified, blocked_anchors=blocked_anchors,
        require_published=require_published,
    )
    # The regime consumes only qualified breaks and structural invalidations.
    # Operational CEL opportunity reconciliation is separate from MSS validity.
    regime_limitations = sorted(set(reasons) | ({"unresolved_instrument_identity"} & set(limitations)))
    reasons = sorted(set(reasons).union(limitations))
    lifecycle = replay_mss_lifecycle(usable_states, events, retained=retained, reasons=reasons, as_of=as_of)
    regime = reconstruct_regime(usable_states, events, lifecycle["invalidation_events"],
                                limitations=regime_limitations) if include_regime else None
    if "unresolved_mss_invalidation_lineage" in reasons:
        lifecycle = hold_material_lifecycle(lifecycle, prior_lifecycle)
    anchor_holds = [event["mss_id"] for event in lifecycle["mss_history"] if event.get("validity_reason") == ANCHOR_UNAVAILABLE]
    display_reasons = sorted(set(reasons) | ({ANCHOR_UNAVAILABLE} if anchor_holds else set()))
    status = "reconciliation_required" if display_reasons else "available" if rows else "no_mrz_history"
    return {
        "symbol": symbol, "canonical_instrument_id": instrument_id, "coverage": {"status": status, "reasons": display_reasons, "unresolved_invalidation_mss_ids": anchor_holds},
        **lifecycle, "unresolved": unresolved,
        **({"migration_regime": regime} if regime is not None else {}),
    }


def aggregate_groups(groups, instruments, window, as_of):
    """Count occurrences by window and opportunities by canonical instrument."""
    start = as_of - LOCATION_HISTORY_WINDOWS[window]
    unique_events = {}
    unique_directions = {"BUY": set(), "SELL": set()}
    result = []
    for group in groups:
        contributors = {"BUY": {}, "SELL": {}}
        tracker = {}
        withheld = []
        members = list(dict.fromkeys(normalize_symbol(value) for value in group["member_symbols"]))
        for symbol in members:
            data = instruments[symbol]
            if data["coverage"]["status"] == "reconciliation_required":
                withheld.append(symbol)
            for event in data["mss_history"]:
                if start < datetime.fromisoformat(event["occurred_at"]) <= as_of:
                    tracker[event["mss_id"]] = event
            if current := data["current_opportunity"]:
                contributors[current["direction"]][data["canonical_instrument_id"]] = {
                    "symbol": symbol, **current,
                }
        unique_events.update(tracker)
        for direction in unique_directions:
            unique_directions[direction].update(contributors[direction])
        result.append({
            "group_id": group["id"], "name": group["name"], "member_count": len(members),
            "mss_count": len(tracker), "mss_events": sorted(tracker.values(), key=event_order),
            "opportunity_counts": {key: len(value) for key, value in contributors.items()},
            "qualifying_members": {key: list(value.values()) for key, value in contributors.items()},
            "reconciliation_members": withheld,
        })
    return {
        "window": window, "activity_as_of": as_of.isoformat(),
        "mss_count": len(unique_events), "mss_events": sorted(unique_events.values(), key=event_order),
        "buy_unique_symbols": len(unique_directions["BUY"]), "sell_unique_symbols": len(unique_directions["SELL"]),
        "buy_groups": sum(bool(group["opportunity_counts"]["BUY"]) for group in result),
        "sell_groups": sum(bool(group["opportunity_counts"]["SELL"]) for group in result),
        "groups": result,
    }


def tracker_events(data, start, end):
    """Only intact original breaks and invalidations at their own occurrence."""
    breaks = ({**event, "event_id": event["mss_id"], "category": event["direction"]}
              for event in data["intact_mss"])
    invalidations = ({**event, "category": event["direction"] + "_INV"}
                     for event in data["invalidation_events"])
    return sorted(
        (event for event in (*breaks, *invalidations)
         if start < datetime.fromisoformat(event["occurred_at"]) <= end),
        key=lambda event: (event["occurred_at"], event["event_id"]),
    )


def aggregate_mss_groups(groups, instruments, window, as_of):
    """Directional group breadth can overlap; count instruments once per side."""
    start = as_of - LOCATION_HISTORY_WINDOWS[window]
    categories = ("BUY", "SELL", "BUY_INV", "SELL_INV")
    directions = ("BUY", "SELL")
    members_by_direction = {key: {} for key in directions}
    all_events = {}
    result = []
    for group in groups:
        members = list(dict.fromkeys(normalize_symbol(value) for value in group["member_symbols"]))
        contributors = {key: {} for key in directions}
        tracker = {}
        withheld = []
        member_data = {}
        for symbol in members:
            data = instruments[symbol]
            instrument_id = data["canonical_instrument_id"]
            if data["coverage"]["status"] == "reconciliation_required":
                withheld.append(symbol)
            events = tracker_events(data, start, as_of)
            tracker.update({event["event_id"]: event for event in events})
            member_data[symbol] = {
                "symbol": symbol, "canonical_instrument_id": instrument_id,
                "intact_counts": data["intact_counts"], "coverage": data["coverage"],
                "tracker_counts": {key: sum(event["category"] == key for event in events) for key in categories},
            }
            for direction in directions:
                if not instrument_id or not data["intact_counts"][direction]:
                    continue
                member = {"symbol": symbol, "canonical_instrument_id": instrument_id,
                          "intact_count": data["intact_counts"][direction],
                          "intact_mss": [e for e in data["intact_mss"] if e["direction"] == direction]}
                contributors[direction][instrument_id] = member
        all_events.update(tracker)
        for direction in directions:
            members_by_direction[direction].update(contributors[direction])
        result.append({
            "group_id": group["id"], "name": group["name"], "member_count": len(members),
            "tracker_total": len(tracker), "tracker_events": sorted(tracker.values(), key=lambda e: (e["occurred_at"], e["event_id"])),
            "tracker_counts": {key: sum(event["category"] == key for event in tracker.values()) for key in categories},
            "intact_symbol_counts": {key: len(value) for key, value in contributors.items()},
            "intact_members": {key: list(value.values()) for key, value in contributors.items()},
            "members": member_data, "reconciliation_members": withheld,
        })
    return {
        "window": window, "activity_as_of": as_of.isoformat(), "tracker_total": len(all_events),
        "tracker_events": sorted(all_events.values(), key=lambda e: (e["occurred_at"], e["event_id"])),
        "tracker_counts": {key: sum(event["category"] == key for event in all_events.values()) for key in categories},
        "intact_unique_symbols": {key: len(members_by_direction[key]) for key in directions},
        "intact_groups": {key: sum(bool(group["intact_symbol_counts"][key]) for group in result) for key in directions},
        "groups": result,
    }


def event_order(event):
    return event["occurred_at"], event["mss_id"]


class UnifiedMssEvidence:
    """Read-only, repeatable snapshot of the latest source and immutable proof."""

    def __init__(self, ledger: CanonicalEvidenceLedger):
        self.ledger = ledger

    def read(self, symbol=None, *, window="24H", activity_as_of=None, include_regime=False, regime_symbols=None):
        with self.ledger._read() as cursor:
            cursor.execute("SELECT epoch_id, head, statement_timestamp() AS evaluated_at FROM cel_epoch WHERE active")
            current = cursor.fetchone()
            if not current or not current["head"]:
                raise KeyError("active CEL checkpoint")
            checkpoint = Checkpoint(current["epoch_id"], current["head"])
            sealed = OpportunityEvidence(self.ledger, checkpoint, live=True)
            scope = sealed._scope(cursor)
            groups = []
            if regime_symbols is not None:
                wanted = sorted({normalize_symbol(symbol) for symbol in regime_symbols})
            elif symbol is None:
                cursor.execute("SELECT id, name, member_symbols FROM saved_symbol_groups ORDER BY id")
                groups = cursor.fetchall()
                wanted = sorted({normalize_symbol(s) for row in groups for s in row["member_symbols"]})
            else:
                symbol = normalize_symbol(symbol)
                wanted = [symbol]
            evaluations = self.project(cursor, sealed, scope, wanted, include_regime=include_regime or regime_symbols is not None, as_of=current["evaluated_at"])
            if regime_symbols is not None:
                return {key: item["migration_regime"] for key, item in evaluations.items()}
            meta = {
                "scope": "latest", "source_checkpoint": checkpoint.token,
                "evaluated_at": current["evaluated_at"].isoformat(),
            }
            if symbol is not None:
                return {**meta, **evaluations[symbol]}
            return {**meta, **aggregate_mss_groups(groups, evaluations, window, activity_as_of or current["evaluated_at"])}

    def global_history(self):
        """Read canonical break and invalidation history independently of the Inbox."""
        with self.ledger._read() as cursor:
            cursor.execute("SELECT epoch_id,head,statement_timestamp() AS evaluated_at FROM cel_epoch WHERE active")
            current = cursor.fetchone()
            if not current or not current["head"]:
                return [], None
            checkpoint = Checkpoint(current["epoch_id"], current["head"])
            cursor.execute("SELECT symbol FROM instruments UNION SELECT symbol FROM cel_instrument ORDER BY 1")
            symbols = [row["symbol"] for row in cursor.fetchall()]
            sealed = OpportunityEvidence(self.ledger, checkpoint, live=True)
            data = self.project(cursor, sealed, sealed._scope(cursor), symbols, as_of=current["evaluated_at"])
            return [event for row in data.values()
                    for event in (*row["mss_history"], *row["invalidation_events"])], checkpoint.token

    def _material_lifecycle_changes(self, cursor, checkpoint, symbols):
        """A historical geometry rewrite cannot silently restore a prior MSS.

        Leave the active lifecycle unresolved if the sealed migration lineage
        has a material correction. Earlier checkpoints remain inspectable.
        """
        cursor.execute("""
            SELECT i.symbol, min(p.publication_no) AS first_change
            FROM cel_version v
            JOIN cel_evidence e ON e.evidence_id=v.evidence_id
            JOIN cel_instrument i ON i.instrument_id=v.instrument_id
            JOIN cel_revision r ON (r.epoch_id,r.instrument_id,r.revision_no)
                 =(v.epoch_id,v.instrument_id,v.revision_no)
            JOIN cel_capture c ON c.capture_id=r.capture_id
            JOIN cel_publication p ON p.capture_id=r.capture_id
            LEFT JOIN cel_version prior ON prior.version_id=v.parent_version_id
            WHERE i.symbol=ANY(%s) AND p.epoch_id=%s AND p.publication_no<=%s
              AND e.kind IN ('MRZ_ACTIVATED','MRZ_MIGRATED')
              AND (v.effect='retract'
                OR (v.effect='assert' AND c.origin IN ('late','reconcile','recovery'))
                OR (v.effect<>'assert' AND ROW(v.occurred_at,
                    v.payload#>>'{native,trigger_event_id}',(v.payload#>>'{native,new_core_mrz_midpoint}')::numeric,
                    (v.payload#>>'{native,new_core_mrz_lower}')::numeric,(v.payload#>>'{native,new_core_mrz_upper}')::numeric)
                  IS DISTINCT FROM ROW(prior.occurred_at,
                    prior.payload#>>'{native,trigger_event_id}',(prior.payload#>>'{native,new_core_mrz_midpoint}')::numeric,
                    (prior.payload#>>'{native,new_core_mrz_lower}')::numeric,(prior.payload#>>'{native,new_core_mrz_upper}')::numeric)))
            GROUP BY i.symbol
        """, (symbols, checkpoint.epoch_id, checkpoint.publication_no))
        return {row["symbol"]: row["first_change"] for row in cursor.fetchall()}

    def _proofs(self, cursor, sealed, scope, symbols, operational):
        checkpoint = sealed.checkpoint
        ids = [row["canonical_instrument_id"] for row in operational.values() if row["canonical_instrument_id"]]
        sealed_events = sealed._events(cursor, scope, ids)
        cursor.execute(
            """SELECT version_id, payload->'native'->>'trigger_event_id' AS origin
               FROM cel_version WHERE version_id = ANY(%s::uuid[])""",
            ([version for event in sealed_events.values() for version in (
                event["trigger_evidence"]["version_id"], event["broken_reference"]["anchor_version_id"],
                event["broken_reference"]["confirmation_version_id"],
            )],),
        )
        origins = {row["version_id"]: row["origin"] for row in cursor.fetchall()}
        verified = defaultdict(list)
        for event in sealed_events.values():
            ref = event["broken_reference"]
            verified[event["symbol"]].append({
                "direction": event["direction"],
                "trigger_origin": origins[event["trigger_evidence"]["version_id"]],
                "anchor_origin": origins[ref["anchor_version_id"]],
                "confirmation_origin": origins[ref["confirmation_version_id"]], "proof": event,
            })
        cursor.execute(
            """SELECT i.symbol, v.payload->'native'->>'trigger_event_id' AS origin
               FROM cel_pivot_version p JOIN cel_pivot identity USING (pivot_id)
               JOIN cel_instrument i USING (instrument_id)
               JOIN cel_version v ON v.version_id=p.anchor_version_id
               WHERE i.symbol=ANY(%s) AND p.epoch_id=%s AND p.publication_no<=%s
                 AND p.eligibility IN ('ambiguous','removed','material')""",
            (symbols, checkpoint.epoch_id, checkpoint.publication_no),
        )
        blocked = defaultdict(set)
        for row in cursor.fetchall():
            blocked[row["symbol"]].add(row["origin"])
        return verified, blocked

    def read_checkpoint(self, symbol, checkpoint, *, include_regime=False):
        """Read the sealed predecessor chain at the requested boundary only."""
        symbol = normalize_symbol(symbol)
        with self.ledger._read() as cursor:
            return self._read_checkpoint(cursor, symbol, checkpoint, include_regime=include_regime)

    def _read_checkpoint(self, cursor, symbol, checkpoint, *, include_regime=False):
        sealed = OpportunityEvidence(self.ledger, checkpoint)
        scope = sealed._scope(cursor)
        operational = sealed._evaluations(cursor, scope, [symbol])
        state = operational[symbol]
        instrument = state["canonical_instrument_id"]
        verified, blocked = self._proofs(cursor, sealed, scope, [symbol], operational)
        view = CanonicalReplay(self.ledger, symbol, checkpoint, _publication_cursor=cursor)
        references = self.ledger.native_mrz_references(checkpoint, instrument, cursor=cursor) if instrument else {}
        aliases = defaultdict(list)
        for native_key, evidence_id in references.items():
            aliases[evidence_id].append(native_key)
        cursor.execute(
            "SELECT publication_no, recorded_at FROM cel_publication WHERE epoch_id=%s AND publication_no<=%s",
            (checkpoint.epoch_id, checkpoint.publication_no),
        )
        seals = {row["publication_no"]: row["recorded_at"] for row in cursor.fetchall()}
        rows, limitations = [], []
        if state["reconciliation_opportunity_id"]:
            limitations.append("unresolved_operational_opportunity")
        prior = None
        first_change = self._material_lifecycle_changes(cursor, checkpoint, [symbol]).get(symbol)
        if first_change:
            limitations.append("unresolved_mss_invalidation_lineage")
            if first_change > 1:
                prior = self._read_checkpoint(cursor, symbol, Checkpoint(checkpoint.epoch_id, first_change - 1))
        decimal_fields = ("instrument_tick", "new_core_mrz_lower", "new_core_mrz_upper",
                          "new_core_mrz_midpoint", "old_core_mrz_lower", "old_core_mrz_upper")
        for position, row in enumerate(view.rows, 1):
            evidence = row["evidence"]
            suffix = ":" + row["event_type"] + ":" + row["trigger_event_id"]
            keys = [key for key in aliases[evidence["evidence_id"]]
                    if key.startswith(symbol + ":") and key.endswith(suffix)]
            if len(keys) != 1:
                limitations.append("ambiguous_or_missing_sealed_native_identity")
                break
            key = keys[0]
            try:
                sequence = int(key.split(":", 2)[1])
            except ValueError:
                limitations.append("ambiguous_or_missing_sealed_native_identity")
                break
            rows.append({
                **row, **{field: Decimal(str(row[field])) if row.get(field) is not None else None
                          for field in decimal_fields},
                "event_key": key, "sequence": sequence, "canonical_position": position,
                "evidence_id": evidence["evidence_id"], "version_id": evidence["version_id"],
                "publication_no": evidence["publication_no"],
                "publication_recorded_at": seals.get(evidence["publication_no"]),
            })
        result = project_instrument(
            symbol, instrument, rows, verified=verified[symbol], blocked_anchors=blocked[symbol],
            limitations=limitations, include_regime=include_regime,
            require_published=True, as_of=scope["recorded_at"], prior_lifecycle=prior,
        )
        return {**result, "scope": "checkpoint", "source_checkpoint": checkpoint.token,
                "evaluated_at": scope["recorded_at"].isoformat()}

    def project(self, cursor, sealed, scope, symbols, *, include_regime=False, notification_cutoff=None, as_of=None):
        checkpoint = sealed.checkpoint
        operational = sealed._evaluations(cursor, scope, symbols)
        verified, blocked = self._proofs(cursor, sealed, scope, symbols, operational)
        material_changes = self._material_lifecycle_changes(cursor, checkpoint, symbols)
        cursor.execute(
            """SELECT m.*, o.observation_price_tick AS instrument_tick, o.received_at,
                      a.evidence_id, pinned.version_id, pinned.publication_no, pinned.recorded_at AS publication_recorded_at,
                      CASE WHEN pinned.version_id IS NULL THEN FALSE ELSE
                      pinned.effect='retract' OR
                      ROW(m.occurred_at, m.trigger_event_id, m.route_owner, m.previous_route_owner,
                          m.old_core_mrz_lower, m.old_core_mrz_upper, m.new_core_mrz_lower,
                          m.new_core_mrz_upper, m.new_core_mrz_midpoint)
                      IS DISTINCT FROM
                      ROW(pinned.occurred_at, pinned.payload#>>'{native,trigger_event_id}',
                          pinned.payload#>>'{native,route_owner}', pinned.payload#>>'{native,previous_route_owner}',
                          (pinned.payload#>>'{native,old_core_mrz_lower}')::numeric,
                          (pinned.payload#>>'{native,old_core_mrz_upper}')::numeric,
                          (pinned.payload#>>'{native,new_core_mrz_lower}')::numeric,
                          (pinned.payload#>>'{native,new_core_mrz_upper}')::numeric,
                          (pinned.payload#>>'{native,new_core_mrz_midpoint}')::numeric) END AS material_conflict
               FROM mrz_events m JOIN observations o ON o.event_id=m.trigger_event_id
               LEFT JOIN cel_source_alias a ON a.native_key=m.event_key AND a.epoch_id=%s
               LEFT JOIN LATERAL (
                   SELECT v.*, p.publication_no, p.recorded_at FROM cel_version v JOIN cel_revision r USING(epoch_id,instrument_id,revision_no)
                   JOIN cel_publication p USING(capture_id)
                   WHERE v.evidence_id=a.evidence_id AND v.epoch_id=a.epoch_id AND p.publication_no<=%s
                   ORDER BY p.publication_no DESC LIMIT 1
               ) pinned ON TRUE WHERE m.symbol=ANY(%s)
                 AND (%s::timestamptz IS NULL OR (o.received_at <= %s AND m.created_at <= %s))
               ORDER BY m.symbol,m.sequence""",
            (checkpoint.epoch_id, checkpoint.publication_no, symbols,
             notification_cutoff, notification_cutoff, notification_cutoff),
        )
        histories = defaultdict(list)
        for row in cursor.fetchall():
            histories[row["symbol"]].append(row)
        result = {}
        for symbol, state in operational.items():
            rows = histories[symbol]
            instrument = state["canonical_instrument_id"]
            limitations = []
            if rows and not instrument:
                limitations.append("unresolved_instrument_identity")
            if rows and state["freshness"]["status"] == "pending_publication":
                limitations.append("pending_canonical_publication")
            if state["reconciliation_opportunity_id"]:
                limitations.append("unresolved_operational_opportunity")
            prior = None
            if symbol in material_changes:
                limitations.append("unresolved_mss_invalidation_lineage")
                if material_changes[symbol] > 1:
                    prior = self._read_checkpoint(cursor, symbol, Checkpoint(checkpoint.epoch_id, material_changes[symbol] - 1))
            result[symbol] = project_instrument(
                symbol, instrument, rows, verified=verified[symbol], blocked_anchors=blocked[symbol],
                limitations=limitations, include_regime=include_regime,
                require_published=True, as_of=as_of or notification_cutoff, prior_lifecycle=prior,
            )
        return result
