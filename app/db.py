from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg2
from psycopg2.extensions import connection as PGConnection


ROOT_DIR = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = ROOT_DIR / "migrations"


def connect(database_url: str) -> PGConnection:
    return psycopg2.connect(database_url, application_name="edge2")


def connect_evidence(database_url: str) -> PGConnection:
    """Use the recovery publication boundary for native evidence consumers."""
    connection = connect(database_url)
    try:
        with connection, connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'dhr_read')")
            if cursor.fetchone()[0]:
                cursor.execute("SELECT has_schema_privilege('dhr_read', 'USAGE')")
                if not cursor.fetchone()[0]:
                    raise PermissionError("The evidence reader lacks the recovery publication scope")
                cursor.execute("SELECT set_config('search_path', 'pg_catalog, dhr_read, public, pg_temp', false)")
        return connection
    except BaseException:
        connection.close()
        raise


@contextmanager
def transaction(database_url: str, *, evidence_read: bool = False) -> Iterator[PGConnection]:
    connection = (connect_evidence if evidence_read else connect)(database_url)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def apply_migrations(database_url: str) -> list[str]:
    applied: list[str] = []
    with transaction(database_url) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                )
                """
            )
            cursor.execute("SELECT version FROM schema_migrations")
            existing = {row[0] for row in cursor.fetchall()}
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if path.name in existing:
                    continue
                cursor.execute(path.read_text(encoding="utf-8"))
                cursor.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.name,))
                applied.append(path.name)
    return applied
