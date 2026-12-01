DELETE FROM anki_deck_options WHERE options_id = ANY(CAST($ids AS bigint[]))
