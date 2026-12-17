"""Keep admitted recovery evidence separate from historical decision witnesses."""
from __future__ import annotations

from dataclasses import replace

from app.cel_capture import CelIntegrityError
from app.dhr_capture import enabled


def witnesses(cursor, symbol):
    """Return None before/without DHR, or the committed pins for the symbol."""
    if not enabled(cursor):
        return None
    cursor.execute(
        """SELECT a.decision_diffs FROM dhr.approved_event a
           JOIN dhr.committed_batch k USING (batch_id)
           JOIN cel_instrument i USING (instrument_id) WHERE i.symbol=%s""",
        (symbol,),
    )
    rows = cursor.fetchall()
    return [pin for row in rows for pin in row["decision_diffs"]] if rows else None


def pending_sources(cursor, symbol):
    """Identify recovery sources outside the live publication boundary."""
    cursor.execute(
        """SELECT a.event_id FROM dhr.approved_event a
           JOIN dhr.committed_batch k USING (batch_id)
           JOIN cel_instrument i USING (instrument_id)
           LEFT JOIN cel_publication p USING (capture_id)
           WHERE i.symbol=%s AND p.capture_id IS NULL""",
        (symbol,),
    )
    return {row["event_id"] for row in cursor.fetchall()}


def preserve_decisions(cursor, replay, stored, pins):
    """Pin admissible support-only differences, or leave authority on hold."""
    from app.repository import transition_signature

    prior, proposed = {}, {}
    for row in stored:
        prior[(row["event_type"], row["trigger_event_id"], row["activation_source"])] = row
    for t in replay.transitions:
        row = transition_signature(t)
        proposed[(row["event_type"], row["trigger_event_id"], row["activation_source"])] = (t, row)
    for origin, old in prior.items():
        if origin not in proposed or any(old[key] != value for key, value in proposed[origin][1].items()):
            return replay, True
    if stored:
        last = stored[-1]["occurred_at"]
        if any(item[0].occurred_at <= last for key, item in proposed.items() if key not in prior):
            return replay, True
    if not pins:
        return replay, False

    by_key = {}
    for pin in pins:
        cursor.execute(
            """SELECT v.version_id, v.evidence_id, v.digest, v.payload->'native'->>'trigger_event_id' AS trigger_id,
                      p.publication_no,
                      ARRAY(SELECT source.observation_event_id FROM cel_support s
                            JOIN cel_version source ON source.version_id=s.support_version_id
                            WHERE s.version_id=v.version_id AND s.role='formation_member'
                            ORDER BY s.ordinal) AS formation_event_ids,
                      ARRAY(SELECT source.observation_event_id FROM cel_support s
                            JOIN cel_version source ON source.version_id=s.support_version_id
                            WHERE s.version_id=v.version_id AND s.role='decision_observation'
                            ORDER BY s.ordinal) AS original_decision
               FROM cel_version v JOIN cel_revision USING (epoch_id,instrument_id,revision_no)
               JOIN cel_publication p USING(capture_id)
               WHERE v.version_id=%s AND v.evidence_id=%s""",
            (pin["original_version_id"], pin["evidence_id"]),
        )
        row = cursor.fetchone()
        if not row or row["digest"] != pin["original_digest"] or row["publication_no"] != pin["original_publication"]:
            raise CelIntegrityError("Recovery decision witness is unavailable")
        if row["original_decision"] != pin["before_event_ids"]:
            raise CelIntegrityError("Approved recovery decision inputs differ from their sealed witness")
        by_key[row["trigger_id"]] = (pin, tuple(row["formation_event_ids"]))

    updated = []
    for item in replay.transitions:
        if witness := by_key.get(item.trigger_event_id):
            pin, formation = witness
            if item.formation_event_ids != formation:
                return replay, True
            before = tuple(pin["before_event_ids"])
            if item.decision_event_ids not in {before, tuple(pin["counterfactual_event_ids"])}:
                return replay, True
            item = replace(item, decision_event_ids=before)
        updated.append(item)
    return replace(replay, transitions=tuple(updated)), False
