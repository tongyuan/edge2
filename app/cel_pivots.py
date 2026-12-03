"""Confirmed pivot lineage and the shared first-crossing check within CEL."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from psycopg2.extras import Json, RealDictCursor

from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_replay import CanonicalReplay, _ref
from app.structural_intelligence import _compare
from app.validation import normalize_symbol


@dataclass(frozen=True)
class PivotConsumptionWitness:
    """Explicit transaction witness for the Stage 1C-R consumption gate."""

    pivot_id: str
    pivot_version_id: str
    trigger_migration_version_id: str


class IneligibleCrossing(ValueError):
    """The sealed inputs do not describe an eligible first crossing."""


def _identity(*components: str) -> str:
    return str(uuid5(NAMESPACE_URL, "edge-cel/pivot/" + "/".join(components)))


def _forward_migration(row: dict) -> bool:
    evidence = row["evidence"]
    return (
        row["event_type"] == "MRZ_MIGRATED"
        and evidence["verification"] == "prospective"
        and evidence["capture_origin"] == "forward"
        and evidence["effect"] == "assert"
        and evidence["operation_key"] == f"observation:{row['trigger_event_id']}"
    )


class PivotJournal:
    def __init__(self, ledger: CanonicalEvidenceLedger, cursor: RealDictCursor):
        self.ledger = ledger
        self.cursor = cursor

    @staticmethod
    def consumption_checkpoint(cursor: RealDictCursor, witness: PivotConsumptionWitness) -> Checkpoint | None:
        cursor.execute(
            "SELECT * FROM cel_pivot_consumption WHERE pivot_id = %s OR trigger_migration_version_id = %s",
            (witness.pivot_id, witness.trigger_migration_version_id),
        )
        previous = cursor.fetchall()
        if not previous:
            return None
        if len(previous) == 1:
            row = previous[0]
            if (
                row["pivot_id"] == witness.pivot_id
                and row["pivot_version_id"] == witness.pivot_version_id
                and row["trigger_migration_version_id"] == witness.trigger_migration_version_id
            ):
                return Checkpoint(row["epoch_id"], row["publication_no"])
        raise ValueError("Pivot or triggering migration has already been consumed")

    @staticmethod
    def read(ledger: CanonicalEvidenceLedger, checkpoint: Checkpoint, symbol: str, *, history: bool = False) -> dict:
        """Return published pivot versions and consumption visible at the same seal."""
        with ledger._read() as cursor:
            ledger._require_checkpoint(cursor, checkpoint)
            cursor.execute(
                """SELECT pv.*, p.anchor_id, p.family, p.lifecycle_id, p.instrument_id,
                          CASE WHEN consumed_epoch.generation < current_epoch.generation OR
                                    (c.epoch_id = pv.epoch_id AND c.publication_no <= %(publication)s)
                               THEN to_jsonb(c) END AS consumption
                   FROM cel_pivot_version pv JOIN cel_pivot p USING (pivot_id)
                   JOIN cel_instrument i USING (instrument_id)
                   JOIN cel_epoch current_epoch ON current_epoch.epoch_id = pv.epoch_id
                   LEFT JOIN cel_pivot_consumption c USING (pivot_id)
                   LEFT JOIN cel_epoch consumed_epoch ON consumed_epoch.epoch_id = c.epoch_id
                   WHERE pv.epoch_id = %(epoch)s AND pv.publication_no <= %(publication)s
                     AND i.symbol = %(symbol)s
                   ORDER BY pv.publication_no, pv.pivot_id""",
                {"epoch": checkpoint.epoch_id, "publication": checkpoint.publication_no,
                 "symbol": normalize_symbol(symbol)},
            )
            versions = [dict(row) for row in cursor.fetchall()]
            latest = {version["pivot_id"]: version for version in versions}
            return {
                "checkpoint": checkpoint.token,
                "coverage": "published" if latest else "unavailable",
                "pivots": versions if history else list(latest.values()),
            }

    def publish(self, checkpoint: Checkpoint, capture_id: str, enabled_after: int,
                witness: PivotConsumptionWitness | None, *, mss_after: int | None = None) -> None:
        self.cursor.execute(
            """SELECT DISTINCT i.instrument_id, i.symbol
               FROM cel_revision r JOIN cel_instrument i USING (instrument_id)
               JOIN cel_version v USING (epoch_id, instrument_id, revision_no)
               JOIN cel_evidence e USING (evidence_id)
               WHERE r.capture_id = %s AND e.kind IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
               ORDER BY i.symbol""",
            (capture_id,),
        )
        instruments = self.cursor.fetchall()
        if witness:
            self._consume(checkpoint, instruments, witness)
        for instrument in instruments:
            symbol, instrument_id = instrument["symbol"], instrument["instrument_id"]
            if mss_after is None:
                self._project(checkpoint, symbol, instrument_id, enabled_after)
            else:
                from app.cel_opportunities import OpportunityPublisher

                prior = Checkpoint(checkpoint.epoch_id, checkpoint.publication_no - 1)
                before, current = self._view(prior, symbol), self._view(checkpoint, symbol)
                known = self._latest(instrument_id)
                self._project(checkpoint, symbol, instrument_id, max(enabled_after, mss_after),
                              view=current, known=known, before=before)
                OpportunityPublisher(self).publish(
                    checkpoint, instrument_id, before, current, known, mss_after,
                )

    def _view(self, checkpoint: Checkpoint, symbol: str) -> CanonicalReplay:
        return CanonicalReplay(self.ledger, symbol, checkpoint, _publication_cursor=self.cursor)

    def _latest(self, instrument_id: str) -> dict:
        self.cursor.execute(
            """SELECT DISTINCT ON (v.pivot_id) v.*, p.lifecycle_id, p.anchor_id, p.family
               FROM cel_pivot_version v JOIN cel_pivot p USING (pivot_id)
               JOIN cel_epoch e ON e.epoch_id = v.epoch_id
               WHERE p.instrument_id = %s
               ORDER BY v.pivot_id, e.generation DESC, v.publication_no DESC""",
            (instrument_id,),
        )
        return {row["pivot_id"]: dict(row) for row in self.cursor.fetchall()}

    def _project(self, checkpoint: Checkpoint, symbol: str, instrument_id: str, enabled_after: int,
                 *, view: CanonicalReplay | None = None, known: dict | None = None,
                 before: CanonicalReplay | None = None) -> None:
        view = view if view is not None else self._view(checkpoint, symbol)
        known = known if known is not None else self._latest(instrument_id)
        drafts = {}
        new_armed = {}
        prior_versions = None
        for pivot in view.intelligence()["pivots"]:
            ref = pivot["pivot_logical_ref"]
            anchor = view.rows[view.positions[ref["state_id"]]]
            confirmation = view.rows[view.positions[pivot["confirmation_event_key"]]]
            pivot_id = _identity(instrument_id, ref["lifecycle_id"], ref["state_id"], ref["family"])
            old = known.get(pivot_id)
            # Journal opposing references and later reclassifications of those references.
            if pivot["type"] not in {"LH", "HL"} and old is None:
                continue
            version = {
                "pivot_id": pivot_id, "anchor_id": ref["state_id"], "family": ref["family"],
                "lifecycle_id": ref["lifecycle_id"], "pivot_type": pivot["type"],
                "midpoint": Decimal(pivot["midpoint"]), "anchor_version_id": anchor["evidence"]["version_id"],
                "confirmation_version_id": confirmation["evidence"]["version_id"],
                "input_refs": [_ref(row) for row in view.state_refs[:view.positions[pivot["confirmation_event_key"]] + 1]],
                "detector_version": pivot["detector_version"], "superseded_by": old["superseded_by"] if old else None,
            }
            if old:
                self._classify_correction(version, old, pivot["verification"])
            elif (
                pivot["verification"] == "verified_inputs"
                and all(view.rows[view.positions[key]]["activation_event_key"] == ref["lifecycle_id"]
                        for key in pivot["supporting_event_ids"])
                and _forward_migration(anchor) and _forward_migration(confirmation)
                and enabled_after < anchor["evidence"]["publication_no"] < checkpoint.publication_no
                and confirmation["evidence"]["publication_no"] == checkpoint.publication_no
                and confirmation is view.rows[-1]
            ):
                if prior_versions is None:
                    prior = Checkpoint(checkpoint.epoch_id, checkpoint.publication_no - 1)
                    prior_view = before if before is not None else self._view(prior, symbol)
                    prior_versions = [item["version_id"] for item in prior_view.state_refs]
                if prior_versions == [item["version_id"] for item in view.state_refs[:-1]]:
                    version.update(eligibility="armed", reason="prospective_confirmation")
                    new_armed[(ref["lifecycle_id"], pivot["type"])] = pivot_id
                else:
                    version.update(eligibility="ambiguous", reason="confirmation_revises_prior_history")
            elif confirmation["evidence"]["capture_origin"] in {"late", "reconcile"} or anchor["evidence"]["capture_origin"] in {"late", "reconcile"}:
                version.update(eligibility="ambiguous", reason="no_authoritative_replacement_lineage")
            else:
                version.update(eligibility="withheld", reason="prior_or_partial_confirmation")
            drafts[pivot_id] = version

        for pivot_id, old in known.items():
            if pivot_id not in drafts and old["eligibility"] != "removed":
                drafts[pivot_id] = {
                    **old, "eligibility": "removed", "reason": "confirmed_reference_no_longer_visible",
                }
        for pivot_id, version in drafts.items():
            old = known.get(pivot_id)
            successor = new_armed.get((version["lifecycle_id"], version["pivot_type"]))
            if old and successor and successor != pivot_id and not version["superseded_by"]:
                version["superseded_by"] = successor
            # Register and publish drafts in separate passes so supersession FKs
            # can reference a new identity from the same seal.
            if old is None:
                self.cursor.execute(
                    "INSERT INTO cel_pivot VALUES (%s, %s, %s, %s, %s)",
                    (pivot_id, instrument_id, version["lifecycle_id"], version["anchor_id"], version["family"]),
                )
        for pivot_id, version in drafts.items():
            self._write_version(checkpoint, version, known.get(pivot_id))

    @staticmethod
    def _classify_correction(version: dict, old: dict, verification: str) -> None:
        def logical_prefix(row: dict) -> list[str]:
            return [ref["evidence_id"] for ref in row["input_refs"]]

        if (
            old["eligibility"] == "removed" or version["pivot_type"] != old["pivot_type"]
            or version["midpoint"] != old["midpoint"] or logical_prefix(old) != logical_prefix(version)
        ):
            version.update(eligibility="material", reason="structural_reference_changed")
        elif verification != "verified_inputs" and old["eligibility"] == "armed":
            version.update(eligibility="withheld", reason="prior_or_partial_confirmation")
        elif old["eligibility"] == "armed" and old["input_refs"] != version["input_refs"]:
            version.update(eligibility="armed", reason="same_logical_anchor_and_confirmation_lineage")
        else:
            version.update(eligibility=old["eligibility"], reason=old["reason"])

    def _write_version(self, checkpoint: Checkpoint, version: dict, old: dict | None) -> None:
        keys = (
            "anchor_version_id", "confirmation_version_id", "pivot_type", "midpoint", "input_refs",
            "detector_version", "eligibility", "reason", "superseded_by",
        )
        if old is not None and all(old[key] == version[key] for key in keys):
            return
        self.cursor.execute(
            """INSERT INTO cel_pivot_version (
                   version_id, pivot_id, epoch_id, publication_no, previous_version_id,
                   anchor_version_id, confirmation_version_id, pivot_type, midpoint,
                   input_refs, detector_version, eligibility, reason, superseded_by
               ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (_identity(version["pivot_id"], checkpoint.token), version["pivot_id"],
             checkpoint.epoch_id, checkpoint.publication_no, old["version_id"] if old else None,
             *(Json(version[key]) if key == "input_refs" else version[key] for key in keys)),
        )

    def _consume(self, checkpoint: Checkpoint, instruments: list, witness: PivotConsumptionWitness) -> None:
        """Verify one supplied first-cross witness without choosing or emitting any event."""
        self.cursor.execute(
            "SELECT instrument_id FROM cel_pivot WHERE pivot_id = %s", (witness.pivot_id,),
        )
        identity = self.cursor.fetchone()
        instrument = next((row for row in instruments if row["instrument_id"] == identity["instrument_id"]), None) if identity else None
        if instrument is None:
            raise ValueError("The pending capture does not publish a migration for this pivot")
        symbol = instrument["symbol"]
        prior = Checkpoint(checkpoint.epoch_id, checkpoint.publication_no - 1)
        before = self._view(prior, symbol)
        current = self._view(checkpoint, symbol)
        pivot = self._latest(instrument["instrument_id"]).get(witness.pivot_id)
        pair = self.forward_pair(checkpoint, before, current)
        if pair is None or pair[1]["evidence"]["version_id"] != witness.trigger_migration_version_id:
            raise IneligibleCrossing("Consumption requires a genuinely new, exactly linked migration")
        self.prove_crossing(before, pair, pivot, witness.pivot_version_id)
        self.record_consumption(checkpoint, pivot, pair)

    @staticmethod
    def forward_pair(checkpoint: Checkpoint, before: CanonicalReplay, current: CanonicalReplay) -> tuple[dict, dict] | None:
        if not current.rows or not before.rows:
            return None
        previous, trigger = before.rows[-1], current.rows[-1]
        if (
            _forward_migration(trigger)
            and trigger["evidence"]["publication_no"] == checkpoint.publication_no
            and trigger["activation_event_key"] == previous["activation_event_key"]
            and current.state_refs[:-1] == before.state_refs
            and any(edge["role"] == "previous_state" and edge["support_version_id"] == previous["evidence"]["version_id"]
                    for edge in trigger["evidence"]["supporting_evidence"])
        ):
            return previous, trigger
        return None

    @staticmethod
    def opposing_references(before: CanonicalReplay, lifecycle_id: str) -> dict:
        return {item["type"]: item for item in before.intelligence()["pivots"]
                if item["type"] in {"HL", "LH"} and item["pivot_logical_ref"]["lifecycle_id"] == lifecycle_id}

    @staticmethod
    def prove_crossing(before: CanonicalReplay, pair: tuple[dict, dict], pivot: dict | None,
                       version_id: str, *, references: dict | None = None, enabled_after: int = 0) -> None:
        prior = before.checkpoint
        previous, trigger = pair
        if (
            not pivot or pivot["version_id"] != version_id
            or previous["event_type"] != "MRZ_MIGRATED"
            or pivot["epoch_id"] != prior.epoch_id or pivot["publication_no"] > prior.publication_no
            or pivot["eligibility"] != "armed" or pivot["superseded_by"]
            or pivot["lifecycle_id"] != previous["activation_event_key"]
        ):
            raise IneligibleCrossing("The requested pivot was not eligible at the prior seal")
        if references is None:
            references = PivotJournal.opposing_references(before, pivot["lifecycle_id"])
        reference = references.get(pivot["pivot_type"])
        if reference is None or reference["pivot_event_key"] != pivot["anchor_id"]:
            raise IneligibleCrossing("The requested pivot is not the latest confirmed opposing reference")
        anchor = before.rows[before.positions[pivot["anchor_id"]]]
        confirmation = before.lookup[reference["confirmation_event_key"]]
        if min(anchor["evidence"]["publication_no"], confirmation["publication_no"]) <= enabled_after:
            raise IneligibleCrossing("The anchor or confirmation predates the integration boundary")
        direction = 1 if pivot["pivot_type"] == "LH" else -1

        def side(row: dict) -> int:
            return _compare(Decimal(row["new_core_mrz_midpoint"]), pivot["midpoint"],
                            max(row["instrument_tick"], anchor["instrument_tick"]))

        movement = Decimal(trigger["new_core_mrz_midpoint"]) - Decimal(previous["new_core_mrz_midpoint"])
        if movement * direction <= 0 or side(previous) == direction or side(trigger) != direction:
            raise IneligibleCrossing("The migration does not establish a first crossing")
        confirmation_index = before.positions[reference["confirmation_event_key"]]
        if any(side(row) == direction for row in before.rows[confirmation_index + 1:]):
            raise IneligibleCrossing("The reference already crossed in published migration history")

    def record_consumption(self, checkpoint: Checkpoint, pivot: dict, pair: tuple[dict, dict]) -> None:
        previous, trigger = pair
        self.cursor.execute(
            """INSERT INTO cel_pivot_consumption (
                   pivot_id, pivot_version_id, epoch_id, publication_no,
                   previous_migration_version_id, trigger_migration_id, trigger_migration_version_id
               ) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (pivot["pivot_id"], pivot["version_id"], checkpoint.epoch_id, checkpoint.publication_no,
             previous["evidence"]["version_id"], trigger["evidence"]["evidence_id"], trigger["evidence"]["version_id"]),
        )
