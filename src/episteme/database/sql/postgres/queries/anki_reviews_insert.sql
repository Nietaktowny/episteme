-- $rows is a list of history entries (see AnkiReview); one statement stores them all.
INSERT INTO anki_reviews
SELECT
    r.review_id, r.card_id, r.reviewed_at, r.review_day, r.rating,
    r.kind, r.interval_days, r.previous_interval_days, r.duration_seconds
FROM jsonb_populate_recordset(CAST(NULL AS anki_reviews), CAST($rows AS JSONB)) AS r
