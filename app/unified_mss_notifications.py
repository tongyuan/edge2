"""Record a forward notification witness without rewriting sealed MSS proof."""
from uuid import UUID

from psycopg2.extras import Json

from app.cel import Checkpoint
from app.cel_opportunities import OpportunityEvidence, location
from app.cel_replay import CanonicalReplay
from app.dhr_capture import not_recovered_source
from app.unified_mss import ANCHOR_UNAVAILABLE, LIFECYCLE_VERSION, UnifiedMssEvidence
from app.validation import normalize_symbol


def enabled(cursor):
    cursor.execute("SELECT to_regclass('public.unified_mss_notification_cutover') IS NOT NULL AS enabled")
    row = cursor.fetchone()
    return row["enabled"] if isinstance(row, dict) else row[0]


def record_at_publication(ledger, cursor, checkpoint, capture_id):
    if not enabled(cursor):
        return

    # The live seal owns this transaction. Recording and enqueueing succeed
    # together. Existing projections are never scanned by the delivery worker.
    cursor.execute(
        f"""
        SELECT m.version_id, i.symbol, o.event_id, p.recorded_at, prior.support_version_id AS predecessor
        FROM cel_publication p JOIN cel_capture c USING (epoch_id, capture_id)
        JOIN cel_revision r USING (epoch_id, capture_id)
        JOIN cel_version m USING (epoch_id, instrument_id, revision_no)
        JOIN cel_evidence e USING (evidence_id)
        JOIN cel_instrument i ON i.instrument_id = m.instrument_id
        JOIN cel_support s ON s.version_id = m.version_id AND s.role = 'trigger'
        JOIN cel_support prior ON prior.version_id = m.version_id AND prior.role = 'previous_state'
        JOIN cel_version source ON source.version_id = s.support_version_id
        JOIN observations o ON o.event_id = source.observation_event_id
        CROSS JOIN notification_preferences prefs
        CROSS JOIN unified_mss_notification_cutover cutover
        WHERE c.capture_id = %s AND c.origin = 'forward'
          AND c.operation_key = 'observation:' || o.event_id
          AND e.kind = 'MRZ_MIGRATED' AND m.effect = 'assert'
          AND m.occurred_at = o.observed_at
          AND prefs.singleton AND prefs.mss_enabled AND prefs.mss_enabled_at IS NOT NULL
          AND m.occurred_at >= GREATEST(cutover.enabled_at, prefs.mss_enabled_at)
          AND o.received_at >= GREATEST(cutover.enabled_at, prefs.mss_enabled_at)
          AND m.occurred_at <= p.recorded_at AND o.received_at <= p.recorded_at
          AND (prefs.alert_scope = 'ALL_SYMBOLS' OR EXISTS (
              SELECT 1 FROM saved_symbol_groups g WHERE i.symbol = ANY(g.member_symbols)
          ))
          {not_recovered_source("o.event_id")}
        """,
        (capture_id,),
    )
    triggers = cursor.fetchall()
    if not triggers:
        return

    evidence = OpportunityEvidence(ledger, checkpoint)
    evaluations = UnifiedMssEvidence(ledger).project(
        cursor, evidence, evidence._scope(cursor), sorted({row["symbol"] for row in triggers}),
        notification_cutoff=triggers[0]["recorded_at"],
    )
    for trigger in triggers:
        evaluation = evaluations[trigger["symbol"]]
        for event in evaluation["mss_history"]:
            if (event["coverage"] != "available_canonical_prefix"
                    or event["trigger"]["version_id"] != trigger["version_id"]
                    or event["preceding_migration"]["version_id"] != trigger["predecessor"]):
                continue
            pivot, confirmation = event["broken_pivot"], event["confirmation"]
            if not (pivot["version_id"] and confirmation["version_id"]
                    and pivot["publication_no"] <= confirmation["publication_no"] < checkpoint.publication_no):
                continue
            ipda = location(CanonicalReplay(ledger, trigger["symbol"], checkpoint, _publication_cursor=cursor))
            cursor.execute(
                """
                WITH eligible AS (
                    INSERT INTO unified_mss_notification_eligibility
                      (mss_id, instrument_id, direction, occurred_at, trigger_event_id,
                       migration_version_id, pivot_origin, pivot_version_id, confirmation_version_id,
                       epoch_id, publication_no, eligibility, event_proof)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'eligible_forward_capture',%s)
                    ON CONFLICT DO NOTHING
                    RETURNING *
                )
                INSERT INTO web_push_notifications
                  (source_event_key, source_trigger_event_id, event_type, symbol, structural_location,
                   activated_at, occurred_at, created_at, unified_mss_id, mss_instrument_id,
                   mss_epoch_id, mss_publication_no, mss_opportunity, mss_broken_pivot_price)
                SELECT 'mss:' || mss_id, trigger_event_id, 'MSS', %s, %s, occurred_at, occurred_at,
                       %s, mss_id, instrument_id, epoch_id, publication_no, direction, %s
                FROM eligible
                """,
                (event["mss_id"], event["canonical_instrument_id"], event["direction"],
                 event["occurred_at"], trigger["event_id"], trigger["version_id"], pivot["trigger_origin"], pivot["version_id"],
                 confirmation["version_id"], checkpoint.epoch_id, checkpoint.publication_no, Json(event),
                 trigger["symbol"], ipda, trigger["recorded_at"], pivot["midpoint"]),
            )

        record_invalidations(cursor, checkpoint, trigger, evaluation)


def invalidations_enabled(cursor):
    cursor.execute("SELECT to_regclass('public.mss_invalidation_notification_cutover') IS NOT NULL AS enabled")
    row = cursor.fetchone()
    return row["enabled"] if isinstance(row, dict) else row[0]


def record_invalidations(cursor, checkpoint, trigger, evaluation):
    if not invalidations_enabled(cursor) or set(evaluation["coverage"]["reasons"]) - {ANCHOR_UNAVAILABLE}:
        return
    for event in evaluation["invalidation_events"]:
        current = event["trigger"]
        original = event["original_trigger"]
        pivot = event["broken_pivot"]
        anchor = event.get("invalidation_pivot")
        if event.get("lifecycle_version") != LIFECYCLE_VERSION or not anchor:
            continue
        confirmation = anchor["confirmation"]
        if (current["version_id"] != trigger["version_id"]
                or not original["version_id"] or not pivot["version_id"]
                or not anchor["version_id"] or not confirmation["version_id"]
                or not anchor["publication_no"] or not confirmation["publication_no"]
                or not original["publication_no"] or original["publication_no"] >= checkpoint.publication_no
                or not anchor["publication_no"] <= confirmation["publication_no"] <= original["publication_no"]):
            continue
        # Capture-time authorization is independent of the original break's
        # eligibility. An old MSS can be invalidated by a genuinely new migration.
        cursor.execute("""
            WITH eligible AS (
              INSERT INTO mss_invalidation_notification_eligibility
                (invalidation_id, original_mss_id, instrument_id, direction, occurred_at,
                 trigger_event_id, migration_version_id, original_trigger_version_id,
                 broken_pivot_version_id, epoch_id, publication_no, event_proof)
              SELECT %s,%s,%s,%s,%s,o.event_id,%s,%s,%s,%s,%s,%s
              FROM observations o CROSS JOIN mss_invalidation_notification_cutover release
              WHERE o.event_id=%s AND release.singleton
                AND o.observed_at >= release.enabled_at AND o.received_at >= release.enabled_at
              ON CONFLICT DO NOTHING RETURNING *
            )
            INSERT INTO web_push_notifications
              (source_event_key, source_trigger_event_id, event_type, symbol, activated_at, occurred_at,
               created_at, mss_invalidation_id, mss_instrument_id, mss_epoch_id, mss_publication_no,
               mss_opportunity, mss_broken_pivot_price, mss_invalidation_context)
            SELECT 'mss-invalidation:'||invalidation_id, trigger_event_id, 'MSS_INVALIDATED', %s,
                   occurred_at, occurred_at, %s,invalidation_id,instrument_id,epoch_id,publication_no,
                   direction,%s,%s FROM eligible
            """, (
                event["event_id"], event["mss_id"], event["canonical_instrument_id"], event["direction"],
                event["occurred_at"], current["version_id"], original["version_id"], pivot["version_id"],
                checkpoint.epoch_id, checkpoint.publication_no, Json(event), trigger["event_id"],
                trigger["symbol"], trigger["recorded_at"], pivot["midpoint"],
                Json({"original_mss_id": event["mss_id"], "original_occurred_at": event["original_occurred_at"],
                      "migration_sequence": current["sequence"], "migration_midpoint": current["midpoint"],
                      "invalidation_pivot": anchor, "lifecycle_version": LIFECYCLE_VERSION}),
            ))


def notification_event(ledger, symbol, mss_id, checkpoint_token):
    """Read a unified alert only at its exact original checkpoint."""
    raw_epoch, separator, raw_publication = checkpoint_token.partition(":")
    if not separator or not raw_publication.isdecimal():
        return None
    try:
        checkpoint = Checkpoint(str(UUID(raw_epoch)), int(raw_publication))
    except ValueError:
        return None
    if not 0 < checkpoint.publication_no <= 2**63 - 1:
        return None
    with ledger._read() as cursor:
        if not enabled(cursor):
            return None
        cursor.execute(
            """SELECT e.event_proof, p.recorded_at
               FROM unified_mss_notification_eligibility e
               JOIN cel_instrument i USING (instrument_id)
               JOIN cel_publication p USING (epoch_id, publication_no)
               WHERE e.mss_id=%s AND i.symbol=%s AND e.epoch_id=%s AND e.publication_no=%s""",
            (str(mss_id), normalize_symbol(symbol), checkpoint.epoch_id, checkpoint.publication_no),
        )
        row = cursor.fetchone()
        if not row and invalidations_enabled(cursor):
            cursor.execute("""SELECT e.event_proof,p.recorded_at
                FROM mss_invalidation_notification_eligibility e JOIN cel_instrument i USING(instrument_id)
                JOIN cel_publication p USING(epoch_id,publication_no)
                WHERE e.invalidation_id=%s AND i.symbol=%s AND e.epoch_id=%s AND e.publication_no=%s""",
                (str(mss_id), normalize_symbol(symbol), checkpoint.epoch_id, checkpoint.publication_no))
            row = cursor.fetchone()
        if row:
            return {"event": row["event_proof"], "source_checkpoint": checkpoint.token,
                    "notification_recorded_at": row["recorded_at"].isoformat(), "supports": []}
