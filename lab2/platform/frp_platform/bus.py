"""RabbitMQ for the asynchronous path (B6, #7; ADR 0002, architecture.md section 3).

Used by planner and trip only (pika is in their own requirements.lock; it is imported lazily,
so the other services and `make unit` do not need it).

Topology (each consumer declares its own queues, every declaration is idempotent):
    exchange frp.events (topic, durable)
    <queue>        durable, bound to <routing key>; rejected (unparsable) messages go to
                   <queue>.dlq through its dead-letter settings
    <queue>.retry  no consumers; a copy published here with a per-message `expiration`
                   returns to <queue> when it expires (dead-letter to the default exchange)
    <queue>.dlq    unparsable messages and unknown versions, for a human

Publishing (outbox relays and retry copies) always waits for the publisher confirm and uses
`mandatory`: a message the broker refused (nack) or could not route (no queue bound yet) is an
error, so the caller keeps it in its outbox and tries again. Nothing is "fire and forget".

Consuming: manual ACK. The handler decides: ack, reject to the DLQ, or retry (copy to .retry
with a delay, confirm, then ACK of the original). A crash before ACK means redelivery: the
consumers are idempotent (planner: key (trip_id, route_version, 'StopMissed'); trip: inbox by
event_id + conditional UPDATE). The broker URL holds a password: it is never logged.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

EXCHANGE = "frp.events"
log = logging.getLogger("frp.bus")


class BrokerDown(Exception):
    """No connection, connection lost, or a channel error: try again later."""


class PublishRejected(Exception):
    """The broker answered nack, or the message could not be routed to any queue."""


def _pika():
    import pika  # noqa: PLC0415 - only planner and trip install it
    # pika logs every connection step at INFO without a request_id: only its warnings stay
    logging.getLogger("pika").setLevel(logging.WARNING)
    return pika


# A frozen broker (docker pause, a hung node) keeps TCP alive and never answers: a blocking
# publish waits for its confirm until the heartbeat check gives up. A pika timer (call_later)
# does not fire inside basic_publish (tried in B7). So the publisher connection gets a short
# heartbeat: measured on a paused RabbitMQ 4.1, heartbeat 5 s → AMQPHeartbeatTimeout after
# 19.8 s (heartbeat 30 s → 69.8 s). Consumers keep 30 s: planner's handler may compute for
# seconds without servicing the connection.
PUBLISH_HEARTBEAT_S = 5


def parameters(url: str, heartbeat: int = 30):
    pika = _pika()
    params = pika.URLParameters(url)
    params.heartbeat = heartbeat
    params.blocked_connection_timeout = 10
    params.socket_timeout = 5
    # the whole connect (TCP + AMQP handshake): a frozen broker accepts TCP and never answers;
    # pika raises AMQPConnectorStackTimeout, which is NOT an AMQPError (see Publisher._channel)
    params.stack_timeout = 15
    params.connection_attempts = 1
    params.client_properties = {"connection_name": "frp"}
    return params


def declare_queue(ch, queue: str, routing_key: str) -> None:
    ch.exchange_declare(EXCHANGE, "topic", durable=True)
    ch.queue_declare(queue + ".dlq", durable=True)
    ch.queue_declare(queue + ".retry", durable=True, arguments={
        "x-dead-letter-exchange": "", "x-dead-letter-routing-key": queue})
    ch.queue_declare(queue, durable=True, arguments={
        "x-dead-letter-exchange": "", "x-dead-letter-routing-key": queue + ".dlq"})
    ch.queue_bind(queue, EXCHANGE, routing_key)


def _props(message_id: str, event_type: str | None, expiration_ms: int | None, headers=None):
    pika = _pika()
    return pika.BasicProperties(content_type="application/json", delivery_mode=2,
                                message_id=message_id, type=event_type, headers=headers or None,
                                expiration=str(int(expiration_ms)) if expiration_ms else None)


def _confirmed_publish(ch, exchange: str, routing_key: str, body: bytes, props) -> None:
    pika = _pika()
    try:
        ch.basic_publish(exchange, routing_key, body, properties=props, mandatory=True)
    except (pika.exceptions.UnroutableError, pika.exceptions.NackError) as exc:
        raise PublishRejected(type(exc).__name__) from exc
    except pika.exceptions.AMQPError as exc:
        raise BrokerDown(type(exc).__name__) from exc


class Publisher:
    """One connection, one owner thread (pika connections are not thread-safe), confirm mode.
    The outbox relay owns its Publisher: publish, pump and close are called from the relay
    thread only (B7 #8, Codex D5: a DB pool thread published while the relay thread closed)."""

    def __init__(self, url: str):
        self.params = parameters(url, heartbeat=PUBLISH_HEARTBEAT_S)
        self.conn = None
        self.ch = None

    def connected(self) -> bool:
        return self.conn is not None and self.conn.is_open

    def pump(self, seconds: float) -> None:
        """Service the idle connection (heartbeats) for up to `seconds`. Without it a broker
        closes a publisher connection that was quiet longer than two heartbeats."""
        try:
            self.conn.process_data_events(time_limit=seconds)
        except Exception:  # noqa: BLE001 - a dead connection is reopened by the next publish
            self.close()

    def _channel(self):
        pika = _pika()
        if self.conn is None or not self.conn.is_open or self.ch is None or not self.ch.is_open:
            self.close()
            try:
                self.conn = pika.BlockingConnection(self.params)
                self.ch = self.conn.channel()
                self.ch.confirm_delivery()
                self.ch.exchange_declare(EXCHANGE, "topic", durable=True)
            except Exception as exc:  # noqa: BLE001 - AMQPError, OSError, AMQPConnectorStackTimeout …
                self.close()
                raise BrokerDown(type(exc).__name__) from exc
        return self.ch

    def publish(self, routing_key: str, body: bytes, *, message_id: str, event_type: str,
                exchange: str = EXCHANGE) -> None:
        """Returns only after the broker confirmed the message (publisher confirm)."""
        try:
            _confirmed_publish(self._channel(), exchange, routing_key, body,
                               _props(message_id, event_type, None))
        except BrokerDown:
            self.close()
            raise
        except OSError as exc:
            self.close()
            raise BrokerDown(type(exc).__name__) from exc

    def close(self) -> None:
        try:
            if self.conn is not None and self.conn.is_open:
                self.conn.close()
        except Exception:  # noqa: BLE001 - closing a broken connection may fail, it is gone anyway
            pass
        self.conn = self.ch = None


@dataclass
class Delivery:
    ch: object
    method: object
    props: object
    body: bytes
    queue: str

    @property
    def redelivered(self) -> bool:
        return bool(getattr(self.method, "redelivered", False))

    def ack(self) -> None:
        self.ch.basic_ack(self.method.delivery_tag)

    def reject(self) -> None:
        """No requeue: the main queue dead-letters it to <queue>.dlq."""
        self.ch.basic_reject(self.method.delivery_tag, requeue=False)

    def retry(self, delay_ms: int) -> None:
        """Copy to <queue>.retry with a per-message expiration (confirmed), then ACK the
        original. A crash between the two leaves a duplicate: the consumer is idempotent."""
        _confirmed_publish(self.ch, "", self.queue + ".retry", self.body,
                           _props(getattr(self.props, "message_id", None) or "-",
                                  getattr(self.props, "type", None), delay_ms))
        self.ack()


class Consumer:
    """Background thread: connect, declare the queue, consume with manual ACK, reconnect with
    a capped backoff after a broker outage. `up` is the readiness probe value."""

    def __init__(self, url: str, queue: str, routing_key: str,
                 handler: Callable[[Delivery], None], *, prefetch: int = 4, name: str = "consumer"):
        self.params = parameters(url)
        self.queue, self.routing_key, self.handler, self.prefetch = queue, routing_key, handler, prefetch
        self.name = name
        self.stop = threading.Event()
        self.up = False
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stop.set()

    def _run(self) -> None:
        pika = _pika()
        backoff = 1.0
        while not self.stop.is_set():
            conn = None
            try:
                conn = pika.BlockingConnection(self.params)
                ch = conn.channel()
                declare_queue(ch, self.queue, self.routing_key)
                ch.basic_qos(prefetch_count=self.prefetch)
                ch.confirm_delivery()  # retry copies are confirmed too
                self.up, backoff = True, 1.0
                log.info("broker_connected", extra={"reason": self.queue})
                for method, props, body in ch.consume(self.queue, inactivity_timeout=1):
                    if self.stop.is_set():
                        break
                    if method is None:
                        continue
                    self.handler(Delivery(ch, method, props, body, self.queue))
            except (pika.exceptions.AMQPError, OSError, BrokerDown, PublishRejected) as exc:
                if self.up:
                    log.error("broker_down", extra={"error_type": type(exc).__name__,
                                                    "reason": self.queue})
                self.up = False
            except Exception:  # noqa: BLE001 - a bug in a handler must not kill the consumer
                log.exception("consumer_failed", extra={"reason": self.queue})
                self.up = False
            finally:
                try:
                    if conn is not None and conn.is_open:
                        conn.close()
                except Exception:  # noqa: BLE001
                    pass
            if not self.stop.is_set():
                time.sleep(backoff)
                backoff = min(backoff * 2, 5.0)
        self.up = False


class OutboxRelay:
    """Background thread: publishes the service's `outbox` rows (transactional outbox).

    The service writes the event row in the same transaction as its own state change; this
    relay sends what is not yet published, in three steps, with NO transaction open while the
    network is used (B7 #8, Codex D5):

        1. claim (short tx):  UPDATE outbox SET claimed_until = now() + lease
                              WHERE event_id IN (SELECT … WHERE published_at IS NULL AND the
                              claim is free or expired … FOR UPDATE SKIP LOCKED) RETURNING …
        2. publish (no tx, relay thread): each row, wait for the broker's confirm; a frozen
                              broker is given up by the publisher heartbeat (~20 s)
        3. mark (short tx):   published_at = now() for the sent rows, last_error for the failed
                              one, claim released for the rest — all conditional on
                              published_at IS NULL AND claim_id = this round's claim (fencing:
                              a relay whose lease expired cannot touch the newer claim, D6)

    Before B7 the publish ran inside one db.run transaction in a DB pool thread: a frozen broker
    kept the transaction "idle in transaction", db.run gave up after 10 s with a false
    database_unavailable, and the relay thread closed the Publisher while the pool thread was
    still publishing on it. A crash after the confirm and before step 3 publishes the same
    event_id again when the lease ends: at-least-once, the consumers deduplicate. A broker
    outage leaves the rows in the service's own database, nothing is lost. Table (identical in
    planner_db and trip_db): outbox(event_id, event_type, routing_key, trip_id, route_version,
    request_id, body jsonb, created_at, published_at, publish_attempts, last_error, claimed_until,
    claim_id).
    """

    def __init__(self, db, url: str, *, interval_s: float = 0.5, batch: int = 20, name: str = "relay",
                 lease_s: float = 60.0):
        self.db, self.url, self.interval_s, self.batch = db, url, interval_s, batch
        self.lease_s = lease_s  # > the longest publish of one round (one frozen publish ~20 s)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.publisher: Publisher | None = None

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.wake.set()

    def nudge(self) -> None:
        """Called after a commit that added a row: publish now instead of at the next tick.
        Only sets an event: other threads never touch the Publisher."""
        self.wake.set()

    def once(self) -> int:
        if self.publisher is None:
            self.publisher = Publisher(self.url)
        pub, limit, lease = self.publisher, self.batch, self.lease_s
        # fencing token of this round: only the holder of the current claim may mark or release
        # (Codex review of e949eae, D6: an expired claim released the claim that replaced it)
        claim_id = uuid.uuid4()

        def claim(conn):
            return conn.execute(
                "UPDATE outbox SET claimed_until = now() + make_interval(secs => %s), claim_id = %s"
                " WHERE event_id IN (SELECT event_id FROM outbox WHERE published_at IS NULL"
                " AND (claimed_until IS NULL OR claimed_until < now())"
                " ORDER BY created_at, event_id LIMIT %s FOR UPDATE SKIP LOCKED)"
                " RETURNING event_id, event_type, routing_key, trip_id, route_version, request_id,"
                " body::text, created_at", (lease, claim_id, limit)).fetchall()

        rows = sorted(self.db.run(claim, timeout_s=5), key=lambda r: (r[7], str(r[0])))
        if not rows:
            return 0
        sent, error, rest = [], None, []
        for i, (event_id, event_type, key, trip_id, version, rid, body, _) in enumerate(rows):
            # the relay thread has no request context: the ids come from the outbox row,
            # on success and on failure alike (B7 #8, Codex D1)
            ids = {"event_id": str(event_id), "trip_id": str(trip_id), "route_version": version,
                   "request_id": str(rid) if rid else "-"}
            try:
                pub.publish(key, body.encode(), message_id=str(event_id), event_type=event_type)
            except Exception as exc:  # noqa: BLE001 - any failure: record it, release the claim
                # (make faults F3c: a non-AMQP connect error escaped and the rows waited a lease)
                error = (event_id, type(exc).__name__, ids)
                rest = [r[0] for r in rows[i + 1:]]
                break
            sent.append(event_id)
            log.info(f"event_published {event_type}", extra=ids)

        def mark(conn):
            if sent:
                conn.execute("UPDATE outbox SET published_at = now(), publish_attempts = publish_attempts + 1,"
                             " last_error = NULL, claimed_until = NULL, claim_id = NULL"
                             " WHERE event_id = ANY(%s) AND published_at IS NULL AND claim_id = %s",
                             (sent, claim_id))
            if error:
                conn.execute("UPDATE outbox SET publish_attempts = publish_attempts + 1, last_error = %s,"
                             " claimed_until = NULL, claim_id = NULL"
                             " WHERE event_id = %s AND published_at IS NULL AND claim_id = %s",
                             (error[1], error[0], claim_id))
            if rest:
                conn.execute("UPDATE outbox SET claimed_until = NULL, claim_id = NULL"
                             " WHERE event_id = ANY(%s) AND published_at IS NULL AND claim_id = %s",
                             (rest, claim_id))

        self.db.run(mark, timeout_s=5)
        if error:
            log.warning("event_not_published", extra={**error[2], "error_type": error[1]})
            raise BrokerDown("publish failed")
        return len(sent)

    def _idle(self, seconds: float) -> None:
        """Wait up to `seconds` or until nudged, servicing the publisher connection meanwhile."""
        end = time.monotonic() + seconds
        while not self.wake.is_set() and not self.stop.is_set():
            left = end - time.monotonic()
            if left <= 0:
                break
            pub = self.publisher
            if pub is not None and pub.connected():
                pub.pump(min(left, 0.25))
            else:
                self.wake.wait(min(left, 0.25))
        self.wake.clear()

    def _run(self) -> None:
        backoff = self.interval_s
        while not self.stop.is_set():
            try:
                sent = self.once()
                backoff = self.interval_s
                if sent >= self.batch:
                    continue  # more rows are waiting
            except Exception as exc:  # noqa: BLE001 - DB 503, broker down: try again later
                if not isinstance(exc, BrokerDown):
                    log.warning("relay_round_failed", extra={"error_type": type(exc).__name__})
                if self.publisher is not None:
                    self.publisher.close()
                backoff = min(max(backoff * 2, 1.0), 5.0)
            self._idle(backoff)
        if self.publisher is not None:
            self.publisher.close()
