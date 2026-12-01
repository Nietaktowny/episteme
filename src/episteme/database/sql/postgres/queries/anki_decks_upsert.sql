-- $rows is a list of decks (see AnkiDeck); one statement stores them all.
INSERT INTO anki_decks
SELECT
    r.deck_id, r.name, r.parent_name, r.is_filtered, r.options_id,
    r.new_limit, r.review_limit, r.desired_retention
FROM jsonb_populate_recordset(CAST(NULL AS anki_decks), CAST($rows AS JSONB)) AS r
ON CONFLICT (deck_id) DO UPDATE SET
    name = excluded.name,
    parent_name = excluded.parent_name,
    is_filtered = excluded.is_filtered,
    options_id = excluded.options_id,
    new_limit = excluded.new_limit,
    review_limit = excluded.review_limit,
    desired_retention = excluded.desired_retention
