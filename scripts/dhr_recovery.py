"""Local DHR-1C planner and role-separated recovery services."""

from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID, uuid4

from psycopg2 import Error
from psycopg2.extras import Json, RealDictCursor

from app.cel import CanonicalEvidenceLedger, Checkpoint, order_mrz_states
from app.cel_capture import digest, json_text, open_capture, projection
from app.config import Settings
from app.db import transaction
from app.dhr_capture import check_recovery_capture, stage_observation_revision
from app.domain import Observation
from app.reconciliation import DerivedStateReconciler, ReconciliationError, compare_derived_state
from app.repository import active_from_row, observation_from_row
from app.state_engine import replay_symbol
from app.stdev_evidence import METHODOLOGY, exact_json, validate_evidence
from scripts.recover_observation_batch import assert_fence, assert_isolated, identity, require, utc_now
from scripts.recovery_manifest import IDENTITY, read_json, time_value, verify_approval

PLAN_CONTRACTS = {
    "033_dhr_recovery_capture.sql": "EDGE-DHR-033",
    "034_unified_mss_notifications.sql": "EDGE-DHR-034",
    "035_independent_mss_invalidation_notifications.sql": "EDGE-DHR-035",
    "036_equal_structural_developments.sql": "EDGE-DHR-036",
}


def recovery_schema(cursor, plan=None):
    cursor.execute("SELECT max(version) AS schema FROM schema_migrations")
    schema = cursor.fetchone()["schema"]
    require(schema in PLAN_CONTRACTS, "Database schema is outside the validated DHR contract (033/034/035/036)")
    if plan is not None:
        require(plan.get("schema") == schema, "Recovery approval targets another schema; replan and obtain new approval")
    return schema


def read_only(conn):
    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")


def local_target(cursor, settings, batch, *, restored=False):
    require(settings.app_env in {"development", "test"}, "DHR-1C is local only")
    cursor.execute("SHOW server_version_num")
    require(cursor.fetchone()["server_version_num"].startswith("16"), "DHR-1C requires PostgreSQL 16")
    target = batch.manifest["target"]
    actual = identity(cursor)
    if restored:
        actual = assert_isolated(cursor, target, settings.database_url)
        require(actual["database"] == target["database"],
                "Use the exact target database name on a separate local PostgreSQL cluster")
        return actual
    # Use the same socket-only check even for a synthetic source host.
    assert_isolated(cursor, {"system_identifier": ""}, settings.database_url)
    require(all(actual[key] == target[key] for key in ("database", "system_identifier")),
            "Recovery target does not match the approved local fixture")
    return actual


def plan_batch(cursor, settings, batch):
    schema = recovery_schema(cursor)
    cursor.execute(
        """SELECT epoch_id, head, EXISTS (SELECT 1 FROM cel_mss_scope USING_SCOPE
                                         WHERE USING_SCOPE.epoch_id=e.epoch_id) AS mss
           FROM cel_epoch e WHERE active AND EXISTS (
               SELECT 1 FROM cel_publication p WHERE p.epoch_id=e.epoch_id AND p.publication_no=e.head
           ) AND NOT EXISTS (
               SELECT 1 FROM cel_capture c LEFT JOIN cel_publication p USING(capture_id)
               WHERE c.epoch_id=e.epoch_id AND p.capture_id IS NULL
           )"""
    )
    state = cursor.fetchone()
    require(state and state["mss"], "An active sealed CEL/MSS baseline without pending captures is required")
    checkpoint = Checkpoint(state["epoch_id"], state["head"])
    cursor.execute(
        """SELECT (SELECT count(*) FROM public.observations WHERE event_id=ANY(%s)) AS existing,
                  (SELECT count(*) FROM ingestion_rejections
                   WHERE event_id=ANY(%s) OR sanitized_payload->>'event_id'=ANY(%s)) AS rejections""",
        (batch.ids, batch.ids, batch.ids),
    )
    conflicts = cursor.fetchone()
    require(not conflicts["existing"] and not conflicts["rejections"],
            "Class D: candidate already exists or matches a rejection; replan")
    cursor.execute("SELECT * FROM notification_preferences")
    preferences = cursor.fetchall()
    cursor.execute("SELECT id, name, member_symbols FROM saved_symbol_groups ORDER BY id")
    groups = cursor.fetchall()
    require(len(preferences) == 1, "Notification preferences are unavailable")
    ledger = CanonicalEvidenceLedger(settings.database_url)
    impacts, items = {}, []
    for symbol in batch.symbols:
        packets = [packet for packet in batch.packets if packet.base.symbol == symbol]
        try:
            info, approved = classify_symbol(cursor, ledger, checkpoint, packets, settings.symbol_ticks)
        except (ValueError, ReconciliationError) as error:
            impacts[symbol] = {"class": "C" if str(error).startswith("Class C") else "D", "reason": str(error)}
        else:
            impacts[symbol] = info
            items.extend(approved)
    result = {"schema": schema, "version": PLAN_CONTRACTS[schema], "epoch": checkpoint.epoch_id,
              "checkpoint": checkpoint.publication_no, "batch_id": batch.manifest["batch_id"],
              "target": batch.manifest["target"], "manifest_sha256": batch.sha,
              "source_sha256": batch.manifest["source_sha256"],
              "preferences_sha256": digest(preferences), "membership_sha256": digest(groups),
              "impact": impacts, "items": items,
              "status": "ready" if len(items) == len(batch.packets) else "blocked"}
    result["plan_digest"] = digest(result)
    return read_json(json_text(result))


def pressure(active, observations):
    from app.mrz_evidence import build_post_activation_evidence
    from app.pressure import derive_current_pressure_regime

    evidence = build_post_activation_evidence(active, observations)
    state = derive_current_pressure_regime(evidence)
    return {"post_activation": evidence.total_observation_count, "up": evidence.above_envelope_count,
            "down": evidence.below_envelope_count, "direction": state.state.direction,
            "since": state.current_pressure_since, "latest": state.latest_pressure_observed_at}


def classify_symbol(cursor, ledger, checkpoint, packets, ticks):
    symbol = packets[0].base.symbol
    state = DerivedStateReconciler._read_symbol(cursor, symbol)
    base = state.observations
    control = replay_symbol(base, promoted_activation=state.promoted_activation)
    require(compare_derived_state(state, control)["result"] == "NO CHANGE",
            "Class D: control replay does not match canonical authority")
    expected_tickers = {item.event_id.split("|", 1)[0] for item in base}
    require(expected_tickers == {packet.entry["source_ticker"] for packet in packets},
            "Class D: canonical provider identity is ambiguous")
    # Receipt order cannot legitimately be assumed for a tied occurrence.
    original_times = {item.observed_at for item in base}
    for packet in packets:
        stamp = packet.base.observed_at
        require(stamp < utc_now() and stamp not in original_times, "Class D: tied or nonhistorical occurrence")
        original_times.add(stamp)
    staged = tuple(
        Observation(id=max(row.id for row in base) + i, received_at=packet.base.observed_at,
                    observation_price_tick=packet.base.price_tick(ticks),
                    **{key: getattr(packet.base, key) for key in IDENTITY})
        for i, packet in enumerate(packets, 1)
    )
    candidate = replay_symbol((*base, *staged), promoted_activation=state.promoted_activation)
    require(compare_derived_state(state, candidate)["result"] == "NO CHANGE",
            "Class C: native structural outcome changes")
    # Before initial authority, a change to Near Miss qualifies for a separate lane.
    require(all(item.observed_at > state.events[0]["occurred_at"] for item in staged),
            "Class D: pre-activation Near Miss continuity requires a separate review")
    cursor.execute(
        """SELECT i.instrument_id, r.revision_no, r.projection_digest FROM cel_instrument i
           JOIN cel_revision r USING(instrument_id) JOIN cel_publication p USING(epoch_id,capture_id)
           WHERE i.symbol=%s AND p.epoch_id=%s AND p.publication_no<=%s
             AND NOT EXISTS (SELECT 1 FROM cel_epoch_exclusion e WHERE e.epoch_id=r.epoch_id AND e.symbol=i.symbol)
           ORDER BY r.revision_no DESC LIMIT 1""",
        (symbol, checkpoint.epoch_id, checkpoint.publication_no),
    )
    authority = cursor.fetchone()
    require(authority and authority["projection_digest"] == projection(cursor, symbol)[1],
            "Class D: persisted authority is unsealed or stale")
    sealed = ledger.read(checkpoint, symbol=symbol, _publication_cursor=cursor)
    states = order_mrz_states([row for row in sealed if row["kind"] != "OBSERVATION"], symbol)
    require(states and states[-1]["payload"].get("state"), "Class D: current sealed state is not fully witnessed")
    sealed_sources = {row["version_id"]: row["observation_event_id"] for row in sealed if row["kind"] == "OBSERVATION"}
    structural = {row["payload"]["native"]["trigger_event_id"]: row for row in sealed if row["kind"] != "OBSERVATION"}
    diffs = {}
    for before, after in zip(control.transitions, candidate.transitions, strict=True):
        require(before.formation_event_ids == after.formation_event_ids,
                "Class C: original formation support changes")
        if before.decision_event_ids == after.decision_event_ids:
            continue
        witness = structural.get(before.trigger_event_id)
        require(witness, "Class D: no original sealed decision witness")
        original = [sealed_sources.get(edge["support_version_id"]) for edge in witness["supports"]
                    if edge["role"] == "decision_observation"]
        require(tuple(original) == before.decision_event_ids, "Class D: decision witness does not match the control")
        for item in staged:
            require(item.event_id in after.decision_event_ids or len(staged) > 1,
                    "Class D: support change has no approved source")
            if item.event_id in after.decision_event_ids:
                diffs.setdefault(item.event_id, []).append({
                    "evidence_id": witness["evidence_id"], "original_version_id": witness["version_id"],
                    "original_digest": witness["digest"], "original_publication": witness["publication_no"],
                    "before_event_ids": original, "counterfactual_event_ids": list(after.decision_event_ids),
                })
    approved = []
    for packet in packets:
        payload = packet.base
        exact = read_json(packet.entry["payload"], exact=True)
        supplement = exact.get("htf_sd")
        tags = validate_evidence(supplement, payload.observed_at, payload.observation_price) if packet.has_supplement else None
        if tags is not None:
            require(all(tag["status"] in {"VALID", "UNAVAILABLE", "NOT_SUPPLIED"} for tag in tags.values())
                    and any(tag["status"] != "NOT_SUPPLIED" for tag in tags.values()),
                    "Class D: source supplement contains invalid or unavailable provenance")
        differential = diffs.get(payload.event_id, [])
        approved.append({
            "event_id": payload.event_id, "instrument_id": authority["instrument_id"], "alert_id": packet.entry["alert_id"],
            "source_ticker": packet.entry["source_ticker"], "occurred_at": payload.observed_at.isoformat(),
            "delivery_at": packet.entry["delivery_at"], "delivery_class": packet.entry["classification"],
            "payload_sha256": packet.entry["payload_sha256"], "canonical_raw": payload.model_dump(mode="json", exclude={"webhook_secret"}),
            "price_tick": str(payload.price_tick(ticks)), "prior_revision": authority["revision_no"],
            "projection_digest": authority["projection_digest"], "reconciliation_class": "B" if differential else "A",
            "decision_diffs": differential, "stdev_sha256": sha256(exact_json(supplement).encode()).hexdigest() if tags else None,
            "stdev_tags": tags,
        })
    return {"class": "B" if diffs else "A", "source_before_sha256": digest([asdict(row) for row in base]),
            "native_before_sha256": digest(state.events), "native_before_count": len(state.events),
            "sealed_before_sha256": digest(sealed),
            "pressure_before": pressure(state.active_mrz, base),
            "pressure_after": pressure(state.active_mrz, (*base, *staged))}, approved


def read_plan(settings, batch, *, restored=False):
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        read_only(conn)
        local_target(cursor, settings, batch, restored=restored)
        return plan_batch(cursor, settings, batch)


def require_reviewed_plan(batch, plan):
    payload = {key: value for key, value in plan.items() if key != "plan_digest"}
    contract = PLAN_CONTRACTS.get(plan.get("schema"))
    require(contract is not None and plan.get("plan_digest") == digest(payload) and plan.get("version") == contract
            and plan.get("status") == "ready" and plan.get("target") == batch.manifest["target"]
            and plan.get("manifest_sha256") == batch.sha and plan.get("batch_id") == batch.manifest["batch_id"]
            and plan.get("source_sha256") == batch.manifest["source_sha256"],
            "Recovery plan content does not match its reviewed digest or target")


def register(settings, batch, plan, rehearsal_bytes, signed, signature, signers, principal, backup_sha):
    require_reviewed_plan(batch, plan)
    rehearsal = read_json(rehearsal_bytes)
    require(rehearsal["status"] == "verified_complete" and rehearsal["plan_digest"] == plan["plan_digest"]
            and rehearsal["backup_sha256"] == backup_sha and rehearsal.get("result")
            and rehearsal.get("isolated_database") == batch.manifest["target"]["database"]
            and str(rehearsal.get("isolated_system_identifier", "")).isdigit()
            and rehearsal["isolated_system_identifier"] != batch.manifest["target"]["system_identifier"],
            "Rehearsal does not attest this plan, backup and isolated restore")
    verify_approval(batch, plan, rehearsal_bytes, signed, signature, Path(signers), principal, utc_now())
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        local_target(cursor, settings, batch)
        _register(cursor, batch, plan, rehearsal_bytes, signed, signature, principal, backup_sha)


def _register(cursor, batch, plan, rehearsal_bytes, signed, signature, principal, backup_sha):
    # The table constraint on 033 and the schema trigger on 034 enforce the
    # signed schema without expanding the broker's read permissions.
    approval = read_json(signed)
    packets = {packet.base.event_id: packet for packet in batch.packets}
    batch_id = batch.manifest["batch_id"]
    for item in plan["items"]:
        values = {**item, "batch_id": batch_id, "original_utf8": packets[item["event_id"]].entry["payload"].encode(),
                  "payload_sha256": bytes.fromhex(item["payload_sha256"]), "canonical_raw": Json(item["canonical_raw"]),
                  "decision_diffs": Json(item["decision_diffs"]),
                  "stdev_sha256": bytes.fromhex(item["stdev_sha256"]) if item["stdev_sha256"] else None,
                  "stdev_tags": Json(item["stdev_tags"]) if item["stdev_tags"] else None}
        cursor.execute(
            """INSERT INTO dhr.approved_event (batch_id,event_id,instrument_id,alert_id,source_ticker,occurred_at,delivery_at,
                    delivery_class,original_utf8,payload_sha256,canonical_raw,price_tick,prior_revision,projection_digest,
                    reconciliation_class,decision_diffs,stdev_sha256,stdev_tags)
               VALUES (%(batch_id)s,%(event_id)s,%(instrument_id)s,%(alert_id)s,%(source_ticker)s,%(occurred_at)s,%(delivery_at)s,
                    %(delivery_class)s,%(original_utf8)s,%(payload_sha256)s,%(canonical_raw)s,%(price_tick)s,%(prior_revision)s,
                    %(projection_digest)s,%(reconciliation_class)s,%(decision_diffs)s,%(stdev_sha256)s,%(stdev_tags)s)""",
            values,
        )
    target = batch.manifest["target"]
    cursor.execute(
        """INSERT INTO dhr.approved_batch (batch_id,target_host,target_database,target_system_identifier,target_release,
             target_schema,epoch_id,starting_publication,source_sha256,manifest_sha256,plan_sha256,rehearsal_sha256,
             backup_sha256,approval_sha256,signature_sha256,impact,approved_principal,event_count,expires_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (batch_id, target["host"], target["database"], target["system_identifier"], target["release"], plan["schema"],
         plan["epoch"], plan["checkpoint"], bytes.fromhex(plan["source_sha256"]), bytes.fromhex(batch.sha),
         bytes.fromhex(plan["plan_digest"]), sha256(rehearsal_bytes).digest(), bytes.fromhex(backup_sha),
         sha256(signed).digest(), sha256(signature).digest(), Json(plan["impact"]),
         principal, len(plan["items"]), approval["expires_at"]),
    )


def status(cursor, batch_id):
    cursor.execute(
        """SELECT k.capture_id,k.recovered_at,p.epoch_id,p.publication_no,p.recorded_at,v.verified_at,
                  encode(v.verification_sha256,'hex') AS verification_sha256,
                  encode(a.plan_sha256,'hex') AS plan_digest
           FROM dhr.approved_batch a LEFT JOIN dhr.committed_batch k USING(batch_id)
           LEFT JOIN cel_publication p USING(capture_id) LEFT JOIN dhr.verified_batch v USING(batch_id)
           WHERE a.batch_id=%s""", (batch_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return {"status": "prepared"}
    state = ("verified_complete" if row["verified_at"] else "sealed_awaiting_verification" if row["publication_no"]
             else "committed_awaiting_seal" if row["capture_id"] else "approved")
    return {"status": state, **dict(row)}


def execute(settings, batch, plan, *, interrupt=None, restored=False):
    require_reviewed_plan(batch, plan)
    batch_id = batch.manifest["batch_id"]
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        local_target(cursor, settings, batch, restored=restored)
        assert_fence(cursor)
        recovery_schema(cursor, plan)
        prior = status(cursor, batch_id)
        require(prior.get("plan_digest") == plan["plan_digest"], "No matching signed database approval")
        if prior.get("capture_id"):
            return prior
        for symbol in batch.symbols:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (symbol,))
        fresh = plan_batch(cursor, settings, batch)
        require(fresh == plan and fresh["status"] == "ready", "Recovery baseline changed; replan and obtain new approval")
        context = open_capture(cursor, plan["epoch"], "recovery", f"dhr:{batch_id}")
        cursor.execute(
            "INSERT INTO dhr.committed_batch (batch_id,capture_id) VALUES (%s,%s) RETURNING recovered_at",
            (batch_id, context.capture_id),
        )
        recovered_at = cursor.fetchone()["recovered_at"]
        if interrupt:
            interrupt("allocated")
        for symbol in batch.symbols:
            packets = [packet for packet in batch.packets if packet.base.symbol == symbol]
            for packet in packets:
                insert_observation(cursor, packet, settings.symbol_ticks, recovered_at)
                if interrupt:
                    interrupt("observation")
            cursor.execute("SELECT * FROM public.observations WHERE symbol=%s", (symbol,))
            observations = tuple(map(observation_from_row, cursor.fetchall()))
            item = next(row for row in plan["items"] if row["event_id"] == packets[0].base.event_id)
            stage_observation_revision(cursor, context, item["instrument_id"], symbol, observations,
                                       [packet.base.event_id for packet in packets])
            if interrupt:
                interrupt("revision")
            for packet in packets:
                if packet.has_supplement:
                    insert_receipt(cursor, packet, context.capture_id, recovered_at)
                    if interrupt:
                        interrupt("receipt")
        require(check_recovery_capture(cursor, context.capture_id) is None, "Precommit recovery integrity failed")
        return status(cursor, batch_id)


def insert_observation(cursor, packet, ticks, recovered_at):
    base = packet.base
    cursor.execute(
        """INSERT INTO public.observations (event_id,schema_version,symbol,route,observation_type,observation_price,
                     observation_price_tick,ipda_20w_high,ipda_20w_low,observed_at,received_at,raw_payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (base.event_id, base.schema_version, base.symbol, base.route.value, base.observation_type.value,
         base.observation_price, base.price_tick(ticks), base.ipda_20w_high, base.ipda_20w_low,
         base.observed_at, recovered_at, Json(base.model_dump(mode="json", exclude={"webhook_secret"}))),
    )


def insert_receipt(cursor, packet, capture_id, recovered_at):
    base = packet.base
    supplement = read_json(packet.entry["payload"], exact=True)["htf_sd"]
    source = exact_json(supplement)
    tags = validate_evidence(supplement, base.observed_at, base.observation_price)
    cursor.execute(
        """INSERT INTO public.stdev_observation_receipt (event_id,source_hash,source_json,evidence_version,
                     reference_policy,methodology,observation_price,observed_at,received_at,timeframes,capture_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (base.event_id, sha256(source.encode()).hexdigest(), source, supplement["version"], supplement["reference_policy"],
         METHODOLOGY, base.observation_price, base.observed_at, recovered_at, Json(tags), capture_id),
    )


class VerificationHold(ValueError):
    """Independent verification stopped after a source capture committed."""

    def __init__(self, code, capture_id):
        super().__init__(f"Integrity hold: {code}")
        self.code = code
        self.capture_id = capture_id


def write_hold(directory, batch_id, hold):
    """Write a new verifier-owned receipt without altering any database evidence."""
    import os
    import stat

    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "The verifier needs an owner-only audit directory")
    path = directory / f"{batch_id}.{hold.capture_id}.{uuid4()}.hold.json"
    receipt = {"status": "integrity_hold", "reason": hold.code, "batch_id": batch_id,
               "capture_id": str(hold.capture_id), "recorded_at": utc_now().isoformat()}
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
        file.write(json_text(receipt) + "\n")
        file.flush()
        os.fsync(file.fileno())
    return receipt


def verify_check(ok, state, code):
    if not ok:
        raise VerificationHold(code, state["capture_id"])


def verify(settings, batch, plan, *, restored=False):
    require_reviewed_plan(batch, plan)
    ledger = CanonicalEvidenceLedger(settings.database_url)
    batch_id = batch.manifest["batch_id"]
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        conn.set_session(isolation_level="REPEATABLE READ")
        local_target(cursor, settings, batch, restored=restored)
        recovery_schema(cursor, plan)
        current = status(cursor, batch_id)
        require(current.get("plan_digest") == plan["plan_digest"], "Verification plan mismatch")
        if current["status"] != "sealed_awaiting_verification":
            return current
        problem = check_recovery_capture(cursor, current["capture_id"])
        verify_check(not problem, current, "capture_digest_mismatch")
        before = Checkpoint(plan["epoch"], plan["checkpoint"])
        after = Checkpoint(current["epoch_id"], current["publication_no"])
        verification = {}
        for symbol in batch.symbols:
            old = ledger.read(before, symbol=symbol, _publication_cursor=cursor)
            new = ledger.read(after, symbol=symbol, _publication_cursor=cursor)
            ids = {packet.base.event_id for packet in batch.packets if packet.base.symbol == symbol}
            additions = [row for row in new if row["observation_event_id"] in ids]
            old_versions = [row for row in new if row["observation_event_id"] not in ids]
            verify_check(digest(old) == plan["impact"][symbol]["sealed_before_sha256"] and old_versions == old
                    and {row["observation_event_id"] for row in additions} == ids
                    and current["recovered_at"] <= current["recorded_at"],
                    current, "sealed_evidence_or_timestamp_changed")
            # These are evaluated at the exact recovery seal rather than a moving native head.
            from app.cel_replay import CanonicalReplay
            replay = CanonicalReplay(ledger, symbol, after, _publication_cursor=cursor)
            frozen = DerivedStateReconciler._read_symbol(cursor, symbol)
            prior_count = plan["impact"][symbol]["native_before_count"]
            verify_check(digest(frozen.events[:prior_count]) == plan["impact"][symbol]["native_before_sha256"],
                         current, "retained_native_authority_changed")
            states = order_mrz_states([row for row in new if row["kind"] != "OBSERVATION"], symbol)
            active = dict(states[-1]["payload"]["state"])
            for key in ("activated_at", "formation_started_at", "formation_completed_at"):
                if active.get(key) is not None:
                    active[key] = time_value(active[key])
            actual_pressure = pressure(active_from_row(active), tuple(obs for obs, _ in replay.observations))
            verify_check(read_json(json_text(actual_pressure)) == plan["impact"][symbol]["pressure_after"],
                         current, "pressure_projection_changed")
            verification[symbol] = digest(new)
        cursor.execute("SELECT 1 FROM web_push_notifications WHERE source_trigger_event_id=ANY(%s)", (batch.ids,))
        verify_check(not cursor.fetchone(), current, "recovery_notification_found")
        result_hash = digest({"capture_id": current["capture_id"], "seal": after.token, "protected": verification})
        cursor.execute(
            """INSERT INTO dhr.verified_batch(batch_id,epoch_id,publication_no,verification_sha256)
               VALUES (%s,%s,%s,%s) ON CONFLICT (batch_id) DO NOTHING""",
            (batch_id, after.epoch_id, after.publication_no, bytes.fromhex(result_hash)),
        )
        return status(cursor, batch_id)


def local_rehearsal(settings, authorizer, writer, verifier, batch, expected, backup, checksum):
    """Run the same services on an independently restored, isolated database."""
    from scripts.recover_observation_batch import verify_archive

    verify_archive(backup, checksum, batch.manifest["target"])
    actual = read_plan(settings, batch, restored=True)
    require(actual == expected and actual["status"] == "ready", "Isolated restore differs from the reviewed plan")
    trial_roles = (settings, authorizer, writer, verifier)
    peers = []
    for role in trial_roles:
        with transaction(role.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
            actual_db = local_target(cursor, role, batch, restored=True)
            peers.append((actual_db["database"], actual_db["system_identifier"]))
    require(len(set(peers)) == 1, "All rehearsal roles must use the same isolated restore")
    # This unpublished authorization is fixture-only and cannot be replayed against
    # the target system. The real registration path verifies the operator signature.
    claim = json_text({"expires_at": (utc_now() + timedelta(minutes=15)).isoformat(),
                       "mode": "isolated-rehearsal", "target": peers[0]}).encode()
    with transaction(authorizer.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        local_target(cursor, authorizer, batch, restored=True)
        _register(cursor, batch, expected, claim, claim, b"isolated-rehearsal", "isolated-rehearsal", checksum)
    execute(writer, batch, expected, restored=True)
    sealed = CanonicalEvidenceLedger(settings.database_url).publish_next()
    require(sealed is not None, "The isolated publisher did not seal the recovery")
    outcome = verify(verifier, batch, expected, restored=True)
    require(outcome["status"] == "verified_complete", "The isolated verification is incomplete")
    return {"status": outcome["status"], "plan_digest": expected["plan_digest"], "backup_sha256": checksum,
            "isolated_database": peers[0][0], "isolated_system_identifier": peers[0][1], "publication": sealed.token,
            "result": outcome["verification_sha256"]}


def main():
    import argparse
    import os
    import sys
    from dataclasses import replace

    from scripts.recovery_manifest import approval_payload, load_batch
    from scripts.recover_observation_batch import verify_archive

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", default="plan", choices=(
        "plan", "rehearse", "signing-request", "register", "execute", "status", "verify",
    ))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    for option in ("plan", "rehearsal", "approval", "signature", "backup"):
        parser.add_argument(f"--{option}", type=Path)
    parser.add_argument("--backup-sha")
    parser.add_argument("--expires-at")
    parser.add_argument("--audit-dir", type=Path)
    args = parser.parse_args()
    try:
        batch = load_batch(args.manifest.read_bytes(), args.source.read_bytes())
        UUID(batch.manifest["batch_id"])
        if args.mode == "signing-request":
            plan = read_json(args.plan.read_bytes())
            require_reviewed_plan(batch, plan)
            raw = args.rehearsal.read_bytes()
            trial = read_json(raw)
            require(plan["status"] == "ready" and trial["status"] == "verified_complete"
                    and trial["plan_digest"] == plan["plan_digest"], "Exact successful rehearsal required")
            require(time_value(args.expires_at) > utc_now(), "Signing request is expired")
            result = approval_payload(batch, plan, raw, args.expires_at)
        else:
            settings = Settings.from_env()
            require(settings.app_env in {"development", "test"}, "DHR-1C is local only")
            if args.mode == "plan":
                result = read_plan(settings, batch)
            elif args.mode == "status":
                with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
                    read_only(conn)
                    local_target(cursor, settings, batch)
                    result = status(cursor, batch.manifest["batch_id"])
                    if result["status"] == "committed_awaiting_seal":
                        from app.cel import _check_capture
                        problem = _check_capture(cursor, result["capture_id"], origin="recovery")
                        if problem and not problem.startswith("waiting for"):
                            result = {**result, "status": "integrity_hold", "reason": problem}
                    if args.audit_dir and result["status"] == "sealed_awaiting_verification":
                        pattern = f"{batch.manifest['batch_id']}.{result['capture_id']}.*.hold.json"
                        if any(args.audit_dir.glob(pattern)):
                            result = {**result, "status": "integrity_hold", "reason": "independent_verification_failed"}
            else:
                plan = read_json(args.plan.read_bytes())
                if args.mode == "rehearse":
                    roles = [replace(settings, database_url=os.environ[f"DHR_REHEARSAL_{role}_DSN"])
                             for role in ("AUTHORIZER", "WRITER", "VERIFIER")]
                    result = local_rehearsal(settings, *roles, batch, plan, args.backup, args.backup_sha)
                elif args.mode == "register":
                    from scripts.recover_observation_batch import protected_file
                    policy = read_json(protected_file(Path("/etc/edge2/dhr-local-signers.json")).read_bytes())
                    signers = protected_file(Path(policy["allowed_signers"]))
                    backup = verify_archive(args.backup, args.backup_sha, batch.manifest["target"])
                    expiry = time_value(read_json(args.approval.read_bytes())["expires_at"])
                    require(expiry <= time_value(backup["created_at"]) + timedelta(hours=24),
                            "The operator approval outlives the rehearsed backup")
                    register(settings, batch, plan, args.rehearsal.read_bytes(), args.approval.read_bytes(),
                             args.signature.read_bytes(), signers, policy["principal"], args.backup_sha)
                    result = {"status": "approved"}
                elif args.mode == "execute":
                    result = execute(settings, batch, plan)
                else:
                    require(args.audit_dir and args.audit_dir.is_dir(), "An owner-only verifier audit directory is required")
                    try:
                        result = verify(settings, batch, plan)
                    except VerificationHold as hold:
                        result = write_hold(args.audit_dir, batch.manifest["batch_id"], hold)
        print(json.dumps(read_json(json_text(result)), indent=2, sort_keys=True))
        state = result.get("status")
        if state in {"blocked", "integrity_hold"}:
            return 2
        if args.mode in {"execute", "verify"} and state != "verified_complete":
            return 3
        return 0
    except (ValueError, Error, KeyError, OSError, AttributeError) as exc:
        if isinstance(exc, ValueError):
            print(str(exc), file=sys.stderr)
        else:
            print(f"DHR operation stopped ({type(exc).__name__}); inspect trusted service logs", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
