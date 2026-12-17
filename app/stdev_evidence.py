"""Observation-level D/W evidence. Never participates in MRZ or tracker computation."""
from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from hashlib import sha256

from psycopg2.extras import Json, RealDictCursor

from app.cel_capture import open_capture, writer_epoch
from app.db import transaction


METHODOLOGY = "edge_bot_htf_sd_v1_source_unverified"
TIMEFRAMES = {"D": "daily", "W": "weekly"}
ZONES = (
    "-4SD_OR_LESS", "-4SD_TO_-3SD", "-3SD_TO_-2SD", "-2SD_TO_-1SD", "-1SD_TO_EQM",
    "EQM_TO_+1SD", "+1SD_TO_+2SD", "+2SD_TO_+3SD", "+3SD_TO_+4SD", "+4SD_OR_MORE",
)
FIELDS = {"timeframe", "reference_close_ms", "eqm", "sd", "z", "zone"}
SECRETS = {"webhook_secret", "secret", "authorization", "token", "api_key"}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class ObservationIdentityConflict(ValueError):
    """A duplicate ID names different canonical observation fields."""


def sealed_receipt_scope(epoch_id, publication_no):
    return """JOIN cel_publication p USING (capture_id)
        WHERE ((p.epoch_id=%s AND p.publication_no<=%s) OR EXISTS (
            SELECT 1 FROM cel_capture c JOIN cel_revision r USING (capture_id)
            JOIN cel_version v ON v.epoch_id=r.epoch_id AND v.instrument_id=r.instrument_id AND v.revision_no=r.revision_no
            JOIN cel_baseline_ref b ON b.version_id=v.version_id
            WHERE c.capture_id=s.capture_id AND c.origin='recovery'
              AND v.observation_event_id=s.event_id AND b.epoch_id=%s
        ))""", (epoch_id, publication_no, epoch_id)


def zone_for(value: Decimal) -> str:
    bands = min(int(abs(value)), 4) if abs(value) < 4 else 4
    return ZONES[4 - bands if value < 0 else 5 + bands]


def exact_json(value) -> str:
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(key) + ":" + exact_json("[REDACTED]" if key.lower() in SECRETS else value[key])
            for key in sorted(value)
        ) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(exact_json, value)) + "]"
    return json.dumps(str(value) if isinstance(value, Decimal) else value, ensure_ascii=True)


def _number(value):
    if type(value) is int:
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    return value if len(value.as_tuple().digits) <= 64 and -100 <= value.adjusted() <= 100 else None


def _half_quantum(value: Decimal) -> Decimal:
    # Recovered v1 packets use at most ten fixed decimal places and may omit
    # trailing zeros. Preserve finer precision when explicitly supplied.
    return Decimal(5).scaleb(min(value.as_tuple().exponent, -10) - 1)


def _validate_slot(value, timeframe, observed_at, price):
    if value is None:
        return {"status": "UNAVAILABLE", "reason": "explicit_null"}
    if not isinstance(value, dict) or set(value) != FIELDS:
        return {"status": "INVALID", "reason": "invalid_timeframe_object"}
    if value["timeframe"] != timeframe:
        return {"status": "INVALID", "reason": "timeframe_mismatch"}
    reference = value["reference_close_ms"]
    eqm, sd, supplied = (_number(value[field]) for field in ("eqm", "sd", "z"))
    result = {"reference_close_ms": reference if type(reference) is int and 0 < reference < 2**63 else None,
              "eqm": str(eqm) if eqm is not None else None,
              "sd": str(sd) if sd is not None else None,
              "supplied_z": str(supplied) if supplied is not None else None,
              "supplied_zone": value["zone"] if isinstance(value["zone"], str) and len(value["zone"]) <= 32 else None}
    if result["supplied_zone"] == "UNAVAILABLE":
        placeholders = (reference is None or type(reference) is int and reference == 0) or value["z"] is None or sd == 0
        numbers_well_formed = all(value[key] is None or numeric is not None for key, numeric in
                                  (("eqm", eqm), ("sd", sd), ("z", supplied)))
        if placeholders and numbers_well_formed and (sd is None or sd >= 0) and (supplied is None or supplied == 0):
            if (reference is None or type(reference) is int and reference == 0) or result["reference_close_ms"]:
                if result["reference_close_ms"] is None or result["reference_close_ms"] * 1000 <= _micros(observed_at):
                    return {**result, "status": "UNAVAILABLE", "reason": "producer_unavailable"}
        return {**result, "status": "INVALID", "reason": "invalid_unavailable_record"}
    if type(reference) is not int or result["reference_close_ms"] is None:
        return {**result, "status": "INVALID", "reason": "invalid_reference_close"}
    if reference * 1000 > _micros(observed_at):
        return {**result, "status": "INVALID", "reason": "future_reference_close"}
    if eqm is None or sd is None or sd <= 0 or supplied is None:
        return {**result, "status": "INVALID", "reason": "invalid_numeric_evidence"}
    with localcontext() as ctx:
        ctx.prec = max(160, len(price.as_tuple().digits) + 128)
        numerator = price - eqm
        calculated = numerator / sd
        result["calculated_z"] = str(calculated.normalize())
        eqm_error, sd_error, z_error = map(_half_quantum, (eqm, sd, supplied))
        # Check feasibility by exact multiplication to avoid arbitrary absolute z tolerances.
        # The possible true positive denominator is intersected with the rounding interval.
        denominator_low, denominator_high = max(Decimal(0), sd - sd_error), sd + sd_error
        z_low, z_high = supplied - z_error, supplied + z_error
        products = [z * bound for z in (z_low, z_high) for bound in (denominator_low, denominator_high)]
        if numerator + eqm_error < min(products) or numerator - eqm_error > max(products):
            return {**result, "status": "INVALID", "reason": "arithmetic_mismatch"}
        declared = result["supplied_zone"]
        if declared not in ZONES:
            return {**result, "status": "INVALID", "reason": "zone_mismatch"}
        lower, upper = z_low, z_high
        if denominator_low > 0:
            quotients = [n / d for n in (numerator - eqm_error, numerator + eqm_error)
                         for d in (denominator_low, denominator_high)]
            lower, upper = max(lower, min(quotients)), min(upper, max(quotients))
        lower_zone, upper_zone = zone_for(lower), zone_for(upper)
        if not ZONES.index(lower_zone) <= ZONES.index(declared) <= ZONES.index(upper_zone):
            return {**result, "status": "INVALID", "reason": "zone_mismatch"}
        ambiguous = lower_zone != upper_zone
        return {**result, "status": "VALID", "validated_zone": None if ambiguous else declared,
                "reason": "precision_boundary_ambiguous" if ambiguous else "internally_consistent"}


def _micros(value: datetime) -> int:
    delta = value.astimezone(timezone.utc) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def validate_evidence(value, observed_at, price):
    version = value.get("version") if isinstance(value, dict) else None
    policy = value.get("reference_policy") if isinstance(value, dict) else None
    if not isinstance(value, dict) or not set(value) <= {"version", "reference_policy", "daily", "weekly"}:
        reason = "invalid_envelope"
    elif version != "1.0":
        reason = "unsupported_version"
    elif policy != "LAST_CONFIRMED":
        reason = "unsupported_reference_policy"
    else:
        reason = None
    if reason:
        return {tf: {"status": "INVALID", "reason": reason, "source": exact_json(value)} for tf in TIMEFRAMES}
    result = {}
    for tf, key in TIMEFRAMES.items():
        if key not in value:
            result[tf] = {"status": "NOT_SUPPLIED"}
        else:
            result[tf] = {**_validate_slot(value[key], tf, observed_at, price), "source": exact_json(value[key])}
    return result


class StdevEvidenceRepository:
    def __init__(self, database_url):
        self.database_url = database_url

    def record(self, observation, value, received_at, *, on_live_receipt=None):
        return self._record(observation, value, received_at, on_live_receipt=on_live_receipt)

    def _record(self, observation, value, received_at, *, connection=None, on_live_receipt=None,
                recovery_capture_id=None):
        source = exact_json(value)
        fingerprint = sha256(source.encode()).hexdigest()
        scope = nullcontext(connection) if connection is not None else transaction(self.database_url)
        with scope as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            epoch = writer_epoch(cursor, observation.symbol)
            cursor.execute("SELECT * FROM observations WHERE event_id = %s FOR UPDATE", (observation.event_id,))
            base = cursor.fetchone()
            if base is None or any(base[key] != getattr(observation, key) for key in (
                "schema_version", "symbol", "route", "observation_type", "observation_price",
                "ipda_20w_high", "ipda_20w_low", "observed_at",
            )):
                raise ObservationIdentityConflict
            cursor.execute(
                """SELECT id, source_hash, timeframes, first_known_at, methodology, evidence_version, reference_policy
                   FROM stdev_observation_receipt WHERE event_id = %s ORDER BY id""",
                (observation.event_id,),
            )
            prior = cursor.fetchall()
            for item in prior:
                if item["source_hash"] == fingerprint:
                    if on_live_receipt:
                        on_live_receipt(cursor, base, item, prior, received_at)
                    return _diagnostics(item["timeframes"], duplicate=True)
            if recovery_capture_id is None:
                from app.dhr_capture import is_recovered
                if is_recovered(cursor, observation.event_id):
                    raise ObservationIdentityConflict("Recovered source supplement differs from its immutable receipt")
            timeframes = validate_evidence(value, base["observed_at"], base["observation_price"])
            for tf, result in timeframes.items():
                authority = next((r for r in prior if r["timeframes"][tf]["status"] in {"VALID", "UNAVAILABLE"}), None)
                if authority and result["status"] != "NOT_SUPPLIED" and result.get("source") != authority["timeframes"][tf]["source"]:
                    result.update(status="CONFLICTING", reason="prior_timeframe_evidence_retained",
                                  supplied_validation_status=result["status"], conflicts_with_receipt=authority["id"])
            capture = None
            if epoch and recovery_capture_id is None:
                cursor.execute(
                    """SELECT 1 FROM cel_version v WHERE v.observation_event_id=%s AND (
                           v.epoch_id=%s OR EXISTS (SELECT 1 FROM cel_baseline_ref b
                                                  WHERE b.epoch_id=%s AND b.version_id=v.version_id)
                       )""", (observation.event_id, epoch, epoch),
                )
                if cursor.fetchone():
                    capture = open_capture(cursor, epoch, "stdev", f"stdev:{observation.event_id}:{fingerprint}")
            cursor.execute(
                """INSERT INTO stdev_observation_receipt (
                       event_id, source_hash, source_json, evidence_version, reference_policy, methodology,
                       observation_price, observed_at, received_at, first_known_at, timeframes, capture_id
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,GREATEST(%s,clock_timestamp()),%s,%s)
                   RETURNING id, timeframes, first_known_at, methodology, evidence_version, reference_policy""",
                (observation.event_id, fingerprint, source, _descriptor(value, "version"), _descriptor(value, "reference_policy"),
                 METHODOLOGY, base["observation_price"], base["observed_at"], received_at, received_at, Json(timeframes),
                 capture.capture_id if capture else recovery_capture_id),
            )
            receipt = cursor.fetchone()
            if on_live_receipt:
                on_live_receipt(cursor, base, receipt, [*prior, receipt], received_at)
            return _diagnostics(timeframes, duplicate=False)

    def read(self, event_id, *, checkpoint=None, as_known_at=None):
        """Return scoped receipts and the first usable decision per timeframe."""
        if checkpoint is not None and as_known_at is not None:
            raise ValueError("Choose a CEL checkpoint or a native cutoff")
        with transaction(self.database_url, evidence_read=True) as connection:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                if checkpoint is not None:
                    cursor.execute("SELECT 1 FROM cel_publication WHERE epoch_id=%s AND publication_no=%s",
                                   (checkpoint.epoch_id, checkpoint.publication_no))
                    if cursor.fetchone() is None:
                        raise KeyError("Unknown CEL checkpoint")
                    scope, boundary = sealed_receipt_scope(checkpoint.epoch_id, checkpoint.publication_no)
                    query = scope + " AND s.event_id=%s"
                    params = (*boundary, event_id)
                else:
                    if as_known_at is not None and as_known_at.utcoffset() is None:
                        raise ValueError("Native evidence cutoff must include a timezone")
                    query = "WHERE s.event_id=%s AND s.first_known_at<=COALESCE(%s, clock_timestamp())"
                    params = (event_id, as_known_at)
                cursor.execute(f"SELECT s.* FROM stdev_observation_receipt s {query} ORDER BY s.id", params)
                receipts = [dict(row) for row in cursor.fetchall()]
        effective = {}
        for tf in TIMEFRAMES:
            entries = [row["timeframes"][tf] for row in receipts if row["timeframes"][tf]["status"] != "NOT_SUPPLIED"]
            effective[tf] = next((entry for entry in entries if entry["status"] in {"VALID", "UNAVAILABLE"}),
                                 entries[-1] if entries else {"status": "NOT_SUPPLIED"})
        return {"receipts": receipts, "effective": effective}


def _descriptor(value, key):
    field = value.get(key) if isinstance(value, dict) else None
    return field if isinstance(field, str) and len(field) <= 32 and "\0" not in field else None


def _diagnostics(timeframes, *, duplicate):
    return {"duplicate": duplicate, **{key: {"status": val["status"], "reason": val.get("reason")}
                                      for key, val in timeframes.items()}}
