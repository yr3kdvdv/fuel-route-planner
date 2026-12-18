-- planner_db (B7, #8, Codex D5): the outbox relay claims rows with a lease in a short transaction and
-- publishes with no transaction open. claimed_until NULL or in the past = free to claim; a relay
-- that died mid-publish loses its claim when the lease ends and the row is published again
-- (at-least-once; consumers deduplicate by event_id / key).
ALTER TABLE outbox ADD COLUMN claimed_until timestamptz NULL;
