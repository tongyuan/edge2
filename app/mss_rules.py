"""Structural predicates shared by sealed MSS verification and unified history."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Mapping

from app.structural_intelligence import _compare


@dataclass(frozen=True, slots=True)
class Crossing:
    previous_side: int
    trigger_side: int
    movement: Decimal
    earlier_crossings: tuple[str, ...]
    qualifying: bool


def reference_side(state: Mapping, reference: Mapping) -> int:
    return _compare(
        Decimal(state["new_core_mrz_midpoint"]), Decimal(reference["new_core_mrz_midpoint"]),
        max(state["instrument_tick"], reference["instrument_tick"]),
    )


def first_crossing(
    previous: Mapping, trigger: Mapping, anchor: Mapping, direction: str,
    intervening: Iterable[Mapping],
) -> Crossing:
    """Check only the movements and pivot evidence already visible to a trigger."""
    sign = 1 if direction == "BUY" else -1
    movement = Decimal(trigger["new_core_mrz_midpoint"]) - Decimal(previous["new_core_mrz_midpoint"])
    previous_side = reference_side(previous, anchor)
    trigger_side = reference_side(trigger, anchor)
    earlier_crossings = tuple(
        state["event_key"] for state in intervening if reference_side(state, anchor) == sign
    )
    return Crossing(
        previous_side, trigger_side, movement, earlier_crossings,
        movement * sign > 0 and previous_side != sign and trigger_side == sign and not earlier_crossings,
    )
