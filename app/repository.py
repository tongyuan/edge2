from __future__ import annotations

from contextlib import nullcontext

import hashlib
import json
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence

from psycopg2 import errors, sql
from psycopg2.extras import Json, RealDictCursor

from app.activation_feasibility import current_production_near_misses
from app.concentration import (
    CONCENTRATION_SPAN_THRESHOLD,
    ROUTE_OBSERVATION_WINDOW,
    ConcentrationDiagnostic,
    ConcentrationResult,
    evaluate_concentration,
)
from app.cel_capture import capture_revision, open_capture, writer_epoch
from app.db import connect_evidence, transaction
from app.domain import (
    ActivationSource,
    ActiveMRZ,
    Cluster,
    MRZTransition,
    Observation,
    ObservationType,
    ReplayResult,
    Route,
    StructuralLocation,
)
from app.group_tracking import SavedGroupNameConflict, SavedGroupRevisionConflict
from app.state_engine import effective_instrument_tick, replay_symbol
from app.structure import (
    classify_ipda_location,
    classify_structural_location,
    ipda_directional_context,
)
from app.structural_intelligence import (
    DEVELOPMENT_CATEGORIES, EQUAL_DEVELOPMENT_TYPES,
    classify_structural_history,
    meaningful_development,
    persisted_route_hypothesis,
)
from app.taxonomy import (
    InstrumentTaxonomy,
    instrument_taxonomy_from_row,
    validate_instrument_taxonomy,
)
from app.validation import (
    TRADEDESK_EXIT_LEVEL_ORDER,
    ObservationPayload,
    TradeDeskLifecyclePayload,
    normalize_symbol,
)


LOGGER = logging.getLogger("edge2.repository")

LOCATION_MIGRATION_KEYS = {
    StructuralLocation.DEEP_DISCOUNT.value: "deep_discount",
    StructuralLocation.SHALLOW_DISCOUNT.value: "shallow_discount",
    StructuralLocation.SHALLOW_PREMIUM.value: "shallow_premium",
    StructuralLocation.DEEP_PREMIUM.value: "deep_premium",
}
GROUP_LOCATION_KEYS = (
    "deep_discount",
    "shallow_discount",
    "at_eqm",
    "shallow_premium",
    "deep_premium",
)
GROUP_LOCATION_LABELS = {
    "deep_discount": "Deep Discount",
    "shallow_discount": "Shallow Discount",
    "at_eqm": "At EQM",
    "shallow_premium": "Shallow Premium",
    "deep_premium": "Deep Premium",
}
LOCATION_HISTORY_WINDOWS = {
    "24H": timedelta(hours=24),
    "5D": timedelta(days=5),
    "20D": timedelta(days=20),
}
STRUCTURAL_LOCATION_PRESENTATION = {
    StructuralLocation.DEEP_DISCOUNT.value: ("DD", "Deep Discount"),
    StructuralLocation.SHALLOW_DISCOUNT.value: ("SD", "Shallow Discount"),
    StructuralLocation.SHALLOW_PREMIUM.value: ("SP", "Shallow Premium"),
    StructuralLocation.DEEP_PREMIUM.value: ("DP", "Deep Premium"),
}


@dataclass(frozen=True, slots=True)
class IngestionOutcome:
    accepted: bool
    duplicate: bool
    event_id: str
    symbol: str
    replay: ReplayResult | None
    triggered_transitions: tuple[MRZTransition, ...]
    reconciliation_hold: bool = False
    recovered_source: bool = False


@dataclass(frozen=True, slots=True)
class TradeDeskLifecycleIngestionOutcome:
    duplicate: bool
    event_id: str
    setup_id: str
    rr_conflicts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PromotionOutcome:
    symbol: str
    route: Route
    candidate_identity: str
    duplicate: bool
    trigger_event_id: str


class PromotionConflict(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class StructuralTransitionConflict(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def location_migration_tendency_payload(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {
        key: {
            "migration_samples": 0,
            "higher_count": 0,
            "lower_count": 0,
            "higher_pct": None,
            "lower_pct": None,
            "higher_records": [],
            "lower_records": [],
        }
        for key in LOCATION_MIGRATION_KEYS.values()
    }
    for row in rows:
        structural_location = str(row["starting_structural_location"])
        key = LOCATION_MIGRATION_KEYS.get(structural_location)
        if key is None:
            raise ValueError(
                f"Unknown authoritative MRZ structural location: {structural_location}"
            )
        direction = str(row["direction"])
        if direction == "EQUAL":
            raise ValueError(
                "Authoritative MRZ migration history contains equal old/new midpoints"
            )
        if direction not in {"HIGHER", "LOWER"}:
            raise ValueError(f"Unknown authoritative MRZ migration direction: {direction}")
        result[key][f"{direction.lower()}_records"].append(
            location_migration_evidence_payload(row)
        )

    for bucket in result.values():
        higher_records = bucket["higher_records"]
        lower_records = bucket["lower_records"]
        higher_records.sort(key=migration_evidence_order_key, reverse=True)
        lower_records.sort(key=migration_evidence_order_key, reverse=True)
        higher_count = len(higher_records)
        lower_count = len(lower_records)
        migration_samples = higher_count + lower_count
        bucket.update(
            {
                "migration_samples": migration_samples,
                "higher_count": higher_count,
                "lower_count": lower_count,
                "higher_pct": (
                    (higher_count / migration_samples) * 100
                    if migration_samples
                    else None
                ),
                "lower_pct": (
                    (lower_count / migration_samples) * 100
                    if migration_samples
                    else None
                ),
            }
        )
        if (
            len(higher_records) != bucket["higher_count"]
            or len(lower_records) != bucket["lower_count"]
            or bucket["higher_count"] + bucket["lower_count"]
            != bucket["migration_samples"]
        ):
            raise RuntimeError("Migration evidence aggregate is internally inconsistent")
    return result


def location_migration_evidence_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    source_midpoint = (
        Decimal(row["old_core_mrz_lower"])
        + Decimal(row["old_core_mrz_upper"])
    ) / Decimal("2")
    destination_midpoint = Decimal(row["new_core_mrz_midpoint"])
    midpoint_delta = destination_midpoint - source_midpoint
    midpoint_delta_pct = (
        midpoint_delta / abs(source_midpoint) * Decimal("100")
        if source_midpoint != 0
        else None
    )
    return {
        "symbol": str(row["symbol"]),
        "migration_event_key": str(row["event_key"]),
        "trigger_event_id": str(row["trigger_event_id"]),
        "direction": str(row["direction"]),
        "migrated_at": iso(row["occurred_at"]),
        "midpoint_delta": number(midpoint_delta),
        "midpoint_delta_pct": number(midpoint_delta_pct),
        "confirming_observation_count": int(row["confirming_observation_count"]),
        "source": {
            "authority_event_key": str(row["source_event_key"]),
            "lower": number(row["old_core_mrz_lower"]),
            "upper": number(row["old_core_mrz_upper"]),
            "midpoint": number(source_midpoint),
            "structural_location": str(row["starting_structural_location"]),
            "route_owner": str(row["source_route_owner"]),
            "activated_at": iso(row["source_activated_at"]),
            "activation_source": str(row["source_activation_source"]),
        },
        "destination": {
            "authority_event_key": str(row["event_key"]),
            "lower": number(row["new_core_mrz_lower"]),
            "upper": number(row["new_core_mrz_upper"]),
            "midpoint": number(destination_midpoint),
            "structural_location": str(row["destination_structural_location"]),
            "route_owner": str(row["destination_route_owner"]),
            "activated_at": iso(row["occurred_at"]),
            "activation_source": str(row["destination_activation_source"]),
        },
    }


def migration_evidence_order_key(record: Mapping[str, Any]) -> tuple[str, str]:
    return (str(record["migrated_at"]), str(record["migration_event_key"]))


def location_distribution_history_payload(
    rows: Sequence[Mapping[str, Any]],
    *,
    window: str,
    current_at: datetime,
    comparison_at: datetime,
) -> dict[str, Any]:
    """Derive endpoint distribution and per-symbol flow from canonical observations."""
    if window not in LOCATION_HISTORY_WINDOWS:
        raise ValueError(f"Unsupported location-history window: {window}")

    rank = {key: index for index, key in enumerate(GROUP_LOCATION_KEYS)}
    then_counts = {key: 0 for key in GROUP_LOCATION_KEYS}
    now_counts = {key: 0 for key in GROUP_LOCATION_KEYS}
    moved_higher = 0
    moved_lower = 0
    unchanged = 0
    added_or_became_eligible = 0
    removed_or_became_ineligible = 0
    comparable_with_new_observation = 0
    transition_counts: dict[tuple[str, str], int] = {}
    symbol_movements: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()

    def location(row: Mapping[str, Any], prefix: str) -> str | None:
        price = row.get(f"{prefix}_observation_price")
        high = row.get(f"{prefix}_ipda_20w_high")
        low = row.get(f"{prefix}_ipda_20w_low")
        if price is None or high is None or low is None:
            return None
        classified = classify_ipda_location(Decimal(price), Decimal(high), Decimal(low))
        return classified.value if classified and classified.value in rank else None

    for row in rows:
        symbol = str(row["symbol"])
        if symbol in seen_symbols:
            continue
        seen_symbols.add(symbol)
        now_location = location(row, "current")
        then_location = location(row, "comparison")
        if now_location is not None:
            now_counts[now_location] += 1
        if then_location is not None:
            then_counts[then_location] += 1

        if now_location is not None and then_location is not None:
            current_observed_at = row.get("current_observed_at")
            has_new_observation = bool(
                isinstance(current_observed_at, datetime)
                and current_observed_at > comparison_at
            )
            if has_new_observation:
                comparable_with_new_observation += 1
            direction = "unchanged"
            if rank[now_location] > rank[then_location]:
                moved_higher += 1
                direction = "higher"
            elif rank[now_location] < rank[then_location]:
                moved_lower += 1
                direction = "lower"
            else:
                unchanged += 1
            symbol_movements.append(
                {
                    "symbol": symbol,
                    "start_location": then_location,
                    "start_location_label": GROUP_LOCATION_LABELS[then_location],
                    "current_location": now_location,
                    "current_location_label": GROUP_LOCATION_LABELS[now_location],
                    "direction": direction,
                    "magnitude": abs(rank[now_location] - rank[then_location]),
                    "comparison_observed_at": iso(row.get("comparison_observed_at")),
                    "current_observed_at": iso(current_observed_at),
                    "has_new_observation": has_new_observation,
                }
            )
            if now_location != then_location:
                key = (then_location, now_location)
                transition_counts[key] = transition_counts.get(key, 0) + 1
        elif now_location is not None:
            added_or_became_eligible += 1
        elif then_location is not None:
            removed_or_became_ineligible += 1

    now_total = sum(now_counts.values())
    then_total = sum(then_counts.values())
    comparable = moved_higher + moved_lower + unchanged

    def percentage(count: int, total: int) -> float:
        return round((count / total) * 100, 1) if total else 0.0

    locations = []
    for key in GROUP_LOCATION_KEYS:
        then_pct = percentage(then_counts[key], then_total)
        now_pct = percentage(now_counts[key], now_total)
        locations.append(
            {
                "key": key,
                "label": GROUP_LOCATION_LABELS[key],
                "then_count": then_counts[key],
                "now_count": now_counts[key],
                "change_count": now_counts[key] - then_counts[key],
                "then_pct": then_pct,
                "now_pct": now_pct,
                "change_pp": round(now_pct - then_pct, 1),
            }
        )

    def combined_share(keys: tuple[str, ...], counts: Mapping[str, int], total: int) -> float:
        return percentage(sum(counts[key] for key in keys), total)

    structural_read = {}
    for key, members in (
        ("discount_share", ("deep_discount", "shallow_discount")),
        ("premium_share", ("shallow_premium", "deep_premium")),
        ("extreme_share", ("deep_discount", "deep_premium")),
    ):
        then_pct = combined_share(members, then_counts, then_total)
        now_pct = combined_share(members, now_counts, now_total)
        structural_read[key] = {
            "then_pct": then_pct,
            "now_pct": now_pct,
            "change_pp": round(now_pct - then_pct, 1),
        }

    dominant_transitions = [
        {
            "from_key": source,
            "from_label": GROUP_LOCATION_LABELS[source],
            "to_key": destination,
            "to_label": GROUP_LOCATION_LABELS[destination],
            "count": count,
        }
        for (source, destination), count in sorted(
            transition_counts.items(),
            key=lambda item: (-item[1], item[0][0], item[0][1]),
        )[:5]
    ]
    return {
        "window": window,
        "window_semantics": "elapsed_calendar_time",
        "current_at": iso(current_at),
        "comparison_at": iso(comparison_at),
        "locations": locations,
        "structural_read": structural_read,
        "universe": {
            "now_eligible": now_total,
            "then_eligible": then_total,
            "common_eligible": comparable,
            "added_or_became_eligible": added_or_became_eligible,
            "removed_or_became_ineligible": removed_or_became_ineligible,
        },
        "flow": {
            "moved_higher": moved_higher,
            "moved_lower": moved_lower,
            "unchanged": unchanged,
            "net_higher": moved_higher - moved_lower,
            "comparable_symbols": comparable,
        },
        "coverage": {
            "total_symbols": len(seen_symbols),
            "total_eligible": now_total,
            "comparable_symbols": comparable,
            "comparable_with_new_observation": comparable_with_new_observation,
            "comparable_without_new_observation": (
                comparable - comparable_with_new_observation
            ),
            "unavailable_or_incomparable": len(seen_symbols) - comparable,
        },
        "symbol_movements": symbol_movements,
        "dominant_transitions": dominant_transitions,
    }


def observation_from_row(row: Mapping[str, Any]) -> Observation:
    return Observation(
        id=int(row["id"]),
        event_id=str(row["event_id"]),
        schema_version=str(row["schema_version"]),
        symbol=str(row["symbol"]),
        route=Route(str(row["route"])),
        observation_type=ObservationType(str(row["observation_type"])),
        observation_price=Decimal(row["observation_price"]),
        observation_price_tick=Decimal(row["observation_price_tick"]),
        ipda_20w_high=Decimal(row["ipda_20w_high"]),
        ipda_20w_low=Decimal(row["ipda_20w_low"]),
        observed_at=row["observed_at"],
        received_at=row["received_at"],
    )


def transition_signature(transition: MRZTransition) -> dict[str, Any]:
    old = transition.old_mrz
    new = transition.new_mrz
    return {
        "event_key": transition.event_key,
        "sequence": transition.sequence,
        "event_type": transition.event_type.value,
        "symbol": transition.symbol,
        "route_owner": transition.route_owner.value,
        "activation_source": new.activation_source.value,
        "previous_route_owner": (
            transition.previous_route_owner.value
            if transition.previous_route_owner
            else None
        ),
        "occurred_at": transition.occurred_at,
        "trigger_event_id": transition.trigger_event_id,
        "old_core_mrz_lower": old.core_mrz_lower if old else None,
        "old_core_mrz_upper": old.core_mrz_upper if old else None,
        "new_core_mrz_lower": new.core_mrz_lower,
        "new_core_mrz_upper": new.core_mrz_upper,
        "new_core_mrz_midpoint": new.core_mrz_midpoint,
        "structural_location": new.structural_location.value,
        "confirming_observation_count": new.confirming_observation_count,
        "old_supporting_observation_count": (
            old.supporting_observation_count if old else None
        ),
        "new_supporting_observation_count": new.supporting_observation_count,
        "old_formation_started_at": old.formation_started_at if old else None,
        "old_formation_completed_at": old.formation_completed_at if old else None,
        "old_formation_duration_seconds": (
            old.formation_duration_seconds if old else None
        ),
        "new_formation_started_at": new.formation_started_at,
        "new_formation_completed_at": new.formation_completed_at,
        "new_formation_duration_seconds": new.formation_duration_seconds,
        "details": transition.details,
    }


def active_from_row(row: Mapping[str, Any] | None) -> ActiveMRZ | None:
    if not row:
        return None
    return ActiveMRZ(
        symbol=str(row["symbol"]),
        route_owner=Route(str(row["route_owner"])),
        core_mrz_lower=Decimal(row["core_mrz_lower"]),
        core_mrz_upper=Decimal(row["core_mrz_upper"]),
        core_mrz_midpoint=Decimal(row["core_mrz_midpoint"]),
        structural_location=StructuralLocation(str(row["structural_location"])),
        confirming_observation_count=int(row["confirming_observation_count"]),
        supporting_observation_count=int(row["supporting_observation_count"]),
        activated_at=row["activated_at"],
        activation_event_id=str(row["activation_event_id"]),
        formation_started_at=row.get("formation_started_at"),
        formation_completed_at=row.get("formation_completed_at"),
        formation_duration_seconds=(
            Decimal(row["formation_duration_seconds"])
            if row.get("formation_duration_seconds") is not None
            else None
        ),
        ipda_20w_high_at_activation=Decimal(row["ipda_20w_high_at_activation"]),
        ipda_20w_low_at_activation=Decimal(row["ipda_20w_low_at_activation"]),
        ipda_width_at_activation=Decimal(row["ipda_width_at_activation"]),
        normalized_span_at_activation=Decimal(row["normalized_span_at_activation"]),
        instrument_tick=Decimal(row["instrument_tick"]),
        activation_source=ActivationSource(
            str(row.get("activation_source") or "PRODUCTION_QUALIFIED")
        ),
    )


def promoted_active_from_row(row: Mapping[str, Any] | None) -> ActiveMRZ | None:
    if not row:
        return None
    return ActiveMRZ(
        symbol=str(row["symbol"]),
        route_owner=Route(str(row["route_owner"])),
        core_mrz_lower=Decimal(row["candidate_lower"]),
        core_mrz_upper=Decimal(row["candidate_upper"]),
        core_mrz_midpoint=Decimal(row["candidate_midpoint"]),
        structural_location=StructuralLocation(str(row["structural_location"])),
        confirming_observation_count=int(row["supporting_observation_count"]),
        supporting_observation_count=int(row["supporting_observation_count"]),
        activated_at=row["candidate_timestamp"],
        activation_event_id=str(row["trigger_event_id"]),
        formation_started_at=row["formation_started_at"],
        formation_completed_at=row["formation_completed_at"],
        formation_duration_seconds=Decimal(row["formation_duration_seconds"]),
        ipda_20w_high_at_activation=Decimal(row["ipda_20w_high"]),
        ipda_20w_low_at_activation=Decimal(row["ipda_20w_low"]),
        ipda_width_at_activation=Decimal(row["ipda_width"]),
        normalized_span_at_activation=Decimal(row["normalized_span"]),
        instrument_tick=Decimal(row["instrument_tick"]),
        activation_source=ActivationSource.OPERATOR_PROMOTED,
    )


def migration_provenance_payload(
    row: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not row:
        return {"has_migrated": False}
    previous_midpoint = (
        Decimal(row["old_core_mrz_lower"])
        + Decimal(row["old_core_mrz_upper"])
    ) / Decimal("2")
    current_midpoint = Decimal(row["new_core_mrz_midpoint"])
    direction = "UP" if current_midpoint > previous_midpoint else "DOWN"
    return {
        "has_migrated": True,
        "direction": direction,
        "migrated_at": iso(row["occurred_at"]),
        "previous_activated_at": iso(row.get("previous_activated_at")),
        "previous_lower": number(row["old_core_mrz_lower"]),
        "previous_upper": number(row["old_core_mrz_upper"]),
        "current_lower": number(row["new_core_mrz_lower"]),
        "current_upper": number(row["new_core_mrz_upper"]),
        "route_owner": str(row["route_owner"]),
        "migration_event_id": str(row["trigger_event_id"]),
    }


def current_migration_provenance(
    cursor: RealDictCursor,
    active: ActiveMRZ | None,
) -> dict[str, Any]:
    if active is None:
        return migration_provenance_payload(None)
    cursor.execute(
        """
        SELECT
            current_event.occurred_at,
            current_event.trigger_event_id,
            current_event.route_owner,
            current_event.old_core_mrz_lower,
            current_event.old_core_mrz_upper,
            current_event.new_core_mrz_lower,
            current_event.new_core_mrz_upper,
            current_event.new_core_mrz_midpoint,
            previous_authority.occurred_at AS previous_activated_at
        FROM mrz_events current_event
        LEFT JOIN LATERAL (
            SELECT source_event.occurred_at
            FROM mrz_events source_event
            WHERE source_event.symbol = current_event.symbol
              AND source_event.sequence < current_event.sequence
              AND source_event.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
              AND source_event.route_owner = current_event.previous_route_owner
              AND source_event.new_core_mrz_lower = current_event.old_core_mrz_lower
              AND source_event.new_core_mrz_upper = current_event.old_core_mrz_upper
              AND source_event.occurred_at <= current_event.occurred_at
            ORDER BY source_event.sequence DESC
            LIMIT 1
        ) previous_authority ON TRUE
        WHERE current_event.symbol = %s
          AND current_event.event_type = 'MRZ_MIGRATED'
          AND current_event.trigger_event_id = %s
          AND current_event.occurred_at = %s
          AND current_event.route_owner = %s
          AND current_event.new_core_mrz_lower = %s
          AND current_event.new_core_mrz_upper = %s
          AND current_event.new_core_mrz_midpoint = %s
        ORDER BY current_event.sequence DESC
        LIMIT 1
        """,
        (
            active.symbol,
            active.activation_event_id,
            active.activated_at,
            active.route_owner.value,
            active.core_mrz_lower,
            active.core_mrz_upper,
            active.core_mrz_midpoint,
        ),
    )
    return migration_provenance_payload(cursor.fetchone())


def concentration_ranking_payload(
    route_windows: Mapping[Route, Sequence[Observation]],
) -> dict[str, Any] | None:
    diagnostics = (
        evaluate_concentration(route_windows[route], route).diagnostic
        for route in Route
    )
    eligible = [
        diagnostic
        for diagnostic in diagnostics
        if (
            diagnostic.retained_observation_count >= diagnostic.minimum_required_count
            and diagnostic.minimum_required_allowance_pct is not None
        )
    ]
    if not eligible:
        return None
    selected = min(
        eligible,
        key=lambda diagnostic: (
            diagnostic.minimum_required_allowance_pct,
            -diagnostic.retained_observation_count,
            diagnostic.route.value,
        ),
    )
    return {
        "route": selected.route.value,
        "observation_count": selected.retained_observation_count,
        "minimum_required_allowance_pct": decimal_text(
            selected.minimum_required_allowance_pct
        ),
        "configured_allowance_pct": decimal_text(selected.configured_allowance_pct),
        "allowance_difference_pct_points": decimal_text(
            selected.allowance_difference_pct_points
        ),
    }


class EdgeRepository:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def ingest(self, payload: ObservationPayload, price_tick: Decimal) -> IngestionOutcome:
        return self._ingest(payload, price_tick)

    def _ingest(self, payload, price_tick, *, connection=None, historical_recovery=False):
        raw_payload = payload.model_dump(mode="json", exclude={"webhook_secret"})
        with (nullcontext(connection) if connection is not None else transaction(self.database_url)) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                epoch = writer_epoch(cursor, payload.symbol)
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (payload.symbol,))
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM active_mrz WHERE symbol = %s) AS active",
                    (payload.symbol,),
                )
                was_active = bool(cursor.fetchone()["active"])
                cursor.execute(
                    """
                    INSERT INTO observations (
                        event_id, schema_version, symbol, route, observation_type,
                        observation_price, observation_price_tick,
                        ipda_20w_high, ipda_20w_low, observed_at, raw_payload
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (event_id) DO NOTHING
                    RETURNING *
                    """,
                    (
                        payload.event_id,
                        payload.schema_version,
                        payload.symbol,
                        payload.route.value,
                        payload.observation_type.value,
                        payload.observation_price,
                        price_tick,
                        payload.ipda_20w_high,
                        payload.ipda_20w_low,
                        payload.observed_at,
                        Json(raw_payload),
                    ),
                )
                inserted = cursor.fetchone()
                if inserted is None:
                    if epoch:
                        cursor.execute("SELECT raw_payload FROM observations WHERE event_id = %s", (payload.event_id,))
                        previous = cursor.fetchone()
                        if previous and previous["raw_payload"] != raw_payload:
                            LOGGER.warning("CEL duplicate event ID with different source payload: %s", payload.event_id)
                    if not historical_recovery:
                        cursor.execute(
                            """
                            UPDATE ingestion_metrics
                            SET duplicate_payload_count = duplicate_payload_count + 1
                            WHERE singleton = TRUE
                            """
                        )
                    from app.dhr_capture import is_recovered
                    return IngestionOutcome(
                        accepted=False,
                        duplicate=True,
                        event_id=payload.event_id,
                        symbol=payload.symbol,
                        replay=None,
                        triggered_transitions=(),
                        recovered_source=is_recovered(cursor, payload.event_id),
                    )

                cursor.execute(
                    """
                    INSERT INTO instruments (symbol)
                    VALUES (%s)
                    ON CONFLICT (symbol) DO NOTHING
                    """,
                    (payload.symbol,),
                )
                cursor.execute(
                    """
                    INSERT INTO symbol_primary_hypotheses (
                        symbol, hypothesis, derived_hypothesis,
                        operator_override_hypothesis,
                        established_at, updated_at, updated_by, source
                    ) VALUES (%s, %s, %s, NULL, %s, %s, 'EDGE_AUTOMATIC', 'EDGE_DERIVED')
                    ON CONFLICT (symbol) DO NOTHING
                    RETURNING symbol
                    """,
                    (
                        payload.symbol,
                        payload.route.value,
                        payload.route.value,
                        inserted["received_at"],
                        inserted["received_at"],
                    ),
                )
                if cursor.fetchone() is not None:
                    cursor.execute(
                        """
                        INSERT INTO primary_hypothesis_history (
                            symbol, previous_hypothesis, new_hypothesis, action,
                            operator_identity, note, acted_at
                        ) VALUES (%s, NULL, %s, 'EDGE_DERIVED_INITIALIZED',
                                  'EDGE_AUTOMATIC',
                                  'Initial hypothesis derived from first canonical route observation.',
                                  %s)
                        """,
                        (payload.symbol, payload.route.value, inserted["received_at"]),
                    )

                cursor.execute(
                    """
                    SELECT * FROM observations
                    WHERE symbol = %s
                    ORDER BY observed_at ASC, received_at ASC, id ASC
                    """,
                    (payload.symbol,),
                )
                symbol_observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )
                cursor.execute(
                    "SELECT * FROM operator_mrz_promotions WHERE symbol = %s",
                    (payload.symbol,),
                )
                promotion = cursor.fetchone()
                promoted_activation = promoted_active_from_row(promotion)
                replay = replay_symbol(
                    symbol_observations,
                    promoted_activation=promoted_activation,
                )
                held = False
                if epoch and not historical_recovery:
                    from app.dhr_replay import pending_sources, preserve_decisions, witnesses
                    pins = witnesses(cursor, payload.symbol)
                    if pins is not None:
                        unpublished = pending_sources(cursor, payload.symbol)
                        if unpublished:
                            replay = replay_symbol(tuple(obs for obs in symbol_observations if obs.event_id not in unpublished),
                                                   promoted_activation=promoted_activation)
                        cursor.execute("SELECT * FROM mrz_events WHERE symbol=%s ORDER BY sequence", (payload.symbol,))
                        stored = cursor.fetchall()
                        replay, held = preserve_decisions(cursor, replay, stored, pins)
                        # Late evidence cannot introduce a historical trigger without reconciliation.
                        known = {row["event_key"] for row in stored}
                        held = held or any(
                            t.event_key not in known and t.trigger_event_id != payload.event_id
                            for t in replay.transitions
                        )
                if held:
                    from app.dhr_capture import stage_observation_revision
                    cursor.execute("SELECT instrument_id FROM cel_instrument WHERE symbol=%s", (payload.symbol,))
                    instrument = cursor.fetchone()["instrument_id"]
                    capture = open_capture(cursor, epoch, "reconcile", f"dhr-hold:{payload.event_id}")
                    stage_observation_revision(cursor, capture, instrument, payload.symbol, symbol_observations,
                                               [payload.event_id])
                else:
                    self._replace_derived_state(cursor, replay)
                origin = None
                if epoch and not historical_recovery and not held:
                    origin = "forward" if replay.latest_observation.event_id == payload.event_id else "late"
                    capture = open_capture(cursor, epoch, origin, f"observation:{payload.event_id}")
                    capture_revision(cursor, capture, payload.symbol, symbol_observations, replay, promotion,
                                     accepted_observation_id=payload.event_id)
                if not held:
                    self._record_structural_development(
                        cursor,
                        symbol=payload.symbol,
                        source_trigger_event_id=payload.event_id,
                        capture_origin=origin,
                    )
                    self._sync_near_miss_episodes(
                        cursor,
                        symbol=payload.symbol,
                        trigger_event_id=payload.event_id,
                        was_active=was_active,
                        historical_recovery=historical_recovery,
                    )
                if not historical_recovery:
                    cursor.execute(
                        """
                        UPDATE ingestion_metrics
                        SET accepted_payload_count = accepted_payload_count + 1,
                            latest_accepted_webhook_at = %s
                        WHERE singleton = TRUE
                        """,
                        (inserted["received_at"],),
                    )
                triggered = tuple(
                    transition
                    for transition in replay.transitions
                    if not held and transition.trigger_event_id == payload.event_id
                )
                return IngestionOutcome(
                    accepted=True,
                    duplicate=False,
                    event_id=payload.event_id,
                    symbol=payload.symbol,
                    replay=replay,
                    triggered_transitions=triggered,
                    reconciliation_hold=held,
                )

    @staticmethod
    def _record_structural_transitions(
        cursor: RealDictCursor,
        transitions: Sequence[MRZTransition],
    ) -> None:
        """Persist opposite-route activations without changing canonical MRZ state."""
        for transition in transitions:
            cursor.execute(
                """
                SELECT hypothesis, version
                FROM symbol_primary_hypotheses
                WHERE symbol = %s
                FOR SHARE
                """,
                (transition.symbol,),
            )
            primary = cursor.fetchone()
            if primary is None:
                continue
            previous = str(primary["hypothesis"])
            candidate = transition.route_owner.value
            if previous == candidate:
                continue
            new = transition.new_mrz
            cursor.execute(
                """
                INSERT INTO structural_transitions (
                    activation_event_key, trigger_event_id, symbol,
                    previous_hypothesis, candidate_hypothesis,
                    primary_hypothesis_version,
                    activation_event_time, core_mrz_lower, core_mrz_upper,
                    structural_location, confirming_observation_count
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (activation_event_key) DO NOTHING
                """,
                (
                    transition.event_key,
                    transition.trigger_event_id,
                    transition.symbol,
                    previous,
                    candidate,
                    int(primary["version"]),
                    transition.occurred_at,
                    new.core_mrz_lower,
                    new.core_mrz_upper,
                    new.structural_location.value,
                    new.confirming_observation_count,
                ),
            )

    @staticmethod
    def _record_structural_development(
        cursor: RealDictCursor,
        *,
        symbol: str,
        source_trigger_event_id: str,
        capture_origin: str | None = None,
    ) -> None:
        """Record derived evidence with a versioned, first-known release gate."""
        cursor.execute(
            """
            SELECT
                event.event_key, event.sequence, event.event_type,
                event.symbol, event.route_owner, event.occurred_at,
                event.trigger_event_id, event.created_at AS first_known_at,
                event.new_core_mrz_lower, event.new_core_mrz_upper,
                event.new_core_mrz_midpoint,
                trigger.observation_price_tick AS instrument_tick,
                trigger.received_at AS source_received_at
            FROM mrz_events AS event
            LEFT JOIN observations AS trigger
              ON trigger.event_id = event.trigger_event_id
            WHERE event.symbol = %s
              AND event.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
            ORDER BY event.occurred_at ASC, event.created_at ASC,
                     event.sequence ASC
            """,
            (symbol,),
        )
        rows = tuple(cursor.fetchall())
        if not rows:
            return
        current = classify_structural_history(rows)
        previous = classify_structural_history(rows[:-1]) if len(rows) > 1 else None
        latest = meaningful_development(previous, current)
        # The display can prefer a developing pivot over a turn confirmed by
        # the same migration. Preserve the display record and record that turn.
        last_state = rows[-1]
        confirmed = next((
            pivot for pivot in reversed(current["pivots"])
            if pivot["type"] in DEVELOPMENT_CATEGORIES
            and pivot["supporting_event_ids"][-1] == last_state["event_key"]
        ), None)
        developments = {
            item["development_id"]: item for item in (latest, confirmed) if item
        }
        if not developments:
            return
        cursor.execute(
            """
            SELECT release.available, release.detector_version, release.live_after,
                   (to_jsonb(release)->>'equal_levels_live_after')::timestamptz AS equal_levels_live_after,
                   to_jsonb(release) ? 'equal_levels_live_after' AS equal_levels_supported,
                   prefs.structural_development_enabled, prefs.structural_development_enabled_at,
                   (prefs.alert_scope = 'ALL_SYMBOLS' OR EXISTS (
                       SELECT 1 FROM saved_symbol_groups g WHERE %s = ANY(g.member_symbols)
                   )) AS tracked_scope
            FROM structural_development_alert_release release
            LEFT JOIN notification_preferences prefs ON prefs.singleton
            WHERE release.singleton
            """,
            (symbol,),
        )
        release = cursor.fetchone()
        for development in developments.values():
            first_known = datetime.fromisoformat(
                str(development["first_known_time"]).replace("Z", "+00:00")
            )
            # Both market time and first-known time must cross the cutoff.
            # A spool drain cannot turn an older webhook into a live alert.
            live_eligible = bool(
                capture_origin == "forward"
                and development["maturity"] == "confirmed"
                and last_state["trigger_event_id"] == source_trigger_event_id
                and development["supporting_event_ids"][-1] == last_state["event_key"]
                and release
                and release["available"]
                and release["detector_version"] == current["detector_version"]
                and last_state["occurred_at"] >= release["live_after"]
                and first_known >= release["live_after"]
            )
            if development["type"] in EQUAL_DEVELOPMENT_TYPES:
                if not release or not release["equal_levels_supported"]:
                    continue
                # New categories require the independent release boundary and
                # event-time preference/scope. Baseline and delayed old markets
                # cannot acquire live eligibility on subsequent publication.
                boundary = release and release["equal_levels_live_after"]
                enabled_at = release and release["structural_development_enabled_at"]
                live_eligible = bool(
                    live_eligible and boundary and enabled_at
                    and release["structural_development_enabled"] and release["tracked_scope"]
                    and last_state["source_received_at"] is not None
                    and min(last_state["occurred_at"], first_known, last_state["source_received_at"])
                        >= max(boundary, enabled_at)
                )
            EdgeRepository._persist_structural_development(
                cursor, symbol, source_trigger_event_id, current, development, live_eligible,
            )

    @staticmethod
    def _persist_structural_development(
        cursor, symbol, source_trigger_event_id, current, development, live_eligible,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO structural_developments (
                development_key, symbol, source_trigger_event_id,
                development_type, maturity, migration_structure,
                route_hypothesis, migration_sequence, pivot_event_key,
                supporting_event_keys, event_time, first_known_time,
                confirmation_time, detector_version, live_eligible
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s
            )
            ON CONFLICT (development_key) DO NOTHING
            """,
            (
                development["development_id"],
                symbol,
                source_trigger_event_id,
                development["type"],
                development["maturity"],
                current["migration_structure"],
                persisted_route_hypothesis(current["route_hypothesis"]),
                development["migration_sequence"],
                development["pivot_event_key"],
                Json(development["supporting_event_ids"]),
                development["event_time"],
                development["first_known_time"],
                development["confirmation_time"],
                current["detector_version"],
                live_eligible,
            ),
        )

    def review_structural_transition(
        self,
        transition_id: int,
        *,
        action: str,
        expected_version: int,
        operator_identity: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        raise StructuralTransitionConflict(
            "transition_review_retired",
            "Legacy Structural Transition review is retained for audit only.",
        )
        decision = action.strip().upper()
        if decision not in {"DEFER", "PROMOTE", "RETAIN_PRIMARY"}:
            raise ValueError("Unsupported transition review action")
        identity = operator_identity.strip()
        if not identity:
            raise ValueError("operator_identity is required")
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT * FROM structural_transitions WHERE id = %s FOR UPDATE",
                    (transition_id,),
                )
                transition = cursor.fetchone()
                if transition is None:
                    raise StructuralTransitionConflict(
                        "transition_not_found", "Structural transition was not found."
                    )
                if int(transition["version"]) != expected_version:
                    raise StructuralTransitionConflict(
                        "stale_transition", "Transition changed; refresh before reviewing."
                    )
                if str(transition["status"]) != "PENDING":
                    raise StructuralTransitionConflict(
                        "transition_already_reviewed", "Transition has already been reviewed."
                    )
                cursor.execute(
                    "SELECT * FROM symbol_primary_hypotheses WHERE symbol = %s FOR UPDATE",
                    (transition["symbol"],),
                )
                primary = cursor.fetchone()
                if (
                    primary is None
                    or str(primary["hypothesis"]) != str(transition["previous_hypothesis"])
                    or int(primary["version"])
                    != int(transition["primary_hypothesis_version"])
                ):
                    raise StructuralTransitionConflict(
                        "primary_hypothesis_changed",
                        "Primary Hypothesis changed; this decision is stale.",
                    )
                previous = str(primary["hypothesis"])
                new_hypothesis = previous
                new_status = "PENDING"
                reviewed = False
                if decision == "PROMOTE":
                    new_hypothesis = str(transition["candidate_hypothesis"])
                    new_status = "PROMOTED"
                    reviewed = True
                    cursor.execute(
                        """
                        UPDATE symbol_primary_hypotheses
                        SET hypothesis = %s, version = version + 1,
                            operator_override_hypothesis = %s,
                            updated_at = clock_timestamp(), updated_by = %s,
                            source = 'TRANSITION_PROMOTED'
                        WHERE symbol = %s
                        """,
                        (
                            new_hypothesis, new_hypothesis,
                            identity, transition["symbol"],
                        ),
                    )
                    cursor.execute(
                        """
                        INSERT INTO primary_hypothesis_history (
                            symbol, previous_hypothesis, new_hypothesis, action,
                            transition_id, operator_identity, note
                        ) VALUES (%s, %s, %s, 'PROMOTED', %s, %s, %s)
                        """,
                        (
                            transition["symbol"], previous, new_hypothesis,
                            transition_id, identity, note,
                        ),
                    )
                elif decision == "RETAIN_PRIMARY":
                    new_status = "RETAINED_PRIMARY"
                    reviewed = True
                cursor.execute(
                    """
                    INSERT INTO structural_transition_review_history (
                        transition_id, action, previous_status, new_status,
                        previous_hypothesis, new_hypothesis,
                        operator_identity, note
                    ) VALUES (%s, %s, 'PENDING', %s, %s, %s, %s, %s)
                    """,
                    (
                        transition_id, decision, new_status, previous,
                        new_hypothesis, identity, note,
                    ),
                )
                cursor.execute(
                    """
                    UPDATE structural_transitions
                    SET status = %s, version = version + 1,
                        reviewed_at = CASE WHEN %s THEN clock_timestamp() ELSE reviewed_at END,
                        reviewed_by = CASE WHEN %s THEN %s ELSE reviewed_by END,
                        review_note = CASE WHEN %s THEN %s ELSE review_note END,
                        updated_at = clock_timestamp()
                    WHERE id = %s
                    RETURNING *
                    """,
                    (
                        new_status, reviewed, reviewed, identity,
                        reviewed, note, transition_id,
                    ),
                )
                reviewed_transition = cursor.fetchone()
                cursor.execute(
                    """
                    UPDATE web_push_notifications
                    SET transition_review_status = %s
                    WHERE structural_transition_id = %s
                    """,
                    (new_status, transition_id),
                )
                return structural_transition_payload(reviewed_transition)

    def structural_transition_detail(
        self,
        transition_id: int,
        *,
        window: str = "20D",
    ) -> dict[str, Any] | None:
        """Return one canonical transition review projection without mutation."""
        duration = LOCATION_HISTORY_WINDOWS.get(window)
        if duration is None:
            raise ValueError("Unsupported transition review window")
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT transaction_timestamp() AS as_of")
                as_of = cursor.fetchone()["as_of"]
                cursor.execute(
                    """
                    SELECT transition.*, primary_state.hypothesis AS effective_hypothesis,
                           primary_state.derived_hypothesis,
                           primary_state.operator_override_hypothesis,
                           primary_state.version AS effective_hypothesis_version,
                           primary_state.source AS hypothesis_source
                    FROM structural_transitions AS transition
                    INNER JOIN symbol_primary_hypotheses AS primary_state
                        ON primary_state.symbol = transition.symbol
                    WHERE transition.id = %s
                    """,
                    (transition_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                symbol = str(row["symbol"])
                cursor.execute(
                    """
                    SELECT *
                    FROM observations
                    WHERE symbol = %s AND received_at <= %s
                    ORDER BY observed_at ASC, received_at ASC, id ASC
                    """,
                    (symbol, as_of),
                )
                observations = tuple(
                    observation_from_row(item) for item in cursor.fetchall()
                )
                comparison_at = as_of - duration
                current_observation = observations[-1] if observations else None
                start_observation = next(
                    (
                        item for item in reversed(observations)
                        if item.observed_at <= comparison_at
                    ),
                    None,
                )

                def location_payload(observation: Observation | None) -> dict[str, Any] | None:
                    if observation is None:
                        return None
                    location = classify_ipda_location(
                        observation.observation_price,
                        observation.ipda_20w_high,
                        observation.ipda_20w_low,
                    )
                    if location is None:
                        return None
                    value = location.value
                    return {
                        "location": value,
                        "label": GROUP_LOCATION_LABELS.get(
                            value,
                            value.replace("_", " ").title(),
                        ),
                        "observed_at": iso(observation.observed_at),
                        "event_id": observation.event_id,
                    }

                cursor.execute(
                    """
                    SELECT event.event_key, event.event_type, event.route_owner,
                           event.previous_route_owner, event.occurred_at,
                           trigger.received_at AS known_at,
                           event.trigger_event_id,
                           event.new_core_mrz_lower, event.new_core_mrz_upper
                    FROM mrz_events AS event
                    INNER JOIN observations AS trigger
                        ON trigger.event_id = event.trigger_event_id
                    WHERE event.symbol = %s
                      AND trigger.received_at <= %s
                    ORDER BY event.occurred_at DESC, event.sequence DESC,
                             event.event_key DESC
                    LIMIT 8
                    """,
                    (symbol, as_of),
                )
                recent_events = []
                previous_structure = None
                for event in cursor.fetchall():
                    relationship = "CANONICAL_HISTORY"
                    if str(event["event_key"]) == str(row["activation_event_key"]):
                        relationship = "NEW_OPPOSITE_STRUCTURE"
                    elif (
                        str(event["route_owner"]) == str(row["previous_hypothesis"])
                        and event["occurred_at"] < row["activation_event_time"]
                        and previous_structure is None
                    ):
                        relationship = "PREVIOUS_STRUCTURE"
                    item = {
                        "event_key": str(event["event_key"]),
                        "event_type": str(event["event_type"]),
                        "route": str(event["route_owner"]),
                        "previous_route": (
                            str(event["previous_route_owner"])
                            if event.get("previous_route_owner") else None
                        ),
                        "occurred_at": iso(event["occurred_at"]),
                        "known_at": iso(event["known_at"]),
                        "trigger_event_id": str(event["trigger_event_id"]),
                        "lower": decimal_text(event["new_core_mrz_lower"]),
                        "upper": decimal_text(event["new_core_mrz_upper"]),
                        "relationship": relationship,
                    }
                    recent_events.append(item)
                    if relationship == "PREVIOUS_STRUCTURE":
                        previous_structure = item
                payload = structural_transition_payload(row)
                payload.update({
                    "effective_primary_hypothesis": str(row["effective_hypothesis"]),
                    "derived_hypothesis": str(row["derived_hypothesis"]),
                    "operator_override_hypothesis": row.get("operator_override_hypothesis"),
                    "effective_hypothesis_version": int(row["effective_hypothesis_version"]),
                    "hypothesis_source": str(row["hypothesis_source"]),
                    "comparison_window": window,
                    "ipda_movement": {
                        "start": location_payload(start_observation),
                        "current": location_payload(current_observation),
                    },
                    "previous_structure": previous_structure,
                    "recent_mrz_events": recent_events,
                    "canonical_evidence_ref": (
                        f"/mrz/events?symbol={symbol}"
                        f"&event={str(row['activation_event_key'])}"
                    ),
                })
                return payload
        finally:
            connection.close()

    def reconcile_current_pressure_states(self) -> dict[str, int]:
        """Compatibility no-op: operational Pressure reconciliation is retired."""
        return {"baselined": 0, "recovered": 0, "retired": 1}

    def ingest_tradedesk_lifecycle(
        self,
        payload: TradeDeskLifecyclePayload,
    ) -> TradeDeskLifecycleIngestionOutcome:
        mss_at = datetime.fromtimestamp(payload.mss_at / 1000, tz=timezone.utc)
        event_at = datetime.fromtimestamp(payload.event_at / 1000, tz=timezone.utc)
        rr_qualified_at = (
            datetime.fromtimestamp(payload.rr_qualified_at / 1000, tz=timezone.utc)
            if payload.rr_qualified_at is not None
            else None
        )
        entry_touched_at = (
            datetime.fromtimestamp(payload.entry_touched_at / 1000, tz=timezone.utc)
            if payload.entry_touched_at is not None
            else None
        )
        entry_confirmed_at = (
            datetime.fromtimestamp(payload.entry_confirmed_at / 1000, tz=timezone.utc)
            if payload.entry_confirmed_at is not None
            else None
        )
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (payload.setup_id,),
                )
                cursor.execute(
                    """
                    INSERT INTO tradedesk_lifecycle_events (
                        schema_version, event_id, setup_id, event_type,
                        symbol, direction, mss_at, event_at,
                        sweep_price, target_price, target_side, grade,
                        rr_qualified_at, rr_source, rr_reference_price, setup_rr,
                        event_price, chart_timeframe, range_timeframe, message,
                        entry_id, entry_attempt, entry_source, confirmation_method,
                        entry_zone_top, entry_zone_bottom,
                        range_low, range_high, range_third, minimum_grade,
                        grade_at_touch, grade_at_confirmation,
                        entry_touched_at, entry_confirmed_at,
                        entry_price, stop_price, entry_rr,
                        mrz_context_id, exit_ladder_available, frozen_exit_ladder,
                        initial_risk, level_ids, level_price, excursion_r, contact_mode,
                        mfe_pre_terminal_price, mfe_pre_terminal_r,
                        mae_pre_terminal_price, mae_pre_terminal_r,
                        mfe_inclusive_price, mfe_inclusive_r,
                        mae_inclusive_price, mae_inclusive_r,
                        best_level_pre_terminal_ids, best_level_pre_terminal_price,
                        best_level_pre_terminal_r, best_level_pre_terminal_at,
                        terminal_bar_levels_touched
                    )
                    VALUES (
                        %(schema_version)s, %(event_id)s, %(setup_id)s, %(event_type)s,
                        %(symbol)s, %(direction)s, %(mss_at)s, %(event_at)s,
                        %(sweep_price)s, %(target_price)s, %(target_side)s, %(grade)s,
                        %(rr_qualified_at)s, %(rr_source)s, %(rr_reference_price)s, %(setup_rr)s,
                        %(event_price)s, %(chart_timeframe)s, %(range_timeframe)s, %(message)s,
                        %(entry_id)s, %(entry_attempt)s, %(entry_source)s, %(confirmation_method)s,
                        %(entry_zone_top)s, %(entry_zone_bottom)s,
                        %(range_low)s, %(range_high)s, %(range_third)s,
                        %(minimum_grade)s, %(grade_at_touch)s,
                        %(grade_at_confirmation)s, %(entry_touched_at)s, %(entry_confirmed_at)s,
                        %(entry_price)s, %(stop_price)s, %(entry_rr)s,
                        %(mrz_context_id)s, %(exit_ladder_available)s, %(frozen_exit_ladder)s,
                        %(initial_risk)s, %(level_ids)s, %(level_price)s, %(excursion_r)s,
                        %(contact_mode)s, %(mfe_pre_terminal_price)s, %(mfe_pre_terminal_r)s,
                        %(mae_pre_terminal_price)s, %(mae_pre_terminal_r)s,
                        %(mfe_inclusive_price)s, %(mfe_inclusive_r)s,
                        %(mae_inclusive_price)s, %(mae_inclusive_r)s,
                        %(best_level_pre_terminal_ids)s, %(best_level_pre_terminal_price)s,
                        %(best_level_pre_terminal_r)s, %(best_level_pre_terminal_at)s,
                        %(terminal_bar_levels_touched)s
                    )
                    ON CONFLICT (event_id) DO NOTHING
                    RETURNING received_at
                    """,
                    {
                        **payload.model_dump(exclude={
                            "frozen_exit_ladder", "terminal_bar_levels_touched",
                            "level_mask", "terminal_level_mask", "reached_mask",
                        }),
                        "mss_at": mss_at,
                        "event_at": event_at,
                        "rr_qualified_at": rr_qualified_at,
                        "entry_touched_at": entry_touched_at,
                        "entry_confirmed_at": entry_confirmed_at,
                        "best_level_pre_terminal_at": (
                            datetime.fromtimestamp(
                                payload.best_level_pre_terminal_at / 1000,
                                tz=timezone.utc,
                            )
                            if payload.best_level_pre_terminal_at is not None
                            else None
                        ),
                        "frozen_exit_ladder": Json([
                            item.model_dump(mode="json")
                            for item in payload.frozen_exit_ladder
                        ]) if payload.frozen_exit_ladder is not None else None,
                        "level_ids": Json(payload.level_ids) if payload.level_ids is not None else None,
                        "best_level_pre_terminal_ids": Json(payload.best_level_pre_terminal_ids)
                        if payload.best_level_pre_terminal_ids is not None else None,
                        "terminal_bar_levels_touched": (
                            Json({"reached_mask": payload.reached_mask})
                            if payload.reached_mask is not None
                            else Json({"level_mask": payload.terminal_level_mask})
                            if payload.terminal_level_mask is not None
                            else Json([
                                item.model_dump(mode="json")
                                for item in payload.terminal_bar_levels_touched
                            ]) if payload.terminal_bar_levels_touched is not None else None
                        ),
                    },
                )
                inserted = cursor.fetchone()
                if inserted is None:
                    cursor.execute(
                        """
                        UPDATE tradedesk_setups
                        SET last_received_at = clock_timestamp()
                        WHERE setup_id = (
                            SELECT setup_id
                            FROM tradedesk_lifecycle_events
                            WHERE event_id = %s
                        )
                        """,
                        (payload.event_id,),
                    )
                    if payload.entry_id is not None:
                        cursor.execute(
                            """
                            UPDATE tradedesk_entry_attempts
                            SET last_received_at = clock_timestamp()
                            WHERE entry_id = %s
                            """,
                            (payload.entry_id,),
                        )
                    return TradeDeskLifecycleIngestionOutcome(
                        duplicate=True,
                        event_id=payload.event_id,
                        setup_id=payload.setup_id,
                        rr_conflicts=(),
                    )

                received_at = inserted["received_at"]
                cursor.execute(
                    "SELECT * FROM tradedesk_setups WHERE setup_id = %s FOR UPDATE",
                    (payload.setup_id,),
                )
                setup = cursor.fetchone()
                incoming_grade = (
                    payload.grade if payload.grade in {"A", "A+"} else None
                )
                incoming_status = {
                    "SETUP_FAILED": "FAILED",
                    "SETUP_RETIRED": "RETIRED",
                    "TARGET_TAKEN": "TARGET_TAKEN",
                }.get(payload.event_type, "LIVE")

                if setup is None:
                    cursor.execute(
                        """
                        INSERT INTO tradedesk_setups (
                            setup_id, symbol, direction, mss_at,
                            sweep_price, target_price, target_side,
                            rr_qualified_at, rr_source, rr_reference_price, setup_rr,
                            highest_grade, status,
                            first_seen_at, last_event_at, last_received_at
                        )
                        VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s
                        )
                        """,
                        (
                            payload.setup_id,
                            payload.symbol,
                            payload.direction,
                            mss_at,
                            payload.sweep_price,
                            payload.target_price,
                            payload.target_side,
                            rr_qualified_at,
                            payload.rr_source,
                            payload.rr_reference_price,
                            payload.setup_rr,
                            incoming_grade,
                            incoming_status,
                            received_at,
                            event_at,
                            received_at,
                        ),
                    )
                    self._ingest_tradedesk_entry_attempt(
                        cursor,
                        payload,
                        event_at=event_at,
                        received_at=received_at,
                        entry_touched_at=entry_touched_at,
                        entry_confirmed_at=entry_confirmed_at,
                    )
                    return TradeDeskLifecycleIngestionOutcome(
                        duplicate=False,
                        event_id=payload.event_id,
                        setup_id=payload.setup_id,
                        rr_conflicts=(),
                    )

                rr_values = {
                    "rr_qualified_at": rr_qualified_at,
                    "rr_source": payload.rr_source,
                    "rr_reference_price": payload.rr_reference_price,
                    "setup_rr": payload.setup_rr,
                }
                frozen_rr: dict[str, Any] = {}
                rr_conflicts: list[str] = []
                for field, incoming in rr_values.items():
                    current = setup[field]
                    if current is None:
                        frozen_rr[field] = incoming
                    else:
                        frozen_rr[field] = current
                        if incoming is not None and incoming != current:
                            rr_conflicts.append(field)

                grade_rank = {None: 0, "A": 1, "A+": 2}
                current_grade = setup["highest_grade"]
                highest_grade = (
                    incoming_grade
                    if grade_rank[incoming_grade] > grade_rank[current_grade]
                    else current_grade
                )
                current_status = str(setup["status"])
                status = current_status
                if current_status == "LIVE" and incoming_status != "LIVE":
                    status = incoming_status
                elif current_status == "RETIRED" and incoming_status == "TARGET_TAKEN":
                    status = "TARGET_TAKEN"

                cursor.execute(
                    """
                    UPDATE tradedesk_setups
                    SET rr_qualified_at = %s,
                        rr_source = %s,
                        rr_reference_price = %s,
                        setup_rr = %s,
                        highest_grade = %s,
                        status = %s,
                        last_event_at = GREATEST(last_event_at, %s),
                        last_received_at = %s
                    WHERE setup_id = %s
                    """,
                    (
                        frozen_rr["rr_qualified_at"],
                        frozen_rr["rr_source"],
                        frozen_rr["rr_reference_price"],
                        frozen_rr["setup_rr"],
                        highest_grade,
                        status,
                        event_at,
                        received_at,
                        payload.setup_id,
                    ),
                )
                self._ingest_tradedesk_entry_attempt(
                    cursor,
                    payload,
                    event_at=event_at,
                    received_at=received_at,
                    entry_touched_at=entry_touched_at,
                    entry_confirmed_at=entry_confirmed_at,
                )
                conflicts = tuple(rr_conflicts)
                if conflicts:
                    LOGGER.warning(
                        "TradeDesk frozen RR conflict preserved without overwrite",
                        extra={
                            "event_id": payload.event_id,
                            "setup_id": payload.setup_id,
                            "conflicting_fields": list(conflicts),
                        },
                    )
                return TradeDeskLifecycleIngestionOutcome(
                    duplicate=False,
                    event_id=payload.event_id,
                    setup_id=payload.setup_id,
                    rr_conflicts=conflicts,
                )

    def _ingest_tradedesk_entry_attempt(
        self,
        cursor: RealDictCursor,
        payload: TradeDeskLifecyclePayload,
        *,
        event_at: datetime,
        received_at: datetime,
        entry_touched_at: datetime | None,
        entry_confirmed_at: datetime | None,
    ) -> None:
        if payload.event_type not in {
            "ENTRY_TOUCHED",
            "ENTRY_CONFIRMED",
            "ENTRY_INVALIDATED",
            "ENTRY_STOPPED",
            "ENTRY_TARGET_TAKEN",
            "ENTRY_AMBIGUOUS",
            "ENTRY_EXIT_LEVEL_REACHED",
        }:
            return

        cursor.execute(
            "SELECT * FROM tradedesk_entry_attempts WHERE entry_id = %s FOR UPDATE",
            (payload.entry_id,),
        )
        attempt = cursor.fetchone()
        if attempt is None:
            cursor.execute(
                """
                INSERT INTO tradedesk_entry_attempts (
                    entry_id, setup_id, attempt_no, status, source,
                    confirmation_method, zone_top, zone_bottom,
                    range_low, range_high, range_third,
                    minimum_grade, grade_at_touch, grade_at_confirmation,
                    touched_at, confirmed_at, entry_price, stop_price,
                    target_price, entry_rr, last_event_at, last_received_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    payload.entry_id,
                    payload.setup_id,
                    payload.entry_attempt,
                    "CANDIDATE",
                    payload.entry_source,
                    payload.confirmation_method,
                    payload.entry_zone_top,
                    payload.entry_zone_bottom,
                    payload.range_low,
                    payload.range_high,
                    payload.range_third,
                    payload.minimum_grade,
                    payload.grade_at_touch,
                    payload.grade_at_confirmation,
                    entry_touched_at,
                    entry_confirmed_at,
                    payload.entry_price,
                    payload.stop_price,
                    payload.target_price,
                    payload.entry_rr,
                    event_at,
                    received_at,
                ),
            )
        else:
            cursor.execute(
                """
                UPDATE tradedesk_entry_attempts
                SET minimum_grade = COALESCE(minimum_grade, %s),
                    grade_at_touch = COALESCE(grade_at_touch, %s),
                    grade_at_confirmation = COALESCE(grade_at_confirmation, %s),
                    confirmed_at = COALESCE(confirmed_at, %s),
                    entry_price = COALESCE(entry_price, %s),
                    stop_price = COALESCE(stop_price, %s),
                    entry_rr = COALESCE(entry_rr, %s),
                    last_event_at = GREATEST(last_event_at, %s),
                    last_received_at = %s
                WHERE entry_id = %s
                """,
                (
                    payload.minimum_grade,
                    payload.grade_at_touch,
                    payload.grade_at_confirmation,
                    entry_confirmed_at,
                    payload.entry_price,
                    payload.stop_price,
                    payload.entry_rr,
                    event_at,
                    received_at,
                    payload.entry_id,
                ),
            )

        cursor.execute(
            """
            SELECT event_type, event_at, entry_confirmed_at
            FROM tradedesk_lifecycle_events
            WHERE entry_id = %s
            ORDER BY event_at, event_id
            """,
            (payload.entry_id,),
        )
        status = self._tradedesk_entry_status(cursor.fetchall())
        cursor.execute(
            "UPDATE tradedesk_entry_attempts SET status = %s WHERE entry_id = %s",
            (status, payload.entry_id),
        )
        self._rebuild_tradedesk_trade_result(cursor, str(payload.entry_id))

    @staticmethod
    def _tradedesk_entry_status(events: Sequence[Mapping[str, Any]]) -> str:
        """Project one entry from immutable market-time events, independent of receipt order."""
        confirmed_times = [
            event["entry_confirmed_at"]
            for event in events
            if event["entry_confirmed_at"] is not None
        ]
        confirmed_at = min(confirmed_times) if confirmed_times else None
        invalidated_times = [
            event["event_at"]
            for event in events
            if event["event_type"] == "ENTRY_INVALIDATED"
        ]
        invalidated_at = min(invalidated_times) if invalidated_times else None
        if invalidated_at is not None and (
            confirmed_at is None or invalidated_at < confirmed_at
        ):
            return "INVALIDATED"

        if any(event["event_type"] == "ENTRY_AMBIGUOUS" for event in events):
            return "AMBIGUOUS"

        terminal = [
            event
            for event in events
            if event["event_type"] in {"ENTRY_STOPPED", "ENTRY_TARGET_TAKEN"}
        ]
        if terminal:
            first_terminal_at = min(event["event_at"] for event in terminal)
            first_types = {
                event["event_type"]
                for event in terminal
                if event["event_at"] == first_terminal_at
            }
            if first_types == {"ENTRY_STOPPED", "ENTRY_TARGET_TAKEN"}:
                return "AMBIGUOUS"
            return "STOPPED" if "ENTRY_STOPPED" in first_types else "TARGET_TAKEN"

        return "CONFIRMED" if confirmed_at is not None else "CANDIDATE"

    def _rebuild_tradedesk_trade_result(
        self,
        cursor: RealDictCursor,
        entry_id: str,
    ) -> None:
        """Rebuild one trade result only from immutable lifecycle and MRZ authority."""
        cursor.execute(
            """
            SELECT *
            FROM tradedesk_lifecycle_events
            WHERE entry_id = %s
            ORDER BY event_at, event_id
            """,
            (entry_id,),
        )
        events = list(cursor.fetchall())
        confirmations = [
            event for event in events if event["event_type"] == "ENTRY_CONFIRMED"
        ]
        if not confirmations:
            cursor.execute(
                "DELETE FROM tradedesk_trade_results WHERE entry_id = %s",
                (entry_id,),
            )
            return

        confirmation = confirmations[0]
        cursor.execute(
            """
            SELECT attempt.*, setup.symbol, setup.direction
            FROM tradedesk_entry_attempts attempt
            JOIN tradedesk_setups setup USING (setup_id)
            WHERE attempt.entry_id = %s
            """,
            (entry_id,),
        )
        attempt = cursor.fetchone()
        if attempt is None:
            raise ValueError(f"Missing TradeDesk entry projection for {entry_id}")

        opened_at = confirmation["entry_confirmed_at"] or confirmation["event_at"]
        ambiguous = [
            event for event in events
            if event["event_type"] == "ENTRY_AMBIGUOUS"
            and event["event_at"] > opened_at
        ]
        terminal_candidates = [
            event for event in events
            if event["event_type"] in {"ENTRY_STOPPED", "ENTRY_TARGET_TAKEN"}
            and event["event_at"] > opened_at
        ]
        terminal = None
        status = "OPEN"
        if ambiguous:
            terminal = min(
                ambiguous,
                key=lambda event: (event["event_at"], event["event_id"]),
            )
            status = "AMBIGUOUS"
        elif terminal_candidates:
            first_at = min(event["event_at"] for event in terminal_candidates)
            first = [event for event in terminal_candidates if event["event_at"] == first_at]
            types = {event["event_type"] for event in first}
            if types == {"ENTRY_STOPPED", "ENTRY_TARGET_TAKEN"}:
                status = "AMBIGUOUS"
                terminal = min(first, key=lambda event: event["event_id"])
            else:
                terminal = min(first, key=lambda event: event["event_id"])
                status = "LOSS" if terminal["event_type"] == "ENTRY_STOPPED" else "WIN"

        closed_at = terminal["event_at"] if terminal is not None else None
        terminal_evidence = terminal["terminal_bar_levels_touched"] if terminal is not None else None
        summary_terminal = (
            isinstance(terminal_evidence, dict) and "reached_mask" in terminal_evidence
        )
        reach_events = [
            event for event in events
            if event["event_type"] == "ENTRY_EXIT_LEVEL_REACHED"
            and event["event_at"] > opened_at
            and (closed_at is None or event["event_at"] < closed_at)
            and not summary_terminal
        ]
        frozen_groups = {
            tuple(sorted(group["level_ids"])): Decimal(str(group["level_price"]))
            for group in (confirmation["frozen_exit_ladder"] or [])
            if group.get("eligible")
        }
        reached_levels = []
        reached_groups: set[tuple[str, ...]] = set()
        best_reach = None
        for event in reach_events:
            group_id = tuple(sorted(event["level_ids"] or []))
            if (
                group_id in reached_groups
                or frozen_groups.get(group_id) != event["level_price"]
            ):
                continue
            reached_groups.add(group_id)
            reached_levels.append({
                "event_id": event["event_id"],
                "event_at": event["event_at"].isoformat(),
                "level_ids": event["level_ids"],
                "level_price": str(event["level_price"]),
                "excursion_r": str(event["excursion_r"]),
                "contact_mode": event["contact_mode"],
            })
            if best_reach is None or event["excursion_r"] > best_reach["excursion_r"]:
                best_reach = event

        initial_risk = confirmation["initial_risk"]
        if initial_risk is None:
            initial_risk = abs(attempt["entry_price"] - attempt["stop_price"])
        best_summary = None
        if summary_terminal:
            reached_mask = int(terminal_evidence["reached_mask"])
            for group in confirmation["frozen_exit_ladder"] or []:
                group_mask = sum(
                    1 << TRADEDESK_EXIT_LEVEL_ORDER.index(level_id)
                    for level_id in group["level_ids"]
                )
                if not group.get("eligible") or not group_mask & reached_mask:
                    continue
                level_price = Decimal(str(group["level_price"]))
                excursion_r = max(
                    Decimal(0),
                    Decimal(1 if attempt["direction"] == "LONG" else -1)
                    * (level_price - attempt["entry_price"]) / initial_risk,
                )
                reached_levels.append({
                    "level_ids": group["level_ids"],
                    "level_price": str(level_price),
                    "excursion_r": str(excursion_r),
                    "contact_mode": None,
                })
                if (
                    best_summary is None
                    or group["destination_order"] > best_summary["destination_order"]
                ):
                    best_summary = {**group, "excursion_r": excursion_r}
        complete = confirmation["schema_version"] == "1.2" and (
            terminal is None or terminal["schema_version"] == "1.2"
        )
        terminal_type = terminal["event_type"] if terminal is not None else None
        if status == "AMBIGUOUS" and terminal_type != "ENTRY_AMBIGUOUS":
            terminal_type = "ENTRY_AMBIGUOUS"

        terminal_levels = terminal_evidence
        compact_terminal = isinstance(terminal_levels, dict) and "level_mask" in terminal_levels
        core_terminal = summary_terminal or (
            compact_terminal and terminal is not None and all(
                terminal[field] is None for field in (
                    "mae_pre_terminal_price", "mae_pre_terminal_r",
                    "mfe_inclusive_price", "mfe_inclusive_r",
                    "mae_inclusive_price", "mae_inclusive_r",
                )
            )
        )
        if summary_terminal:
            terminal_levels = None
        elif compact_terminal:
            mask = int(terminal_levels["level_mask"])
            terminal_levels = []
            for group in confirmation["frozen_exit_ladder"] or []:
                group_mask = sum(
                    1 << TRADEDESK_EXIT_LEVEL_ORDER.index(level_id)
                    for level_id in group["level_ids"]
                )
                if group_mask & mask:
                    terminal_levels.append({
                        "level_ids": group["level_ids"],
                        "level_price": group["level_price"],
                    })

        derive_best = compact_terminal and best_reach is not None
        best_ids = best_summary["level_ids"] if best_summary is not None else (
            best_reach["level_ids"] if derive_best else (
            terminal["best_level_pre_terminal_ids"] if terminal is not None else None
        ))
        best_price = best_summary["level_price"] if best_summary is not None else (
            best_reach["level_price"] if derive_best else (
            terminal["best_level_pre_terminal_price"] if terminal is not None else None
        ))
        best_r = best_summary["excursion_r"] if best_summary is not None else (
            best_reach["excursion_r"] if derive_best else (
            terminal["best_level_pre_terminal_r"] if terminal is not None else None
        ))
        best_at = None if summary_terminal else (best_reach["event_at"] if derive_best else (
            terminal["best_level_pre_terminal_at"] if terminal is not None else None
        ))

        cursor.execute(
            """
            SELECT min(occurred_at) AS first_at,
                   max(occurred_at) AS latest_at,
                   count(*) AS migration_count
            FROM mrz_events
            WHERE symbol = %s
              AND event_type = 'MRZ_MIGRATED'
              AND occurred_at > %s
              AND (%s::timestamptz IS NULL OR occurred_at < %s)
            """,
            (attempt["symbol"], opened_at, closed_at, closed_at),
        )
        migrations = cursor.fetchone()

        cursor.execute(
            """
            INSERT INTO tradedesk_trade_results (
                entry_id, status, opened_at, closed_at,
                terminal_event_id, terminal_event_type, initial_risk,
                mrz_context_id, frozen_exit_ladder, reached_levels,
                best_level_pre_terminal_ids, best_level_pre_terminal_price,
                best_level_pre_terminal_r, best_level_pre_terminal_at,
                mfe_pre_terminal_price, mfe_pre_terminal_r,
                mae_pre_terminal_price, mae_pre_terminal_r,
                mfe_inclusive_price, mfe_inclusive_r,
                mae_inclusive_price, mae_inclusive_r,
                terminal_bar_levels_touched,
                mrz_migrated_while_open, first_pending_migration_at,
                latest_pending_migration_at, pending_migration_count,
                evidence_version, evidence_complete, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, clock_timestamp()
            )
            ON CONFLICT (entry_id) DO UPDATE SET
                status = EXCLUDED.status,
                opened_at = EXCLUDED.opened_at,
                closed_at = EXCLUDED.closed_at,
                terminal_event_id = EXCLUDED.terminal_event_id,
                terminal_event_type = EXCLUDED.terminal_event_type,
                initial_risk = EXCLUDED.initial_risk,
                mrz_context_id = EXCLUDED.mrz_context_id,
                frozen_exit_ladder = EXCLUDED.frozen_exit_ladder,
                reached_levels = EXCLUDED.reached_levels,
                best_level_pre_terminal_ids = EXCLUDED.best_level_pre_terminal_ids,
                best_level_pre_terminal_price = EXCLUDED.best_level_pre_terminal_price,
                best_level_pre_terminal_r = EXCLUDED.best_level_pre_terminal_r,
                best_level_pre_terminal_at = EXCLUDED.best_level_pre_terminal_at,
                mfe_pre_terminal_price = EXCLUDED.mfe_pre_terminal_price,
                mfe_pre_terminal_r = EXCLUDED.mfe_pre_terminal_r,
                mae_pre_terminal_price = EXCLUDED.mae_pre_terminal_price,
                mae_pre_terminal_r = EXCLUDED.mae_pre_terminal_r,
                mfe_inclusive_price = EXCLUDED.mfe_inclusive_price,
                mfe_inclusive_r = EXCLUDED.mfe_inclusive_r,
                mae_inclusive_price = EXCLUDED.mae_inclusive_price,
                mae_inclusive_r = EXCLUDED.mae_inclusive_r,
                terminal_bar_levels_touched = EXCLUDED.terminal_bar_levels_touched,
                mrz_migrated_while_open = EXCLUDED.mrz_migrated_while_open,
                first_pending_migration_at = EXCLUDED.first_pending_migration_at,
                latest_pending_migration_at = EXCLUDED.latest_pending_migration_at,
                pending_migration_count = EXCLUDED.pending_migration_count,
                evidence_version = EXCLUDED.evidence_version,
                evidence_complete = EXCLUDED.evidence_complete,
                updated_at = EXCLUDED.updated_at
            """,
            (
                entry_id, status, opened_at, closed_at,
                terminal["event_id"] if terminal is not None and status != "AMBIGUOUS" else (
                    terminal["event_id"] if terminal is not None and terminal["event_type"] == "ENTRY_AMBIGUOUS" else None
                ),
                terminal_type, initial_risk,
                confirmation["mrz_context_id"],
                Json(confirmation["frozen_exit_ladder"])
                if confirmation["frozen_exit_ladder"] is not None else None,
                Json(reached_levels),
                Json(best_ids) if best_ids is not None else None,
                best_price, best_r, best_at,
                terminal["mfe_pre_terminal_price"] if terminal is not None else None,
                terminal["mfe_pre_terminal_r"] if terminal is not None else None,
                terminal["mae_pre_terminal_price"] if terminal is not None else None,
                terminal["mae_pre_terminal_r"] if terminal is not None else None,
                terminal["mfe_inclusive_price"] if terminal is not None else None,
                terminal["mfe_inclusive_r"] if terminal is not None else None,
                terminal["mae_inclusive_price"] if terminal is not None else None,
                terminal["mae_inclusive_r"] if terminal is not None else None,
                Json(terminal_levels) if terminal_levels is not None else None,
                migrations["migration_count"] > 0,
                migrations["first_at"], migrations["latest_at"], migrations["migration_count"],
                "1.2-core" if complete and core_terminal else (
                    "1.2" if complete else "1.1-legacy"
                ),
                complete,
            ),
        )

    def rebuild_tradedesk_trade_results(self) -> None:
        """Deterministically reconstruct the result projection from immutable evidence."""
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("DELETE FROM tradedesk_trade_results")
                cursor.execute(
                    """
                    SELECT DISTINCT entry_id
                    FROM tradedesk_lifecycle_events
                    WHERE entry_id IS NOT NULL
                    ORDER BY entry_id
                    """
                )
                for row in cursor.fetchall():
                    self._rebuild_tradedesk_trade_result(cursor, str(row["entry_id"]))

    def _refresh_tradedesk_migration_context(
        self,
        cursor: RealDictCursor,
        symbol: str,
    ) -> None:
        cursor.execute(
            """
            SELECT result.entry_id
            FROM tradedesk_trade_results result
            JOIN tradedesk_entry_attempts attempt USING (entry_id)
            JOIN tradedesk_setups setup USING (setup_id)
            WHERE setup.symbol = %s
            ORDER BY result.entry_id
            """,
            (symbol,),
        )
        for row in cursor.fetchall():
            self._rebuild_tradedesk_trade_result(cursor, str(row["entry_id"]))

    def _replace_derived_state(self, cursor: RealDictCursor, replay: ReplayResult) -> None:
        cursor.execute("SELECT * FROM mrz_events WHERE symbol = %s", (replay.symbol,))
        existing = cursor.fetchall()
        # Native keys carry a display sequence. Match by transition origin so
        # renumbering does not make an unchanged fact newly known.
        def origin(row):
            return row["event_type"], row["trigger_event_id"], row["activation_source"]

        prior = {origin(row): row for row in existing}
        projected = [transition_signature(item) for item in replay.transitions]
        if len(prior) != len(existing) or len({origin(row) for row in projected}) != len(projected):
            raise ValueError(f"Ambiguous native MRZ transition origin for {replay.symbol}")

        keep_ids = set()
        inserts = []
        for row in projected:
            old = prior.get(origin(row))
            unchanged = old is not None and all(
                old[key] == value for key, value in row.items() if key not in {"event_key", "sequence"}
            )
            if unchanged and old["event_key"] == row["event_key"] and old["sequence"] == row["sequence"]:
                keep_ids.add(old["id"])
                continue
            inserts.append((row, old["id"] if old else None, old["created_at"] if unchanged else None))

        removed = [row["id"] for row in existing if row["id"] not in keep_ids]
        if removed:
            # Remove superseded slots before writing so renumbering cannot
            # collide with the unique (symbol, sequence) index.
            cursor.execute("DELETE FROM mrz_events WHERE id = ANY(%s)", (removed,))
        for row, old_id, first_known_at in inserts:
            columns = sql.SQL(", ").join(map(sql.Identifier, row))
            placeholders = sql.SQL(", ").join([sql.Placeholder()] * len(row))
            cursor.execute(
                sql.SQL("""
                    INSERT INTO mrz_events (id, created_at, {})
                    VALUES (COALESCE(%s, nextval(pg_get_serial_sequence('mrz_events', 'id'))),
                            COALESCE(%s, clock_timestamp()), {})
                    """).format(columns, placeholders),
                (old_id, first_known_at, *(Json(value) if key == "details" else value for key, value in row.items())),
            )

        active = replay.active_mrz
        if active is None:
            cursor.execute("DELETE FROM active_mrz WHERE symbol = %s", (replay.symbol,))
            self._refresh_tradedesk_migration_context(cursor, replay.symbol)
            return
        cursor.execute(
            """
            INSERT INTO active_mrz (
                symbol, route_owner, core_mrz_lower, core_mrz_upper,
                core_mrz_midpoint, structural_location, confirming_observation_count,
                supporting_observation_count,
                activation_source,
                activated_at, activation_event_id,
                formation_started_at, formation_completed_at,
                formation_duration_seconds,
                ipda_20w_high_at_activation, ipda_20w_low_at_activation,
                ipda_width_at_activation, normalized_span_at_activation,
                instrument_tick, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s,
                clock_timestamp()
            )
            ON CONFLICT (symbol) DO UPDATE SET
                route_owner = EXCLUDED.route_owner,
                core_mrz_lower = EXCLUDED.core_mrz_lower,
                core_mrz_upper = EXCLUDED.core_mrz_upper,
                core_mrz_midpoint = EXCLUDED.core_mrz_midpoint,
                structural_location = EXCLUDED.structural_location,
                confirming_observation_count = EXCLUDED.confirming_observation_count,
                supporting_observation_count = EXCLUDED.supporting_observation_count,
                activation_source = EXCLUDED.activation_source,
                activated_at = EXCLUDED.activated_at,
                activation_event_id = EXCLUDED.activation_event_id,
                formation_started_at = EXCLUDED.formation_started_at,
                formation_completed_at = EXCLUDED.formation_completed_at,
                formation_duration_seconds = EXCLUDED.formation_duration_seconds,
                ipda_20w_high_at_activation = EXCLUDED.ipda_20w_high_at_activation,
                ipda_20w_low_at_activation = EXCLUDED.ipda_20w_low_at_activation,
                ipda_width_at_activation = EXCLUDED.ipda_width_at_activation,
                normalized_span_at_activation = EXCLUDED.normalized_span_at_activation,
                instrument_tick = EXCLUDED.instrument_tick,
                updated_at = clock_timestamp()
            """,
            (
                active.symbol,
                active.route_owner.value,
                active.core_mrz_lower,
                active.core_mrz_upper,
                active.core_mrz_midpoint,
                active.structural_location.value,
                active.confirming_observation_count,
                active.supporting_observation_count,
                active.activation_source.value,
                active.activated_at,
                active.activation_event_id,
                active.formation_started_at,
                active.formation_completed_at,
                active.formation_duration_seconds,
                active.ipda_20w_high_at_activation,
                active.ipda_20w_low_at_activation,
                active.ipda_width_at_activation,
                active.normalized_span_at_activation,
                active.instrument_tick,
            ),
        )
        self._replace_production_confirmation(cursor, replay)
        self._refresh_tradedesk_migration_context(cursor, replay.symbol)

    def promote_current_near_miss(
        self,
        symbol: str,
        route: Route,
        candidate_identity: str,
    ) -> PromotionOutcome:
        normalized = normalize_symbol(symbol)
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                epoch = writer_epoch(cursor, normalized)
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (normalized,),
                )
                cursor.execute(
                    "SELECT * FROM operator_mrz_promotions WHERE symbol = %s",
                    (normalized,),
                )
                existing_promotion = cursor.fetchone()
                cursor.execute("SELECT * FROM active_mrz WHERE symbol = %s", (normalized,))
                existing_active = active_from_row(cursor.fetchone())
                if existing_promotion is not None:
                    if (
                        str(existing_promotion["candidate_identity"])
                        == candidate_identity
                        and existing_active is not None
                    ):
                        return PromotionOutcome(
                            symbol=normalized,
                            route=Route(str(existing_promotion["route_owner"])),
                            candidate_identity=candidate_identity,
                            duplicate=True,
                            trigger_event_id=str(existing_promotion["trigger_event_id"]),
                        )
                    raise PromotionConflict(
                        "active_mrz_exists",
                        f"{normalized} already has authoritative MRZ history.",
                    )
                if existing_active is not None:
                    raise PromotionConflict(
                        "active_mrz_exists",
                        f"{normalized} already has an authoritative MRZ.",
                    )

                cursor.execute(
                    """
                    SELECT * FROM observations
                    WHERE schema_version = '4.3'
                    ORDER BY symbol ASC, route ASC,
                             observed_at ASC, received_at ASC, id ASC
                    """
                )
                observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )
                cursor.execute("SELECT symbol FROM active_mrz ORDER BY symbol")
                active_symbols = {str(row["symbol"]) for row in cursor.fetchall()}
                candidates = current_production_near_misses(
                    observations,
                    active_symbols=active_symbols,
                    limit=None,
                )
                candidate = next(
                    (
                        row
                        for row in candidates
                        if row["symbol"] == normalized and row["route"] == route.value
                    ),
                    None,
                )
                if candidate is None:
                    raise PromotionConflict(
                        "candidate_no_longer_current",
                        "Candidate changed or is no longer a current production near miss. "
                        "Review the latest report before promoting.",
                    )
                if candidate["candidate_identity"] != candidate_identity:
                    raise PromotionConflict(
                        "candidate_changed",
                        "Candidate changed. Review the latest near miss before promoting.",
                    )

                supporting_ids = tuple(candidate["supporting_observation_ids"])
                observations_by_id = {item.event_id: item for item in observations}
                try:
                    supporting = tuple(
                        observations_by_id[event_id] for event_id in supporting_ids
                    )
                    trigger = observations_by_id[str(candidate["candidate_event_id"])]
                except KeyError as exc:
                    raise PromotionConflict(
                        "candidate_evidence_missing",
                        "Canonical candidate evidence is no longer available.",
                    ) from exc
                if (
                    len(supporting) < 4
                    or any(item.symbol != normalized or item.route is not route for item in supporting)
                    or trigger.event_id not in supporting_ids
                ):
                    raise PromotionConflict(
                        "candidate_evidence_invalid",
                        "Canonical candidate evidence is not promotion-eligible.",
                    )

                lower = Decimal(str(candidate["candidate_lower_boundary"]))
                upper = Decimal(str(candidate["candidate_upper_boundary"]))
                midpoint = Decimal(str(candidate["candidate_midpoint"]))
                required = Decimal(str(candidate["minimum_required_allowance_pct"]))
                threshold = Decimal(str(candidate["configured_allowance_pct"]))
                structural_location = classify_structural_location(
                    route,
                    midpoint,
                    trigger.ipda_20w_high,
                    trigger.ipda_20w_low,
                )
                if structural_location is None:
                    raise PromotionConflict(
                        "candidate_structurally_ineligible",
                        "Candidate no longer satisfies structural eligibility.",
                    )
                cluster = Cluster(
                    members=supporting,
                    lower=lower,
                    upper=upper,
                    midpoint=midpoint,
                    normalized_span=required / Decimal("100"),
                )
                cursor.execute("SELECT clock_timestamp() AS promoted_at")
                promoted_at = cursor.fetchone()["promoted_at"]
                promotion_key = f"OPERATOR_PROMOTION:{candidate_identity}"
                cursor.execute(
                    """
                    INSERT INTO operator_mrz_promotions (
                        promotion_key, symbol, route_owner, candidate_identity,
                        evaluator_identity, candidate_lower, candidate_upper,
                        candidate_midpoint, structural_location, normalized_span,
                        minimum_required_allowance_pct, production_threshold_pct,
                        shortfall_percentage_points, supporting_observation_count,
                        supporting_observation_ids, candidate_timestamp,
                        trigger_event_id, formation_started_at,
                        formation_completed_at, formation_duration_seconds,
                        ipda_20w_high, ipda_20w_low, ipda_width,
                        instrument_tick, promoted_at, operator_identity
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, NULL
                    )
                    RETURNING *
                    """,
                    (
                        promotion_key,
                        normalized,
                        route.value,
                        candidate_identity,
                        candidate["evaluator_identity"],
                        lower,
                        upper,
                        midpoint,
                        structural_location.value,
                        cluster.normalized_span,
                        required,
                        threshold,
                        required - threshold,
                        cluster.observation_count,
                        Json(list(supporting_ids)),
                        trigger.observed_at,
                        trigger.event_id,
                        cluster.formation_started_at,
                        cluster.formation_completed_at,
                        cluster.formation_duration_seconds,
                        trigger.ipda_20w_high,
                        trigger.ipda_20w_low,
                        trigger.ipda_width,
                        effective_instrument_tick(cluster),
                        promoted_at,
                    ),
                )
                promotion = cursor.fetchone()
                promoted_activation = promoted_active_from_row(promotion)
                if promoted_activation is None:
                    raise RuntimeError("persisted promotion did not produce authority")
                symbol_observations = tuple(
                    item for item in observations if item.symbol == normalized
                )
                replay = replay_symbol(
                    symbol_observations,
                    promoted_activation=promoted_activation,
                )
                if replay.active_mrz is None:
                    raise RuntimeError("operator promotion replay produced no authority")
                self._replace_derived_state(cursor, replay)
                if epoch:
                    capture = open_capture(cursor, epoch, "promotion", promotion_key)
                    capture_revision(cursor, capture, normalized, symbol_observations, replay, promotion)
                cursor.execute(
                    """
                    UPDATE current_production_near_miss_episodes
                    SET canonical_candidate_identity = %s,
                        canonical_candidate_event_id = %s,
                        canonical_candidate_lower = %s,
                        canonical_candidate_upper = %s,
                        canonical_candidate_midpoint = %s,
                        canonical_structural_location = %s,
                        canonical_minimum_required_allowance_pct = %s,
                        canonical_shortfall_percentage_points = %s,
                        canonical_supporting_observation_count = %s,
                        canonical_supporting_observation_ids = %s,
                        canonical_candidate_timestamp = %s,
                        canonical_snapshot_reliable = TRUE,
                        canonical_updated_at = %s,
                        ended_at = %s, ended_reason = 'OPERATOR_PROMOTED'
                    WHERE symbol = %s AND ended_at IS NULL
                    """,
                    (
                        candidate["candidate_identity"],
                        candidate["candidate_event_id"],
                        lower,
                        upper,
                        midpoint,
                        structural_location.value,
                        required,
                        required - threshold,
                        cluster.observation_count,
                        Json(list(supporting_ids)),
                        candidate["candidate_timestamp"],
                        promoted_at,
                        promoted_at,
                        normalized,
                    ),
                )
                return PromotionOutcome(
                    symbol=normalized,
                    route=route,
                    candidate_identity=candidate_identity,
                    duplicate=False,
                    trigger_event_id=trigger.event_id,
                )

    def _replace_production_confirmation(
        self,
        cursor: RealDictCursor,
        replay: ReplayResult,
    ) -> None:
        cursor.execute(
            "SELECT * FROM operator_mrz_promotions WHERE symbol = %s",
            (replay.symbol,),
        )
        promotion = cursor.fetchone()
        if promotion is None:
            return
        cursor.execute(
            "DELETE FROM mrz_production_confirmations WHERE promotion_id = %s",
            (promotion["id"],),
        )
        promoted_active = promoted_active_from_row(promotion)
        if promoted_active is None:
            return
        cursor.execute(
            """
            SELECT * FROM observations
            WHERE symbol = %s
            ORDER BY observed_at ASC, received_at ASC, id ASC
            """,
            (replay.symbol,),
        )
        observations = tuple(
            observation_from_row(row) for row in cursor.fetchall()
        )
        migration_triggers = {
            transition.trigger_event_id
            for transition in replay.transitions
            if transition.event_type.value == "MRZ_MIGRATED"
        }
        windows: dict[Route, deque[Observation]] = {
            Route.BTD: deque(maxlen=ROUTE_OBSERVATION_WINDOW),
            Route.STR: deque(maxlen=ROUTE_OBSERVATION_WINDOW),
        }
        promotion_seen = False
        for incoming in observations:
            windows[incoming.route].append(incoming)
            if not promotion_seen:
                promotion_seen = incoming.event_id == promoted_active.activation_event_id
                continue
            if incoming.event_id in migration_triggers:
                break
            evaluation = evaluate_concentration(
                tuple(windows[incoming.route]),
                incoming.route,
            )
            if (
                evaluation.result is not ConcentrationResult.QUALIFIES
                or evaluation.cluster is None
            ):
                continue
            cluster = evaluation.cluster
            location = classify_structural_location(
                incoming.route,
                cluster.midpoint,
                incoming.ipda_20w_high,
                incoming.ipda_20w_low,
            )
            if location is None:
                continue
            supporting_ids = [item.event_id for item in cluster.members]
            identity_payload = {
                "symbol": replay.symbol,
                "route": incoming.route.value,
                "evaluator_identity": "A-4-1:production-concentration-v1",
                "candidate_lower": str(cluster.lower),
                "candidate_upper": str(cluster.upper),
                "candidate_midpoint": str(cluster.midpoint),
                "supporting_observation_ids": supporting_ids,
                "trigger_event_id": incoming.event_id,
                "qualified_at": iso(incoming.observed_at),
            }
            evaluation_identity = hashlib.sha256(
                json.dumps(
                    identity_payload,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            confirmation_key = (
                f"{promotion['promotion_key']}:PRODUCTION_CONFIRMATION:"
                f"{evaluation_identity}"
            )
            required = cluster.normalized_span * Decimal("100")
            cursor.execute(
                """
                INSERT INTO mrz_production_confirmations (
                    confirmation_key, promotion_id, symbol, route_owner,
                    evaluator_identity, evaluation_identity,
                    qualified_lower, qualified_upper, qualified_midpoint,
                    structural_location, qualified_at, trigger_event_id,
                    normalized_span, minimum_required_allowance_pct,
                    production_threshold_pct, supporting_observation_count,
                    supporting_observation_ids
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    confirmation_key,
                    promotion["id"],
                    replay.symbol,
                    incoming.route.value,
                    "A-4-1:production-concentration-v1",
                    evaluation_identity,
                    cluster.lower,
                    cluster.upper,
                    cluster.midpoint,
                    location.value,
                    incoming.observed_at,
                    incoming.event_id,
                    cluster.normalized_span,
                    required,
                    Decimal("1.00"),
                    cluster.observation_count,
                    Json(supporting_ids),
                ),
            )
            break

    def _sync_near_miss_episodes(
        self,
        cursor: RealDictCursor,
        *,
        symbol: str,
        trigger_event_id: str,
        was_active: bool,
        historical_recovery: bool = False,
    ) -> None:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("CURRENT_PRODUCTION_NEAR_MISS_EPISODES",),
        )
        from app.dhr_capture import enabled

        source = "dhr_read.observations" if enabled(cursor) else "public.observations"
        cursor.execute(
            f"""
            SELECT * FROM {source}
            WHERE schema_version = '4.3'
              AND (NOT %s OR symbol = %s)
            ORDER BY symbol ASC, route ASC,
                     observed_at ASC, received_at ASC, id ASC
            """,
            (historical_recovery, symbol),
        )
        observations = tuple(
            observation_from_row(row) for row in cursor.fetchall()
        )
        previous_observations = tuple(
            item for item in observations if item.event_id != trigger_event_id
        )
        cursor.execute("SELECT symbol FROM active_mrz ORDER BY symbol")
        current_active = {str(row["symbol"]) for row in cursor.fetchall()}
        previous_active = set(current_active)
        if not was_active:
            previous_active.discard(symbol)
        # Episode lifecycle follows the complete eligible population. Reusing the
        # top-five UI cap here makes unchanged candidates falsely exit and re-enter
        # whenever another symbol changes display ranking.
        current_candidates = current_production_near_misses(
            observations,
            active_symbols=current_active,
            limit=None,
        )
        previous_candidates = current_production_near_misses(
            previous_observations,
            active_symbols=previous_active,
            limit=None,
        )
        current_by_history = {
            (str(row["symbol"]), str(row["route"])): row
            for row in current_candidates
        }
        previous_by_history = {
            (str(row["symbol"]), str(row["route"])): row
            for row in previous_candidates
        }
        cursor.execute(
            """
            SELECT * FROM current_production_near_miss_episodes
            WHERE ended_at IS NULL
              AND (NOT %s OR symbol = %s)
            FOR UPDATE
            """,
            (historical_recovery, symbol),
        )
        open_by_history = {
            (str(row["symbol"]), str(row["route_owner"])): row
            for row in cursor.fetchall()
        }
        for history, episode in open_by_history.items():
            candidate = current_by_history.get(history)
            if candidate is not None:
                cursor.execute(
                    """
                    UPDATE current_production_near_miss_episodes
                    SET canonical_candidate_identity = %s,
                        canonical_candidate_event_id = %s,
                        canonical_candidate_lower = %s,
                        canonical_candidate_upper = %s,
                        canonical_candidate_midpoint = %s,
                        canonical_structural_location = %s,
                        canonical_minimum_required_allowance_pct = %s,
                        canonical_shortfall_percentage_points = %s,
                        canonical_supporting_observation_count = %s,
                        canonical_supporting_observation_ids = %s,
                        canonical_candidate_timestamp = %s,
                        canonical_snapshot_reliable = TRUE,
                        canonical_updated_at = clock_timestamp()
                    WHERE id = %s AND ended_at IS NULL
                    """,
                    (
                        candidate["candidate_identity"],
                        candidate["candidate_event_id"],
                        Decimal(str(candidate["candidate_lower_boundary"])),
                        Decimal(str(candidate["candidate_upper_boundary"])),
                        Decimal(str(candidate["candidate_midpoint"])),
                        candidate["structural_location"],
                        Decimal(str(candidate["minimum_required_allowance_pct"])),
                        Decimal(str(candidate["shortfall_percentage_points"])),
                        int(candidate["candidate_observation_count"]),
                        Json(list(candidate["supporting_observation_ids"])),
                        candidate["candidate_timestamp"],
                        episode["id"],
                    ),
                )
                continue
            reason = (
                "SYMBOL_ACTIVATED"
                if history[0] in current_active
                else "NO_LONGER_CURRENT"
            )
            previous_candidate = previous_by_history.get(history)
            if previous_candidate is None:
                cursor.execute(
                    """
                    UPDATE current_production_near_miss_episodes
                    SET ended_at = clock_timestamp(), ended_reason = %s
                    WHERE id = %s AND ended_at IS NULL
                    """,
                    (reason, episode["id"]),
                )
            else:
                cursor.execute(
                    """
                    UPDATE current_production_near_miss_episodes
                    SET canonical_candidate_identity = %s,
                        canonical_candidate_event_id = %s,
                        canonical_candidate_lower = %s,
                        canonical_candidate_upper = %s,
                        canonical_candidate_midpoint = %s,
                        canonical_structural_location = %s,
                        canonical_minimum_required_allowance_pct = %s,
                        canonical_shortfall_percentage_points = %s,
                        canonical_supporting_observation_count = %s,
                        canonical_supporting_observation_ids = %s,
                        canonical_candidate_timestamp = %s,
                        canonical_snapshot_reliable = TRUE,
                        canonical_updated_at = clock_timestamp(),
                        ended_at = clock_timestamp(), ended_reason = %s
                    WHERE id = %s AND ended_at IS NULL
                    """,
                    (
                        previous_candidate["candidate_identity"],
                        previous_candidate["candidate_event_id"],
                        Decimal(str(previous_candidate["candidate_lower_boundary"])),
                        Decimal(str(previous_candidate["candidate_upper_boundary"])),
                        Decimal(str(previous_candidate["candidate_midpoint"])),
                        previous_candidate["structural_location"],
                        Decimal(
                            str(previous_candidate["minimum_required_allowance_pct"])
                        ),
                        Decimal(str(previous_candidate["shortfall_percentage_points"])),
                        int(previous_candidate["candidate_observation_count"]),
                        Json(list(previous_candidate["supporting_observation_ids"])),
                        previous_candidate["candidate_timestamp"],
                        reason,
                        episode["id"],
                    ),
                )
        for history, candidate in current_by_history.items():
            if history in open_by_history:
                continue
            candidate_symbol, route_value = history
            previous = previous_by_history.get(history)
            source = previous or candidate
            deliverable = previous is None
            source_event_id = (
                trigger_event_id
                if deliverable
                else str(source["candidate_event_id"])
            )
            episode_key = (
                f"MRZ_NEAR_MISS:{candidate_symbol}:{route_value}:"
                f"{source_event_id}:{source['candidate_identity']}"
            )
            cursor.execute(
                """
                INSERT INTO current_production_near_miss_episodes (
                    episode_key, symbol, route_owner,
                    source_trigger_event_id, candidate_identity,
                    evaluator_identity, candidate_lower, candidate_upper,
                    candidate_midpoint, structural_location,
                    minimum_required_allowance_pct,
                    production_threshold_pct, shortfall_percentage_points,
                    supporting_observation_count, supporting_observation_ids,
                    candidate_timestamp, deliverable,
                    canonical_candidate_identity,
                    canonical_candidate_event_id,
                    canonical_candidate_lower, canonical_candidate_upper,
                    canonical_candidate_midpoint, canonical_structural_location,
                    canonical_minimum_required_allowance_pct,
                    canonical_shortfall_percentage_points,
                    canonical_supporting_observation_count,
                    canonical_supporting_observation_ids,
                    canonical_candidate_timestamp,
                    canonical_snapshot_reliable, canonical_updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, TRUE, clock_timestamp()
                )
                ON CONFLICT (episode_key) DO NOTHING
                """,
                (
                    episode_key,
                    candidate_symbol,
                    route_value,
                    source_event_id,
                    source["candidate_identity"],
                    source["evaluator_identity"],
                    Decimal(str(source["candidate_lower_boundary"])),
                    Decimal(str(source["candidate_upper_boundary"])),
                    Decimal(str(source["candidate_midpoint"])),
                    source["structural_location"],
                    Decimal(str(source["minimum_required_allowance_pct"])),
                    Decimal(str(source["configured_allowance_pct"])),
                    Decimal(str(source["shortfall_percentage_points"])),
                    int(source["candidate_observation_count"]),
                    Json(list(source["supporting_observation_ids"])),
                    source["candidate_timestamp"],
                    deliverable and not historical_recovery,
                    candidate["candidate_identity"],
                    candidate["candidate_event_id"],
                    Decimal(str(candidate["candidate_lower_boundary"])),
                    Decimal(str(candidate["candidate_upper_boundary"])),
                    Decimal(str(candidate["candidate_midpoint"])),
                    candidate["structural_location"],
                    Decimal(str(candidate["minimum_required_allowance_pct"])),
                    Decimal(str(candidate["shortfall_percentage_points"])),
                    int(candidate["candidate_observation_count"]),
                    Json(list(candidate["supporting_observation_ids"])),
                    candidate["candidate_timestamp"],
                ),
            )

    def record_rejection(
        self,
        *,
        raw_body: bytes,
        event_id: str | None,
        reason_code: str,
        diagnostics: Mapping[str, Any],
        sanitized_payload: Any,
    ) -> None:
        fingerprint = hashlib.sha256(raw_body).hexdigest()
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ingestion_rejections (
                        event_id, reason_code, diagnostics, payload_fingerprint, sanitized_payload
                    ) VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        event_id,
                        reason_code,
                        Json(dict(diagnostics)),
                        fingerprint,
                        Json(sanitized_payload) if sanitized_payload is not None else None,
                    ),
                )
                cursor.execute(
                    """
                    UPDATE ingestion_metrics
                    SET rejected_payload_count = rejected_payload_count + 1
                    WHERE singleton = TRUE
                    """
                )

    def symbol_detail(self, symbol: str) -> dict[str, Any] | None:
        normalized = normalize_symbol(symbol)
        connection = connect_evidence(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM (
                        (
                            SELECT *
                            FROM observations
                            WHERE symbol = %s AND route = 'BTD'
                            ORDER BY observed_at DESC, received_at DESC, id DESC
                            LIMIT %s
                        )
                        UNION ALL
                        (
                            SELECT *
                            FROM observations
                            WHERE symbol = %s AND route = 'STR'
                            ORDER BY observed_at DESC, received_at DESC, id DESC
                            LIMIT %s
                        )
                    ) AS retained_route_windows
                    ORDER BY observed_at ASC, received_at ASC, id ASC
                    """,
                    (
                        normalized,
                        ROUTE_OBSERVATION_WINDOW,
                        normalized,
                        ROUTE_OBSERVATION_WINDOW,
                    ),
                )
                window_rows = cursor.fetchall()
                if not window_rows:
                    return None
                route_windows = {
                    route: tuple(
                        observation_from_row(row)
                        for row in window_rows
                        if row["route"] == route.value
                    )
                    for route in Route
                }
                latest = max(
                    window_rows,
                    key=lambda row: (row["observed_at"], row["received_at"], row["id"]),
                )
                window_counts = {
                    "btd_window_observation_count": len(route_windows[Route.BTD]),
                    "btd_window_started_at": (
                        route_windows[Route.BTD][0].observed_at
                        if route_windows[Route.BTD]
                        else None
                    ),
                    "str_window_observation_count": len(route_windows[Route.STR]),
                    "str_window_started_at": (
                        route_windows[Route.STR][0].observed_at
                        if route_windows[Route.STR]
                        else None
                    ),
                }
                cursor.execute("SELECT * FROM active_mrz WHERE symbol = %s", (normalized,))
                active = active_from_row(cursor.fetchone())
                migration = current_migration_provenance(cursor, active)
                cursor.execute(
                    "SELECT * FROM operator_mrz_promotions WHERE symbol = %s",
                    (normalized,),
                )
                promotion = cursor.fetchone()
                cursor.execute(
                    """
                    SELECT c.*
                    FROM mrz_production_confirmations c
                    INNER JOIN operator_mrz_promotions p ON p.id = c.promotion_id
                    WHERE p.symbol = %s
                    ORDER BY c.qualified_at DESC, c.id DESC
                    LIMIT 1
                    """,
                    (normalized,),
                )
                production_confirmation = cursor.fetchone()
                cursor.execute(
                    """
                    SELECT symbol, asset_class, sector, industry
                    FROM instruments
                    WHERE symbol = %s
                    """,
                    (normalized,),
                )
                taxonomy = instrument_taxonomy_from_row(
                    cursor.fetchone(), normalized
                )
                concentration_checks = None
                if active is None:
                    concentration_checks = {
                        route: evaluate_concentration(route_windows[route], route).diagnostic
                        for route in Route
                    }
                    for diagnostic in concentration_checks.values():
                        if diagnostic.result is ConcentrationResult.QUALIFIES:
                            log_unestablished_qualifying_concentration(normalized, diagnostic)
                return detail_payload(
                    normalized,
                    latest,
                    active,
                    window_counts,
                    concentration_checks,
                    migration,
                    promotion_provenance_payload(promotion),
                    production_confirmation_payload(production_confirmation),
                    taxonomy,
                )
        finally:
            connection.close()

    def symbol_inspection_history(self, symbol: str, *, as_known_at: datetime | None = None, connection=None) -> dict[str, Any]:
        """Return canonical migrations and the recorded candidate at each Near Miss episode."""
        normalized = normalize_symbol(symbol)
        params = {"symbol": normalized, "cutoff": as_known_at}
        owns_connection = connection is None
        if owns_connection:
            connection = connect_evidence(self.database_url)
        try:
            if owns_connection:
                connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT migration.event_key, migration.sequence,
                           migration.route_owner, migration.previous_route_owner,
                           migration.old_core_mrz_lower, migration.old_core_mrz_upper,
                           migration.new_core_mrz_lower, migration.new_core_mrz_upper,
                           migration.new_core_mrz_midpoint, migration.occurred_at,
                           migration.created_at, migration.trigger_event_id,
                           activation.event_key AS activation_event_key,
                           activation.sequence AS activation_sequence
                    FROM mrz_events AS migration
                    LEFT JOIN LATERAL (
                        SELECT event_key, sequence
                        FROM mrz_events AS activation_event
                        WHERE activation_event.symbol = migration.symbol
                          AND activation_event.event_type = 'MRZ_ACTIVATED'
                          AND activation_event.sequence < migration.sequence
                          AND (%(cutoff)s::timestamptz IS NULL OR activation_event.created_at <= %(cutoff)s)
                        ORDER BY activation_event.sequence DESC
                        LIMIT 1
                    ) AS activation ON TRUE
                    WHERE migration.symbol = %(symbol)s
                      AND migration.event_type = 'MRZ_MIGRATED'
                      AND (%(cutoff)s::timestamptz IS NULL OR
                           (migration.occurred_at <= %(cutoff)s AND migration.created_at <= %(cutoff)s))
                    ORDER BY migration.sequence ASC
                    """,
                    params,
                )
                migrations = [
                    {
                        "event_key": row["event_key"],
                        "sequence": row["sequence"],
                        "route": row["route_owner"],
                        "previous_route": row["previous_route_owner"],
                        "activation_event_key": row["activation_event_key"],
                        "activation_sequence": row["activation_sequence"],
                        "from_lower": decimal_text(row["old_core_mrz_lower"]),
                        "from_upper": decimal_text(row["old_core_mrz_upper"]),
                        "to_lower": decimal_text(row["new_core_mrz_lower"]),
                        "to_upper": decimal_text(row["new_core_mrz_upper"]),
                        "direction": migration_direction(row),
                        "observed_at": iso(row["occurred_at"]),
                        "first_known_at": iso(row["created_at"]),
                        "canonical_evidence_ref": row["trigger_event_id"],
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT event.event_key, event.sequence, event.event_type,
                           event.route_owner, event.new_core_mrz_lower,
                           event.new_core_mrz_upper, event.new_core_mrz_midpoint,
                           event.occurred_at, event.created_at,
                           event.trigger_event_id,
                           activation.event_key AS activation_event_key
                    FROM mrz_events AS event
                    LEFT JOIN LATERAL (
                        SELECT activation_event.event_key
                        FROM mrz_events AS activation_event
                        WHERE activation_event.symbol = event.symbol
                          AND activation_event.event_type = 'MRZ_ACTIVATED'
                          AND activation_event.sequence <= event.sequence
                          AND (%(cutoff)s::timestamptz IS NULL OR activation_event.created_at <= %(cutoff)s)
                        ORDER BY activation_event.sequence DESC
                        LIMIT 1
                    ) AS activation ON TRUE
                    WHERE event.symbol = %(symbol)s
                      AND event.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
                      AND (%(cutoff)s::timestamptz IS NULL OR
                           (event.occurred_at <= %(cutoff)s AND event.created_at <= %(cutoff)s))
                    ORDER BY event.occurred_at ASC, event.created_at ASC,
                             event.sequence ASC
                    """,
                    params,
                )
                states = [
                    {
                        "event_key": row["event_key"],
                        "sequence": row["sequence"],
                        "event_type": row["event_type"],
                        "route": row["route_owner"],
                        "activation_event_key": row["activation_event_key"],
                        "lower": decimal_text(row["new_core_mrz_lower"]),
                        "upper": decimal_text(row["new_core_mrz_upper"]),
                        "midpoint": decimal_text(row["new_core_mrz_midpoint"]),
                        "observed_at": iso(row["occurred_at"]),
                        "first_known_at": iso(row["created_at"]),
                        "canonical_evidence_ref": row["trigger_event_id"],
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT episode.episode_key, episode.source_trigger_event_id,
                           episode.candidate_identity, episode.candidate_midpoint,
                           episode.started_at, episode.route_owner,
                           episode.candidate_lower, episode.candidate_upper,
                           episode.minimum_required_allowance_pct, episode.shortfall_percentage_points,
                           episode.candidate_timestamp, episode.structural_location,
                           CASE WHEN %(cutoff)s::timestamptz IS NULL OR episode.ended_at <= %(cutoff)s
                                THEN episode.ended_at END AS ended_at,
                           episode.canonical_snapshot_reliable,
                           (source.symbol = episode.symbol AND source.route = episode.route_owner
                             AND source.observed_at = episode.candidate_timestamp) AS formation_source_matches
                    FROM current_production_near_miss_episodes AS episode
                    LEFT JOIN observations AS source ON source.event_id = episode.source_trigger_event_id
                    WHERE episode.symbol = %(symbol)s
                      AND (%(cutoff)s::timestamptz IS NULL OR episode.started_at <= %(cutoff)s)
                    ORDER BY episode.started_at DESC, episode.id DESC
                    """,
                    params,
                )
                near_misses = [
                    {
                        "episode_key": row["episode_key"],
                        "source_event_id": row["source_trigger_event_id"],
                        "started_at": iso(row["started_at"]),
                        "route": row["route_owner"],
                        "candidate_midpoint": decimal_text(row["candidate_midpoint"]),
                        "candidate_lower": decimal_text(row["candidate_lower"]),
                        "candidate_upper": decimal_text(row["candidate_upper"]),
                        "deviation_pct": decimal_text(row["minimum_required_allowance_pct"]),
                        "shortfall_pp": decimal_text(row["shortfall_percentage_points"]),
                        "observed_at": iso(row["candidate_timestamp"]),
                        "candidate_identity": row["candidate_identity"],
                        "structural_location": row["structural_location"],
                        "ended_at": iso(row["ended_at"]),
                        "canonical_snapshot_reliable": row["canonical_snapshot_reliable"],
                        "formation_source_matches": bool(row["formation_source_matches"]),
                    }
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT id, development_key, development_type, maturity,
                           migration_structure, route_hypothesis,
                           migration_sequence, pivot_event_key,
                           supporting_event_keys, event_time, first_known_time,
                           confirmation_time, detector_version, live_eligible
                    FROM structural_developments
                    WHERE symbol = %(symbol)s
                      AND (%(cutoff)s::timestamptz IS NULL OR
                           (event_time <= %(cutoff)s AND first_known_time <= %(cutoff)s))
                    ORDER BY first_known_time ASC, id ASC
                    """,
                    params,
                )
                developments = [
                    {
                        "id": int(row["id"]),
                        "development_key": row["development_key"],
                        "type": row["development_type"],
                        "maturity": row["maturity"],
                        "migration_structure": row["migration_structure"],
                        "route_hypothesis": row["route_hypothesis"],
                        "migration_sequence": int(row["migration_sequence"]),
                        "pivot_event_key": row["pivot_event_key"],
                        "supporting_event_keys": list(row["supporting_event_keys"]),
                        "event_time": iso(row["event_time"]),
                        "first_known_time": iso(row["first_known_time"]),
                        "confirmation_time": iso(row["confirmation_time"]),
                        "detector_version": row["detector_version"],
                        "live_eligible": bool(row["live_eligible"]),
                    }
                    for row in cursor.fetchall()
                ]
                return {
                    "migrations": migrations,
                    "states": states,
                    "near_misses": near_misses,
                    "structural_developments": developments,
                }
        finally:
            if owns_connection:
                connection.close()

    def schema_43_observations(self) -> tuple[Observation, ...]:
        """Return the complete canonical sample for read-only diagnostics."""
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True)
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT
                        id, event_id, schema_version, symbol, route, observation_type,
                        observation_price, observation_price_tick,
                        ipda_20w_high, ipda_20w_low, observed_at, received_at
                    FROM observations
                    WHERE schema_version = '4.3'
                    ORDER BY symbol ASC, route ASC,
                             observed_at ASC, received_at ASC, id ASC
                    """
                )
                return tuple(observation_from_row(row) for row in cursor.fetchall())
        finally:
            connection.close()

    def opportunity_intelligence_inputs(
        self,
        *,
        symbols: Sequence[str] | None = None,
        connection=None,
    ) -> dict[str, Any]:
        """Capture canonical opportunity inputs in one read-only snapshot.

        Opportunity Intelligence is deliberately a projection.  It does not own or
        mutate tracker state, and every historical reconstruction uses the original
        effective and received timestamps from this repeatable-read snapshot.
        """
        normalized_symbols = sorted(
            {normalize_symbol(symbol) for symbol in (symbols or ())}
        )
        owns_connection = connection is None
        if owns_connection:
            connection = connect_evidence(self.database_url)
        try:
            if owns_connection:
                connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT transaction_timestamp() AS as_of")
                as_of = cursor.fetchone()["as_of"]
                cursor.execute(
                    """
                    SELECT id, name, member_symbols, created_at, updated_at
                    FROM saved_symbol_groups
                    ORDER BY lower(name) ASC, id ASC
                    """
                )
                groups = [saved_group_payload(row) for row in cursor.fetchall()]
                selected = normalized_symbols or sorted(
                    {
                        str(symbol)
                        for group in groups
                        for symbol in group["members"]
                    }
                )
                if not selected:
                    cursor.execute(
                        """
                        SELECT DISTINCT symbol
                        FROM observations
                        WHERE schema_version = '4.3'
                        ORDER BY symbol ASC
                        """
                    )
                    selected = [str(row["symbol"]) for row in cursor.fetchall()]
                if not selected:
                    return {
                        "as_of": as_of,
                        "groups": groups,
                        "observations": (),
                        "mrz_events": (),
                        "near_miss_episodes": (),
                        "current_pressure_events": (),
                    }
                cursor.execute(
                    """
                    SELECT
                        id, event_id, schema_version, symbol, route,
                        observation_type, observation_price,
                        observation_price_tick, ipda_20w_high, ipda_20w_low,
                        observed_at, received_at
                    FROM observations
                    WHERE schema_version = '4.3'
                      AND symbol = ANY(%s)
                    ORDER BY symbol ASC, observed_at ASC, received_at ASC, id ASC
                    """,
                    (selected,),
                )
                observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )
                cursor.execute(
                    """
                    SELECT
                        event.event_key, event.sequence, event.event_type,
                        event.symbol, event.route_owner,
                        event.previous_route_owner, event.occurred_at,
                        event.trigger_event_id, trigger.received_at AS trigger_received_at,
                        event.old_core_mrz_lower, event.old_core_mrz_upper,
                        event.new_core_mrz_lower, event.new_core_mrz_upper,
                        event.new_core_mrz_midpoint, event.structural_location,
                        event.confirming_observation_count,
                        event.new_supporting_observation_count,
                        event.activation_source,
                        trigger.observation_price_tick AS instrument_tick,
                        event.details
                    FROM mrz_events AS event
                    INNER JOIN observations AS trigger
                        ON trigger.event_id = event.trigger_event_id
                    WHERE event.symbol = ANY(%s)
                    ORDER BY event.symbol ASC, event.sequence ASC,
                             event.occurred_at ASC, event.event_key ASC
                    """,
                    (selected,),
                )
                mrz_events = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT
                        id, episode_key, symbol, route_owner, started_at,
                        ended_at, ended_reason, canonical_candidate_identity,
                        canonical_candidate_event_id, canonical_candidate_lower,
                        canonical_candidate_upper, canonical_candidate_midpoint,
                        canonical_structural_location,
                        canonical_minimum_required_allowance_pct,
                        canonical_shortfall_percentage_points,
                        canonical_supporting_observation_count,
                        canonical_supporting_observation_ids,
                        canonical_candidate_timestamp,
                        canonical_snapshot_reliable, canonical_updated_at
                    FROM current_production_near_miss_episodes
                    WHERE symbol = ANY(%s)
                    ORDER BY symbol ASC, started_at ASC, id ASC
                    """,
                    (selected,),
                )
                near_miss_episodes = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT
                        event_key, symbol, lifecycle_activation_event_id,
                        trigger_event_id, route_owner, previous_state,
                        current_state, state_status, state_label, occurred_at,
                        supporting_observed_at,
                        recent_pressure_observation_count,
                        recent_higher_observation_count,
                        recent_lower_observation_count,
                        supporting_observations
                    FROM current_pressure_events
                    WHERE symbol = ANY(%s)
                    ORDER BY symbol ASC, occurred_at ASC, id ASC
                    """,
                    (selected,),
                )
                current_pressure_events = tuple(cursor.fetchall())
                return {
                    "as_of": as_of,
                    "groups": groups,
                    "observations": observations,
                    "mrz_events": mrz_events,
                    "near_miss_episodes": near_miss_episodes,
                    "current_pressure_events": current_pressure_events,
                }
        finally:
            if owns_connection:
                connection.close()

    def activation_feasibility_inputs(
        self,
    ) -> tuple[
        tuple[Observation, ...],
        tuple[str, ...],
        tuple[Mapping[str, Any], ...],
    ]:
        """Return one current snapshot for feasibility, history and promotion."""
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT
                        id, event_id, schema_version, symbol, route, observation_type,
                        observation_price, observation_price_tick,
                        ipda_20w_high, ipda_20w_low, observed_at, received_at
                    FROM observations
                    WHERE schema_version = '4.3'
                    ORDER BY symbol ASC, route ASC,
                             observed_at ASC, received_at ASC, id ASC
                    """
                )
                observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )
                cursor.execute("SELECT symbol FROM active_mrz ORDER BY symbol")
                active_symbols = tuple(str(row["symbol"]) for row in cursor.fetchall())
                cursor.execute(
                    """
                    SELECT
                        id, episode_key, symbol, route_owner, started_at,
                        ended_at, ended_reason, canonical_candidate_identity,
                        canonical_candidate_event_id, canonical_candidate_lower,
                        canonical_candidate_upper, canonical_candidate_midpoint,
                        canonical_structural_location,
                        canonical_minimum_required_allowance_pct,
                        canonical_shortfall_percentage_points,
                        canonical_supporting_observation_count,
                        canonical_supporting_observation_ids,
                        canonical_candidate_timestamp,
                        canonical_snapshot_reliable, canonical_updated_at
                    FROM current_production_near_miss_episodes
                    ORDER BY symbol ASC, route_owner ASC, started_at ASC, id ASC
                    """
                )
                episodes = tuple(cursor.fetchall())
                return observations, active_symbols, episodes
        finally:
            connection.close()

    def mrz_robustness_inputs(
        self,
    ) -> tuple[
        tuple[ActiveMRZ, ...],
        tuple[Observation, ...],
        dict[str, dict[str, Any]],
    ]:
        """Return one consistent read-only snapshot for post-activation diagnostics."""
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(
                readonly=True,
                isolation_level="REPEATABLE READ",
            )
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT * FROM active_mrz ORDER BY symbol ASC")
                active_mrzs = tuple(
                    active
                    for active in (
                        active_from_row(row) for row in cursor.fetchall()
                    )
                    if active is not None
                )
                if not active_mrzs:
                    return (), (), {}
                cursor.execute(
                    """
                    SELECT
                        e.symbol, e.occurred_at, e.trigger_event_id, e.route_owner,
                        e.old_core_mrz_lower, e.old_core_mrz_upper,
                        e.new_core_mrz_lower, e.new_core_mrz_upper,
                        e.new_core_mrz_midpoint,
                        previous_authority.occurred_at AS previous_activated_at
                    FROM mrz_events e
                    INNER JOIN active_mrz a
                        ON a.symbol = e.symbol
                       AND a.activation_event_id = e.trigger_event_id
                       AND a.activated_at = e.occurred_at
                       AND a.route_owner = e.route_owner
                       AND a.core_mrz_lower = e.new_core_mrz_lower
                       AND a.core_mrz_upper = e.new_core_mrz_upper
                       AND a.core_mrz_midpoint = e.new_core_mrz_midpoint
                    LEFT JOIN LATERAL (
                        SELECT source_event.occurred_at
                        FROM mrz_events source_event
                        WHERE source_event.symbol = e.symbol
                          AND source_event.sequence < e.sequence
                          AND source_event.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
                          AND source_event.route_owner = e.previous_route_owner
                          AND source_event.new_core_mrz_lower = e.old_core_mrz_lower
                          AND source_event.new_core_mrz_upper = e.old_core_mrz_upper
                          AND source_event.occurred_at <= e.occurred_at
                        ORDER BY source_event.sequence DESC
                        LIMIT 1
                    ) previous_authority ON TRUE
                    WHERE e.event_type = 'MRZ_MIGRATED'
                      AND e.symbol = ANY(%s)
                    ORDER BY e.symbol ASC, e.sequence DESC
                    """,
                    ([active.symbol for active in active_mrzs],),
                )
                migration_by_symbol = {
                    str(row["symbol"]): migration_provenance_payload(row)
                    for row in cursor.fetchall()
                }
                cursor.execute(
                    """
                    SELECT
                        id, event_id, schema_version, symbol, route, observation_type,
                        observation_price, observation_price_tick,
                        ipda_20w_high, ipda_20w_low, observed_at, received_at
                    FROM observations
                    WHERE schema_version = '4.3'
                      AND symbol = ANY(%s)
                    ORDER BY symbol ASC, observed_at ASC, received_at ASC, id ASC
                    """,
                    ([active.symbol for active in active_mrzs],),
                )
                observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )
                migration_provenance = {
                    active.symbol: migration_by_symbol.get(
                        active.symbol,
                        migration_provenance_payload(None),
                    )
                    for active in active_mrzs
                }
                return active_mrzs, observations, migration_provenance
        finally:
            connection.close()

    def location_migration_tendency(self) -> dict[str, dict[str, Any]]:
        """Return aggregates and their canonical migration evidence records."""
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True)
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    WITH authoritative_migrations AS (
                        SELECT DISTINCT ON (current_event.event_key)
                            current_event.event_key,
                            current_event.trigger_event_id,
                            current_event.symbol,
                            current_event.occurred_at,
                            current_event.sequence,
                            current_event.route_owner AS destination_route_owner,
                            current_event.old_core_mrz_lower,
                            current_event.old_core_mrz_upper,
                            current_event.new_core_mrz_lower,
                            current_event.new_core_mrz_upper,
                            current_event.new_core_mrz_midpoint,
                            current_event.structural_location
                                AS destination_structural_location,
                            current_event.activation_source
                                AS destination_activation_source,
                            current_event.confirming_observation_count,
                            previous_authority.event_key AS source_event_key,
                            previous_authority.occurred_at AS source_activated_at,
                            previous_authority.route_owner AS source_route_owner,
                            previous_authority.activation_source
                                AS source_activation_source,
                            previous_authority.structural_location
                                AS starting_structural_location,
                            CASE
                                WHEN current_event.new_core_mrz_midpoint >
                                     (
                                         current_event.old_core_mrz_lower
                                         + current_event.old_core_mrz_upper
                                     ) / 2
                                    THEN 'HIGHER'
                                WHEN current_event.new_core_mrz_midpoint <
                                     (
                                         current_event.old_core_mrz_lower
                                         + current_event.old_core_mrz_upper
                                     ) / 2
                                    THEN 'LOWER'
                                ELSE 'EQUAL'
                            END AS direction
                        FROM mrz_events current_event
                        INNER JOIN LATERAL (
                            SELECT
                                source_event.event_key,
                                source_event.occurred_at,
                                source_event.route_owner,
                                source_event.activation_source,
                                source_event.structural_location
                            FROM mrz_events source_event
                            WHERE source_event.symbol = current_event.symbol
                              AND source_event.sequence < current_event.sequence
                              AND source_event.event_type IN (
                                  'MRZ_ACTIVATED', 'MRZ_MIGRATED'
                              )
                              AND source_event.route_owner =
                                  current_event.previous_route_owner
                              AND source_event.new_core_mrz_lower =
                                  current_event.old_core_mrz_lower
                              AND source_event.new_core_mrz_upper =
                                  current_event.old_core_mrz_upper
                              AND source_event.occurred_at <= current_event.occurred_at
                            ORDER BY
                                source_event.occurred_at DESC,
                                source_event.sequence DESC
                            LIMIT 1
                        ) previous_authority ON TRUE
                        WHERE current_event.event_type = 'MRZ_MIGRATED'
                        ORDER BY
                            current_event.event_key,
                            current_event.occurred_at ASC,
                            current_event.sequence ASC
                    )
                    SELECT
                        *
                    FROM authoritative_migrations
                    ORDER BY occurred_at DESC, sequence DESC, event_key ASC
                    """
                )
                return location_migration_tendency_payload(cursor.fetchall())
        finally:
            connection.close()

    def group_evidence_inputs(
        self,
        window: str,
        *,
        group_id: int | None = None,
        connection=None,
    ) -> dict[str, Any] | None:
        """Capture every Stage A input inside one read-only snapshot."""
        duration = LOCATION_HISTORY_WINDOWS.get(window)
        if duration is None:
            raise ValueError(f"Unsupported group-evidence window: {window}")
        owns_connection = connection is None
        if owns_connection:
            connection = connect_evidence(self.database_url)
        try:
            if owns_connection:
                connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT transaction_timestamp() AS as_of")
                as_of = cursor.fetchone()["as_of"]
                comparison_at = as_of - duration
                parameters: tuple[Any, ...] = ()
                where_clause = ""
                if group_id is not None:
                    where_clause = "WHERE id = %s"
                    parameters = (group_id,)
                cursor.execute(
                    f"""
                    SELECT id, name, member_symbols, created_at, updated_at
                    FROM saved_symbol_groups
                    {where_clause}
                    ORDER BY lower(name) ASC, id ASC
                    """,
                    parameters,
                )
                groups = [saved_group_payload(row) for row in cursor.fetchall()]
                if group_id is not None and not groups:
                    return None
                symbols = sorted({
                    str(symbol)
                    for group in groups
                    for symbol in group["members"]
                })
                if not symbols:
                    return {
                        "window": window,
                        "as_of": as_of,
                        "comparison_at": comparison_at,
                        "groups": groups,
                        "endpoint_rows": (),
                        "active_mrzs": (),
                        "observations": (),
                        "migration_events": (),
                        "mrz_activity_events": (),
                        "pressure_events": (),
                        "latest_pressure_events": (),
                        "location_observations": (),
                        "near_miss_episodes": (),
                        "primary_hypotheses": (),
                        "structural_transitions": (),
                        "structural_history_events": (),
                    }

                cursor.execute(
                    """
                    WITH members(symbol) AS (
                        SELECT unnest(%s::text[])
                    )
                    SELECT
                        members.symbol,
                        current_observation.id AS current_observation_id,
                        current_observation.event_id AS current_event_id,
                        current_observation.observation_price
                            AS current_observation_price,
                        current_observation.ipda_20w_high AS current_ipda_20w_high,
                        current_observation.ipda_20w_low AS current_ipda_20w_low,
                        current_observation.observed_at AS current_observed_at,
                        comparison_observation.id AS comparison_observation_id,
                        comparison_observation.event_id AS comparison_event_id,
                        comparison_observation.observation_price
                            AS comparison_observation_price,
                        comparison_observation.ipda_20w_high
                            AS comparison_ipda_20w_high,
                        comparison_observation.ipda_20w_low
                            AS comparison_ipda_20w_low,
                        comparison_observation.observed_at
                            AS comparison_observed_at
                    FROM members
                    LEFT JOIN LATERAL (
                        SELECT id, event_id, observation_price, ipda_20w_high,
                               ipda_20w_low, observed_at
                        FROM observations
                        WHERE schema_version = '4.3'
                          AND symbol = members.symbol
                          AND observed_at <= %s
                        ORDER BY observed_at DESC, received_at DESC, id DESC
                        LIMIT 1
                    ) current_observation ON TRUE
                    LEFT JOIN LATERAL (
                        SELECT id, event_id, observation_price, ipda_20w_high,
                               ipda_20w_low, observed_at
                        FROM observations
                        WHERE schema_version = '4.3'
                          AND symbol = members.symbol
                          AND observed_at <= %s
                        ORDER BY observed_at DESC, received_at DESC, id DESC
                        LIMIT 1
                    ) comparison_observation ON TRUE
                    ORDER BY members.symbol ASC
                    """,
                    (symbols, as_of, comparison_at),
                )
                endpoint_rows = tuple(cursor.fetchall())

                cursor.execute(
                    """
                    SELECT
                        id, event_id, schema_version, symbol, route,
                        observation_type, observation_price,
                        observation_price_tick, ipda_20w_high, ipda_20w_low,
                        observed_at, received_at
                    FROM observations
                    WHERE schema_version = '4.3'
                      AND symbol = ANY(%s)
                      AND observed_at > %s
                      AND observed_at <= %s
                    ORDER BY observed_at ASC, received_at ASC, id ASC
                    """,
                    (symbols, comparison_at, as_of),
                )
                location_observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )

                cursor.execute(
                    """
                    SELECT *
                    FROM active_mrz
                    WHERE symbol = ANY(%s)
                      AND activated_at <= %s
                    ORDER BY symbol ASC
                    """,
                    (symbols, as_of),
                )
                active_mrzs = tuple(
                    active
                    for active in (
                        active_from_row(row) for row in cursor.fetchall()
                    )
                    if active is not None
                )

                cursor.execute(
                    """
                    SELECT
                        observation.id,
                        observation.event_id,
                        observation.schema_version,
                        observation.symbol,
                        observation.route,
                        observation.observation_type,
                        observation.observation_price,
                        observation.observation_price_tick,
                        observation.ipda_20w_high,
                        observation.ipda_20w_low,
                        observation.observed_at,
                        observation.received_at
                    FROM observations AS observation
                    INNER JOIN active_mrz AS authority
                        ON authority.symbol = observation.symbol
                       AND authority.activated_at <= %s
                    WHERE observation.schema_version = '4.3'
                      AND observation.symbol = ANY(%s)
                      AND observation.observed_at >= authority.activated_at
                      AND observation.observed_at <= %s
                    ORDER BY observation.symbol ASC,
                             observation.observed_at ASC,
                             observation.received_at ASC,
                             observation.id ASC
                    """,
                    (as_of, symbols, as_of),
                )
                observations = tuple(
                    observation_from_row(row) for row in cursor.fetchall()
                )

                cursor.execute(
                    """
                    SELECT
                        migration.event_key, migration.sequence,
                        migration.symbol, migration.occurred_at,
                        migration.trigger_event_id,
                        migration.previous_route_owner,
                        migration.route_owner,
                        migration.old_core_mrz_lower,
                        migration.old_core_mrz_upper,
                        migration.new_core_mrz_lower,
                        migration.new_core_mrz_upper,
                        migration.new_core_mrz_midpoint,
                        migration.structural_location,
                        trigger.observation_price_tick AS instrument_tick
                    FROM mrz_events AS migration
                    LEFT JOIN observations AS trigger
                      ON trigger.event_id = migration.trigger_event_id
                    WHERE migration.event_type = 'MRZ_MIGRATED'
                      AND migration.symbol = ANY(%s)
                      AND migration.occurred_at > %s
                      AND migration.occurred_at <= %s
                    ORDER BY migration.occurred_at DESC,
                             migration.sequence DESC,
                             migration.event_key ASC
                    """,
                    (symbols, comparison_at, as_of),
                )
                migration_events = tuple(cursor.fetchall())

                cursor.execute(
                    """
                    SELECT
                        event_key, sequence, event_type, symbol, occurred_at, created_at,
                        trigger_event_id, previous_route_owner, route_owner,
                        old_core_mrz_lower, old_core_mrz_upper,
                        new_core_mrz_lower, new_core_mrz_upper,
                        new_core_mrz_midpoint, structural_location
                    FROM mrz_events
                    WHERE symbol = ANY(%s)
                      AND occurred_at > %s
                      AND occurred_at <= %s
                    ORDER BY occurred_at DESC, sequence DESC, event_key ASC
                    """,
                    (symbols, comparison_at, as_of),
                )
                mrz_activity_events = tuple(cursor.fetchall())

                cursor.execute(
                    """
                    SELECT
                        id, source_event_key, symbol, occurred_at,
                        lifecycle_activation_event_id,
                        previous_pressure_state, current_pressure_state,
                        route_owner, post_activation_observation_count,
                        above_envelope_count, below_envelope_count
                    FROM web_push_notifications
                    WHERE event_type = 'POST_ACTIVATION_PRESSURE_CHANGED'
                      AND current_pressure_state IN ('UP', 'DOWN')
                      AND symbol = ANY(%s)
                      AND occurred_at > %s
                      AND occurred_at <= %s
                    ORDER BY occurred_at DESC, id DESC
                    """,
                    (symbols, comparison_at, as_of),
                )
                pressure_events = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT DISTINCT ON (symbol)
                        id, source_event_key, symbol, occurred_at,
                        lifecycle_activation_event_id,
                        previous_pressure_state, current_pressure_state,
                        route_owner, post_activation_observation_count,
                        above_envelope_count, below_envelope_count
                    FROM web_push_notifications
                    WHERE deliverable = TRUE
                      AND event_type = 'POST_ACTIVATION_PRESSURE_CHANGED'
                      AND current_pressure_state IN ('UP', 'DOWN')
                      AND symbol = ANY(%s)
                      AND occurred_at <= %s
                    ORDER BY symbol ASC, occurred_at DESC, id DESC
                    """,
                    (symbols, as_of),
                )
                latest_pressure_events = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT
                        id, episode_key, symbol, route_owner, started_at,
                        ended_at, ended_reason, canonical_candidate_identity,
                        canonical_candidate_event_id,
                        canonical_candidate_lower,
                        canonical_candidate_upper,
                        canonical_minimum_required_allowance_pct,
                        canonical_structural_location,
                        canonical_shortfall_percentage_points,
                        canonical_supporting_observation_count,
                        canonical_candidate_timestamp,
                        canonical_snapshot_reliable,
                        canonical_updated_at
                    FROM current_production_near_miss_episodes
                    WHERE symbol = ANY(%s)
                      AND started_at <= %s
                      AND (ended_at IS NULL OR ended_at > %s)
                    ORDER BY started_at DESC, id DESC
                    """,
                    (symbols, as_of, comparison_at),
                )
                near_miss_episodes = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT symbol, hypothesis, derived_hypothesis,
                           operator_override_hypothesis, version, established_at,
                           updated_at, updated_by, source
                    FROM symbol_primary_hypotheses
                    WHERE symbol = ANY(%s)
                      AND established_at <= %s
                    ORDER BY symbol ASC
                    """,
                    (symbols, as_of),
                )
                primary_hypotheses = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT *
                    FROM structural_transitions
                    WHERE symbol = ANY(%s)
                      AND activation_event_time > %s
                      AND activation_event_time <= %s
                      AND known_at <= %s
                    ORDER BY activation_event_time DESC, known_at DESC, id DESC
                    """,
                    (symbols, comparison_at, as_of, as_of),
                )
                structural_transitions = tuple(cursor.fetchall())
                cursor.execute(
                    """
                    SELECT
                        event.event_key, event.sequence, event.event_type,
                        event.symbol, event.route_owner, event.occurred_at,
                        event.created_at AS first_known_at,
                        event.trigger_event_id,
                        event.new_core_mrz_lower, event.new_core_mrz_upper,
                        event.new_core_mrz_midpoint,
                        trigger.observation_price_tick AS instrument_tick
                    FROM mrz_events AS event
                    LEFT JOIN observations AS trigger
                      ON trigger.event_id = event.trigger_event_id
                    WHERE event.symbol = ANY(%s)
                      AND event.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
                      AND event.occurred_at <= %s
                      AND event.created_at <= %s
                    ORDER BY event.symbol ASC, event.occurred_at ASC,
                             event.created_at ASC, event.sequence ASC
                    """,
                    (symbols, as_of, as_of),
                )
                structural_history_events = tuple(cursor.fetchall())
                return {
                    "window": window,
                    "as_of": as_of,
                    "comparison_at": comparison_at,
                    "groups": groups,
                    "endpoint_rows": endpoint_rows,
                    "active_mrzs": active_mrzs,
                    "observations": observations,
                    "migration_events": migration_events,
                    "mrz_activity_events": mrz_activity_events,
                    "pressure_events": pressure_events,
                    "latest_pressure_events": latest_pressure_events,
                    "location_observations": location_observations,
                    "near_miss_episodes": near_miss_episodes,
                    "primary_hypotheses": primary_hypotheses,
                    "structural_transitions": structural_transitions,
                    "structural_history_events": structural_history_events,
                }
        finally:
            if owns_connection:
                connection.close()

    def structural_intelligence(
        self,
        symbol: str,
        *,
        as_known_at: datetime | None = None,
        connection=None,
    ) -> dict[str, Any]:
        """Return the authoritative structural result at a knowledge cutoff."""
        normalized = normalize_symbol(symbol)
        cutoff = as_known_at or datetime.now(timezone.utc)
        owns_connection = connection is None
        if owns_connection:
            connection = connect_evidence(self.database_url)
        try:
            if owns_connection:
                connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT
                        event.event_key, event.sequence, event.event_type,
                        event.symbol, event.route_owner, event.occurred_at,
                        event.created_at AS first_known_at,
                        event.trigger_event_id,
                        event.new_core_mrz_lower, event.new_core_mrz_upper,
                        event.new_core_mrz_midpoint,
                        trigger.observation_price_tick AS instrument_tick
                    FROM mrz_events AS event
                    LEFT JOIN observations AS trigger
                      ON trigger.event_id = event.trigger_event_id
                    WHERE event.symbol = %s
                      AND event.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
                      AND event.occurred_at <= %s
                      AND event.created_at <= %s
                    ORDER BY event.occurred_at ASC, event.created_at ASC,
                             event.sequence ASC
                    """,
                    (normalized, cutoff, cutoff),
                )
                result = classify_structural_history(
                    tuple(cursor.fetchall()),
                    as_known_at=cutoff,
                )
                if not result["symbol"]:
                    result["symbol"] = normalized
                return result
        finally:
            if owns_connection:
                connection.close()

    def saved_groups(self, *, connection=None) -> list[dict[str, Any]]:
        owns_connection = connection is None
        if owns_connection:
            connection = connect_evidence(self.database_url)
        try:
            if owns_connection:
                connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT id, name, member_symbols, created_at, updated_at
                    FROM saved_symbol_groups
                    ORDER BY lower(name) ASC, id ASC
                    """
                )
                return [saved_group_payload(row) for row in cursor.fetchall()]
        finally:
            if owns_connection:
                connection.close()

    def get_instrument_taxonomy(self, symbol: str) -> dict[str, Any] | None:
        normalized = normalize_symbol(symbol)
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True)
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT symbol, asset_class, sector, industry,
                           created_at, updated_at
                    FROM instruments
                    WHERE symbol = %s
                    """,
                    (normalized,),
                )
                row = cursor.fetchone()
                return instrument_taxonomy_payload(row) if row else None
        finally:
            connection.close()

    def list_instrument_taxonomy(self) -> list[dict[str, Any]]:
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True)
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT symbol, asset_class, sector, industry,
                           created_at, updated_at
                    FROM instruments
                    ORDER BY symbol ASC
                    """
                )
                return [instrument_taxonomy_payload(row) for row in cursor.fetchall()]
        finally:
            connection.close()

    def update_instrument_taxonomy(
        self,
        symbol: str,
        *,
        asset_class: str | None,
        sector: str | None,
        industry: str | None,
    ) -> dict[str, Any] | None:
        taxonomy = validate_instrument_taxonomy(
            symbol=symbol,
            asset_class=asset_class,
            sector=sector,
            industry=industry,
        )
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    UPDATE instruments
                    SET asset_class = %s,
                        sector = %s,
                        industry = %s,
                        updated_at = clock_timestamp()
                    WHERE symbol = %s
                    RETURNING symbol, asset_class, sector, industry,
                              created_at, updated_at
                    """,
                    (
                        taxonomy.asset_class,
                        taxonomy.sector,
                        taxonomy.industry,
                        taxonomy.symbol,
                    ),
                )
                row = cursor.fetchone()
                return instrument_taxonomy_payload(row) if row else None

    def count_incomplete_taxonomy_records(self) -> int:
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True)
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM instruments
                    WHERE asset_class IS NULL
                       OR (
                            asset_class = 'EQUITY'
                            AND (sector IS NULL OR industry IS NULL)
                       )
                    """
                )
                return int(cursor.fetchone()[0])
        finally:
            connection.close()

    def create_saved_group(
        self,
        name: str,
        members: Sequence[str],
    ) -> dict[str, Any]:
        canonical_members = normalize_saved_group_members(members)
        try:
            with transaction(self.database_url) as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        INSERT INTO saved_symbol_groups (name, member_symbols)
                        VALUES (%s, %s)
                        RETURNING id, name, member_symbols, created_at, updated_at
                        """,
                        (name, canonical_members),
                    )
                    return saved_group_payload(cursor.fetchone())
        except errors.UniqueViolation as exc:
            raise SavedGroupNameConflict("group name already exists") from exc

    def update_saved_group(
        self,
        group_id: int,
        name: str,
        members: Sequence[str],
        *,
        expected_updated_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        canonical_members = normalize_saved_group_members(members)
        try:
            with transaction(self.database_url) as connection:
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(
                        """
                        UPDATE saved_symbol_groups
                        SET name = %s,
                            member_symbols = %s,
                            updated_at = clock_timestamp()
                        WHERE id = %s AND (%s::timestamptz IS NULL OR updated_at = %s::timestamptz)
                        RETURNING id, name, member_symbols, created_at, updated_at
                        """,
                        (name, canonical_members, group_id, expected_updated_at, expected_updated_at),
                    )
                    row = cursor.fetchone()
                    if row is None and expected_updated_at is not None:
                        cursor.execute("SELECT 1 FROM saved_symbol_groups WHERE id = %s", (group_id,))
                        if cursor.fetchone():
                            raise SavedGroupRevisionConflict("This group changed while it was open. Reopen the editor to refresh it.")
                    return saved_group_payload(row) if row else None
        except errors.UniqueViolation as exc:
            raise SavedGroupNameConflict("group name already exists") from exc

    def delete_saved_group(self, group_id: int) -> dict[str, Any] | None:
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    DELETE FROM saved_symbol_groups
                    WHERE id = %s
                    RETURNING id, name, member_symbols, created_at, updated_at
                    """,
                    (group_id,),
                )
                row = cursor.fetchone()
                return saved_group_payload(row) if row else None

    def saved_group_report(self, group_id: int) -> dict[str, Any] | None:
        """Return a current cohort snapshot without creating group-owned analytics."""
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT id, name, member_symbols, created_at, updated_at
                    FROM saved_symbol_groups
                    WHERE id = %s
                    """,
                    (group_id,),
                )
                group_row = cursor.fetchone()
                if group_row is None:
                    return None
                group = saved_group_payload(group_row)
                cursor.execute(
                    """
                    WITH members(symbol, member_order) AS (
                        SELECT selected.symbol, selected.member_order
                        FROM unnest(%s::text[]) WITH ORDINALITY
                            AS selected(symbol, member_order)
                    )
                    SELECT
                        members.symbol,
                        members.member_order,
                        latest.observation_price,
                        latest.ipda_20w_high,
                        latest.ipda_20w_low,
                        latest.observed_at,
                        (active.symbol IS NOT NULL) AS has_active_mrz,
                        active.route_owner,
                        migration.old_core_mrz_lower,
                        migration.old_core_mrz_upper,
                        migration.new_core_mrz_midpoint
                    FROM members
                    LEFT JOIN LATERAL (
                        SELECT
                            observation_price,
                            ipda_20w_high,
                            ipda_20w_low,
                            observed_at
                        FROM observations
                        WHERE symbol = members.symbol
                        ORDER BY observed_at DESC, received_at DESC, id DESC
                        LIMIT 1
                    ) latest ON TRUE
                    LEFT JOIN active_mrz active ON active.symbol = members.symbol
                    LEFT JOIN LATERAL (
                        SELECT
                            old_core_mrz_lower,
                            old_core_mrz_upper,
                            new_core_mrz_midpoint
                        FROM mrz_events
                        WHERE symbol = members.symbol
                          AND event_type = 'MRZ_MIGRATED'
                        ORDER BY sequence DESC
                        LIMIT 1
                    ) migration ON TRUE
                    ORDER BY members.member_order ASC
                    """,
                    (group["members"],),
                )

                locations = {key: 0 for key in GROUP_LOCATION_KEYS}
                active_count = 0
                routes = {"BTD": 0, "STR": 0, "unestablished": 0}
                breadth = {"higher": 0, "lower": 0, "no_migration": 0}
                members: list[dict[str, Any]] = []
                for row in cursor.fetchall():
                    current_location = None
                    if row["observation_price"] is not None:
                        current_location = current_price_location_value(row)
                        if current_location in locations:
                            locations[current_location] += 1
                    if row["has_active_mrz"]:
                        active_count += 1
                        route = str(row["route_owner"])
                        if route in ("BTD", "STR"):
                            routes[route] += 1
                    else:
                        routes["unestablished"] += 1
                    direction = migration_direction(row)
                    breadth[direction or "no_migration"] += 1
                    members.append(
                        {
                            "symbol": str(row["symbol"]),
                            "current_location": current_location,
                            "latest_observed_at": iso(row["observed_at"]),
                            "has_active_mrz": bool(row["has_active_mrz"]),
                            "route_owner": (
                                str(row["route_owner"])
                                if row["route_owner"] is not None
                                else None
                            ),
                        }
                    )

                return {
                    **group,
                    "current_state": {
                        "location": locations,
                        "active_mrz": {
                            "count": active_count,
                            "total": len(group["members"]),
                        },
                        "migration_breadth": breadth,
                        "route": routes,
                        "members": members,
                    },
                }
        finally:
            connection.close()

    def saved_group_migration_path(self, group_id: int) -> dict[str, Any] | None:
        """Read the current canonical authority chain using domain chronology."""
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT id, name, member_symbols, created_at, updated_at
                    FROM saved_symbol_groups
                    WHERE id = %s
                    """,
                    (group_id,),
                )
                group_row = cursor.fetchone()
                if group_row is None:
                    return None
                group = saved_group_payload(group_row)
                cursor.execute(
                    """
                    WITH members(symbol, member_order) AS (
                        SELECT selected.symbol, selected.member_order
                        FROM unnest(%s::text[]) WITH ORDINALITY
                            AS selected(symbol, member_order)
                    )
                    SELECT
                        members.symbol,
                        members.member_order,
                        events.event_key,
                        events.sequence,
                        events.event_type,
                        events.route_owner,
                        events.occurred_at,
                        events.old_core_mrz_lower,
                        events.old_core_mrz_upper,
                        events.new_core_mrz_lower,
                        events.new_core_mrz_upper,
                        events.new_core_mrz_midpoint,
                        events.structural_location
                    FROM members
                    LEFT JOIN mrz_events events
                        ON events.symbol = members.symbol
                       AND events.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
                    ORDER BY
                        members.member_order ASC,
                        events.occurred_at ASC,
                        events.sequence ASC
                    """,
                    (group["members"],),
                )
                states_by_symbol = {symbol: [] for symbol in group["members"]}
                timestamps: list[datetime] = []
                for row in cursor.fetchall():
                    if row["event_key"] is None:
                        continue
                    location = str(row["structural_location"])
                    code, label = STRUCTURAL_LOCATION_PRESENTATION.get(
                        location,
                        ("—", "Unavailable"),
                    )
                    occurred_at = row["occurred_at"]
                    timestamps.append(occurred_at)
                    states_by_symbol[str(row["symbol"])].append(
                        {
                            "event_key": str(row["event_key"]),
                            "event_type": str(row["event_type"]),
                            "occurred_at": iso(occurred_at),
                            "route_owner": str(row["route_owner"]),
                            "location": location,
                            "location_code": code,
                            "location_label": label,
                            "lower": number(row["new_core_mrz_lower"]),
                            "upper": number(row["new_core_mrz_upper"]),
                            "midpoint": number(row["new_core_mrz_midpoint"]),
                            "direction": migration_direction(row),
                        }
                    )
                return {
                    **group,
                    "timeline": {
                        "started_at": iso(min(timestamps)) if timestamps else None,
                        "ended_at": iso(max(timestamps)) if timestamps else None,
                    },
                    "paths": [
                        {"symbol": symbol, "states": states_by_symbol[symbol]}
                        for symbol in group["members"]
                    ],
                }
        finally:
            connection.close()

    def location_distribution_history(
        self,
        window: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compare canonical structural-location endpoints without persisting derived state."""
        duration = LOCATION_HISTORY_WINDOWS.get(window)
        if duration is None:
            raise ValueError(f"Unsupported location-history window: {window}")
        current_at = now or datetime.now(timezone.utc)
        comparison_at = current_at - duration
        connection = connect_evidence(self.database_url)
        try:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    WITH current_observations AS (
                        SELECT DISTINCT ON (symbol)
                            symbol, observation_price, ipda_20w_high,
                            ipda_20w_low, observed_at
                        FROM observations
                        WHERE schema_version = '4.3'
                          AND observed_at <= %s
                        ORDER BY symbol ASC, observed_at DESC,
                                 received_at DESC, id DESC
                    ),
                    comparison_observations AS (
                        SELECT DISTINCT ON (symbol)
                            symbol, observation_price, ipda_20w_high,
                            ipda_20w_low, observed_at
                        FROM observations
                        WHERE schema_version = '4.3'
                          AND observed_at <= %s
                        ORDER BY symbol ASC, observed_at DESC,
                                 received_at DESC, id DESC
                    )
                    SELECT
                        COALESCE(current.symbol, comparison.symbol) AS symbol,
                        current.observation_price AS current_observation_price,
                        current.ipda_20w_high AS current_ipda_20w_high,
                        current.ipda_20w_low AS current_ipda_20w_low,
                        current.observed_at AS current_observed_at,
                        comparison.observation_price AS comparison_observation_price,
                        comparison.ipda_20w_high AS comparison_ipda_20w_high,
                        comparison.ipda_20w_low AS comparison_ipda_20w_low,
                        comparison.observed_at AS comparison_observed_at
                    FROM current_observations current
                    FULL OUTER JOIN comparison_observations comparison
                      ON comparison.symbol = current.symbol
                    ORDER BY COALESCE(current.symbol, comparison.symbol) ASC
                    """,
                    (current_at, comparison_at),
                )
                history = location_distribution_history_payload(
                    cursor.fetchall(),
                    window=window,
                    current_at=current_at,
                    comparison_at=comparison_at,
                )
                cursor.execute(
                    """
                    SELECT event_key, symbol, old_core_mrz_lower,
                           old_core_mrz_upper, new_core_mrz_midpoint, occurred_at
                    FROM mrz_events
                    WHERE event_type = 'MRZ_MIGRATED'
                      AND occurred_at > %s
                      AND occurred_at <= %s
                    ORDER BY occurred_at DESC, id DESC
                    """,
                    (comparison_at, current_at),
                )
                history["migration_events"] = [
                    {
                        "event_key": str(row["event_key"]),
                        "symbol": str(row["symbol"]),
                        "direction": migration_direction(row),
                        "occurred_at": iso(row["occurred_at"]),
                    }
                    for row in cursor.fetchall()
                ]
                return history
        finally:
            connection.close()

    def symbols(self) -> list[dict[str, Any]]:
        connection = connect_evidence(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    WITH latest_observations AS (
                        SELECT DISTINCT ON (o.symbol)
                            o.symbol, o.observation_price,
                            o.ipda_20w_high, o.ipda_20w_low, o.observed_at
                        FROM observations o
                        ORDER BY
                            o.symbol ASC,
                            o.observed_at DESC,
                            o.received_at DESC,
                            o.id DESC
                    )
                    SELECT
                        o.symbol,
                        o.observation_price AS latest_observation_price,
                        o.ipda_20w_high AS latest_ipda_20w_high,
                        o.ipda_20w_low AS latest_ipda_20w_low,
                        o.observed_at AS latest_observed_at,
                        i.asset_class, i.sector, i.industry,
                        a.route_owner, a.core_mrz_lower, a.core_mrz_upper,
                        a.core_mrz_midpoint, a.structural_location,
                        a.confirming_observation_count, a.activation_source,
                        a.activated_at, a.activation_event_id,
                        EXISTS (
                            SELECT 1
                            FROM mrz_events e
                            WHERE e.symbol = a.symbol
                              AND e.event_type = 'MRZ_MIGRATED'
                              AND e.trigger_event_id = a.activation_event_id
                              AND e.occurred_at = a.activated_at
                              AND e.route_owner = a.route_owner
                              AND e.new_core_mrz_lower = a.core_mrz_lower
                              AND e.new_core_mrz_upper = a.core_mrz_upper
                              AND e.new_core_mrz_midpoint = a.core_mrz_midpoint
                        ) AS has_migrated,
                        migration.occurred_at AS latest_migrated_at,
                        migration.old_core_mrz_lower AS previous_core_mrz_lower,
                        migration.old_core_mrz_upper AS previous_core_mrz_upper,
                        CASE
                            WHEN migration.new_core_mrz_midpoint >
                                 (migration.old_core_mrz_lower + migration.old_core_mrz_upper) / 2
                                THEN 'UP'
                            WHEN migration.new_core_mrz_midpoint <
                                 (migration.old_core_mrz_lower + migration.old_core_mrz_upper) / 2
                                THEN 'DOWN'
                            ELSE NULL
                        END AS latest_migration_direction,
                        w.id, w.event_id, w.schema_version,
                        w.route, w.observation_type,
                        w.observation_price, w.observation_price_tick,
                        w.ipda_20w_high, w.ipda_20w_low,
                        w.observed_at, w.received_at
                    FROM latest_observations o
                    LEFT JOIN instruments i ON i.symbol = o.symbol
                    LEFT JOIN active_mrz a ON a.symbol = o.symbol
                    LEFT JOIN LATERAL (
                        SELECT e.occurred_at, e.old_core_mrz_lower,
                               e.old_core_mrz_upper, e.new_core_mrz_midpoint
                        FROM mrz_events e
                        WHERE e.symbol = a.symbol
                          AND e.event_type = 'MRZ_MIGRATED'
                          AND e.trigger_event_id = a.activation_event_id
                          AND e.occurred_at = a.activated_at
                        ORDER BY e.sequence DESC
                        LIMIT 1
                    ) migration ON TRUE
                    LEFT JOIN LATERAL (
                        (
                            SELECT
                                id, event_id, schema_version, route, observation_type,
                                observation_price, observation_price_tick,
                                ipda_20w_high, ipda_20w_low, observed_at, received_at
                            FROM observations
                            WHERE symbol = o.symbol AND route = 'BTD'
                            ORDER BY observed_at DESC, received_at DESC, id DESC
                            LIMIT %s
                        )
                        UNION ALL
                        (
                            SELECT
                                id, event_id, schema_version, route, observation_type,
                                observation_price, observation_price_tick,
                                ipda_20w_high, ipda_20w_low, observed_at, received_at
                            FROM observations
                            WHERE symbol = o.symbol AND route = 'STR'
                            ORDER BY observed_at DESC, received_at DESC, id DESC
                            LIMIT %s
                        )
                    ) w ON TRUE
                    ORDER BY o.symbol ASC, w.observed_at ASC, w.received_at ASC, w.id ASC
                    """,
                    (ROUTE_OBSERVATION_WINDOW, ROUTE_OBSERVATION_WINDOW),
                )
                rows_by_symbol: dict[str, list[Mapping[str, Any]]] = {}
                for row in cursor.fetchall():
                    rows_by_symbol.setdefault(str(row["symbol"]), []).append(row)

                payloads = []
                for symbol, rows in rows_by_symbol.items():
                    anchor = rows[0]
                    route_windows = {
                        route: tuple(
                            observation_from_row(row)
                            for row in rows
                            if row["route"] == route.value
                        )
                        for route in Route
                    }
                    latest = {
                        "observation_price": anchor["latest_observation_price"],
                        "ipda_20w_high": anchor["latest_ipda_20w_high"],
                        "ipda_20w_low": anchor["latest_ipda_20w_low"],
                    }
                    payloads.append(
                        {
                            "symbol": symbol,
                            **instrument_taxonomy_from_row(anchor, symbol).payload(),
                            "mrz_status": (
                                "active" if anchor["route_owner"] else "unestablished"
                            ),
                            "route_owner": anchor["route_owner"],
                            "core_mrz_lower": number(anchor["core_mrz_lower"]),
                            "core_mrz_upper": number(anchor["core_mrz_upper"]),
                            "core_mrz_midpoint": number(anchor["core_mrz_midpoint"]),
                            "structural_location": anchor["structural_location"],
                            "activation_source": anchor["activation_source"],
                            "activated_at": iso(anchor["activated_at"]),
                            "activation_event_id": anchor["activation_event_id"],
                            "has_migrated": bool(anchor["has_migrated"]),
                            "migration": {
                                "has_migrated": bool(anchor["has_migrated"]),
                                "direction": anchor["latest_migration_direction"],
                                "migrated_at": iso(anchor["latest_migrated_at"]),
                                "previous_lower": number(
                                    anchor["previous_core_mrz_lower"]
                                ),
                                "previous_upper": number(
                                    anchor["previous_core_mrz_upper"]
                                ),
                            },
                            "confirming_observation_count": anchor[
                                "confirming_observation_count"
                            ],
                            "latest_observation_price": number(
                                anchor["latest_observation_price"]
                            ),
                            "latest_observed_at": iso(anchor["latest_observed_at"]),
                            "current_price_location": current_price_location_value(latest),
                            "btd_window_observation_count": len(route_windows[Route.BTD]),
                            "str_window_observation_count": len(route_windows[Route.STR]),
                            "concentration_ranking": concentration_ranking_payload(
                                route_windows
                            ),
                        }
                    )
                return payloads
        finally:
            connection.close()

    def health(self) -> dict[str, Any]:
        connection = connect_evidence(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute("SELECT 1 AS ok")
                cursor.fetchone()
                cursor.execute("SELECT * FROM ingestion_metrics WHERE singleton = TRUE")
                metrics = cursor.fetchone()
                cursor.execute("SELECT COUNT(DISTINCT symbol) AS count FROM observations")
                symbols = cursor.fetchone()["count"]
                cursor.execute("SELECT COUNT(*) AS count FROM active_mrz")
                active = cursor.fetchone()["count"]
                return {
                    "status": "ok",
                    "application": "ok",
                    "database": "ok",
                    "schema_version": "4.3",
                    "latest_accepted_webhook_at": iso(metrics["latest_accepted_webhook_at"]),
                    "accepted_payload_count": int(metrics["accepted_payload_count"]),
                    "rejected_payload_count": int(metrics["rejected_payload_count"]),
                    "duplicate_payload_count": int(metrics["duplicate_payload_count"]),
                    "active_symbol_count": int(symbols),
                    "active_mrz_count": int(active),
                }
        finally:
            connection.close()

    def audit_events(self, symbol: str) -> list[dict[str, Any]]:
        normalized = normalize_symbol(symbol)
        connection = connect_evidence(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT * FROM mrz_events WHERE symbol = %s ORDER BY sequence ASC",
                    (normalized,),
                )
                return [dict(row) for row in cursor.fetchall()]
        finally:
            connection.close()


def number(value: Any) -> float | None:
    return None if value is None else float(value)


def saved_group_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    members = [str(symbol) for symbol in row["member_symbols"]]
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "members": members,
        "member_count": len(members),
        "created_at": iso(row["created_at"]),
        "updated_at": iso(row["updated_at"]),
    }


def primary_hypothesis_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "symbol": str(row["symbol"]),
        "hypothesis": str(row["hypothesis"]),
        "derived_hypothesis": str(row["derived_hypothesis"]),
        "operator_override_hypothesis": row.get("operator_override_hypothesis"),
        "version": int(row["version"]),
        "established_at": iso(row["established_at"]),
        "updated_at": iso(row["updated_at"]),
        "updated_by": str(row["updated_by"]),
        "source": str(row["source"]),
    }


def structural_transition_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "activation_event_key": str(row["activation_event_key"]),
        "trigger_event_id": str(row["trigger_event_id"]),
        "symbol": str(row["symbol"]),
        "previous_hypothesis": str(row["previous_hypothesis"]),
        "candidate_hypothesis": str(row["candidate_hypothesis"]),
        "primary_hypothesis_version": int(row["primary_hypothesis_version"]),
        "activation_event_time": iso(row["activation_event_time"]),
        "known_at": iso(row["known_at"]),
        "core_mrz_lower": decimal_text(row["core_mrz_lower"]),
        "core_mrz_upper": decimal_text(row["core_mrz_upper"]),
        "structural_location": str(row["structural_location"]),
        "confirming_observation_count": int(row["confirming_observation_count"]),
        "status": str(row["status"]),
        "version": int(row["version"]),
        "reviewed_at": iso(row.get("reviewed_at")),
        "reviewed_by": row.get("reviewed_by"),
        "review_note": row.get("review_note"),
        "canonical_evidence_ref": (
            f"/mrz/events?symbol={str(row['symbol'])}"
            f"&event={str(row['activation_event_key'])}"
        ),
    }


def instrument_taxonomy_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    taxonomy = instrument_taxonomy_from_row(row, str(row["symbol"]))
    return {
        **taxonomy.payload(),
        "created_at": iso(row.get("created_at")),
        "updated_at": iso(row.get("updated_at")),
    }


def normalize_saved_group_members(members: Sequence[str]) -> list[str]:
    canonical_members = list(dict.fromkeys(normalize_symbol(symbol) for symbol in members))
    if not canonical_members:
        raise ValueError("at least one member is required")
    if len(canonical_members) > 100:
        raise ValueError("a saved group cannot contain more than 100 members")
    return canonical_members


def migration_direction(row: Mapping[str, Any]) -> str | None:
    if (
        row.get("old_core_mrz_lower") is None
        or row.get("old_core_mrz_upper") is None
        or row.get("new_core_mrz_midpoint") is None
    ):
        return None
    old_midpoint = (
        Decimal(row["old_core_mrz_lower"])
        + Decimal(row["old_core_mrz_upper"])
    ) / Decimal("2")
    new_midpoint = Decimal(row["new_core_mrz_midpoint"])
    if new_midpoint > old_midpoint:
        return "higher"
    if new_midpoint < old_midpoint:
        return "lower"
    return None


def iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def concentration_diagnostic_payload(
    diagnostic: ConcentrationDiagnostic,
) -> dict[str, Any]:
    return {
        "route": diagnostic.route.value,
        "retained_observation_count": diagnostic.retained_observation_count,
        "minimum_required_count": diagnostic.minimum_required_count,
        "newest_observation_included": diagnostic.newest_observation_included,
        "tested_window_count": diagnostic.tested_window_count,
        "selected_observation_count": diagnostic.selected_observation_count,
        "selected_lower": decimal_text(diagnostic.selected_lower),
        "selected_upper": decimal_text(diagnostic.selected_upper),
        "observed_span": decimal_text(diagnostic.observed_span),
        "ipda_20w_high": decimal_text(diagnostic.ipda_20w_high),
        "ipda_20w_low": decimal_text(diagnostic.ipda_20w_low),
        "ipda_width": decimal_text(diagnostic.ipda_width),
        "concentration_threshold": decimal_text(diagnostic.concentration_threshold),
        "allowance": decimal_text(diagnostic.allowance),
        "normalized_span": decimal_text(diagnostic.normalized_span),
        "minimum_required_allowance_pct": decimal_text(
            diagnostic.minimum_required_allowance_pct
        ),
        "configured_allowance_pct": decimal_text(diagnostic.configured_allowance_pct),
        "allowance_difference_pct_points": decimal_text(
            diagnostic.allowance_difference_pct_points
        ),
        "allowance_comparison": diagnostic.allowance_comparison,
        "proposed_midpoint": decimal_text(diagnostic.proposed_midpoint),
        "proposed_structural_location": (
            diagnostic.proposed_structural_location.value
            if diagnostic.proposed_structural_location
            else None
        ),
        "concentration_passed": diagnostic.concentration_passed,
        "structural_eligibility_passed": diagnostic.structural_eligibility_passed,
        "result": diagnostic.result.value,
    }


def log_unestablished_qualifying_concentration(
    symbol: str,
    diagnostic: ConcentrationDiagnostic,
) -> None:
    LOGGER.error(
        "Concentration qualifies without active MRZ",
        extra={
            "symbol": symbol,
            "route_owner": diagnostic.route.value,
            "concentration_result": diagnostic.result.value,
            "retained_observation_count": diagnostic.retained_observation_count,
            "newest_observation_id": diagnostic.newest_observation_id,
            "selected_observation_ids": list(diagnostic.selected_observation_ids),
            "observed_span": decimal_text(diagnostic.observed_span),
            "allowance": decimal_text(diagnostic.allowance),
        },
    )


def promotion_provenance_payload(
    row: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "promotion_key": str(row["promotion_key"]),
        "candidate_identity": str(row["candidate_identity"]),
        "evaluator_identity": str(row["evaluator_identity"]),
        "route": str(row["route_owner"]),
        "candidate_lower": number(row["candidate_lower"]),
        "candidate_upper": number(row["candidate_upper"]),
        "candidate_midpoint": number(row["candidate_midpoint"]),
        "structural_location": str(row["structural_location"]),
        "promoted_at": iso(row["promoted_at"]),
        "minimum_required_allowance_pct": number(
            row["minimum_required_allowance_pct"]
        ),
        "production_threshold_pct": number(row["production_threshold_pct"]),
        "shortfall_percentage_points": number(row["shortfall_percentage_points"]),
        "supporting_observation_count": int(row["supporting_observation_count"]),
        "supporting_observation_ids": list(row["supporting_observation_ids"]),
        "candidate_timestamp": iso(row["candidate_timestamp"]),
        "operator_identity": row.get("operator_identity"),
    }


def production_confirmation_payload(
    row: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "confirmation_key": str(row["confirmation_key"]),
        "evaluation_identity": str(row["evaluation_identity"]),
        "evaluator_identity": str(row["evaluator_identity"]),
        "route": str(row["route_owner"]),
        "qualified_lower": number(row["qualified_lower"]),
        "qualified_upper": number(row["qualified_upper"]),
        "qualified_midpoint": number(row["qualified_midpoint"]),
        "structural_location": str(row["structural_location"]),
        "qualified_at": iso(row["qualified_at"]),
        "normalized_span": number(row["normalized_span"]),
        "minimum_required_allowance_pct": number(
            row["minimum_required_allowance_pct"]
        ),
        "production_threshold_pct": number(row["production_threshold_pct"]),
        "supporting_observation_count": int(row["supporting_observation_count"]),
        "supporting_observation_ids": list(row["supporting_observation_ids"]),
        "trigger_event_id": str(row["trigger_event_id"]),
    }


def detail_payload(
    symbol: str,
    latest: Mapping[str, Any],
    active: ActiveMRZ | None,
    window_counts: Mapping[str, Any],
    concentration_checks: Mapping[Route, ConcentrationDiagnostic] | None,
    migration: Mapping[str, Any],
    operator_promotion: Mapping[str, Any] | None,
    production_confirmation: Mapping[str, Any] | None,
    taxonomy: InstrumentTaxonomy,
) -> dict[str, Any]:
    base = {
        "symbol": symbol,
        **taxonomy.payload(),
        "latest_observation_price": number(latest["observation_price"]),
        "latest_observed_at": iso(latest["observed_at"]),
        "latest_observation_route": str(latest["route"]),
        "latest_observation_type": str(latest["observation_type"]),
        "current_price_location": current_price_location_value(latest),
        "current_location_context": ipda_directional_context(
            Decimal(latest["observation_price"]),
            Decimal(latest["ipda_20w_high"]),
            Decimal(latest["ipda_20w_low"]),
        ),
        "btd_window_observation_count": int(window_counts["btd_window_observation_count"]),
        "btd_window_started_at": iso(window_counts["btd_window_started_at"]),
        "str_window_observation_count": int(window_counts["str_window_observation_count"]),
        "str_window_started_at": iso(window_counts["str_window_started_at"]),
        "concentration_checks": (
            {
                route.value: concentration_diagnostic_payload(concentration_checks[route])
                for route in Route
            }
            if concentration_checks is not None
            else None
        ),
        "migration": dict(migration),
        "operator_promotion": (
            dict(operator_promotion) if operator_promotion is not None else None
        ),
        "production_confirmation": (
            dict(production_confirmation)
            if production_confirmation is not None
            else None
        ),
    }
    if active is None:
        return {
            **base,
            "mrz_status": "unestablished",
            "route_owner": None,
            "core_mrz_lower": None,
            "core_mrz_upper": None,
            "core_mrz_midpoint": None,
            "structural_location": None,
            "confirming_observation_count": None,
            "supporting_observation_count": None,
            "activated_at": None,
            "activation_event_id": None,
            "activation_source": None,
            "formation_started_at": None,
            "formation_completed_at": None,
            "formation_duration_seconds": None,
        }
    return {
        **base,
        "mrz_status": "active",
        "route_owner": active.route_owner.value,
        "core_mrz_lower": number(active.core_mrz_lower),
        "core_mrz_upper": number(active.core_mrz_upper),
        "core_mrz_midpoint": number(active.core_mrz_midpoint),
        "structural_location": active.structural_location.value,
        "confirming_observation_count": active.confirming_observation_count,
        "supporting_observation_count": active.supporting_observation_count,
        "activated_at": iso(active.activated_at),
        "activation_event_id": active.activation_event_id,
        "activation_source": active.activation_source.value,
        "formation_started_at": iso(active.formation_started_at),
        "formation_completed_at": iso(active.formation_completed_at),
        "formation_duration_seconds": number(active.formation_duration_seconds),
        "ipda_20w_high_at_activation": number(active.ipda_20w_high_at_activation),
        "ipda_20w_low_at_activation": number(active.ipda_20w_low_at_activation),
        "ipda_width_at_activation": number(active.ipda_width_at_activation),
        "normalized_span_at_activation": number(active.normalized_span_at_activation),
        "lower_migration_boundary": number(active.lower_migration_boundary),
        "upper_migration_boundary": number(active.upper_migration_boundary),
    }


def current_price_location_value(latest: Mapping[str, Any]) -> str | None:
    location = classify_ipda_location(
        Decimal(latest["observation_price"]),
        Decimal(latest["ipda_20w_high"]),
        Decimal(latest["ipda_20w_low"]),
    )
    return location.value if location else None


def sanitize_payload(value: Any) -> Any:
    secret_keys = {"webhook_secret", "secret", "authorization", "token", "api_key"}
    if isinstance(value, Mapping):
        return {
            str(key): ("[REDACTED]" if str(key).lower() in secret_keys else sanitize_payload(item))
            for key, item in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def json_diagnostics(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))
