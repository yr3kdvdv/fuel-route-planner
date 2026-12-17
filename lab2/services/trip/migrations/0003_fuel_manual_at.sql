-- trip_db (B6, #7, review of 75da5ee D9): when the manual fuel base was given (recorded_at of its
-- point). A correction from an older point (late delivery) is kept in positions but not applied.
ALTER TABLE trips ADD COLUMN fuel_manual_at timestamptz NULL;
