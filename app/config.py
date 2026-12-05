from __future__ import annotations

import hmac
import json
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]


def load_local_env() -> None:
    if os.getenv("APP_ENV", "development").strip().lower() in {"production", "staging"}:
        return
    for path in (ROOT_DIR / ".env.local", ROOT_DIR / ".env"):
        if not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"").strip("'"))


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def parse_symbol_ticks(raw: str) -> dict[str, Decimal]:
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("EDGE2_SYMBOL_TICKS_JSON must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("EDGE2_SYMBOL_TICKS_JSON must be a JSON object")
    ticks: dict[str, Decimal] = {}
    for symbol, value in payload.items():
        try:
            tick = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid tick for {symbol}") from exc
        if not tick.is_finite() or tick <= 0:
            raise ValueError(f"Tick for {symbol} must be finite and positive")
        ticks[str(symbol).strip().upper()] = tick
    return ticks


@dataclass(frozen=True, slots=True)
class Settings:
    app_env: str
    database_url: str
    webhook_secret: str | None
    require_webhook_secret: bool
    symbol_ticks: dict[str, Decimal]
    max_request_bytes: int
    log_level: str
    web_push_vapid_public_key: str | None = None
    web_push_vapid_private_key: str | None = None
    web_push_vapid_subject: str | None = None
    cel_replay_enabled: bool = False
    cel_publisher_enabled: bool = False
    operator_password: str | None = None
    migration_regime_candidate: bool = False

    @property
    def production_cel_reads(self) -> bool:
        return (
            self.app_env == "production" and self.cel_replay_enabled
            and bool(self.operator_password and self.require_webhook_secret and self.webhook_secret)
            and not hmac.compare_digest(self.operator_password.encode(), self.webhook_secret.encode())
        )

    @classmethod
    def from_env(cls) -> "Settings":
        load_local_env()
        app_env = os.getenv("APP_ENV", "development").strip().lower()
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            raise ValueError("DATABASE_URL is required")
        secret = os.getenv("WEBHOOK_SECRET", "").strip() or None
        require_secret = env_bool("REQUIRE_WEBHOOK_SECRET", True)
        if app_env == "production" and require_secret and not secret:
            raise ValueError("WEBHOOK_SECRET is required in production")
        vapid_public_key = os.getenv("WEB_PUSH_VAPID_PUBLIC_KEY", "").strip() or None
        vapid_private_key = os.getenv("WEB_PUSH_VAPID_PRIVATE_KEY", "").strip() or None
        vapid_subject = os.getenv("WEB_PUSH_VAPID_SUBJECT", "").strip() or None
        vapid_values = (vapid_public_key, vapid_private_key, vapid_subject)
        if any(vapid_values) and not all(vapid_values):
            raise ValueError(
                "WEB_PUSH_VAPID_PUBLIC_KEY, WEB_PUSH_VAPID_PRIVATE_KEY, and "
                "WEB_PUSH_VAPID_SUBJECT must be configured together"
            )
        if vapid_subject and not vapid_subject.startswith(("mailto:", "https://")):
            raise ValueError("WEB_PUSH_VAPID_SUBJECT must use mailto: or https://")
        settings = cls(
            app_env=app_env,
            database_url=database_url,
            webhook_secret=secret,
            require_webhook_secret=require_secret,
            symbol_ticks=parse_symbol_ticks(os.getenv("EDGE2_SYMBOL_TICKS_JSON", "")),
            max_request_bytes=int(os.getenv("MAX_REQUEST_BYTES", "32768")),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            web_push_vapid_public_key=vapid_public_key,
            web_push_vapid_private_key=vapid_private_key,
            web_push_vapid_subject=vapid_subject,
            cel_replay_enabled=env_bool("EDGE2_CEL_REPLAY_ENABLED", False),
            cel_publisher_enabled=env_bool("EDGE2_CEL_PUBLISHER_ENABLED", False),
            migration_regime_candidate=app_env in {"development", "test", "production"}
            and env_bool("EDGE2_MIGRATION_REGIME_CANDIDATE", False),
            operator_password=os.getenv("EDGE2_OPERATOR_PASSWORD", "").strip() or None,
        )
        if app_env == "production":
            if settings.cel_replay_enabled and not settings.production_cel_reads:
                raise ValueError("Production CEL requires webhook authentication and a separate EDGE2_OPERATOR_PASSWORD")
            if settings.cel_publisher_enabled and not settings.production_cel_reads:
                raise ValueError("Production CEL publisher requires configured production CEL reads")
        return settings
