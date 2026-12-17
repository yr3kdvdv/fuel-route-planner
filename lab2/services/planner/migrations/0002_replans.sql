-- planner_db (B6, #7): recalculation after a missed stop (ADR 0002, architecture.md section 3).
--
-- plan_requests  one row per business fact "recalculate route_version N of trip T after a
--                miss": UNIQUE (trip_id, route_version, event_type) with event_type =
--                'StopMissed' WITHOUT the version suffix, so StopMissed.v1 and a future .v2 of
--                the same miss share one row. tx1 claims it with a lease (attempt + 1, only when
--                the previous lease expired, never above 3); tx2 stores the result fenced by
--                attempt = my attempt, together with the plan and the PlanReady outbox row.
-- outbox         PlanReady.v1, at most one per (trip_id, route_version); the relay publishes it
--                with publisher confirms. A redelivered StopMissed whose key is final resets
--                published_at: the SAME event_id goes out again, nothing is recalculated.
CREATE TABLE plan_requests (
    trip_id           uuid NOT NULL,
    route_version     integer NOT NULL CHECK (route_version >= 1),
    event_type        text NOT NULL CHECK (event_type = 'StopMissed'),
    status            text NOT NULL CHECK (status IN ('processing', 'ready', 'no_suitable_stations', 'failed')),
    attempt           integer NOT NULL CHECK (attempt BETWEEN 1 AND 3),
    lease_until       timestamptz NOT NULL,
    source_event_id   uuid NOT NULL,
    owner_sub         text NOT NULL,
    request_id        uuid NULL,
    plan_id           uuid NULL REFERENCES plans (plan_id),
    reason            text NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trip_id, route_version, event_type)
);

CREATE TABLE outbox (
    event_id         uuid PRIMARY KEY,
    event_type       text NOT NULL,
    routing_key      text NOT NULL,
    trip_id          uuid NOT NULL,
    route_version    integer NOT NULL,
    request_id       uuid NULL,
    body             jsonb NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    published_at     timestamptz NULL,
    publish_attempts integer NOT NULL DEFAULT 0,
    last_error       text NULL,
    UNIQUE (trip_id, route_version)
);
CREATE INDEX outbox_unpublished_idx ON outbox (created_at) WHERE published_at IS NULL;
