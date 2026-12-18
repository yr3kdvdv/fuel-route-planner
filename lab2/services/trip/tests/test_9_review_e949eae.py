"""Codex review of e949eae (B7, #8), D6: an outbox relay whose lease has EXPIRED must not touch the
claim of the relay that took the row over. Real PostgreSQL (a TEMP outbox shaped like trip_db's,
one pooled connection, so the running trip process of the stand never sees the row), the real
frp_platform OutboxRelay, controllable publisher stubs instead of RabbitMQ.

    A claims with a 0.15 s lease and is slow to publish; 0.25 s later B claims (60 s lease);
    while B publishes, A's publish fails → A must not release B's claim, C must get nothing.
"""
from __future__ import annotations

import os
import threading
import time
import uuid

import pytest

from frp_platform.bus import BrokerDown, OutboxRelay
from frp_platform.db import Database

DB_URL = os.environ.get("TRIP_TEST_DATABASE_URL", "")


class Stub:
    """publish blocks until `go` is set, then fails (BrokerDown) or succeeds."""

    def __init__(self, fail: bool):
        self.fail, self.go, self.inside, self.calls = fail, threading.Event(), threading.Event(), []

    def publish(self, key, body, *, message_id, event_type):
        self.calls.append(message_id)
        self.inside.set()
        assert self.go.wait(10)
        if self.fail:
            raise BrokerDown("AMQPHeartbeatTimeout")

    def close(self):
        pass

    def connected(self):
        return False


@pytest.fixture()
def temp_outbox(stand):  # stand: trip_db migrated
    if not DB_URL:
        pytest.skip("TRIP_TEST_DATABASE_URL is not set: run `make trip-test`")
    db = Database(DB_URL, max_size=1, query_timeout_s=5)
    db.open()
    # pg_temp comes first in search_path: the relay's "outbox" is this table on this connection
    db.run(lambda c: c.execute("CREATE TEMP TABLE outbox (LIKE public.outbox INCLUDING ALL)"))
    event_id = str(uuid.uuid4())
    db.run(lambda c: c.execute(
        "INSERT INTO outbox (event_id, event_type, routing_key, trip_id, route_version, request_id, body)"
        " VALUES (%s, 'StopMissed.v1', 'trip.stop_missed.v1', %s, 2, %s, '{}')",
        (event_id, str(uuid.uuid4()), str(uuid.uuid4()))))
    yield db, event_id
    db.close()


def _relay(db, lease_s, stub):
    r = OutboxRelay(db, "amqp://unused", lease_s=lease_s)
    r.publisher = stub
    return r


def test_expired_claim_cannot_release_the_newer_claim(temp_outbox):
    db, event_id = temp_outbox
    a, b, c = Stub(fail=True), Stub(fail=False), Stub(fail=False)
    c.go.set()  # C never waits: if it gets the row, it publishes at once
    errors = []

    def run(relay):
        try:
            relay.once()
        except BrokerDown as exc:
            errors.append(exc)

    ta = threading.Thread(target=run, args=(_relay(db, 0.15, a),))
    ta.start()
    assert a.inside.wait(5)
    time.sleep(0.25)                                   # A's lease has expired
    tb = threading.Thread(target=run, args=(_relay(db, 60, b),))
    tb.start()
    assert b.inside.wait(5)                            # B claimed the row and is publishing
    a.go.set()
    ta.join(10)                                        # A failed and wrote its outcome
    left = db.run(lambda conn: conn.execute(
        "SELECT extract(epoch FROM claimed_until - now()), published_at IS NULL, last_error"
        " FROM outbox WHERE event_id = %s", (event_id,)).fetchone())
    taken = _relay(db, 60, c).once()                   # C while B is still publishing
    b.go.set()
    tb.join(10)
    final = db.run(lambda conn: conn.execute(
        "SELECT published_at IS NOT NULL, claimed_until IS NULL FROM outbox WHERE event_id = %s",
        (event_id,)).fetchone())
    assert left[0] is not None and left[0] > 30, f"B's 60 s claim was released by A: {left}"
    assert taken == 0 and c.calls == [], "C published a row B still holds"
    assert final == (True, True)                       # B published and released its own claim
    assert len(a.calls) + len(b.calls) + len(c.calls) == 2
