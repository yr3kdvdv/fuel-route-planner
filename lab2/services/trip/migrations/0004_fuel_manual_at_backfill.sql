-- trip_db (B6, #7, review of 0f06156 D10): trips written before 0003 have fuel_manual_at NULL,
-- so a late manual correction could override a newer one after the upgrade. The moment is
-- restored from the trip's own journal: the newest recorded_at of a point that carried
-- fuel_l_manual. Late corrections that were ignored are older than that or than the last
-- accepted point, so taking the newest is safe. Rows already set by the code are kept.
UPDATE trips t SET fuel_manual_at = m.at
  FROM (SELECT trip_id, max(recorded_at) AS at FROM positions
         WHERE fuel_l_manual IS NOT NULL GROUP BY trip_id) m
 WHERE t.trip_id = m.trip_id AND t.fuel_manual_at IS NULL;
