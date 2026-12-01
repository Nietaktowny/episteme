DELETE FROM anki_notes WHERE note_id = ANY(CAST($ids AS bigint[]))
