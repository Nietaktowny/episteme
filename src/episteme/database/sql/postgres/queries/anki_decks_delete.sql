DELETE FROM anki_decks WHERE deck_id = ANY(CAST($ids AS bigint[]))
