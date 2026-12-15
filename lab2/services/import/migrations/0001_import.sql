-- import_db, owner role import_svc (ADR 0001). Nothing here is read by other services:
-- the catalog receives stations only through POST /internal/v1/stations/batch.

-- One row per import run. Statuses (import.v1.json):
--   queued → running → succeeded
--                    → delivery_failed  parsed and stored here, catalog did not accept all
--                                       batches; retried with backoff (next_attempt_at)
--                    → failed           download or parsing of the extract failed
-- stage tells a recovered job where to continue: 'fetch' (download + parse) or 'deliver'.
CREATE TABLE import_jobs (
    import_id         uuid PRIMARY KEY,
    region            text NOT NULL CHECK (region ~ '^[a-z-]+$'),
    source            text NOT NULL CHECK (source = 'geofabrik'),
    source_url        text NOT NULL,
    status            text NOT NULL CHECK (status IN
                          ('queued', 'running', 'succeeded', 'delivery_failed', 'failed')),
    stage             text NOT NULL DEFAULT 'fetch' CHECK (stage IN ('fetch', 'deliver')),
    -- X-Request-ID of the POST: the worker logs and calls the catalog with it.
    request_id        uuid NOT NULL,
    -- Origin of the data (filled after the download).
    resolved_url      text NULL,
    source_checksum   text NULL CHECK (source_checksum ~ '^[0-9a-f]{64}$'),
    size_bytes        bigint NULL CHECK (size_bytes >= 0),
    data_timestamp    timestamptz NULL,
    data_version      text NULL,
    license           text NOT NULL,
    attribution       text NOT NULL,
    test_data         boolean NOT NULL,
    -- Statistics of the run.
    seen              integer NOT NULL DEFAULT 0 CHECK (seen >= 0),
    created           integer NOT NULL DEFAULT 0 CHECK (created >= 0),
    updated           integer NOT NULL DEFAULT 0 CHECK (updated >= 0),
    unchanged         integer NOT NULL DEFAULT 0 CHECK (unchanged >= 0),
    invalid           integer NOT NULL DEFAULT 0 CHECK (invalid >= 0),
    fuel_inferred     integer NOT NULL DEFAULT 0 CHECK (fuel_inferred >= 0),
    deleted           integer NOT NULL DEFAULT 0 CHECK (deleted >= 0),
    delivered         integer NOT NULL DEFAULT 0 CHECK (delivered >= 0),
    invalid_reasons   jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- Delivery to the catalog.
    delivery_attempts integer NOT NULL DEFAULT 0 CHECK (delivery_attempts >= 0),
    next_attempt_at   timestamptz NULL,
    -- A running job belongs to the worker until lease_until; an expired lease means the
    -- worker died and the job is picked up again from its stage.
    lease_until       timestamptz NULL,
    last_error_code   text NULL,
    last_error_message text NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    started_at        timestamptz NULL,
    finished_at       timestamptz NULL,
    CONSTRAINT import_jobs_error_pair CHECK ((last_error_code IS NULL) = (last_error_message IS NULL))
);

-- At most one job per region is queued or running: 409 import_in_progress for a second one,
-- and two workers can never deliver the same region at the same time.
CREATE UNIQUE INDEX import_jobs_one_active_per_region ON import_jobs (region)
    WHERE status IN ('queued', 'running');
CREATE INDEX import_jobs_todo ON import_jobs (created_at)
    WHERE status IN ('queued', 'running', 'delivery_failed');

-- The import's own copy of the normalised stations, keyed like OSM: (osm_type, osm_id).
-- Every delivery sends the live rows of a region from here, so a retry after a catalog
-- outage needs neither the extract nor a new download.
CREATE TABLE stations (
    osm_type          text NOT NULL CHECK (osm_type IN ('node', 'way', 'relation')),
    osm_id            bigint NOT NULL CHECK (osm_id >= 1),
    region            text NOT NULL,
    payload           jsonb NOT NULL,   -- catalog batch item (catalog.v1.json)
    payload_sha256    text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    -- Absent from the latest extract of its region: sent to the catalog as a delete until
    -- the catalog confirms it (delete_delivered).
    deleted           boolean NOT NULL DEFAULT false,
    delete_delivered  boolean NOT NULL DEFAULT false,
    first_import_id   uuid NOT NULL,
    last_import_id    uuid NOT NULL,
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (osm_type, osm_id)
);
CREATE INDEX stations_region_idx ON stations (region, deleted);
