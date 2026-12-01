DELETE FROM anki_cards WHERE card_id = ANY(CAST($ids AS bigint[]))
