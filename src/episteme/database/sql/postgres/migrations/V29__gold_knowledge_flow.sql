-- Knowledge flow in the vault: notes created without empty placeholders, sources consumed, knowledge gaps and
-- ankification, split by subject and topic, and their signals in focus. See docs/metrics.md and docs/gold.md. May run
-- again for a second Episteme schema in the same database.

-- One row per note and topic, as the note is classed today; deleted notes keep their last class. A note names one
-- domain, its subject; sources have no subject. The weights of a note add to 1.
CREATE OR REPLACE VIEW silver.vault_note_class AS
SELECT n.note_key,
       COALESCE(NULLIF(n.folder, ''), 'Vault root') AS folder_label,
       CASE WHEN n.is_archived THEN 'Archived' ELSE 'Not archived' END AS archive_label,
       l.lane_label,
       CASE WHEN d.domain_code IS NULL THEN 'Unknown' ELSE COALESCE(m.subject_group_label, 'Ungrouped') END
           AS subject_group_label,
       COALESCE(m.subject_label, silver.words(d.domain_code), 'Unknown') AS subject_label,
       COALESCE(silver.words(p.code), 'Unknown') AS topic_label,
       1.0 / cardinality(t.codes) AS weight
FROM silver.note_current n
JOIN silver.lane_current l ON l.lane_key = n.lane_key
LEFT JOIN silver.domain_current d ON d.domain_key = n.domain_key AND n.note_type IS DISTINCT FROM 'source'
LEFT JOIN silver.subject_current m ON m.subject_code = d.domain_code AND NOT m.is_deleted
CROSS JOIN LATERAL (
    SELECT COALESCE(NULLIF(array_agg(k.topic_code), '{}'), ARRAY[NULL]::text[]) AS codes
    FROM silver.topic_current k WHERE k.topic_key = ANY(n.topic_keys)) t
CROSS JOIN LATERAL unnest(t.codes) AS p (code)
WHERE n.note_key > 0;
COMMENT ON VIEW silver.vault_note_class IS
    'The folder, lane, subject and topics of a note today, one row per topic, with weights that add to 1.';

-- The size of each note as last seen: an empty file is a placeholder, not yet a note.
CREATE OR REPLACE VIEW silver.vault_note_size AS
SELECT DISTINCT ON (note_key) note_key, size_bytes
FROM silver.fact_note_state WHERE NOT is_deleted
ORDER BY note_key, ingestion_id DESC;

-- The days of the vault with the dates it states for what was created, consumed and ankified.
CREATE OR REPLACE VIEW gold.vault_knowledge_day AS
WITH bounds AS (
    SELECT o.first_day, o.last_day,
           LEAST(o.first_day,
                 (SELECT min(created_day) FROM silver.note_creation),
                 (SELECT min(LEAST(consumed_on, ankified_on)) FROM silver.note_current
                  WHERE note_key > 0 AND NOT is_deleted AND NOT COALESCE(is_template, false))) AS earliest_day
    FROM silver.vault_observed o
)
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       CASE WHEN d.date_day > b.first_day AND d.date_day < b.last_day THEN 'covered' ELSE 'partial' END AS coverage
FROM bounds b JOIN silver.dim_date d ON d.date_day BETWEEN b.earliest_day AND b.last_day;
COMMENT ON VIEW gold.vault_knowledge_day IS
    'One row per day from the earliest date the vault states for knowledge to its latest publication.';

CREATE OR REPLACE VIEW gold.vault_notes_created_split_daily AS
WITH created AS (
    SELECT n.created_day, n.note_type_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label,
           sum(c.weight) AS notes_created,
           COALESCE(sum(c.weight) FILTER (WHERE n.basis = 'stated'), 0) AS dated_by_vault,
           COALESCE(sum(c.weight) FILTER (WHERE n.basis = 'observed'), 0) AS dated_by_observation
    FROM silver.note_creation n
    JOIN silver.vault_note_size s ON s.note_key = n.note_key AND s.size_bytes > 0
    JOIN silver.vault_note_class c ON c.note_key = n.note_key
    WHERE n.created_day IS NOT NULL
    GROUP BY n.created_day, n.note_type_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       c.note_type_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label,
       c.notes_created, c.dated_by_vault, c.dated_by_observation,
       d.coverage, 'vault.notes_created.daily'::text AS metric_code, 2 AS metric_version
FROM created c JOIN gold.vault_knowledge_day d ON d.day = c.created_day;
COMMENT ON VIEW gold.vault_notes_created_split_daily IS 'vault.notes_created.daily version 2, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_sources_consumed_daily AS
WITH consumed AS (
    SELECT n.consumed_on, n.kind_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label, sum(c.weight) AS sources_consumed
    FROM silver.note_current n JOIN silver.vault_note_class c ON c.note_key = n.note_key
    WHERE n.note_type = 'source' AND NOT n.is_deleted AND n.consumed_on IS NOT NULL
    GROUP BY n.consumed_on, n.kind_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       c.kind_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label,
       c.sources_consumed,
       d.coverage, 'vault.sources_consumed.daily'::text AS metric_code, 1 AS metric_version
FROM consumed c JOIN gold.vault_knowledge_day d ON d.day = c.consumed_on;
COMMENT ON VIEW gold.vault_sources_consumed_daily IS 'vault.sources_consumed.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_ankified_daily AS
WITH ankified AS (
    SELECT n.ankified_on, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label,
           sum(c.weight) AS notes_ankified,
           COALESCE(sum(c.weight * (n.ankified_on - n.created_on)) FILTER (WHERE n.created_on <= n.ankified_on), 0)
               AS days_to_ankify,
           COALESCE(sum(c.weight) FILTER (WHERE n.created_on <= n.ankified_on), 0) AS with_creation_date
    FROM silver.note_current n JOIN silver.vault_note_class c ON c.note_key = n.note_key
    WHERE n.note_type = 'evergreen' AND NOT n.is_deleted AND n.ankified_on IS NOT NULL
    GROUP BY n.ankified_on, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       a.folder_label, a.archive_label, a.lane_label, a.subject_group_label, a.subject_label, a.topic_label,
       a.notes_ankified, a.days_to_ankify, a.with_creation_date,
       d.coverage, 'vault.ankified.daily'::text AS metric_code, 1 AS metric_version
FROM ankified a JOIN gold.vault_knowledge_day d ON d.day = a.ankified_on;
COMMENT ON VIEW gold.vault_ankified_daily IS 'vault.ankified.daily version 1, see gold.metric.';

-- Each note on each watched day it existed, as it was at the end of that day.
CREATE OR REPLACE VIEW silver.vault_note_day AS
WITH last_of_day AS (
    SELECT DISTINCT ON (f.note_key, d.date_day) f.note_key, d.date_day, f.note_sk, f.size_bytes, k.change_kind_code
    FROM silver.fact_note_state f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE NOT f.is_deleted
    ORDER BY f.note_key, d.date_day, f.ingestion_id DESC
), spans AS (
    SELECT l.*, lead(l.date_day) OVER (PARTITION BY l.note_key ORDER BY l.date_day) AS next_day FROM last_of_day l
)
SELECT s.note_key, o.day, n.note_type, n.ankified_on, s.size_bytes
FROM spans s
JOIN gold.vault_observed_day o ON o.day >= s.date_day AND (s.next_day IS NULL OR o.day < s.next_day)
JOIN silver.dim_note n ON n.note_sk = s.note_sk
WHERE s.change_kind_code <> 'removed' AND NOT COALESCE(n.is_template, false);

-- Placeholders: empty Evergreen files. What became one, stopped being one by being written, or was taken away.
CREATE OR REPLACE VIEW silver.vault_gap_event AS
WITH states AS (
    SELECT f.note_key, f.ingestion_id, d.date_day, k.change_kind_code, f.size_bytes,
           COALESCE(n.note_type = 'evergreen' AND NOT COALESCE(n.is_template, false) AND f.size_bytes = 0
                    AND k.change_kind_code <> 'removed', false) AS is_gap
    FROM silver.fact_note_state f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    JOIN silver.dim_note n ON n.note_sk = f.note_sk
    WHERE NOT f.is_deleted
), followed AS (
    SELECT s.*, COALESCE(lag(s.is_gap) OVER (PARTITION BY s.note_key ORDER BY s.ingestion_id), false) AS was_gap
    FROM states s
)
SELECT note_key, date_day,
       (is_gap AND NOT was_gap AND change_kind_code <> 'baseline')::integer AS added,
       (was_gap AND NOT is_gap AND change_kind_code <> 'removed' AND size_bytes > 0)::integer AS filled,
       (was_gap AND NOT is_gap AND (change_kind_code = 'removed' OR size_bytes = 0))::integer AS removed
FROM followed WHERE is_gap <> was_gap;

CREATE OR REPLACE VIEW gold.vault_knowledge_gaps_daily AS
WITH counted AS (
    SELECT day, note_key, 1 AS open_gaps, 0 AS gaps_added, 0 AS gaps_filled, 0 AS gaps_removed
    FROM silver.vault_note_day WHERE note_type = 'evergreen' AND size_bytes = 0
    UNION ALL
    SELECT date_day, note_key, 0, added, filled, removed FROM silver.vault_gap_event
), summed AS (
    SELECT e.day, c.folder_label, c.lane_label,
           sum(c.weight * e.open_gaps) AS open_gaps, sum(c.weight * e.gaps_added) AS gaps_added,
           sum(c.weight * e.gaps_filled) AS gaps_filled, sum(c.weight * e.gaps_removed) AS gaps_removed
    FROM counted e JOIN silver.vault_note_class c ON c.note_key = e.note_key
    GROUP BY e.day, c.folder_label, c.lane_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.folder_label, s.lane_label,
       s.open_gaps, s.gaps_added, s.gaps_filled, s.gaps_removed,
       d.coverage, 'vault.knowledge_gaps.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_observed_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_knowledge_gaps_daily IS 'vault.knowledge_gaps.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_ankification_daily AS
WITH held AS (
    SELECT n.day, n.note_key,
           COALESCE(n.ankified_on <= n.day, false) AS is_ankified,
           COALESCE(n.ankified_on <= n.day AND EXISTS (
               SELECT 1 FROM silver.fact_note_state f JOIN silver.dim_date x USING (date_sk)
               WHERE f.note_key = n.note_key AND NOT f.is_deleted AND f.body_changed
                 AND x.date_day > n.ankified_on AND x.date_day <= n.day), false) AS is_changed
    FROM silver.vault_note_day n WHERE n.note_type = 'evergreen' AND n.size_bytes > 0
), summed AS (
    SELECT h.day, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label,
           sum(c.weight) AS evergreen_notes,
           COALESCE(sum(c.weight) FILTER (WHERE h.is_ankified), 0) AS ankified_notes,
           COALESCE(sum(c.weight) FILTER (WHERE h.is_changed), 0) AS changed_since_ankified
    FROM held h JOIN silver.vault_note_class c ON c.note_key = h.note_key
    GROUP BY h.day, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label, c.subject_label, c.topic_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.folder_label, s.archive_label, s.lane_label, s.subject_group_label, s.subject_label, s.topic_label,
       s.evergreen_notes, s.ankified_notes, s.changed_since_ankified,
       d.coverage, 'vault.ankification.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_observed_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_ankification_daily IS 'vault.ankification.daily version 1, see gold.metric.';

-- Measures that say how much there was at the end of a day: over a period they are those of its last day.
CREATE OR REPLACE VIEW gold.metric_stock AS
SELECT * FROM (VALUES
    ('vault.knowledge_gaps.daily', 1, '{open_gaps}'::text[]),
    ('vault.ankification.daily', 1, '{evergreen_notes,ankified_notes,changed_since_ankified}')
) AS s (metric_code, metric_version, stock_measures);
COMMENT ON VIEW gold.metric_stock IS
    'The measures of gold.metric_query that are not added over days: over a period, the value on its last day.';

DROP VIEW IF EXISTS gold.vault_notes_created_daily;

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
WHERE note_key > 0 AND NOT is_deleted AND note_type = 'source' AND consumed_on IS NULL;

-- The definitions: those of V28 with the knowledge flow of the vault.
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

-- The focus at a date: how each signal was spread over the window up to it, and over the window before.
CREATE OR REPLACE FUNCTION gold.focus(last_day date DEFAULT NULL, window_days integer DEFAULT 90,
                                      level text DEFAULT 'group')
RETURNS TABLE (signal text, value_label text, window_first date, window_last date, amount numeric, share numeric,
               previous_amount numeric, previous_share numeric, change_points numeric, items numeric,
               small_sample boolean)
LANGUAGE plpgsql STABLE AS $$
#variable_conflict use_column
DECLARE
    until_day  date := COALESCE(focus.last_day, LEAST((SELECT max(day) FROM gold.anki_day),
                                                  (SELECT max(day) FROM gold.vault_knowledge_day)));
    from_day   date;
    before_day date;
    anki_from  date := (SELECT min(day) FROM gold.anki_day);
    vault_from date := (SELECT min(day) FROM gold.vault_knowledge_day);
BEGIN
    IF focus.level IS NULL OR focus.level NOT IN ('group', 'subject', 'topic') THEN
        RAISE EXCEPTION 'level must be group, subject or topic' USING ERRCODE = '22023';
    END IF;
    IF focus.window_days IS NULL OR focus.window_days NOT BETWEEN 1 AND 3660 THEN
        RAISE EXCEPTION 'window_days must be between 1 and 3660' USING ERRCODE = '22023';
    END IF;
    from_day := until_day - (focus.window_days - 1);
    before_day := from_day - focus.window_days;
    RETURN QUERY
    WITH activity AS (
        SELECT 'study_time'::text AS signal, a.day, a.subject_group_label, a.subject_label, a.topic_label,
               a.study_seconds AS amount, a.answers AS items
        FROM gold.anki_study_time_split_daily a WHERE a.day BETWEEN before_day AND until_day
        UNION ALL
        SELECT 'cards_started', s.day, s.subject_group_label, s.subject_label, s.topic_label,
               s.cards_started, s.cards_started
        FROM gold.anki_cards_started_split_daily s WHERE s.day BETWEEN before_day AND until_day
        UNION ALL
        SELECT 'cards_created', n.day, n.subject_group_label, n.subject_label, n.topic_label,
               n.cards_created, n.cards_created
        FROM gold.anki_cards_created_daily n WHERE n.day BETWEEN before_day AND until_day
        UNION ALL
        SELECT 'evergreen_created', e.day, e.subject_group_label, e.subject_label, e.topic_label,
               e.notes_created, e.notes_created
        FROM gold.vault_notes_created_split_daily e
        WHERE e.day BETWEEN before_day AND until_day AND e.note_type_label = 'Evergreen' AND focus.level <> 'topic'
        UNION ALL
        SELECT 'evergreen_ankified', k.day, k.subject_group_label, k.subject_label, k.topic_label,
               k.notes_ankified, k.notes_ankified
        FROM gold.vault_ankified_daily k WHERE k.day BETWEEN before_day AND until_day AND focus.level <> 'topic'
        UNION ALL
        SELECT 'sources_consumed', c.day, c.subject_group_label, c.subject_label, c.topic_label,
               c.sources_consumed, c.sources_consumed
        FROM gold.vault_sources_consumed_daily c WHERE c.day BETWEEN before_day AND until_day AND focus.level = 'topic'
    ), split AS (
        SELECT a.signal,
               CASE focus.level WHEN 'group' THEN a.subject_group_label WHEN 'subject' THEN a.subject_label
                                ELSE a.topic_label END AS value_label,
               COALESCE(sum(a.amount) FILTER (WHERE a.day >= from_day), 0) AS amount,
               COALESCE(sum(a.amount) FILTER (WHERE a.day < from_day), 0) AS previous_amount,
               COALESCE(sum(a.items) FILTER (WHERE a.day >= from_day), 0) AS items,
               COALESCE(sum(a.items) FILTER (WHERE a.day < from_day), 0) AS previous_items
        FROM activity a GROUP BY 1, 2
    ), shared AS (
        -- The window before is unknown, not empty, unless the signal's source reaches back to its first day.
        SELECT s.*, s.amount / NULLIF(sum(s.amount) OVER w, 0) AS share,
               CASE WHEN before_day >= CASE WHEN s.signal IN ('study_time', 'cards_started', 'cards_created') THEN anki_from ELSE vault_from END
                    THEN s.previous_amount / NULLIF(sum(s.previous_amount) OVER w, 0) END AS previous_share
        FROM split s WINDOW w AS (PARTITION BY s.signal)
    )
    SELECT s.signal, s.value_label, from_day, until_day, round(s.amount, 3), round(s.share, 4),
           CASE WHEN before_day >= CASE WHEN s.signal IN ('study_time', 'cards_started', 'cards_created') THEN anki_from ELSE vault_from END
                THEN round(s.previous_amount, 3) END, round(s.previous_share, 4),
           round((s.share - s.previous_share) * 100, 1), round(s.items, 3),
           greatest(s.items, s.previous_items) < 30
    FROM shared s
    ORDER BY s.signal, s.share DESC NULLS LAST, s.value_label;
END $$;
COMMENT ON FUNCTION gold.focus(date, integer, text) IS
    'learning.focus version 2: each group''s, subject''s or topic''s share of each signal in the window of days ending '
    'on last_day, and its change in percentage points from the window before. Signals: study_time, cards_started and '
    'cards_created of Anki; evergreen_created and evergreen_ankified of the vault by group and subject; '
    'sources_consumed by topic. They are separate. Subjects and groups are those of today. small_sample: fewer than '
    '30 items in both windows.';

SELECT gold.grant_readers();
