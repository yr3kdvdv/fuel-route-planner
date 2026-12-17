-- trip_db, owner role trip_svc (B6, #7). Only trip reads and writes it (ADR 0001).
--
-- trips             one row per trip: status, route_version, the route geometry and station
--                   offsets of the last applied plan, counters of the GPS rules, the pending
--                   recalculation and the fuel estimate base.
-- positions         every GPS point as received (accepted, noise), keyed by (trip_id, seq):
--                   a repeated seq is answered from here and changes nothing.
-- outbox            StopMissed.v1 written in the same transaction as route_version + 1;
--                   the relay publishes it with publisher confirms (frp_platform.bus).
-- inbox             PlanReady.v1 event_ids already handled (applied or ignored).
-- plan_applications at most one applied plan per (trip_id, route_version): the second guard
--                   behind the conditional UPDATE … WHERE status='replanning' AND route_version=$v.
CREATE TABLE trips (
    trip_id             uuid PRIMARY KEY,
    owner_sub           text NOT NULL CHECK (char_length(owner_sub) BETWEEN 1 AND 255),
    status              text NOT NULL CHECK (status IN ('active', 'replanning', 'awaiting_selection',
                            'no_suitable_stations', 'replan_failed', 'off_route', 'completed')),
    route_version       integer NOT NULL CHECK (route_version >= 1),
    plan_id             uuid NOT NULL,
    plan_status         text NOT NULL CHECK (plan_status IN ('reachable_without_stop', 'stop_required',
                            'no_suitable_stations')),
    selected_station_id text NULL,
    missed_station_id   text NULL,
    watch_station_id    text NULL,
    applied_event_id    uuid NULL,
    -- geometry of the last applied plan: {"coordinates": [[lon, lat], …], "distance_m": …}
    route               jsonb NOT NULL,
    -- stations of the last applied plan: [{station_id, offset_m, candidate, location|null}]
    stations            jsonb NOT NULL,
    -- the candidates as the driver sees them (Trip.candidates without status logic)
    candidates          jsonb NOT NULL,
    constraints         jsonb NOT NULL,
    destination         jsonb NOT NULL,
    fuel_base_l         double precision NOT NULL CHECK (fuel_base_l >= 0),
    fuel_base_along_m   double precision NOT NULL DEFAULT 0,
    fuel_source         text NOT NULL DEFAULT 'estimated' CHECK (fuel_source IN ('estimated', 'manual')),
    last_position       jsonb NULL,
    miss_counter        integer NOT NULL DEFAULT 0,
    off_counter         integer NOT NULL DEFAULT 0,
    visited_station_id  text NULL,
    behind_station_ids  jsonb NOT NULL DEFAULT '[]',
    pending_since       timestamptz NULL,
    pending_event_id    uuid NULL,
    no_suitable_reason  jsonb NULL,
    last_error          jsonb NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CHECK ((status = 'replanning') = (pending_since IS NOT NULL AND pending_event_id IS NOT NULL))
);
CREATE INDEX trips_owner_idx ON trips (owner_sub, created_at DESC);
CREATE INDEX trips_pending_idx ON trips (pending_since) WHERE status = 'replanning';

CREATE TABLE positions (
    trip_id        uuid NOT NULL REFERENCES trips (trip_id),
    seq            bigint NOT NULL CHECK (seq >= 0),
    lat            double precision NOT NULL,
    lon            double precision NOT NULL,
    accuracy_m     double precision NOT NULL,
    recorded_at    timestamptz NOT NULL,
    result         text NOT NULL CHECK (result IN ('accepted', 'noise')),
    noise_reason   text NULL,
    along_m        double precision NOT NULL,
    cross_track_m  double precision NOT NULL,
    fuel_l_manual  double precision NULL,
    route_version  integer NOT NULL,
    request_id     uuid NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trip_id, seq)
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
    UNIQUE (trip_id, route_version, event_type)
);
CREATE INDEX outbox_unpublished_idx ON outbox (created_at) WHERE published_at IS NULL;

CREATE TABLE inbox (
    event_id      uuid PRIMARY KEY,
    event_type    text NOT NULL,
    trip_id       uuid NOT NULL,
    route_version integer NOT NULL,
    outcome       text NOT NULL CHECK (outcome IN ('applied', 'stale_plan_ready', 'duplicate_plan_ready',
                                                  'unknown_trip')),
    received_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE plan_applications (
    trip_id       uuid NOT NULL REFERENCES trips (trip_id),
    route_version integer NOT NULL,
    event_id      uuid NOT NULL UNIQUE,
    plan_id       uuid NULL,
    plan_ready_status text NOT NULL CHECK (plan_ready_status IN ('ready', 'no_suitable_stations', 'failed')),
    applied_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trip_id, route_version)
);
