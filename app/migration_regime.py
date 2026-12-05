"""Candidate Stage 5A read model over canonical pivots and qualified MSS."""

from collections import defaultdict

from app.structural_intelligence import classify_structural_history


LABELS = {
    "ascending": "Ascending",
    "descending": "Descending",
    "transitional_improving": "Transitional · Improving",
    "transitional_deteriorating": "Transitional · Deteriorating",
    "undetermined": "Undetermined",
}
INITIAL_PAIRS = {frozenset(("HH", "HL")): "ascending", frozenset(("LH", "LL")): "descending"}
TRANSITIONS = {
    "BUY": ("descending", "transitional_improving", "ascending", "HL", "HH"),
    "SELL": ("ascending", "transitional_deteriorating", "descending", "LH", "LL"),
}


def _mss_reference(event):
    return {key: event[key] for key in ("mss_id", "direction", "trigger", "broken_pivot")}


def reconstruct_regime(rows, events, lifecycles, *, limitations=()):
    """Fold evidence at the state that confirms or triggers it.

    Inputs are the qualified current chain and the exact Stage 4 validity
    history. Only MSS admitted during this specific transition can support it.
    """
    result = {"status": "candidate", "code": "undetermined", "commencement": None,
              "establishment": [], "transition": None, "history": [],
              "coverage": {"limitations": list(limitations), "state_count": len(rows),
                           "basis": "available_canonical_history"}}
    if limitations or not rows:
        result["coverage"]["reason"] = "chain_reconciliation_required" if limitations else "no_canonical_mrz_history"
        return _presentation(result)

    pivots = defaultdict(list)
    calculated = classify_structural_history(rows, checkpoint_ordered=True)
    directional_types = {"HH", "HL", "LH", "LL"}
    for pivot in calculated["pivots"]:
        if pivot["maturity"] == "confirmed" and pivot["type"] in directional_types:
            pivots[pivot["confirmation_event_key"]].append(pivot)

    by_trigger = {event["trigger"]["native_key"]: event for event in events}
    invalidations = defaultdict(dict)
    for lifecycle in lifecycles:
        for support in lifecycle["supports"]:
            if invalidation := support["invalidation"]:
                invalidations[invalidation["native_key"]][support["mss_id"]] = invalidation

    code = "undetermined"
    transition = None
    previous_pivot = None
    anchor_order = {row["event_key"]: index for index, row in enumerate(rows)}
    for index, row in enumerate(rows):
        key = row["event_key"]
        reference = {"native_key": key, "sequence": row["sequence"], "occurred_at": row["occurred_at"].isoformat()}
        event = by_trigger.get(key)
        confirmed = pivots.get(key, ())
        if code == "undetermined":
            for pivot in confirmed:
                pair = frozenset((previous_pivot["type"], pivot["type"])) if previous_pivot else None
                candidate = INITIAL_PAIRS.get(pair)
                if candidate:
                    # The pair is available at this migration. An MSS at the
                    # same boundary still uses its separately qualified pivot.
                    code = candidate
                    result["commencement"] = reference
                    result["establishment"] = [previous_pivot, pivot]
                    result["history"].append({"outcome": "initial_establishment", "code": code,
                                              "commencement": reference, "pivots": result["establishment"]})
                    break
                previous_pivot = pivot

        if transition:
            for support in transition["supporting_mss"]:
                if invalidation := invalidations.get(key, {}).get(support["mss_id"]):
                    support["invalidation"] = invalidation
            if all(support["invalidation"] for support in transition["supporting_mss"]):
                code = transition["previous_established_regime"]
                transition.update(outcome="support_invalidated", ended=reference)
                if event and event["direction"] != transition["direction"]:
                    transition["opposing_mss"] = _mss_reference(event)
                result["history"].append(transition)
                result["commencement"] = transition["prior_commencement"]
                transition = None

        if event and transition and event["direction"] != transition["direction"]:
            code = transition["previous_established_regime"]
            transition.update(outcome="opposing_mss", ended=reference, opposing_mss=_mss_reference(event))
            result["history"].append(transition)
            result["commencement"] = transition["prior_commencement"]
            transition = None

        if event:
            previous, transitional, _, _, _ = TRANSITIONS[event["direction"]]
            if code == previous:
                transition = {"previous_established_regime": previous, "prior_commencement": result["commencement"],
                              "direction": event["direction"], "commencement": reference,
                              "triggering_mss": _mss_reference(event), "supporting_mss": [],
                              "maturity_evidence": [], "outcome": "in_progress"}
                code = transitional
                result["commencement"] = reference
            if transition and transition["direction"] == event["direction"]:
                transition["supporting_mss"].append({**_mss_reference(event), "invalidation": None})

        if transition and confirmed:
            start = anchor_order[transition["commencement"]["native_key"]]
            _, _, mature, first, second = TRANSITIONS[transition["direction"]]
            for pivot in confirmed:
                if anchor_order[pivot["pivot_event_key"]] <= start or index <= start:
                    continue
                if pivot["type"] == first:
                    transition["maturity_evidence"] = [pivot]
                elif pivot["type"] == second and transition["maturity_evidence"]:
                    transition["maturity_evidence"].append(pivot)
                    transition.update(outcome="matured", ended=reference)
                    result["history"].append(transition)
                    result["establishment"] = transition["maturity_evidence"][:]
                    result["commencement"] = reference
                    code, transition = mature, None
                    break

    result.update(code=code, transition=transition)
    if code == "undetermined":
        result["coverage"]["reason"] = "no_coherent_confirmed_pivot_pair"
    return _presentation(result)


def _presentation(result):
    code = result["code"]
    return {**result, "category": "transitional" if code.startswith("transitional") else code,
            "label": LABELS[code]}
