-- How Anki areas grow: cards removed, moved and held, notes edited; Evergreen notes waiting to be ankified; and
-- knowledge written beside cards made. See docs/metrics.md and docs/gold.md. May run again for a second Episteme schema
-- in the same database.

-- The tags that class a note: its domains, topics and whether it is tagged as generated.
CREATE OR REPLACE FUNCTION silver.class_tags(tags text[]) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
    SELECT COALESCE(array_agg(DISTINCT lower(t) ORDER BY lower(t)), '{}')
    FROM unnest(tags) AS t
    WHERE lower(t) LIKE 'domain::_%' OR lower(t) LIKE 'topic::_%' OR lower(t) = 'auto_generated'
$$;

-- The values of the tags with a prefix, among classing tags; one empty value if there are none. Views split by these
-- rather than by a function over the tables: the readers of gold may not read silver themselves.
CREATE OR REPLACE FUNCTION silver.tag_values(tags text[], prefix text) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
    SELECT COALESCE(NULLIF(array_agg(substr(t, length(prefix) + 1)) FILTER (WHERE starts_with(t, prefix)), '{}'),
                    ARRAY[NULL]::text[])
    FROM unnest(tags) AS t
$$;

-- At most one row: the first copy of the collection silver took in, which only describes what was there.
CREATE OR REPLACE VIEW silver.anki_watched AS
SELECT min(l.ingestion_id) AS baseline_ingestion,
       silver.anki_day(min(f.observed_at), max(c.rollover_hour)) AS first_day,
       silver.anki_day(max(f.observed_at), max(c.rollover_hour)) AS last_day
FROM silver.load_step l
JOIN silver.fact_ingestion f ON f.ingestion_id = l.ingestion_id AND NOT f.is_deleted
CROSS JOIN silver.anki_collection_current c
WHERE l.subject = 'anki' AND NOT l.is_deleted
HAVING count(*) > 0;

-- Cards that were there, appeared, went or changed their deck or classing tags, counted by what they were and became.
CREATE OR REPLACE VIEW silver.anki_card_flow AS
WITH card_version AS (
    SELECT card_key, ingestion_id, anki_note_key, deck_key, NOT (is_deleted OR is_inferred) AS is_held,
           lag(ingestion_id) OVER w AS before_ingestion, lag(anki_note_key) OVER w AS before_note,
           lag(deck_key) OVER w AS before_deck, lag(NOT (is_deleted OR is_inferred)) OVER w AS before_held,
           lead(ingestion_id) OVER w AS next_ingestion
    FROM silver.dim_card WHERE card_key > 0
    WINDOW w AS (PARTITION BY card_key ORDER BY ingestion_id)
), note_version AS (
    SELECT anki_note_key, ingestion_id, tags, lag(tags) OVER w AS before_tags, lead(ingestion_id) OVER w AS next_ingestion
    FROM (SELECT anki_note_key, ingestion_id, silver.class_tags(tags) AS tags
          FROM silver.dim_anki_note WHERE anki_note_key > 0) classed
    WINDOW w AS (PARTITION BY anki_note_key ORDER BY ingestion_id)
), changed AS (
    SELECT v.card_key, v.ingestion_id
    FROM card_version v CROSS JOIN silver.anki_watched w
    WHERE v.ingestion_id > w.baseline_ingestion
      AND (v.before_ingestion IS NULL
           OR ROW(v.anki_note_key, v.deck_key, v.is_held) IS DISTINCT FROM ROW(v.before_note, v.before_deck, v.before_held))
    UNION
    SELECT k.card_key, n.ingestion_id
    FROM note_version n CROSS JOIN silver.anki_watched w
    JOIN silver.card_current k ON k.anki_note_key = n.anki_note_key AND k.card_key > 0
    WHERE n.ingestion_id > w.baseline_ingestion AND n.before_tags IS NOT NULL AND n.tags <> n.before_tags
), compared AS (
    SELECT x.card_key, x.ingestion_id,
           COALESCE(was.is_held, false) AS was_held, was.deck_key AS from_deck, was_note.tags AS from_tags,
           COALESCE(now.is_held, false) AS is_held, now.deck_key AS to_deck, now_note.tags AS to_tags
    FROM changed x
    -- A version holds from its ingestion until the next: joined by key, rather than searched for once per change.
    LEFT JOIN card_version was ON was.card_key = x.card_key AND was.ingestion_id < x.ingestion_id
        AND (was.next_ingestion IS NULL OR was.next_ingestion >= x.ingestion_id)
    LEFT JOIN card_version now ON now.card_key = x.card_key AND now.ingestion_id <= x.ingestion_id
        AND (now.next_ingestion IS NULL OR now.next_ingestion > x.ingestion_id)
    LEFT JOIN note_version was_note ON was_note.anki_note_key = was.anki_note_key
        AND was_note.ingestion_id < x.ingestion_id
        AND (was_note.next_ingestion IS NULL OR was_note.next_ingestion >= x.ingestion_id)
    LEFT JOIN note_version now_note ON now_note.anki_note_key = now.anki_note_key
        AND now_note.ingestion_id <= x.ingestion_id
        AND (now_note.next_ingestion IS NULL OR now_note.next_ingestion > x.ingestion_id)
), flows AS (
    SELECT w.baseline_ingestion AS ingestion_id, 'baseline'::text AS flow, NULL::bigint AS from_deck,
           NULL::text[] AS from_tags, v.deck_key AS to_deck, COALESCE(n.tags, '{}') AS to_tags
    FROM silver.anki_watched w
    JOIN card_version v ON v.ingestion_id = w.baseline_ingestion AND v.is_held
    LEFT JOIN note_version n ON n.anki_note_key = v.anki_note_key AND n.ingestion_id = w.baseline_ingestion
    UNION ALL
    SELECT ingestion_id,
           CASE WHEN NOT was_held THEN 'added' WHEN NOT is_held THEN 'removed' ELSE 'moved' END,
           from_deck, CASE WHEN was_held THEN COALESCE(from_tags, '{}') END,
           to_deck, CASE WHEN is_held THEN COALESCE(to_tags, '{}') END
    FROM compared
    WHERE (was_held <> is_held)
       OR (was_held AND is_held AND (from_deck IS DISTINCT FROM to_deck
           OR array_remove(COALESCE(from_tags, '{}'), 'auto_generated')
              <> array_remove(COALESCE(to_tags, '{}'), 'auto_generated')))
)
SELECT silver.anki_day(i.observed_at, o.rollover_hour) AS date_day, f.flow, f.from_deck, f.from_tags, f.to_deck,
       f.to_tags, count(*) AS cards
FROM flows f
JOIN silver.fact_ingestion i ON i.ingestion_id = f.ingestion_id AND NOT i.is_deleted
CROSS JOIN silver.anki_collection_current o
GROUP BY 1, f.flow, f.from_deck, f.from_tags, f.to_deck, f.to_tags;
COMMENT ON VIEW silver.anki_card_flow IS
    'Cards by the day Episteme saw them there first (baseline), added, removed or moved: deck and classing tags before and after.';

CREATE OR REPLACE VIEW gold.anki_observed_day AS
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       CASE WHEN d.date_day IN (w.first_day, w.last_day) THEN 'partial' ELSE 'covered' END AS coverage
FROM silver.anki_watched w JOIN silver.dim_date d ON d.date_day BETWEEN w.first_day AND w.last_day;
COMMENT ON VIEW gold.anki_observed_day IS 'One row per day from the first to the latest copy of the collection.';

CREATE OR REPLACE VIEW gold.anki_cards_removed_daily AS
WITH removed AS (
    SELECT f.date_day, CASE WHEN sub.code IS NULL THEN 'Unknown' ELSE COALESCE(map.subject_group_label, 'Ungrouped') END AS subject_group_label, COALESCE(map.subject_label, silver.words(sub.code), 'Unknown') AS subject_label, COALESCE(silver.words(top.code), 'Unknown') AS topic_label, COALESCE(dk.deck_label, 'Unknown') AS deck_label, COALESCE(dk.root_deck_label, 'Unknown') AS root_deck_label, CASE WHEN 'auto_generated' = ANY(f.from_tags) THEN 'Tagged as generated' ELSE 'Not tagged as generated' END AS origin_label,
           sum(f.cards * 1.0 / (cardinality(silver.tag_values(f.from_tags, 'domain::')) * cardinality(silver.tag_values(f.from_tags, 'topic::')))) AS cards_removed
    FROM silver.anki_card_flow f
    CROSS JOIN LATERAL unnest(silver.tag_values(f.from_tags, 'domain::')) AS sub (code)
    CROSS JOIN LATERAL unnest(silver.tag_values(f.from_tags, 'topic::')) AS top (code)
    LEFT JOIN silver.subject_current map ON map.subject_code = sub.code AND NOT map.is_deleted
    LEFT JOIN silver.deck_current dk ON dk.deck_key = f.from_deck
    WHERE f.flow = 'removed'
    GROUP BY f.date_day, 2, 3, 4, 5, 6, 7
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       r.subject_group_label, r.subject_label, r.topic_label, r.deck_label, r.root_deck_label, r.origin_label,
       r.cards_removed,
       d.coverage, 'anki.cards_removed.daily'::text AS metric_code, 1 AS metric_version
FROM removed r JOIN gold.anki_observed_day d ON d.day = r.date_day;
COMMENT ON VIEW gold.anki_cards_removed_daily IS 'anki.cards_removed.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_cards_moved_daily AS
WITH moved AS (
    SELECT f.date_day,
           CASE WHEN f.from_deck IS NOT DISTINCT FROM f.to_deck THEN 'Subject or topic'
                WHEN array_remove(f.from_tags, 'auto_generated') = array_remove(f.to_tags, 'auto_generated') THEN 'Deck'
                ELSE 'Deck, and subject or topic' END AS changed_label,
           CASE WHEN asub.code IS NULL THEN 'Unknown' ELSE COALESCE(amap.subject_group_label, 'Ungrouped') END AS from_subject_group_label, COALESCE(amap.subject_label, silver.words(asub.code), 'Unknown') AS from_subject_label, COALESCE(silver.words(atop.code), 'Unknown') AS from_topic_label, COALESCE(adk.deck_label, 'Unknown') AS from_deck_label,
           CASE WHEN bsub.code IS NULL THEN 'Unknown' ELSE COALESCE(bmap.subject_group_label, 'Ungrouped') END AS to_subject_group_label, COALESCE(bmap.subject_label, silver.words(bsub.code), 'Unknown') AS to_subject_label, COALESCE(silver.words(btop.code), 'Unknown') AS to_topic_label, COALESCE(bdk.deck_label, 'Unknown') AS to_deck_label,
           sum(f.cards * 1.0 / (cardinality(silver.tag_values(f.from_tags, 'domain::')) * cardinality(silver.tag_values(f.from_tags, 'topic::'))) * 1.0 / (cardinality(silver.tag_values(f.to_tags, 'domain::')) * cardinality(silver.tag_values(f.to_tags, 'topic::')))) AS cards_moved
    FROM silver.anki_card_flow f
    CROSS JOIN LATERAL unnest(silver.tag_values(f.from_tags, 'domain::')) AS asub (code)
    CROSS JOIN LATERAL unnest(silver.tag_values(f.from_tags, 'topic::')) AS atop (code)
    LEFT JOIN silver.subject_current amap ON amap.subject_code = asub.code AND NOT amap.is_deleted
    LEFT JOIN silver.deck_current adk ON adk.deck_key = f.from_deck
    CROSS JOIN LATERAL unnest(silver.tag_values(f.to_tags, 'domain::')) AS bsub (code)
    CROSS JOIN LATERAL unnest(silver.tag_values(f.to_tags, 'topic::')) AS btop (code)
    LEFT JOIN silver.subject_current bmap ON bmap.subject_code = bsub.code AND NOT bmap.is_deleted
    LEFT JOIN silver.deck_current bdk ON bdk.deck_key = f.to_deck
    WHERE f.flow = 'moved'
    GROUP BY f.date_day, 2, 3, 4, 5, 6, 7, 8, 9, 10
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       m.changed_label, m.from_subject_group_label, m.from_subject_label, m.from_topic_label, m.from_deck_label, m.to_subject_group_label, m.to_subject_label, m.to_topic_label, m.to_deck_label,
       m.cards_moved,
       d.coverage, 'anki.cards_moved.daily'::text AS metric_code, 1 AS metric_version
FROM moved m JOIN gold.anki_observed_day d ON d.day = m.date_day;
COMMENT ON VIEW gold.anki_cards_moved_daily IS 'anki.cards_moved.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_collection_size_daily AS
WITH flow AS MATERIALIZED (
    SELECT * FROM silver.anki_card_flow
), side AS (
    SELECT date_day, flow, to_deck AS deck, to_tags AS tags, cards, 1 AS direction
    FROM flow WHERE flow IN ('baseline', 'added', 'moved')
    UNION ALL
    SELECT date_day, flow, from_deck, from_tags, cards, -1 FROM flow WHERE flow IN ('removed', 'moved')
), delta AS (
    SELECT s.date_day, CASE WHEN sub.code IS NULL THEN 'Unknown' ELSE COALESCE(map.subject_group_label, 'Ungrouped') END AS subject_group_label, COALESCE(map.subject_label, silver.words(sub.code), 'Unknown') AS subject_label, COALESCE(silver.words(top.code), 'Unknown') AS topic_label, COALESCE(dk.deck_label, 'Unknown') AS deck_label, COALESCE(dk.root_deck_label, 'Unknown') AS root_deck_label,
           sum(s.direction * s.cards * 1.0 / (cardinality(silver.tag_values(s.tags, 'domain::')) * cardinality(silver.tag_values(s.tags, 'topic::')))) AS change,
           COALESCE(sum(s.cards * 1.0 / (cardinality(silver.tag_values(s.tags, 'domain::')) * cardinality(silver.tag_values(s.tags, 'topic::')))) FILTER (WHERE s.flow = 'added'), 0) AS added,
           COALESCE(sum(s.cards * 1.0 / (cardinality(silver.tag_values(s.tags, 'domain::')) * cardinality(silver.tag_values(s.tags, 'topic::')))) FILTER (WHERE s.flow = 'removed'), 0) AS removed,
           COALESCE(sum(s.cards * 1.0 / (cardinality(silver.tag_values(s.tags, 'domain::')) * cardinality(silver.tag_values(s.tags, 'topic::')))) FILTER (WHERE s.flow = 'moved' AND s.direction = 1), 0) AS moved_in,
           COALESCE(sum(s.cards * 1.0 / (cardinality(silver.tag_values(s.tags, 'domain::')) * cardinality(silver.tag_values(s.tags, 'topic::')))) FILTER (WHERE s.flow = 'moved' AND s.direction = -1), 0)
               AS moved_out
    FROM side s
    CROSS JOIN LATERAL unnest(silver.tag_values(s.tags, 'domain::')) AS sub (code)
    CROSS JOIN LATERAL unnest(silver.tag_values(s.tags, 'topic::')) AS top (code)
    LEFT JOIN silver.subject_current map ON map.subject_code = sub.code AND NOT map.is_deleted
    LEFT JOIN silver.deck_current dk ON dk.deck_key = s.deck
    GROUP BY s.date_day, 2, 3, 4, 5, 6
), running AS (
    SELECT x.*, sum(x.change) OVER w AS held, lead(x.date_day) OVER w AS next_day
    FROM delta x
    WINDOW w AS (PARTITION BY x.subject_group_label, x.subject_label, x.topic_label, x.deck_label, x.root_deck_label ORDER BY x.date_day)
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       r.subject_group_label, r.subject_label, r.topic_label, r.deck_label, r.root_deck_label,
       round(r.held, 9) AS cards,
       CASE WHEN d.day = r.date_day THEN r.added ELSE 0 END AS cards_added,
       CASE WHEN d.day = r.date_day THEN r.removed ELSE 0 END AS cards_removed,
       CASE WHEN d.day = r.date_day THEN r.moved_in ELSE 0 END AS cards_moved_in,
       CASE WHEN d.day = r.date_day THEN r.moved_out ELSE 0 END AS cards_moved_out,
       d.coverage, 'anki.collection_size.daily'::text AS metric_code, 1 AS metric_version
FROM running r
JOIN gold.anki_observed_day d ON d.day >= r.date_day AND (r.next_day IS NULL OR d.day < r.next_day)
WHERE round(r.held, 9) <> 0 OR d.day = r.date_day;
COMMENT ON VIEW gold.anki_collection_size_daily IS 'anki.collection_size.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_notes_edited_daily AS
WITH version AS (
    SELECT anki_note_key, ingestion_id, is_deleted, tags,
           CASE WHEN fields IS NOT NULL THEN
               md5((SELECT string_agg(value, E'\x1f' ORDER BY value) FROM jsonb_each_text(fields))) END AS text_mark
    FROM silver.dim_anki_note WHERE anki_note_key > 0
), compared AS (
    SELECT v.*, lag(v.text_mark) OVER w AS before_mark, lag(v.tags) OVER w AS before_tags,
           lag(v.is_deleted) OVER w AS before_deleted
    FROM version v WINDOW w AS (PARTITION BY v.anki_note_key ORDER BY v.ingestion_id)
), seen AS (
    SELECT silver.anki_day(i.observed_at, o.rollover_hour) AS date_day, x.anki_note_key, x.ingestion_id, x.tags,
           COALESCE(x.text_mark <> x.before_mark, false) AS text_changed, x.tags <> x.before_tags AS tags_changed
    FROM compared x
    CROSS JOIN silver.anki_watched w
    JOIN silver.fact_ingestion i ON i.ingestion_id = x.ingestion_id AND NOT i.is_deleted
    CROSS JOIN silver.anki_collection_current o
    WHERE x.ingestion_id > w.baseline_ingestion AND x.before_deleted = false AND NOT x.is_deleted
      AND (x.text_mark <> x.before_mark OR x.tags <> x.before_tags)
), per_day AS (
    SELECT date_day, anki_note_key, bool_or(text_changed) AS text_changed, bool_or(tags_changed) AS tags_changed,
           max(ingestion_id) AS last_ingestion
    FROM seen GROUP BY date_day, anki_note_key
), edited AS (
    SELECT p.date_day, CASE WHEN sub.code IS NULL THEN 'Unknown' ELSE COALESCE(map.subject_group_label, 'Ungrouped') END AS subject_group_label, COALESCE(map.subject_label, silver.words(sub.code), 'Unknown') AS subject_label, COALESCE(silver.words(top.code), 'Unknown') AS topic_label, CASE WHEN 'auto_generated' = ANY(t.tags) THEN 'Tagged as generated' ELSE 'Not tagged as generated' END AS origin_label,
           COALESCE(sum(1.0 / (cardinality(silver.tag_values(t.tags, 'domain::')) * cardinality(silver.tag_values(t.tags, 'topic::')))) FILTER (WHERE p.text_changed), 0) AS notes_edited,
           COALESCE(sum(1.0 / (cardinality(silver.tag_values(t.tags, 'domain::')) * cardinality(silver.tag_values(t.tags, 'topic::')))) FILTER (WHERE NOT p.text_changed), 0) AS notes_retagged
    FROM per_day p
    JOIN seen s ON s.anki_note_key = p.anki_note_key AND s.ingestion_id = p.last_ingestion
    CROSS JOIN LATERAL (SELECT silver.class_tags(s.tags) AS tags) t
    CROSS JOIN LATERAL unnest(silver.tag_values(t.tags, 'domain::')) AS sub (code)
    CROSS JOIN LATERAL unnest(silver.tag_values(t.tags, 'topic::')) AS top (code)
    LEFT JOIN silver.subject_current map ON map.subject_code = sub.code AND NOT map.is_deleted
    GROUP BY p.date_day, 2, 3, 4, 5
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       e.subject_group_label, e.subject_label, e.topic_label, e.origin_label,
       e.notes_edited, e.notes_retagged,
       d.coverage, 'anki.notes_edited.daily'::text AS metric_code, 1 AS metric_version
FROM edited e JOIN gold.anki_observed_day d ON d.day = e.date_day;
COMMENT ON VIEW gold.anki_notes_edited_daily IS 'anki.notes_edited.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_ankification_waiting_daily AS
WITH waiting AS (
    SELECT n.day, n.note_key, k.created_on <= n.day AS is_dated, n.day - k.created_on AS age
    FROM silver.vault_note_day n
    JOIN silver.note_current k ON k.note_key = n.note_key
    WHERE n.note_type = 'evergreen' AND n.size_bytes > 0 AND NOT COALESCE(n.ankified_on <= n.day, false)
), summed AS (
    SELECT w.day, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label,
           sum(c.weight) AS waiting_notes,
           COALESCE(sum(c.weight * w.age) FILTER (WHERE w.is_dated), 0) AS waiting_days,
           COALESCE(sum(c.weight) FILTER (WHERE w.is_dated), 0) AS with_creation_date
    FROM waiting w JOIN silver.vault_note_class c ON c.note_key = w.note_key
    GROUP BY w.day, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.folder_label, s.archive_label, s.lane_label, s.subject_group_label, s.subject_label, s.topic_label,
       s.waiting_notes, s.waiting_days, s.with_creation_date,
       d.coverage, 'vault.ankification_waiting.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_observed_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_ankification_waiting_daily IS 'vault.ankification_waiting.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.metric_stock AS
SELECT * FROM (VALUES
    ('anki.collection_size.daily', 1, '{cards}'::text[]),
    ('vault.knowledge_gaps.daily', 1, '{open_gaps}'),
    ('vault.ankification.daily', 1, '{evergreen_notes,ankified_notes,changed_since_ankified}'),
    ('vault.ankification_waiting.daily', 1, '{waiting_notes,waiting_days,with_creation_date}')
) AS s (metric_code, metric_version, stock_measures);

CREATE OR REPLACE VIEW gold.metric_exclusion AS
SELECT 'vault.notes_created.daily'::text AS metric_code,
       'Notes without a created date that were there when the vault was first observed.'::text AS reason,
       count(*) AS items
FROM silver.note_creation n JOIN silver.vault_note_size s ON s.note_key = n.note_key AND s.size_bytes > 0
WHERE n.created_day IS NULL
UNION ALL
SELECT 'vault.tasks_completed.daily',
       'Completed tasks without a done date that were already done when the vault was first observed.',
       count(*)
FROM silver.task_completion WHERE completed_day IS NULL
UNION ALL
SELECT 'vault.sources_consumed.daily', 'Sources that state no consumed_on date.', count(*)
FROM silver.note_current
WHERE note_key > 0 AND NOT is_deleted AND note_type = 'source' AND consumed_on IS NULL
UNION ALL
SELECT 'anki.cards_removed.daily', 'Cards deleted before Episteme first saw the collection: their day of removal is unknown.',
       count(*)
FROM silver.card_current WHERE card_key > 0 AND is_inferred;

-- The definitions: those of V29 with how Anki grows and what waits.
CREATE OR REPLACE VIEW gold.metric AS
SELECT * FROM (VALUES
    ('anki.answers.daily', 3, 'Daily Anki answers',
     'How many times a card was answered.',
     'Episteme owner', 'One Anki day and split', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'As is: today''s deck, tags and subject groups, also for old answers. Answers of cards deleted before Episteme saw them are Unknown.',
     'Review log entries of the kinds Learning, Review, Relearning and Filtered. Manual changes, rescheduling and unknown kinds do not count. Withdrawn entries do not count. A note with several subjects or topics is split equally.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. A covered day without a row for a split had none there.',
     'anki_answers_split_daily'),
    ('anki.study_time.daily', 2, 'Daily Anki study time',
     'Time spent answering cards, in seconds, and the answers it was spent on.',
     'Episteme owner', 'One Anki day and split', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'As is: today''s deck, tags and subject groups, also for old answers. Answers of cards deleted before Episteme saw them are Unknown.',
     'The answers of anki.answers.daily. The time of one answer is what Anki recorded, which Anki caps by deck options.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. A covered day without a row for a split had none there.',
     'anki_study_time_split_daily'),
    ('anki.recall.daily', 2, 'Daily Anki recall',
     'Reviews of due cards, and how many were remembered. Mature reviews are those of cards whose interval before the review was at least 21 days.',
     'Episteme owner', 'One Anki day and split', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'As is: today''s deck, tags and subject groups, also for old answers. Answers of cards deleted before Episteme saw them are Unknown.',
     'Review log entries of the kind Review with a button pressed. Remembered means Hard, Good or Easy.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. A covered day without a row for a split had none there. A ratio over no reviews is unknown, not zero.',
     'anki_recall_split_daily'),
    ('anki.ratings.daily', 1, 'Daily Anki ratings',
     'Answers by the button pressed.',
     'Episteme owner', 'One Anki day and split', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'As is: today''s deck, tags and subject groups, also for old answers. Answers of cards deleted before Episteme saw them are Unknown.',
     'The answers of anki.answers.daily with a button pressed.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. A covered day without a row for a split had none there.',
     'anki_ratings_daily'),
    ('anki.study_days.daily', 1, 'Anki study days',
     'Days with at least one answer, and the days they are out of.',
     'Episteme owner', 'One Anki day', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'None: days do not add up over subjects or decks',
     'The answers of anki.answers.daily.',
     'As anki.answers.daily.',
     'anki_study_days_daily'),
    ('anki.cards_started.daily', 2, 'Daily Anki cards started',
     'Cards answered for the first time in the review log Episteme has seen.',
     'Episteme owner', 'One Anki day and split', 'The Anki day of a card''s first answer',
     'As is: today''s deck, tags and subject groups, also for old answers. Answers of cards deleted before Episteme saw them are Unknown.',
     'The answers of anki.answers.daily; each card counts once, on the earliest of its days. A card reset and learned again does not count again. Cards since deleted count.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. A covered day without a row for a split had none there.',
     'anki_cards_started_split_daily'),
    ('anki.cards_created.daily', 1, 'Daily Anki cards created',
     'Cards by the day they were created.',
     'Episteme owner', 'One Anki day and split', 'The Anki day of the creation time in the card''s id, under the present rollover hour',
     'As is: today''s deck, tags and subject groups, also for old answers. Answers of cards deleted before Episteme saw them are Unknown.',
     'Every card Episteme knows: those in the collection, and deleted ones the review log or an earlier copy shows. Cards deleted unreviewed before Episteme watched are unknown. Imported cards keep the date they were made.',
     'From the earliest creation to the latest copy taken in. Days before the first review are partial.',
     'anki_cards_created_daily'),
    ('anki.cards_removed.daily', 1, 'Daily Anki cards removed',
     'Cards that left the collection, by what they last were.',
     'Episteme owner', 'One Anki day and split',
     'The Anki day on which Episteme saw it; the collection is copied after it changes',
     'As was: the deck and tags the card had last; subject groups and names of today',
     'Cards of the collection that were deleted. A card deleted and created again is one removed and one added. A move is not a removal.',
     'From the first copy of the collection Episteme took in to the latest; both are partial. Earlier days are unknown. A covered day without a row for a split had none there. See gold.metric_exclusion.',
     'anki_cards_removed_daily'),
    ('anki.cards_moved.daily', 1, 'Daily Anki cards moved',
     'Cards whose deck, subject or topic changed, from where to where.',
     'Episteme owner', 'One Anki day, kind of change, from and to',
     'The Anki day on which Episteme saw it; the collection is copied after it changes',
     'As was, before and after; subject groups and names of today',
     'Cards held before and after whose home deck or domain or topic tags changed. Renaming a deck and filtered decks are not moves. A card with several subjects or topics is split.',
     'From the first copy of the collection Episteme took in to the latest; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'anki_cards_moved_daily'),
    ('anki.notes_edited.daily', 1, 'Daily Anki notes edited',
     'Notes whose text changed, and notes whose tags alone changed.',
     'Episteme owner', 'One Anki day and split, a note once a day',
     'The Anki day on which Episteme saw it; the collection is copied after it changes',
     'As was: the tags after the last change of the day; subject groups of today',
     'Notes held before and after. Edited: the text of a field differs. Retagged: tags differ and no text that day. Text first seen is not an edit.',
     'From the first copy of the collection Episteme took in to the latest; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'anki_notes_edited_daily'),
    ('anki.collection_size.daily', 1, 'Anki collection size',
     'Cards held at the end of a day, and the cards added, removed, moved in and moved out.',
     'Episteme owner', 'One Anki day and split',
     'The Anki day on which Episteme saw it; the collection is copied after it changes',
     'As was: the deck and tags of that day; subject groups and names of today',
     'Cards in the collection. Moved in and out are the changes of anki.cards_moved: a move within one value of a coarser split appears on both sides. Held on a day is held the day before, plus added and moved in, less removed and moved out.',
     'From the first copy of the collection Episteme took in to the latest; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'anki_collection_size_daily'),
    ('vault.ankification_waiting.daily', 1, 'Evergreen notes waiting to be ankified',
     'Written Evergreen notes without an ankified_date at the end of a day, and the days since their creation.',
     'Episteme owner', 'One day and split',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'As is: the note''s present folder, lane, domain, topics and subject group',
     'Evergreen notes that are not empty and state no ankified_date up to that day. The days are of notes that state a created date not after it.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'vault_ankification_waiting_daily'),
    ('vault.notes_created.daily', 2, 'Daily notes created',
     'Notes of the vault by the day they were created. Empty files are not notes yet.',
     'Episteme owner', 'One day, note type and split with new notes',
     'The created date the note states; else, for a note that appeared after the first observation, the day Episteme saw it. Europe/Warsaw.',
     'As is: the note''s present folder, lane, domain, topics and subject group; a note with several topics is split equally',
     'Notes still in the vault that are not empty. Templates and deleted notes do not count. A created date after the latest publication is ignored.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what notes still in the vault state, and are partial. See gold.metric_exclusion.',
     'vault_notes_created_split_daily'),
    ('vault.sources_consumed.daily', 1, 'Daily sources consumed',
     'Sources by the day they were consumed, by kind and topic.',
     'Episteme owner', 'One day, kind and split with consumed sources',
     'The consumed_on date the source states',
     'As is: the note''s present folder, lane, domain, topics and subject group; a note with several topics is split equally. Sources have no subject.',
     'Source notes still in the vault with a consumed_on date up to the latest publication.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what notes still in the vault state, and are partial. See gold.metric_exclusion.',
     'vault_sources_consumed_daily'),
    ('vault.ankified.daily', 1, 'Daily Evergreen notes ankified',
     'Evergreen notes by the day of their latest ankifying, and the days from their creation to it.',
     'Episteme owner', 'One day and split with ankified notes',
     'The ankified_date the note states',
     'As is: the note''s present folder, lane, domain, topics and subject group; a note with several topics is split equally',
     'Evergreen notes still in the vault with an ankified_date. An earlier ankifying that a later one replaced is not counted. The days are of notes that state a created date not after it.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what notes still in the vault state, and are partial.',
     'vault_ankified_daily'),
    ('vault.knowledge_gaps.daily', 1, 'Knowledge gaps',
     'Empty Evergreen placeholders: open at the end of a day, added, filled and removed.',
     'Episteme owner', 'One day, folder and lane',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'As is: the note''s present folder and lane',
     'Evergreen files of zero bytes. Added: appeared or became empty after the first observation. Filled: now holds something. Removed: taken out while empty; a placeholder moved to another folder is one removed and one added.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'vault_knowledge_gaps_daily'),
    ('vault.ankification.daily', 1, 'Ankification of Evergreen notes',
     'Written Evergreen notes at the end of a day, those ankified, and those whose text changed after it.',
     'Episteme owner', 'One day and split',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'As is: the note''s present folder, lane, domain, topics and subject group; a note with several topics is split equally. Whether a note existed, was written and was ankified is as it was that day.',
     'Evergreen notes that are not empty. Ankified: stating an ankified_date up to that day. Changed since: a change of text Episteme observed on a later day than the ankified_date; changes before the first observation are unknown.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'vault_ankification_daily'),
    ('vault.tasks_completed.daily', 1, 'Daily tasks completed',
     'Tasks of the vault by the day they were completed.',
     'Episteme owner', 'One day and lane with completed tasks',
     'The done date the task states; else the day Episteme first saw it done, if that was after the first observation. Europe/Warsaw.',
     'As is: the present lane of the task''s note',
     'Tasks with an id whose latest observed status is Done, also if since removed from the vault. Reopened and cancelled tasks do not count.',
     'As vault.notes_created.daily. See gold.metric_exclusion.',
     'vault_tasks_completed_daily'),
    ('vault.notes_written.daily', 1, 'Daily notes written',
     'Notes added or whose text changed, counted once per note and day: a sum over days counts note-days.',
     'Episteme owner', 'One day, note type and lane with written notes',
     'The day Episteme observed the change, in Europe/Warsaw; the vault is read hourly',
     'As was: the type and lane the note had then',
     'Added notes, and changed or renamed notes whose text differs. Changes of properties alone and templates do not count.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown.',
     'vault_notes_written_daily')
) AS m (metric_code, metric_version, metric_label, metric_description, owner, grain, time_basis, grouping,
        filters, coverage_rule, relation_name);
COMMENT ON VIEW gold.metric IS 'The definitions of the metrics of gold. A change of meaning is a new version.';

CREATE OR REPLACE VIEW gold.metric_query AS
SELECT * FROM (VALUES
    ('anki.answers.daily', 3,
     'anki', 'anki_day',
     '{answers}'::text[], '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}'::text[],
     '[]'::jsonb),
    ('anki.study_time.daily', 2,
     'anki', 'anki_day',
     '{study_seconds,answers}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}',
     '[{"name": "seconds_per_answer", "numerator": "study_seconds", "denominator": "answers", "min_denominator": 30}]'),
    ('anki.recall.daily', 2,
     'anki', 'anki_day',
     '{reviews,reviews_recalled,mature_reviews,mature_reviews_recalled}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}',
     '[{"name": "recall", "numerator": "reviews_recalled", "denominator": "reviews", "min_denominator": 30}, {"name": "mature_recall", "numerator": "mature_reviews_recalled", "denominator": "mature_reviews", "min_denominator": 30}]'),
    ('anki.ratings.daily', 1,
     'anki', 'anki_day',
     '{rated,again,hard,good,easy}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}',
     '[{"name": "again_share", "numerator": "again", "denominator": "rated", "min_denominator": 30}, {"name": "hard_share", "numerator": "hard", "denominator": "rated", "min_denominator": 30}, {"name": "good_share", "numerator": "good", "denominator": "rated", "min_denominator": 30}, {"name": "easy_share", "numerator": "easy", "denominator": "rated", "min_denominator": 30}]'),
    ('anki.study_days.daily', 1,
     'anki', 'anki_day',
     '{study_days,days}', '{}',
     '[{"name": "share_of_days", "numerator": "study_days", "denominator": "days"}]'),
    ('anki.cards_started.daily', 2,
     'anki', 'anki_day',
     '{cards_started}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}',
     '[]'),
    ('anki.cards_created.daily', 1,
     'anki', 'anki_created_day',
     '{cards_created}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}',
     '[]'),
    ('anki.cards_removed.daily', 1,
     'anki', 'anki_observed_day',
     '{cards_removed}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}', '[]'),
    ('anki.cards_moved.daily', 1,
     'anki', 'anki_observed_day',
     '{cards_moved}', '{changed_label,from_subject_group_label,from_subject_label,from_topic_label,from_deck_label,to_subject_group_label,to_subject_label,to_topic_label,to_deck_label}', '[]'),
    ('anki.notes_edited.daily', 1,
     'anki', 'anki_observed_day',
     '{notes_edited,notes_retagged}', '{subject_group_label,subject_label,topic_label,origin_label}', '[]'),
    ('anki.collection_size.daily', 1,
     'anki', 'anki_observed_day',
     '{cards,cards_added,cards_removed,cards_moved_in,cards_moved_out}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label}', '[]'),
    ('vault.ankification_waiting.daily', 1,
     'obsidian', 'vault_observed_day',
     '{waiting_notes,waiting_days,with_creation_date}', '{folder_label,archive_label,lane_label,subject_group_label,subject_label,topic_label}',
     '[{"name": "mean_days_waiting", "numerator": "waiting_days", "denominator": "with_creation_date", "min_denominator": 30}]'),
    ('vault.notes_created.daily', 2,
     'obsidian', 'vault_knowledge_day',
     '{notes_created,dated_by_vault,dated_by_observation}', '{note_type_label,folder_label,archive_label,lane_label,subject_group_label,subject_label,topic_label}', '[]'),
    ('vault.sources_consumed.daily', 1,
     'obsidian', 'vault_knowledge_day',
     '{sources_consumed}', '{kind_label,folder_label,archive_label,lane_label,subject_group_label,subject_label,topic_label}', '[]'),
    ('vault.ankified.daily', 1,
     'obsidian', 'vault_knowledge_day',
     '{notes_ankified,days_to_ankify,with_creation_date}', '{folder_label,archive_label,lane_label,subject_group_label,subject_label,topic_label}',
     '[{"name": "mean_days_to_ankify", "numerator": "days_to_ankify", "denominator": "with_creation_date", "min_denominator": 30}]'),
    ('vault.knowledge_gaps.daily', 1,
     'obsidian', 'vault_observed_day',
     '{open_gaps,gaps_added,gaps_filled,gaps_removed}', '{folder_label,lane_label}', '[]'),
    ('vault.ankification.daily', 1,
     'obsidian', 'vault_observed_day',
     '{evergreen_notes,ankified_notes,changed_since_ankified}', '{folder_label,archive_label,lane_label,subject_group_label,subject_label,topic_label}',
     '[{"name": "ankified_share", "numerator": "ankified_notes", "denominator": "evergreen_notes", "min_denominator": 30}, {"name": "changed_share", "numerator": "changed_since_ankified", "denominator": "ankified_notes", "min_denominator": 30}]'),
    ('vault.tasks_completed.daily', 1,
     'obsidian', 'vault_dated_day',
     '{tasks_completed,dated_by_vault,dated_by_observation}', '{lane_label}', '[]'),
    ('vault.notes_written.daily', 1,
     'obsidian', 'vault_observed_day',
     '{note_days}', '{note_type_label,lane_label}', '[]')
) AS q (metric_code, metric_version, source_code, coverage_relation, measures, dimensions, ratios);
COMMENT ON VIEW gold.metric_query IS
    'One row per metric of gold.metric: its source, the view of its covered days, additive measures, dimensions and ratios.';


-- Evergreen notes written and ankified beside cards created, by subject: three signals of gold.focus side by side.
CREATE OR REPLACE FUNCTION gold.knowledge_to_cards(last_day date DEFAULT NULL, window_days integer DEFAULT 90,
                                                   level text DEFAULT 'group')
RETURNS TABLE (value_label text, window_first date, window_last date, evergreen_created numeric,
               evergreen_created_share numeric, evergreen_ankified numeric, evergreen_ankified_share numeric,
               cards_created numeric, cards_created_share numeric, share_difference_points numeric,
               small_sample boolean)
LANGUAGE plpgsql STABLE AS $$
#variable_conflict use_column
BEGIN
    IF knowledge_to_cards.level IS NULL OR knowledge_to_cards.level NOT IN ('group', 'subject') THEN
        RAISE EXCEPTION 'level must be group or subject: Evergreen notes state no topics' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY
    WITH signals AS (
        SELECT * FROM gold.focus(knowledge_to_cards.last_day, knowledge_to_cards.window_days, knowledge_to_cards.level) f
        WHERE f.signal IN ('evergreen_created', 'evergreen_ankified', 'cards_created')
    ), present AS (
        SELECT bool_or(signal = 'evergreen_created' AND amount > 0) AS notes,
               bool_or(signal = 'evergreen_ankified' AND amount > 0) AS ankified,
               bool_or(signal = 'cards_created' AND amount > 0) AS cards
        FROM signals
    ), side AS (
        SELECT s.value_label, min(s.window_first) AS window_first, max(s.window_last) AS window_last,
               COALESCE(sum(s.amount) FILTER (WHERE s.signal = 'evergreen_created'), 0) AS created,
               sum(s.share) FILTER (WHERE s.signal = 'evergreen_created') AS created_share,
               COALESCE(sum(s.amount) FILTER (WHERE s.signal = 'evergreen_ankified'), 0) AS ankified,
               sum(s.share) FILTER (WHERE s.signal = 'evergreen_ankified') AS ankified_share,
               COALESCE(sum(s.amount) FILTER (WHERE s.signal = 'cards_created'), 0) AS cards,
               sum(s.share) FILTER (WHERE s.signal = 'cards_created') AS cards_share
        FROM signals s GROUP BY s.value_label
        HAVING sum(s.amount) > 0
    ), filled AS (
        -- A value without a signal has a share of none of it, unless the signal has nothing at all.
        SELECT side.*, CASE WHEN p.notes THEN COALESCE(created_share, 0) END AS notes_part,
               CASE WHEN p.ankified THEN COALESCE(ankified_share, 0) END AS ankified_part,
               CASE WHEN p.cards THEN COALESCE(cards_share, 0) END AS cards_part
        FROM side CROSS JOIN present p
    )
    SELECT f.value_label, f.window_first, f.window_last, f.created, f.notes_part, f.ankified, f.ankified_part,
           f.cards, f.cards_part, round((f.notes_part - f.cards_part) * 100, 1), least(f.created, f.cards) < 30
    FROM filled f
    ORDER BY f.notes_part DESC NULLS LAST, f.cards_part DESC NULLS LAST, f.value_label;
END $$;
COMMENT ON FUNCTION gold.knowledge_to_cards(date, integer, text) IS
    'learning.knowledge_to_cards version 1: by subject group or subject, in a window of days, Evergreen notes created '
    'and ankified and Anki cards created, each with its share, and the share of notes less the share of cards in '
    'percentage points. small_sample: fewer than 30 notes or cards.';

-- The readers of gold: the EpistemeMCP and Power BI, restricted users that Atlas creates.
CREATE OR REPLACE FUNCTION gold.grant_readers() RETURNS text[] LANGUAGE plpgsql AS $$
DECLARE
    reader  text;
    granted text[] := '{}';
BEGIN
    FOREACH reader IN ARRAY ARRAY['app_episteme_mcp_main', 'powerbi'] LOOP
        CONTINUE WHEN NOT EXISTS (SELECT FROM pg_roles WHERE rolname = reader);
        -- Nothing to do, and nothing to lock, when it already holds everything.
        CONTINUE WHEN has_schema_privilege(reader, 'gold', 'USAGE') AND NOT EXISTS (
            SELECT FROM pg_class c WHERE c.relnamespace = 'gold'::regnamespace AND c.relkind IN ('r', 'v', 'm')
              AND NOT has_table_privilege(reader, c.oid, 'SELECT'));
        EXECUTE format('GRANT USAGE ON SCHEMA gold TO %I', reader);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA gold TO %I', reader);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA gold GRANT SELECT ON TABLES TO %I', reader);
        granted := granted || reader;
    END LOOP;
    RETURN granted;
END $$;
COMMENT ON FUNCTION gold.grant_readers() IS 'Grants the readers of gold that exist what they lack; returns those.';
REVOKE ALL ON FUNCTION gold.grant_readers() FROM PUBLIC;

SELECT gold.grant_readers();
