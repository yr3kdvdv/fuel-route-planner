-- trip_db (B6, #7, review of d8e395c D4): the answer given to each GPS point is kept, so a
-- repeated seq returns the earlier result (status and body) and changes nothing (rest.md).
ALTER TABLE positions ADD COLUMN response_status integer NULL CHECK (response_status IN (200, 202));
ALTER TABLE positions ADD COLUMN response jsonb NULL;
