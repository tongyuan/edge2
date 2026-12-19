from __future__ import annotations

import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Mapping
from urllib.parse import urlencode
from uuid import UUID

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Header, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg2.errors import ReadOnlySqlTransaction
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.activation_feasibility import ActivationFeasibilityService
from app.cel import CanonicalEvidenceLedger, Checkpoint
from app.cel_capture import CelIntegrityError, json_text
from app.cel_opportunities import OpportunityEvidence
from app.unified_mss import UnifiedMssEvidence, aggregate_mss_groups
from app.cel_replay import CanonicalReplay, legacy_verification
from app.concentration import MIN_CLUSTER_OBSERVATIONS
from app.config import Settings
from app.domain import Route
from app.group_tracking import SavedGroupInput, SavedGroupNameConflict, SavedGroupRevisionConflict
from app.group_evidence import (
    _radar_tracker,
    build_all_groups_evidence,
    build_named_group_evidence,
)
from app.logging_config import configure_logging
from app.mrz_robustness import MRZRobustnessService
from app.notifications import (
    NotificationRepository,
    NotificationService,
    NotificationPreferencesPayload,
    NotificationSourceEventRead,
    PushSubscriptionDelete,
    PushSubscriptionPayload,
)
from app.operator_access import require_operator
from app.opportunity_intelligence import (
    _observation_event,
    build_empty_symbol_opportunity,
    build_opportunity_overview,
    build_symbol_opportunity,
)
from app.repository import (
    EdgeRepository,
    LOCATION_HISTORY_WINDOWS,
    PromotionConflict,
    StructuralTransitionConflict,
    json_diagnostics,
    sanitize_payload,
)
from app.stdev_evidence import ObservationIdentityConflict, StdevEvidenceRepository
from app.stdev_tracker import StdevTracker
from app.structure_breadth import StructureBreadth
from app.validation import ObservationPayload, TradeDeskLifecyclePayload, normalize_symbol


STATIC_DIR = Path(__file__).resolve().parent / "static"
LOGGER = logging.getLogger("edge2.api")


class NearMissPromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    route: Route
    candidate_identity: str = Field(pattern=r"^[a-f0-9]{64}$")


class StructuralTransitionReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["DEFER", "PROMOTE", "RETAIN_PRIMARY"]
    expected_version: int = Field(ge=1)
    operator_identity: str = Field(min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=1000)


def supplied_secret(request: Request, payload: Any) -> str | None:
    header = request.headers.get("x-edge2-webhook-secret", "").strip()
    if header:
        return header
    authorization = request.headers.get("authorization", "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if isinstance(payload, Mapping):
        value = payload.get("webhook_secret")
        return str(value).strip() if value is not None else None
    return None


def secret_is_valid(settings: Settings, request: Request, payload: Any) -> bool:
    if not settings.require_webhook_secret:
        return True
    if not settings.webhook_secret:
        return False
    candidate = supplied_secret(request, payload)
    return bool(candidate) and hmac.compare_digest(candidate, settings.webhook_secret)


def validation_diagnostics(exc: ValidationError) -> dict[str, Any]:
    errors = []
    for error in exc.errors(include_input=False, include_url=False):
        errors.append(
            {
                "location": [str(item) for item in error.get("loc", ())],
                "message": error.get("msg"),
                "type": error.get("type"),
            }
        )
    return {"errors": errors}


def create_app(
    settings: Settings | None = None,
    *,
    web_push_sender: Any | None = None,
) -> FastAPI:
    resolved = settings or Settings.from_env()
    operator_password = resolved.operator_password if resolved.app_env == "production" else None
    cel_reads_enabled = resolved.cel_replay_enabled and (
        resolved.app_env in {"development", "test"} or resolved.production_cel_reads
    )
    candidate_regime = resolved.migration_regime_candidate and cel_reads_enabled
    configure_logging(resolved.log_level)
    repository = EdgeRepository(resolved.database_url)
    stdev_repository = StdevEvidenceRepository(resolved.database_url)
    stdev_tracker = StdevTracker(resolved.database_url)
    notification_repository = NotificationRepository(resolved.database_url)
    notification_service = NotificationService(
        resolved,
        notification_repository,
        **({"sender": web_push_sender} if web_push_sender is not None else {}),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        LOGGER.info("EDGE 2.0 application started")
        run_notification_recovery(notification_service)
        yield
        LOGGER.info("EDGE 2.0 application stopped")

    application = FastAPI(
        title="EDGE 2.0",
        description="Operational SOURCE / ACTIVE MRZ state engine",
        version="2.0.0",
        dependencies=[Depends(require_operator(operator_password))] if operator_password else None,
        lifespan=lifespan,
        docs_url=None if operator_password else "/docs",
        openapi_url=None if operator_password else "/openapi.json",
        redoc_url=None,
    )
    application.state.settings = resolved
    application.state.repository = repository
    application.state.notification_repository = notification_repository
    application.state.notification_service = notification_service
    application.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @application.get("/manifest.webmanifest", include_in_schema=False)
    def web_app_manifest() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @application.get("/service-worker.js", include_in_schema=False)
    def service_worker() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "service-worker.js",
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Service-Worker-Allowed": "/",
            },
        )

    @application.get("/", include_in_schema=False)
    @application.get("/mrz", include_in_schema=False)
    @application.get("/mrz/overview", include_in_schema=False)
    def mrz_home() -> RedirectResponse:
        return RedirectResponse(
            url="/mrz/watchlists?group=all&window=24H",
            status_code=307,
        )

    @application.get("/mrz/attention", include_in_schema=False)
    def mrz_attention() -> RedirectResponse:
        return RedirectResponse(
            url="/mrz/watchlists?group=all&window=24H&events=recent",
            status_code=307,
        )

    @application.get("/mrz/watchlists", include_in_schema=False)
    @application.get("/mrz/symbols", include_in_schema=False)
    @application.get("/mrz/alert-settings", include_in_schema=False)
    @application.get("/mrz/location-distribution", include_in_schema=False)
    def mrz_workspace() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @application.get("/dock/inbox", include_in_schema=False)
    @application.get("/dock/opportunity-map/{symbol}", include_in_schema=False)
    def dock_workspace(symbol: str | None = None) -> FileResponse:
        return FileResponse(
            STATIC_DIR / "dock.html",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @application.get("/mrz/events", include_in_schema=False)
    def mrz_events_workspace(request: Request):
        if request.query_params.get("type") == "historical-pressure":
            params = dict(request.query_params)
            params.pop("type", None)
            suffix = f"?{urlencode(params)}" if params else ""
            return RedirectResponse(url=f"/mrz/events{suffix}", status_code=307)
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @application.get("/mrz/pressure", include_in_schema=False)
    def legacy_pressure(request: Request) -> RedirectResponse:
        params = dict(request.query_params)
        return RedirectResponse(
            url=(
                f"/mrz/events?{urlencode(params)}"
                if params
                else "/mrz/events"
            ),
            status_code=307,
        )

    @application.get("/mrz/pressure-history", include_in_schema=False)
    def legacy_pressure_history(request: Request) -> RedirectResponse:
        params = dict(request.query_params)
        return RedirectResponse(
            url=f"/mrz/events?{urlencode(params)}" if params else "/mrz/events",
            status_code=307,
        )

    @application.get("/mrz/breadth-leadership", include_in_schema=False)
    def legacy_breadth_leadership(request: Request) -> RedirectResponse:
        query = request.url.query
        destination = "/mrz/location-distribution"
        if query:
            destination = f"{destination}?{query}"
        return RedirectResponse(url=destination, status_code=307)

    @application.get("/diagnostics/activation-feasibility", include_in_schema=False)
    @application.get("/mrz/formation-diagnostics", include_in_schema=False)
    def activation_feasibility_page() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "activation-feasibility.html",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @application.get("/diagnostics/mrz-robustness", include_in_schema=False)
    def mrz_robustness_page() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "mrz-robustness.html",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    @application.get("/health")
    def health() -> JSONResponse:
        try:
            payload = repository.health()
        except Exception:
            LOGGER.exception("Health check failed")
            return JSONResponse(
                {
                    "status": "unhealthy",
                    "application": "ok",
                    "database": "unavailable",
                    "schema_version": "4.3",
                },
                status_code=503,
            )
        if resolved.app_env == "production" and resolved.cel_replay_enabled:
            try:
                cel = CanonicalEvidenceLedger(resolved.database_url).publication_health(
                    reads_enabled=resolved.production_cel_reads,
                    publisher_enabled=resolved.cel_publisher_enabled,
                )
            except Exception:
                LOGGER.exception("CEL health check failed")
                cel = {"status": "unavailable", "sealed_evidence": "unavailable"}
            payload["cel"] = cel
            if cel["status"] != "ready":
                payload["status"] = "degraded"
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @application.post("/webhook/tradingview")
    async def tradingview_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> JSONResponse:
        received_at = datetime.now(timezone.utc)
        raw_body = await request.body()
        if len(raw_body) > resolved.max_request_bytes:
            record_rejection(
                repository,
                raw_body=raw_body,
                event_id=None,
                reason_code="payload_too_large",
                diagnostics={"maximum_bytes": resolved.max_request_bytes},
                sanitized_payload=None,
            )
            return JSONResponse({"ok": False, "error": "payload_too_large"}, status_code=413)

        try:
            raw_payload = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            record_rejection(
                repository,
                raw_body=raw_body,
                event_id=None,
                reason_code="invalid_json",
                diagnostics={"message": "Request body must be valid JSON"},
                sanitized_payload=None,
            )
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

        sanitized = sanitize_payload(raw_payload)
        event_id = str(raw_payload.get("event_id") or "").strip() if isinstance(raw_payload, dict) else None
        if not secret_is_valid(resolved, request, raw_payload):
            record_rejection(
                repository,
                raw_body=raw_body,
                event_id=event_id or None,
                reason_code="authentication_failed",
                diagnostics={"message": "Webhook authentication failed"},
                sanitized_payload=sanitized,
            )
            return JSONResponse({"ok": False, "error": "authentication_failed"}, status_code=401)

        try:
            enriched = isinstance(raw_payload, dict) and "htf_sd" in raw_payload
            base = {key: value for key, value in raw_payload.items() if key != "htf_sd"} if enriched else raw_payload
            payload = ObservationPayload.model_validate(base)
        except ValidationError as exc:
            record_rejection(
                repository,
                raw_body=raw_body,
                event_id=event_id or None,
                reason_code="schema_validation_failed",
                diagnostics=validation_diagnostics(exc),
                sanitized_payload=sanitized,
            )
            return JSONResponse(
                {
                    "ok": False,
                    "error": "schema_validation_failed",
                    **validation_diagnostics(exc),
                },
                status_code=400,
            )

        try:
            outcome = repository.ingest(payload, payload.price_tick(resolved.symbol_ticks))
        except Exception:
            LOGGER.exception(
                "Webhook processing failed",
                extra={"event_id": payload.event_id, "symbol": payload.symbol},
            )
            record_rejection(
                repository,
                raw_body=raw_body,
                event_id=payload.event_id,
                reason_code="processing_failed",
                diagnostics={"message": "Validated packet could not be processed atomically"},
                sanitized_payload=sanitized,
            )
            return JSONResponse({"ok": False, "error": "processing_failed"}, status_code=500)

        for transition in outcome.triggered_transitions:
            log_transition(transition)
        if not outcome.reconciliation_hold and not outcome.recovered_source:
            background_tasks.add_task(run_notification_trigger, notification_service, payload.event_id)
        stdev = {}
        if enriched and not outcome.recovered_source:
            try:
                # Keep supplementary decimals exact without changing the existing canonical JSON parser.
                exact = json.loads(raw_body, parse_float=Decimal, parse_constant=Decimal)["htf_sd"]
                stdev = {"stdev": stdev_repository.record(
                    payload, exact, received_at,
                    on_live_receipt=None if outcome.duplicate or outcome.reconciliation_hold else notification_repository.queue_live_stdev,
                )}
            except ObservationIdentityConflict:
                return JSONResponse(
                    {"ok": False, "error": "stdev_canonical_identity_conflict", "event_id": outcome.event_id},
                    status_code=409,
                )
            except Exception:
                LOGGER.exception("Supplementary STDEV persistence failed",
                                 extra={"event_id": outcome.event_id, "symbol": outcome.symbol})
                record_rejection(
                    repository, raw_body=raw_body, event_id=payload.event_id,
                    reason_code="stdev_storage_failed", sanitized_payload=sanitized,
                    diagnostics={"canonical_committed": True, "retryable": True},
                )
                return JSONResponse(
                    {"ok": False, "error": "stdev_storage_failed", "canonical_committed": True,
                     "retryable": True, "event_id": outcome.event_id},
                    status_code=503,
                )

        if outcome.duplicate:
            LOGGER.info(
                "Duplicate webhook ignored",
                extra={"event_id": outcome.event_id, "symbol": outcome.symbol},
            )
            return JSONResponse({
                "ok": True, "accepted": False, "duplicate": True,
                "event_id": outcome.event_id, "symbol": outcome.symbol, **stdev,
            })

        detail = repository.symbol_detail(outcome.symbol)
        LOGGER.info(
            "Webhook accepted",
            extra={"event_id": outcome.event_id, "symbol": outcome.symbol},
        )
        return JSONResponse({
            "ok": True, "accepted": True, "duplicate": False,
            "event_id": outcome.event_id, "symbol": outcome.symbol, "state": detail,
            **({"reconciliation_hold": True} if outcome.reconciliation_hold else {}), **stdev,
        }, status_code=201)

    @application.post("/api/tradedesk/lifecycle")
    def tradedesk_lifecycle(
        payload: TradeDeskLifecyclePayload,
        request: Request,
    ) -> JSONResponse:
        if not secret_is_valid(resolved, request, {}):
            return JSONResponse(
                {"ok": False, "error": "authentication_failed"},
                status_code=401,
            )
        try:
            outcome = repository.ingest_tradedesk_lifecycle(payload)
        except Exception:
            LOGGER.exception(
                "TradeDesk lifecycle persistence failed",
                extra={
                    "event_id": payload.event_id,
                    "setup_id": payload.setup_id,
                    "event_type": payload.event_type,
                },
            )
            return JSONResponse(
                {"ok": False, "error": "processing_failed"},
                status_code=500,
            )
        LOGGER.info(
            "TradeDesk lifecycle event received",
            extra={
                "event_id": payload.event_id,
                "setup_id": payload.setup_id,
                "event_type": payload.event_type,
                "symbol": payload.symbol,
                "direction": payload.direction,
                "event_at": payload.event_at,
                "duplicate": outcome.duplicate,
            },
        )
        return JSONResponse({"ok": True, "event_id": payload.event_id})

    @application.get("/api/symbols")
    def symbols() -> dict[str, Any]:
        symbol_states = repository.symbols()
        return {
            "minimum_cluster_observations": MIN_CLUSTER_OBSERVATIONS,
            "location_migration_tendency": repository.location_migration_tendency(),
            "pressure_retirement": {
                "status": "retired",
                "active_generation": False,
            },
            "incomplete_taxonomy_count": (
                repository.count_incomplete_taxonomy_records()
            ),
            "symbols": symbol_states,
        }

    @application.get("/api/location-distribution/history")
    def location_distribution_history(
        window: str = Query("24H", pattern=r"^(24H|5D|20D)$"),
    ) -> JSONResponse:
        return JSONResponse(
            repository.location_distribution_history(window),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/groups")
    def saved_groups() -> JSONResponse:
        return JSONResponse(
            {"groups": repository.saved_groups()},
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    def current_group_regimes(inputs):
        members = {symbol for group in inputs["groups"] for symbol in group["members"]}
        return UnifiedMssEvidence(evidence_ledger()).read(regime_symbols=members)

    def workspace_seal(cursor):
        seal = None
        if cel_reads_enabled:
            cursor.execute("""
                SELECT e.epoch_id, e.head, p.recorded_at,
                       (SELECT count(*) FROM cel_capture c
                        LEFT JOIN cel_publication published USING (capture_id)
                        WHERE c.epoch_id = e.epoch_id AND published.capture_id IS NULL) AS pending
                FROM cel_epoch e
                LEFT JOIN cel_publication p ON p.epoch_id = e.epoch_id AND p.publication_no = e.head
                WHERE e.active
            """)
            seal = cursor.fetchone()
        checkpoint = Checkpoint(seal["epoch_id"], seal["head"]) if seal and seal["head"] else None
        return checkpoint, seal

    def workspace_freshness(cursor, symbols, evaluated_at, checkpoint, seal):
        cursor.execute("""
            SELECT max(received_at) AS received_at FROM observations
            WHERE symbol = ANY(%s) AND schema_version = '4.3' AND received_at <= %s
        """, (symbols, evaluated_at))
        return {
            "evaluated_at": evaluated_at, "latest_observation_received_at": cursor.fetchone()["received_at"],
            "cel": {
                "checkpoint": checkpoint.token if checkpoint else None,
                "published_at": seal["recorded_at"] if checkpoint else None,
                "pending_captures": seal["pending"] if seal else None,
            },
        }

    def group_evolution_readout(report):
        # Send the fields rendered by Group Evolution and its activity drawer.
        result = {key: report[key] for key in ("scope", "status", "group", "window", "location_flow", "activity", "near_miss")}
        result["structural"] = {"current_distribution": report["structural"].get("current_distribution")}
        result["structural_intelligence"] = {
            key: report["structural_intelligence"].get(key) for key in ("summary", "developments")
        }
        result["directional"] = {"mrz_migrations": report["directional"].get("mrz_migrations")}
        result["members"] = [{
            **{key: member.get(key) for key in ("symbol", "mrz", "location", "location_label", "migration_structure",
                "latest_structural_development", "route", "route_hypothesis", "route_hypothesis_label", "latest_activity_at")},
            "structural_intelligence": {key: (member.get("structural_intelligence") or {}).get(key)
                                        for key in ("recent_sequence", "migration_structure_label", "route_hypothesis")},
        } for member in report["members"]]
        result["radar_tracker"] = _radar_tracker([report])
        return result

    @application.get("/api/group-radar")
    def live_group_radar(window: Literal["24H", "5D", "20D"] = Query("24H"),
                         group_id: int | None = Query(None, ge=1)) -> JSONResponse:
        """Evaluate all live Radar cards and groups at the same database snapshot."""
        ledger = CanonicalEvidenceLedger(resolved.database_url)
        payload = None
        try:
            with ledger._read() as cursor:
                inputs = repository.group_evidence_inputs(window, group_id=group_id, connection=cursor.connection)
                if inputs is None:
                    raise HTTPException(status_code=404, detail="group_not_found")
                end = inputs["as_of"]
                groups = inputs["groups"]
                symbols = sorted({symbol for group in groups for symbol in group["members"]})
                checkpoint, seal = workspace_seal(cursor)
                breadth = opportunities = None
                if checkpoint:
                    sealed = OpportunityEvidence(ledger, checkpoint, live=True)
                    evaluations = UnifiedMssEvidence(ledger).project(
                        cursor, sealed, sealed._scope(cursor), symbols, include_regime=candidate_regime, as_of=end,
                    )
                    if candidate_regime:
                        inputs["migration_regimes"] = {
                            symbol: data["migration_regime"] for symbol, data in evaluations.items()
                        }
                    membership = [{"id": group["id"], "name": group["name"], "member_symbols": group["members"]}
                                  for group in sorted(groups, key=lambda group: group["id"])]
                    opportunities = {
                        "scope": "latest", "source_checkpoint": checkpoint.token, "evaluated_at": end.isoformat(),
                        **aggregate_mss_groups(membership, evaluations, window, end),
                    }
                    breadth = StructureBreadth(ledger, checkpoint, live=True).read(
                        end, cursor=cursor, window=window, group_id=group_id,
                    )
                overview = (build_all_groups_evidence(inputs) if group_id is None
                            else group_evolution_readout(build_named_group_evidence(inputs, groups[0])))
                overview["radar_stdev"] = stdev_tracker.project(
                    [_observation_event(row) for row in inputs["location_observations"] if row.received_at <= end],
                    cutoff=end, groups=groups, cursor=cursor,
                )
                payload = {
                    "overview": overview, "groups": groups if group_id is None else repository.saved_groups(connection=cursor.connection), "opportunities": opportunities, "breadth": breadth,
                    "freshness": workspace_freshness(cursor, symbols, end, checkpoint, seal),
                }
        except HTTPException:
            raise
        except Exception:
            LOGGER.exception("Live Group Radar snapshot failed")
        if payload is None:
            return JSONResponse({"detail": "group_evidence_unavailable"}, status_code=503,
                                headers={"Cache-Control": "no-store"})
        payload["freshness"]["served_at"] = datetime.now(timezone.utc)
        return JSONResponse(jsonable_encoder(payload), headers={"Cache-Control": "no-store"})

    @application.get("/api/symbols/{symbol}/live-workspace")
    def live_symbol_workspace(symbol: str) -> JSONResponse:
        """Read native and sealed Symbol Workspace projections at one boundary."""
        normalized = normalize_symbol(symbol)
        ledger = CanonicalEvidenceLedger(resolved.database_url)
        try:
            with ledger._read() as cursor:
                inputs = repository.opportunity_intelligence_inputs(symbols=[normalized], connection=cursor.connection)
                end = inputs["as_of"]
                detail = build_symbol_opportunity(inputs, normalized, as_known_at=end)
                if detail is None:
                    raise HTTPException(status_code=404, detail="opportunity_not_found")
                detail["evidence_snapshot"] = legacy_verification()
                detail["stdev"] = stdev_tracker.project(detail["observations"], cutoff=end, cursor=cursor)
                history = repository.symbol_inspection_history(normalized, as_known_at=end, connection=cursor.connection)
                history["evidence_snapshot"] = legacy_verification(end)
                intelligence = repository.structural_intelligence(normalized, as_known_at=end, connection=cursor.connection)
                checkpoint, seal = workspace_seal(cursor)
                unified = sealed_history = opportunity = None
                if checkpoint:
                    sealed = OpportunityEvidence(ledger, checkpoint, live=True)
                    unified = UnifiedMssEvidence(ledger).project(
                        cursor, sealed, sealed._scope(cursor), [normalized], include_regime=candidate_regime, as_of=end,
                    )[normalized]
                    unified.update(source_checkpoint=checkpoint.token, evaluated_at=end.isoformat(), scope="latest")
                    view = CanonicalReplay(ledger, normalized, checkpoint, _publication_cursor=cursor)
                    sealed_history = view.history()
                    if view.metadata["instrument_id"]:
                        sealed_history["native_mrz_references"] = ledger.native_mrz_references(
                            checkpoint, view.metadata["instrument_id"], cursor=cursor,
                        )
                    opportunity = sealed.symbol(normalized, cursor=cursor, view=view)
                payload = {"detail": detail, "history": history, "intelligence": intelligence, "unified": unified,
                           "sealed_history": sealed_history, "opportunity": opportunity,
                           "freshness": workspace_freshness(cursor, [normalized], end, checkpoint, seal)}
        except HTTPException:
            raise
        except Exception:
            LOGGER.exception("Live Symbol Workspace snapshot failed", extra={"symbol": normalized})
            raise HTTPException(status_code=503, detail="workspace_evidence_unavailable")
        payload["freshness"]["served_at"] = datetime.now(timezone.utc)
        return JSONResponse(jsonable_encoder(payload), headers={"Cache-Control": "no-store"})

    @application.get("/api/group-evidence")
    def all_group_evidence(
        window: str = Query("24H", pattern=r"^(24H|5D|20D)$"),
        checkpoint: str | None = Query(None),
    ) -> JSONResponse:
        try:
            inputs = repository.group_evidence_inputs(window)
            if inputs is None:
                raise RuntimeError("all-groups snapshot unexpectedly missing")
            if candidate_regime and checkpoint is None:
                inputs["migration_regimes"] = current_group_regimes(inputs)
            payload = build_all_groups_evidence(inputs)
            observations = inputs["location_observations"]
            selected = None
            if checkpoint is not None:
                ledger = evidence_ledger()
                selected = select_checkpoint(ledger, checkpoint)
                symbols = sorted({symbol for group in inputs["groups"] for symbol in group["members"]})
                visible = {row["observation_event_id"] for row in ledger.read(selected, symbols=symbols, kind="OBSERVATION")}
                observations = [row for row in observations if row.event_id in visible]
            payload["radar_stdev"] = stdev_tracker.project(
                [_observation_event(row) for row in observations if row.received_at <= inputs["as_of"]],
                checkpoint=selected, cutoff=inputs["as_of"], groups=inputs["groups"],
            )
        except HTTPException:
            raise
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except Exception:
            LOGGER.exception("All-groups evidence snapshot failed")
            return JSONResponse(
                {"detail": "group_evidence_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/group-evidence/{group_id}")
    def named_group_evidence(
        group_id: int,
        window: str = Query("24H", pattern=r"^(24H|5D|20D)$"),
    ) -> JSONResponse:
        try:
            inputs = repository.group_evidence_inputs(window, group_id=group_id)
            if inputs is None:
                raise HTTPException(status_code=404, detail="group_not_found")
            if candidate_regime:
                inputs["migration_regimes"] = current_group_regimes(inputs)
            payload = build_named_group_evidence(inputs, inputs["groups"][0])
        except HTTPException:
            raise
        except Exception:
            LOGGER.exception(
                "Named-group evidence snapshot failed",
                extra={"group_id": group_id, "window": window},
            )
            return JSONResponse(
                {"detail": "group_evidence_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/symbols/{symbol}/structural-intelligence")
    def symbol_structural_intelligence(
        symbol: str,
        as_known_at: datetime | None = Query(default=None),
        checkpoint: str | None = Query(default=None),
    ) -> JSONResponse:
        """One replay-safe structural result shared by every workspace."""
        replay = checkpoint_replay(symbol, checkpoint, as_known_at)
        try:
            payload = replay.intelligence() if replay else repository.structural_intelligence(symbol, as_known_at=as_known_at)
            if not replay:
                payload["evidence_snapshot"] = legacy_verification(as_known_at)
            if candidate_regime and not replay and as_known_at is None:
                regime = unified_mss_response(symbol)["migration_regime"]
                payload.update(migration_structure=regime["category"], migration_structure_label=regime["label"],
                               migration_regime=regime,
                               classification_basis="candidate_persistent_migration_regime")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            LOGGER.exception(
                "Structural intelligence unavailable",
                extra={"symbol": symbol},
            )
            return JSONResponse(
                {"detail": "structural_intelligence_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.post("/api/structural-transitions/{transition_id}/review")
    def review_structural_transition(
        transition_id: int,
        request: StructuralTransitionReviewRequest,
    ) -> JSONResponse:
        try:
            payload = repository.review_structural_transition(
                transition_id,
                action=request.action,
                expected_version=request.expected_version,
                operator_identity=request.operator_identity,
                note=request.note,
            )
        except StructuralTransitionConflict as exc:
            status_code = 404 if exc.code == "transition_not_found" else 409
            raise HTTPException(status_code=status_code, detail=exc.code) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/structural-transitions/{transition_id}")
    def structural_transition_detail(
        transition_id: int,
        window: Literal["24H", "5D", "20D"] = Query("20D"),
    ) -> JSONResponse:
        try:
            payload = repository.structural_transition_detail(
                transition_id,
                window=window,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if payload is None:
            raise HTTPException(status_code=404, detail="transition_not_found")
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/opportunities")
    def opportunity_overview(
        group_id: int | None = Query(None, ge=1),
        as_known_at: datetime | None = Query(None),
    ) -> JSONResponse:
        """Return deterministic research episodes derived from canonical evidence."""
        try:
            inputs = repository.opportunity_intelligence_inputs()
            if group_id is not None and not any(
                int(group["id"]) == group_id for group in inputs["groups"]
            ):
                raise HTTPException(status_code=404, detail="group_not_found")
            payload = build_opportunity_overview(
                inputs,
                group_id=group_id,
                as_known_at=as_known_at,
            )
        except HTTPException:
            raise
        except Exception:
            LOGGER.exception(
                "Opportunity Intelligence overview failed",
                extra={"group_id": group_id},
            )
            return JSONResponse(
                {"detail": "opportunity_intelligence_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/opportunities/compare")
    def opportunity_comparison(
        group_id: int = Query(..., ge=1),
        symbol_a: str = Query(..., min_length=1),
        symbol_b: str = Query(..., min_length=1),
        as_known_at: datetime | None = Query(None),
        as_known_at_a: datetime | None = Query(None),
        as_known_at_b: datetime | None = Query(None),
    ) -> JSONResponse:
        """Return two group members reconstructed from one canonical snapshot."""
        try:
            requested = [symbol_a, symbol_b]
            inputs = repository.opportunity_intelligence_inputs(symbols=requested)
            group = next(
                (
                    item
                    for item in inputs["groups"]
                    if int(item["id"]) == group_id
                ),
                None,
            )
            if group is None:
                raise HTTPException(status_code=404, detail="group_not_found")
            members = {str(symbol).upper() for symbol in group["members"]}
            normalized = [str(symbol).strip().upper() for symbol in requested]
            if normalized[0] == normalized[1]:
                raise HTTPException(
                    status_code=422,
                    detail="comparison_symbols_must_differ",
                )
            if any(symbol not in members for symbol in normalized):
                raise HTTPException(
                    status_code=422,
                    detail="comparison_symbol_not_in_group",
                )
            cursors = [
                as_known_at_a or as_known_at,
                as_known_at_b or as_known_at,
            ]
            details = [
                build_symbol_opportunity(
                    inputs,
                    symbol,
                    as_known_at=cursor,
                )
                for symbol, cursor in zip(normalized, cursors, strict=True)
            ]
            details = [
                detail
                if detail is not None
                else build_empty_symbol_opportunity(
                    inputs,
                    symbol,
                    as_known_at=cursor,
                )
                for detail, symbol, cursor in zip(
                    details,
                    normalized,
                    cursors,
                    strict=True,
                )
            ]
            payload = {
                "schema_version": "opportunity-intelligence.comparison.v1",
                "group": group,
                "as_of": inputs["as_of"].isoformat(),
                "synchronised": as_known_at_a is None and as_known_at_b is None,
                "details": details,
            }
        except HTTPException:
            raise
        except Exception:
            LOGGER.exception(
                "Opportunity comparison failed",
                extra={
                    "group_id": group_id,
                    "symbol_a": symbol_a,
                    "symbol_b": symbol_b,
                },
            )
            return JSONResponse(
                {"detail": "opportunity_comparison_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/opportunities/{symbol}")
    def symbol_opportunity(
        symbol: str,
        as_known_at: datetime | None = Query(None),
        checkpoint: str | None = Query(default=None),
    ) -> JSONResponse:
        """Return one symbol's as-known-at opportunity reconstruction."""
        replay = checkpoint_replay(symbol, checkpoint, as_known_at)
        if replay:
            payload = replay.opportunity()
            payload["stdev"] = stdev_tracker.project(payload["observations"], checkpoint=replay.checkpoint)
            return JSONResponse(payload, headers={"Cache-Control": "no-store, max-age=0"})
        try:
            inputs = repository.opportunity_intelligence_inputs(symbols=[symbol])
            payload = build_symbol_opportunity(
                inputs,
                symbol,
                as_known_at=as_known_at,
            )
            if payload is None:
                normalized_symbol = str(symbol).strip().upper()
                has_canonical_history = any(
                    observation.symbol == normalized_symbol
                    for observation in inputs.get("observations", ())
                )
                if as_known_at is not None and has_canonical_history:
                    payload = build_empty_symbol_opportunity(
                        inputs,
                        normalized_symbol,
                        as_known_at=as_known_at,
                    )
                else:
                    raise HTTPException(status_code=404, detail="opportunity_not_found")
            payload["evidence_snapshot"] = legacy_verification(as_known_at)
            payload["stdev"] = stdev_tracker.project(
                payload["observations"], cutoff=datetime.fromisoformat(payload["as_known_at"]),
            )
        except HTTPException:
            raise
        except Exception:
            LOGGER.exception(
                "Symbol Opportunity Intelligence failed",
                extra={"symbol": symbol},
            )
            return JSONResponse(
                {"detail": "opportunity_intelligence_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return JSONResponse(
            payload,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.post("/api/groups", status_code=201)
    def create_saved_group(payload: SavedGroupInput) -> JSONResponse:
        try:
            group = repository.create_saved_group(payload.name, payload.members)
        except SavedGroupNameConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReadOnlySqlTransaction as exc:
            raise HTTPException(status_code=503, detail="Saved groups are read-only on this server. Open a writable workspace to save your changes.") from exc
        report = repository.saved_group_report(group["id"])
        return JSONResponse(
            report,
            status_code=201,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/groups/{group_id}")
    def saved_group(group_id: int) -> JSONResponse:
        report = repository.saved_group_report(group_id)
        if report is None:
            raise HTTPException(status_code=404, detail="group_not_found")
        return JSONResponse(
            report,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.put("/api/groups/{group_id}")
    def update_saved_group(group_id: int, payload: SavedGroupInput,
                           group_revision: datetime | None = Header(default=None)) -> JSONResponse:
        if group_revision is not None and group_revision.utcoffset() is None:
            raise HTTPException(status_code=400, detail="A timezone-aware group revision is required")
        try:
            group = repository.update_saved_group(group_id, payload.name, payload.members,
                                                  expected_updated_at=group_revision)
        except (SavedGroupNameConflict, SavedGroupRevisionConflict) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReadOnlySqlTransaction as exc:
            raise HTTPException(status_code=503, detail="Saved groups are read-only on this server. Open a writable workspace to save your changes.") from exc
        if group is None:
            raise HTTPException(status_code=404, detail="group_not_found")
        report = repository.saved_group_report(group_id)
        return JSONResponse(
            report,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.delete("/api/groups/{group_id}")
    def delete_saved_group(group_id: int) -> JSONResponse:
        group = repository.delete_saved_group(group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="group_not_found")
        return JSONResponse(
            {"ok": True, "deleted_group": group},
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/groups/{group_id}/migration-path")
    def saved_group_migration_path(group_id: int) -> JSONResponse:
        path = repository.saved_group_migration_path(group_id)
        if path is None:
            raise HTTPException(status_code=404, detail="group_not_found")
        return JSONResponse(
            path,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/groups/{group_id}/peer-pressure")
    def saved_group_peer_pressure(
        group_id: int,
        window: str = Query("24H", pattern=r"^(24H|5D|20D)$"),
    ) -> JSONResponse:
        group = repository.saved_group_report(group_id)
        if group is None:
            raise HTTPException(status_code=404, detail="group_not_found")
        return JSONResponse(
            {
                "status": "retired",
                "deprecated": True,
                "window": window,
                "group_id": group_id,
                "member_count": len(group["members"]),
                "categories": {"higher": [], "lower": [], "none": []},
                "counts": {"higher": 0, "lower": 0, "none": len(group["members"])},
            },
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/notifications/config")
    def notification_config() -> JSONResponse:
        return JSONResponse(
            {
                "supported": notification_service.web_push_configured,
                "vapid_public_key": (
                    resolved.web_push_vapid_public_key
                    if notification_service.web_push_configured
                    else None
                ),
                "latest_notification_id": notification_repository.latest_notification_id(),
                "preferences": notification_repository.notification_preferences(),
            },
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/notifications/preferences")
    def notification_preferences() -> JSONResponse:
        return JSONResponse(
            notification_repository.notification_preferences(),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.put("/api/notifications/preferences")
    def update_notification_preferences(
        preferences: NotificationPreferencesPayload,
    ) -> JSONResponse:
        try:
            payload = notification_repository.update_notification_preferences(preferences)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse(payload, headers={"Cache-Control": "no-store, max-age=0"})

    @application.get("/api/mrz/events")
    def mrz_event_history(
        limit: int = Query(default=200, ge=1, le=500),
    ) -> JSONResponse:
        events = notification_repository.event_history(limit)
        from urllib.parse import urlencode

        history, checkpoint = UnifiedMssEvidence(CanonicalEvidenceLedger(resolved.database_url)).global_history()
        for event in history:
            invalidated = event["event_type"].endswith("_INVALIDATED")
            identity = (f"mss-invalidation:{event['event_id']}" if invalidated else f"mss:{event['mss_id']}")
            title = ("Bullish" if event["direction"] == "BUY" else "Bearish") + " MSS" + (" Invalidated" if invalidated else "")
            pivot = event["broken_pivot"]
            trigger = event["trigger"]
            anchor = event.get("invalidation_pivot")
            reference = (f" · Invalidation {anchor['classification']} #{anchor['sequence']}: {anchor['midpoint']}" if anchor else "")
            events.append({
                "id": identity, "symbol": event["symbol"], "event_type": event["event_type"],
                "event_name": title, "occurred_at": event["occurred_at"],
                "body": f"Broken {pivot['classification']}: {pivot['midpoint']}{reference} · Migration #{trigger.get('sequence')} at {trigger.get('midpoint')}",
                "destination": "/mrz/symbols?" + urlencode({
                    "symbol": event["symbol"], "tab": "map", "checkpoint": checkpoint,
                    "event": identity, "event_kind": event["event_type"], "instrument_id": event["canonical_instrument_id"],
                }),
            })
        events.sort(key=lambda event: (event["occurred_at"], str(event["id"])), reverse=True)
        return JSONResponse({"events": events[:limit]}, headers={"Cache-Control": "no-store, max-age=0"})


    @application.get("/api/mrz/pressure-history")
    def mrz_pressure_history(
        limit: int = Query(default=200, ge=1, le=500),
    ) -> JSONResponse:
        return JSONResponse(
            {"events": notification_repository.pressure_history(limit)},
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.post("/api/notifications/subscriptions", status_code=201)
    def create_notification_subscription(
        subscription: PushSubscriptionPayload,
    ) -> JSONResponse:
        if not notification_service.web_push_configured:
            raise HTTPException(status_code=503, detail="web_push_not_configured")
        stored = notification_repository.upsert_subscription(subscription)
        if not stored["enabled"] and stored["disabled_reason"] == "expired":
            raise HTTPException(status_code=410, detail="subscription_expired")
        return JSONResponse(
            {"ok": True, "subscribed": True},
            status_code=201,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.delete("/api/notifications/subscriptions")
    def delete_notification_subscription(
        subscription: PushSubscriptionDelete,
    ) -> JSONResponse:
        notification_repository.disable_subscription(subscription.endpoint)
        return JSONResponse(
            {"ok": True, "subscribed": False},
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/notifications/events")
    def notification_events(after: int = 0) -> JSONResponse:
        if after < 0:
            raise HTTPException(status_code=400, detail="after_must_be_non_negative")
        return JSONResponse(
            {
                "events": notification_repository.site_events_after(after),
                "latest_notification_id": notification_repository.latest_notification_id(),
            },
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/notifications/inbox")
    def notification_inbox(
        limit: int = Query(default=50, ge=1, le=100),
    ) -> JSONResponse:
        return JSONResponse(
            notification_repository.inbox(limit),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.post("/api/notifications/inbox/{notification_id}/read")
    def mark_notification_read(notification_id: int) -> JSONResponse:
        if not notification_repository.mark_read(notification_id):
            raise HTTPException(status_code=404, detail="notification_not_found")
        return JSONResponse({"ok": True, "notification_id": notification_id})

    @application.post("/api/notifications/inbox/read-by-source")
    def mark_notification_read_by_source(
        payload: NotificationSourceEventRead,
    ) -> JSONResponse:
        if not notification_repository.mark_read_by_source_event_key(
            payload.source_event_key
        ):
            raise HTTPException(status_code=404, detail="notification_not_found")
        return JSONResponse({"ok": True})

    @application.post("/api/notifications/inbox/{notification_id}/dismiss")
    def dismiss_notification(notification_id: int) -> JSONResponse:
        if not notification_repository.dismiss(notification_id):
            raise HTTPException(status_code=404, detail="notification_not_found")
        return JSONResponse({"ok": True, "notification_id": notification_id})

    @application.post("/api/notifications/inbox/mark-all-read")
    def mark_all_notifications_read() -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "updated_count": notification_repository.mark_all_read(),
        })

    @application.post("/api/notifications/inbox/clear")
    def clear_notification_inbox() -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "dismissed_count": notification_repository.clear_inbox(),
        })

    @application.get("/api/diagnostics/activation-feasibility")
    def activation_feasibility() -> JSONResponse:
        observations, active_symbols, near_miss_episodes = (
            repository.activation_feasibility_inputs()
        )
        service = ActivationFeasibilityService(
            lambda: observations,
            active_symbol_reader=lambda: active_symbols,
            near_miss_episode_reader=lambda: near_miss_episodes,
        )
        return JSONResponse(
            service.generate_report(),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.post(
        "/api/diagnostics/activation-feasibility/near-misses/{symbol}/promote"
    )
    def promote_current_near_miss(
        symbol: str,
        command: NearMissPromotionRequest,
        background_tasks: BackgroundTasks,
    ) -> JSONResponse:
        try:
            outcome = repository.promote_current_near_miss(
                symbol,
                command.route,
                command.candidate_identity,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PromotionConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        background_tasks.add_task(
            run_notification_trigger,
            notification_service,
            outcome.trigger_event_id,
        )
        state = repository.symbol_detail(outcome.symbol)
        return JSONResponse(
            {
                "ok": True,
                "promoted": not outcome.duplicate,
                "duplicate": outcome.duplicate,
                "symbol": outcome.symbol,
                "route": outcome.route.value,
                "candidate_identity": outcome.candidate_identity,
                "state": state,
            },
            status_code=200 if outcome.duplicate else 201,
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/diagnostics/mrz-robustness")
    def mrz_robustness() -> JSONResponse:
        service = MRZRobustnessService(repository.mrz_robustness_inputs)
        return JSONResponse(
            service.generate_report(),
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @application.get("/api/symbols/{symbol}")
    def symbol_detail(symbol: str) -> dict[str, Any]:
        try:
            detail = repository.symbol_detail(symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if detail is None:
            raise HTTPException(status_code=404, detail="symbol_not_found")
        return detail

    def evidence_ledger() -> CanonicalEvidenceLedger:
        if not cel_reads_enabled:
            raise HTTPException(status_code=404, detail="checkpoint_replay_unavailable")
        return CanonicalEvidenceLedger(resolved.database_url)

    def select_checkpoint(ledger: CanonicalEvidenceLedger, token: str) -> Checkpoint:
        try:
            selected = ledger.current_checkpoint() if token == "latest" else Checkpoint.from_token(token)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid_checkpoint") from exc
        if selected is None:
            raise HTTPException(status_code=404, detail="checkpoint_not_found")
        return selected

    def checkpoint_replay(symbol: str, token: str | None, as_known_at: datetime | None) -> CanonicalReplay | None:
        if token is None:
            return None
        if as_known_at is not None:
            raise HTTPException(status_code=400, detail="choose_checkpoint_or_legacy_time")
        ledger = evidence_ledger()
        try:
            return CanonicalReplay(ledger, symbol, select_checkpoint(ledger, token))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CelIntegrityError as exc:
            LOGGER.exception("CEL checkpoint integrity failure")
            raise HTTPException(status_code=503, detail="checkpoint_evidence_unavailable") from exc

    def opportunity_response(checkpoint: str, symbol: str | None = None, *,
                             tracker_window: str | None = None, tracker_as_of: datetime | None = None) -> JSONResponse:
        ledger = evidence_ledger()
        evidence = OpportunityEvidence(ledger, select_checkpoint(ledger, checkpoint), live=checkpoint == "latest")
        try:
            material = (evidence.groups(radar_window=tracker_window, radar_as_of=tracker_as_of)
                        if symbol is None else evidence.symbol(symbol))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CelIntegrityError as exc:
            LOGGER.exception("CEL opportunity evidence integrity failure")
            raise HTTPException(status_code=503, detail="checkpoint_evidence_unavailable") from exc
        return JSONResponse(material, headers={"Cache-Control": "no-store"})

    @application.get("/api/symbols/{symbol}/opportunity-evidence")
    def symbol_opportunity_evidence(symbol: str, checkpoint: str = Query("latest")) -> JSONResponse:
        return opportunity_response(checkpoint, symbol)

    @application.get("/api/group-opportunities")
    def group_opportunity_evidence(
        checkpoint: str = Query("latest"),
        tracker_window: Literal["24H", "5D", "20D"] | None = Query(default=None),
        tracker_as_of: datetime | None = Query(default=None),
    ) -> JSONResponse:
        if tracker_as_of is not None and (tracker_window is None or tracker_as_of.utcoffset() is None):
            raise HTTPException(status_code=400, detail="A timezone-aware tracker cutoff requires a tracker period")
        return opportunity_response(checkpoint, tracker_window=tracker_window, tracker_as_of=tracker_as_of)

    def unified_mss_response(symbol: str | None = None, *, window: str = "24H",
                             activity_as_of: datetime | None = None) -> dict:
        if activity_as_of is not None and activity_as_of.utcoffset() is None:
            raise HTTPException(status_code=400, detail="MSS activity cutoff must include a timezone")
        try:
            return UnifiedMssEvidence(evidence_ledger()).read(
                symbol, window=window, activity_as_of=activity_as_of,
                include_regime=candidate_regime and symbol is not None)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CelIntegrityError as exc:
            LOGGER.exception("Unified MSS canonical evidence integrity failure")
            raise HTTPException(status_code=503, detail="canonical_evidence_unavailable") from exc

    @application.get("/api/mss-intelligence/{symbol}")
    def unified_symbol_mss(symbol: str, checkpoint: str = Query("latest")) -> JSONResponse:
        if checkpoint == "latest":
            result = unified_mss_response(symbol)
        else:
            ledger = evidence_ledger()
            result = UnifiedMssEvidence(ledger).read_checkpoint(
                symbol, select_checkpoint(ledger, checkpoint), include_regime=candidate_regime,
            )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @application.get("/api/mss-intelligence/{symbol}/events/{mss_id}")
    def unified_mss_event(symbol: str, mss_id: UUID, checkpoint: str = Query("latest")) -> JSONResponse:
        if checkpoint != "latest":
            from app.unified_mss_notifications import notification_event

            ledger = evidence_ledger()
            receipt = notification_event(ledger, symbol, mss_id, checkpoint)
            if receipt is not None:
                return JSONResponse(receipt, headers={"Cache-Control": "no-store"})
            result = UnifiedMssEvidence(ledger).read_checkpoint(symbol, select_checkpoint(ledger, checkpoint))
        else:
            result = unified_mss_response(symbol)
        event = next((item for item in result["mss_history"] if item["mss_id"] == str(mss_id)), None)
        if event is None:
            event = next((item for item in result["invalidation_events"] if item["event_id"] == str(mss_id)), None)
        if event is None:
            raise HTTPException(status_code=404, detail="mss_event_not_found")
        return JSONResponse({"event": event, "supports": [], "coverage": result["coverage"],
                             "source_checkpoint": result["source_checkpoint"]}, headers={"Cache-Control": "no-store"})

    @application.get("/api/group-mss-intelligence")
    def unified_group_mss(
        window: Literal["24H", "5D", "20D"] = Query("24H"),
        activity_as_of: datetime | None = Query(None),
        checkpoint: Literal["latest"] = Query("latest"),
    ) -> JSONResponse:
        return JSONResponse(unified_mss_response(window=window, activity_as_of=activity_as_of),
                            headers={"Cache-Control": "no-store"})

    @application.get("/api/group-structure-breadth")
    def group_structure_breadth(
        checkpoint: str = Query("latest"), as_of: datetime | None = Query(default=None),
    ) -> JSONResponse:
        end = as_of or datetime.now(timezone.utc)
        if end.utcoffset() is None:
            raise HTTPException(status_code=400, detail="A timezone-aware breadth cutoff is required")
        ledger = evidence_ledger()
        selected = select_checkpoint(ledger, checkpoint)
        try:
            payload = StructureBreadth(ledger, selected, live=checkpoint == "latest").read(end)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except CelIntegrityError as exc:
            LOGGER.exception("CEL Structure Breadth evidence integrity failure")
            raise HTTPException(status_code=503, detail="structure_breadth_unavailable") from exc
        return JSONResponse(jsonable_encoder(payload), headers={"Cache-Control": "no-store"})

    @application.get("/api/symbols/{symbol}/evidence-checkpoints")
    def evidence_checkpoints(symbol: str, checkpoint: str = Query("latest")) -> JSONResponse:
        ledger = evidence_ledger()
        selected = select_checkpoint(ledger, checkpoint)
        try:
            choices = ledger.checkpoints(selected, normalize_symbol(symbol))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"selected": selected.token, "checkpoints": [item.token for item in choices]},
                            headers={"Cache-Control": "no-store"})

    @application.get("/api/symbols/{symbol}/canonical-evidence")
    def canonical_evidence(symbol: str, checkpoint: str = Query("latest"), evidence_id: str | None = None,
                           version_id: str | None = None, history: bool = False,
                           native_key: str | None = Query(default=None, min_length=1, max_length=512),
                           kind: Literal["MRZ_ACTIVATED", "MRZ_MIGRATED"] | None = None) -> JSONResponse:
        ledger = evidence_ledger()
        if resolved.app_env == "production" and (history or not (native_key or evidence_id or version_id)):
            raise HTTPException(status_code=404, detail="checkpoint_audit_unavailable")
        selected = select_checkpoint(ledger, checkpoint)
        try:
            if (native_key is None) != (kind is None) or (native_key and (history or evidence_id or version_id)):
                raise ValueError("Use a native MRZ reference with its kind, or an evidence identity or version")
            if evidence_id is not None:
                evidence_id = str(UUID(evidence_id))
            if version_id is not None:
                version_id = str(UUID(version_id))
            normalized = normalize_symbol(symbol)
            matches = ledger.resolve_alias(selected, native_key) if native_key else ()
            if native_key:
                records = ledger.read(selected, symbol=normalized, evidence_id=matches[0], kind=kind) if len(matches) == 1 else []
                records = [row for row in records if row["effect"] != "retract"]
            else:
                records = ledger.read(selected, symbol=normalized, evidence_id=evidence_id,
                                      version_id=version_id, history=history)
            excluded = ledger.coverage_exclusion(selected, normalized) if not records else None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="checkpoint_not_found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CelIntegrityError as exc:
            LOGGER.exception("CEL evidence integrity failure")
            raise HTTPException(status_code=503, detail="checkpoint_evidence_unavailable") from exc
        return JSONResponse(json.loads(json_text({"checkpoint": selected.token, "records": records,
                                                 "coverage_exclusion": excluded,
                                                 **({"native_key": native_key} if native_key else {})})),
                            headers={"Cache-Control": "no-store"})

    @application.get("/api/symbols/{symbol}/history")
    def symbol_inspection_history(symbol: str, as_known_at: datetime | None = Query(default=None),
                                  checkpoint: str | None = Query(default=None),
                                  native_references: bool = False) -> JSONResponse:
        replay = checkpoint_replay(symbol, checkpoint, as_known_at)
        try:
            history = replay.history() if replay else repository.symbol_inspection_history(symbol, as_known_at=as_known_at)
            if replay and native_references and replay.metadata["instrument_id"]:
                history["native_mrz_references"] = evidence_ledger().native_mrz_references(
                    replay.checkpoint, replay.metadata["instrument_id"],
                )
            if not replay:
                history["evidence_snapshot"] = legacy_verification(as_known_at)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(history, headers={"Cache-Control": "no-store, max-age=0"})

    @application.get("/api/symbols/{symbol}/mrz")
    def symbol_mrz(symbol: str) -> dict[str, Any]:
        return symbol_detail(symbol)

    return application


def record_rejection(repository: EdgeRepository, **kwargs: Any) -> None:
    try:
        repository.record_rejection(**kwargs)
    except Exception:
        LOGGER.exception("Unable to persist ingestion rejection")
    LOGGER.warning(
        "Webhook rejected",
        extra={
            "event_id": kwargs.get("event_id"),
            "reason_code": kwargs.get("reason_code"),
        },
    )


def run_notification_trigger(
    notification_service: NotificationService,
    trigger_event_id: str,
) -> None:
    try:
        notification_service.process_trigger_event(trigger_event_id)
    except Exception:
        LOGGER.exception(
            "Notification processing failed after authoritative MRZ persistence",
            extra={"trigger_event_id": trigger_event_id},
        )


def run_notification_recovery(notification_service: NotificationService) -> None:
    try:
        notification_service.recover()
    except Exception:
        LOGGER.exception("Notification recovery failed; MRZ authority is unaffected")


def log_transition(transition: Any) -> None:
    old = transition.old_mrz
    new = transition.new_mrz
    LOGGER.info(
        transition.event_type.value,
        extra={
            "event_type": transition.event_type.value,
            "event_id": transition.trigger_event_id,
            "symbol": transition.symbol,
            "route_owner": transition.route_owner.value,
            "old_core_mrz_lower": str(old.core_mrz_lower) if old else None,
            "old_core_mrz_upper": str(old.core_mrz_upper) if old else None,
            "core_mrz_lower": str(new.core_mrz_lower),
            "core_mrz_upper": str(new.core_mrz_upper),
        },
    )
