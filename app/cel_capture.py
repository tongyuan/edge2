"""Capture existing canonical output inside the source writer's transaction."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from psycopg2.extras import Json, RealDictCursor

from app.domain import Observation, ReplayResult


GATE = (4542548, 2)
PRODUCER_VERSION = "edge-mrz.capture.v1"


class CelIntegrityError(RuntimeError):
    """The canonical write or evidence read could not be verified."""


@dataclass(frozen=True)
class Capture:
    epoch_id: str
    capture_id: str
    origin: str


def writer_epoch(cursor: RealDictCursor, symbol: str | None = None) -> str | None:
    cursor.execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", GATE)
    cursor.execute(
        """SELECT e.epoch_id FROM cel_epoch e WHERE active AND NOT EXISTS (
               SELECT 1 FROM cel_epoch_exclusion x WHERE x.epoch_id = e.epoch_id AND x.symbol = %s
           )""",
        (symbol,),
    )
    row = cursor.fetchone()
    return row["epoch_id"] if row else None


def open_capture(cursor: RealDictCursor, epoch_id: str, origin: str, key: str) -> Capture:
    capture = Capture(epoch_id, str(uuid4()), origin)
    cursor.execute(
        "INSERT INTO cel_capture (capture_id, epoch_id, origin, operation_key) VALUES (%s, %s, %s, %s)",
        (capture.capture_id, epoch_id, origin, key),
    )
    return capture


def _json_default(value: Any) -> str:
    if isinstance(value, Decimal):
        # Do not round high-precision prices through JSON floating point.
        fixed = format(value, "f")
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    raise TypeError(f"Unexpected CEL payload value: {type(value).__name__}")


def json_text(value: Any) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return sha256(json_text(value).encode()).hexdigest()


def projection(cursor: RealDictCursor, symbol: str) -> tuple[list[dict], str]:
    cursor.execute("SELECT * FROM mrz_events WHERE symbol = %s ORDER BY sequence", (symbol,))
    rows = [dict(row) for row in cursor.fetchall()]
    cursor.execute("SELECT * FROM active_mrz WHERE symbol = %s", (symbol,))
    active = cursor.fetchone()
    material_rows = [{k: v for k, v in row.items() if k not in {"id", "created_at"}} for row in rows]
    material_active = {k: v for k, v in active.items() if k != "updated_at"} if active else None
    return rows, digest([material_rows, material_active])


def input_digest(observations: Sequence[Observation]) -> str:
    return digest([observation.event_id for observation in sorted(observations, key=lambda item: item.order_key)])


def _instrument(cursor: RealDictCursor, symbol: str, observations: Sequence[Observation]) -> str:
    # The Pine emitter's qualified event IDs start with provider:ticker|version.
    qualified = {item.event_id.split("|", 1)[0] for item in observations
                 if "|4.3|" in item.event_id and ":" in item.event_id.split("|", 1)[0]}
    if len(qualified) > 1:
        raise CelIntegrityError(f"Ambiguous canonical instrument origin for {symbol}")
    cursor.execute(
        "INSERT INTO cel_instrument (instrument_id, symbol) VALUES (%s, %s) ON CONFLICT (symbol) DO NOTHING",
        (str(uuid4()), symbol),
    )
    cursor.execute("SELECT instrument_id FROM cel_instrument WHERE symbol = %s", (symbol,))
    return cursor.fetchone()["instrument_id"]


def _evidence_id(cursor: RealDictCursor, instrument: str, kind: str, origin_key: str) -> str:
    cursor.execute(
        """INSERT INTO cel_evidence (evidence_id, instrument_id, kind, origin_key)
           VALUES (%s, %s, %s, %s) ON CONFLICT (kind, origin_key) DO NOTHING""",
        (str(uuid4()), instrument, kind, origin_key),
    )
    cursor.execute(
        "SELECT evidence_id, instrument_id FROM cel_evidence WHERE kind = %s AND origin_key = %s",
        (kind, origin_key),
    )
    row = cursor.fetchone()
    if row["instrument_id"] != instrument:
        raise CelIntegrityError(f"Native {kind} origin belongs to another instrument")
    return row["evidence_id"]


def _observations(cursor: RealDictCursor, capture: Capture, instrument: str, revision: int,
                  observations: Sequence[Observation], accepted_observation_ids: set[str],
                  check_budget: Callable[[], None] | None) -> dict[str, str]:
    cursor.execute(
        """SELECT e.evidence_id, v.observation_event_id, v.version_id, v.digest, v.epoch_id
           FROM cel_evidence e JOIN cel_version v USING (evidence_id)
           WHERE e.instrument_id = %s AND e.kind = 'OBSERVATION'""",
        (instrument,),
    )
    known = {row["observation_event_id"]: row for row in cursor.fetchall()}
    versions = {}
    for item in observations:
        if check_budget:
            check_budget()
        source = known.get(item.event_id)
        if source and capture.origin != "baseline":
            versions[item.event_id] = source["version_id"]
            continue
        fingerprint = digest(asdict(item))
        if source:
            if source["digest"] != fingerprint:
                raise CelIntegrityError(f"Canonical observation differs from pinned version: {item.event_id}")
            cursor.execute(
                """INSERT INTO cel_baseline_ref (epoch_id, instrument_id, revision_no, evidence_id, version_id)
                   VALUES (%s, %s, 1, %s, %s)""",
                (capture.epoch_id, instrument, source["evidence_id"], source["version_id"]),
            )
            versions[item.event_id] = source["version_id"]
            continue
        if capture.origin != "baseline" and item.event_id not in accepted_observation_ids:
            raise CelIntegrityError(f"Missing captured source observation: {item.event_id}")
        evidence = _evidence_id(cursor, instrument, "OBSERVATION", item.event_id)
        version = str(uuid4())
        cursor.execute(
            """INSERT INTO cel_version (version_id, evidence_id, instrument_id, epoch_id, revision_no,
                     effect, verification, occurred_at, producer_version, digest, observation_event_id)
               VALUES (%s, %s, %s, %s, %s, 'assert', %s, %s, %s, %s, %s)""",
            (version, evidence, instrument, capture.epoch_id, revision,
             "baseline" if capture.origin == "baseline" else "prospective", item.observed_at,
             f"edge-observation/{item.schema_version}", fingerprint, item.event_id),
        )
        versions[item.event_id] = version
    return versions


def _state_versions(cursor: RealDictCursor, instrument: str) -> dict[str, dict]:
    cursor.execute(
        """SELECT DISTINCT ON (v.evidence_id) v.*, e.origin_key
           FROM cel_version v JOIN cel_evidence e USING (evidence_id) JOIN cel_epoch p USING (epoch_id)
           WHERE v.instrument_id = %s AND e.kind <> 'OBSERVATION'
           ORDER BY v.evidence_id, p.generation DESC, v.revision_no DESC""",
        (instrument,),
    )
    return {row["evidence_id"]: dict(row) for row in cursor.fetchall()}


def _write_state(cursor: RealDictCursor, capture: Capture, instrument: str, revision: int,
                 evidence: str, lifecycle: str, previous: Mapping | None, occurred_at: datetime,
                 payload: dict, supports: list[tuple[str, int, str]], verification: str,
                 *, retract: bool = False) -> tuple[str, str]:
    fingerprint = digest([payload, supports, lifecycle, PRODUCER_VERSION])
    if previous and previous["effect"] != "retract" and not retract and previous["digest"] == fingerprint:
        if previous["epoch_id"] == capture.epoch_id:
            return previous["version_id"], previous["verification"]
        cursor.execute(
            "SELECT 1 FROM cel_baseline_ref WHERE epoch_id=%s AND evidence_id=%s AND version_id=%s",
            (capture.epoch_id, evidence, previous["version_id"]),
        )
        if cursor.fetchone() is not None:
            return previous["version_id"], previous["verification"]
    effect = "assert"
    if previous:
        effect = "retract" if retract else "reinstate" if previous["effect"] == "retract" else "revise"
    version = str(uuid4())
    cursor.execute(
        """INSERT INTO cel_version (version_id, evidence_id, instrument_id, epoch_id, revision_no,
               parent_version_id, lifecycle_id, effect, verification, occurred_at, producer_version, digest, payload)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (version, evidence, instrument, capture.epoch_id, revision,
         previous["version_id"] if previous else None, lifecycle, effect, verification,
         occurred_at, PRODUCER_VERSION, fingerprint, Json(payload, dumps=json_text)),
    )
    for role, ordinal, support in supports:
        cursor.execute("INSERT INTO cel_support VALUES (%s, %s, %s, %s)", (version, role, ordinal, support))
    return version, verification


def capture_revision(cursor: RealDictCursor, capture: Capture, symbol: str,
                     observations: Sequence[Observation], replay: ReplayResult,
                     promotion: Mapping | None, *, accepted_observation_id: str | None = None,
                     recovered_observation_ids: tuple[str, ...] = (),
                     retain_structural_baseline: bool = False,
                     check_budget: Callable[[], None] | None = None) -> None:
    baseline = capture.origin == "baseline"
    instrument = _instrument(cursor, symbol, observations)
    rows, projection_hash = projection(cursor, symbol)
    previous_states = _state_versions(cursor, instrument)
    cursor.execute("SELECT max(revision_no) AS prior FROM cel_revision WHERE epoch_id = %s AND instrument_id = %s",
                   (capture.epoch_id, instrument))
    prior = cursor.fetchone()["prior"]
    revision = prior + 1 if prior else 1
    partial = rows and (baseline or any(item["verification"] == "partial" and item["effect"] != "retract"
                                      for item in previous_states.values()))
    cursor.execute(
        """INSERT INTO cel_revision (epoch_id, instrument_id, revision_no, prior_revision,
               capture_id, input_digest, projection_digest, coverage) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (capture.epoch_id, instrument, revision, prior, capture.capture_id, input_digest(observations),
         projection_hash, "partial" if partial else "complete"),
    )
    accepted = set(recovered_observation_ids)
    if accepted_observation_id:
        accepted.add(accepted_observation_id)
    obs = _observations(cursor, capture, instrument, revision, observations, accepted, check_budget)
    transitions = {item.event_key: item for item in replay.transitions}
    previous_version = previous_status = lifecycle = None
    seen = set()
    for row in rows:
        if check_budget:
            check_budget()
        kind = row["event_type"]
        if kind == "ROUTE_CHANGED":
            continue
        trigger = row["trigger_event_id"]
        promoted = kind == "MRZ_ACTIVATED" and row["activation_source"] == "OPERATOR_PROMOTED"
        if promoted and not promotion:
            raise CelIntegrityError(f"Missing operator promotion origin for {symbol}")
        key = json_text([symbol, "promotion" if promoted else "trigger",
                         promotion["promotion_key"] if promoted else trigger])
        evidence = _evidence_id(cursor, instrument, kind, key)
        previous = previous_states.get(evidence)
        if evidence in seen:
            raise CelIntegrityError(f"Multiple canonical MRZ states for one origin: {key}")
        seen.add(evidence)
        supports = [("trigger", 0, obs[trigger])] if trigger in obs else []
        if kind == "MRZ_ACTIVATED":
            lifecycle = evidence
            previous_version = previous_status = None
        elif previous_version:
            supports.append(("previous_state", 0, previous_version))
        elif not baseline:
            raise CelIntegrityError(f"Missing canonical MRZ predecessor for {key}")
        lifecycle = lifecycle or evidence
        if previous and previous["lifecycle_id"] != lifecycle:
            raise CelIntegrityError(f"Unresolved cross-lifecycle MRZ change for {key}")

        if baseline and retain_structural_baseline:
            native = {k: v for k, v in row.items() if k not in {"id", "created_at", "sequence", "event_key"}}
            if (not previous or previous["effect"] == "retract"
                    or digest(previous["payload"]["native"]) != digest(native)):
                raise CelIntegrityError(f"Recovery baseline cannot re-admit the original MRZ witness for {key}")
            cursor.execute(
                """INSERT INTO cel_baseline_ref (epoch_id,instrument_id,revision_no,evidence_id,version_id)
                   VALUES (%s,%s,1,%s,%s)""",
                (capture.epoch_id, instrument, evidence, previous["version_id"]),
            )
            cursor.execute(
                """INSERT INTO cel_source_alias (epoch_id,instrument_id,revision_no,native_key,evidence_id)
                   VALUES (%s,%s,1,%s,%s)""", (capture.epoch_id, instrument, row["event_key"], evidence),
            )
            previous_version, previous_status = previous["version_id"], previous["verification"]
            continue

        transition = transitions.get(row["event_key"])
        formation = tuple(promotion["supporting_observation_ids"]) if promoted else (
            transition.formation_event_ids if transition else ())
        decision = transition.decision_event_ids if transition else ()
        # Baseline witness is authoritative for the stored geometry. Replayed
        # membership is retained separately and never certifies original support.
        if transition and (transition.new_mrz.core_mrz_lower != row["new_core_mrz_lower"]
                           or transition.new_mrz.core_mrz_upper != row["new_core_mrz_upper"]
                           or transition.new_mrz.core_mrz_midpoint != row["new_core_mrz_midpoint"]):
            transition = None
            formation = decision = ()
        complete = bool(transition and trigger in obs and formation and
                        len(formation) == row["confirming_observation_count"] and
                        all(item in obs for item in (*formation, *decision)))
        if not baseline and not complete:
            raise CelIntegrityError(f"Incomplete canonical MRZ support for {key}")
        for role, members in (("formation_member", formation), ("decision_observation", decision)):
            supports.extend((role, ordinal, obs[item]) for ordinal, item in enumerate(members) if item in obs)
        native = {key: value for key, value in row.items() if key not in {"id", "created_at", "sequence", "event_key"}}
        payload = {"native": native, "state": asdict(transition.new_mrz) if transition else None,
                   "previous": asdict(transition.old_mrz) if transition and transition.old_mrz else None}
        if promoted:
            payload["promotion"] = {k: v for k, v in promotion.items() if k not in {"id", "operator_identity"}}
        verification = "partial" if baseline or previous_status == "partial" else "prospective"
        previous_version, previous_status = _write_state(
            cursor, capture, instrument, revision, evidence, lifecycle, previous, row["occurred_at"],
            payload, supports, verification,
        )
        cursor.execute(
            """INSERT INTO cel_source_alias VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (epoch_id, native_key, evidence_id) DO NOTHING""",
            (capture.epoch_id, instrument, revision, row["event_key"], evidence),
        )

    for evidence, previous in previous_states.items():
        if evidence not in seen and previous["effect"] != "retract":
            if baseline and retain_structural_baseline:
                raise CelIntegrityError("Recovery baseline would remove previously sealed MRZ authority")
            _write_state(cursor, capture, instrument, revision, evidence, previous["lifecycle_id"],
                         previous, previous["occurred_at"], {"reason": "absent from canonical replay"}, [],
                         "partial" if baseline else "prospective", retract=True)
