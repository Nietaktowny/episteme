-- $rows is a list of cards (see AnkiCard); one statement stores them all.
INSERT INTO anki_cards
SELECT
    r.card_id, r.note_id, r.deck_id, r.in_filtered_deck, r.template_ordinal,
    r.created_at, r.modified_at, r.state, r.is_suspended, r.is_buried,
    r.due_position, r.due_date, r.due_at, r.interval_days, r.ease_percent,
    r.reviews, r.lapses, r.flag, r.stability_days, r.difficulty,
    r.desired_retention, r.decay, r.last_review_at
FROM jsonb_populate_recordset(CAST(NULL AS anki_cards), CAST($rows AS JSONB)) AS r
ON CONFLICT (card_id) DO UPDATE SET
    note_id = excluded.note_id,
    deck_id = excluded.deck_id,
    in_filtered_deck = excluded.in_filtered_deck,
    template_ordinal = excluded.template_ordinal,
    created_at = excluded.created_at,
    modified_at = excluded.modified_at,
    state = excluded.state,
    is_suspended = excluded.is_suspended,
    is_buried = excluded.is_buried,
    due_position = excluded.due_position,
    due_date = excluded.due_date,
    due_at = excluded.due_at,
    interval_days = excluded.interval_days,
    ease_percent = excluded.ease_percent,
    reviews = excluded.reviews,
    lapses = excluded.lapses,
    flag = excluded.flag,
    stability_days = excluded.stability_days,
    difficulty = excluded.difficulty,
    desired_retention = excluded.desired_retention,
    decay = excluded.decay,
    last_review_at = excluded.last_review_at
