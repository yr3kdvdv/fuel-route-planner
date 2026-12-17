"""Database access with a hard deadline. The process starts and lives without its DB.

Why a deadline: when PostgreSQL is frozen (``docker compose pause``, a stuck VM, a network
black hole) TCP stays open, the kernel keeps acknowledging packets and libpq has no client
side query timeout. ``connect_timeout`` only covers new connections and server-side
``statement_timeout`` cannot fire on a frozen server, so a call on a pooled connection
would block forever (Codex review of 53e3288: /ready hung > 10 s).

* ``run(fn)``: executes ``fn(conn)`` in a bounded worker pool and waits at most
  ``query_timeout_s``. On expiry the caller gets 503 database_unavailable at once; the
  abandoned worker rolls back instead of committing when the server wakes up, so a client
  that saw 503 never gets a hidden write.
* ``ping()``: readiness probe on a fresh connection (not the request pool). Concurrent
  callers share the result of the probe in flight and wait for it at most ``timeout_s``;
  a healthy DB gives every caller True (Codex review of bdbfd11: the second of two
  simultaneous /ready calls answered "down"). A probe older than ``timeout_s`` that is
  still stuck is no longer shared: the next caller starts a fresh one, so one probe lost
  in a network black hole cannot keep the service "not ready" after the DB is back.
"""
from __future__ import annotations

import contextvars
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Callable, TypeVar

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout
from psycopg_pool.base import AttemptWithBackoff

from .errors import ProblemError

log = logging.getLogger("frp.db")

# psycopg_pool retries a failed reconnection with an uncapped exponential backoff: 1, 2,
# 4, 8 ... s, up to reconnect_timeout (300 s). Requests during an outage keep the pool in
# that chain, so after the DB is back the pool may stay empty for seconds or minutes while
# /ready (a fresh connection) already says "up" (B2 smoke F6: 503 for 3.7 s after a 10 s
# outage). A constant ~1 s retry bounds the gap; one connect attempt per second against a
# DB that is down costs nothing. Pinned psycopg-pool; tests/test_platform.py guards it.
AttemptWithBackoff.DELAY_BACKOFF = 1.0
T = TypeVar("T")


class _Abandoned(Exception):
    """Raised inside an abandoned worker to force a rollback."""


def _unavailable() -> ProblemError:
    return ProblemError(503, "database_unavailable",
                        "Хранилище недоступно. Повторите запрос позже.",
                        headers={"Retry-After": "5"})


class Database:
    def __init__(self, url: str, max_size: int = 5, timeout_s: float = 2.0,
                 query_timeout_s: float = 3.0):
        self.url = url
        self.timeout_s = timeout_s
        self.query_timeout_s = query_timeout_s
        self.connect_kwargs = {"connect_timeout": max(1, int(timeout_s)),
                               "application_name": "frp"}
        self.pool = ConnectionPool(
            url, min_size=1, max_size=max_size, open=False, timeout=timeout_s,
            # Broken connections (DB restarted) are detected on checkout and replaced.
            check=ConnectionPool.check_connection, kwargs=self.connect_kwargs)
        # One worker per pool connection: a frozen DB can block at most max_size workers.
        self._workers = ThreadPoolExecutor(max_workers=max_size, thread_name_prefix="db")
        # At most 3 probe threads can be stuck at once; callers never wait longer than
        # timeout_s, even when all three are stuck.
        self._probe = ThreadPoolExecutor(max_workers=3, thread_name_prefix="db-ready")
        self._probe_lock = threading.Lock()
        self._inflight: Future | None = None
        self._inflight_started = 0.0

    def open(self) -> None:
        self.pool.open(wait=False)

    def close(self) -> None:
        self._workers.shutdown(wait=False, cancel_futures=True)
        self._probe.shutdown(wait=False, cancel_futures=True)
        self.pool.close(timeout=1)

    def run(self, fn: Callable[[psycopg.Connection], T], *, timeout_s: float | None = None) -> T:
        """Run fn(conn) in one transaction; 503 if the DB fails or misses the deadline."""
        abandoned = threading.Event()

        def work() -> T:
            if abandoned.is_set():  # queued behind frozen workers and already given up
                raise _Abandoned()
            with self.pool.connection() as conn:  # commits on normal exit
                result = fn(conn)
                if abandoned.is_set():
                    raise _Abandoned()  # leave the block with an error → rollback
                return result

        # The worker thread gets a copy of the caller's context: request_id_var (and with it
        # the request_id of every log line and event written inside fn) follows the request
        # into the pool (B6: a StopMissed written in db.run carried a fresh request_id).
        future = self._workers.submit(contextvars.copy_context().run, work)
        try:
            return future.result(timeout=timeout_s or self.query_timeout_s)
        except FuturesTimeout:
            abandoned.set()
            log.error("database_unavailable", extra={"error_type": "DeadlineExceeded"})
            raise _unavailable()
        except (PoolTimeout, psycopg.OperationalError) as exc:
            log.error("database_unavailable", extra={"error_type": type(exc).__name__})
            raise _unavailable()

    def _probe_once(self) -> None:
        with psycopg.connect(self.url, **self.connect_kwargs) as conn:
            conn.execute("SELECT 1")

    def _shared_probe(self) -> Future:
        with self._probe_lock:
            now = time.monotonic()
            fut = self._inflight
            if fut is None or fut.done() or now - self._inflight_started > self.timeout_s:
                fut = self._probe.submit(self._probe_once)
                self._inflight, self._inflight_started = fut, now
            return fut

    def ping(self) -> bool:
        """True if a fresh connection answers SELECT 1 within timeout_s. Never raises."""
        try:
            future = self._shared_probe()
        except RuntimeError:  # executor shut down
            return False
        try:
            future.result(timeout=self.timeout_s)
            return True
        except FuturesTimeout:
            log.warning("ready_check_failed", extra={"error_type": "DeadlineExceeded"})
            return False
        except Exception as exc:  # noqa: BLE001 - readiness must never raise
            log.warning("ready_check_failed", extra={"error_type": type(exc).__name__})
            return False
