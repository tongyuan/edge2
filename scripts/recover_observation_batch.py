#!/usr/bin/env python3
"""Plan, rehearse, authorize and verify an observation-first DHR batch."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from getpass import getuser
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from urllib.request import ProxyHandler, build_opener

from psycopg2 import Error as DatabaseError, sql
from psycopg2.extensions import parse_dsn
from psycopg2.extras import Json, RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.cel import CanonicalEvidenceLedger, Checkpoint, PUBLISHER_LEASE
from app.cel_capture import CelIntegrityError, GATE, capture_revision, digest, json_text, open_capture
from app.config import Settings
from app.db import transaction
from app.domain import Observation
from app.repository import EdgeRepository, observation_from_row
from app.state_engine import replay_symbol
from app.validation import normalize_symbol
from scripts.recover_historical_observations import _rows, _snapshot
from scripts.recovery_manifest import (
    IDENTITY, VERSION, approval_payload, file_hash, load_batch, read_json,
    source_entries, time_value, verify_approval,
)

POLICY = Path("/etc/edge2/dhr-policy.json")
SCHEMA = "032_cat_historical_recovery_audit.sql"
STABLE = (
    "instruments", "saved_symbol_groups", "ingestion_rejections", "ingestion_metrics",
    "active_mrz", "mrz_events", "mrz_production_confirmations", "operator_mrz_promotions",
    "structural_developments", "structural_transitions", "structural_transition_review_history",
    "primary_hypothesis_history", "symbol_primary_hypotheses", "stdev_observation_receipt",
    "notification_preferences", "web_push_notifications", "web_push_delivery_attempts",
    "web_push_subscriptions", "web_push_notification_cutovers", "structural_development_alert_release",
    "cel_instrument", "cel_epoch_exclusion", "cel_baseline_ref", "cel_mss_scope", "cel_mss",
    "cel_pivot", "cel_pivot_version", "cel_pivot_scope", "cel_pivot_consumption", "cel_opportunity_state",
)
APPEND = ("observations", "current_production_near_miss_episodes", "cel_capture", "cel_revision",
          "cel_evidence", "cel_version", "cel_source_alias", "cel_support", "cel_publication")
NEAR_MISS = "current_production_near_miss_episodes"


def utc_now():
    return datetime.now(timezone.utc)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def identity(cursor):
    cursor.execute("""SELECT current_database() AS database, system_identifier::text,
                      current_setting('listen_addresses') AS listen_addresses,
                      pg_is_in_recovery() AS replica FROM pg_control_system()""")
    return dict(cursor.fetchone())


def assert_isolated(cursor, target, dsn):
    actual = identity(cursor)
    dsn_options = parse_dsn(dsn)
    peer = dsn_options.get("host", "")
    require(peer.startswith("/") and not dsn_options.get("hostaddr") and not dsn_options.get("service")
            and actual["listen_addresses"] == "" and not actual["replica"]
            and actual["system_identifier"] != target["system_identifier"]
            and actual["database"].startswith("dhr_"), "Rehearsal requires a separate, socket-only dhr_ database")
    return actual


def protected_file(path):
    # Inspect the resolved ancestry as well as the file. A valid signature is not
    # meaningful if the execution account can replace its trusted verifier.
    resolved = path.resolve(strict=True)
    for part in {path, *path.parents, resolved, *resolved.parents}:
        info = part.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, "Deployment trust files must be root-controlled")
    require(stat.S_ISREG(resolved.stat().st_mode), "Expected a regular deployment trust file")
    return resolved


def production_identity(cursor, settings, target, *, check_health=True):
    actual = identity(cursor)
    require(settings.app_env == "production" and socket.gethostname() == target["host"]
            and not actual["replica"] and all(actual[key] == target[key] for key in ("database", "system_identifier")),
            "Current host or database is not the authoritative production target")
    policy = read_json(protected_file(POLICY).read_bytes())
    require(policy["target"] == target, "Target does not match the deployment policy")
    result = subprocess.run(["docker", "inspect", "--format",
                             '{{index .Config.Labels "org.opencontainers.image.revision"}}', policy["container"]],
                            capture_output=True, text=True, check=True, timeout=10)
    require(result.stdout.strip() == target["release"], "Deployed application revision changed")
    if check_health:
        url = policy["health_url"]
        require(re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+/health", url), "Health must use the loopback service")
        with build_opener(ProxyHandler({})).open(url, timeout=5) as response:
            health = read_json(response.read())
        cel = health.get("cel", {})
        require(all(health.get(key) == "ok" for key in ("status", "application", "database"))
                and cel.get("status") == "ready" and cel.get("publisher") == "active"
                and cel.get("sealed_evidence") == "available" and cel.get("pending_captures") == 0,
                "Production application, database or managed CEL publisher is not healthy")
        cursor.execute("""SELECT head, EXISTS (SELECT 1 FROM pg_locks
                          WHERE locktype='advisory' AND granted AND objsubid=2 AND classid=%s AND objid=%s
                          AND database=(SELECT oid FROM pg_database WHERE datname=current_database())) AS leased
                          FROM cel_epoch WHERE active""",
                       PUBLISHER_LEASE)
        owner = cursor.fetchone()
        require(owner and owner["leased"] and cel.get("checkpoint_number") == owner["head"],
                "Managed publisher or served checkpoint does not match the target database")
    return policy


def assert_fence(cursor):
    cursor.execute("SET LOCAL lock_timeout = '3s'")
    cursor.execute("SET LOCAL statement_timeout = '60s'")
    cursor.execute("SELECT pg_try_advisory_xact_lock(%s,%s) AS locked", GATE)
    require(cursor.fetchone()["locked"], "Canonical writes or another recovery are in progress. Retry preflight.")


def epoch_state(cursor):
    cursor.execute("SELECT max(version) AS version FROM schema_migrations")
    require(cursor.fetchone()["version"] == SCHEMA, "Database schema is outside the validated recovery contract")
    cursor.execute("""SELECT e.epoch_id AS epoch, e.head AS checkpoint,
                       EXISTS (SELECT 1 FROM cel_mss_scope s WHERE s.epoch_id=e.epoch_id) AS mss,
                       EXISTS (SELECT 1 FROM cel_publication p WHERE p.epoch_id=e.epoch_id
                               AND p.publication_no=e.head) AS sealed,
                       (SELECT count(*) FROM cel_capture c LEFT JOIN cel_publication p USING (capture_id)
                        WHERE c.epoch_id=e.epoch_id AND p.capture_id IS NULL) AS pending
                      FROM cel_epoch e WHERE e.active""")
    state = cursor.fetchone()
    require(state and state["mss"] and state["sealed"] and not state["pending"],
            "A sealed active CEL/MSS epoch without pending captures is required")
    return {key: state[key] for key in ("epoch", "checkpoint")}


def select_events(cursor, ids):
    cursor.execute("SELECT * FROM observations WHERE event_id=ANY(%s)", (ids,))
    return {row["event_id"]: row for row in cursor.fetchall()}


def same_observation(row, base):
    return row is not None and all(row[field] == getattr(base, field) for field in IDENTITY)


def plan_batch(cursor, batch, settings):
    state = epoch_state(cursor)
    cursor.execute("SELECT row_to_json(p)::text AS value FROM notification_preferences p")
    preferences = cursor.fetchall()
    require(len(preferences) == 1, "Notification preferences are unavailable")
    existing = select_events(cursor, batch.ids)
    cursor.execute("""SELECT DISTINCT event_id, sanitized_payload->>'event_id' AS embedded
                      FROM ingestion_rejections WHERE event_id=ANY(%s)
                      OR sanitized_payload->>'event_id'=ANY(%s)""", (batch.ids, batch.ids))
    rejected = {value for row in cursor.fetchall() for value in row.values() if value}
    blockers = {}
    for packet in batch.packets:
        event = packet.base.event_id
        reasons = []
        if event in existing:
            reasons.append("already_present" if same_observation(existing[event], packet.base) else "identity_conflict")
        if event in rejected:
            reasons.append("existing_rejection")
        if packet.has_supplement:
            reasons.append("stdev_atomic_membership_unsupported")
        if reasons:
            blockers[event] = reasons
    inputs = {}
    for symbol in batch.symbols:
        packets = [p for p in batch.packets if p.base.symbol == symbol]
        if any(p.base.event_id in blockers for p in packets):
            try:
                _snapshot(cursor, symbol)
            except ValueError as exc:
                for packet in packets:
                    blockers.setdefault(packet.base.event_id, []).append(str(exc))
            continue
        try:
            inputs[symbol] = check_symbol(cursor, symbol, packets, state["epoch"], settings)
        except ValueError as exc:
            for packet in packets:
                blockers[packet.base.event_id] = [str(exc)]

    facts = {"version": VERSION, "batch_id": batch.manifest["batch_id"], "target": batch.manifest["target"],
             "manifest_sha256": batch.sha, "source_sha256": batch.manifest["source_sha256"],
             "event_ids": batch.ids, "schema": SCHEMA, **state,
             "input_fingerprints": {symbol: digest(data) for symbol, data in inputs.items()},
             "notification_preferences_sha256": digest(preferences), "blockers": blockers}
    return {**facts, "plan_digest": digest(facts), "status": "blocked" if blockers else "ready"}


def check_symbol(cursor, symbol, packets, epoch, settings):
    baseline = _snapshot(cursor, symbol)
    cursor.execute("""SELECT c.instrument_id FROM instruments i JOIN cel_instrument c USING(symbol)
                      JOIN symbol_primary_hypotheses p USING(symbol) WHERE i.symbol=%s AND NOT EXISTS
                      (SELECT 1 FROM cel_epoch_exclusion x WHERE x.epoch_id=%s AND x.symbol=i.symbol)""",
                   (symbol, epoch))
    source = cursor.fetchone()
    tickers = {row["event_id"].split("|", 1)[0] for row in baseline["observations"]}
    require(source and len(tickers) == 1 and all(p.entry["source_ticker"] in tickers for p in packets),
            "qualified_canonical_source_unavailable")
    observations = [observation_from_row(row) for row in baseline["observations"]]
    last_id = max(row.id for row in observations)
    now = utc_now()
    ticks = []
    for offset, packet in enumerate(packets, 1):
        require(packet.base.observed_at < now, "original_occurrence_is_not_historical")
        tick = packet.base.price_tick(settings.symbol_ticks)
        ticks.append(tick)
        observations.append(Observation(id=last_id + offset, received_at=now, observation_price_tick=tick,
                                        **{key: getattr(packet.base, key) for key in IDENTITY}))
        replay = replay_symbol(observations)
        require(not replay.transitions and not replay.active_mrz, "mrz_or_structural_reconciliation_required")
    return {**baseline, **source, "price_ticks": ticks}


def read_plan(settings, batch, isolated):
    with transaction(settings.database_url) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            if isolated:
                assert_isolated(cursor, batch.manifest["target"], settings.database_url)
            else:
                production_identity(cursor, settings, batch.manifest["target"])
            return {**plan_batch(cursor, batch, settings), "mode": "isolated-plan" if isolated else "production-plan"}


def inventory(cursor):
    rows = {}
    cursor.execute("""SELECT name FROM unnest(ARRAY[
        'unified_mss_notification_cutover','unified_mss_notification_eligibility',
        'mss_invalidation_notification_cutover','mss_invalidation_notification_eligibility'
        ]) name WHERE to_regclass('public.' || name) IS NOT NULL""")
    stable_notifications = [row["name"] for row in cursor.fetchall()]
    for table in (*STABLE, *stable_notifications, *APPEND):
        cursor.execute(sql.SQL("SELECT to_jsonb(t)::text AS row FROM {} AS t").format(sql.Identifier(table)))
        rows[table] = Counter(sha256(item["row"].encode()).hexdigest() for item in cursor)
    return rows


def compare(before, after, *, sealed):
    additions = {}
    for name in before:
        require(not before[name] - after[name], f"Existing evidence changed in {name}")
        additions[name] = sum((after[name] - before[name]).values())
        require(not additions[name] or name in APPEND, f"Unexpected historical mutation in {name}")
    require(additions["cel_publication"] == int(sealed), "Unexpected CEL checkpoint change")
    return {name: {"before": sum(before[name].values()), "added": count,
                   "before_sha256": digest(sorted(before[name].items())),
                   "after_sha256": digest(sorted(after[name].items()))} for name, count in additions.items()}


def get_audit(cursor, batch):
    cursor.execute("""SELECT plan_digest, impact, recorded_at FROM cat_historical_recovery_audit
                      WHERE impact->>'version'=%s AND impact->>'batch_id'=%s""",
                   (VERSION, batch.manifest["batch_id"]))
    rows = cursor.fetchall()
    require(len(rows) <= 1, "Conflicting audit records for this batch")
    if rows:
        require(rows[0]["impact"]["manifest_sha256"] == batch.sha, "Batch ID already used with a different manifest")
        return rows[0]
    return None


def receipt(cursor, batch, audit):
    impact = audit["impact"]
    existing = select_events(cursor, batch.ids)
    require(all(same_observation(existing.get(p.base.event_id), p.base)
                and existing[p.base.event_id]["received_at"] > p.base.observed_at for p in batch.packets),
            "Audited recovery no longer matches canonical observation evidence")
    cursor.execute("""SELECT p.publication_no, p.recorded_at, c.epoch_id FROM cel_capture c
                      LEFT JOIN cel_publication p USING (capture_id)
                      WHERE c.capture_id=%s AND c.origin='late' AND c.operation_key=%s""",
                   (impact["capture_id"], f"dhr:{impact['batch_id']}"))
    publication = cursor.fetchone()
    require(publication is not None, "The audit capture no longer matches the approved recovery")
    if publication["publication_no"] is None:
        publication = None
    else:
        require(publication["publication_no"] > impact["starting_checkpoint"] and all(
            publication["recorded_at"] >= row["received_at"] for row in existing.values()),
            "Recovery was sealed before the recorded receipt or starting checkpoint")
        cursor.execute("""SELECT EXISTS (SELECT 1 FROM cel_mss WHERE epoch_id=%s AND publication_no=%s)
                          OR EXISTS (SELECT 1 FROM cel_opportunity_state WHERE epoch_id=%s AND publication_no=%s)
                          AS changed""", (publication["epoch_id"], publication["publication_no"]) * 2)
        require(not cursor.fetchone()["changed"], "Recovery publication has an unexpected MSS or opportunity record")
    cursor.execute("SELECT EXISTS (SELECT 1 FROM web_push_notifications WHERE source_trigger_event_id=ANY(%s)) AS found",
                   (batch.ids,))
    require(not cursor.fetchone()["found"], "A recovered event has an unexpected notification record")
    cursor.execute("""SELECT v.observation_event_id AS event_id, count(*) AS versions FROM cel_version v
                      JOIN cel_revision r USING (epoch_id,instrument_id,revision_no)
                      WHERE r.capture_id=%s AND v.observation_event_id=ANY(%s)
                      GROUP BY v.observation_event_id""", (impact["capture_id"], batch.ids))
    require({row["event_id"]: row["versions"] for row in cursor.fetchall()} == dict.fromkeys(batch.ids, 1),
            "Recovered CEL receipt membership is incomplete or ambiguous")
    return {"status": "sealed" if publication else "awaiting-managed-publication", **impact,
            "recorded_at": audit["recorded_at"], "publication": publication,
            "observations": {eid: {"occurred_at": row["observed_at"], "received_at": row["received_at"]}
                             for eid, row in existing.items()}}


def ingest(cursor, conn, settings, batch, plan, rehearsal=None, authorization=None):
    before = inventory(cursor)
    before_near = {symbol: _rows(cursor, NEAR_MISS, symbol) for symbol in batch.symbols}
    capture = open_capture(cursor, plan["epoch"], "late", f"dhr:{plan['batch_id']}")
    repo = EdgeRepository(settings.database_url)
    near_changes = {}
    for symbol in batch.symbols:
        packets = [p for p in batch.packets if p.base.symbol == symbol]
        for packet in packets:
            result = repo._ingest(packet.base, packet.base.price_tick(settings.symbol_ticks),
                                  connection=conn, historical_recovery=True)
            require(result.accepted and not result.replay.transitions and not result.replay.active_mrz,
                    f"Unexpected canonical replay result for {packet.base.event_id}")
        final = _snapshot(cursor, symbol)
        previous_ids = {row["id"] for row in before_near[symbol]}
        added = [row for row in final["episodes"] if row["id"] not in previous_ids]
        require(all(not row["deliverable"] for row in added), "A historical Near Miss became deliverable")
        observations = tuple(observation_from_row(row) for row in final["observations"])
        event_ids = {row.event_id for row in observations}
        require(all(set(row["canonical_supporting_observation_ids"]) <= event_ids for row in added),
                "Near Miss contains an unresolved canonical support reference")
        near_changes[symbol] = sorted(({
            "candidate_identity": row["canonical_candidate_identity"],
            "range": [row["canonical_candidate_lower"], row["canonical_candidate_upper"]],
            "allowance": row["canonical_minimum_required_allowance_pct"],
            "supporting_events": row["canonical_supporting_observation_ids"],
        } for row in added), key=json_text)
        capture_revision(cursor, capture, symbol, observations, result.replay, None,
                         recovered_observation_ids=tuple(p.base.event_id for p in packets))
    evidence = compare(before, inventory(cursor), sealed=False)
    require(evidence["observations"]["added"] == len(batch.ids) and evidence["cel_capture"]["added"] == 1
            and evidence["cel_revision"]["added"] == len(batch.symbols)
            and all(evidence[name]["added"] == len(batch.ids) for name in ("cel_version", "cel_evidence"))
            and all(not evidence[name]["added"] for name in ("cel_source_alias", "cel_support"))
            and evidence[NEAR_MISS]["added"] == sum(map(len, near_changes.values())),
            "Recovery wrote outside its reviewed observation, Near Miss and capture scope")
    shape = {"near_miss": read_json(json_text(near_changes)),
             "appended_rows": {name: evidence[name]["added"] for name in APPEND if name != "cel_publication"}}
    if rehearsal:
        require(shape == rehearsal["impact"], "Execution differs from the reviewed rehearsal")
    impact = {"version": VERSION, "batch_id": plan["batch_id"], "manifest_sha256": batch.sha,
              "capture_id": capture.capture_id, "event_ids": batch.ids, "plan_digest": plan["plan_digest"],
              "starting_checkpoint": plan["checkpoint"], "impact": shape, "evidence_before_commit": evidence,
              "authorization": authorization}
    cursor.execute("""INSERT INTO cat_historical_recovery_audit
                       (plan_digest,source_sha256,packets,excluded_mrz_event_keys,impact)
                       VALUES (%s,%s,%s,%s,%s)""",
                   (plan["plan_digest"], plan["source_sha256"],
                    Json([{k: v for k, v in p.entry.items() if k != "payload"} for p in batch.packets]), [], Json(impact)))
    outcome = receipt(cursor, batch, get_audit(cursor, batch))
    return outcome, before


def verify_archive(path, checksum, target):
    require(re.fullmatch(r"[a-f0-9]{64}", checksum) and file_hash(path) == checksum, "Backup checksum mismatch")
    listing = subprocess.run(["pg_restore", "--list", str(path.resolve())], capture_output=True, text=True,
                             check=True, timeout=30, env={**os.environ, "TZ": "UTC", "LC_ALL": "C"}).stdout
    stamp = re.search(r"^; Archive created at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC$", listing, re.M)
    db = re.search(r"^; +dbname: ([^\n]+)$", listing, re.M)
    require(stamp and db and db[1] == target["database"], "Archive lacks the reviewed database identity or date")
    created = time_value(stamp[1] + "+00:00")
    require(timedelta(0) <= utc_now() - created < timedelta(hours=24), "Backup is older than 24 hours or future-dated")
    return {"sha256": checksum, "created_at": created.isoformat(), "database": db[1]}


def assert_safe_rehearsal(settings, cursor, target):
    actual = assert_isolated(cursor, target, settings.database_url)
    require(settings.app_env != "production", "Rehearsal requires a local application environment")
    return actual


def intelligence_snapshot(settings, batch, evaluated_at):
    from app.cel_opportunities import OpportunityEvidence
    from app.structure_breadth import CATEGORIES, StructureBreadth
    from app.unified_mss import UnifiedMssEvidence, aggregate_mss_groups

    ledger = CanonicalEvidenceLedger(settings.database_url)
    with ledger._read() as cursor:
        state = epoch_state(cursor)
        checkpoint = Checkpoint(state["epoch"], state["checkpoint"])
        sealed = OpportunityEvidence(ledger, checkpoint, live=True)
        cursor.execute("SELECT id, name, member_symbols FROM saved_symbol_groups ORDER BY id")
        groups = cursor.fetchall()
        symbols = sorted(set(batch.symbols).union(normalize_symbol(s) for group in groups for s in group["member_symbols"]))
        canonical = UnifiedMssEvidence(ledger).project(cursor, sealed, sealed._scope(cursor), symbols, include_regime=True, as_of=evaluated_at)
        state_digest = digest({symbol: {key: data[key] for key in (
            "migration_regime", "mss_history", "invalidation_events", "intact_counts",
        )} for symbol, data in canonical.items()})
        breadth = StructureBreadth(ledger, checkpoint, live=True).read(evaluated_at, cursor=cursor)["windows"]
        classified = {window: {scope: {kind: summary["contributors"][kind] for kind in CATEGORIES}
                       for scope, summary in {"all": data["summary"], **data["groups"]}.items()}
                      for window, data in breadth.items()}
        return {"intelligence_sha256": state_digest, "structural_contributors_sha256": digest(classified),
                "structure_breadth": {window: {"all": data["summary"], "groups": data["groups"]}
                                      for window, data in breadth.items()},
                "mss_and_current_opportunities": {window: aggregate_mss_groups(groups, canonical, window, evaluated_at)
                                                  for window in breadth}}


def rehearse(settings, batch, archive, checksum, expected):
    target = batch.manifest["target"]
    backup = verify_archive(archive, checksum, target)
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        instance = assert_safe_rehearsal(settings, cursor, target)
        cursor.execute("SELECT to_regclass('public.schema_migrations') IS NULL AS empty")
        require(cursor.fetchone()["empty"], "Use a fresh disposable database for the restore rehearsal")
        cursor.execute("SELECT count(*) AS objects FROM pg_class WHERE relnamespace='public'::regnamespace")
        require(cursor.fetchone()["objects"] == 0, "Rehearsal database contains existing user relations")

    address = parse_dsn(settings.database_url)
    # Supply only the verified local socket settings to the separate restore process.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGHOST=address["host"], PGDATABASE=instance["database"],
               PGPORT=address.get("port", "5432"), PGUSER=address.get("user", getuser()))
    subprocess.run(["pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--no-acl",
                    "--dbname", instance["database"], str(archive.resolve())],
                   env=env, capture_output=True, check=True, timeout=600)
    require(file_hash(archive) == checksum, "Backup bytes changed during restore")
    evaluated_at = utc_now()
    intelligence_before = intelligence_snapshot(settings, batch, evaluated_at)
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        assert_safe_rehearsal(settings, cursor, target)
        assert_fence(cursor)
        plan = plan_batch(cursor, batch, settings)
        require(plan["status"] == "ready", "Restored plan blocks this batch: " + json_text(plan["blockers"]))
        require(expected["mode"] == "production-plan" and plan["plan_digest"] == expected["plan_digest"],
                "Restored baseline differs from the authoritative production plan")
        applied, before = ingest(cursor, conn, settings, batch, plan)
    checkpoint = CanonicalEvidenceLedger(settings.database_url).publish_next()
    require(checkpoint and checkpoint.publication_no == plan["checkpoint"] + 1,
            "Isolated CEL publication did not seal the expected checkpoint")
    intelligence_after = intelligence_snapshot(settings, batch, evaluated_at)
    require(all(intelligence_before[key] == intelligence_after[key] for key in (
        "intelligence_sha256", "structural_contributors_sha256", "mss_and_current_opportunities",
    )), "Recovered observations unexpectedly changed structural or opportunity intelligence")
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        actual = receipt(cursor, batch, get_audit(cursor, batch))
        sealed = compare(before, inventory(cursor), sealed=True)
        require(actual["status"] == "sealed" and actual["capture_id"] == applied["capture_id"],
                "Isolated publication does not match the recovered capture")
        return {"status": "passed", "manifest_sha256": batch.sha, "plan_digest": plan["plan_digest"],
                "isolated_system_identifier": instance["system_identifier"], "backup": backup,
                "publication": actual["publication"], "observations": actual["observations"],
                "impact": actual["impact"], "evidence": sealed,
                "intelligence": {"evaluated_at": evaluated_at, "before": intelligence_before, "after": intelligence_after}}


def verify_rehearsal(batch, plan, raw):
    trial = read_json(raw)
    require(plan["mode"] == "production-plan" and plan["status"] == "ready" and trial["status"] == "passed"
            and trial["manifest_sha256"] == batch.sha and trial["plan_digest"] == plan["plan_digest"]
            and trial["publication"]["publication_no"] == plan["checkpoint"] + 1
            and trial["isolated_system_identifier"] != batch.manifest["target"]["system_identifier"]
            and trial["backup"]["database"] == batch.manifest["target"]["database"]
            and timedelta(0) <= utc_now() - time_value(trial["backup"]["created_at"]) < timedelta(hours=24),
            "A fresh, successful rehearsal bound to the authoritative plan is required")
    return trial


def execute(settings, batch, expected, raw_trial, approval, signature, archive):
    target = batch.manifest["target"]
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        policy = production_identity(cursor, settings, target, check_health=False)
        prior = get_audit(cursor, batch)
        if prior:
            return {"mode": "no-op", **receipt(cursor, batch, prior)}
    trial = verify_rehearsal(batch, expected, raw_trial)
    signers = protected_file(Path(policy["allowed_signers"]))
    signer_hash = file_hash(signers)
    verify_approval(batch, expected, raw_trial, approval, signature, signers, policy["principal"], utc_now())
    require(verify_archive(archive, trial["backup"]["sha256"], target) == trial["backup"],
            "Execution backup differs from the verified rehearsal archive")

    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        assert_fence(cursor)
        prior = get_audit(cursor, batch)
        if prior:
            return {"mode": "no-op", **receipt(cursor, batch, prior)}
        cursor.execute("SELECT 1 FROM notification_preferences FOR SHARE")
        current = plan_batch(cursor, batch, settings)
        require(current["status"] == "ready" and current["plan_digest"] == expected["plan_digest"],
                "Production baseline changed. Schedule a fresh backup, plan, rehearsal and approval.")
        require(production_identity(cursor, settings, target) == policy
                and file_hash(signers) == signer_hash and time_value(read_json(approval)["expires_at"]) > utc_now(),
                "Deployment trust policy or authorization changed during preflight")
        verify_rehearsal(batch, expected, raw_trial)
        for symbol in batch.symbols:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (symbol,))
        auth = {"principal": policy["principal"], "approval_sha256": sha256(approval).hexdigest(),
                "signature_sha256": sha256(signature).hexdigest(), "rehearsal_sha256": sha256(raw_trial).hexdigest(),
                "backup": trial["backup"]}
        outcome, _ = ingest(cursor, conn, settings, batch, current, rehearsal=trial, authorization=auth)
        return {"mode": "applied", **outcome}


def verify(settings, batch, isolated):
    with transaction(settings.database_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cursor:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        if isolated:
            assert_safe_rehearsal(settings, cursor, batch.manifest["target"])
        else:
            production_identity(cursor, settings, batch.manifest["target"], check_health=False)
        audit = get_audit(cursor, batch)
        if audit:
            return receipt(cursor, batch, audit)
        return {"status": "uncommitted", "unresolved_event_ids": batch.ids,
                "now_present_event_ids": sorted(select_events(cursor, batch.ids))}


def prepare(args):
    from uuid import uuid4

    packets = source_entries(args.source.read_bytes(), args.ids.read_text().split())
    manifest = {"version": VERSION, "batch_id": str(uuid4()), "reason": args.reason,
                "audit_period": {"start": args.start, "end": args.end}, "target": read_json(args.target.read_bytes()),
                "authorization": "detached-operator-signature", "source_sha256": file_hash(args.source),
                "events": [p.entry for p in packets]}
    raw = (json_text(manifest) + "\n").encode()
    load_batch(raw, args.source.read_bytes())
    with os.fdopen(os.open(args.manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(raw)
    return {"status": "prepared", "batch_id": manifest["batch_id"], "manifest_sha256": sha256(raw).hexdigest(),
            "event_ids": [p.base.event_id for p in packets]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["prepare", "validate", "plan", "rehearse", "authorization", "execute", "verify"],
                        default="plan")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--isolated", action="store_true")
    for name in ("ids", "target", "backup", "plan", "rehearsal", "approval", "signature"):
        parser.add_argument(f"--{name}", type=Path)
    for name in ("reason", "start", "end", "backup-sha256", "expires-at"):
        parser.add_argument(f"--{name}")
    args = parser.parse_args()
    dependencies = {
        "prepare": ("ids", "target", "reason", "start", "end"),
        "rehearse": ("backup", "backup_sha256", "plan"),
        "authorization": ("plan", "rehearsal", "expires_at"),
        "execute": ("plan", "rehearsal", "approval", "signature", "backup"),
    }
    for name in dependencies.get(args.mode, ()):
        if not getattr(args, name):
            parser.error(f"--{name.replace('_', '-')} is required")
    if args.isolated and args.mode not in {"plan", "verify"}:
        parser.error("--isolated applies only to planning and verification")
    try:
        if args.mode == "prepare":
            outcome = prepare(args)
        else:
            batch = load_batch(args.manifest.read_bytes(), args.source.read_bytes())
            if args.mode == "validate":
                outcome = {"status": "valid", "manifest_sha256": batch.sha, "event_ids": batch.ids}
            elif args.mode == "authorization":
                plan, trial = read_json(args.plan.read_bytes()), args.rehearsal.read_bytes()
                verify_rehearsal(batch, plan, trial)
                expiry = time_value(args.expires_at)
                require(utc_now() < expiry <= utc_now() + timedelta(hours=24), "Choose an expiry within 24 hours")
                outcome = approval_payload(batch, plan, trial, args.expires_at)
            else:
                settings = Settings.from_env()
                if args.mode == "plan":
                    outcome = read_plan(settings, batch, args.isolated)
                elif args.mode == "rehearse":
                    outcome = rehearse(settings, batch, args.backup, args.backup_sha256, read_json(args.plan.read_bytes()))
                elif args.mode == "execute":
                    outcome = execute(settings, batch, read_json(args.plan.read_bytes()), args.rehearsal.read_bytes(),
                                      args.approval.read_bytes(), args.signature.read_bytes(), args.backup)
                else:
                    outcome = verify(settings, batch, args.isolated)
        print(json.dumps(read_json(json_text(outcome)), indent=2, sort_keys=True))
        if outcome.get("status") == "blocked":
            return 2
        return 0
    except (ValueError, OSError, KeyError, TypeError, DatabaseError, CelIntegrityError, subprocess.SubprocessError) as exc:
        # Database errors and subprocess stderr can embed private evidence or DSNs.
        if isinstance(exc, ValueError):
            print(f"Recovery stopped: {exc}", file=sys.stderr)
        else:
            print(f"Recovery stopped: {type(exc).__name__}. Check private operational logs and run verify.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
