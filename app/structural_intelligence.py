from __future__ import annotations

"""Authoritative, replay-safe structural interpretation of canonical MRZ history.

This module never forms or mutates an MRZ. It interprets already-canonical MRZ
states using instrument precision, event time and first-known time. The same
result is consumed by group, symbol, opportunity-map and notification surfaces.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any, Mapping, Sequence


DETECTOR_VERSION = "SI-1.1.0"
SCHEMA_VERSION = "structural-intelligence.v2"
DEVELOPMENT_CATEGORIES = ("HH", "HL", "LH", "LL", "EH", "EL")
EQUAL_DEVELOPMENT_TYPES = frozenset(("EH", "EL"))

ROUTE_HYPOTHESIS_LABELS = {
    "BTD_SUPPORTIVE": "BTD-supportive",
    "BTD_SUPPORTIVE_PROVISIONAL": "BTD-supportive (Provisional)",
    "STR_SUPPORTIVE": "STR-supportive",
    "STR_SUPPORTIVE_PROVISIONAL": "STR-supportive (Provisional)",
    "UNRESOLVED": "Unresolved",
}


@dataclass(frozen=True)
class MRZState:
    event_key: str
    sequence: int
    symbol: str
    route: str
    occurred_at: datetime
    first_known_at: datetime | None
    lower: Decimal
    upper: Decimal
    midpoint: Decimal
    tick: Decimal


def _time(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"invalid canonical decimal: {value!r}") from exc


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def _value(row: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return None


def canonical_states(
    rows: Sequence[Mapping[str, Any]],
    *,
    as_known_at: datetime | str | None = None,
    checkpoint_ordered: bool = False,
) -> list[MRZState]:
    """Normalize canonical activation/migration states at an as-known cutoff."""
    if checkpoint_ordered and as_known_at is not None:
        raise ValueError("Sealed states cannot be filtered using a legacy timestamp")
    cutoff = _time(as_known_at) if as_known_at is not None else None
    states: list[MRZState] = []
    seen: set[str] = set()
    for row in rows:
        if str(row.get("event_type", "")) not in {"MRZ_ACTIVATED", "MRZ_MIGRATED"}:
            continue
        event_key = str(row.get("event_key") or "")
        if not event_key or event_key in seen:
            continue
        occurred_at = _time(row["occurred_at"])
        first_known_at = None if checkpoint_ordered else _time(
            _value(row, "first_known_at", "created_at", "received_at")
            or occurred_at
        )
        if cutoff and (occurred_at > cutoff or first_known_at is None or first_known_at > cutoff):
            continue
        lower = _decimal(_value(row, "new_core_mrz_lower", "lower", "to_lower"))
        upper = _decimal(_value(row, "new_core_mrz_upper", "upper", "to_upper"))
        midpoint_value = _value(row, "new_core_mrz_midpoint", "midpoint")
        midpoint = _decimal(midpoint_value) if midpoint_value is not None else (lower + upper) / 2
        tick_value = _value(row, "instrument_tick", "observation_price_tick")
        tick = abs(_decimal(tick_value)) if tick_value is not None else Decimal("0.00000001")
        if upper < lower or tick <= 0:
            continue
        states.append(
            MRZState(
                event_key=event_key,
                sequence=int(row["sequence"]),
                symbol=str(row["symbol"]),
                route=str(_value(row, "route_owner", "route") or ""),
                occurred_at=occurred_at,
                first_known_at=first_known_at,
                lower=lower,
                upper=upper,
                midpoint=midpoint,
                tick=tick,
            )
        )
        seen.add(event_key)
    if not checkpoint_ordered:
        states.sort(key=lambda state: (state.occurred_at, state.first_known_at, state.sequence, state.event_key))
    return states


def _compare(left: Decimal, right: Decimal, tick: Decimal) -> int:
    tolerance = max(tick / 2, Decimal("0.000000000001"))
    difference = left - right
    if abs(difference) <= tolerance:
        return 0
    return 1 if difference > 0 else -1


def _development_id(symbol: str, kind: str, maturity: str, event_key: str) -> str:
    identity = f"{DETECTOR_VERSION}|{symbol}|{kind}|{maturity}|{event_key}"
    return "SD:" + sha256(identity.encode("utf-8")).hexdigest()[:24]


def _pivot_payload(
    *,
    state: MRZState,
    kind: str,
    maturity: str,
    supporting: Sequence[MRZState],
    confirmation: MRZState | None,
    comparison: MRZState | None = None,
) -> dict[str, Any]:
    first_known = confirmation.first_known_at if confirmation else state.first_known_at
    return {
        "development_id": _development_id(state.symbol, kind, maturity, state.event_key),
        "type": kind,
        "maturity": maturity,
        "pivot_event_key": state.event_key,
        "migration_sequence": state.sequence,
        "route": state.route,
        "lower": format(state.lower, "f"),
        "upper": format(state.upper, "f"),
        "midpoint": format(state.midpoint, "f"),
        "event_time": _iso(state.occurred_at),
        # A confirmed pivot is not knowable until the confirming canonical
        # state arrives.  Using the pivot state's earlier timestamp here would
        # allow historical evidence to cross a live-alert activation boundary.
        "first_known_time": _iso(first_known),
        "confirmation_time": _iso(confirmation.first_known_at) if confirmation else None,
        "confirmation_occurred_at": _iso(confirmation.occurred_at) if confirmation else None,
        "comparison_event_key": comparison.event_key if comparison else None,
        **({"confirmation_event_key": confirmation.event_key if confirmation else None}
           if state.first_known_at is None else {}),
        "supporting_event_ids": [item.event_key for item in supporting],
        "detector_version": DETECTOR_VERSION,
    }


def _confirmed_pivots(states: Sequence[MRZState]) -> list[dict[str, Any]]:
    pivots: list[dict[str, Any]] = []
    previous_high: MRZState | None = None
    previous_low: MRZState | None = None
    for index in range(1, len(states) - 1):
        before, current, after = states[index - 1 : index + 2]
        tick = max(before.tick, current.tick, after.tick)
        incoming = _compare(current.midpoint, before.midpoint, tick)
        outgoing = _compare(after.midpoint, current.midpoint, tick)
        if incoming > 0 and outgoing < 0:
            label = "HIGH" if previous_high is None else ("HH" if _compare(current.midpoint, previous_high.midpoint, tick) > 0 else "LH" if _compare(current.midpoint, previous_high.midpoint, tick) < 0 else "EH")
            pivots.append(_pivot_payload(state=current, kind=label, maturity="confirmed", supporting=(before, current, after),
                                        confirmation=after, comparison=previous_high))
            previous_high = current
        elif incoming < 0 and outgoing > 0:
            label = "LOW" if previous_low is None else ("HL" if _compare(current.midpoint, previous_low.midpoint, tick) > 0 else "LL" if _compare(current.midpoint, previous_low.midpoint, tick) < 0 else "EL")
            pivots.append(_pivot_payload(state=current, kind=label, maturity="confirmed", supporting=(before, current, after),
                                        confirmation=after, comparison=previous_low))
            previous_low = current
    return pivots


def _latest_developing_pivot(states: Sequence[MRZState], pivots: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    if len(states) < 3:
        return None
    latest = states[-1]
    previous = states[-2]
    tick = max(latest.tick, previous.tick)
    movement = _compare(latest.midpoint, previous.midpoint, tick)
    if movement == 0:
        return None
    last_high = next((item for item in reversed(pivots) if item["type"] in {"HIGH", "HH", "LH", "EH"}), None)
    last_low = next((item for item in reversed(pivots) if item["type"] in {"LOW", "HL", "LL", "EL"}), None)
    if movement < 0 and last_low and last_high and int(last_high["migration_sequence"]) > int(last_low["migration_sequence"]):
        comparison = _compare(latest.midpoint, _decimal(last_low["midpoint"]), tick)
        if comparison > 0:
            return _pivot_payload(state=latest, kind="HL", maturity="developing", supporting=(previous, latest), confirmation=None)
    if movement > 0 and last_high and last_low and int(last_low["migration_sequence"]) > int(last_high["migration_sequence"]):
        comparison = _compare(latest.midpoint, _decimal(last_high["midpoint"]), tick)
        if comparison < 0:
            return _pivot_payload(state=latest, kind="LH", maturity="developing", supporting=(previous, latest), confirmation=None)
    return None


def _meaningful_extension(states: Sequence[MRZState], pivots: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    if len(states) < 4:
        return None
    latest = states[-1]
    recent = states[-3:]
    signs = [_compare(recent[index].midpoint, recent[index - 1].midpoint, max(recent[index].tick, recent[index - 1].tick)) for index in (1, 2)]
    if signs == [1, 1]:
        last_high = next((item for item in reversed(pivots) if item["type"] in {"HIGH", "HH", "LH", "EH"}), None)
        if last_high and _compare(latest.midpoint, _decimal(last_high["midpoint"]), latest.tick) > 0:
            return _pivot_payload(state=latest, kind="HH", maturity="confirmed", supporting=recent, confirmation=latest)
    if signs == [-1, -1]:
        last_low = next((item for item in reversed(pivots) if item["type"] in {"LOW", "HL", "LL", "EL"}), None)
        if last_low and _compare(latest.midpoint, _decimal(last_low["midpoint"]), latest.tick) < 0:
            return _pivot_payload(state=latest, kind="LL", maturity="confirmed", supporting=recent, confirmation=latest)
    return None


def _directional_structure(states: Sequence[MRZState], pivots: Sequence[Mapping[str, Any]]) -> str:
    if len(states) < 4:
        return "undetermined"
    recent_signs = [
        _compare(states[index].midpoint, states[index - 1].midpoint, max(states[index].tick, states[index - 1].tick))
        for index in range(max(1, len(states) - 3), len(states))
    ]
    if len(recent_signs) == 3 and all(sign > 0 for sign in recent_signs):
        return "ascending"
    if len(recent_signs) == 3 and all(sign < 0 for sign in recent_signs):
        return "descending"
    recent_types = [str(item["type"]) for item in pivots if item["type"] not in {"HIGH", "LOW", "EH", "EL"}][-4:]
    upward = {"HH", "HL"}
    downward = {"LH", "LL"}
    if "HH" in recent_types and "HL" in recent_types and not set(recent_types[-2:]) & downward:
        return "ascending"
    if "LH" in recent_types and "LL" in recent_types and not set(recent_types[-2:]) & upward:
        return "descending"
    if recent_types or any(sign != 0 for sign in recent_signs):
        return "transitional"
    return "undetermined"


def _structural_sequence(
    pivots: Sequence[Mapping[str, Any]],
    *developments: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return chronological, de-duplicated structural evidence.

    Turning-point pivots are confirmed by a later canonical state. Terminal
    HH/LL extensions are confirmed by the latest state itself and therefore do
    not appear in ``_confirmed_pivots``. They still have to participate in the
    current lifecycle classification and displayed sequence.
    """
    sequence = [dict(item) for item in pivots]
    known_ids = {str(item.get("development_id", "")) for item in sequence}
    for development in developments:
        if not development:
            continue
        identity = str(development.get("development_id", ""))
        if identity and identity in known_ids:
            continue
        sequence.append(dict(development))
        if identity:
            known_ids.add(identity)
    sequence.sort(
        key=lambda item: (
            int(item.get("migration_sequence", 0)),
            str(item.get("first_known_time") or ""),
            str(item.get("development_id") or ""),
        )
    )
    return sequence


def _is_opposing_development(
    migration_structure: str,
    development: Mapping[str, Any] | None,
) -> bool:
    if not development:
        return False
    kind = str(development.get("type", ""))
    return (
        migration_structure == "ascending" and kind in {"LH", "LL"}
    ) or (
        migration_structure == "descending" and kind in {"HH", "HL"}
    )


def _route_hypothesis(
    states: Sequence[MRZState],
    migration_structure: str,
) -> tuple[str, str | None, str]:
    """Combine canonical route identity with independently derived structure.

    The newest canonical MRZ state's route owner is the eligible route. It was
    established by the existing IPDA-qualified BTD/STR lifecycle and is never
    inferred or reversed from midpoint movement. Migration structure only
    determines whether that route is reinforced or remains provisional.
    """
    route = states[-1].route.strip().upper() if states else ""
    if route not in {"BTD", "STR"}:
        return "UNRESOLVED", None, "unresolved_route"
    if route == "BTD":
        if migration_structure == "ascending":
            return "BTD_SUPPORTIVE", route, "reinforced"
        alignment = (
            "counter_directional"
            if migration_structure == "descending"
            else "immature_or_mixed"
        )
        return "BTD_SUPPORTIVE_PROVISIONAL", route, alignment
    if migration_structure == "descending":
        return "STR_SUPPORTIVE", route, "reinforced"
    alignment = (
        "counter_directional"
        if migration_structure == "ascending"
        else "immature_or_mixed"
    )
    return "STR_SUPPORTIVE_PROVISIONAL", route, alignment


def persisted_route_hypothesis(route_hypothesis: str) -> str:
    """Map v2 status to the existing v1 derived-audit table constraint."""
    return {
        "BTD_SUPPORTIVE": "BTD_DOMINANT",
        "BTD_SUPPORTIVE_PROVISIONAL": "BTD_DOMINANT",
        "STR_SUPPORTIVE": "STR_DOMINANT",
        "STR_SUPPORTIVE_PROVISIONAL": "STR_DOMINANT",
        "UNRESOLVED": "UNRESOLVED",
    }.get(route_hypothesis, "UNRESOLVED")


def classify_structural_history(
    rows: Sequence[Mapping[str, Any]],
    *,
    as_known_at: datetime | str | None = None,
    checkpoint_ordered: bool = False,
) -> dict[str, Any]:
    states = canonical_states(rows, as_known_at=as_known_at, checkpoint_ordered=checkpoint_ordered)
    symbol = states[0].symbol if states else ""
    pivots = _confirmed_pivots(states)
    developing = _latest_developing_pivot(states, pivots)
    extension = _meaningful_extension(states, pivots)
    confirmed_sequence = _structural_sequence(pivots, extension)
    structure = _directional_structure(states, confirmed_sequence)
    latest_development = developing or extension or (pivots[-1] if pivots else None)
    if (
        developing
        and structure in {"ascending", "descending"}
        and _is_opposing_development(structure, developing)
    ):
        structure = "transitional"

    display_sequence = _structural_sequence(confirmed_sequence, developing)

    hypothesis, eligible_route, alignment = _route_hypothesis(states, structure)
    evidence_state = (
        "developing" if latest_development and latest_development["maturity"] == "developing"
        else "established" if structure in {"ascending", "descending"}
        else "insufficient" if structure == "undetermined"
        else "mixed"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "detector_version": DETECTOR_VERSION,
        "symbol": symbol,
        "as_known_at": _iso(_time(as_known_at)) if as_known_at is not None else (_iso(states[-1].first_known_at) if states else None),
        "history_state_count": len(states),
        "migration_structure": structure,
        "migration_structure_label": structure.title(),
        "route_hypothesis": hypothesis,
        "route_hypothesis_label": ROUTE_HYPOTHESIS_LABELS[hypothesis],
        "eligible_route": eligible_route,
        "migration_alignment": alignment,
        "evidence_state": evidence_state,
        "latest_development": latest_development,
        "pivots": pivots,
        "recent_sequence": [item["type"] for item in display_sequence[-4:]],
        "recent_sequence_details": [
            {
                "type": item["type"],
                "maturity": item["maturity"],
                "migration_sequence": item["migration_sequence"],
                "development_id": item["development_id"],
            }
            for item in display_sequence[-4:]
        ],
        "states": [
            {
                "event_key": state.event_key,
                "sequence": state.sequence,
                "route": state.route,
                "lower": format(state.lower, "f"),
                "upper": format(state.upper, "f"),
                "midpoint": format(state.midpoint, "f"),
                "event_time": _iso(state.occurred_at),
                "first_known_time": _iso(state.first_known_at),
            }
            for state in states
        ],
        "classification_basis": "latest_canonical_mrz_route_owner_plus_independent_migration_structure",
    }


def meaningful_development(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a notification-eligible change, never an ordinary migration."""
    development = current.get("latest_development")
    if not isinstance(development, Mapping):
        return None
    previous_id = (previous or {}).get("latest_development", {}).get("development_id") if isinstance((previous or {}).get("latest_development"), Mapping) else None
    if development.get("development_id") == previous_id:
        return None
    kind = str(development.get("type", ""))
    maturity = str(development.get("maturity", ""))
    if kind not in DEVELOPMENT_CATEGORIES or maturity not in {"developing", "confirmed"}:
        return None
    if kind in EQUAL_DEVELOPMENT_TYPES and maturity != "confirmed":
        return None
    return dict(development)
