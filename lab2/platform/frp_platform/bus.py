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


def parameters(url: str):
    pika = _pika()
    params = pika.URLParameters(url)
    params.heartbeat = 30
    params.blocked_connection_timeout = 10
    params.socket_timeout = 5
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
    """One connection per thread (pika connections are not thread-safe), confirm mode."""

    def __init__(self, url: str):
        self.params = parameters(url)
        self.conn = None
        self.ch = None

    def _channel(self):
        pika = _pika()
        if self.conn is None or not self.conn.is_open or self.ch is None or not self.ch.is_open:
            self.close()
            try:
                self.conn = pika.BlockingConnection(self.params)
                self.ch = self.conn.channel()
                self.ch.confirm_delivery()
                self.ch.exchange_declare(EXCHANGE, "topic", durable=True)
            except pika.exceptions.AMQPError as exc:
                self.close()
                raise BrokerDown(type(exc).__name__) from exc
            except OSError as exc:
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
    relay sends what is not yet published:

        BEGIN; SELECT … FROM outbox WHERE published_at IS NULL … FOR UPDATE SKIP LOCKED;
        publish each row and wait for the broker's confirm; UPDATE published_at; COMMIT

    A crash after the confirm and before COMMIT publishes the same event_id again on the next
    round: at-least-once, the consumers deduplicate. A broker outage leaves the rows in the
    service's own database, nothing is lost. Table (identical in planner_db and trip_db):
    outbox(event_id, event_type, routing_key, trip_id, route_version, request_id, body jsonb,
    created_at, published_at, publish_attempts, last_error).
    """

    def __init__(self, db, url: str, *, interval_s: float = 0.5, batch: int = 20, name: str = "relay"):
        self.db, self.url, self.interval_s, self.batch = db, url, interval_s, batch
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
        """Called after a commit that added a row: publish now instead of at the next tick."""
        self.wake.set()

    def once(self) -> int:
        if self.publisher is None:
            self.publisher = Publisher(self.url)
        pub, limit = self.publisher, self.batch

        def work(conn):
            rows = conn.execute(
                "SELECT event_id, event_type, routing_key, trip_id, route_version, request_id,"
                " body::text FROM outbox WHERE published_at IS NULL"
                " ORDER BY created_at, event_id LIMIT %s FOR UPDATE SKIP LOCKED", (limit,)).fetchall()
            sent, error = [], None
            for event_id, event_type, key, trip_id, version, rid, body in rows:
                # the relay thread has no request context: the ids come from the outbox row,
                # on success and on failure alike (B7 #8, Codex D1)
                ids = {"event_id": str(event_id), "trip_id": str(trip_id), "route_version": version,
                       "request_id": str(rid) if rid else "-"}
                try:
                    pub.publish(key, body.encode(), message_id=str(event_id), event_type=event_type)
                except (BrokerDown, PublishRejected) as exc:
                    error = (event_id, type(exc).__name__, ids)
                    break
                sent.append(event_id)
                log.info(f"event_published {event_type}", extra=ids)
            if sent:
                conn.execute("UPDATE outbox SET published_at = now(), publish_attempts ="
                             " publish_attempts + 1, last_error = NULL WHERE event_id = ANY(%s)",
                             (sent,))
            if error:
                conn.execute("UPDATE outbox SET publish_attempts = publish_attempts + 1,"
                             " last_error = %s WHERE event_id = %s", (error[1], error[0]))
                log.warning("event_not_published", extra={**error[2], "error_type": error[1]})
            return len(sent), error is not None

        sent, failed = self.db.run(work, timeout_s=10)
        if failed:
            raise BrokerDown("publish failed")
        return sent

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
            self.wake.wait(backoff)
            self.wake.clear()
        if self.publisher is not None:
            self.publisher.close()
