"""Seal committed CEL captures using the existing canonical publisher."""

from argparse import ArgumentParser
from contextlib import closing
import logging
from pathlib import Path
import signal
from threading import Event
from time import monotonic, time

from psycopg2.extensions import connection as PGConnection

from app.cel import CanonicalEvidenceLedger, PUBLISHER_LEASE
from app.config import Settings
from app.db import connect
from app.logging_config import configure_logging
from app.notifications import NotificationRepository, NotificationService


LOGGER = logging.getLogger("edge2.cel_publisher")
HEARTBEAT = Path("/tmp/edge2-cel-publisher-ready")
POLL_SECONDS = 1
HEALTH_INTERVAL = 15
HEALTH_MAX_AGE = 40


def project_notifications(service: NotificationService, *, managed: bool, recover: bool = False) -> bool:
    try:
        service.repository.reconcile_mss_notifications()
        service.repository.reconcile_sealed_structural_developments()
        if managed:
            # Bound delivery work between publication cycles.
            service.dispatch_pending(event_type="MSS", limit=1)
            service.dispatch_pending(event_type="MSS_INVALIDATED", limit=1)
            service.dispatch_pending(event_type="STRUCTURAL_DEVELOPMENT", limit=1)
        else:
            service.dispatch_pending(event_type=None if recover else "MSS")
            if not recover:
                service.dispatch_pending(event_type="MSS_INVALIDATED")
                service.dispatch_pending(event_type="STRUCTURAL_DEVELOPMENT")
    except Exception:
        LOGGER.exception("Unable to project or deliver sealed intelligence notifications")
        return False
    return True


def run_managed(settings: Settings, stop: Event) -> None:
    HEARTBEAT.unlink(missing_ok=True)
    try:
        if not settings.cel_publisher_enabled:
            LOGGER.info("CEL publisher is disabled")
            while not stop.is_set():
                HEARTBEAT.touch()
                stop.wait(HEALTH_INTERVAL)
            return
        ledger = CanonicalEvidenceLedger(settings.database_url)
        notifications = NotificationService(settings, NotificationRepository(settings.database_url))
        waiting_logged = False
        while not stop.is_set():
            with closing(connect(settings.database_url)) as connection:
                with connection, connection.cursor() as cursor:
                    cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", PUBLISHER_LEASE)
                    leased = cursor.fetchone()[0]
                if leased:
                    LOGGER.info("CEL publisher acquired its database lease")
                    publish_loop(ledger, notifications, connection, stop)
                    return
                if not waiting_logged:
                    LOGGER.warning("Another CEL publisher owns the database lease; waiting")
                    waiting_logged = True
            stop.wait(HEALTH_INTERVAL)
    finally:
        HEARTBEAT.unlink(missing_ok=True)


def publish_loop(ledger: CanonicalEvidenceLedger, notifications: NotificationService,
                 connection: PGConnection, stop: Event) -> None:
    next_health = next_notifications = 0.0
    notification_ok = True
    blocked = False
    while not stop.is_set():
        checkpoint = ledger.publish_next(publisher_connection=connection)
        if checkpoint:
            blocked = False
            LOGGER.info("Sealed CEL checkpoint %s", checkpoint.token)
        if stop.is_set():
            return
        now = monotonic()
        if now >= next_notifications:
            notification_ok = project_notifications(notifications, managed=True)
            next_notifications = now + POLL_SECONDS
        if now >= next_health:
            health = ledger.publication_health(reads_enabled=True, publisher_enabled=True)
            blocked = checkpoint is None and health["pending_captures"] > 0
            if blocked:
                LOGGER.error("CEL publication stalled with %s pending captures", health["pending_captures"])
            elif health["sealed_evidence"] != "available":
                LOGGER.warning("CEL publisher is awaiting a sealed baseline")
            next_health = now + HEALTH_INTERVAL
        if notification_ok and not blocked:
            HEARTBEAT.touch()
        else:
            HEARTBEAT.unlink(missing_ok=True)
        if checkpoint is None:
            stop.wait(POLL_SECONDS)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--managed", action="store_true", help="Run the supervised production publisher")
    mode.add_argument("--health", action="store_true", help="Check the managed publisher heartbeat")
    parser.add_argument("--enable", action="store_true", help="Enroll an already sealed and drained local epoch")
    parser.add_argument("--follow", action="store_true", help="Keep publishing as new captures arrive")
    args = parser.parse_args()
    if args.health:
        raise SystemExit(0 if HEARTBEAT.exists() and time() - HEARTBEAT.stat().st_mtime < HEALTH_MAX_AGE else 1)
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    if args.managed:
        if settings.app_env != "production" or args.enable or args.follow:
            parser.error("Managed publication requires production mode and does not change enrollment")
        run_managed(settings, stop)
        return

    if settings.app_env not in {"development", "test"} or not settings.cel_replay_enabled:
        parser.error("Use supervised --managed mode in production; manual enrollment stays local")
    ledger = CanonicalEvidenceLedger(settings.database_url)
    notifications = NotificationService(settings, NotificationRepository(settings.database_url))
    projection_ok = project_notifications(notifications, managed=False, recover=True)
    if args.enable:
        print(f"MSS enabled after {ledger.enable_mss_opportunities().token}", flush=True)
    while not stop.is_set():
        checkpoint = ledger.publish_next()
        if checkpoint or not projection_ok:
            projection_ok = project_notifications(notifications, managed=False, recover=not projection_ok)
        if checkpoint:
            print(checkpoint.token, flush=True)
        elif args.follow:
            stop.wait(POLL_SECONDS)
        else:
            return


if __name__ == "__main__":
    main()
