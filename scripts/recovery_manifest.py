"""Source evidence and authorization for DHR batches."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
from uuid import UUID

from pydantic import ValidationError

from app.stdev_evidence import validate_evidence
from app.validation import ObservationPayload

VERSION = "EDGE-DHR-1"
NAMESPACE = "edge-dhr-v1"
SOURCE_COLUMNS = ("Description", "Ticker", "Alert ID", "Name", "Time", "Webhook status")
IDENTITY = ("event_id", "schema_version", "symbol", "route", "observation_type",
            "observation_price", "observed_at", "ipda_20w_low", "ipda_20w_high")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field in recovery input")
        result[key] = value
    return result


def read_json(raw, *, exact=False):
    def reject_constant(_value):
        raise ValueError("Non-finite JSON number in recovery input")
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=reject_constant,
                      parse_float=Decimal if exact else float)


def file_hash(path: Path):
    with path.open("rb") as stream:
        checksum = sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        return checksum.hexdigest()


def time_value(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("An explicit timezone is required")
    return stamp.astimezone(timezone.utc)


def classification(status):
    if re.match(r"^Webhook delivery failed [—–-] ", status):
        detail = re.split(r" [—–-] ", status, maxsplit=1)[1]
        if "timed out" in detail.lower() or "timeout" in detail.lower():
            return "timeout"
        if re.match(r"^[45][0-9]{2}(?:\s|$)", detail):
            return f"http_{detail[:3]}"
        if detail:
            return "other_failure"
    raise ValueError("Source row has no explicit delivery failure")


@dataclass(frozen=True)
class Packet:
    base: ObservationPayload
    entry: dict
    has_supplement: bool


@dataclass(frozen=True)
class Batch:
    manifest: dict
    sha: str
    packets: tuple[Packet, ...]

    @property
    def ids(self):
        return [packet.base.event_id for packet in self.packets]

    @property
    def symbols(self):
        return sorted({packet.base.symbol for packet in self.packets})


def source_entries(source: bytes, ids):
    if not ids or any(not isinstance(eid, str) for eid in ids) or len(set(ids)) != len(ids):
        raise ValueError("Select a unique, nonempty list of event IDs")
    matched = {eid: [] for eid in ids}
    rows = csv.DictReader(io.StringIO(source.decode("utf-8-sig"), newline=""))
    if not rows.fieldnames or not set(SOURCE_COLUMNS) <= set(rows.fieldnames):
        raise ValueError("TradingView CSV lacks original alert columns")
    for row in rows:
        raw = row["Description"] or ""
        try:
            decoded = read_json(raw, exact=True)
        except ValueError:
            if any(eid in raw for eid in ids):
                raise ValueError("A selected source payload is incomplete or ambiguous") from None
            continue
        event_id = decoded.get("event_id") if isinstance(decoded, dict) else None
        if isinstance(event_id, str) and event_id in matched:
            matched[event_id].append((row, decoded))
    if any(len(matched[eid]) != 1 for eid in ids):
        missing = [eid for eid in ids if len(matched[eid]) != 1]
        raise ValueError("Selected IDs lack a unique original CSV row: " + ", ".join(missing))

    result = []
    for eid in ids:
        row, decoded = matched[eid][0]
        if "webhook_secret" in decoded:
            raise ValueError("The source includes a credential field and cannot enter a recovery manifest")
        if not row["Alert ID"] or "EDGE_BOT" not in (row["Name"] or ""):
            raise ValueError(f"Missing EDGE_BOT source alert identity for {eid}")
        try:
            base = ObservationPayload.model_validate({k: v for k, v in decoded.items() if k != "htf_sd"})
        except ValidationError:
            raise ValueError(f"Original observation schema failed for {eid}") from None
        delta = base.observed_at - datetime(1970, 1, 1, tzinfo=timezone.utc)
        millis = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
        ticker = (row["Ticker"] or "").split(",", 1)[0].strip()
        expected = f"{ticker}|4.3|{base.route.value}|{base.observation_type.value}|{millis}"
        if (not isinstance(decoded["observed_at"], str) or base.event_id != eid or eid != expected
                or ":" not in ticker or ticker.rsplit(":", 1)[1] != base.symbol):
            raise ValueError(f"Incorrect canonical event identity for {eid}")
        has_supplement = "htf_sd" in decoded
        if has_supplement:
            if re.search(r'"(?:webhook_secret|secret|authorization|token|api_key)"\s*:', row["Description"], re.I):
                raise ValueError("The supplement includes a credential field and cannot enter a recovery manifest")
            tags = validate_evidence(decoded["htf_sd"], base.observed_at, base.observation_price)
            supplement_status = {key: value["status"] for key, value in tags.items()}
        else:
            supplement_status = None
        delivery_at = time_value(row["Time"])
        if delivery_at < base.observed_at:
            raise ValueError(f"Delivery precedes the original occurrence for {eid}")
        raw = row["Description"]
        entry = {
            "event_id": eid, "observed_at": base.observed_at.isoformat(), "source_ticker": ticker,
            "alert_id": row["Alert ID"], "alert_name": row["Name"], "delivery_at": delivery_at.isoformat(),
            "delivery_status": row["Webhook status"], "classification": classification(row["Webhook status"]),
            "payload": raw, "payload_sha256": sha256(raw.encode()).hexdigest(),
            "supplement_status": supplement_status,
        }
        result.append(Packet(base, entry, has_supplement))
    return tuple(sorted(result, key=lambda p: (p.base.symbol, p.base.observed_at, p.base.event_id)))


def load_batch(manifest: bytes, source: bytes):
    spec = read_json(manifest)
    if set(spec) != {"version", "batch_id", "audit_period", "reason", "target", "authorization",
                     "source_sha256", "events"} or spec["version"] != VERSION:
        raise ValueError("Unsupported recovery manifest")
    if str(UUID(spec["batch_id"])) != spec["batch_id"]:
        raise ValueError("Use the canonical UUID batch identity")
    if spec["authorization"] != "detached-operator-signature" or not spec["reason"].strip():
        raise ValueError("Recovery reason and detached operator authorization are required")
    if set(spec["target"]) != {"host", "database", "system_identifier", "release"} or not all(
        isinstance(value, str) and value for value in spec["target"].values()
    ):
        raise ValueError("Incomplete production target identity")
    if spec["source_sha256"] != sha256(source).hexdigest():
        raise ValueError("Original CSV checksum mismatch")
    entries = spec["events"]
    packets = source_entries(source, [entry["event_id"] for entry in entries])
    if entries != [packet.entry for packet in packets]:
        raise ValueError("Payload checksum, bytes or delivery provenance differs from the original source")
    start, end = (time_value(spec["audit_period"][key]) for key in ("start", "end"))
    if start >= end or any(not start <= time_value(p.entry["delivery_at"]) < end for p in packets):
        raise ValueError("Selected delivery is outside the audit period")
    return Batch(spec, sha256(manifest).hexdigest(), packets)


def approval_payload(batch, plan, rehearsal_bytes, expires_at):
    return {"version": VERSION, "batch_id": batch.manifest["batch_id"], "manifest_sha256": batch.sha,
            "target": batch.manifest["target"], "plan_digest": plan["plan_digest"],
            "rehearsal_sha256": sha256(rehearsal_bytes).hexdigest(), "expires_at": expires_at,
            "operator_attests": ["original_source_verified", "backup_and_rollback_reviewed", "impact_accepted"]}


def verify_approval(batch, plan, rehearsal_bytes, document, signature, allowed_signers, principal, now):
    approved = read_json(document)
    expiry = time_value(approved["expires_at"])
    if not now < expiry <= now + timedelta(hours=24):
        raise ValueError("Operator approval has expired or exceeds its 24-hour validity limit")
    if approved != approval_payload(batch, plan, rehearsal_bytes, approved["expires_at"]):
        raise ValueError("Operator approval does not match the manifest, target, plan and rehearsal")
    with tempfile.TemporaryDirectory() as directory:
        sig = Path(directory) / "approval.sig"
        sig.write_bytes(signature)
        result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed_signers), "-I", principal,
                                 "-n", NAMESPACE, "-s", str(sig)], input=document, capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError("Operator signature verification failed")
