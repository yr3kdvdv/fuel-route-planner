-- B3 (#4): catalogue of modifications (make, model, year, engine) with passport data.
-- One row per model year. model_id is derived from the natural key, so the same
-- modification has the same id on every fresh install (md5 → uuid, lower-case hex).
-- Figures are an educational approximation of the manufacturers' combined (WLTP/NEDC)
-- consumption and tank size: the driver checks them and corrects the profile if needed.
CREATE TABLE vehicle_models (
    model_id                uuid PRIMARY KEY,
    make                    text NOT NULL CHECK (char_length(make) BETWEEN 1 AND 40),
    model                   text NOT NULL CHECK (char_length(model) BETWEEN 1 AND 40),
    year                    integer NOT NULL CHECK (year BETWEEN 1950 AND 2100),
    engine                  text NOT NULL CHECK (char_length(engine) BETWEEN 1 AND 40),
    fuel_type               text NOT NULL CHECK (fuel_type IN ('petrol', 'diesel', 'lpg', 'cng', 'electric')),
    tank_l                  numeric NOT NULL CHECK (tank_l > 0 AND tank_l <= 500),
    consumption_l_per_100km numeric NOT NULL CHECK (consumption_l_per_100km > 0 AND consumption_l_per_100km <= 100),
    UNIQUE (make, model, year, engine)
);
CREATE INDEX vehicle_models_lookup_idx ON vehicle_models (lower(make), lower(model), year);

INSERT INTO vehicle_models (model_id, make, model, year, engine, fuel_type, tank_l, consumption_l_per_100km)
SELECT md5(m.make || '|' || m.model || '|' || y || '|' || m.engine)::uuid,
       m.make, m.model, y, m.engine, m.fuel_type, m.tank_l, m.consumption
FROM (VALUES
    ('Dacia',      'Logan',   2017, 2020, '1.0 SCe 73',      'petrol', 50, 5.8),
    ('Dacia',      'Logan',   2017, 2020, '1.5 dCi 90',      'diesel', 50, 4.6),
    ('Dacia',      'Logan',   2021, 2024, '1.0 TCe 90',      'petrol', 50, 5.6),
    ('Dacia',      'Duster',  2018, 2023, '1.3 TCe 130',     'petrol', 50, 6.3),
    ('Dacia',      'Duster',  2018, 2023, '1.5 Blue dCi 115', 'diesel', 50, 5.1),
    ('Renault',    'Clio',    2019, 2023, '1.0 TCe 90',      'petrol', 42, 5.4),
    ('Skoda',      'Octavia', 2020, 2024, '1.5 TSI 150',     'petrol', 45, 5.8),
    ('Skoda',      'Octavia', 2020, 2024, '2.0 TDI 150',     'diesel', 45, 4.7),
    ('Volkswagen', 'Golf',    2020, 2024, '1.5 TSI 130',     'petrol', 50, 5.7),
    ('Volkswagen', 'Golf',    2020, 2024, '2.0 TDI 115',     'diesel', 50, 4.6),
    ('Toyota',     'Corolla', 2019, 2024, '1.8 Hybrid',      'petrol', 43, 4.6)
) AS m(make, model, year_from, year_to, engine, fuel_type, tank_l, consumption)
CROSS JOIN LATERAL generate_series(m.year_from, m.year_to) AS y;

-- A profile created from the catalogue keeps a reference to its modification.
ALTER TABLE vehicles
    ADD CONSTRAINT vehicles_model_fk FOREIGN KEY (model_id) REFERENCES vehicle_models (model_id);
