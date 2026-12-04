-- Daily notes and weekly reviews. See docs/metrics.md and docs/gold.md. May run again for a second Episteme schema in
-- the same database. Silver gains what these notes state: rebuild silver after this, so that history has it too.
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS thought_words integer;
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS review_words integer;
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS range_start_on date;
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS range_end_on date;
COMMENT ON COLUMN silver.dim_note.thought_words IS 'Of a daily note: the words under "# Thoughts", without the template''s placeholder; empty without that heading.';
COMMENT ON COLUMN silver.dim_note.review_words IS 'Of a weekly review: the words under "# My review", without headings and quoted questions; empty without that heading.';
COMMENT ON COLUMN silver.dim_note.range_start_on IS 'The first day a note says it covers (start_range).';
COMMENT ON COLUMN silver.dim_note.range_end_on IS 'The last day a note says it covers (end_range).';
SELECT silver.add_dimension_contract('note');

-- One row per day that has a daily note now, archived too. A daily note is a note of that type named by its day; a copy
-- with a number after the day is of the same day. Several notes of a day are copies, mostly: the day has the words of
-- the one with most.
CREATE OR REPLACE VIEW silver.vault_daily_note AS
SELECT d.date_day AS day, count(*) AS notes, COALESCE(max(n.thought_words), 0) AS words
FROM silver.note_current n
CROSS JOIN silver.vault_observed o
JOIN silver.dim_date d ON to_char(d.date_day, 'YYYY-MM-DD') = substring(n.title FROM '^(\d{4}-\d{2}-\d{2})( \d+)?$') AND d.date_day <= o.last_day
WHERE n.note_key > 0 AND NOT n.is_deleted AND NOT COALESCE(n.is_template, false) AND n.note_type = 'daily_note'
GROUP BY d.date_day;
COMMENT ON VIEW silver.vault_daily_note IS 'One row per day with a daily note in the vault.';

-- One row per weekly review in the vault now. Its day is the created date it states, else the date in its name.
CREATE OR REPLACE VIEW silver.vault_review AS
SELECT n.note_key, n.note_label AS review_label, d.date_day AS day,
       CASE WHEN n.range_end_on >= n.range_start_on THEN n.range_start_on END AS start_on,
       CASE WHEN n.range_end_on >= n.range_start_on THEN n.range_end_on END AS end_on,
       n.review_words
FROM silver.note_current n
CROSS JOIN silver.vault_observed o
JOIN silver.dim_date d ON d.date_day <= o.last_day
 AND to_char(d.date_day, 'YYYY-MM-DD') = COALESCE(to_char(n.created_on, 'YYYY-MM-DD'), substring(n.title FROM '\d{4}-\d{2}-\d{2}'))
WHERE n.note_key > 0 AND NOT n.is_deleted AND NOT COALESCE(n.is_template, false) AND n.note_type = 'weekly_review';
COMMENT ON VIEW silver.vault_review IS 'One row per weekly review in the vault.';

-- Days from the first daily note or weekly review to the latest publication. Before the first observation they hold
-- only the notes the vault still has.
CREATE OR REPLACE VIEW gold.vault_journal_day AS
WITH bounds AS (
    SELECT o.first_day, o.last_day,
           LEAST(o.first_day, (SELECT min(day) FROM silver.vault_daily_note),
                 (SELECT min(day) FROM silver.vault_review)) AS earliest_day
    FROM silver.vault_observed o
)
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       CASE WHEN d.date_day > b.first_day AND d.date_day < b.last_day THEN 'covered' ELSE 'partial' END AS coverage
FROM bounds b JOIN silver.dim_date d ON d.date_day BETWEEN b.earliest_day AND b.last_day;
COMMENT ON VIEW gold.vault_journal_day IS
    'One row per day from the first daily note or weekly review to the latest publication of the vault.';

CREATE OR REPLACE VIEW gold.vault_daily_notes_daily AS
WITH noted AS (
    SELECT day, notes, words, day - lag(day) OVER (ORDER BY day) AS gap FROM silver.vault_daily_note
), written AS (
    SELECT day, day - lag(day) OVER (ORDER BY day) AS gap FROM silver.vault_daily_note WHERE words > 0
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       1 AS days, (n.day IS NOT NULL)::integer AS days_with_note, (w.day IS NOT NULL)::integer AS days_with_own_text,
       COALESCE(n.notes, 0) AS daily_notes, COALESCE(n.words, 0) AS words,
       COALESCE(n.gap, 0) AS days_since_previous_note, (n.gap IS NOT NULL)::integer AS with_previous_note,
       COALESCE(w.gap, 0) AS days_since_previous_written, (w.gap IS NOT NULL)::integer AS with_previous_written,
       d.coverage, 'vault.daily_notes.daily'::text AS metric_code, 1 AS metric_version
FROM gold.vault_journal_day d
LEFT JOIN noted n ON n.day = d.day
LEFT JOIN written w ON w.day = d.day
WHERE d.day >= (SELECT min(day) FROM silver.vault_daily_note);
COMMENT ON VIEW gold.vault_daily_notes_daily IS 'vault.daily_notes.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_reviews_daily AS
WITH ordered AS (
    SELECT r.*, r.day - lag(r.day) OVER (ORDER BY r.day, r.note_key) AS gap FROM silver.vault_review r
), ranged AS (
    -- Against the review whose range ends before this one's.
    SELECT note_key, start_on - lag(end_on) OVER (ORDER BY end_on, start_on, note_key) - 1 AS between_days
    FROM silver.vault_review WHERE start_on IS NOT NULL
), covered AS (
    SELECT r.note_key, count(n.day) AS daily_notes, count(n.day) FILTER (WHERE n.words > 0) AS written
    FROM silver.vault_review r
    LEFT JOIN silver.vault_daily_note n ON n.day BETWEEN r.start_on AND r.end_on
    WHERE r.start_on IS NOT NULL
    GROUP BY r.note_key
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       o.review_label,
       1 AS reviews, (o.start_on IS NOT NULL)::integer AS with_range,
       COALESCE(o.end_on - o.start_on + 1, 0) AS range_days, COALESCE(c.daily_notes, 0) AS daily_notes_covered,
       COALESCE(c.written, 0) AS written_days_covered,
       COALESCE(o.gap, 0) AS days_since_previous, (o.gap IS NOT NULL)::integer AS with_previous,
       GREATEST(COALESCE(g.between_days, 0), 0) AS days_not_covered,
       GREATEST(-COALESCE(g.between_days, 0), 0) AS days_covered_twice,
       (g.between_days IS NOT NULL)::integer AS with_previous_range,
       (o.review_words IS NOT NULL)::integer AS with_my_review,
       COALESCE(o.review_words > 0, false)::integer AS my_review_filled,
       COALESCE(o.review_words, 0) AS my_review_words,
       d.coverage, 'vault.reviews.daily'::text AS metric_code, 1 AS metric_version
FROM ordered o
JOIN gold.vault_journal_day d ON d.day = o.day
LEFT JOIN ranged g ON g.note_key = o.note_key
LEFT JOIN covered c ON c.note_key = o.note_key;
COMMENT ON VIEW gold.vault_reviews_daily IS 'vault.reviews.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_review_age_daily AS
WITH review AS MATERIALIZED (SELECT day, end_on FROM silver.vault_review)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       d.day - r.day AS days_since_review,
       d.day - e.end_on AS days_since_covered,
       d.coverage, 'vault.review_age.daily'::text AS metric_code, 1 AS metric_version
FROM gold.vault_journal_day d
CROSS JOIN LATERAL (SELECT max(day) AS day FROM review WHERE day <= d.day) r
CROSS JOIN LATERAL (SELECT max(end_on) AS end_on FROM review WHERE day <= d.day) e
WHERE r.day IS NOT NULL;
COMMENT ON VIEW gold.vault_review_age_daily IS 'vault.review_age.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.metric_stock AS
SELECT * FROM (VALUES
    ('vault.projects.daily', 1, '{projects,dod_boxes,dod_ticked}'::text[]),
    ('vault.tasks_overdue.daily', 1, '{overdue_tasks,overdue_days}'),
    ('vault.review_age.daily', 1, '{days_since_review,days_since_covered}'),
    ('anki.cards_held.daily', 1, '{mature_cards,young_cards}'),
    ('anki.backlog.daily', 1, '{due_cards,overdue_cards,overdue_days}'),
    ('anki.collection_size.daily', 1, '{cards}'),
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
FROM silver.card_current WHERE card_key > 0 AND is_inferred
UNION ALL
SELECT 'anki.cards_held.daily', 'Cards deleted before Episteme first saw the collection: counted only up to their last review.',
       count(*)
FROM silver.card_current WHERE card_key > 0 AND is_inferred
UNION ALL
SELECT 'vault.project_events.daily', 'Projects done or abandoned that state no closed_date and were not seen closing.',
       count(*)
FROM silver.vault_project_closing WHERE closed_day IS NULL
UNION ALL
SELECT 'vault.tasks_created.daily', 'Tasks without a created date that were there when the vault was first observed.',
       count(*)
FROM silver.vault_task_creation WHERE created_day IS NULL
UNION ALL
SELECT 'vault.tasks_overdue.daily',
       'Tasks with a due date that were closed without a date of closing when first observed: how long they were overdue is unknown.',
       count(*)
FROM silver.vault_task_state
WHERE is_first AND due_on IS NOT NULL AND task_status_code IN ('done', 'cancelled') AND closed_on IS NULL;

-- The definitions: those of V32 with daily notes and weekly reviews.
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
    ('anki.cards_held.daily', 1, 'Anki cards held',
     'Cards whose interval at the end of a day was at least 21 days (mature), and those from 1 to 20 days (young).',
     'Episteme owner', 'One Anki day and split',
     'The Anki day of the review log entry, or of the copy of the collection, that showed the interval',
     'As is: today''s deck, tags and subject groups. Cards deleted before Episteme saw them are Unknown.',
     'The interval of a card as the latest review log entry or copy of the collection up to the day showed it. Entries of cramming (kind Filtered without an ease) change nothing. A card that is new, in learning or relearning steps, or reset, is neither. Suspended cards count. A deleted card counts until Episteme saw it gone; one deleted before Episteme saw it, only up to its last review.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. Before the first copy, states are rebuilt from the review log alone, so a card with an interval but no history appears with the first copy. See gold.metric_exclusion.',
     'anki_cards_held_daily'),
    ('anki.backlog.daily', 1, 'Anki backlog',
     'Cards due at the end of a day, those overdue, and the days these are overdue.',
     'Episteme owner', 'One Anki day and split',
     'The Anki day, with the state of the latest copy of the collection taken up to it',
     'As is: today''s deck, tags and subject groups',
     'Learning, review and relearning cards due on or before the day that are neither suspended nor buried. Overdue: due before the day. A card in a filtered deck counts by the date it is due in its own deck.',
     'From the first copy of the collection Episteme took in to the latest; both are partial. Earlier days are unknown. A covered day without a row for a split had none there. Work done after the latest copy of a day shows the next day.',
     'anki_backlog_daily'),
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
    ('vault.projects.daily', 1, 'Projects',
     'Projects in the vault at the end of a day, and the boxes of their definition of done.',
     'Episteme owner', 'One day, status, lane and archived',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'Status and boxes as of the day; the projects present lane and folder',
     'Notes that declare the type project, without templates. Boxes are the checkboxes under the heading "## Definition of Done".',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'vault_projects_daily'),
    ('vault.project_events.daily', 1, 'Daily project events',
     'Projects started, done, abandoned, paused and resumed, and the days from start to close.',
     'Episteme owner', 'One day and lane',
     'The day the vault states, else the day Episteme observed the event; calendar days of Europe/Warsaw',
     'As is: the projects present lane',
     'Started: the created date. Done and abandoned: projects with that status now, on their closed_date, else on the day they were seen to go from active or paused. Paused and resumed: seen changes between active and paused. Days to close are of projects that state a created date.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what the vault still states, and are partial. Pauses are known only from the first observation. See gold.metric_exclusion.',
     'vault_project_events_daily'),
    ('vault.project_updates.daily', 1, 'Daily project updates',
     'Dated log entries of projects, the days since the one before, and days of other changes of a projects text.',
     'Episteme owner', 'One day and project',
     'The day the vault states, else the day Episteme observed the event; calendar days of Europe/Warsaw',
     'As is: the projects present name, lane and folder',
     'An entry is a day with a heading under "## Log" that begins with a date, as the project states now; entries after the latest publication do not count. Changed without entry: a watched day on which the text changed and no new entry appeared.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what the vault still states, and are partial. Changes without an entry are known only from the first observation.',
     'vault_project_updates_daily'),
    ('vault.tasks_created.daily', 1, 'Daily tasks created',
     'Tasks with an id by the day they were created.',
     'Episteme owner', 'One day, lane and priority',
     'The day the vault states, else the day Episteme observed the event; calendar days of Europe/Warsaw',
     'As is: the tasks present priority and the lane of its note',
     'Tasks of the Tasks plugin with an id, also those since removed. A checkbox marked as no task does not count.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what the vault still states, and are partial. See gold.metric_exclusion.',
     'vault_tasks_created_daily'),
    ('vault.task_days.daily', 1, 'Days with new tasks',
     'Days with at least one new task, the days they are out of, and the days between them.',
     'Episteme owner', 'One day',
     'The day the vault states, else the day Episteme observed the event; calendar days of Europe/Warsaw',
     'None: days do not add up over lanes',
     'The tasks of vault.tasks_created.daily. The days since the previous day with a new task are counted on the later one.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what the vault still states, and are partial.',
     'vault_task_days_daily'),
    ('vault.tasks_completed.daily', 2, 'Daily tasks completed',
     'Tasks by the day they were completed, those with a due date, on time and late, and the days late.',
     'Episteme owner', 'One day, lane and priority',
     'The day the vault states, else the day Episteme observed the event; calendar days of Europe/Warsaw',
     'As is: the tasks present priority, due date and the lane of its note',
     'Tasks whose latest status is done, also those since removed. On time: completed on or before the due date.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what the vault still states, and are partial. See gold.metric_exclusion.',
     'vault_tasks_done_daily'),
    ('vault.tasks_overdue.daily', 1, 'Overdue tasks',
     'Tasks open past their due date at the end of a day, the days they are overdue, and due dates moved.',
     'Episteme owner', 'One day, lane and priority',
     'The day the vault states, else the day Episteme observed the event; calendar days of Europe/Warsaw',
     'The due date as of the day; the tasks present priority and the lane of its note',
     'Tasks to do or in progress with a due date before the day. Before the first observation a task counts from its due date, and its created date if later, until its stated done or cancelled date, with the due date it had when first seen. Moved: a watched change of a due date, and by how many days, later positive.',
     'Days after the first observation and before the latest publication are covered. Earlier days hold only what the vault still states, and are partial. Moved due dates are known only from the first observation. See gold.metric_exclusion.',
     'vault_tasks_overdue_daily'),
    ('vault.notes_written.daily', 2, 'Daily notes written',
     'Notes added or whose text changed, counted once per note and day: a sum over days counts note-days.',
     'Episteme owner', 'One day, note type and split with written notes',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'Note type as of the day; the notes present folder, lane, domain, topics and subject group. A note with several topics is split equally.',
     'Notes without templates. A change of properties alone does not count.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown. A covered day without a row for a split had none there.',
     'vault_notes_written_split_daily'),
    ('vault.daily_notes.daily', 1, 'Daily notes',
     'Days with a daily note, days with own text under Thoughts, the words there, and the days between such days.',
     'Episteme owner', 'One day',
     'The day the note is of, as the vault states it; calendar days of Europe/Warsaw',
     'None',
     'Notes of type daily_note named by a day, archived too, without templates, as the vault has them now. Several notes of one day count as one day, with the words of the one that has most, as they are mostly copies. Own text is at least one word under "# Thoughts" besides the templates placeholder; headings and code blocks are not words. Days since the previous day with a note, or with own text, are counted on the later one.',
     'From the first daily note or weekly review to the latest publication. Days after the first observation and before the latest publication are covered; earlier days hold only the notes the vault still has, and are partial.',
     'vault_daily_notes_daily'),
    ('vault.reviews.daily', 1, 'Weekly reviews',
     'Weekly reviews, the days and daily notes each covers, the days since the one before and between their ranges, and whether My review is filled in.',
     'Episteme owner', 'One day and review',
     'The day the note is of, as the vault states it; calendar days of Europe/Warsaw',
     'The reviews present name',
     'Notes of type weekly_review as the vault has them now, on their created date, else the date in their name. Covered days and daily notes are of the range from start_range to end_range, both included, of reviews that state one. Days not covered, or covered twice, are against the range that ends before. My review is filled in with at least one word under "# My review" besides headings and quoted questions; reviews without that heading are not counted for it.',
     'From the first daily note or weekly review to the latest publication. Days after the first observation and before the latest publication are covered; earlier days hold only the notes the vault still has, and are partial.',
     'vault_reviews_daily'),
    ('vault.review_age.daily', 1, 'Days since a weekly review',
     'At the end of a day, the days since the latest weekly review and since the last day a review covers.',
     'Episteme owner', 'One day',
     'The day the note is of, as the vault states it; calendar days of Europe/Warsaw',
     'None',
     'The reviews of vault.reviews.daily up to the day. Days since covered are empty until a review states a range.',
     'From the first daily note or weekly review to the latest publication. Days after the first observation and before the latest publication are covered; earlier days hold only the notes the vault still has, and are partial.',
     'vault_review_age_daily')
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
    ('anki.cards_held.daily', 1,
     'anki', 'anki_day',
     '{mature_cards,young_cards}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}', '[]'),
    ('anki.backlog.daily', 1,
     'anki', 'anki_observed_day',
     '{due_cards,overdue_cards,overdue_days}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label}',
     '[{"name": "mean_days_overdue", "numerator": "overdue_days", "denominator": "overdue_cards", "min_denominator": 30}]'),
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
    ('vault.projects.daily', 1,
     'obsidian', 'vault_observed_day',
     '{projects,dod_boxes,dod_ticked}', '{status_label,lane_label,archive_label}',
     '[{"name": "dod_ticked_share", "numerator": "dod_ticked", "denominator": "dod_boxes", "min_denominator": 30}]'),
    ('vault.project_events.daily', 1,
     'obsidian', 'vault_work_day',
     '{projects_started,projects_done,projects_abandoned,projects_paused,projects_resumed,days_to_close,closed_with_start_date}', '{lane_label}',
     '[{"name": "mean_days_to_close", "numerator": "days_to_close", "denominator": "closed_with_start_date", "min_denominator": 30}]'),
    ('vault.project_updates.daily', 1,
     'obsidian', 'vault_work_day',
     '{log_entries,days_since_previous,with_previous,changed_without_entry}', '{project_label,lane_label,archive_label}',
     '[{"name": "mean_days_between_entries", "numerator": "days_since_previous", "denominator": "with_previous", "min_denominator": 30}]'),
    ('vault.tasks_created.daily', 1,
     'obsidian', 'vault_work_day',
     '{tasks_created,dated_by_vault,dated_by_observation}', '{lane_label,priority_label}',
     '[]'),
    ('vault.task_days.daily', 1,
     'obsidian', 'vault_work_day',
     '{new_task_days,days,days_since_previous,with_previous}', '{}',
     '[{"name": "share_of_days", "numerator": "new_task_days", "denominator": "days", "min_denominator": 30}, {"name": "mean_days_between", "numerator": "days_since_previous", "denominator": "with_previous", "min_denominator": 30}]'),
    ('vault.tasks_completed.daily', 2,
     'obsidian', 'vault_work_day',
     '{tasks_completed,dated_by_vault,dated_by_observation,completed_with_due_date,completed_on_time,completed_late,days_late}', '{lane_label,priority_label}',
     '[{"name": "on_time_share", "numerator": "completed_on_time", "denominator": "completed_with_due_date", "min_denominator": 30}, {"name": "mean_days_late", "numerator": "days_late", "denominator": "completed_late", "min_denominator": 30}]'),
    ('vault.tasks_overdue.daily', 1,
     'obsidian', 'vault_work_day',
     '{overdue_tasks,overdue_days,due_dates_moved,days_moved}', '{lane_label,priority_label}',
     '[{"name": "mean_days_overdue", "numerator": "overdue_days", "denominator": "overdue_tasks", "min_denominator": 30}]'),
    ('vault.notes_written.daily', 2,
     'obsidian', 'vault_observed_day',
     '{note_days}', '{note_type_label,folder_label,archive_label,lane_label,subject_group_label,subject_label,topic_label}',
     '[]'),
    ('vault.daily_notes.daily', 1,
     'obsidian', 'vault_journal_day',
     '{days,days_with_note,days_with_own_text,daily_notes,words,days_since_previous_note,with_previous_note,days_since_previous_written,with_previous_written}', '{}',
     '[{"name": "share_with_note", "numerator": "days_with_note", "denominator": "days", "min_denominator": 30}, {"name": "share_with_own_text", "numerator": "days_with_own_text", "denominator": "days_with_note", "min_denominator": 30}, {"name": "mean_words", "numerator": "words", "denominator": "days_with_own_text", "min_denominator": 30}, {"name": "mean_days_between_notes", "numerator": "days_since_previous_note", "denominator": "with_previous_note", "min_denominator": 30}, {"name": "mean_days_between_written", "numerator": "days_since_previous_written", "denominator": "with_previous_written", "min_denominator": 30}]'),
    ('vault.reviews.daily', 1,
     'obsidian', 'vault_journal_day',
     '{reviews,with_range,range_days,daily_notes_covered,written_days_covered,days_since_previous,with_previous,days_not_covered,days_covered_twice,with_previous_range,with_my_review,my_review_filled,my_review_words}', '{review_label}',
     '[{"name": "mean_range_days", "numerator": "range_days", "denominator": "with_range", "min_denominator": 30}, {"name": "mean_daily_notes_covered", "numerator": "daily_notes_covered", "denominator": "with_range", "min_denominator": 30}, {"name": "share_of_days_with_note", "numerator": "daily_notes_covered", "denominator": "range_days", "min_denominator": 30}, {"name": "mean_days_between", "numerator": "days_since_previous", "denominator": "with_previous", "min_denominator": 30}, {"name": "my_review_filled_share", "numerator": "my_review_filled", "denominator": "with_my_review", "min_denominator": 30}]'),
    ('vault.review_age.daily', 1,
     'obsidian', 'vault_journal_day',
     '{days_since_review,days_since_covered}', '{}',
     '[]')
) AS q (metric_code, metric_version, source_code, coverage_relation, measures, dimensions, ratios);
COMMENT ON VIEW gold.metric_query IS
    'One row per metric of gold.metric: its source, the view of its covered days, additive measures, dimensions and ratios.';

SELECT gold.grant_readers();
