-- planner_db, owner role planner_svc (B5, #6). Only planner reads and writes it.
-- One row per calculated plan. `body` is the InternalPlan of the contract (Plan + route
-- geometry, constraints, destination); GET /v1/plans/{id} strips the internal part.
-- The plan is written once and never changed: a new calculation is a new plan_id.
-- B6 (#7) adds the recalculation key (trip_id, route_version, 'StopMissed') and the outbox.
CREATE TABLE plans (
    plan_id     uuid PRIMARY KEY,
    owner_sub   text NOT NULL CHECK (char_length(owner_sub) BETWEEN 1 AND 255),
    status      text NOT NULL CHECK (status IN ('reachable_without_stop', 'stop_required',
                                                'no_suitable_stations')),
    request_id  uuid NULL,
    created_at  timestamptz NOT NULL,
    body        jsonb NOT NULL
);
CREATE INDEX plans_owner_idx ON plans (owner_sub, created_at DESC);
