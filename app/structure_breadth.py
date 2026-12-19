"""Read-only projection of confirmed canonical migration developments for Group Radar."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import InvalidOperation

from app.cel import CanonicalEvidenceLedger, Checkpoint, order_mrz_states
from app.cel_capture import CelIntegrityError, digest
from app.opportunity_intelligence import iso
from app.repository import LOCATION_HISTORY_WINDOWS, observation_from_row
from app.structural_intelligence import (
    DEVELOPMENT_CATEGORIES, _confirmed_pivots, _meaningful_extension, canonical_states, classify_structural_history,
)
from app.validation import normalize_symbol


CATEGORIES = DEVELOPMENT_CATEGORIES
OUTCOMES = (*CATEGORIES, "no_development", "insufficient", "unavailable")
HIGH_TYPES = {"HIGH", "HH", "LH", "EH"}
MRZ_KINDS = ("MRZ_ACTIVATED", "MRZ_MIGRATED")


def reference(record: dict, checkpoint: Checkpoint) -> dict:
    return {"checkpoint": checkpoint.token, **{key: record[key] for key in ("evidence_id", "version_id")}}


def confirmed_developments(rows: list[dict], checkpoint: Checkpoint) -> list[dict]:
    """Extract turning points and SI-confirmed extensions once across the evidence frontier."""
    native = {row["event_key"]: row for row in rows}
    developments = []
    by_lifecycle = defaultdict(list)
    for row in rows:
        by_lifecycle[row["lifecycle_id"]].append(row)
    for chain in by_lifecycle.values():
        states = canonical_states(chain, checkpoint_ordered=True)
        confirmations = {pivot["confirmation_event_key"]: pivot for pivot in _confirmed_pivots(states)}
        pivots = []
        accepted = set()
        for index, state in enumerate(states):
            turn = confirmations.get(state.event_key)
            if turn:
                pivots.append(turn)
            # The existing extension rule needs four states, the last three steps, and the confirmed pivots so far.
            extension = _meaningful_extension(states[max(0, index - 3):index + 1], pivots)
            for pivot in (turn, extension):
                if not pivot or pivot["type"] not in CATEGORIES:
                    continue
                anchor = native[pivot["pivot_event_key"]]
                if anchor["event_type"] != "MRZ_MIGRATED" or anchor["event_key"] in accepted:
                    continue
                family = pivot["type"] in HIGH_TYPES
                previous = next((item for item in reversed(pivots) if item["migration_sequence"] < anchor["sequence"]
                                 and (item["type"] in HIGH_TYPES) == family), None)
                if previous is None:
                    continue
                accepted.add(anchor["event_key"])
                confirmation = native[state.event_key]
                support = [native[key] for key in dict.fromkeys((*previous["supporting_event_ids"],
                                                               *pivot["supporting_event_ids"]))]
                developments.append({
                    "development_id": pivot["development_id"], "category": pivot["type"], "maturity": "confirmed",
                    "kind": "extension" if pivot is extension else "turning_point", "midpoint": pivot["midpoint"],
                    "pivot_at": pivot["event_time"], "confirmed_at": state.occurred_at,
                    "confirmation_order": state.sequence, "lifecycle_id": anchor["lifecycle_id"],
                    "publication_no": max(row["publication_no"] for row in support),
                    "provenance": "reconstructed" if any(row["verification"] != "prospective" for row in support)
                    else "verified_prospective",
                    "pivot": reference(anchor, checkpoint), "confirmation": reference(confirmation, checkpoint),
                    "previous": {"type": previous["type"], "midpoint": previous["midpoint"],
                                 "pivot": reference(native[previous["pivot_event_key"]], checkpoint)},
                    "support": [reference(row, checkpoint) for row in support],
                })
    return sorted(developments, key=lambda row: (row["confirmed_at"], row["confirmation_order"]))


@dataclass
class InstrumentEvidence:
    rows: list[dict]
    developments: list[dict]
    retractions: list[dict]
    migration_structure: str
    observed_from: datetime | None = None
    observed_through: datetime | None = None
    unavailable: str | None = None

    def evaluate(self, start: datetime, end: datetime) -> dict:
        relevant = [row for row in self.developments if row["confirmed_at"] <= end]
        candidates = [row for row in relevant if row["confirmed_at"] > start]
        latest = candidates[-1] if candidates else None
        reason = self.unavailable
        in_scope = [row for row in self.rows if row["occurred_at"] <= end]
        # A new explicitly witnessed root may support a later independent result. An affected current
        # chain cannot use an earlier pivot as a fallback for an unresolved replacement.
        independent_root = next((row for row in reversed(in_scope) if row["event_type"] == "MRZ_ACTIVATED"
                                 and row["verification"] == "prospective"), None)
        if any(row["occurred_at"] <= end and not (latest and independent_root
               and latest["lifecycle_id"] == independent_root["lifecycle_id"]
               and independent_root["occurred_at"] > row["occurred_at"]
               and independent_root["publication_no"] > row["publication_no"])
               for row in self.retractions):
            reason = reason or "ambiguous_replacement"
        if latest:
            ties = [row for row in candidates if row["confirmed_at"] == latest["confirmed_at"]]
            if len({row["lifecycle_id"] for row in ties}) > 1 or len({row["category"] for row in ties
                    if row["confirmation_order"] == latest["confirmation_order"]}) > 1:
                reason = reason or "ambiguous_confirmation_order"
        if reason:
            return {"outcome": "unavailable", "reason": reason}
        if latest:
            return {"outcome": latest["category"], "latest": latest,
                    "earlier": [row for row in relevant if row is not latest]}
        if self.observed_through is None or self.observed_through <= start:
            return {"outcome": "unavailable", "reason": "no_sealed_observations_in_period"}
        lifecycle = in_scope[-1].get("lifecycle_id") if in_scope else None
        chain = [row for row in in_scope if row.get("lifecycle_id") == lifecycle]
        if len(chain) < 4 or not any(row["occurred_at"] <= start for row in chain):
            return {"outcome": "insufficient", "reason": "insufficient_structural_history"}
        if self.observed_from is None or self.observed_from > start:
            return {"outcome": "unavailable", "reason": "missing_opening_coverage"}
        return {"outcome": "no_development", "reason": "no_confirmation_in_retained_evidence"}


def instrument_evidence(versions: list[dict], ticks: dict, checkpoint: Checkpoint,
                        observed_from: datetime | None, observed_through: datetime | None) -> InstrumentEvidence:
    current = {row["evidence_id"]: row for row in sorted(versions, key=lambda row: row["publication_no"])}
    retractions = [row for row in current.values() if row["effect"] == "retract"]
    rows = []
    try:
        visible = [row for row in current.values() if row["effect"] != "retract"]
        ordered = order_mrz_states(visible, visible[0]["symbol"]) if visible else []
        predecessors = set()
        for sequence, record in enumerate(ordered, 1):
            supports = record["supports"]
            trigger = [item["support_version_id"] for item in supports if item["role"] == "trigger"]
            prev = [item["support_version_id"] for item in supports if item["role"] == "previous_state"]
            if len(prev) != (record["kind"] == "MRZ_MIGRATED") or (prev and prev[0] in predecessors):
                raise CelIntegrityError("Ambiguous MRZ predecessor")
            predecessors.update(prev)
            if len(trigger) != 1 or not ticks.get(trigger[0]):
                raise CelIntegrityError("Unavailable canonical trigger precision")
            rows.append({**record, **record["payload"]["native"], "event_key": record["evidence_id"],
                         "sequence": sequence, "instrument_tick": ticks[trigger[0]], "occurred_at": record["occurred_at"]})
        if len(canonical_states(rows, checkpoint_ordered=True)) != len(rows):
            raise CelIntegrityError("Invalid canonical structural geometry")
        return InstrumentEvidence(rows, confirmed_developments(rows, checkpoint), retractions,
                                  classify_structural_history(rows, checkpoint_ordered=True)["migration_structure"],
                                  observed_from, observed_through)
    except (CelIntegrityError, ValueError, InvalidOperation):
        return InstrumentEvidence([], [], retractions, "undetermined", unavailable="unverifiable_mrz_chain")


def distribution(rows: list[dict]) -> dict:
    counts = Counter(row["outcome"] for row in rows)
    total = len(rows)
    return {"member_count": total, "counts": {key: counts[key] for key in OUTCOMES},
            "percentages": {key: (200 * counts[key] + total) // (2 * total) if total else None for key in CATEGORIES},
            "contributors": {key: [row["member_id"] for row in rows if row["outcome"] == key] for key in CATEGORIES},
            "qualifying": sum(counts[key] for key in CATEGORIES), "evaluated": total - counts["unavailable"] - counts["insufficient"],
            "reconstructed": sum(row.get("latest", {}).get("provenance") == "reconstructed" for row in rows)}


class StructureBreadth:
    def __init__(self, ledger: CanonicalEvidenceLedger, checkpoint: Checkpoint, *, live: bool) -> None:
        self.ledger = ledger
        self.checkpoint = checkpoint
        self.live = live

    def read(self, end: datetime, *, cursor=None, window: str | None = None, group_id: int | None = None) -> dict:
        checkpoint = self.checkpoint
        with (self.ledger._read() if cursor is None else nullcontext(cursor)) as cursor:
            cursor.execute("""
                SELECT id, name, member_symbols, updated_at FROM saved_symbol_groups
                WHERE (%s::bigint IS NULL OR id = %s) ORDER BY id
            """, (group_id, group_id))
            groups = cursor.fetchall()
            symbols = sorted({normalize_symbol(symbol) for group in groups for symbol in group["member_symbols"]})
            rows = self.ledger.read(checkpoint, kind=MRZ_KINDS, history=True, symbols=symbols, _publication_cursor=cursor)
            cursor.execute("""SELECT o.*, v.version_id, v.digest AS evidence_digest FROM cel_version v
                               JOIN observations o ON o.event_id = v.observation_event_id
                               WHERE v.version_id = ANY(%s::uuid[]) AND o.observation_price_tick > 0""",
                           (list({edge["support_version_id"] for row in rows for edge in row["supports"] if edge["role"] == "trigger"}),))
            ticks = {row["version_id"]: row["observation_price_tick"] for row in cursor.fetchall()
                     if digest(asdict(observation_from_row(row))) == row["evidence_digest"]}
            cursor.execute("""SELECT i.symbol, i.instrument_id, x.reason, coverage.first_observed, coverage.last_observed,
                                     EXISTS (SELECT 1 FROM cel_revision r JOIN cel_epoch ep USING (epoch_id)
                                             LEFT JOIN cel_publication p ON p.capture_id = r.capture_id
                                             WHERE r.instrument_id = i.instrument_id AND ep.active
                                             AND ep.epoch_id = %(epoch)s AND p.capture_id IS NULL) AS pending
                              FROM cel_instrument i
                              LEFT JOIN cel_epoch_exclusion x ON x.epoch_id = %(epoch)s AND x.symbol = i.symbol
                              LEFT JOIN LATERAL (
                                  SELECT min(v.occurred_at) AS first_observed, max(v.occurred_at) AS last_observed
                                  FROM cel_version v JOIN cel_revision r USING (epoch_id, instrument_id, revision_no)
                                  LEFT JOIN cel_publication p ON p.capture_id = r.capture_id AND p.epoch_id = %(epoch)s
                                  WHERE v.instrument_id = i.instrument_id AND v.observation_event_id IS NOT NULL
                                    AND v.occurred_at <= %(end)s AND (p.publication_no <= %(seal)s OR EXISTS (
                                        SELECT 1 FROM cel_baseline_ref b WHERE b.epoch_id = %(epoch)s
                                         AND b.version_id = v.version_id))
                              ) coverage ON true
                              WHERE i.symbol = ANY(%(symbols)s)""",
                           {"epoch": checkpoint.epoch_id, "seal": checkpoint.publication_no,
                            "end": end, "symbols": symbols})
            scoped = {row["symbol"]: row for row in cursor.fetchall()}
        by_symbol = defaultdict(list)
        for row in rows:
            by_symbol[row["symbol"]].append(row)
        memberships = defaultdict(list)
        for group in groups:
            for symbol in dict.fromkeys(normalize_symbol(item) for item in group["member_symbols"]):
                memberships[symbol].append({"id": group["id"], "name": group["name"]})
        evidence = {}
        for symbol in symbols:
            scope = scoped.get(symbol)
            instrument = instrument_evidence(by_symbol[symbol], ticks, checkpoint,
                                             scope["first_observed"] if scope else None,
                                             scope["last_observed"] if scope else None)
            if not scope or scope["reason"]:
                instrument.unavailable = "instrument_not_in_verified_scope"
            elif self.live and scope["pending"]:
                instrument.unavailable = "publication_pending"
            evidence[symbol] = instrument
        windows = (window,) if window is not None else LOCATION_HISTORY_WINDOWS
        return {"checkpoint": checkpoint.token, "as_of": end.isoformat(), "membership_basis": "current_saved_groups",
                "wall_clock_publication_verified": False,
                "windows": {key: self._aggregate(end - LOCATION_HISTORY_WINDOWS[key], end, evidence, scoped, memberships, groups)
                            for key in windows}}

    @staticmethod
    def _aggregate(start, end, evidence, scoped, memberships, groups) -> dict:
        members = {}
        for symbol, record in evidence.items():
            instrument_id = scoped.get(symbol, {}).get("instrument_id")
            member_id = instrument_id or f"unavailable:{symbol}"
            members[member_id] = {"member_id": member_id, "symbol": symbol, "instrument_id": instrument_id,
                                  "migration_structure": record.migration_structure, "groups": memberships[symbol],
                                  "observed_from": record.observed_from, "observed_through": record.observed_through,
                                  **record.evaluate(start, end)}
        by_group = defaultdict(list)
        for member in members.values():
            for group in member["groups"]:
                by_group[group["id"]].append(member)
        return {"comparison_at": start.isoformat(), "summary": distribution(list(members.values())), "members": members,
                "groups": {str(group["id"]): {"membership_updated_at": iso(group["updated_at"]),
                            **distribution(by_group[group["id"]])} for group in groups}}
