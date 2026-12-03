"""A single sealed evidence projection for the three CEL-3 consumers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg2.extras import RealDictCursor

from app.cel import CanonicalEvidenceLedger, Checkpoint, order_mrz_states
from app.domain import Observation, ObservationType, Route
from app.opportunity_intelligence import (
    _mrz_lifecycles, _observation_event, build_empty_symbol_opportunity,
    build_symbol_opportunity, decimal_text, iso,
)
from app.repository import migration_direction
from app.structural_intelligence import classify_structural_history
from app.validation import normalize_symbol


def legacy_verification(as_known_at: datetime | None = None) -> dict[str, Any]:
    return {
        "mode": "legacy_reconstruction" if as_known_at is not None else "legacy_current",
        "verified_checkpoint": None,
        "verification_status": "unverified",
        "wall_clock_publication_verified": False,
    }


def _ref(record: dict) -> dict:
    return {key: record[key] for key in ("evidence_id", "version_id", "publication_no", "verification")}


class CanonicalReplay:
    def __init__(self, ledger: CanonicalEvidenceLedger, symbol: str, checkpoint: Checkpoint, *,
                 _publication_cursor: RealDictCursor | None = None):
        self.symbol = normalize_symbol(symbol)
        self.checkpoint = checkpoint
        records = ledger.read(checkpoint, symbol=self.symbol, _publication_cursor=_publication_cursor)
        observations = [row for row in records if row["kind"] == "OBSERVATION"]
        self.observation_versions = {row["version_id"]: row for row in observations}
        self.observations = [self._observation(row) for row in observations]
        self.observations.sort(key=lambda pair: pair[0].order_key)
        states = order_mrz_states([row for row in records if row["kind"] != "OBSERVATION"], self.symbol)
        self.rows = [self._state(row, index) for index, row in enumerate(states, 1)]
        self.state_refs = [row["evidence"] for row in self.rows]
        self.lookup = {item["evidence_id"]: item for item in self.state_refs}
        self.positions = {row["event_key"]: index for index, row in enumerate(self.rows)}
        partial = sum(row["verification"] == "partial" for row in states)
        instruments = {str(row["instrument_id"]) for row in records}
        self.metadata = {
            "mode": "cutover_baseline" if checkpoint.publication_no == 1 else "checkpoint_replay",
            "verified_checkpoint": checkpoint.token,
            "publication_no": checkpoint.publication_no,
            "instrument_id": next(iter(instruments)) if len(instruments) == 1 else None,
            "verification_status": "partial" if partial else "verified" if records else "unavailable",
            "mrz_state_count": len(states),
            "partial_mrz_state_count": partial,
            "observation_count": len(observations),
            "wall_clock_publication_verified": False,
            "chart_through": iso(max((row["occurred_at"] for row in records), default=None)),
            "unavailable_at_checkpoint": ["near_miss", "persisted_structural_developments"],
        }
        if not records and _publication_cursor is None:
            reason = ledger.coverage_exclusion(checkpoint, self.symbol)
            if reason:
                self.metadata["coverage_exclusion"] = reason

    @staticmethod
    def _observation(row: dict) -> tuple[Observation, dict]:
        payload = row["payload"]
        observation = Observation(**{
            **payload,
            "route": Route(payload["route"]),
            "observation_type": ObservationType(payload["observation_type"]),
        })
        display = {
            **_observation_event(observation), **_ref(row), "canonical_event_id": row["evidence_id"],
            "source_event_id": observation.event_id, "known_at": None, "received_at": iso(observation.received_at),
        }
        return observation, display

    def _state(self, row: dict, sequence: int) -> dict:
        trigger = None
        supports = []
        for edge in row["supports"]:
            observation = self.observation_versions.get(edge["support_version_id"])
            if observation and edge["role"] == "trigger":
                trigger = observation["payload"]
            supports.append({
                **edge,
                **({"observation_id": observation["evidence_id"], "source_event_id": observation["observation_event_id"]}
                   if observation else {}),
            })
        native = row["payload"]["native"]
        effective_tick = (row["payload"].get("state") or {}).get("instrument_tick")
        evidence = {
            **_ref(row), "event_type": row["kind"], "supporting_evidence": supports,
            "previous_version_id": row["parent_version_id"], "capture_origin": row["capture_origin"],
            "operation_key": row["operation_key"], "effect": row["effect"],
        }
        return {
            **native,
            "event_key": row["evidence_id"], "sequence": sequence, "occurred_at": row["occurred_at"],
            "activation_event_key": row["lifecycle_id"], "evidence": evidence,
            "instrument_tick": trigger["observation_price_tick"] if trigger else None,
            "formation_tick": effective_tick,
        }

    def _attach(self, payload: dict) -> dict:
        return {**payload, "evidence_snapshot": self.metadata, "canonical_mrz_evidence": self.state_refs}

    def opportunity(self) -> dict:
        lifecycles = _mrz_lifecycles(self.rows, checkpoint_ordered=True)
        observations = [event for _, event in self.observations]
        if not observations:
            detail = build_empty_symbol_opportunity({}, self.symbol, checkpoint_selected=True)
            detail["mrz_lifecycles"] = lifecycles
        else:
            detail = build_symbol_opportunity({}, self.symbol, checkpoint_evidence={
                "source_observations": [item for item, _ in self.observations],
                "observation_events": observations, "lifecycles": lifecycles, "near_misses": [],
            })
        return self._attach(detail)

    def intelligence(self) -> dict:
        complete_ticks = all(row["instrument_tick"] is not None and row["instrument_tick"] > 0 for row in self.rows)
        result = classify_structural_history(self.rows if complete_ticks else [], checkpoint_ordered=True)
        result["symbol"] = self.symbol
        result["states"] = self._history_states()
        result["history_state_count"] = len(self.rows)
        if not complete_ticks:
            result["classification_verification"] = "unavailable_missing_trigger_tick"
        else:
            result["classification_verification"] = self.metadata["verification_status"]
        for pivot in [*result["pivots"], result["latest_development"]]:
            if pivot is None:
                continue
            pivot["supporting_versions"] = [self.lookup[key] for key in pivot["supporting_event_ids"]]
            confirmation = self.lookup.get(pivot["confirmation_event_key"])
            position = self.positions[pivot["confirmation_event_key"] or pivot["pivot_event_key"]]
            prefix = self.state_refs[:position + 1]
            pivot_state = self.rows[self.positions[pivot["pivot_event_key"]]]
            family = "high" if pivot["type"] in {"HIGH", "HH", "LH", "EH"} else "low"
            pivot["pivot_logical_ref"] = {"lifecycle_id": pivot_state["activation_event_key"],
                                          "state_id": pivot_state["event_key"], "family": family}
            pivot["publication_no"] = max(ref["publication_no"] for ref in prefix)
            pivot["confirmation_version_id"] = confirmation["version_id"] if confirmation else None
            pivot["verification"] = "partial" if any(ref["verification"] == "partial" for ref in prefix) else "verified_inputs"
        return self._attach(result)

    def _history_states(self) -> list[dict]:
        return [{
            "event_key": row["event_key"], "sequence": row["sequence"], "event_type": row["event_type"],
            "route": row["route_owner"], "activation_event_key": row["activation_event_key"],
            "lower": decimal_text(row["new_core_mrz_lower"]), "upper": decimal_text(row["new_core_mrz_upper"]),
            "midpoint": decimal_text(row["new_core_mrz_midpoint"]),
            "observed_at": iso(row["occurred_at"]), "event_time": iso(row["occurred_at"]), "first_known_at": None,
            "first_known_time": None, "canonical_evidence_ref": row["trigger_event_id"], **row["evidence"],
            "trigger_price_tick": decimal_text(row["instrument_tick"]), "formation_price_tick": decimal_text(row["formation_tick"]),
        } for row in self.rows]

    def history(self) -> dict:
        states = self._history_states()
        activation_sequences = {item["event_key"]: item["sequence"] for item in states if item["event_type"] == "MRZ_ACTIVATED"}
        migrations = [{
            **item, "previous_route": row["previous_route_owner"],
            "activation_sequence": activation_sequences.get(row["activation_event_key"]),
            "from_lower": decimal_text(row["old_core_mrz_lower"]), "from_upper": decimal_text(row["old_core_mrz_upper"]),
            "to_lower": item["lower"], "to_upper": item["upper"], "direction": migration_direction(row),
        } for row, item in zip(self.rows, states) if row["event_type"] == "MRZ_MIGRATED"]
        active = self.rows[-1] if self.rows else None
        latest_observation = self.observations[-1][1] if self.observations else {}
        context = {
            "symbol": self.symbol, "mrz_status": "active" if active else "inactive",
            "current_price_location": latest_observation.get("ipda_location"),
            **({"core_mrz_lower": states[-1]["lower"], "core_mrz_upper": states[-1]["upper"],
                "route_owner": active["route_owner"], "activated_at": iso(active["occurred_at"]),
                "structural_location": active["structural_location"]} if active else {}),
        }
        return self._attach({"states": states, "migrations": migrations, "near_misses": [],
                             "structural_developments": [], "symbol_context": context})
