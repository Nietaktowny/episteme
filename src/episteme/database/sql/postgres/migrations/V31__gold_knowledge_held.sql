-- Knowledge held: cards by their interval on a date, and the cards due. See docs/metrics.md and docs/gold.md.
-- May run again for a second Episteme schema in the same database.

-- The days on which a card became young (an interval of 1 to 20 days), mature (21 or more) or neither.
CREATE OR REPLACE VIEW silver.anki_card_stage AS
WITH known AS (
    -- What the review log says the interval became, and what each copy of the collection showed.
    SELECT f.card_key, d.date_day, f.reviewed_at AS known_at, f.review_id AS known_order,
           CASE WHEN f.interval_days >= 21 THEN 'mature' WHEN f.interval_days >= 1 THEN 'young' ELSE 'neither' END AS stage
    FROM silver.fact_review f
    JOIN silver.dim_review_kind k USING (review_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE NOT f.is_deleted AND f.date_sk > 0 AND f.card_key > 0 AND f.interval_days IS NOT NULL
      AND NOT (k.review_kind_code = 3 AND f.ease_permille IS NULL)
    UNION ALL
    SELECT c.card_key, d.date_day, c.observed_at, c.ingestion_id,
           CASE WHEN state.card_state_code = 2 AND c.interval_days >= 21 THEN 'mature'
                WHEN state.card_state_code = 2 AND c.interval_days >= 1 THEN 'young' ELSE 'neither' END
    FROM silver.fact_card_change c
    JOIN silver.dim_change_kind kind USING (change_kind_sk)
    JOIN silver.dim_card_state state USING (card_state_sk)
    JOIN silver.dim_date d USING (date_sk)
    WHERE NOT c.is_deleted AND c.date_sk > 0 AND c.card_key > 0 AND kind.change_kind_code <> 'removed'
), answered AS (
    SELECT DISTINCT ON (card_key, date_day) card_key, date_day, stage
    FROM known
    ORDER BY card_key, date_day, known_at DESC, known_order DESC
), gone AS (
    -- A card seen to be deleted ends that day; one deleted unseen existed for certain up to its last review.
    SELECT k.card_key,
           COALESCE(removed.date_day, CASE WHEN k.is_inferred THEN last.date_day + 1 END) AS date_day
    FROM silver.card_current k
    LEFT JOIN (
        SELECT c.card_key, max(d.date_day) AS date_day
        FROM silver.fact_card_change c
        JOIN silver.dim_change_kind kind USING (change_kind_sk)
        JOIN silver.dim_date d USING (date_sk)
        WHERE NOT c.is_deleted AND kind.change_kind_code = 'removed'
        GROUP BY c.card_key
    ) removed ON removed.card_key = k.card_key
    LEFT JOIN (SELECT card_key, max(date_day) AS date_day FROM answered GROUP BY card_key) last
        ON last.card_key = k.card_key
    WHERE k.card_key > 0 AND k.is_deleted
), event AS (
    SELECT a.card_key, a.date_day, a.stage
    FROM answered a LEFT JOIN gone g ON g.card_key = a.card_key
    WHERE g.date_day IS NULL OR a.date_day < g.date_day
    UNION ALL
    SELECT card_key, date_day, 'neither' FROM gone WHERE date_day IS NOT NULL
), compared AS (
    SELECT card_key, date_day, stage,
           COALESCE(lag(stage) OVER (PARTITION BY card_key ORDER BY date_day), 'neither') AS stage_before
    FROM event
)
SELECT card_key, date_day, stage, stage_before FROM compared WHERE stage <> stage_before;
COMMENT ON VIEW silver.anki_card_stage IS
    'One row per card and day on which its stage changed: young, mature or neither, by the latest the review log or a copy showed.';

CREATE OR REPLACE VIEW gold.anki_cards_held_daily AS
WITH delta AS (
    SELECT s.date_day, c.subject_group_label, c.subject_label, c.topic_label, c.deck_label, c.root_deck_label, c.origin_label,
           sum(c.weight * ((s.stage = 'mature')::integer - (s.stage_before = 'mature')::integer)) AS mature,
           sum(c.weight * ((s.stage = 'young')::integer - (s.stage_before = 'young')::integer)) AS young
    FROM silver.anki_card_stage s
    JOIN silver.anki_card_class c ON c.card_key = s.card_key
    GROUP BY s.date_day, c.subject_group_label, c.subject_label, c.topic_label, c.deck_label, c.root_deck_label, c.origin_label
), running AS (
    SELECT x.date_day, x.subject_group_label, x.subject_label, x.topic_label, x.deck_label, x.root_deck_label, x.origin_label, round(sum(x.mature) OVER w, 9) AS mature_cards,
           round(sum(x.young) OVER w, 9) AS young_cards, lead(x.date_day) OVER w AS next_day
    FROM delta x
    WINDOW w AS (PARTITION BY x.subject_group_label, x.subject_label, x.topic_label, x.deck_label, x.root_deck_label, x.origin_label ORDER BY x.date_day)
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       r.subject_group_label, r.subject_label, r.topic_label, r.deck_label, r.root_deck_label, r.origin_label,
       r.mature_cards, r.young_cards,
       d.coverage, 'anki.cards_held.daily'::text AS metric_code, 1 AS metric_version
FROM running r
JOIN gold.anki_day d ON d.day >= r.date_day AND (r.next_day IS NULL OR d.day < r.next_day)
WHERE r.mature_cards <> 0 OR r.young_cards <> 0;
COMMENT ON VIEW gold.anki_cards_held_daily IS 'anki.cards_held.daily version 1, see gold.metric.';

-- From each copy of the collection until the next that changed the card: the day it is due, if it can come up.
CREATE OR REPLACE VIEW silver.anki_card_due AS
WITH latest AS (
    SELECT DISTINCT ON (c.card_key, d.date_day) c.card_key, d.date_day,
           CASE WHEN kind.change_kind_code <> 'removed' AND availability.card_availability_code = 'active'
                     AND state.card_state_code IN (1, 2, 3)
                THEN COALESCE(c.due_date, silver.anki_day(c.due_at, o.rollover_hour)) END AS due_day
    FROM silver.fact_card_change c
    JOIN silver.dim_change_kind kind USING (change_kind_sk)
    JOIN silver.dim_card_state state USING (card_state_sk)
    JOIN silver.dim_card_availability availability USING (card_availability_sk)
    JOIN silver.dim_date d USING (date_sk)
    CROSS JOIN silver.anki_collection_current o
    WHERE NOT c.is_deleted AND c.date_sk > 0 AND c.card_key > 0
    ORDER BY c.card_key, d.date_day, c.ingestion_id DESC
), span AS (
    SELECT card_key, date_day, due_day, lead(date_day) OVER (PARTITION BY card_key ORDER BY date_day) AS next_day
    FROM latest
)
SELECT card_key, greatest(date_day, due_day) AS first_day, next_day, due_day
FROM span
WHERE due_day IS NOT NULL AND (next_day IS NULL OR greatest(date_day, due_day) < next_day);
COMMENT ON VIEW silver.anki_card_due IS
    'The days on which a card was due: from first_day up to but not including next_day, if there is one.';

CREATE OR REPLACE VIEW gold.anki_backlog_daily AS
WITH due AS (
    SELECT d.day, c.subject_group_label, c.subject_label, c.topic_label, c.deck_label, c.root_deck_label, c.origin_label,
           sum(c.weight) AS due_cards,
           COALESCE(sum(c.weight) FILTER (WHERE d.day > s.due_day), 0) AS overdue_cards,
           sum(c.weight * (d.day - s.due_day)) AS overdue_days
    FROM silver.anki_card_due s
    JOIN gold.anki_observed_day d ON d.day >= s.first_day AND (s.next_day IS NULL OR d.day < s.next_day)
    JOIN silver.anki_card_class c ON c.card_key = s.card_key
    GROUP BY d.day, c.subject_group_label, c.subject_label, c.topic_label, c.deck_label, c.root_deck_label, c.origin_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       r.subject_group_label, r.subject_label, r.topic_label, r.deck_label, r.root_deck_label, r.origin_label,
       r.due_cards, r.overdue_cards, r.overdue_days,
       d.coverage, 'anki.backlog.daily'::text AS metric_code, 1 AS metric_version
FROM due r JOIN gold.anki_observed_day d ON d.day = r.day;
COMMENT ON VIEW gold.anki_backlog_daily IS 'anki.backlog.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.metric_stock AS
SELECT * FROM (VALUES
    ('anki.cards_held.daily', 1, '{mature_cards,young_cards}'::text[]),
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
FROM silver.card_current WHERE card_key > 0 AND is_inferred;

-- The definitions: those of V30 with the knowledge held.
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
    ('vault.tasks_completed.daily', 1,
     'obsidian', 'vault_dated_day',
     '{tasks_completed,dated_by_vault,dated_by_observation}', '{lane_label}', '[]'),
    ('vault.notes_written.daily', 1,
     'obsidian', 'vault_observed_day',
     '{note_days}', '{note_type_label,lane_label}', '[]')
) AS q (metric_code, metric_version, source_code, coverage_relation, measures, dimensions, ratios);
COMMENT ON VIEW gold.metric_query IS
    'One row per metric of gold.metric: its source, the view of its covered days, additive measures, dimensions and ratios.';

SELECT gold.grant_readers();
