"""Apply a service's own SQL migrations in order: python -m frp_platform.migrate DIR.

Each file runs once, in its own transaction, under an advisory lock so two replicas
cannot migrate concurrently. A changed applied file is an error (checksum mismatch).
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import time
from pathlib import Path

import psycopg

from .logs import setup_logging

LOCK_ID = 727274  # arbitrary, per database


def migrate(url: str, directory: Path, log: logging.Logger) -> int:
    files = sorted(directory.glob("*.sql"))
    with psycopg.connect(url, autocommit=True, connect_timeout=5) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_ID,))
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now())""")
        done = dict(conn.execute("SELECT version, checksum FROM schema_migrations").fetchall())
        applied = 0
        for path in files:
            sql = path.read_text()
            digest = hashlib.sha256(sql.encode()).hexdigest()
            if path.name in done:
                if done[path.name] != digest:
                    raise RuntimeError(f"applied migration {path.name} was modified")
                continue
            with conn.transaction():
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                             (path.name, digest))
            log.info("migration_applied", extra={"version": path.name})
            applied += 1
        log.info("migrations_done", extra={"count": applied})
        return applied


def main() -> int:
    log = setup_logging(os.environ.get("SERVICE_NAME", "migrate") + "-migrate")
    directory = Path(sys.argv[1] if len(sys.argv) > 1 else "migrations")
    url = os.environ["DATABASE_URL"]
    for attempt in range(1, 31):  # DB may still be starting: retry up to ~60 s
        try:
            migrate(url, directory, log)
            return 0
        except psycopg.OperationalError as exc:
            log.warning("database_not_ready", extra={"error_type": type(exc).__name__,
                                                     "count": attempt})
            time.sleep(2)
    log.error("migrations_failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
