-- More metrics, and what a consumer needs to query each by its definition: its source, the view with its covered days,
-- its additive measures, its dimensions and its ratios (gold.metric_query). See docs/gold.md. Vault metrics use the date the vault states,
-- else the day Episteme observed the event; calendar days of Europe/Warsaw.

-- The days of the vault silver has seen: the first observation and the latest publication.
CREATE OR REPLACE VIEW silver.vault_observed AS
SELECT (min(f.observed_at) AT TIME ZONE 'Europe/Warsaw')::date AS first_day,
       (max(f.published_at) AT TIME ZONE 'Europe/Warsaw')::date AS last_day
FROM silver.fact_ingestion f
JOIN silver.dim_source_system s ON s.source_system_sk = f.source_system_sk AND s.source_system_code = 'obsidian'
JOIN silver.load_step l ON l.subject = 'obsidian' AND l.ingestion_id = f.ingestion_id AND NOT l.is_deleted
WHERE NOT f.is_deleted
HAVING count(*) > 0;
COMMENT ON VIEW silver.vault_observed IS 'At most one row: the days of the first and the latest publication of the vault.';

-- One row per note still in the vault, without templates: the day it was created, if that can be told.
CREATE OR REPLACE VIEW silver.note_creation AS
SELECT n.note_key, n.note_type_label, n.lane_key,
       CASE WHEN n.created_on <= o.last_day THEN n.created_on
            WHEN first.change_kind_code = 'added' THEN first.date_day END AS created_day,
       CASE WHEN n.created_on <= o.last_day THEN 'stated'
            WHEN first.change_kind_code = 'added' THEN 'observed' END AS basis
FROM silver.note_current n
CROSS JOIN silver.vault_observed o
LEFT JOIN LATERAL (
    SELECT k.change_kind_code, d.date_day
    FROM silver.fact_note_state f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE f.note_key = n.note_key AND NOT f.is_deleted
    ORDER BY f.ingestion_id LIMIT 1) first ON true
WHERE n.note_key > 0 AND NOT n.is_deleted AND NOT n.is_template;
COMMENT ON VIEW silver.note_creation IS 'One row per note in the vault: the day it was created, empty if unknown.';

-- One row per task whose latest observed status is Done: the day it was completed, if that can be told. A task taken
-- out of the vault after it was done stays completed.
CREATE OR REPLACE VIEW silver.task_completion AS
WITH changes AS (
    SELECT f.task_key, f.ingestion_id, f.date_sk, f.done_date_sk, k.change_kind_code, s.task_status_code
    FROM silver.fact_task_change f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_task_status s USING (task_status_sk)
    WHERE NOT f.is_deleted AND f.task_key > 0 AND k.change_kind_code <> 'removed'
), latest AS (
    SELECT DISTINCT ON (task_key) task_key, task_status_code, done_date_sk FROM changes ORDER BY task_key, ingestion_id DESC
), reopened AS (
    SELECT task_key, max(ingestion_id) AS ingestion_id FROM changes WHERE task_status_code <> 'done' GROUP BY task_key
), done_since AS (  -- the observation that began the present run of Done
    SELECT DISTINCT ON (c.task_key) c.task_key, c.change_kind_code, c.date_sk
    FROM changes c LEFT JOIN reopened r USING (task_key)
    WHERE c.task_status_code = 'done' AND (r.ingestion_id IS NULL OR c.ingestion_id > r.ingestion_id)
    ORDER BY c.task_key, c.ingestion_id
)
SELECT l.task_key, t.note_key,
       CASE WHEN stated.date_day <= o.last_day THEN stated.date_day
            WHEN s.change_kind_code <> 'baseline' THEN seen.date_day END AS completed_day,
       CASE WHEN stated.date_day <= o.last_day THEN 'stated'
            WHEN s.change_kind_code <> 'baseline' THEN 'observed' END AS basis
FROM latest l
JOIN done_since s USING (task_key)
JOIN silver.task_current t USING (task_key)
JOIN silver.dim_date stated ON stated.date_sk = l.done_date_sk
JOIN silver.dim_date seen ON seen.date_sk = s.date_sk
CROSS JOIN silver.vault_observed o
WHERE l.task_status_code = 'done';
COMMENT ON VIEW silver.task_completion IS 'One row per completed task: the day it was completed, empty if unknown.';

-- Covered days. Anki's are those of the daily answers.
CREATE OR REPLACE VIEW gold.anki_day AS
SELECT day, day_label, weekday_label, weekday_sort, week_label, week_sort, month_label, month_sort, year_label,
       year_sort, coverage
FROM gold.anki_answers_daily;
COMMENT ON VIEW gold.anki_day IS 'One row per covered Anki day.';

-- Days on which the vault was watched.
CREATE OR REPLACE VIEW gold.vault_observed_day AS
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       CASE WHEN d.date_day IN (o.first_day, o.last_day) THEN 'partial' ELSE 'covered' END AS coverage
FROM silver.vault_observed o
JOIN silver.dim_date d ON d.date_day BETWEEN o.first_day AND o.last_day;
COMMENT ON VIEW gold.vault_observed_day IS 'One row per day from the first to the latest publication of the vault.';

-- Days for which the vault states dates too: before the first observation they hold only what the vault still says.
CREATE OR REPLACE VIEW gold.vault_dated_day AS
WITH bounds AS (
    SELECT o.first_day, o.last_day,
           LEAST(o.first_day, (SELECT min(created_day) FROM silver.note_creation),
                 (SELECT min(completed_day) FROM silver.task_completion)) AS earliest_day
    FROM silver.vault_observed o
)
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       CASE WHEN d.date_day > b.first_day AND d.date_day < b.last_day THEN 'covered' ELSE 'partial' END AS coverage
FROM bounds b
JOIN silver.dim_date d ON d.date_day BETWEEN b.earliest_day AND b.last_day;
COMMENT ON VIEW gold.vault_dated_day IS
    'One row per day from the earliest date the vault states to its latest publication.';

CREATE OR REPLACE VIEW gold.anki_study_time_daily AS
WITH answered AS (
    SELECT d.date_day, sum(COALESCE(f.duration_ms, 0))::numeric / 1000 AS study_seconds, count(*) AS answers
    FROM silver.fact_review f
    JOIN silver.dim_review_kind k USING (review_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE NOT f.is_deleted AND f.date_sk > 0 AND k.review_kind_code IN (0, 1, 2, 3)
    GROUP BY d.date_day
)
SELECT c.day, c.day_label, c.weekday_label, c.weekday_sort, c.week_label, c.week_sort, c.month_label, c.month_sort,
       c.year_label, c.year_sort,
       COALESCE(a.study_seconds, 0) AS study_seconds, COALESCE(a.answers, 0) AS answers,
       c.coverage, 'anki.study_time.daily'::text AS metric_code, 1 AS metric_version
FROM gold.anki_day c LEFT JOIN answered a ON a.date_day = c.day;
COMMENT ON VIEW gold.anki_study_time_daily IS 'anki.study_time.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_recall_daily AS
WITH reviewed AS (
    SELECT d.date_day,
           count(*) AS reviews,
           count(*) FILTER (WHERE r.rating_code >= 2) AS reviews_recalled,
           count(*) FILTER (WHERE f.previous_interval_days >= 21) AS mature_reviews,
           count(*) FILTER (WHERE f.previous_interval_days >= 21 AND r.rating_code >= 2) AS mature_reviews_recalled
    FROM silver.fact_review f
    JOIN silver.dim_review_kind k USING (review_kind_sk)
    JOIN silver.dim_rating r USING (rating_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE NOT f.is_deleted AND f.date_sk > 0 AND k.review_kind_code = 1 AND r.rating_code BETWEEN 1 AND 4
    GROUP BY d.date_day
)
SELECT c.day, c.day_label, c.weekday_label, c.weekday_sort, c.week_label, c.week_sort, c.month_label, c.month_sort,
       c.year_label, c.year_sort,
       COALESCE(v.reviews, 0) AS reviews, COALESCE(v.reviews_recalled, 0) AS reviews_recalled,
       COALESCE(v.mature_reviews, 0) AS mature_reviews,
       COALESCE(v.mature_reviews_recalled, 0) AS mature_reviews_recalled,
       c.coverage, 'anki.recall.daily'::text AS metric_code, 1 AS metric_version
FROM gold.anki_day c LEFT JOIN reviewed v ON v.date_day = c.day;
COMMENT ON VIEW gold.anki_recall_daily IS 'anki.recall.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_cards_started_daily AS
WITH first_answer AS (
    SELECT f.card_key, min(d.date_day) AS date_day
    FROM silver.fact_review f
    JOIN silver.dim_review_kind k USING (review_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE NOT f.is_deleted AND f.date_sk > 0 AND f.card_key > 0 AND k.review_kind_code IN (0, 1, 2, 3)
    GROUP BY f.card_key
), started AS (
    SELECT date_day, count(*) AS cards_started FROM first_answer GROUP BY date_day
)
SELECT c.day, c.day_label, c.weekday_label, c.weekday_sort, c.week_label, c.week_sort, c.month_label, c.month_sort,
       c.year_label, c.year_sort,
       COALESCE(s.cards_started, 0) AS cards_started,
       c.coverage, 'anki.cards_started.daily'::text AS metric_code, 1 AS metric_version
FROM gold.anki_day c LEFT JOIN started s ON s.date_day = c.day;
COMMENT ON VIEW gold.anki_cards_started_daily IS 'anki.cards_started.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_deck_activity_daily AS
WITH answered AS (
    SELECT f.date_sk, c.deck_key,
           count(*) AS answers,
           sum(COALESCE(f.duration_ms, 0))::numeric / 1000 AS study_seconds,
           count(*) FILTER (WHERE k.review_kind_code = 1 AND r.rating_code BETWEEN 1 AND 4) AS reviews,
           count(*) FILTER (WHERE k.review_kind_code = 1 AND r.rating_code BETWEEN 2 AND 4) AS reviews_recalled
    FROM silver.fact_review f
    JOIN silver.dim_review_kind k USING (review_kind_sk)
    JOIN silver.dim_rating r USING (rating_sk)
    JOIN silver.card_current c ON c.card_key = f.card_key
    WHERE NOT f.is_deleted AND f.date_sk > 0 AND k.review_kind_code IN (0, 1, 2, 3)
    GROUP BY f.date_sk, c.deck_key
)
SELECT c.day, c.day_label, c.weekday_label, c.weekday_sort, c.week_label, c.week_sort, c.month_label, c.month_sort,
       c.year_label, c.year_sort,
       deck.deck_label, deck.root_deck_label,
       a.answers, a.study_seconds, a.reviews, a.reviews_recalled,
       c.coverage, 'anki.deck_activity.daily'::text AS metric_code, 1 AS metric_version
FROM answered a
JOIN silver.dim_date d USING (date_sk)
JOIN gold.anki_day c ON c.day = d.date_day
JOIN silver.deck_current deck ON deck.deck_key = a.deck_key;
COMMENT ON VIEW gold.anki_deck_activity_daily IS
    'anki.deck_activity.daily version 1, see gold.metric: one row per Anki day and deck with answers.';

CREATE OR REPLACE VIEW gold.vault_notes_created_daily AS
WITH created AS (
    SELECT n.created_day, n.note_type_label, l.lane_label,
           count(*) AS notes_created,
           count(*) FILTER (WHERE n.basis = 'stated') AS dated_by_vault,
           count(*) FILTER (WHERE n.basis = 'observed') AS dated_by_observation
    FROM silver.note_creation n
    JOIN silver.lane_current l USING (lane_key)
    WHERE n.created_day IS NOT NULL
    GROUP BY n.created_day, n.note_type_label, l.lane_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       c.note_type_label, c.lane_label,
       c.notes_created, c.dated_by_vault, c.dated_by_observation,
       d.coverage, 'vault.notes_created.daily'::text AS metric_code, 1 AS metric_version
FROM created c JOIN gold.vault_dated_day d ON d.day = c.created_day;
COMMENT ON VIEW gold.vault_notes_created_daily IS
    'vault.notes_created.daily version 1, see gold.metric: one row per day, note type and lane with new notes.';

CREATE OR REPLACE VIEW gold.vault_tasks_completed_daily AS
WITH completed AS (
    SELECT t.completed_day, COALESCE(l.lane_label, unknown.lane_label) AS lane_label,
           count(*) AS tasks_completed,
           count(*) FILTER (WHERE t.basis = 'stated') AS dated_by_vault,
           count(*) FILTER (WHERE t.basis = 'observed') AS dated_by_observation
    FROM silver.task_completion t
    LEFT JOIN silver.note_current n ON n.note_key = t.note_key
    LEFT JOIN silver.lane_current l ON l.lane_key = n.lane_key
    CROSS JOIN (SELECT lane_label FROM silver.lane_current WHERE lane_key = -1) unknown
    WHERE t.completed_day IS NOT NULL
    GROUP BY t.completed_day, COALESCE(l.lane_label, unknown.lane_label)
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       c.lane_label,
       c.tasks_completed, c.dated_by_vault, c.dated_by_observation,
       d.coverage, 'vault.tasks_completed.daily'::text AS metric_code, 1 AS metric_version
FROM completed c JOIN gold.vault_dated_day d ON d.day = c.completed_day;
COMMENT ON VIEW gold.vault_tasks_completed_daily IS
    'vault.tasks_completed.daily version 1, see gold.metric: one row per day and lane with completed tasks.';

CREATE OR REPLACE VIEW gold.vault_notes_written_daily AS
WITH written AS (
    SELECT f.date_sk, n.note_type_label, l.lane_label, count(DISTINCT f.note_key) AS note_days
    FROM silver.fact_note_state f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_note n ON n.note_sk = f.note_sk
    JOIN silver.lane_current l ON l.lane_key = n.lane_key
    WHERE NOT f.is_deleted AND NOT COALESCE(n.is_template, false)
      AND (k.change_kind_code = 'added' OR (k.change_kind_code IN ('changed', 'renamed') AND f.body_changed))
    GROUP BY f.date_sk, n.note_type_label, l.lane_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       w.note_type_label, w.lane_label,
       w.note_days,
       d.coverage, 'vault.notes_written.daily'::text AS metric_code, 1 AS metric_version
FROM written w
JOIN silver.dim_date s USING (date_sk)
JOIN gold.vault_observed_day d ON d.day = s.date_day;
COMMENT ON VIEW gold.vault_notes_written_daily IS
    'vault.notes_written.daily version 1, see gold.metric: one row per day, note type and lane with written notes.';

-- What the metrics leave out because its day cannot be told.
CREATE OR REPLACE VIEW gold.metric_exclusion AS
SELECT 'vault.notes_created.daily'::text AS metric_code,
       'Notes without a created date that were there when the vault was first observed.'::text AS reason,
       count(*) AS items
FROM silver.note_creation WHERE created_day IS NULL
UNION ALL
SELECT 'vault.tasks_completed.daily',
       'Completed tasks without a done date that were already done when the vault was first observed.',
       count(*)
FROM silver.task_completion WHERE completed_day IS NULL;
COMMENT ON VIEW gold.metric_exclusion IS 'One row per metric that leaves items out: why, and how many now.';

-- The definitions: the view of V25 with the new metrics added.
CREATE OR REPLACE VIEW gold.metric AS
SELECT * FROM (VALUES
    ('anki.answers.daily', 2, 'Daily Anki answers',
     'How many times a card was answered, across the whole collection.',
     'Episteme owner', 'One Anki day', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'As was',
     'Review log entries of the kinds Learning, Review, Relearning and Filtered. Manual changes, rescheduling and unknown kinds do not count. Withdrawn entries do not count.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. Days between may be zero. Other days have no row.',
     'anki_answers_daily'),
    ('anki.study_time.daily', 1, 'Daily Anki study time',
     'Time spent answering cards, in seconds, and the answers it was spent on.',
     'Episteme owner', 'One Anki day', 'The Anki day of the answer, as in anki.answers.daily', 'As was',
     'The answers of anki.answers.daily. The time of one answer is what Anki recorded, which Anki caps by deck options.',
     'As anki.answers.daily.',
     'anki_study_time_daily'),
    ('anki.recall.daily', 1, 'Daily Anki recall',
     'Reviews of due cards, and how many were remembered. Mature reviews are those of cards whose interval before the review was at least 21 days.',
     'Episteme owner', 'One Anki day', 'The Anki day of the answer, as in anki.answers.daily', 'As was',
     'Review log entries of the kind Review with a button pressed. Remembered means Hard, Good or Easy. Learning, relearning and filtered answers do not count.',
     'As anki.answers.daily. A ratio over no reviews is unknown, not zero.',
     'anki_recall_daily'),
    ('anki.cards_started.daily', 1, 'Daily Anki cards started',
     'Cards answered for the first time in the review log Episteme has seen.',
     'Episteme owner', 'One Anki day', 'The Anki day of a card''s first answer', 'As was',
     'The answers of anki.answers.daily; each card counts once, on the earliest of its days. A card reset and learned again does not count again. Cards since deleted count.',
     'As anki.answers.daily. A card whose early reviews were removed from the log counts on a later day.',
     'anki_cards_started_daily'),
    ('anki.deck_activity.daily', 1, 'Daily Anki activity by deck',
     'Answers, study time and recall, by the deck each card is in today.',
     'Episteme owner', 'One Anki day and deck with answers', 'The Anki day of the answer, as in anki.answers.daily',
     'As is: the card''s present home deck, also for old answers. Answers of deleted cards are under Unknown.',
     'The answers of anki.answers.daily; reviews and reviews_recalled as in anki.recall.daily.',
     'A covered day of anki.answers.daily without a row for a deck had no answers there.',
     'anki_deck_activity_daily'),
    ('vault.notes_created.daily', 1, 'Daily notes created',
     'Notes of the vault by the day they were created.',
     'Episteme owner', 'One day, note type and lane with new notes',
     'The created date the note states; else, for a note that appeared after the first observation, the day Episteme saw it. Europe/Warsaw.',
     'As is: notes still in the vault, with their present type and lane',
     'Templates and deleted notes do not count. A created date after the latest publication is ignored.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what notes still in the vault state, and are partial. See gold.metric_exclusion.',
     'vault_notes_created_daily'),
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

-- How to query each metric. A view of its own: the columns of gold.metric cannot grow, because V25 runs again for a
-- second Episteme schema in the same database.
CREATE OR REPLACE VIEW gold.metric_query AS
SELECT * FROM (VALUES
    ('anki.answers.daily', 2,
     'anki', 'anki_day',
     '{answers}'::text[], '{}'::text[], '[]'::jsonb),
    ('anki.study_time.daily', 1,
     'anki', 'anki_day',
     '{study_seconds,answers}', '{}',
     '[{"name": "seconds_per_answer", "numerator": "study_seconds", "denominator": "answers"}]'),
    ('anki.recall.daily', 1,
     'anki', 'anki_day',
     '{reviews,reviews_recalled,mature_reviews,mature_reviews_recalled}', '{}',
     '[{"name": "recall", "numerator": "reviews_recalled", "denominator": "reviews"}, {"name": "mature_recall", "numerator": "mature_reviews_recalled", "denominator": "mature_reviews"}]'),
    ('anki.cards_started.daily', 1,
     'anki', 'anki_day',
     '{cards_started}', '{}', '[]'),
    ('anki.deck_activity.daily', 1,
     'anki', 'anki_day',
     '{answers,study_seconds,reviews,reviews_recalled}', '{deck_label,root_deck_label}',
     '[{"name": "recall", "numerator": "reviews_recalled", "denominator": "reviews"}]'),
    ('vault.notes_created.daily', 1,
     'obsidian', 'vault_dated_day',
     '{notes_created,dated_by_vault,dated_by_observation}', '{note_type_label,lane_label}', '[]'),
    ('vault.tasks_completed.daily', 1,
     'obsidian', 'vault_dated_day',
     '{tasks_completed,dated_by_vault,dated_by_observation}', '{lane_label}', '[]'),
    ('vault.notes_written.daily', 1,
     'obsidian', 'vault_observed_day',
     '{note_days}', '{note_type_label,lane_label}', '[]')
) AS q (metric_code, metric_version, source_code, coverage_relation, measures, dimensions, ratios);
COMMENT ON VIEW gold.metric_query IS
    'One row per metric of gold.metric: its source, the view of its covered days, additive measures, dimensions and ratios.';
