-- Soft delete: only deleted_at is set; is_deleted follows. $event_ids is a list.
UPDATE events SET deleted_at = now() AT TIME ZONE 'UTC'
WHERE deleted_at IS NULL AND event_id = ANY(CAST($event_ids AS text[]))
RETURNING event_id
