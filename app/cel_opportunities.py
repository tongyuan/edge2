"""Prospective MSS and opportunity transitions at the canonical CEL seal."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal

from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_pivots import IneligibleCrossing, PivotJournal
from app.cel_replay import CanonicalReplay
from app.opportunity_intelligence import decimal_text, iso
from app.repository import LOCATION_HISTORY_WINDOWS
from app.structural_intelligence import _compare
from app.validation import normalize_symbol


def location(view: CanonicalReplay) -> str | None:
    return view.observations[-1][1]["ipda_location"] if view.observations else None


def _structural_chain(view: CanonicalReplay) -> list[tuple]:
    # Compare explicit facts of the same origin. A renamed anchor, a gap, an
    # unsupported state, or a revised structural fact cannot pass this check.
    return [
        (row["event_key"], row["event_type"], row["activation_event_key"], row["route_owner"],
         row["occurred_at"], row["instrument_tick"], row["evidence"]["verification"],
         *(Decimal(row[key]) for key in (
             "new_core_mrz_lower", "new_core_mrz_upper", "new_core_mrz_midpoint",
         )))
        for row in view.rows
    ]


class OpportunityPublisher:
    def __init__(self, journal: PivotJournal) -> None:
        self.journal = journal
        self.cursor = journal.cursor

    def publish(self, checkpoint: Checkpoint, instrument_id: str, before: CanonicalReplay,
                current: CanonicalReplay, known: dict, enabled_after: int) -> None:
        previous = self._previous(instrument_id)
        was_active = previous is not None and previous["action"] in {"formed", "refreshed"}
        active = was_active and previous["epoch_id"] == checkpoint.epoch_id
        pair = self.journal.forward_pair(checkpoint, before, current)

        current_closure = previous and previous["epoch_id"] == checkpoint.epoch_id and previous["action"] == "invalidated"
        if (active or current_closure) and pair is None:
            latest = self.journal._latest(instrument_id)
            if not self._retains_support(previous, latest, before, current):
                self._append(checkpoint, instrument_id, previous["formation_id"], previous["reference_id"],
                             "reconciliation", "closure_evidence_changed" if current_closure else "supporting_evidence_changed")
            return

        if pair is None:
            return
        trigger = pair[1]
        migration_id = trigger["evidence"]["version_id"]
        shift = self._shift(before, pair, known, enabled_after)
        if shift:
            pivot, direction = shift
            self.journal.record_consumption(checkpoint, pivot, pair)
            self.cursor.execute(
                """INSERT INTO cel_mss (pivot_id, epoch_id, publication_no, direction, occurred_at, ipda_location)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (pivot["pivot_id"], checkpoint.epoch_id, checkpoint.publication_no,
                 direction, trigger["occurred_at"], location(current)),
            )
            if active and previous["direction"] == direction:
                self._append(checkpoint, instrument_id, previous["formation_id"], pivot["pivot_id"],
                             "refreshed", "same_direction_mss", migration_id)
            else:
                supersedes = previous["formation_id"] if previous and (was_active or previous["action"] == "reconciliation") else None
                reason = ("opposing_mss" if active else
                          "independent_mss_after_unresolved" if supersedes else "first_verified_mss")
                self._append(checkpoint, instrument_id, pivot["pivot_id"], pivot["pivot_id"],
                             "formed", reason, migration_id, supersedes)
            return

        if active:
            side = _compare(Decimal(trigger["new_core_mrz_midpoint"]), previous["midpoint"],
                            max(trigger["instrument_tick"], previous["pivot_tick"]))
            if side == (-1 if previous["direction"] == "BUY" else 1):
                self._append(checkpoint, instrument_id, previous["formation_id"], previous["reference_id"],
                             "invalidated", "failed_break", migration_id)

    def _shift(self, before: CanonicalReplay, pair: tuple[dict, dict],
               known: dict, enabled_after: int) -> tuple[dict, str] | None:
        previous, trigger = pair
        up = Decimal(trigger["new_core_mrz_midpoint"]) > Decimal(previous["new_core_mrz_midpoint"])
        kind = "LH" if up else "HL"
        lifecycle = trigger["activation_event_key"]
        references = self.journal.opposing_references(before, lifecycle)
        reference = references.get(kind)
        if reference is None:
            return None
        pivot = next((item for item in known.values() if item["anchor_id"] == reference["pivot_event_key"]
                      and item["lifecycle_id"] == lifecycle and item["pivot_type"] == kind), None)
        if pivot is None:
            return None
        if not self._available_reference(before.checkpoint, pivot, enabled_after):
            return None
        try:
            self.journal.prove_crossing(before, pair, pivot, pivot["version_id"],
                                        references=references, enabled_after=enabled_after)
        except IneligibleCrossing:
            return None
        return pivot, "BUY" if up else "SELL"

    def _available_reference(self, checkpoint: Checkpoint, pivot: dict, enabled_after: int) -> bool:
        # Once correction blocks a direction, a disappeared candidate must not
        # let an old reference become eligible again. Compare actual seals of
        # new anchors, rather than the dates of their restated versions.
        self.cursor.execute(
            """SELECT 1 FROM cel_version anchor
               JOIN cel_revision r USING (epoch_id, instrument_id, revision_no)
               JOIN cel_publication p USING (capture_id)
               WHERE anchor.evidence_id = %(anchor)s AND anchor.effect = 'assert' AND p.epoch_id = %(epoch)s
                 AND p.publication_no > %(enabled)s
                 AND NOT EXISTS (SELECT 1 FROM cel_pivot_consumption WHERE pivot_id = %(pivot)s)
                 AND NOT EXISTS (
                    SELECT 1 FROM cel_pivot_version v JOIN cel_pivot identity USING (pivot_id)
                    LEFT JOIN cel_pivot_version prior ON prior.version_id = v.previous_version_id
                    WHERE identity.instrument_id = anchor.instrument_id AND identity.lifecycle_id = %(root)s
                      AND v.epoch_id = %(epoch)s AND v.publication_no BETWEEN p.publication_no AND %(head)s
                      AND (v.pivot_type = %(type)s OR prior.pivot_type = %(type)s)
                      AND ((v.eligibility = 'ambiguous' AND prior.eligibility IS DISTINCT FROM 'ambiguous')
                        OR (v.eligibility IN ('material', 'removed', 'withheld') AND prior.eligibility = 'armed'))
                 )""",
            {"anchor": pivot["anchor_id"], "epoch": checkpoint.epoch_id, "enabled": enabled_after,
             "pivot": pivot["pivot_id"], "root": pivot["lifecycle_id"], "head": checkpoint.publication_no,
             "type": pivot["pivot_type"]},
        )
        return self.cursor.fetchone() is not None

    def _previous(self, instrument_id: str) -> dict | None:
        self.cursor.execute(
            """SELECT o.*, m.direction, v.midpoint,
                      (obs.observation_price_tick) AS pivot_tick
               FROM cel_opportunity_state o JOIN cel_epoch e USING (epoch_id)
               JOIN cel_mss m ON m.pivot_id = o.reference_id
               JOIN cel_pivot_consumption c ON c.pivot_id = m.pivot_id
               JOIN cel_pivot_version v ON v.version_id = c.pivot_version_id
               JOIN cel_support s ON s.version_id = v.anchor_version_id AND s.role = 'trigger'
               JOIN cel_version ov ON ov.version_id = s.support_version_id
               JOIN observations obs ON obs.event_id = ov.observation_event_id
               WHERE o.instrument_id = %s
               ORDER BY e.generation DESC, o.publication_no DESC LIMIT 1""",
            (instrument_id,),
        )
        return self.cursor.fetchone()

    def _retains_support(self, previous: dict, latest: dict, before: CanonicalReplay,
                         current: CanonicalReplay) -> bool:
        if _structural_chain(before) != _structural_chain(current):
            return False
        self.cursor.execute(
            """SELECT DISTINCT reference_id FROM cel_opportunity_state
               WHERE formation_id = %s AND action IN ('formed', 'refreshed')""",
            (previous["formation_id"],),
        )
        return all(latest.get(row["reference_id"], {}).get("eligibility") == "armed"
                   for row in self.cursor.fetchall())

    def _append(self, checkpoint: Checkpoint, instrument_id: str, formation_id: str, reference_id: str,
                action: str, reason: str, version_id: str | None = None, prior_formation_id: str | None = None) -> None:
        self.cursor.execute(
            """INSERT INTO cel_opportunity_state (
                   instrument_id, epoch_id, publication_no, formation_id, reference_id,
                   action, prior_formation_id, reason, migration_version_id
               ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (instrument_id, checkpoint.epoch_id, checkpoint.publication_no, formation_id, reference_id,
             action, prior_formation_id, reason, version_id),
        )


class OpportunityEvidence:
    """Shared sealed evidence contract for symbol screens and group breadth."""

    def __init__(self, ledger: CanonicalEvidenceLedger, checkpoint: Checkpoint, *, live: bool = False) -> None:
        self.ledger = ledger
        self.checkpoint = checkpoint
        self.live = live

    def _scope(self, cursor) -> dict:
        self.ledger._require_checkpoint(cursor, self.checkpoint)
        cursor.execute(
            """SELECT e.generation, p.recorded_at, s.enabled_after,
                      (e.active AND e.head = p.publication_no) AS at_current_head, statement_timestamp() AS now
               FROM cel_publication p JOIN cel_epoch e USING (epoch_id) LEFT JOIN cel_mss_scope s USING (epoch_id)
               WHERE p.epoch_id = %s AND p.publication_no = %s""",
            (self.checkpoint.epoch_id, self.checkpoint.publication_no),
        )
        return cursor.fetchone()

    def _evaluations(self, cursor, scope: dict, symbols: list[str]) -> dict:
        cursor.execute(
            """SELECT wanted.symbol, i.instrument_id, r.coverage, r.publication_no AS evidence_publication,
                      r.recorded_at AS evidence_recorded_at, x.reason AS exclusion,
                      o.epoch_id AS opportunity_epoch, o.action, o.reason, o.formation_id, o.reference_id,
                      m.direction, m.occurred_at AS reference_occurred_at, m.publication_no AS reference_publication,
                      EXISTS (SELECT 1 FROM cel_revision work LEFT JOIN cel_publication done USING (capture_id)
                              WHERE work.epoch_id = %(epoch)s AND work.instrument_id = i.instrument_id
                                AND done.capture_id IS NULL) AS pending
               FROM unnest(%(symbols)s::text[]) wanted(symbol)
               LEFT JOIN cel_instrument i ON i.symbol = wanted.symbol
               LEFT JOIN cel_epoch_exclusion x ON x.symbol = wanted.symbol AND x.epoch_id = %(epoch)s
               LEFT JOIN LATERAL (
                   SELECT revision.coverage, p.publication_no, p.recorded_at
                   FROM cel_revision revision JOIN cel_publication p USING (capture_id)
                   WHERE revision.instrument_id = i.instrument_id AND revision.epoch_id = %(epoch)s
                     AND p.publication_no <= %(head)s ORDER BY p.publication_no DESC LIMIT 1
               ) r ON true
               LEFT JOIN LATERAL (
                   SELECT state.* FROM cel_opportunity_state state JOIN cel_epoch e USING (epoch_id)
                   WHERE state.instrument_id = i.instrument_id AND
                         (e.generation < %(generation)s OR
                              (state.epoch_id = %(epoch)s AND state.publication_no <= %(head)s))
                   ORDER BY e.generation DESC, state.publication_no DESC LIMIT 1
               ) o ON true
               LEFT JOIN cel_mss m ON m.pivot_id = o.reference_id""",
            {"epoch": self.checkpoint.epoch_id, "head": self.checkpoint.publication_no,
             "generation": scope["generation"], "symbols": symbols},
        )
        rows = {row["symbol"]: row for row in cursor.fetchall()}
        result = {}
        for symbol, row in rows.items():
            status, reason = self._status(cursor, scope, row)
            at_head = self.live and scope["at_current_head"]
            source_publication = row["evidence_publication"]
            result[symbol] = {
                "symbol": symbol, "canonical_instrument_id": row["instrument_id"],
                "coverage": {"status": status, "reason": reason},
                "freshness": {
                    "status": ("pending_publication" if row["pending"] else "latest_sealed") if at_head
                    else "fixed_checkpoint",
                    "latest_evidence_checkpoint": Checkpoint(self.checkpoint.epoch_id, source_publication).token
                    if source_publication else None,
                    "latest_evidence_seal_recorded_at": iso(row["evidence_recorded_at"]),
                },
                "current_opportunity": {
                    "opportunity_id": row["formation_id"], "direction": row["direction"],
                    "latest_mss_id": row["reference_id"], "latest_mss_occurred_at": iso(row["reference_occurred_at"]),
                    "latest_mss_checkpoint": Checkpoint(row["opportunity_epoch"], row["reference_publication"]).token,
                } if status == "verified_active" else None,
                "reconciliation_opportunity_id": row["formation_id"] if status == "reconciliation" else None,
            }
        return result

    def _status(self, cursor, scope: dict, row: dict) -> tuple[str, str]:
        action = row["action"]
        same_epoch = row["opportunity_epoch"] == self.checkpoint.epoch_id
        if action == "reconciliation" or (action in {"formed", "refreshed"} and not same_epoch):
            return "reconciliation", (row["reason"] if same_epoch else "prior_epoch_not_verified")
        if scope["enabled_after"] is None or self.checkpoint.publication_no < scope["enabled_after"]:
            return "unavailable", "outside_mss_scope"
        if row["exclusion"]:
            return "unavailable", row["exclusion"]
        if row["coverage"] == "partial":
            return "unavailable", "legacy_mrz_lineage"
        if not row["evidence_publication"]:
            return "unavailable", "no_sealed_instrument_evidence"
        if action in {"formed", "refreshed"}:
            return "verified_active", "verified_lifecycle"
        if action == "invalidated" and same_epoch:
            return "verified_inactive", "failed_break"
        cursor.execute(
            """SELECT DISTINCT ON (v.pivot_type) v.*, identity.anchor_id, identity.lifecycle_id
               FROM cel_pivot_version v JOIN cel_pivot identity USING (pivot_id)
               WHERE identity.instrument_id = %s AND v.epoch_id = %s AND v.publication_no <= %s
                 AND v.pivot_type IN ('HL', 'LH')
               ORDER BY v.pivot_type, jsonb_array_length(v.input_refs) DESC, v.publication_no DESC""",
            (row["instrument_id"], self.checkpoint.epoch_id, self.checkpoint.publication_no),
        )
        references = cursor.fetchall()
        if any(item["eligibility"] in {"ambiguous", "material", "removed"} and not item["superseded_by"]
               for item in references):
            return "reconciliation", "opposing_reference_unresolved"
        publisher = OpportunityPublisher(PivotJournal(self.ledger, cursor))
        if len(references) == 2 and all(
            item["eligibility"] == "armed" and not item["superseded_by"]
            and publisher._available_reference(self.checkpoint, item, scope["enabled_after"])
            for item in references
        ):
            return "verified_inactive", "both_references_verified"
        return "warming_up", "waiting_for_independent_prospective_references"

    def symbol(self, symbol: str, *, cursor=None, view=None) -> dict:
        symbol = normalize_symbol(symbol)
        with (self.ledger._read() if cursor is None else nullcontext(cursor)) as cursor:
            scope = self._scope(cursor)
            result = self._evaluations(cursor, scope, [symbol])[symbol]
            view = view or CanonicalReplay(self.ledger, symbol, self.checkpoint, _publication_cursor=cursor)
            instrument_id = result["canonical_instrument_id"]
            events = self._events(cursor, scope, [instrument_id] if instrument_id else [])
            history = self._history(cursor, scope, result["canonical_instrument_id"], events)
            active = result["current_opportunity"]
            if active:
                active.update(next(row for row in history if row["opportunity_id"] == active["opportunity_id"]))
            context = location(view)
            return {**result, "checkpoint": self.checkpoint.token, "seal_recorded_at": iso(scope["recorded_at"]),
                    "wall_clock_publication_verified": False, "current_ipda_location": context,
                    "mss_history": list(reversed(list(events.values()))), "opportunity_history": history}

    def _events(self, cursor, scope: dict, instrument_ids: list[str], *,
                tracker_window: tuple[datetime, datetime] | None = None) -> dict:
        start, end = tracker_window or (None, None)
        cursor.execute(
            """SELECT m.*, p.lifecycle_id, i.symbol, p.instrument_id, v.pivot_type,
                      v.midpoint, v.anchor_version_id, v.confirmation_version_id,
                      v.input_refs, v.detector_version, c.pivot_version_id, c.trigger_migration_id,
                      c.trigger_migration_version_id, c.previous_migration_version_id, s.recorded_at,
                      migration.payload->'native'->>'new_core_mrz_midpoint' AS migration_midpoint,
                      anchor.evidence_id AS anchor_evidence_id, anchor.occurred_at AS anchor_occurred_at,
                      confirmation.evidence_id AS confirmation_evidence_id,
                      confirmation.occurred_at AS confirmation_occurred_at
               FROM cel_mss m JOIN cel_pivot p USING (pivot_id) JOIN cel_epoch e USING (epoch_id)
               JOIN cel_instrument i ON i.instrument_id = p.instrument_id
               JOIN cel_publication s USING (epoch_id, publication_no)
               JOIN cel_pivot_consumption c ON c.pivot_id = m.pivot_id
               JOIN cel_version migration ON migration.version_id = c.trigger_migration_version_id
               JOIN cel_pivot_version v ON v.version_id = c.pivot_version_id
               JOIN cel_version anchor ON anchor.version_id = v.anchor_version_id
               JOIN cel_version confirmation ON confirmation.version_id = v.confirmation_version_id
               WHERE p.instrument_id = ANY(%(instruments)s::uuid[])
                     AND (%(start)s::timestamptz IS NULL OR m.occurred_at > %(start)s)
                     AND (%(end)s::timestamptz IS NULL OR m.occurred_at <= %(end)s) AND
                     (e.generation < %(generation)s OR
                         (m.epoch_id = %(epoch)s AND m.publication_no <= %(head)s))
               ORDER BY e.generation, m.publication_no""",
            {"instruments": instrument_ids, "start": start, "end": end, "epoch": self.checkpoint.epoch_id,
             "head": self.checkpoint.publication_no, "generation": scope["generation"]},
        )
        result = {}
        for row in cursor.fetchall():
            token = Checkpoint(row["epoch_id"], row["publication_no"]).token
            result[row["pivot_id"]] = {
                "mss_id": row["pivot_id"], "direction": row["direction"],
                "symbol": row["symbol"], "canonical_instrument_id": row["instrument_id"],
                "event_type": "BULLISH_MSS" if row["direction"] == "BUY" else "BEARISH_MSS",
                "occurred_at": iso(row["occurred_at"]), "seal_recorded_at": iso(row["recorded_at"]),
                "checkpoint": token, "lifecycle_id": row["lifecycle_id"],
                "formation_ipda_location": row["ipda_location"], "detector_version": row["detector_version"],
                "broken_reference": {
                    "pivot_id": row["pivot_id"], "type": row["pivot_type"], "midpoint": decimal_text(row["midpoint"]),
                    "pivot_version_id": row["pivot_version_id"], "anchor_version_id": row["anchor_version_id"],
                    "confirmation_version_id": row["confirmation_version_id"], "input_versions": row["input_refs"],
                    "anchor_evidence_id": row["anchor_evidence_id"], "anchor_occurred_at": iso(row["anchor_occurred_at"]),
                    "confirmation_evidence_id": row["confirmation_evidence_id"],
                    "confirmation_occurred_at": iso(row["confirmation_occurred_at"]),
                },
                "trigger_evidence": {"checkpoint": token, "evidence_id": row["trigger_migration_id"],
                                     "version_id": row["trigger_migration_version_id"]},
                "migration_midpoint": row["migration_midpoint"],
                "previous_migration_version_id": row["previous_migration_version_id"],
                "notification_enabled": False,
            }
        return result

    def _history(self, cursor, scope: dict, instrument_id: str | None, events: dict) -> list[dict]:
        cursor.execute(
            """SELECT o.*, p.recorded_at, v.evidence_id AS migration_id, v.occurred_at, v.payload
               FROM cel_opportunity_state o JOIN cel_epoch e USING (epoch_id)
               JOIN cel_publication p USING (epoch_id, publication_no)
               LEFT JOIN cel_version v ON v.version_id = o.migration_version_id
               WHERE o.instrument_id = %(instrument)s AND
                     (e.generation < %(generation)s OR
                         (o.epoch_id = %(epoch)s AND o.publication_no <= %(head)s))
               ORDER BY e.generation, o.publication_no""",
            {"instrument": instrument_id, "epoch": self.checkpoint.epoch_id,
             "head": self.checkpoint.publication_no, "generation": scope["generation"]},
        )
        histories = {}
        for row in cursor.fetchall():
            token = Checkpoint(row["epoch_id"], row["publication_no"]).token
            cause = {
                "action": row["action"], "reason": row["reason"], "checkpoint": token,
                "seal_recorded_at": iso(row["recorded_at"]), "occurred_at": iso(row["occurred_at"]),
                "migration_evidence": {
                    "checkpoint": token, "evidence_id": row["migration_id"], "version_id": row["migration_version_id"],
                    "midpoint": row["payload"]["native"]["new_core_mrz_midpoint"],
                } if row["migration_id"] else None,
            }
            if row["action"] == "formed":
                formation = events[row["formation_id"]]
                histories[row["formation_id"]] = {
                    "opportunity_id": row["formation_id"], "direction": formation["direction"],
                    "formation": formation, "transitions": [], "latest_refresh": None,
                    "superseded_by": None, "closure": None, "reconciliation": None,
                }
                if row["prior_formation_id"]:
                    old = histories[row["prior_formation_id"]]
                    old["superseded_by"] = row["formation_id"]
                    if row["reason"] == "opposing_mss":
                        old.update(status="replaced", closure=cause)
                    else:
                        if not old["reconciliation"]:
                            old["reconciliation"] = {"reason": "prior_epoch_not_verified"}
                        old["status"] = "superseded_unresolved"
            lifecycle = histories[row["formation_id"]]
            lifecycle["active_reference"] = events[row["reference_id"]]["broken_reference"]
            lifecycle["transitions"].append(cause)
            action = row["action"]
            if action in {"formed", "refreshed"}:
                lifecycle["status"] = "verified_active"
                if action == "refreshed":
                    lifecycle["latest_refresh"] = events[row["reference_id"]]
            elif action == "reconciliation":
                lifecycle.update(status="reconciliation", reconciliation=cause)
            else:
                lifecycle.update(status="invalidated", closure=cause)
        as_of = scope["now"] if self.live and scope["at_current_head"] else scope["recorded_at"]
        for lifecycle in histories.values():
            formation = lifecycle["formation"]
            if lifecycle["status"] == "verified_active" and not formation["checkpoint"].startswith(self.checkpoint.epoch_id + ":"):
                lifecycle.update(status="reconciliation", reconciliation={"reason": "prior_epoch_not_verified"})
            closing = lifecycle["closure"] or lifecycle["reconciliation"]
            end = closing.get("seal_recorded_at") if closing else None
            if end:
                as_evaluated = datetime.fromisoformat(end)
            else:
                as_evaluated = as_of
            reference = lifecycle["latest_refresh"] or formation
            lifecycle["age_seconds"] = max(0, int((as_evaluated - datetime.fromisoformat(formation["occurred_at"])).total_seconds())) if as_evaluated else None
            lifecycle["seconds_since_latest_refresh"] = (
                max(0, int((as_evaluated - datetime.fromisoformat(reference["occurred_at"])).total_seconds()))
                if as_evaluated and lifecycle["latest_refresh"] else None
            )
            lifecycle["age_basis"] = "event_occurrence"
        return list(reversed(list(histories.values())))

    def groups(self, *, radar_window: str | None = None, radar_as_of: datetime | None = None) -> dict:
        with self.ledger._read() as cursor:
            scope = self._scope(cursor)
            cursor.execute("SELECT id, name, member_symbols, updated_at FROM saved_symbol_groups ORDER BY id")
            groups = cursor.fetchall()
            members = {normalize_symbol(symbol) for group in groups for symbol in group["member_symbols"]}
            evaluations = self._evaluations(cursor, scope, sorted(members))
            rows = []
            distinct = {"BUY": set(), "SELL": set()}
            for group in groups:
                selected = list(dict.fromkeys(normalize_symbol(symbol) for symbol in group["member_symbols"]))
                contributors = {"BUY": [], "SELL": []}
                coverage = {key: 0 for key in ("verified_active", "verified_inactive", "warming_up",
                                                "unavailable", "reconciliation")}
                for symbol in selected:
                    evaluation = evaluations[symbol]
                    coverage[evaluation["coverage"]["status"]] += 1
                    if item := evaluation["current_opportunity"]:
                        contributors[item["direction"]].append({"symbol": symbol, **item})
                        distinct[item["direction"]].add(evaluation["canonical_instrument_id"])
                verified = coverage["verified_active"] + coverage["verified_inactive"]
                rows.append({
                    "group_id": group["id"], "name": group["name"], "member_count": len(selected),
                    "membership_updated_at": iso(group["updated_at"]),
                    "coverage": coverage, "qualifying_members": contributors,
                    "evaluation": [evaluations[symbol] for symbol in selected],
                    "breadth": {direction: {"verified_count": len(items), "denominator": len(selected),
                                             "coverage_complete": verified == len(selected)}
                                for direction, items in contributors.items()},
                })
            result = {
                "checkpoint": self.checkpoint.token, "seal_recorded_at": iso(scope["recorded_at"]),
                "wall_clock_publication_verified": False,
                "membership_basis": "current_saved_groups",
                "buy_groups": sum(bool(row["qualifying_members"]["BUY"]) for row in rows),
                "sell_groups": sum(bool(row["qualifying_members"]["SELL"]) for row in rows),
                "buy_unique_symbols": len(distinct["BUY"]), "sell_unique_symbols": len(distinct["SELL"]),
                "coverage_complete": all(item["coverage"]["status"] in {"verified_active", "verified_inactive"}
                                         for item in evaluations.values()),
                "groups": rows,
            }
            if radar_window:
                self._attach_radar(cursor, scope, result, evaluations, radar_window, radar_as_of or scope["now"])
            return result

    @staticmethod
    def _compact_event(event: dict) -> dict:
        return {
            "mss_id": event["mss_id"], "symbol": event["symbol"], "direction": event["direction"],
            "canonical_instrument_id": event["canonical_instrument_id"], "event_type": event["event_type"],
            "occurred_at": event["occurred_at"], "seal_recorded_at": event["seal_recorded_at"],
            "trigger_evidence": event["trigger_evidence"], "migration_midpoint": event["migration_midpoint"],
            "pivot_type": event["broken_reference"]["type"], "pivot_midpoint": event["broken_reference"]["midpoint"],
            "formation_ipda_location": event["formation_ipda_location"],
        }

    def _attach_radar(self, cursor, scope: dict, result: dict, evaluations: dict,
                      window: str, as_of: datetime) -> None:
        ids = [entry["canonical_instrument_id"] for entry in evaluations.values() if entry["canonical_instrument_id"]]
        start = as_of - LOCATION_HISTORY_WINDOWS[window]
        tracker_events = self._events(cursor, scope, ids, tracker_window=(start, as_of))
        membership = {}
        for row in result["groups"]:
            for entry in row["evaluation"]:
                membership.setdefault(entry["symbol"], []).append({"id": row["group_id"], "name": row["name"]})

        profiles = {}
        reconciliations = {}
        unique = {"BUY": [], "SELL": []}
        for symbol, entry in evaluations.items():
            active = entry["current_opportunity"]
            affected_id = entry["reconciliation_opportunity_id"]
            if not active and not affected_id:
                continue
            events = self._events(cursor, scope, [entry["canonical_instrument_id"]])
            history = self._history(cursor, scope, entry["canonical_instrument_id"], events)
            if affected_id:
                held = next(item for item in history if item["opportunity_id"] == affected_id)
                reconciliations[symbol] = {"symbol": symbol, "formation": self._compact_event(held["formation"])}
            if active:
                current = next(item for item in history if item["opportunity_id"] == active["opportunity_id"])
                view = CanonicalReplay(self.ledger, symbol, self.checkpoint, _publication_cursor=cursor)
                profile = {
                    "symbol": symbol, **active, "canonical_instrument_id": entry["canonical_instrument_id"],
                    "current_ipda_location": location(view),
                    "formation": self._compact_event(current["formation"]),
                    "latest_refresh": self._compact_event(current["latest_refresh"]) if current["latest_refresh"] else None,
                    "age_seconds": current["age_seconds"], "groups": membership[symbol],
                    "unresolved_history": [
                        self._compact_event(item["formation"]) for item in history
                        if item["status"] == "superseded_unresolved"
                    ],
                }
                profiles[symbol] = profile
                unique[active["direction"]].append(profile)

        counts = {status: 0 for status in ("verified_active", "verified_inactive", "warming_up",
                                          "unavailable", "reconciliation")}
        for row in evaluations.values():
            counts[row["coverage"]["status"]] += 1
        for row in result["groups"]:
            for direction, members in row["qualifying_members"].items():
                row["qualifying_members"][direction] = [profiles[item["symbol"]] for item in members]
                breadth = row["breadth"][direction]
                breadth["percentage"] = (2 * 100 * breadth["verified_count"] + breadth["denominator"]) // (
                    2 * breadth["denominator"]
                ) if breadth["denominator"] else None
            row["reconciliation"] = [reconciliations[item["symbol"]] for item in row["evaluation"]
                                     if item["symbol"] in reconciliations]

        records = [
            {**self._compact_event(event), "groups": membership[event["symbol"]],
             "group_ids": [str(group["id"]) for group in membership[event["symbol"]]]}
            for event in sorted(tracker_events.values(), key=lambda row: (row["occurred_at"], row["mss_id"]), reverse=True)
        ]
        group_counts = {}
        for row in result["groups"]:
            count = sum(str(row["group_id"]) in record["group_ids"] for record in records)
            verified = row["coverage"]["verified_active"] + row["coverage"]["verified_inactive"]
            group_counts[str(row["group_id"])] = count if count or verified else None
        result.update(
            coverage=counts, unique_symbols=unique, reconciliation=list(reconciliations.values()),
            tracker={
                "window": window, "comparison_at": iso(start), "as_of": iso(as_of), "checkpoint": self.checkpoint.token,
                "count": len(records) if any(count is not None for count in group_counts.values()) else None,
                "groups": group_counts, "records": records,
            },
        )
