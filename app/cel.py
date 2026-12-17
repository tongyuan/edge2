"""Opt-in CEL enrollment, publication, reconciliation and checkpoint reads."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from graphlib import CycleError, TopologicalSorter
from time import monotonic
from typing import TYPE_CHECKING, Mapping
from uuid import UUID, uuid4

from psycopg2.extensions import connection as PGConnection
from psycopg2.extras import RealDictCursor

from app.cel_capture import (
    GATE, CelIntegrityError, capture_revision, digest, input_digest, open_capture, projection,
)
from app.db import connect, transaction
from app.repository import observation_from_row, promoted_active_from_row
from app.state_engine import replay_symbol
from app.validation import normalize_symbol


if TYPE_CHECKING:
    from app.cel_pivots import PivotConsumptionWitness


# Independent of the capture/cutover gate. Held for the publisher's session.
PUBLISHER_LEASE = (1679821057, 1)


@dataclass(frozen=True)
class Checkpoint:
    epoch_id: str
    publication_no: int

    def __post_init__(self) -> None:
        UUID(self.epoch_id)
        if not 1 <= self.publication_no <= 2**63 - 1:
            raise ValueError("A CEL checkpoint must identify a sealed publication")

    @property
    def token(self) -> str:
        return f"{self.epoch_id}:{self.publication_no}"

    @classmethod
    def from_token(cls, token: str) -> Checkpoint:
        epoch, number = token.split(":", 1)
        return cls(str(UUID(epoch)), int(number))


def _symbol_inputs(cursor: RealDictCursor, symbol: str) -> tuple:
    cursor.execute("SELECT * FROM observations WHERE symbol = %s ORDER BY observed_at, received_at, id", (symbol,))
    observations = tuple(observation_from_row(row) for row in cursor.fetchall())
    cursor.execute("SELECT * FROM operator_mrz_promotions WHERE symbol = %s", (symbol,))
    return observations, cursor.fetchone()


def _check_capture(cursor: RealDictCursor, capture_id: str, *, origin: str) -> str | None:
    cursor.execute(
        """SELECT EXISTS (
               SELECT 1 FROM cel_revision r LEFT JOIN cel_revision previous
                 ON previous.epoch_id = r.epoch_id AND previous.instrument_id = r.instrument_id
                AND previous.revision_no = r.prior_revision
               LEFT JOIN cel_publication p ON p.capture_id = previous.capture_id
               WHERE r.capture_id = %s AND r.prior_revision IS NOT NULL AND p.capture_id IS NULL
           ) AS blocked, EXISTS (SELECT 1 FROM cel_revision WHERE capture_id = %s) AS has_revision""",
        (capture_id, capture_id),
    )
    readiness = cursor.fetchone()
    if origin == "stdev":
        if readiness["has_revision"]:
            return "STDEV capture cannot carry instrument revisions"
        cursor.execute(
            """SELECT EXISTS (
                   SELECT 1 FROM cel_capture c
                   JOIN stdev_observation_receipt s USING (capture_id)
                   JOIN cel_version v ON v.observation_event_id = s.event_id
                   JOIN cel_revision r ON r.epoch_id=v.epoch_id AND r.instrument_id=v.instrument_id
                                      AND r.revision_no=v.revision_no
                   LEFT JOIN cel_publication p ON p.capture_id=r.capture_id
                   LEFT JOIN cel_baseline_ref b ON b.epoch_id=c.epoch_id AND b.version_id=v.version_id
                   WHERE c.capture_id=%s AND c.origin='stdev'
                     AND (p.epoch_id=c.epoch_id OR b.version_id IS NOT NULL)
               ) AS ready""", (capture_id,),
        )
        return None if cursor.fetchone()["ready"] else "STDEV capture has no sealed source observation"
    if origin != "baseline" and not readiness["has_revision"]:
        return "capture has no instrument revision"
    if readiness["blocked"]:
        return "waiting for prior instrument revision"
    if origin == "recovery":
        from app.dhr_capture import check_recovery_capture
        return check_recovery_capture(cursor, capture_id)
    cursor.execute(
        """SELECT v.version_id, v.instrument_id, v.lifecycle_id, v.effect, v.verification, v.payload,
                  e.kind, s.role, s.support_version_id, t.instrument_id AS support_instrument,
                  target.kind AS support_kind, t.lifecycle_id AS support_lifecycle,
                  t.effect AS support_effect, tr.capture_id AS support_capture,
                  tp.epoch_id AS support_epoch, v.epoch_id AS version_epoch,
                  br.version_id IS NOT NULL AS has_baseline_ref
           FROM cel_revision r JOIN cel_version v USING (epoch_id, instrument_id, revision_no)
           JOIN cel_evidence e USING (evidence_id)
           LEFT JOIN cel_support s ON s.version_id = v.version_id
           LEFT JOIN cel_version t ON t.version_id = s.support_version_id
           LEFT JOIN cel_evidence target ON target.evidence_id = t.evidence_id
           LEFT JOIN cel_revision tr ON (tr.epoch_id, tr.instrument_id, tr.revision_no) =
                                        (t.epoch_id, t.instrument_id, t.revision_no)
           LEFT JOIN cel_publication tp ON tp.capture_id = tr.capture_id
           LEFT JOIN cel_baseline_ref br ON br.epoch_id = v.epoch_id AND br.version_id = t.version_id
           WHERE r.capture_id = %s""",
        (capture_id,),
    )
    versions: dict[str, dict] = {}
    edges: dict[str, set[str]] = {}
    roles: dict[str, dict[str, int]] = {}
    for row in cursor.fetchall():
        version = row["version_id"]
        versions[version] = row
        edges.setdefault(version, set())
        role = row["role"]
        if not role:
            continue
        if row["support_instrument"] != row["instrument_id"] or row["support_effect"] == "retract":
            return f"invalid support instrument or retracted target for {version}"
        if role == "previous_state":
            if row["support_kind"] == "OBSERVATION" or row["support_lifecycle"] != row["lifecycle_id"]:
                return f"invalid MRZ predecessor for {version}"
        elif row["support_kind"] != "OBSERVATION":
            return f"non-observation support for {version}"
        if row["support_capture"] == capture_id:
            edges[version].add(row["support_version_id"])
        elif row["support_epoch"] != row["version_epoch"] and not row["has_baseline_ref"]:
            return f"unpublished supporting version for {version}"
        counts = roles.setdefault(version, {})
        counts[role] = counts.get(role, 0) + 1
    for version, row in versions.items():
        if row["kind"] == "OBSERVATION" or row["effect"] == "retract" or origin == "baseline":
            continue
        counts = roles.get(version, {})
        expected = (row["payload"] or {}).get("native", {}).get("confirming_observation_count")
        if counts.get("trigger") != 1 or not expected or counts.get("formation_member") != expected:
            return f"incomplete MRZ formation support for {version}"
        if "promotion" not in row["payload"] and not counts.get("decision_observation"):
            return f"missing MRZ decision inputs for {version}"
        if counts.get("previous_state", 0) != (1 if row["kind"] == "MRZ_MIGRATED" else 0):
            return f"incomplete MRZ predecessor support for {version}"

    # FK validation establishes existence. Explicit dependency ordering also
    # rejects cycles in captures written outside the normal producer path.
    try:
        TopologicalSorter(edges).prepare()
    except CycleError:
        return "cyclic support dependencies in capture"
    return None


def _seal(cursor: RealDictCursor, epoch: str, head: int, capture_id: str) -> Checkpoint:
    cursor.execute(
        "INSERT INTO cel_publication (epoch_id, publication_no, capture_id) VALUES (%s, %s, %s)",
        (epoch, head + 1, capture_id),
    )
    cursor.execute("UPDATE cel_epoch SET head = %s WHERE epoch_id = %s", (head + 1, epoch))
    return Checkpoint(epoch, head + 1)


class CanonicalEvidenceLedger:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def start_baseline(self, *, timeout_ms: int = 5_000, excluded_symbols: Mapping[str, str] | None = None) -> Checkpoint:
        """Witness existing evidence, then enable capture. Repeated calls are safe."""
        if timeout_ms <= 0:
            raise ValueError("CEL cutover timeout must be positive")
        exclusions = {normalize_symbol(symbol): reason.strip() for symbol, reason in (excluded_symbols or {}).items()}
        if any(not reason for reason in exclusions.values()):
            raise ValueError("CEL scope exclusion requires a reason")
        deadline = monotonic() + timeout_ms / 1000
        connection = connect(self.database_url)
        try:
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{timeout_ms}ms",))
                cursor.execute("SELECT pg_advisory_lock(%s, %s)", GATE)
            # A snapshot taken before waiting for the exclusive gate could omit
            # a source commit that was in flight. Acquire the gate first.
            connection.set_session(autocommit=False, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                self._cutover_budget(cursor, deadline)
                cursor.execute("SELECT epoch_id FROM cel_epoch WHERE active")
                active = cursor.fetchone()
                if active:
                    if exclusions and self._exclusions(cursor, active["epoch_id"]) != exclusions:
                        raise CelIntegrityError("An active CEL epoch cannot change its witnessed exclusions")
                    return Checkpoint(active["epoch_id"], 1)
                epoch = str(uuid4())
                cursor.execute("INSERT INTO cel_epoch (epoch_id) VALUES (%s)", (epoch,))
                capture = open_capture(cursor, epoch, "baseline", "baseline")
                cursor.execute(
                    """SELECT symbol FROM observations UNION SELECT symbol FROM mrz_events
                       UNION SELECT symbol FROM active_mrz UNION SELECT symbol FROM operator_mrz_promotions
                       ORDER BY symbol"""
                )
                symbols = tuple(row["symbol"] for row in cursor.fetchall())
                if exclusions.keys() - set(symbols):
                    raise ValueError("CEL scope exclusion must name an existing source instrument")
                for symbol, reason in exclusions.items():
                    cursor.execute("INSERT INTO cel_epoch_exclusion VALUES (%s, %s, %s)", (epoch, symbol, reason))
                for symbol in symbols:
                    if symbol in exclusions:
                        continue
                    self._cutover_budget(cursor, deadline)
                    observations, promotion = _symbol_inputs(cursor, symbol)
                    replay = replay_symbol(observations, promoted_activation=promoted_active_from_row(promotion))
                    from app.dhr_replay import witnesses
                    retain = witnesses(cursor, symbol) is not None
                    capture_revision(cursor, capture, symbol, observations, replay, promotion,
                                     retain_structural_baseline=retain,
                                     check_budget=lambda: self._cutover_budget(cursor, deadline))
                self._cutover_budget(cursor, deadline)
                problem = _check_capture(cursor, capture.capture_id, origin="baseline")
                if problem:
                    raise CelIntegrityError(problem)
                checkpoint = _seal(cursor, epoch, 0, capture.capture_id)
                self._cutover_budget(cursor, deadline)
            connection.commit()
            return checkpoint
        finally:
            # Closing aborts unfinished work and releases the session fence.
            connection.close()

    @staticmethod
    def _cutover_budget(cursor: RealDictCursor, deadline: float) -> None:
        remaining = int((deadline - monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("CEL baseline exceeded the cutover budget; retry with a fresh snapshot")
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", (f"{remaining}ms",))

    def close_epoch(self, epoch_id: str) -> bool:
        """Close enrollment without deleting evidence or ever reusing tokens."""
        with transaction(self.database_url) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            from app.dhr_capture import enabled

            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", GATE)
            if enabled(cursor):
                cursor.execute(
                    """SELECT EXISTS (
                           SELECT 1 FROM dhr.committed_batch k JOIN cel_capture c USING(capture_id)
                           LEFT JOIN cel_publication p USING(capture_id)
                           WHERE c.epoch_id=%s AND p.capture_id IS NULL
                       ) AS pending""", (epoch_id,),
                )
                if cursor.fetchone()["pending"]:
                    raise CelIntegrityError("Seal or resolve committed recovery evidence before closing the epoch")
            cursor.execute("UPDATE cel_epoch SET active = FALSE WHERE epoch_id = %s AND active", (epoch_id,))
            return cursor.rowcount == 1

    def enable_pivot_journal(self) -> Checkpoint:
        """Opt into future pivot publication without projecting prior seals."""
        with transaction(self.database_url) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", GATE)
            cursor.execute("SELECT epoch_id, head FROM cel_epoch WHERE active FOR UPDATE")
            epoch = cursor.fetchone()
            if not epoch or not epoch["head"]:
                raise ValueError("A sealed CEL baseline is required before enabling the pivot journal")
            cursor.execute(
                """INSERT INTO cel_pivot_scope VALUES (%s, %s) ON CONFLICT (epoch_id) DO NOTHING""",
                (epoch["epoch_id"], epoch["head"]),
            )
            cursor.execute("SELECT enabled_after FROM cel_pivot_scope WHERE epoch_id = %s", (epoch["epoch_id"],))
            return Checkpoint(epoch["epoch_id"], cursor.fetchone()["enabled_after"])

    def enable_mss_opportunities(self) -> Checkpoint:
        """Start prospective evaluation after a quiescent, sealed CEL boundary."""
        with transaction(self.database_url) as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", GATE)
            cursor.execute("SELECT epoch_id, head FROM cel_epoch WHERE active FOR UPDATE")
            epoch = cursor.fetchone()
            if not epoch or not epoch["head"]:
                raise ValueError("A sealed CEL baseline is required before enabling MSS")
            cursor.execute("SELECT enabled_after FROM cel_mss_scope WHERE epoch_id = %s", (epoch["epoch_id"],))
            existing = cursor.fetchone()
            if existing:
                return Checkpoint(epoch["epoch_id"], existing["enabled_after"])
            if self._pending(cursor, epoch["epoch_id"]):
                raise ValueError("Seal pending CEL captures before enabling MSS")
            cursor.execute("INSERT INTO cel_pivot_scope VALUES (%s, %s) ON CONFLICT DO NOTHING",
                           (epoch["epoch_id"], epoch["head"]))
            cursor.execute("INSERT INTO cel_mss_scope VALUES (%s, %s)", (epoch["epoch_id"], epoch["head"]))
            return Checkpoint(epoch["epoch_id"], epoch["head"])

    def publish_next(self, *, pivot_witness: PivotConsumptionWitness | None = None,
                     publisher_connection: PGConnection | None = None) -> Checkpoint | None:
        """Recover one ready committed capture; callers may poll or drain."""
        from app.cel_pivots import PivotJournal

        publication = transaction(self.database_url) if publisher_connection is None else publisher_connection
        with publication as connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", GATE)
            cursor.execute("SELECT epoch_id, head FROM cel_epoch WHERE active FOR UPDATE")
            epoch = cursor.fetchone()
            if pivot_witness:
                previous = PivotJournal.consumption_checkpoint(cursor, pivot_witness)
                if previous:
                    return previous
            if not epoch:
                return None
            cursor.execute(
                """SELECT p.enabled_after, m.enabled_after AS mss_after
                   FROM cel_pivot_scope p LEFT JOIN cel_mss_scope m USING (epoch_id) WHERE p.epoch_id = %s""",
                (epoch["epoch_id"],),
            )
            scope = cursor.fetchone()
            if pivot_witness and scope is None:
                raise ValueError("Pivot journal is not enabled for the active CEL epoch")
            if pivot_witness and scope["mss_after"] is not None:
                raise ValueError("Integrated MSS uses automatic evaluation")
            for capture in self._pending(cursor, epoch["epoch_id"]):
                origin = capture["origin"]
                if pivot_witness and origin in {"stdev", "recovery"}:
                    continue
                if _check_capture(cursor, capture["capture_id"], origin=origin) is None:
                    checkpoint = _seal(cursor, epoch["epoch_id"], epoch["head"], capture["capture_id"])
                    held = False
                    if origin == "reconcile":
                        cursor.execute("SELECT operation_key LIKE 'dhr-hold:%%' AS held FROM cel_capture WHERE capture_id=%s",
                                       (capture["capture_id"],))
                        held = cursor.fetchone()["held"]
                    if not held and scope is not None and origin not in {"stdev", "recovery"}:
                        PivotJournal(self, cursor).publish(
                            checkpoint, capture["capture_id"], scope["enabled_after"], pivot_witness,
                            mss_after=scope["mss_after"],
                        )
                        if origin == "forward" and scope["mss_after"] is not None:
                            from app.unified_mss_notifications import record_at_publication

                            record_at_publication(self, cursor, checkpoint, capture["capture_id"])
                    return checkpoint
            return None

    def publication_health(self, *, reads_enabled: bool, publisher_enabled: bool) -> dict:
        with self._read() as cursor:
            cursor.execute(
                """SELECT e.head, p.publication_no, p.recorded_at,
                          EXISTS (SELECT 1 FROM cel_mss_scope WHERE epoch_id = e.epoch_id) AS mss_enabled,
                          (SELECT count(*) FROM cel_capture c LEFT JOIN cel_publication sealed USING (capture_id)
                           WHERE c.epoch_id = e.epoch_id AND sealed.capture_id IS NULL) AS pending
                   FROM cel_epoch e LEFT JOIN cel_publication p
                     ON p.epoch_id = e.epoch_id AND p.publication_no = e.head
                   WHERE e.active"""
            )
            state = cursor.fetchone()
            cursor.execute(
                """SELECT EXISTS (
                     SELECT 1 FROM pg_locks
                     WHERE locktype = 'advisory' AND granted AND objsubid = 2
                       AND classid = %s AND objid = %s
                       AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                   ) AS leased""", PUBLISHER_LEASE,
            )
            leased = cursor.fetchone()["leased"]
        has_seal = bool(state and state["publication_no"])
        pending = state["pending"] if state else 0
        publisher = "active" if leased else "unavailable" if publisher_enabled else "disabled"
        if not has_seal or not reads_enabled or not state["mss_enabled"] or publisher != "active":
            status = "unavailable"
        elif pending:
            status = "backlogged"
        else:
            status = "ready"
        return {
            "status": status,
            "publisher": publisher,
            "sealed_evidence": "available" if has_seal and reads_enabled else "unavailable",
            "checkpoint_number": state["head"] if has_seal else None,
            "latest_publication_at": state["recorded_at"].isoformat() if has_seal and state["recorded_at"] else None,
            "pending_captures": pending,
            "mss_scope_enabled": bool(state and state["mss_enabled"]),
        }

    @staticmethod
    def _pending(cursor: RealDictCursor, epoch_id: str) -> list:
        cursor.execute(
            """SELECT c.capture_id, c.origin FROM cel_capture c LEFT JOIN cel_publication p USING (capture_id)
               WHERE c.epoch_id = %s AND p.capture_id IS NULL ORDER BY c.source_xid, c.capture_id""",
            (epoch_id,),
        )
        return cursor.fetchall()

    def reconcile(self) -> dict:
        """Inspect capture parity and stalled dependencies in a consistent snapshot."""
        with self._read() as cursor:
            cursor.execute("SELECT epoch_id, head FROM cel_epoch WHERE active")
            epoch = cursor.fetchone()
            if not epoch:
                return {"epoch": None, "pending": [], "source_mismatches": []}
            exclusions = self._exclusions(cursor, epoch["epoch_id"])
            pending = [dict(row, problem=_check_capture(cursor, row["capture_id"], origin=row["origin"]))
                       for row in self._pending(cursor, epoch["epoch_id"])]
            cursor.execute(
                """SELECT symbol FROM observations UNION SELECT symbol FROM mrz_events
                   UNION SELECT symbol FROM active_mrz UNION SELECT symbol FROM operator_mrz_promotions
                   UNION SELECT symbol FROM cel_instrument ORDER BY symbol"""
            )
            mismatches = []
            for row in cursor.fetchall():
                symbol = row["symbol"]
                if symbol in exclusions:
                    continue
                observations, _ = _symbol_inputs(cursor, symbol)
                _, current_digest = projection(cursor, symbol)
                cursor.execute(
                    """SELECT coverage, input_digest, projection_digest FROM cel_revision JOIN cel_instrument USING (instrument_id)
                       WHERE epoch_id = %s AND symbol = %s ORDER BY revision_no DESC LIMIT 1""",
                    (epoch["epoch_id"], symbol),
                )
                latest = cursor.fetchone()
                cursor.execute(
                    """SELECT v.observation_event_id, v.digest FROM cel_version v
                       JOIN cel_instrument i USING (instrument_id) WHERE i.symbol = %s
                       AND v.observation_event_id IS NOT NULL""",
                    (symbol,),
                )
                pinned = {row["observation_event_id"]: row["digest"] for row in cursor.fetchall()}
                if not latest or (latest["input_digest"], latest["projection_digest"]) != (
                    input_digest(observations), current_digest,
                ) or any(pinned.get(item.event_id) != digest(asdict(item)) for item in observations):
                    mismatches.append(symbol)
            return {"epoch": dict(epoch), "pending": pending, "source_mismatches": mismatches,
                    "excluded_symbols": exclusions}

    @staticmethod
    def _exclusions(cursor: RealDictCursor, epoch_id: str) -> dict[str, str]:
        cursor.execute("SELECT symbol, reason FROM cel_epoch_exclusion WHERE epoch_id = %s", (epoch_id,))
        return {row["symbol"]: row["reason"] for row in cursor.fetchall()}

    def coverage_exclusion(self, checkpoint: Checkpoint, symbol: str) -> str | None:
        with self._read() as cursor:
            self._require_checkpoint(cursor, checkpoint)
            cursor.execute("SELECT reason FROM cel_epoch_exclusion WHERE epoch_id = %s AND symbol = %s",
                           (checkpoint.epoch_id, symbol))
            row = cursor.fetchone()
            return row["reason"] if row else None

    @contextmanager
    def _read(self):
        with transaction(self.database_url, evidence_read=True) as connection:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                yield cursor

    def current_checkpoint(self) -> Checkpoint | None:
        with self._read() as cursor:
            cursor.execute("SELECT epoch_id, head FROM cel_epoch WHERE active AND head > 0")
            row = cursor.fetchone()
            return Checkpoint(row["epoch_id"], row["head"]) if row else None

    def checkpoints(self, checkpoint: Checkpoint, symbol: str) -> list[Checkpoint]:
        """Find sealed changes for this instrument and the head of the same epoch."""
        with self._read() as cursor:
            self._require_checkpoint(cursor, checkpoint)
            cursor.execute(
                """SELECT p.publication_no FROM cel_publication p JOIN cel_epoch e USING (epoch_id)
                   WHERE p.epoch_id = %s AND (p.publication_no IN (1, e.head, %s) OR EXISTS (
                       SELECT 1 FROM cel_revision r JOIN cel_instrument i USING (instrument_id)
                       WHERE r.capture_id = p.capture_id AND i.symbol = %s
                   ) OR EXISTS (
                       SELECT 1 FROM stdev_observation_receipt s JOIN observations o USING (event_id)
                       WHERE s.capture_id = p.capture_id AND o.symbol = %s
                   )) ORDER BY p.publication_no""",
                (checkpoint.epoch_id, checkpoint.publication_no, symbol, symbol),
            )
            return [Checkpoint(checkpoint.epoch_id, row["publication_no"]) for row in cursor.fetchall()]

    @staticmethod
    def _require_checkpoint(cursor: RealDictCursor, checkpoint: Checkpoint) -> None:
        cursor.execute(
            "SELECT 1 FROM cel_publication WHERE epoch_id = %s AND publication_no = %s",
            (checkpoint.epoch_id, checkpoint.publication_no),
        )
        if not cursor.fetchone():
            raise KeyError("Unknown CEL checkpoint")

    def resolve_alias(self, checkpoint: Checkpoint, native_key: str) -> tuple[str, ...]:
        """Return all matches so the caller cannot silently select an ambiguous alias."""
        with self._read() as cursor:
            self._require_checkpoint(cursor, checkpoint)
            cursor.execute(
                """SELECT a.evidence_id FROM cel_source_alias a
                   JOIN cel_revision USING (epoch_id, instrument_id, revision_no)
                   JOIN cel_publication USING (epoch_id, capture_id)
                   WHERE a.epoch_id = %s AND publication_no <= %s AND native_key = %s
                   ORDER BY a.evidence_id""",
                (checkpoint.epoch_id, checkpoint.publication_no, native_key),
            )
            return tuple(row["evidence_id"] for row in cursor.fetchall())

    def native_mrz_references(self, checkpoint: Checkpoint, instrument_id: str, *, cursor=None) -> dict[str, str]:
        """Expose unambiguous native aliases already published for this instrument."""
        with (self._read() if cursor is None else nullcontext(cursor)) as cursor:
            cursor.execute(
                """SELECT native_key, min(a.evidence_id::text) AS evidence_id
                   FROM cel_source_alias a
                   JOIN cel_revision USING (epoch_id, instrument_id, revision_no)
                   JOIN cel_publication USING (epoch_id, capture_id)
                   WHERE a.epoch_id = %s AND publication_no <= %s AND a.instrument_id = %s
                   GROUP BY native_key HAVING count(*) = 1""",
                (checkpoint.epoch_id, checkpoint.publication_no, instrument_id),
            )
            return {row["native_key"]: row["evidence_id"] for row in cursor.fetchall()}

    def read(self, checkpoint: Checkpoint, *, symbol: str | None = None,
             evidence_id: str | None = None, version_id: str | None = None,
             kind: str | tuple[str, ...] | None = None, history: bool = False,
             symbols: list[str] | None = None,
             _publication_cursor: RealDictCursor | None = None) -> list[dict]:
        """Resolve immutable evidence, reusing the sealing transaction during publication."""
        context = self._read() if _publication_cursor is None else nullcontext(_publication_cursor)
        with context as cursor:
            self._require_checkpoint(cursor, checkpoint)
            kinds = [kind] if isinstance(kind, str) else list(kind) if kind is not None else None
            cursor.execute(
                """WITH visible AS (
                       SELECT v.*, p.publication_no, c.origin AS capture_origin, c.operation_key
                       FROM cel_publication p JOIN cel_capture c USING (epoch_id, capture_id)
                       JOIN cel_revision r USING (epoch_id, capture_id)
                       JOIN cel_version v USING (epoch_id, instrument_id, revision_no)
                       WHERE p.epoch_id = %(epoch)s AND p.publication_no <= %(head)s
                       UNION ALL
                       SELECT v.*, 1 AS publication_no,
                              CASE WHEN source_capture.origin='recovery' THEN 'recovery' ELSE 'baseline' END,
                              CASE WHEN source_capture.origin='recovery' THEN source_capture.operation_key ELSE 'baseline' END
                       FROM cel_baseline_ref b JOIN cel_version v USING (version_id)
                       JOIN cel_revision source_revision ON source_revision.epoch_id=v.epoch_id
                            AND source_revision.instrument_id=v.instrument_id AND source_revision.revision_no=v.revision_no
                       JOIN cel_capture source_capture ON source_capture.capture_id=source_revision.capture_id
                       WHERE b.epoch_id = %(epoch)s
                   ), selected AS (
                       SELECT *, row_number() OVER (PARTITION BY evidence_id ORDER BY publication_no DESC) AS position
                       FROM visible
                   )
                   SELECT v.*, e.kind, e.origin_key, i.symbol FROM selected v
                   JOIN cel_evidence e USING (evidence_id) JOIN cel_instrument i ON i.instrument_id = v.instrument_id
                   WHERE (%(history)s OR v.position = 1) AND (%(history)s OR v.effect <> 'retract')
                     AND (%(symbol)s IS NULL OR i.symbol = %(symbol)s)
                     AND (%(symbols)s::text[] IS NULL OR i.symbol = ANY(%(symbols)s::text[]))
                     AND (%(kinds)s::text[] IS NULL OR e.kind = ANY(%(kinds)s::text[]))
                     AND (%(evidence)s::uuid IS NULL OR v.evidence_id = %(evidence)s::uuid)
                     AND (%(version)s::uuid IS NULL OR v.version_id = %(version)s::uuid)
                   ORDER BY i.symbol, v.occurred_at, v.publication_no, v.evidence_id, v.version_id""",
                {"epoch": checkpoint.epoch_id, "head": checkpoint.publication_no,
                 "symbol": symbol, "symbols": symbols, "kinds": kinds, "evidence": evidence_id, "version": version_id,
                 "history": history or version_id is not None or evidence_id is not None},
            )
            records = [dict(row) for row in cursor.fetchall()]
            if not history and evidence_id is not None and version_id is None:
                records = [row for row in records if row["position"] == 1]
            cursor.execute(
                "SELECT * FROM cel_support WHERE version_id = ANY(%s::uuid[]) ORDER BY role, ordinal",
                ([row["version_id"] for row in records],),
            )
            supports = defaultdict(list)
            for support in cursor.fetchall():
                support = dict(support)
                supports[support.pop("version_id")].append(support)
            cursor.execute(
                "SELECT * FROM observations WHERE event_id = ANY(%s)",
                ([row["observation_event_id"] for row in records if row["observation_event_id"]],),
            )
            observations = {source["event_id"]: asdict(observation_from_row(source)) for source in cursor.fetchall()}
            for row in records:
                row.pop("position")
                row["supports"] = supports[row["version_id"]]
                if row["observation_event_id"]:
                    source = observations.get(row["observation_event_id"])
                    if not source or digest(source) != row["digest"]:
                        raise CelIntegrityError(f"Pinned observation changed: {row['observation_event_id']}")
                    row["payload"] = source
            return records

    def mrz_states(self, checkpoint: Checkpoint, symbol: str) -> list[dict]:
        return order_mrz_states(self.read(checkpoint, symbol=symbol, kind=("MRZ_ACTIVATED", "MRZ_MIGRATED")), symbol)


def order_mrz_states(records: list[dict], symbol: str) -> list[dict]:
    """Use pinned predecessor version edges, including when occurrence times tie."""
    successors = defaultdict(list)
    for row in records:
        predecessor = next((item["support_version_id"] for item in row["supports"]
                            if item["role"] == "previous_state"), None)
        successors[predecessor].append(row)
    ordered = []
    for root in successors.pop(None, ()):
        stack = [root]
        while stack:
            row = stack.pop()
            ordered.append(row)
            stack.extend(reversed(successors.pop(row["version_id"], ())))
    if len(ordered) != len(records):
        raise CelIntegrityError(f"Unresolved MRZ predecessor chain for {symbol}")
    return ordered
