-- Every parameter may be NULL to leave that filter out. Soft-deleted events are left out unless $include_deleted.
SELECT
    event_id, system, category, event_type, event_version, rule_id, entity_id, occurred_at, inserted_at,
    occurred_date, run_id, producer, dedupe_key, deleted_at, is_deleted, CAST(payload AS TEXT) AS payload
FROM events
WHERE (CAST($event_type AS TEXT) IS NULL OR event_type = CAST($event_type AS TEXT))
  AND (CAST($entity_id AS TEXT) IS NULL OR entity_id = CAST($entity_id AS TEXT))
  AND (CAST($system AS TEXT) IS NULL OR system = CAST($system AS TEXT))
  AND (CAST($category AS TEXT) IS NULL OR category = CAST($category AS TEXT))
  AND (CAST($run_id AS TEXT) IS NULL OR run_id = CAST($run_id AS TEXT))
  AND (CAST($include_deleted AS BOOLEAN) OR NOT is_deleted)
ORDER BY occurred_at, event_id
