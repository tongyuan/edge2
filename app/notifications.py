from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from uuid import UUID

from psycopg2.extras import Json, RealDictCursor
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pywebpush import WebPushException, webpush

from app.config import Settings
from app.db import connect, transaction
from app.stdev_tracker import resolve_timeframes


LOGGER = logging.getLogger("edge2.notifications")
PERMANENT_SUBSCRIPTION_FAILURES = {404, 410}
MAX_DELIVERY_ATTEMPTS = 3
RETRYABLE_PROVIDER_FAILURES = {408, 425, 429}
PRESSURE_EVENT_TYPE = "POST_ACTIVATION_PRESSURE_CHANGED"
PRESSURE_DIRECTIONS = {"UP", "DOWN"}
PUSH_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9:._-]{0,39}$")
PUSH_CANDIDATE_PATTERN = re.compile(r"^[a-f0-9]{64}$")
PUSH_DEVELOPMENT_PATTERN = re.compile(r"^SD:[a-f0-9]{24}$")
def should_notify_pressure_transition(previous_state: str, current_state: str) -> bool:
    """Return whether a persisted state change enters directional pressure."""
    return previous_state != current_state and current_state in PRESSURE_DIRECTIONS


def build_push_destination(
    event_type: str,
    symbol: str,
    event_context: Mapping[str, Any] | None = None,
) -> str:
    """Return one validated internal landing path for a supported push event."""
    if not PUSH_SYMBOL_PATTERN.fullmatch(symbol):
        return "/"
    encoded_symbol = quote(symbol, safe="")
    if event_type == "STDEV":
        context = event_context or {}
        detail = context["stdev_context"]
        params = {
            "symbol": symbol, "tab": "map", "event": context["source_event_key"],
            "event_kind": "STDEV_OBSERVATION", "as_known_at": detail["known_at"],
        }
        if detail["instrument_id"]:
            params["instrument_id"] = detail["instrument_id"]
        return "/mrz/symbols?" + urlencode(params)
    if event_type in {"MSS", "MSS_INVALIDATED"}:
        context = event_context or {}
        try:
            kind = {"BUY": "BULLISH_MSS", "SELL": "BEARISH_MSS"}[context["mss_opportunity"]]
            if event_type == "MSS_INVALIDATED":
                kind += "_INVALIDATED"
                event = f"mss-invalidation:{UUID(str(context['mss_invalidation_id']))}"
            else:
                event = f"mss:{UUID(str(context.get('unified_mss_id') or context['mss_id']))}"
            instrument = str(UUID(str(context["mss_instrument_id"])))
            epoch = UUID(str(context["mss_epoch_id"]))
            publication = int(context["mss_publication_no"])
        except (KeyError, ValueError, TypeError):
            return "/"
        if publication < 1:
            return "/"
        return "/mrz/symbols?" + urlencode({
            "symbol": symbol, "tab": "map", "event": event, "event_kind": kind,
            "checkpoint": f"{epoch}:{publication}", "instrument_id": instrument,
        })
    if event_type == "STRUCTURAL_TRANSITION":
        transition_id = (event_context or {}).get("structural_transition_id")
        try:
            transition_id = int(transition_id)
        except (TypeError, ValueError):
            return "/"
        if transition_id < 1:
            return "/"
        return (
            "/mrz/watchlists?group=all&window=20D"
            f"&symbol={encoded_symbol}&transition={transition_id}"
        )
    if event_type == "STRUCTURAL_DEVELOPMENT":
        context = event_context or {}
        kind = context.get("structural_development_type")
        if kind in {"EH", "EL"}:
            try:
                path = urlsplit(context["canonical_evidence_ref"])
                params = parse_qs(path.query)
                development = params["development"][0]
                epoch, publication = params["checkpoint"][0].split(":")
                instrument = str(UUID(params["instrument_id"][0]))
                if (path.scheme or path.netloc or path.path != "/mrz/symbols"
                        or params["symbol"] != [symbol]
                        or not PUSH_DEVELOPMENT_PATTERN.fullmatch(development)
                        or int(publication) < 1):
                    return "/"
                checkpoint = f"{UUID(epoch)}:{int(publication)}"
            except (KeyError, ValueError, TypeError, IndexError):
                return "/"
            return "/mrz/symbols?" + urlencode({
                "symbol": symbol, "tab": "map", "development": development,
                "event": development, "event_kind": f"STRUCTURAL_{kind}_CONFIRMED",
                "checkpoint": checkpoint, "instrument_id": instrument,
            })
        development_id = context.get("structural_development_id")
        try:
            development_id = int(development_id)
        except (TypeError, ValueError):
            return "/"
        if development_id < 1:
            return "/"
        return (
            f"/mrz/symbols?symbol={encoded_symbol}"
            f"&focus=migration-path&development={development_id}"
        )
    if event_type in {"MRZ_ACTIVATED", "MRZ_MIGRATED"}:
        return f"/mrz/symbols?symbol={encoded_symbol}"
    if event_type == PRESSURE_EVENT_TYPE:
        return f"/mrz/events?symbol={encoded_symbol}"
    if event_type == "MRZ_NEAR_MISS":
        candidate_identity = str(
            (event_context or {}).get("candidate_identity") or ""
        )
        if not PUSH_CANDIDATE_PATTERN.fullmatch(candidate_identity):
            return "/"
        return (
            "/diagnostics/activation-feasibility?symbol="
            f"{encoded_symbol}&candidate={quote(candidate_identity, safe='')}"
            "#current-production-near-misses"
        )
    return "/"


class PushSubscriptionKeys(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    p256dh: str = Field(min_length=40, max_length=512, pattern=r"^[A-Za-z0-9_-]+={0,2}$")
    auth: str = Field(min_length=8, max_length=256, pattern=r"^[A-Za-z0-9_-]+={0,2}$")


class PushSubscriptionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    endpoint: str = Field(min_length=12, max_length=4096)
    keys: PushSubscriptionKeys

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("endpoint must be an absolute HTTPS URL")
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError("endpoint must not contain credentials or a fragment")
        return value


class PushSubscriptionDelete(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    endpoint: str = Field(min_length=12, max_length=4096)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return PushSubscriptionPayload.validate_endpoint(value)


class NotificationSourceEventRead(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_event_key: str = Field(min_length=1, max_length=512)


class NotificationPreferencesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_scope: Literal["TRACKED_GROUPS_ONLY", "ALL_SYMBOLS"]
    activation_enabled: bool
    migration_enabled: bool
    pressure_enabled: bool
    near_miss_enabled: bool
    structural_transition_enabled: bool = True
    structural_development_enabled: bool = False
    mss_enabled: bool | None = None
    stdev_enabled: bool | None = None
    stdev_route: Literal["all", "BTD", "STR"] | None = None
    stdev_timeframe: Literal["any", "D", "W", "both"] | None = None
    stdev_depth: int | None = Field(default=None, ge=1, le=4)


class NotificationRepository:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def upsert_subscription(self, subscription: PushSubscriptionPayload) -> dict[str, Any]:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO web_push_subscriptions (endpoint, p256dh, auth)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (endpoint) DO UPDATE SET
                        p256dh = EXCLUDED.p256dh,
                        auth = EXCLUDED.auth,
                        enabled_at = CASE
                            WHEN web_push_subscriptions.enabled
                                THEN web_push_subscriptions.enabled_at
                            WHEN web_push_subscriptions.disabled_reason = 'expired'
                              AND web_push_subscriptions.p256dh = EXCLUDED.p256dh
                              AND web_push_subscriptions.auth = EXCLUDED.auth
                                THEN web_push_subscriptions.enabled_at
                            ELSE clock_timestamp()
                        END,
                        enabled = NOT COALESCE((
                            web_push_subscriptions.disabled_reason = 'expired'
                            AND web_push_subscriptions.p256dh = EXCLUDED.p256dh
                            AND web_push_subscriptions.auth = EXCLUDED.auth
                        ), FALSE),
                        disabled_reason = CASE
                            WHEN web_push_subscriptions.disabled_reason = 'expired'
                              AND web_push_subscriptions.p256dh = EXCLUDED.p256dh
                              AND web_push_subscriptions.auth = EXCLUDED.auth
                                THEN 'expired'
                            ELSE NULL
                        END,
                        updated_at = clock_timestamp(),
                        failure_count = 0
                    RETURNING id, enabled, disabled_reason
                    """,
                    (
                        subscription.endpoint,
                        subscription.keys.p256dh,
                        subscription.keys.auth,
                    ),
                )
                row = cursor.fetchone()
                return {
                    "id": int(row[0]),
                    "enabled": bool(row[1]),
                    "disabled_reason": row[2],
                }

    def disable_subscription(self, endpoint: str) -> bool:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE web_push_subscriptions
                    SET enabled = FALSE, disabled_reason = 'operator',
                        updated_at = clock_timestamp()
                    WHERE endpoint = %s AND enabled = TRUE
                    """,
                    (endpoint,),
                )
                return cursor.rowcount > 0

    def notification_preferences(self) -> dict[str, Any]:
        connection = connect(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT preferences.alert_scope,
                           preferences.activation_enabled,
                           preferences.migration_enabled,
                           preferences.pressure_enabled,
                           preferences.near_miss_enabled,
                           preferences.structural_transition_enabled,
                           preferences.structural_development_enabled,
                           preferences.structural_development_enabled_at,
                           preferences.mss_enabled,
                           preferences.stdev_enabled, preferences.stdev_route,
                           preferences.stdev_timeframe, preferences.stdev_depth,
                           preferences.updated_at,
                           COALESCE(release.available, FALSE)
                               AS structural_development_available,
                           release.detector_version
                               AS structural_development_detector_version,
                           release.live_after
                               AS structural_development_live_after
                    FROM notification_preferences AS preferences
                    LEFT JOIN structural_development_alert_release AS release
                      ON release.singleton = TRUE
                    WHERE preferences.singleton = TRUE
                    """
                )
                row = cursor.fetchone()
                if row is None:
                    return {
                        "alert_scope": "ALL_SYMBOLS",
                        "activation_enabled": True,
                        "migration_enabled": True,
                        "pressure_enabled": False,
                        "near_miss_enabled": True,
                        "structural_transition_enabled": True,
                        "structural_development_enabled": False,
                        "mss_enabled": False,
                        "stdev_enabled": False, "stdev_route": "all", "stdev_timeframe": "W", "stdev_depth": 2,
                        "structural_development_enabled_at": None,
                        "structural_development_available": False,
                        "structural_development_detector_version": None,
                        "structural_development_live_after": None,
                        "updated_at": None,
                    }
                return {
                    "alert_scope": str(row["alert_scope"]),
                    "activation_enabled": bool(row["activation_enabled"]),
                    "migration_enabled": bool(row["migration_enabled"]),
                    "pressure_enabled": False,
                    "mss_enabled": bool(row["mss_enabled"]),
                    **{key: row[key] for key in ("stdev_enabled", "stdev_route", "stdev_timeframe", "stdev_depth")},
                    "near_miss_enabled": bool(row["near_miss_enabled"]),
                    "structural_transition_enabled": bool(
                        row["structural_transition_enabled"]
                    ),
                    "structural_development_enabled": bool(
                        row["structural_development_enabled"]
                    ),
                    "structural_development_enabled_at": (
                        iso(row["structural_development_enabled_at"])
                        if row["structural_development_enabled_at"] is not None
                        else None
                    ),
                    "structural_development_available": bool(
                        row["structural_development_available"]
                    ),
                    "structural_development_detector_version": row[
                        "structural_development_detector_version"
                    ],
                    "structural_development_live_after": (
                        iso(row["structural_development_live_after"])
                        if row["structural_development_live_after"] is not None
                        else None
                    ),
                    "updated_at": iso(row["updated_at"]),
                }
        finally:
            connection.close()

    def update_notification_preferences(
        self,
        preferences: NotificationPreferencesPayload,
    ) -> dict[str, Any]:
        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT available
                    FROM structural_development_alert_release
                    WHERE singleton = TRUE
                    FOR SHARE
                    """
                )
                release = cursor.fetchone()
                if preferences.structural_development_enabled and not (
                    release and release["available"]
                ):
                    raise ValueError(
                        "Structural Development alerts are pending detector validation."
                    )
                cursor.execute(
                    """
                    INSERT INTO notification_preferences (
                        singleton, alert_scope, activation_enabled,
                        migration_enabled, pressure_enabled, near_miss_enabled,
                        structural_transition_enabled,
                        structural_development_enabled,
                        structural_development_enabled_at, mss_enabled, mss_enabled_at,
                        stdev_enabled, stdev_enabled_at, stdev_route, stdev_timeframe, stdev_depth
                    ) VALUES (
                        TRUE, %(alert_scope)s, %(activation_enabled)s, %(migration_enabled)s,
                        FALSE, %(near_miss_enabled)s, %(structural_transition_enabled)s,
                        %(structural_development_enabled)s,
                        CASE WHEN %(structural_development_enabled)s THEN clock_timestamp() END,
                        COALESCE(%(mss)s, FALSE),
                        CASE WHEN %(mss)s THEN clock_timestamp() END,
                        COALESCE(%(stdev_enabled)s, FALSE),
                        CASE WHEN %(stdev_enabled)s THEN clock_timestamp() END,
                        COALESCE(%(stdev_route)s, 'all'), COALESCE(%(stdev_timeframe)s, 'W'),
                        COALESCE(%(stdev_depth)s, 2)
                    )
                    ON CONFLICT (singleton) DO UPDATE SET
                        alert_scope = EXCLUDED.alert_scope,
                        activation_enabled = EXCLUDED.activation_enabled,
                        migration_enabled = EXCLUDED.migration_enabled,
                        pressure_enabled = EXCLUDED.pressure_enabled,
                        near_miss_enabled = EXCLUDED.near_miss_enabled,
                        structural_transition_enabled = EXCLUDED.structural_transition_enabled,
                        structural_development_enabled = EXCLUDED.structural_development_enabled,
                        structural_development_enabled_at = CASE
                            WHEN EXCLUDED.structural_development_enabled = FALSE THEN NULL
                            WHEN notification_preferences.structural_development_enabled = FALSE
                                THEN clock_timestamp()
                            ELSE notification_preferences.structural_development_enabled_at
                        END,
                        mss_enabled = COALESCE(%(mss)s, notification_preferences.mss_enabled),
                        mss_enabled_at = CASE
                            WHEN %(mss)s IS NULL THEN notification_preferences.mss_enabled_at
                            WHEN NOT %(mss)s THEN NULL
                            ELSE COALESCE(notification_preferences.mss_enabled_at, EXCLUDED.mss_enabled_at)
                        END,
                        stdev_enabled = COALESCE(%(stdev_enabled)s, notification_preferences.stdev_enabled),
                        stdev_enabled_at = CASE
                            WHEN %(stdev_enabled)s IS NULL THEN notification_preferences.stdev_enabled_at
                            WHEN NOT %(stdev_enabled)s THEN NULL
                            ELSE COALESCE(notification_preferences.stdev_enabled_at, EXCLUDED.stdev_enabled_at)
                        END,
                        stdev_route = COALESCE(%(stdev_route)s, notification_preferences.stdev_route),
                        stdev_timeframe = COALESCE(%(stdev_timeframe)s, notification_preferences.stdev_timeframe),
                        stdev_depth = COALESCE(%(stdev_depth)s, notification_preferences.stdev_depth),
                        stdev_policy_at = CASE WHEN
                            notification_preferences.alert_scope <> EXCLUDED.alert_scope OR
                            %(stdev_route)s <> notification_preferences.stdev_route OR
                            %(stdev_timeframe)s <> notification_preferences.stdev_timeframe OR
                            %(stdev_depth)s <> notification_preferences.stdev_depth
                            THEN clock_timestamp() ELSE notification_preferences.stdev_policy_at END,
                        updated_at = clock_timestamp()
                    """,
                    {**preferences.model_dump(), "mss": preferences.mss_enabled},
                )
        return self.notification_preferences()

    def reconcile_pressure_state(
        self,
        report: Mapping[str, Any],
        evaluation_trigger_event_id: str,
    ) -> int | None:
        """Retired compatibility entry point; historical pressure is read-only."""
        return None

        # The archived implementation below is intentionally unreachable during
        # Phase 2 so an overlooked legacy caller cannot create state or outbox
        # rows. It remains in place until the dead-code removal phase.
        symbol = str(report["symbol"])
        active = report["active_mrz"]
        pressure = report["migration_pressure"]
        position = report["observation_position"]
        boundary = report["boundary_pressure"]
        displacement = report["mrz_displacement"]
        successor = report["successor_watch"]
        activation_event_id = str(active["activation_event_id"])
        current_state = str(pressure["direction"])
        if current_state not in {"NEUTRAL", *PRESSURE_DIRECTIONS}:
            raise ValueError(f"Unsupported post-activation direction: {current_state}")

        with transaction(self.database_url) as connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"POST_ACTIVATION_PRESSURE:{symbol}",),
                )
                cursor.execute(
                    """
                    SELECT activation_event_id
                    FROM active_mrz
                    WHERE symbol = %s
                    """,
                    (symbol,),
                )
                current_authority = cursor.fetchone()
                if (
                    current_authority is None
                    or str(current_authority["activation_event_id"])
                    != activation_event_id
                ):
                    return None

                cursor.execute(
                    """
                    SELECT id, event_id, received_at
                    FROM observations
                    WHERE symbol = %s
                    ORDER BY received_at DESC, id DESC
                    LIMIT 1
                    """,
                    (symbol,),
                )
                latest_observation = cursor.fetchone()
                if (
                    latest_observation is None
                    or str(latest_observation["event_id"])
                    != evaluation_trigger_event_id
                ):
                    # A newer canonical packet committed after the report snapshot.
                    # Its own background task or startup recovery will evaluate it.
                    return None

                cursor.execute(
                    """
                    SELECT *
                    FROM post_activation_pressure_states
                    WHERE symbol = %s AND activation_event_id = %s
                    FOR UPDATE
                    """,
                    (symbol, activation_event_id),
                )
                previous = cursor.fetchone()
                evaluation_order = (
                    latest_observation["received_at"],
                    int(latest_observation["id"]),
                )
                if previous is not None:
                    previous_order = (
                        previous["last_evaluated_received_at"],
                        int(previous["last_evaluated_observation_id"]),
                    )
                    if previous_order >= evaluation_order:
                        return None

                cursor.execute(
                    """
                    SELECT enabled_at
                    FROM web_push_notification_cutovers
                    WHERE event_type = %s
                    """,
                    (PRESSURE_EVENT_TYPE,),
                )
                cutover_row = cursor.fetchone()
                cursor.execute(
                    """
                    SELECT COALESCE(
                        (
                            SELECT promoted_at
                            FROM operator_mrz_promotions
                            WHERE symbol = %s AND trigger_event_id = %s
                        ),
                        (
                            SELECT received_at
                            FROM observations
                            WHERE event_id = %s
                        )
                    ) AS lifecycle_started_at
                    """,
                    (symbol, activation_event_id, activation_event_id),
                )
                lifecycle_row = cursor.fetchone()
                lifecycle_started_at = lifecycle_row["lifecycle_started_at"]
                lifecycle_is_live = bool(
                    cutover_row is not None
                    and lifecycle_started_at is not None
                    and lifecycle_started_at >= cutover_row["enabled_at"]
                )

                previous_state = (
                    str(previous["current_state"])
                    if previous is not None
                    else "NEUTRAL"
                    if lifecycle_is_live
                    else current_state
                )
                state_changed = previous_state != current_state
                transition_count = (
                    int(previous["transition_count"]) if previous is not None else 0
                ) + int(state_changed)
                cursor.execute("SELECT clock_timestamp() AS evaluated_at")
                evaluated_at = cursor.fetchone()["evaluated_at"]
                metrics = (
                    int(position["total_observation_count"]),
                    int(position["above_active_mrz_observation_count"]),
                    int(position["inside_active_mrz_observation_count"]),
                    int(position["below_active_mrz_observation_count"]),
                    int(boundary["above_upper_envelope_observation_count"]),
                    int(boundary["below_lower_envelope_observation_count"]),
                )
                displacement_value = displacement[
                    "median_signed_displacement_percentage_of_activation_ipda"
                ]
                cursor.execute(
                    """
                    INSERT INTO post_activation_pressure_states (
                        symbol, activation_event_id, current_state,
                        state_status, state_label,
                        post_activation_observation_count,
                        above_mrz_count, inside_mrz_count, below_mrz_count,
                        above_envelope_count, below_envelope_count,
                        displacement, successor_status, successor_label,
                        transition_count, last_evaluated_trigger_event_id,
                        last_evaluated_observation_id,
                        last_evaluated_received_at, last_evaluated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (symbol, activation_event_id) DO UPDATE SET
                        current_state = EXCLUDED.current_state,
                        state_status = EXCLUDED.state_status,
                        state_label = EXCLUDED.state_label,
                        post_activation_observation_count =
                            EXCLUDED.post_activation_observation_count,
                        above_mrz_count = EXCLUDED.above_mrz_count,
                        inside_mrz_count = EXCLUDED.inside_mrz_count,
                        below_mrz_count = EXCLUDED.below_mrz_count,
                        above_envelope_count = EXCLUDED.above_envelope_count,
                        below_envelope_count = EXCLUDED.below_envelope_count,
                        displacement = EXCLUDED.displacement,
                        successor_status = EXCLUDED.successor_status,
                        successor_label = EXCLUDED.successor_label,
                        transition_count = EXCLUDED.transition_count,
                        last_evaluated_trigger_event_id =
                            EXCLUDED.last_evaluated_trigger_event_id,
                        last_evaluated_observation_id =
                            EXCLUDED.last_evaluated_observation_id,
                        last_evaluated_received_at =
                            EXCLUDED.last_evaluated_received_at,
                        last_evaluated_at = EXCLUDED.last_evaluated_at,
                        updated_at = clock_timestamp()
                    """,
                    (
                        symbol,
                        activation_event_id,
                        current_state,
                        str(pressure["status"]),
                        str(pressure["label"]),
                        *metrics,
                        displacement_value,
                        str(successor["status"]),
                        str(successor["label"]),
                        transition_count,
                        evaluation_trigger_event_id,
                        int(latest_observation["id"]),
                        latest_observation["received_at"],
                        evaluated_at,
                    ),
                )

                if not should_notify_pressure_transition(
                    previous_state,
                    current_state,
                ):
                    return None

                source_event_key = (
                    f"{PRESSURE_EVENT_TYPE}:{symbol}:{activation_event_id}:"
                    f"{evaluation_trigger_event_id}:{current_state}"
                )
                cursor.execute(
                    """
                    INSERT INTO web_push_notifications (
                        source_event_key, source_trigger_event_id, event_type,
                        symbol, route_owner, structural_location,
                        core_mrz_lower, core_mrz_upper, activated_at, occurred_at,
                        lifecycle_activation_event_id,
                        previous_pressure_state, current_pressure_state,
                        pressure_state_label,
                        post_activation_observation_count,
                        above_mrz_count, inside_mrz_count, below_mrz_count,
                        above_envelope_count, below_envelope_count,
                        displacement, successor_status, successor_label,
                        deliverable
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, TRUE
                    )
                    ON CONFLICT (source_event_key) DO NOTHING
                    RETURNING id
                    """,
                    (
                        source_event_key,
                        evaluation_trigger_event_id,
                        PRESSURE_EVENT_TYPE,
                        symbol,
                        str(report["route_owner"]),
                        str(report["structural_authority"]["structural_location"]),
                        active["lower"],
                        active["upper"],
                        active["activated_at"],
                        evaluated_at,
                        activation_event_id,
                        previous_state,
                        current_state,
                        str(pressure["label"]),
                        *metrics,
                        displacement_value,
                        str(successor["status"]),
                        str(successor["label"]),
                    ),
                )
                inserted = cursor.fetchone()
                return int(inserted["id"]) if inserted is not None else None

    def reconcile_notifiable_events(self, trigger_event_id: str | None = None) -> list[int]:
        authority_query = """
            INSERT INTO web_push_notifications (
                source_event_key,
                source_trigger_event_id,
                source_event_sequence,
                event_type,
                symbol,
                route_owner,
                previous_route_owner,
                structural_location,
                previous_core_mrz_lower,
                previous_core_mrz_upper,
                core_mrz_lower,
                core_mrz_upper,
                activated_at,
                occurred_at,
                deliverable
            )
            SELECT
                e.event_key,
                e.trigger_event_id,
                e.sequence,
                e.event_type,
                e.symbol,
                e.route_owner,
                e.previous_route_owner,
                e.structural_location,
                e.old_core_mrz_lower,
                e.old_core_mrz_upper,
                e.new_core_mrz_lower,
                e.new_core_mrz_upper,
                e.occurred_at,
                e.occurred_at,
                TRUE
            FROM mrz_events e
            INNER JOIN observations o
                ON o.event_id = e.trigger_event_id
            LEFT JOIN web_push_notification_cutovers c
                ON c.event_type = e.event_type
            WHERE e.event_type IN ('MRZ_ACTIVATED', 'MRZ_MIGRATED')
              AND NOT EXISTS (
                  SELECT 1 FROM cat_historical_recovery_audit recovery
                  WHERE e.symbol = 'CAT' AND e.event_key = ANY(recovery.excluded_mrz_event_keys)
              )
              AND NOT EXISTS (
                  SELECT 1
                  -- Check both a newly assigned native alias and a corrected
                  -- version. Captures already exist before the publisher seals them.
                  FROM cel_source_alias alias
                  JOIN cel_revision revision USING (epoch_id, instrument_id)
                  JOIN cel_capture capture USING (epoch_id, capture_id)
                  WHERE alias.native_key = e.event_key
                    AND (capture.origin = 'reconcile'
                         OR (capture.origin = 'late'
                             AND left(capture.operation_key, 12) <> 'observation:'))
                    AND (
                        revision.revision_no = alias.revision_no
                        OR EXISTS (
                            SELECT 1 FROM cel_version version
                            WHERE version.evidence_id = alias.evidence_id
                              AND version.epoch_id = revision.epoch_id
                              AND version.revision_no = revision.revision_no
                        )
                    )
              )
              AND (
                  e.event_type = 'MRZ_ACTIVATED'
                  OR o.received_at >= c.enabled_at
              )
        """
        parameters: tuple[Any, ...] = ()
        if trigger_event_id is not None:
            authority_query += " AND e.trigger_event_id = %s"
            parameters = (trigger_event_id,)


        near_miss_query = """
            INSERT INTO web_push_notifications (
                source_event_key,
                source_trigger_event_id,
                event_type,
                symbol,
                route_owner,
                structural_location,
                core_mrz_lower,
                core_mrz_upper,
                activated_at,
                occurred_at,
                candidate_identity,
                evaluator_identity,
                minimum_required_allowance_pct,
                production_threshold_pct,
                shortfall_percentage_points,
                supporting_observation_count,
                candidate_timestamp,
                deliverable
            )
            SELECT
                episode_key,
                source_trigger_event_id,
                'MRZ_NEAR_MISS',
                symbol,
                route_owner,
                structural_location,
                candidate_lower,
                candidate_upper,
                candidate_timestamp,
                started_at,
                candidate_identity,
                evaluator_identity,
                minimum_required_allowance_pct,
                production_threshold_pct,
                shortfall_percentage_points,
                supporting_observation_count,
                candidate_timestamp,
                TRUE
            FROM current_production_near_miss_episodes AS episode
            WHERE deliverable = TRUE
        """
        if trigger_event_id is not None:
            near_miss_query += " AND source_trigger_event_id = %s"

        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                from app.dhr_capture import enabled, not_recovered_source

                active_dhr = enabled(cursor)
                notification_ids = []
                for query, column in ((authority_query, "e.trigger_event_id"),
                                      (near_miss_query, "episode.source_trigger_event_id")):
                    if active_dhr:
                        query += not_recovered_source(column)
                    cursor.execute(query + " ON CONFLICT (source_event_key) DO NOTHING RETURNING id", parameters)
                    notification_ids.extend(int(row[0]) for row in cursor.fetchall())
                notification_ids.extend(self._reconcile_structural_developments(
                    cursor, trigger_event_id=trigger_event_id, active_dhr=active_dhr,
                ))
                return notification_ids

    def reconcile_sealed_structural_developments(self) -> list[int]:
        from app.dhr_capture import enabled

        with transaction(self.database_url) as connection, connection.cursor() as cursor:
            return self._reconcile_structural_developments(
                cursor, active_dhr=enabled(cursor), sealed_only=True,
            )

    def _equal_development_links(self, cursor, trigger_event_id: str | None) -> dict:
        """Pin newly eligible equal turns to their original forward CEL seal."""
        from app.cel import CanonicalEvidenceLedger, Checkpoint
        from app.cel_capture import CelIntegrityError
        from app.cel_replay import CanonicalReplay

        ledger = CanonicalEvidenceLedger(self.database_url)
        with cursor.connection.cursor(cursor_factory=RealDictCursor) as evidence:
            evidence.execute("""
                SELECT DISTINCT ON (d.id) d.id, d.symbol, d.development_type,
                    d.pivot_event_key, d.supporting_event_keys, d.event_time,
                    pivot.new_core_mrz_midpoint, pivot.new_core_mrz_lower, pivot.new_core_mrz_upper,
                    publication.epoch_id, publication.publication_no, revision.instrument_id
                FROM structural_developments d
                JOIN structural_development_alert_release release ON release.singleton
                JOIN notification_preferences prefs ON prefs.singleton
                JOIN observations source ON source.event_id = d.source_trigger_event_id
                JOIN mrz_events pivot ON pivot.event_key = d.pivot_event_key
                JOIN cel_capture capture ON capture.operation_key = 'observation:' || d.source_trigger_event_id
                    AND capture.origin = 'forward'
                JOIN cel_publication publication USING (epoch_id, capture_id)
                JOIN cel_revision revision USING (epoch_id, capture_id)
                JOIN cel_instrument instrument ON instrument.instrument_id = revision.instrument_id
                    AND instrument.symbol = d.symbol
                WHERE d.live_eligible AND d.development_type IN ('EH', 'EL') AND d.maturity = 'confirmed'
                    AND release.available AND release.detector_version = d.detector_version
                    AND (to_jsonb(release)->>'equal_levels_live_after') IS NOT NULL
                    AND prefs.structural_development_enabled AND prefs.structural_development_enabled_at IS NOT NULL
                    AND (prefs.alert_scope = 'ALL_SYMBOLS' OR EXISTS (
                        SELECT 1 FROM saved_symbol_groups g WHERE d.symbol = ANY(g.member_symbols)
                    ))
                    AND LEAST(d.first_known_time, source.observed_at, source.received_at)
                        >= GREATEST(release.live_after, (to_jsonb(release)->>'equal_levels_live_after')::timestamptz,
                                    prefs.structural_development_enabled_at)
                    AND (%s::text IS NULL OR d.source_trigger_event_id = %s)
                    AND NOT EXISTS (SELECT 1 FROM web_push_notifications n
                                    WHERE n.source_event_key = d.development_key)
                ORDER BY d.id, publication.recorded_at, publication.publication_no
                """, (trigger_event_id, trigger_event_id))
            candidates = evidence.fetchall()
            links = {}
            for candidate in candidates:
                checkpoint = Checkpoint(candidate["epoch_id"], candidate["publication_no"])
                try:
                    aliases = ledger.native_mrz_references(checkpoint, candidate["instrument_id"], cursor=evidence)
                    anchor = aliases.get(candidate["pivot_event_key"])
                    confirmation = aliases.get(candidate["supporting_event_keys"][-1])
                    if not anchor or not confirmation:
                        continue
                    view = CanonicalReplay(ledger, candidate["symbol"], checkpoint, _publication_cursor=evidence)
                    matches = [
                        p for p in view.intelligence()["pivots"]
                        if p["type"] == candidate["development_type"] and p["maturity"] == "confirmed"
                        and p["pivot_event_key"] == anchor and p["confirmation_event_key"] == confirmation
                        and Decimal(p["midpoint"]) == candidate["new_core_mrz_midpoint"]
                        and Decimal(p["lower"]) == candidate["new_core_mrz_lower"]
                        and Decimal(p["upper"]) == candidate["new_core_mrz_upper"]
                        and datetime.fromisoformat(p["event_time"]) == candidate["event_time"]
                    ]
                except (CelIntegrityError, ValueError, KeyError):
                    LOGGER.warning("Unable to verify a confirmed equal structural development at its original seal")
                    continue
                if len(matches) != 1:
                    continue
                identity = matches[0]["development_id"]
                links[str(candidate["id"])] = {
                    "path": "/mrz/symbols?" + urlencode({
                        "symbol": candidate["symbol"], "tab": "map", "development": identity,
                        "event": identity, "event_kind": f"STRUCTURAL_{candidate['development_type']}_CONFIRMED",
                        "checkpoint": checkpoint.token, "instrument_id": candidate["instrument_id"],
                    }),
                    "lower": str(candidate["new_core_mrz_lower"]),
                    "upper": str(candidate["new_core_mrz_upper"]),
                    "midpoint": str(candidate["new_core_mrz_midpoint"]),
                }
            return links

    def _reconcile_structural_developments(
        self, cursor, *, active_dhr: bool, sealed_only: bool = False, trigger_event_id: str | None = None,
    ) -> list[int]:
        from app.dhr_capture import not_recovered_source

        links = self._equal_development_links(cursor, trigger_event_id)
        query = """
            WITH equal_links AS (SELECT %s::jsonb AS links)
            INSERT INTO web_push_notifications (
                source_event_key, source_trigger_event_id, event_type,
                symbol, route_owner, structural_location,
                core_mrz_lower, core_mrz_upper, activated_at, occurred_at,
                canonical_evidence_ref, structural_development_id,
                structural_development_type, structural_development_maturity,
                migration_structure, route_hypothesis, deliverable
            )
            SELECT
                development.development_key,
                development.source_trigger_event_id,
                'STRUCTURAL_DEVELOPMENT', development.symbol,
                pivot.route_owner, pivot.structural_location,
                pivot.new_core_mrz_lower, pivot.new_core_mrz_upper,
                development.event_time, development.first_known_time,
                COALESCE(equal_links.links->development.id::text->>'path',
                    '/mrz/symbols?symbol=' || development.symbol
                    || '&focus=migration-path&development=' || development.id),
                development.id, development.development_type,
                development.maturity, development.migration_structure,
                development.route_hypothesis,
                TRUE
            FROM structural_developments AS development
            INNER JOIN mrz_events AS pivot
              ON pivot.event_key = development.pivot_event_key
            CROSS JOIN equal_links
            WHERE development.live_eligible = TRUE
              AND (
                  development.development_type NOT IN ('EH', 'EL')
                  OR (
                      equal_links.links ? development.id::text
                      AND pivot.new_core_mrz_lower = (equal_links.links->development.id::text->>'lower')::numeric
                      AND pivot.new_core_mrz_upper = (equal_links.links->development.id::text->>'upper')::numeric
                      AND pivot.new_core_mrz_midpoint = (equal_links.links->development.id::text->>'midpoint')::numeric
                  )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM web_push_notifications existing
                  WHERE existing.source_event_key = development.development_key
              )
              AND (
                  (development.detector_version = 'SI-1.0.0' AND NOT %s)
                  OR (development.detector_version = 'SI-1.1.0'
                      AND EXISTS (
                          SELECT 1
                          FROM structural_development_alert_release release
                          JOIN cel_capture capture
                            ON capture.operation_key = 'observation:' || development.source_trigger_event_id
                           AND capture.origin = 'forward'
                          JOIN cel_publication publication USING (epoch_id, capture_id)
                          JOIN cel_revision revision USING (epoch_id, capture_id)
                          JOIN cel_instrument instrument USING (instrument_id)
                          WHERE release.singleton AND release.available
                            AND release.detector_version = development.detector_version
                            AND development.maturity = 'confirmed'
                            AND development.first_known_time >= release.live_after
                            AND instrument.symbol = development.symbol
                      ))
              )
        """
        if trigger_event_id is not None:
            query += " AND development.source_trigger_event_id = %s"

        if active_dhr:
            query += not_recovered_source("development.source_trigger_event_id")
        parameters = (Json(links), sealed_only) if trigger_event_id is None else (Json(links), sealed_only, trigger_event_id)
        cursor.execute(query + " ON CONFLICT (source_event_key) DO NOTHING RETURNING id", parameters)
        return [int(row[0]) for row in cursor.fetchall()]

    def queue_live_stdev(self, cursor, observation, receipt, receipts, ingress_at) -> None:
        """Freeze live eligibility with the receipt, before the normal outbox sweep."""
        cursor.execute(
            """SELECT p.stdev_route, p.stdev_timeframe, p.stdev_depth, i.instrument_id
               FROM notification_preferences p
               JOIN web_push_notification_cutovers cut ON cut.event_type = 'STDEV'
               LEFT JOIN cel_instrument i ON i.symbol = %(symbol)s
               WHERE p.singleton AND p.stdev_enabled
                 AND %(observed_at)s >= GREATEST(cut.enabled_at, p.stdev_enabled_at, p.stdev_policy_at)
                 AND %(observed_at)s <= %(ingress_at)s
                 AND %(ingress_at)s <= %(received_at)s AND %(received_at)s <= %(first_known_at)s
                 AND p.stdev_route IN ('all', %(route)s)
                 AND (p.alert_scope = 'ALL_SYMBOLS' OR EXISTS (
                     SELECT 1 FROM saved_symbol_groups g WHERE %(symbol)s = ANY(g.member_symbols)
                 ))
                 AND NOT EXISTS (
                     SELECT 1 FROM observations older_receipt
                     WHERE older_receipt.symbol = %(symbol)s AND older_receipt.id < %(id)s
                       AND older_receipt.observed_at > %(observed_at)s
                 )
               FOR SHARE OF p""",
            {**observation, "ingress_at": ingress_at, "first_known_at": receipt["first_known_at"]},
        )
        prefs = cursor.fetchone()
        if not prefs:
            return

        route = observation["route"]
        tags = resolve_timeframes(receipts, route, observation["observation_price"])
        timeframe, depth = prefs["stdev_timeframe"], prefs["stdev_depth"]
        depths = {tf for tf, tag in tags.items() if tag["depth"] >= depth}
        matches = depths if timeframe in {"any", "both"} else depths & {timeframe}
        if not matches or (timeframe == "both" and len(matches) != 2):
            return
        event_id = observation["event_id"]
        context = {
            "known_at": iso(max(row["first_known_at"] for row in receipts)),
            "instrument_id": str(prefs["instrument_id"]) if prefs["instrument_id"] else None,
            "price": display_decimal(observation["observation_price"]),
            "timeframes": {tf: {"z": tag.get("supplied_z"), "status": tag["status"], "matches": tf in matches}
                           for tf, tag in tags.items()},
        }
        cursor.execute(
            """INSERT INTO web_push_notifications
                  (source_event_key, source_trigger_event_id, event_type, symbol, route_owner,
                   activated_at, occurred_at, stdev_receipt_id, stdev_context)
               VALUES (%s,%s,'STDEV',%s,%s,%s,%s,%s,%s)
               ON CONFLICT (source_event_key) DO NOTHING""",
            (f"stdev:{event_id}", event_id, observation["symbol"], route,
             observation["observed_at"], observation["observed_at"], receipt["id"], Json(context)),
        )

    def reconcile_mss_notifications(self) -> list[int]:
        """Retain the legacy queue path on schemas preceding unified alert eligibility."""
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                from app.dhr_capture import enabled, not_recovered_source
                from app.unified_mss_notifications import enabled as unified_enabled

                if unified_enabled(cursor):
                    return []

                source = not_recovered_source("observation.event_id") if enabled(cursor) else ""
                cursor.execute(
                    f"""
                    INSERT INTO web_push_notifications (
                        source_event_key, source_trigger_event_id, event_type, symbol,
                        structural_location, activated_at, occurred_at, created_at,
                        mss_id, mss_instrument_id, mss_epoch_id, mss_publication_no,
                        mss_opportunity, mss_broken_pivot_price
                    )
                    SELECT 'mss:' || shift.pivot_id, observation.event_id, 'MSS', instrument.symbol,
                           shift.ipda_location, shift.occurred_at, shift.occurred_at, seal.recorded_at,
                           shift.pivot_id, opportunity.instrument_id, shift.epoch_id, shift.publication_no,
                           shift.direction, pivot.midpoint
                    FROM notification_preferences AS prefs
                    JOIN web_push_notification_cutovers AS release ON release.event_type = 'MSS'
                    JOIN cel_mss AS shift
                      ON shift.occurred_at >= GREATEST(release.enabled_at, prefs.mss_enabled_at)
                    JOIN cel_publication AS seal USING (epoch_id, publication_no)
                    JOIN cel_capture AS capture USING (epoch_id, capture_id)
                    JOIN cel_pivot_consumption AS consumed ON consumed.pivot_id = shift.pivot_id
                    JOIN cel_pivot_version AS pivot ON pivot.version_id = consumed.pivot_version_id
                    JOIN cel_opportunity_state AS opportunity
                      ON opportunity.epoch_id = shift.epoch_id
                         AND opportunity.publication_no = shift.publication_no
                         AND opportunity.reference_id = shift.pivot_id
                         AND opportunity.action IN ('formed', 'refreshed')
                         AND opportunity.migration_version_id = consumed.trigger_migration_version_id
                    JOIN cel_instrument AS instrument ON instrument.instrument_id = opportunity.instrument_id
                    JOIN cel_support AS support
                      ON support.version_id = consumed.trigger_migration_version_id AND support.role = 'trigger'
                    JOIN cel_version AS source ON source.version_id = support.support_version_id
                    JOIN observations AS observation ON observation.event_id = source.observation_event_id
                    WHERE prefs.singleton AND prefs.mss_enabled
                      AND capture.origin = 'forward'
                      AND capture.operation_key = 'observation:' || observation.event_id
                      AND observation.received_at >= GREATEST(release.enabled_at, prefs.mss_enabled_at)
                      AND shift.occurred_at <= seal.recorded_at
                      AND observation.received_at <= seal.recorded_at
                      AND NOT EXISTS (
                          SELECT 1 FROM web_push_notifications AS queued
                          WHERE queued.source_event_key = 'mss:' || shift.pivot_id
                      )
                    {source}
                    ON CONFLICT (source_event_key) DO NOTHING
                    RETURNING id
                    """
                )
                return [int(row[0]) for row in cursor.fetchall()]

    def latest_notification_id(self) -> int:
        connection = connect(self.database_url)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(id), 0)
                    FROM web_push_notifications
                    WHERE deliverable = TRUE
                      AND event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                    """
                )
                return int(cursor.fetchone()[0])
        finally:
            connection.close()

    def site_events_after(self, after_id: int, limit: int = 10) -> list[dict[str, Any]]:
        connection = connect(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT n.*
                    FROM web_push_notifications n
                    CROSS JOIN notification_preferences p
                    WHERE n.deliverable = TRUE
                      AND n.event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                      AND n.id > %s
                      AND (
                          (n.event_type = 'MRZ_ACTIVATED' AND p.activation_enabled)
                          OR (n.event_type = 'MRZ_MIGRATED' AND p.migration_enabled)
                          OR (n.event_type = 'MRZ_NEAR_MISS' AND p.near_miss_enabled)
                          OR (n.event_type = 'STRUCTURAL_DEVELOPMENT'
                              AND p.structural_development_enabled)
                          OR (n.event_type IN ('MSS','MSS_INVALIDATED') AND p.mss_enabled)
                          OR (n.event_type = 'STDEV' AND p.stdev_enabled)
                      )
                      AND (
                          n.event_type <> 'STRUCTURAL_DEVELOPMENT'
                          OR (
                              p.structural_development_enabled_at IS NOT NULL
                              AND n.created_at >= p.structural_development_enabled_at
                          )
                      )
                      AND (
                          n.event_type NOT IN ('MSS','MSS_INVALIDATED')
                          OR (p.mss_enabled AND n.created_at >= p.mss_enabled_at)
                      )
                      AND (
                          n.event_type <> 'STDEV'
                          OR (p.stdev_enabled AND n.created_at >= p.stdev_enabled_at)
                      )
                      AND (
                          p.alert_scope = 'ALL_SYMBOLS'
                          OR EXISTS (
                              SELECT 1
                              FROM saved_symbol_groups g
                              WHERE n.symbol = ANY(g.member_symbols)
                          )
                      )
                    ORDER BY n.id ASC
                    LIMIT %s
                    """,
                    (after_id, limit),
                )
                return [
                    {"id": int(row["id"]), **notification_payload(row)}
                    for row in cursor.fetchall()
                ]
        finally:
            connection.close()

    def event_history(self, limit: int = 200) -> list[dict[str, Any]]:
        """Return operational events, excluding retired Pressure history."""
        connection = connect(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM web_push_notifications
                    WHERE deliverable = TRUE
                      AND event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'STRUCTURAL_TRANSITION'
                      )
                    ORDER BY occurred_at DESC, id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                return [
                    notification_inbox_item(row)
                    for row in cursor.fetchall()
                ]
        finally:
            connection.close()

    def pressure_history(self, limit: int = 200) -> list[dict[str, Any]]:
        """Return retained, read-only Pressure records for explicit audit access."""
        connection = connect(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT *
                    FROM web_push_notifications
                    WHERE event_type = 'POST_ACTIVATION_PRESSURE_CHANGED'
                    ORDER BY occurred_at DESC, id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                alert_items = [
                    notification_inbox_item(row)
                    for row in cursor.fetchall()
                ]
                cursor.execute(
                    """
                    SELECT *
                    FROM current_pressure_events
                    ORDER BY occurred_at DESC, id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                pressure_items = [
                    current_pressure_history_item(row)
                    for row in cursor.fetchall()
                ]
                return sorted(
                    (*alert_items, *pressure_items),
                    key=lambda item: (
                        str(item["occurred_at"]),
                        str(item.get("history_id", f"alert:{item['id']}")),
                    ),
                    reverse=True,
                )[:limit]
        finally:
            connection.close()

    def latest_directional_pressure_events(
        self,
        symbols: Sequence[str],
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return one latest canonical directional event per requested symbol."""
        if not symbols:
            return []
        connection = connect(self.database_url)
        try:
            connection.set_session(readonly=True)
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                since_clause = "AND occurred_at >= %s" if since is not None else ""
                parameters: tuple[Any, ...] = (
                    (list(symbols), since)
                    if since is not None
                    else (list(symbols),)
                )
                cursor.execute(
                    f"""
                    SELECT DISTINCT ON (symbol) *
                    FROM web_push_notifications
                    WHERE deliverable = TRUE
                      AND event_type = 'POST_ACTIVATION_PRESSURE_CHANGED'
                      AND current_pressure_state IN ('UP', 'DOWN')
                      AND symbol = ANY(%s)
                      {since_clause}
                    ORDER BY symbol ASC, occurred_at DESC, id DESC
                    """,
                    parameters,
                )
                return [notification_inbox_item(row) for row in cursor.fetchall()]
        finally:
            connection.close()

    def inbox(self, limit: int = 50) -> dict[str, Any]:
        connection = connect(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """
                    SELECT n.*
                    FROM web_push_notifications n
                    CROSS JOIN notification_preferences p
                    WHERE n.deliverable = TRUE
                      AND n.dismissed_at IS NULL
                      AND n.event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                      AND (
                          n.event_type <> 'STRUCTURAL_DEVELOPMENT'
                          OR (
                              p.structural_development_enabled
                              AND p.structural_development_enabled_at IS NOT NULL
                              AND n.created_at >= p.structural_development_enabled_at
                          )
                      )
                      AND (
                          n.event_type NOT IN ('MSS','MSS_INVALIDATED')
                          OR (p.mss_enabled AND n.created_at >= p.mss_enabled_at)
                      )
                      AND (
                          n.event_type <> 'STDEV'
                          OR (p.stdev_enabled AND n.created_at >= p.stdev_enabled_at)
                      )
                      AND (
                          p.alert_scope = 'ALL_SYMBOLS'
                          OR EXISTS (
                              SELECT 1
                              FROM saved_symbol_groups g
                              WHERE n.symbol = ANY(g.member_symbols)
                          )
                      )
                    ORDER BY n.occurred_at DESC, n.id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
                items = [notification_inbox_item(row) for row in cursor.fetchall()]
                cursor.execute(
                    """
                    SELECT
                        COUNT(*) FILTER (WHERE n.read_at IS NULL) AS unread_count,
                        COUNT(*) FILTER (WHERE n.read_at IS NOT NULL) AS read_count
                    FROM web_push_notifications n
                    CROSS JOIN notification_preferences p
                    WHERE n.deliverable = TRUE
                      AND n.dismissed_at IS NULL
                      AND n.event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                      AND (
                          n.event_type <> 'STRUCTURAL_DEVELOPMENT'
                          OR (
                              p.structural_development_enabled
                              AND p.structural_development_enabled_at IS NOT NULL
                              AND n.created_at >= p.structural_development_enabled_at
                          )
                      )
                      AND (
                          n.event_type NOT IN ('MSS','MSS_INVALIDATED')
                          OR (p.mss_enabled AND n.created_at >= p.mss_enabled_at)
                      )
                      AND (
                          n.event_type <> 'STDEV'
                          OR (p.stdev_enabled AND n.created_at >= p.stdev_enabled_at)
                      )
                      AND (
                          p.alert_scope = 'ALL_SYMBOLS'
                          OR EXISTS (
                              SELECT 1
                              FROM saved_symbol_groups g
                              WHERE n.symbol = ANY(g.member_symbols)
                          )
                      )
                    """
                )
                counts = cursor.fetchone()
                return {
                    "items": items,
                    "unread_count": int(counts["unread_count"]),
                    "read_count": int(counts["read_count"]),
                    "limit": limit,
                }
        finally:
            connection.close()

    def mark_read(self, notification_id: int) -> bool:
        return self._mark_read("id = %s", notification_id)

    def mark_read_by_source_event_key(self, source_event_key: str) -> bool:
        return self._mark_read("source_event_key = %s", source_event_key)

    def _mark_read(self, identity_clause: str, identity: object) -> bool:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    UPDATE web_push_notifications
                    SET read_at = COALESCE(read_at, clock_timestamp())
                    WHERE {identity_clause}
                      AND deliverable = TRUE
                      AND event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                    RETURNING id
                    """,
                    (identity,),
                )
                return cursor.fetchone() is not None

    def dismiss(self, notification_id: int) -> bool:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE web_push_notifications
                    SET dismissed_at = COALESCE(dismissed_at, clock_timestamp())
                    WHERE id = %s
                      AND deliverable = TRUE
                      AND event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                    RETURNING id
                    """,
                    (notification_id,),
                )
                return cursor.fetchone() is not None

    def mark_all_read(self) -> int:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE web_push_notifications n
                    SET read_at = clock_timestamp()
                    FROM notification_preferences p
                    WHERE n.deliverable = TRUE
                      AND n.read_at IS NULL
                      AND n.dismissed_at IS NULL
                      AND n.event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                      AND (
                          n.event_type <> 'STRUCTURAL_DEVELOPMENT'
                          OR (
                              p.structural_development_enabled
                              AND p.structural_development_enabled_at IS NOT NULL
                              AND n.created_at >= p.structural_development_enabled_at
                          )
                      )
                      AND (
                          n.event_type NOT IN ('MSS','MSS_INVALIDATED')
                          OR (p.mss_enabled AND n.created_at >= p.mss_enabled_at)
                      )
                      AND (
                          n.event_type <> 'STDEV'
                          OR (p.stdev_enabled AND n.created_at >= p.stdev_enabled_at)
                      )
                      AND (
                          p.alert_scope = 'ALL_SYMBOLS'
                          OR EXISTS (
                              SELECT 1
                              FROM saved_symbol_groups g
                              WHERE n.symbol = ANY(g.member_symbols)
                          )
                      )
                    RETURNING n.id
                    """
                )
                return len(cursor.fetchall())

    def clear_inbox(self) -> int:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE web_push_notifications
                    SET dismissed_at = clock_timestamp()
                    WHERE deliverable = TRUE
                      AND dismissed_at IS NULL
                      AND event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                    RETURNING id
                    """
                )
                return len(cursor.fetchall())

    def pending_deliveries(
        self,
        notification_ids: Sequence[int] | None = None,
        *,
        event_type: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        parameters: list[Any] = []
        notification_filter = ""
        if notification_ids is not None:
            if not notification_ids:
                return []
            notification_filter = " AND n.id = ANY(%s)"
            parameters.append(list(notification_ids))
        if event_type is not None:
            notification_filter += " AND n.event_type = %s"
            parameters.append(event_type)
        if limit is not None:
            parameters.append(limit)

        connection = connect(self.database_url)
        try:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    f"""
                    SELECT
                        n.*,
                        s.id AS subscription_id,
                        s.endpoint,
                        s.p256dh,
                        s.auth
                    FROM web_push_notifications n
                    CROSS JOIN web_push_subscriptions s
                    CROSS JOIN notification_preferences p
                    LEFT JOIN LATERAL (
                        SELECT
                            COUNT(*) AS attempt_count,
                            COUNT(*) FILTER (
                                WHERE d.outcome = 'DELIVERED'
                            ) AS delivered_count,
                            COUNT(*) FILTER (
                                WHERE d.outcome = 'CLAIMED'
                            ) AS claimed_count,
                            (ARRAY_AGG(
                                d.retryable ORDER BY d.attempt_number DESC
                            ))[1] AS last_retryable
                        FROM web_push_delivery_attempts d
                        WHERE d.notification_id = n.id
                          AND d.subscription_id = s.id
                    ) attempts ON TRUE
                    WHERE n.deliverable = TRUE
                      AND n.event_type IN (
                          'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                          'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                      )
                      AND (
                          (n.event_type = 'MRZ_ACTIVATED' AND p.activation_enabled)
                          OR (n.event_type = 'MRZ_MIGRATED' AND p.migration_enabled)
                          OR (n.event_type = 'MRZ_NEAR_MISS' AND p.near_miss_enabled)
                          OR (n.event_type = 'STRUCTURAL_DEVELOPMENT'
                              AND p.structural_development_enabled)
                          OR (n.event_type IN ('MSS','MSS_INVALIDATED') AND p.mss_enabled)
                          OR (n.event_type = 'STDEV' AND p.stdev_enabled)
                      )
                      AND (
                          n.event_type <> 'STRUCTURAL_DEVELOPMENT'
                          OR (
                              p.structural_development_enabled_at IS NOT NULL
                              AND n.created_at >= p.structural_development_enabled_at
                          )
                      )
                      AND (
                          n.event_type NOT IN ('MSS','MSS_INVALIDATED')
                          OR (p.mss_enabled AND n.created_at >= p.mss_enabled_at)
                      )
                      AND (
                          n.event_type <> 'STDEV'
                          OR (p.stdev_enabled AND n.created_at >= p.stdev_enabled_at)
                      )
                      AND (
                          p.alert_scope = 'ALL_SYMBOLS'
                          OR EXISTS (
                              SELECT 1
                              FROM saved_symbol_groups g
                              WHERE n.symbol = ANY(g.member_symbols)
                          )
                      )
                      AND s.enabled = TRUE
                      AND s.enabled_at <= n.created_at
                      AND attempts.attempt_count < {MAX_DELIVERY_ATTEMPTS}
                      AND attempts.delivered_count = 0
                      AND attempts.claimed_count = 0
                      AND (
                          attempts.attempt_count = 0
                          OR attempts.last_retryable IS TRUE
                      )
                      {notification_filter}
                    ORDER BY n.id ASC, s.id ASC
                    {"LIMIT %s" if limit is not None else ""}
                    """,
                    parameters,
                )
                return [dict(row) for row in cursor.fetchall()]
        finally:
            connection.close()

    def claim_delivery(self, notification_id: int, subscription_id: int) -> int | None:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    WITH attempt_summary AS (
                        SELECT
                            COALESCE(MAX(attempt_number), 0) AS max_attempt,
                            COUNT(*) FILTER (
                                WHERE outcome = 'DELIVERED'
                            ) AS delivered_count,
                            COUNT(*) FILTER (
                                WHERE outcome = 'CLAIMED'
                            ) AS claimed_count,
                            (ARRAY_AGG(
                                retryable ORDER BY attempt_number DESC
                            ))[1] AS last_retryable
                        FROM web_push_delivery_attempts
                        WHERE notification_id = %s
                          AND subscription_id = %s
                    )
                    INSERT INTO web_push_delivery_attempts (
                        notification_id,
                        subscription_id,
                        attempt_number,
                        outcome,
                        retryable
                    )
                    SELECT %s, %s, max_attempt + 1, 'CLAIMED', FALSE
                    FROM attempt_summary
                    WHERE max_attempt < %s
                      AND delivered_count = 0
                      AND claimed_count = 0
                      AND (max_attempt = 0 OR last_retryable IS TRUE)
                      AND EXISTS (
                          SELECT 1
                          FROM web_push_notifications n
                          WHERE n.id = %s
                            AND n.event_type IN (
                                'MRZ_ACTIVATED', 'MRZ_MIGRATED', 'MRZ_NEAR_MISS',
                                'STRUCTURAL_DEVELOPMENT', 'MSS', 'MSS_INVALIDATED', 'STDEV'
                            )
                            AND (
                                n.event_type NOT IN ('MSS','MSS_INVALIDATED','STDEV') OR EXISTS (
                                    SELECT 1 FROM notification_preferences p
                                    JOIN web_push_subscriptions s ON s.id = %s
                                    WHERE p.singleton AND CASE WHEN n.event_type IN ('MSS','MSS_INVALIDATED')
                                        THEN p.mss_enabled AND n.created_at >= p.mss_enabled_at
                                        ELSE p.stdev_enabled AND n.created_at >= p.stdev_enabled_at END
                                      AND (p.alert_scope = 'ALL_SYMBOLS' OR EXISTS (
                                          SELECT 1 FROM saved_symbol_groups g
                                          WHERE n.symbol = ANY(g.member_symbols)
                                      ))
                                      AND s.enabled AND s.enabled_at <= n.created_at
                                )
                            )
                      )
                    ON CONFLICT (
                        notification_id, subscription_id, attempt_number
                    ) DO NOTHING
                    RETURNING id
                    """,
                    (
                        notification_id,
                        subscription_id,
                        notification_id,
                        subscription_id,
                        MAX_DELIVERY_ATTEMPTS,
                        notification_id,
                        subscription_id,
                    ),
                )
                row = cursor.fetchone()
                return int(row[0]) if row else None

    def record_delivery_success(self, attempt_id: int, subscription_id: int) -> None:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE web_push_delivery_attempts
                    SET outcome = 'DELIVERED', completed_at = clock_timestamp(),
                        http_status = NULL, error_code = NULL
                    WHERE id = %s AND outcome = 'CLAIMED'
                    """,
                    (attempt_id,),
                )
                cursor.execute(
                    """
                    UPDATE web_push_subscriptions
                    SET last_success_at = clock_timestamp(), failure_count = 0,
                        updated_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (subscription_id,),
                )

    def record_delivery_failure(
        self,
        attempt_id: int,
        subscription_id: int,
        *,
        http_status: int | None,
        error_code: str,
        permanent: bool,
        retryable: bool,
    ) -> None:
        with transaction(self.database_url) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE web_push_delivery_attempts
                    SET outcome = 'FAILED', completed_at = clock_timestamp(),
                        http_status = %s, error_code = %s, retryable = %s
                    WHERE id = %s AND outcome = 'CLAIMED'
                    """,
                    (http_status, error_code[:120], retryable, attempt_id),
                )
                cursor.execute(
                    """
                    UPDATE web_push_subscriptions
                    SET enabled = CASE WHEN %s THEN FALSE ELSE enabled END,
                        disabled_reason = CASE
                            WHEN %s THEN 'expired'
                            ELSE disabled_reason
                        END,
                        last_failure_at = clock_timestamp(),
                        failure_count = failure_count + 1,
                        updated_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (permanent, permanent, subscription_id),
                )


class NotificationService:
    def __init__(
        self,
        settings: Settings,
        repository: NotificationRepository,
        pressure_input_provider: object | None = None,
        sender: Callable[..., Any] = webpush,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.sender = sender

    @property
    def web_push_configured(self) -> bool:
        return bool(
            self.settings.web_push_vapid_public_key
            and self.settings.web_push_vapid_private_key
            and self.settings.web_push_vapid_subject
        )

    def process_trigger_event(self, trigger_event_id: str) -> None:
        self.repository.reconcile_notifiable_events(trigger_event_id)
        # Each accepted or duplicate webhook is a lightweight opportunity to
        # resume persisted transient deliveries. Claiming remains atomic and
        # bounded, so this sweep cannot resend successes or create new logical
        # notifications.
        self.dispatch_pending()

    def recover(self) -> None:
        self.repository.reconcile_notifiable_events()
        self.repository.reconcile_mss_notifications()
        self.dispatch_pending()

    def reconcile_pressure(self, trigger_event_id: str | None = None) -> None:
        """Deprecated compatibility no-op; Pressure generation is retired."""
        return None

    def dispatch_pending(self, notification_ids: Sequence[int] | None = None, *,
                         event_type: str | None = None, limit: int | None = None) -> None:
        if not self.web_push_configured:
            return
        for delivery in self.repository.pending_deliveries(notification_ids, event_type=event_type, limit=limit):
            notification_id = int(delivery["id"])
            subscription_id = int(delivery["subscription_id"])
            attempt_id = self.repository.claim_delivery(notification_id, subscription_id)
            if attempt_id is None:
                continue
            try:
                self.sender(
                    subscription_info={
                        "endpoint": str(delivery["endpoint"]),
                        "keys": {
                            "p256dh": str(delivery["p256dh"]),
                            "auth": str(delivery["auth"]),
                        },
                    },
                    data=json.dumps(
                        notification_payload(delivery),
                        separators=(",", ":"),
                    ),
                    vapid_private_key=self.settings.web_push_vapid_private_key,
                    vapid_claims={"sub": self.settings.web_push_vapid_subject},
                    ttl=86400,
                    timeout=5,
                )
            except WebPushException as exc:
                status = exc.status_code
                permanent = status in PERMANENT_SUBSCRIPTION_FAILURES
                retryable = not permanent and is_retryable_push_failure(status)
                self.repository.record_delivery_failure(
                    attempt_id,
                    subscription_id,
                    http_status=status,
                    error_code=(
                        "expired_subscription"
                        if permanent
                        else "transient_web_push_failure"
                        if retryable
                        else "non_retryable_web_push_failure"
                    ),
                    permanent=permanent,
                    retryable=retryable,
                )
                LOGGER.warning(
                    "Web Push delivery failed",
                    extra={
                        "notification_id": notification_id,
                        "subscription_id": subscription_id,
                        "http_status": status,
                        "permanent": permanent,
                        "retryable": retryable,
                    },
                )
            except Exception:
                self.repository.record_delivery_failure(
                    attempt_id,
                    subscription_id,
                    http_status=None,
                    error_code="transient_delivery_exception",
                    permanent=False,
                    retryable=True,
                )
                LOGGER.exception(
                    "Web Push delivery raised an exception",
                    extra={
                        "notification_id": notification_id,
                        "subscription_id": subscription_id,
                    },
                )
            else:
                self.repository.record_delivery_success(attempt_id, subscription_id)
                LOGGER.info(
                    "Web Push delivered",
                    extra={
                        "notification_id": notification_id,
                        "subscription_id": subscription_id,
                    },
                )


def is_retryable_push_failure(http_status: int | None) -> bool:
    return (
        http_status is None
        or http_status in RETRYABLE_PROVIDER_FAILURES
        or 500 <= http_status <= 599
    )


def notification_inbox_item(row: Mapping[str, Any]) -> dict[str, Any]:
    payload = notification_payload(row)
    read_at = row.get("read_at")
    dismissed_at = row.get("dismissed_at")
    return {
        "id": int(row["id"]),
        **payload,
        "is_read": read_at is not None,
        "read_at": iso(read_at) if read_at is not None else None,
        "dismissed_at": iso(dismissed_at) if dismissed_at is not None else None,
    }


def current_pressure_history_item(row: Mapping[str, Any]) -> dict[str, Any]:
    current_state = str(row["current_state"])
    previous_state = str(row["previous_state"])
    direction_label = {
        "UP": "Higher",
        "DOWN": "Lower",
        "NEUTRAL": "Neutral",
    }[current_state]
    previous_label = {
        "UP": "Higher",
        "DOWN": "Lower",
        "NEUTRAL": "Neutral",
    }[previous_state]
    higher = int(row["recent_higher_observation_count"])
    lower = int(row["recent_lower_observation_count"])
    count = int(row["recent_pressure_observation_count"])
    if current_state == "UP":
        detail = f"{higher}/{count} above envelope"
    elif current_state == "DOWN":
        detail = f"{lower}/{count} below envelope"
    else:
        detail = f"{higher} above / {lower} below envelope"
    event_key = str(row["event_key"])
    return {
        "id": f"current-pressure:{int(row['id'])}",
        "history_id": f"current-pressure:{int(row['id'])}",
        "version": 2,
        "event_type": "CURRENT_PRESSURE_CHANGED",
        "event_id": event_key,
        "source_event_key": event_key,
        "source_trigger_event_id": str(row["trigger_event_id"]),
        "title": f"{row['symbol']} · Historical Pressure → {direction_label}",
        "event_name": "Historical Pressure",
        "historical_category": "HISTORICAL_PRESSURE",
        "operational": False,
        "body": detail,
        "details": detail,
        "symbol": str(row["symbol"]),
        "route_owner": str(row["route_owner"]),
        "previous_state": previous_state,
        "previous_state_label": previous_label,
        "current_state": current_state,
        "current_state_label": direction_label,
        "pressure_state_label": str(row["state_label"]),
        "lifecycle_activation_event_id": str(
            row["lifecycle_activation_event_id"]
        ),
        "occurred_at": iso(row["occurred_at"]),
        "supporting_observed_at": (
            iso(row["supporting_observed_at"])
            if row["supporting_observed_at"] is not None
            else None
        ),
        "recent_pressure_observation_count": count,
        "recent_higher_observation_count": higher,
        "recent_lower_observation_count": lower,
        "recent_window_size": int(row["recent_window_size"]),
        "confirmation_count": int(row["confirmation_count"]),
        "lower_migration_boundary": decimal_text(
            row["lower_migration_boundary"]
        ),
        "upper_migration_boundary": decimal_text(
            row["upper_migration_boundary"]
        ),
        "recent_sequence": list(row["supporting_observations"]),
        "destination": f"/mrz/symbols?symbol={quote(str(row['symbol']), safe='')}",
        "url": f"/mrz/symbols?symbol={quote(str(row['symbol']), safe='')}",
        "is_read": True,
        "read_at": None,
        "dismissed_at": None,
    }


def mss_notification_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    symbol = str(row["symbol"])
    direction = str(row["mss_opportunity"])
    bullish = direction == "BUY"
    name = "Bullish MSS" if bullish else "Bearish MSS"
    broken = "LH" if bullish else "HL"
    price = display_decimal(row["mss_broken_pivot_price"])
    whole, _, fraction = price.partition(".")
    price = f"{whole}.{fraction.ljust(2, '0')}"
    raw_location = row.get("structural_location")
    location = (raw_location or "").replace("_", " ").title().replace("Eqm", "EQM").replace("Ipda", "IPDA")
    body = f"Broken {broken} {price} · {direction}"
    if location:
        body += f" · {location}"
    destination = build_push_destination("MSS", symbol, row)
    return {
        "version": 2,
        "event_type": "MSS",
        "event_id": row["source_event_key"],
        "source_event_key": row["source_event_key"],
        "title": f"{symbol} · {name}",
        "event_name": name,
        "body": body,
        "symbol": symbol,
        "opportunity": direction,
        "broken_pivot": broken,
        "broken_pivot_price": price,
        "ipda_location": location or None,
        "occurred_at": iso(row["occurred_at"]),
        "destination": destination,
        "url": destination,
    }


def notification_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    if row["event_type"] == "MSS_INVALIDATED":
        symbol = row["symbol"]
        name = "Bullish MSS Invalidated" if row["mss_opportunity"] == "BUY" else "Bearish MSS Invalidated"
        context = row["mss_invalidation_context"]
        broken = "LH" if row["mss_opportunity"] == "BUY" else "HL"
        anchor = context.get("invalidation_pivot")
        reference = (f"Originating {anchor['classification']} #{anchor['sequence']}: {anchor['midpoint']}"
                     if anchor else f"Broken {broken}: {row['mss_broken_pivot_price']}")
        destination = build_push_destination("MSS_INVALIDATED", symbol, row)
        return {
            "version": 2, "event_type": row["event_type"], "event_id": row["source_event_key"],
            "source_event_key": row["source_event_key"], "title": f"{symbol} — {name}", "event_name": name,
            "body": f"{reference} · Invalidated by migration #{context['migration_sequence']} at {context['migration_midpoint']}",
            "symbol": symbol, "opportunity": row["mss_opportunity"], "occurred_at": iso(row["occurred_at"]),
            "original_mss_id": context["original_mss_id"], "destination": destination, "url": destination,
        }
    if row["event_type"] == "MSS":
        return mss_notification_payload(row)
    if row["event_type"] == "STDEV":
        symbol, route = str(row["symbol"]), str(row["route_owner"])
        detail = row["stdev_context"]
        tags = {}
        for tf, tag in detail["timeframes"].items():
            if tag["status"] == "VALID":
                value = Decimal(tag["z"])
                label = ("−" if value < 0 else "+") + f"{value.copy_abs():.2f}SD"
            else:
                label = {"NOT_SUPPLIED": "Not supplied", "INVALID": "Invalid",
                         "CONFLICTING": "Conflicting", "UNAVAILABLE": "Unavailable"}[tag["status"]]
            tags[tf] = {"label": label, "matches": tag["matches"]}
        destination = build_push_destination("STDEV", symbol, row)
        return {
            "version": 2, "event_type": "STDEV", "event_id": row["source_event_key"],
            "source_event_key": row["source_event_key"], "symbol": symbol, "route": route,
            "event_name": f"STDEV · {route}", "title": f"{symbol} · STDEV {route}",
            "body": f"D {tags['D']['label']} · W {tags['W']['label']} · Price {detail['price']}",
            "timeframes": tags, "observation_price": detail["price"], "occurred_at": iso(row["occurred_at"]),
            "destination": destination, "url": destination, "canonical_evidence_ref": destination,
        }
    symbol = str(row["symbol"])
    route_owner = str(row["route_owner"])
    previous_route_owner = row.get("previous_route_owner")
    previous_route_owner = (
        str(previous_route_owner) if previous_route_owner is not None else None
    )
    structural_location = str(row["structural_location"])
    lower = decimal_text(row["core_mrz_lower"])
    upper = decimal_text(row["core_mrz_upper"])
    previous_lower_value = row.get("previous_core_mrz_lower")
    previous_upper_value = row.get("previous_core_mrz_upper")
    previous_lower = (
        decimal_text(previous_lower_value) if previous_lower_value is not None else None
    )
    previous_upper = (
        decimal_text(previous_upper_value) if previous_upper_value is not None else None
    )
    event_key = str(row["source_event_key"])
    event_type = str(row["event_type"])
    occurred_at = iso(row["occurred_at"])
    destination = build_push_destination(event_type, symbol, row)
    legacy_url = destination
    if destination != "/" and event_type in {"MRZ_ACTIVATED", "MRZ_MIGRATED"}:
        legacy_url = f"/?symbol={quote(symbol, safe='')}"
    if event_type == PRESSURE_EVENT_TYPE:
        direction = str(row["current_pressure_state"])
        side = "above" if direction == "UP" else "below"
        side_mrz_count = int(row[f"{side}_mrz_count"])
        side_envelope_count = int(row[f"{side}_envelope_count"])
        title = f"{symbol} · Historical Pressure"
        event_name = "Historical Pressure"
        body = (
            f"Post-activation activity materially favors {side}-envelope observations · "
            f"{int(row['post_activation_observation_count'])} total · "
            f"{side_mrz_count} {side} MRZ · "
            f"{side_envelope_count} {side} envelope · {row['successor_label']}"
        )
    elif event_type == "MRZ_NEAR_MISS":
        title = f"{symbol} MRZ Near Miss"
        event_name = "Near Miss"
        body = (
            f"{route_owner} · {display_decimal(row['core_mrz_lower'])}–"
            f"{display_decimal(row['core_mrz_upper'])} · Required "
            f"{Decimal(row['minimum_required_allowance_pct']):.2f}% vs "
            f"{Decimal(row['production_threshold_pct']):.2f}%"
        )
    elif event_type == "STRUCTURAL_DEVELOPMENT":
        development_type = str(row["structural_development_type"])
        maturity = str(row["structural_development_maturity"])
        development_labels = {
            "HL": "Higher Low",
            "LH": "Lower High",
            "HH": "Higher High",
            "LL": "Lower Low",
            "EH": "Equal High",
            "EL": "Equal Low",
        }
        title_labels = {
            ("HL", "developing"): "Emerging Accumulation",
            ("HL", "confirmed"): "Higher Low Confirmed",
            ("LH", "developing"): "Emerging Distribution",
            ("LH", "confirmed"): "Lower High Confirmed",
            ("HH", "confirmed"): "Higher High Confirmed",
            ("LL", "confirmed"): "Lower Low Confirmed",
        }
        event_name = "Structural Development"
        if development_type in {"EH", "EL"}:
            name = development_labels[development_type]
            title = f"{symbol} · {name} ({development_type}) confirmed"
            midpoint = (Decimal(row["core_mrz_lower"]) + Decimal(row["core_mrz_upper"])) / 2
            body = f"{name} ({development_type}) · Confirmed · Pivot {display_decimal(midpoint)}"
        else:
            title = f"{symbol} — {title_labels.get((development_type, maturity), 'Structural Development')}"
            body = (
                f"{development_labels.get(development_type, development_type)} · "
                f"{maturity.title()} · "
                f"{str(row['migration_structure']).title()} structure · "
                f"{str(row['route_hypothesis']).replace('_', ' ').title()}"
            )
    elif event_type == "STRUCTURAL_TRANSITION":
        previous_hypothesis = str(row["previous_hypothesis"])
        candidate_hypothesis = str(row["candidate_hypothesis"])
        title = f"{symbol} Structural Transition"
        event_name = "Structural Transition"
        body = (
            f"{previous_hypothesis} → {candidate_hypothesis} · "
            f"opposite-route MRZ activation requires review · "
            f"{display_decimal(row['core_mrz_lower'])}–"
            f"{display_decimal(row['core_mrz_upper'])}"
        )
        review_status = row.get("transition_review_status")
        if review_status and str(review_status) != "PENDING":
            body += f" · Review: {str(review_status).replace('_', ' ').title()}"
    elif event_type == "MRZ_MIGRATED":
        route_label = (
            f"{previous_route_owner} → {route_owner}"
            if previous_route_owner and previous_route_owner != route_owner
            else route_owner
        )
        title = f"{symbol} MRZ Migrated"
        event_name = "MRZ Migrated"
        body = (
            f"{route_label} · {display_decimal(previous_lower_value)}–"
            f"{display_decimal(previous_upper_value)} → "
            f"{display_decimal(row['core_mrz_lower'])}–"
            f"{display_decimal(row['core_mrz_upper'])}"
        )
    else:
        title = f"{symbol} MRZ Activated"
        event_name = "MRZ Activated"
        body = (
            f"{route_owner} · {display_decimal(row['core_mrz_lower'])}–"
            f"{display_decimal(row['core_mrz_upper'])}"
        )

    payload = {
        "version": 2,
        "event_type": event_type,
        "event_id": event_key,
        "source_event_key": event_key,
        "source_trigger_event_id": str(row["source_trigger_event_id"]),
        "event_sequence": row.get("source_event_sequence"),
        "title": title,
        "event_name": event_name,
        "body": body,
        "symbol": symbol,
        "route_owner": route_owner,
        "previous_route_owner": previous_route_owner,
        "structural_location": structural_location,
        "previous_mrz_lower": previous_lower,
        "previous_mrz_upper": previous_upper,
        "mrz_lower": lower,
        "mrz_upper": upper,
        "occurred_at": occurred_at,
        "destination": destination,
        # Preserve the prior behavior while older installed workers update.
        "url": legacy_url,
    }
    if event_type == PRESSURE_EVENT_TYPE:
        displacement_value = row.get("displacement")
        payload.update({
            "historical_category": "HISTORICAL_PRESSURE",
            "operational": False,
            "lifecycle_activation_event_id": str(
                row["lifecycle_activation_event_id"]
            ),
            "previous_state": str(row["previous_pressure_state"]),
            "current_state": str(row["current_pressure_state"]),
            "pressure_state_label": str(row["pressure_state_label"]),
            "evaluated_at": occurred_at,
            "activated_at": iso(row["activated_at"]),
            "post_activation_observation_count": int(
                row["post_activation_observation_count"]
            ),
            "above_mrz_count": int(row["above_mrz_count"]),
            "inside_mrz_count": int(row["inside_mrz_count"]),
            "below_mrz_count": int(row["below_mrz_count"]),
            "above_envelope_count": int(row["above_envelope_count"]),
            "below_envelope_count": int(row["below_envelope_count"]),
            "displacement": (
                decimal_text(displacement_value)
                if displacement_value is not None
                else None
            ),
            "successor_status": str(row["successor_status"]),
            "successor_label": str(row["successor_label"]),
        })
    elif event_type == "MRZ_NEAR_MISS":
        candidate_identity = str(row["candidate_identity"])
        payload.update({
            "candidate_identity": candidate_identity,
            "evaluator_identity": str(row["evaluator_identity"]),
            "candidate_lower": lower,
            "candidate_upper": upper,
            "candidate_midpoint": decimal_text(
                (Decimal(row["core_mrz_lower"]) + Decimal(row["core_mrz_upper"]))
                / Decimal("2")
            ),
            "minimum_required_allowance_pct": decimal_text(
                row["minimum_required_allowance_pct"]
            ),
            "production_threshold_pct": decimal_text(
                row["production_threshold_pct"]
            ),
            "shortfall_percentage_points": decimal_text(
                row["shortfall_percentage_points"]
            ),
            "supporting_observation_count": int(
                row["supporting_observation_count"]
            ),
            "candidate_timestamp": iso(row["candidate_timestamp"]),
        })
    elif event_type == "STRUCTURAL_DEVELOPMENT":
        payload.update({
            "structural_development_id": int(row["structural_development_id"]),
            "development_type": str(row["structural_development_type"]),
            "maturity": str(row["structural_development_maturity"]),
            "migration_structure": str(row["migration_structure"]),
            "route_hypothesis": str(row["route_hypothesis"]),
            "canonical_evidence_ref": str(row["canonical_evidence_ref"]),
        })
        if row["structural_development_type"] in {"EH", "EL"}:
            payload["pivot_midpoint"] = decimal_text((Decimal(row["core_mrz_lower"]) + Decimal(row["core_mrz_upper"])) / 2)
            payload["confirmation_first_known_at"] = occurred_at
    elif event_type == "STRUCTURAL_TRANSITION":
        payload.update({
            "structural_transition_id": int(row["structural_transition_id"]),
            "transition_review_status": str(
                row.get("transition_review_status") or "PENDING"
            ),
            "previous_hypothesis": str(row["previous_hypothesis"]),
            "candidate_hypothesis": str(row["candidate_hypothesis"]),
            "canonical_activation_event_key": str(
                row["canonical_activation_event_key"]
            ),
            "canonical_evidence_ref": str(row["canonical_evidence_ref"]),
            "activated_at": iso(row["activated_at"]),
        })
    elif event_type == "MRZ_ACTIVATED":
        payload["activated_at"] = occurred_at
    elif event_type == "MRZ_MIGRATED":
        payload["migrated_at"] = occurred_at
    return payload


def decimal_text(value: Any) -> str:
    decimal_value = Decimal(value)
    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def display_decimal(value: Any) -> str:
    text = format(Decimal(value), ",f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def iso(value: Any) -> str:
    return value.isoformat().replace("+00:00", "Z")
