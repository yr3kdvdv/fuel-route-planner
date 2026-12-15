"""Lazy connection pool: the process starts and stays alive without its database."""
from __future__ import annotations

import logging
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from .errors import ProblemError

log = logging.getLogger("frp.db")


class Database:
    def __init__(self, url: str, max_size: int = 5, timeout_s: float = 2.0):
        self.timeout_s = timeout_s
        self.pool = ConnectionPool(
            url, min_size=1, max_size=max_size, open=False, timeout=timeout_s,
            # Broken connections (DB restarted) are detected on checkout and replaced.
            check=ConnectionPool.check_connection,
            kwargs={"connect_timeout": max(1, int(timeout_s)), "application_name": "frp"},
        )

    def open(self) -> None:
        self.pool.open(wait=False)

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def connection(self):
        """Any DB failure becomes 503 database_unavailable without connection details."""
        try:
            with self.pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError) as exc:
            log.error("database_unavailable", extra={"error_type": type(exc).__name__})
            raise ProblemError(503, "database_unavailable",
                               "Хранилище недоступно. Повторите запрос позже.",
                               headers={"Retry-After": "5"})

    def ping(self) -> bool:
        try:
            with self.pool.connection(timeout=self.timeout_s) as conn:
                conn.execute("SELECT 1")
            return True
        except Exception as exc:  # noqa: BLE001 - readiness must never raise
            log.warning("ready_check_failed", extra={"error_type": type(exc).__name__})
            return False
