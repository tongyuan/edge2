"""The source membership and publication contract for a DHR capture."""
from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256

from app.cel_capture import CelIntegrityError, _observations, digest, input_digest, projection


def enabled(cursor):
    cursor.execute("SELECT to_regclass('dhr.committed_batch') IS NOT NULL AS enabled")
    row = cursor.fetchone()
    return row["enabled"] if isinstance(row, dict) else row[0]


def is_recovered(cursor, event_id):
    if not enabled(cursor):
        return False
    cursor.execute(
        """SELECT EXISTS (
            SELECT 1 FROM dhr.approved_event a JOIN dhr.committed_batch k USING (batch_id)
            WHERE a.event_id = %s
        ) AS recovered""", (event_id,),
    )
    return cursor.fetchone()["recovered"]


def not_recovered_source(column):
    """SQL predicate for an internal, fixed notification source column."""
    return f""" AND NOT EXISTS (
        SELECT 1 FROM dhr.approved_event a JOIN dhr.committed_batch k USING (batch_id)
        WHERE a.event_id = {column}
    )"""


def stage_observation_revision(cursor, capture, instrument, symbol, observations, event_ids):
    """Append source evidence without reconstructing any established MRZ."""
    cursor.execute(
        """SELECT revision_no, coverage, projection_digest FROM cel_revision
           WHERE epoch_id=%s AND instrument_id=%s ORDER BY revision_no DESC LIMIT 1""",
        (capture.epoch_id, instrument),
    )
    prior = cursor.fetchone()
    if not prior:
        raise CelIntegrityError("Observation-only capture needs existing enrolled authority")
    _, projection_hash = projection(cursor, symbol)
    if projection_hash != prior["projection_digest"]:
        raise CelIntegrityError("Authority differs from the prior CEL revision")
    revision = prior["revision_no"] + 1
    cursor.execute(
        """INSERT INTO cel_revision (epoch_id, instrument_id, revision_no, prior_revision, capture_id,
                                    input_digest, projection_digest, coverage)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (capture.epoch_id, instrument, revision, prior["revision_no"], capture.capture_id,
         input_digest(observations), projection_hash, prior["coverage"]),
    )
    _observations(cursor, capture, instrument, revision, observations, set(event_ids), None)


def check_recovery_capture(cursor, capture_id):
    # Keep publisher reads independent of the recovery writer and the broker.
    from app.repository import observation_from_row
    from app.stdev_evidence import METHODOLOGY, validate_evidence
    from decimal import Decimal
    import json

    cursor.execute(
        """SELECT a.event_count, a.starting_publication, k.recovered_at, c.epoch_id, c.origin, c.operation_key, k.batch_id
           FROM dhr.committed_batch k JOIN dhr.approved_batch a USING (batch_id)
           JOIN cel_capture c USING (capture_id)
           WHERE k.capture_id=%s AND c.epoch_id=a.epoch_id""", (capture_id,),
    )
    batch = cursor.fetchone()
    if not batch or batch["origin"] != "recovery" or batch["operation_key"] != f"dhr:{batch['batch_id']}":
        return "missing authorized recovery allocation"
    cursor.execute(
        """SELECT a.event_id, a.instrument_id, a.occurred_at, a.canonical_raw, a.prior_revision,
                  a.projection_digest, a.price_tick, a.stdev_sha256, a.stdev_tags, i.symbol
           FROM dhr.approved_event a JOIN cel_instrument i USING (instrument_id)
           WHERE a.batch_id=%s""", (batch["batch_id"],),
    )
    items = {row["event_id"]: row for row in cursor.fetchall()}
    cursor.execute(
        """SELECT r.instrument_id, r.revision_no, r.prior_revision, r.projection_digest, r.coverage, r.input_digest,
                  previous.projection_digest AS old_projection, previous.coverage AS old_coverage,
                  p.publication_no AS predecessor_seal
           FROM cel_revision r LEFT JOIN cel_revision previous ON previous.epoch_id=r.epoch_id
                AND previous.instrument_id=r.instrument_id AND previous.revision_no=r.prior_revision
           LEFT JOIN cel_publication p ON p.capture_id=previous.capture_id
           WHERE r.capture_id=%s AND r.epoch_id=%s""", (capture_id, batch["epoch_id"]),
    )
    revisions = {row["instrument_id"]: row for row in cursor.fetchall()}
    if len(items) != batch["event_count"] or set(revisions) != {item["instrument_id"] for item in items.values()}:
        return "unexpected recovery item or instrument revision"
    for instrument, revision in revisions.items():
        cursor.execute(
            """SELECT o.* FROM public.observations o JOIN cel_version v ON v.observation_event_id=o.event_id
               JOIN cel_revision r USING(epoch_id,instrument_id,revision_no)
               LEFT JOIN cel_publication p USING(capture_id)
               WHERE v.instrument_id=%s AND (r.capture_id=%s OR (p.epoch_id=%s AND p.publication_no<=%s)
                 OR EXISTS (SELECT 1 FROM cel_baseline_ref b WHERE b.epoch_id=%s AND b.version_id=v.version_id))""",
            (instrument, capture_id, batch["epoch_id"], batch["starting_publication"], batch["epoch_id"]),
        )
        if input_digest(tuple(map(observation_from_row, cursor.fetchall()))) != revision["input_digest"]:
            return "recovery revision has an incorrect canonical input digest"
    cursor.execute(
        """SELECT v.observation_event_id, v.instrument_id, v.occurred_at, v.effect, v.verification,
                  v.producer_version, v.digest, e.origin_key, e.kind
           FROM cel_revision r JOIN cel_version v USING (epoch_id, instrument_id, revision_no)
           JOIN cel_evidence e USING (evidence_id) WHERE r.capture_id=%s""", (capture_id,),
    )
    versions = cursor.fetchall()
    if len(versions) != len(items) or {row["observation_event_id"] for row in versions} != set(items):
        return "unexpected recovery observation version membership"
    cursor.execute("SELECT * FROM public.observations WHERE event_id=ANY(%s)", (list(items),))
    sources = {row["event_id"]: row for row in cursor.fetchall()}
    cursor.execute("SELECT * FROM public.stdev_observation_receipt WHERE capture_id=%s", (capture_id,))
    receipts = {row["event_id"]: row for row in cursor.fetchall()}
    if set(sources) != set(items) or set(receipts) != {key for key, item in items.items() if item["stdev_sha256"] is not None}:
        return "unexpected recovery observation or STDEV receipt membership"
    cursor.execute(
        """SELECT EXISTS (
           SELECT 1 FROM cel_revision r JOIN cel_version v USING(epoch_id,instrument_id,revision_no)
           JOIN cel_support s USING(version_id) WHERE r.capture_id=%s
           UNION ALL
           SELECT 1 FROM cel_revision r JOIN cel_source_alias a USING(epoch_id,instrument_id,revision_no)
           WHERE r.capture_id=%s
        ) AS has_structural_edges""", (capture_id, capture_id),
    )
    if cursor.fetchone()["has_structural_edges"]:
        return "recovery may not create structural references"
    for version in versions:
        key = version["observation_event_id"]
        item, source = items[key], sources[key]
        rev = revisions[item["instrument_id"]]
        if (version["instrument_id"] != item["instrument_id"] or version["origin_key"] != key
                or version["kind"] != "OBSERVATION" or version["effect"] != "assert"
                or version["verification"] != "prospective"
                or version["producer_version"] != f"edge-observation/{source['schema_version']}"
                or version["occurred_at"] != item["occurred_at"] or source["observed_at"] != item["occurred_at"]
                or source["symbol"] != item["symbol"] or source["received_at"] != batch["recovered_at"]
                or source["raw_payload"] != item["canonical_raw"]
                or source["observation_price_tick"] != item["price_tick"]
                or version["digest"] != digest(asdict(observation_from_row(source)))
                or rev["prior_revision"] != item["prior_revision"]
                or rev["projection_digest"] != item["projection_digest"]
                or rev["old_projection"] != item["projection_digest"]
                or rev["coverage"] != rev["old_coverage"] or not rev["predecessor_seal"]):
            return "recovered observation or revision does not match its approved identity and digest"
        if receipt := receipts.get(key):
            expected = bytes(item["stdev_sha256"])
            try:
                supplement = json.loads(receipt["source_json"], parse_float=Decimal)
                tags = validate_evidence(supplement, source["observed_at"], source["observation_price"])
            except (ValueError, TypeError):
                return "invalid recovery STDEV source JSON"
            if (sha256(receipt["source_json"].encode()).digest() != expected or receipt["source_hash"] != expected.hex()
                    or tags != item["stdev_tags"] or receipt["timeframes"] != tags
                    or receipt["evidence_version"] != supplement.get("version")
                    or receipt["reference_policy"] != supplement.get("reference_policy")
                    or receipt["methodology"] != METHODOLOGY
                    or receipt["observed_at"] != source["observed_at"]
                    or receipt["observation_price"] != source["observation_price"]
                    or receipt["received_at"] != source["received_at"]
                    or receipt["first_known_at"] < source["received_at"]):
                return "recovered STDEV receipt differs from its approved evidence"
    return None
