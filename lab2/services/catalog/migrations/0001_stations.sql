-- catalog_db, owner role catalog_svc (ADR 0001). PostGIS is created by the init script
-- as superuser; catalog_svc cannot create it, so fail early with a clear message.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'postgis') THEN
        RAISE EXCEPTION 'PostGIS is not installed in catalog_db (expected from initdb)';
    END IF;
END $$;

-- One row per OSM object. The source key is the pair (osm_type, osm_id): node/42 and
-- way/42 are different stations. station_id is derived from that key ("st-node-42"), so
-- it stays the same when the import delivers the station again.
CREATE TABLE stations (
    station_id      text PRIMARY KEY CHECK (station_id ~ '^st-[a-z0-9.-]+$'),
    osm_type        text NOT NULL CHECK (osm_type IN ('node', 'way', 'relation')),
    osm_id          bigint NOT NULL CHECK (osm_id >= 1),
    name            text NOT NULL,
    brand           text NULL,
    -- WGS 84 degrees exactly as delivered; geom is derived from them (lon first).
    lat             double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lon             double precision NOT NULL CHECK (lon BETWEEN -180 AND 180),
    geom            geometry(Point, 4326) GENERATED ALWAYS AS
                        (ST_SetSRID(ST_MakePoint(lon, lat), 4326)) STORED,
    -- Sorted, without duplicates (normalised by the service): order is not a change.
    fuel_types      text[] NOT NULL CHECK (cardinality(fuel_types) >= 1 AND fuel_types
                        <@ ARRAY['petrol', 'diesel', 'lpg', 'cng', 'electric']),
    opening_hours   text NULL,
    timezone        text NOT NULL CHECK (timezone <> ''),
    last_import_id  uuid NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT stations_source_key UNIQUE (osm_type, osm_id),
    CONSTRAINT stations_id_matches_key CHECK (station_id = 'st-' || osm_type || '-' || osm_id)
);

-- bbox: planar GiST on geometry (degrees). Radius and corridor: GiST on the geography
-- expression, so ST_DWithin(geom::geography, ..., metres) uses an index.
CREATE INDEX stations_geom_gist ON stations USING gist (geom);
CREATE INDEX stations_geog_gist ON stations USING gist ((geom::geography));
CREATE INDEX stations_fuel_gin ON stations USING gin (fuel_types);
CREATE INDEX stations_brand_lower_idx ON stations (lower(brand));
