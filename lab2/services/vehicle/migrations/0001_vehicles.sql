-- vehicle_db, owner role vehicle_svc. B1 skeleton: manual profiles only.
-- B3 adds the model catalogue (vehicle_models) and model_id references.
CREATE TABLE vehicles (
    vehicle_id              uuid PRIMARY KEY,
    owner_sub               text NOT NULL,
    model_id                uuid NULL,
    label                   text NULL CHECK (char_length(label) <= 80),
    source                  text NOT NULL CHECK (source IN ('catalog', 'manual', 'catalog_edited')),
    fuel_type               text NOT NULL CHECK (fuel_type IN ('petrol', 'diesel', 'lpg', 'cng', 'electric')),
    tank_l                  numeric NOT NULL CHECK (tank_l > 0 AND tank_l <= 500),
    consumption_l_per_100km numeric NOT NULL CHECK (consumption_l_per_100km > 0 AND consumption_l_per_100km <= 100),
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX vehicles_owner_idx ON vehicles (owner_sub);
