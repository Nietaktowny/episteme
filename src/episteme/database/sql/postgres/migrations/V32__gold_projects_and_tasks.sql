-- Projects and tasks: projects and their log, tasks created, completed and overdue, and the notes written, split.
-- See docs/metrics.md and docs/gold.md. May run again for a second Episteme schema in the same database.
-- Silver gains what a project note states: rebuild silver after this, so that history has it too.
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS log_days date[] NOT NULL DEFAULT '{}';
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS dod_boxes integer;
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS dod_ticked integer;
COMMENT ON COLUMN silver.dim_note.log_days IS 'Of a project: the days of the dated headings under "## Log".';
COMMENT ON COLUMN silver.dim_note.dod_boxes IS 'Of a project: the checkboxes under "## Definition of Done".';
COMMENT ON COLUMN silver.dim_note.dod_ticked IS 'Of a project: those of dod_boxes that are ticked.';
SELECT silver.add_dimension_contract('note');

-- Each observed change of a project's file, with what the project said before it.
CREATE OR REPLACE VIEW silver.vault_project_state AS
SELECT f.note_key, f.ingestion_id, d.date_day, k.change_kind_code, f.body_changed, n.status, n.log_days, n.dod_boxes,
       n.dod_ticked,
       lag(n.status) OVER w AS status_before, lag(n.log_days) OVER w AS log_days_before
FROM silver.fact_note_state f
JOIN silver.dim_change_kind k USING (change_kind_sk)
JOIN silver.dim_date d USING (date_sk)
JOIN silver.dim_note n ON n.note_sk = f.note_sk
JOIN silver.note_current c ON c.note_key = f.note_key AND c.declared_type = 'project' AND NOT COALESCE(c.is_template, false)
WHERE NOT f.is_deleted
WINDOW w AS (PARTITION BY f.note_key ORDER BY f.ingestion_id);
COMMENT ON VIEW silver.vault_project_state IS 'One row per observed change of a project''s file, with its state before.';

-- Days for which the vault states dates of projects and tasks too; before the first observation they are partial.
CREATE OR REPLACE VIEW gold.vault_work_day AS
WITH bounds AS (
    SELECT o.first_day, o.last_day,
           LEAST(o.first_day,
                 (SELECT min(LEAST(n.created_on, n.closed_on, (SELECT min(x) FROM unnest(n.log_days) AS x)))
                  FROM silver.note_current n
                  WHERE n.declared_type = 'project' AND NOT n.is_deleted AND NOT COALESCE(n.is_template, false)),
                 (SELECT min(created_on) FROM silver.task_current WHERE task_key > 0),
                 (SELECT min(completed_day) FROM silver.task_completion)) AS earliest_day
    FROM silver.vault_observed o
)
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       CASE WHEN d.date_day > b.first_day AND d.date_day < b.last_day THEN 'covered' ELSE 'partial' END AS coverage
FROM bounds b JOIN silver.dim_date d ON d.date_day BETWEEN b.earliest_day AND b.last_day;
COMMENT ON VIEW gold.vault_work_day IS
    'One row per day from the earliest date the vault states for projects and tasks to its latest publication.';

CREATE OR REPLACE VIEW gold.vault_projects_daily AS
WITH last_of_day AS (
    SELECT DISTINCT ON (note_key, date_day) * FROM silver.vault_project_state ORDER BY note_key, date_day, ingestion_id DESC
), spans AS (
    SELECT l.*, lead(l.date_day) OVER (PARTITION BY l.note_key ORDER BY l.date_day) AS next_day FROM last_of_day l
), held AS (
    SELECT d.day, COALESCE(initcap(s.status), 'Not set') AS status_label, c.lane_label,
           CASE WHEN n.is_archived THEN 'Archived' ELSE 'Not archived' END AS archive_label,
           count(*)::numeric AS projects, COALESCE(sum(s.dod_boxes), 0)::numeric AS dod_boxes,
           COALESCE(sum(s.dod_ticked), 0)::numeric AS dod_ticked
    FROM spans s
    JOIN gold.vault_observed_day d ON d.day >= s.date_day AND (s.next_day IS NULL OR d.day < s.next_day)
    JOIN silver.note_current n ON n.note_key = s.note_key
    JOIN silver.lane_current c ON c.lane_key = n.lane_key
    WHERE s.change_kind_code <> 'removed'
    GROUP BY 1, 2, 3, 4
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       h.status_label, h.lane_label, h.archive_label, h.projects, h.dod_boxes, h.dod_ticked,
       d.coverage, 'vault.projects.daily'::text AS metric_code, 1 AS metric_version
FROM held h JOIN gold.vault_observed_day d ON d.day = h.day;
COMMENT ON VIEW gold.vault_projects_daily IS 'vault.projects.daily version 1, see gold.metric.';

-- Projects that are done or abandoned: the day they closed, empty if unknown.
CREATE OR REPLACE VIEW silver.vault_project_closing AS
WITH seen AS (
    -- The latest time a project was seen to go from open to closed.
    SELECT note_key, max(date_day) AS date_day FROM silver.vault_project_state
    WHERE status IN ('done', 'abandoned') AND status_before IN ('active', 'paused')
    GROUP BY note_key
)
SELECT n.note_key, n.status, n.created_on,
       CASE WHEN n.closed_on <= o.last_day THEN n.closed_on ELSE s.date_day END AS closed_day
FROM silver.note_current n
CROSS JOIN silver.vault_observed o
LEFT JOIN seen s ON s.note_key = n.note_key
WHERE n.note_key > 0 AND n.declared_type = 'project' AND NOT n.is_deleted AND NOT COALESCE(n.is_template, false)
  AND n.status IN ('done', 'abandoned');

CREATE OR REPLACE VIEW gold.vault_project_events_daily AS
WITH event AS (
    SELECT c.created_day AS day, c.note_key, 1 AS started, 0 AS done, 0 AS abandoned, 0 AS paused, 0 AS resumed,
           0 AS days_to_close, 0 AS closed_with_start
    FROM silver.note_creation c
    JOIN silver.note_current n ON n.note_key = c.note_key AND n.declared_type = 'project'
    WHERE c.created_day IS NOT NULL
    UNION ALL
    SELECT closed_day, note_key, 0, (status = 'done')::integer, (status = 'abandoned')::integer, 0, 0,
           COALESCE(closed_day - CASE WHEN created_on <= closed_day THEN created_on END, 0),
           COALESCE(created_on <= closed_day, false)::integer
    FROM silver.vault_project_closing WHERE closed_day IS NOT NULL
    UNION ALL
    SELECT date_day, note_key, 0, 0, 0, (status = 'paused')::integer, (status = 'active')::integer, 0, 0
    FROM silver.vault_project_state
    WHERE (status_before = 'active' AND status = 'paused') OR (status_before = 'paused' AND status = 'active')
), summed AS (
    SELECT e.day, l.lane_label,
           sum(e.started)::numeric AS projects_started, sum(e.done)::numeric AS projects_done,
           sum(e.abandoned)::numeric AS projects_abandoned, sum(e.paused)::numeric AS projects_paused,
           sum(e.resumed)::numeric AS projects_resumed, sum(e.days_to_close)::numeric AS days_to_close,
           sum(e.closed_with_start)::numeric AS closed_with_start_date
    FROM event e
    JOIN silver.note_current n ON n.note_key = e.note_key
    JOIN silver.lane_current l ON l.lane_key = n.lane_key
    GROUP BY e.day, l.lane_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.lane_label, s.projects_started, s.projects_done, s.projects_abandoned, s.projects_paused, s.projects_resumed,
       s.days_to_close, s.closed_with_start_date,
       d.coverage, 'vault.project_events.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_work_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_project_events_daily IS 'vault.project_events.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_project_updates_daily AS
WITH project AS (
    SELECT n.note_key, n.note_label AS project_label, l.lane_label,
           CASE WHEN n.is_archived THEN 'Archived' ELSE 'Not archived' END AS archive_label, n.log_days
    FROM silver.note_current n JOIN silver.lane_current l ON l.lane_key = n.lane_key
    WHERE n.note_key > 0 AND n.declared_type = 'project' AND NOT COALESCE(n.is_template, false)
), entry AS (
    SELECT p.note_key, e.day, e.day - lag(e.day) OVER (PARTITION BY p.note_key ORDER BY e.day) AS gap
    FROM project p
    JOIN silver.note_current n ON n.note_key = p.note_key AND NOT n.is_deleted
    CROSS JOIN LATERAL unnest(p.log_days) AS e (day)
    CROSS JOIN silver.vault_observed o
    WHERE e.day <= o.last_day
), edited AS (
    -- Days on which the text of a project changed and no log entry appeared.
    SELECT note_key, date_day AS day
    FROM silver.vault_project_state
    WHERE change_kind_code IN ('changed', 'renamed')
    GROUP BY note_key, date_day
    HAVING bool_or(body_changed) AND NOT bool_or(NOT log_days <@ COALESCE(log_days_before, '{}'))
), event AS (
    SELECT note_key, day, 1 AS entries, COALESCE(gap, 0) AS gap, (gap IS NOT NULL)::integer AS with_previous, 0 AS other
    FROM entry
    UNION ALL
    SELECT note_key, day, 0, 0, 0, 1 FROM edited
), summed AS (
    SELECT e.day, p.project_label, p.lane_label, p.archive_label,
           sum(e.entries)::numeric AS log_entries, sum(e.gap)::numeric AS days_since_previous,
           sum(e.with_previous)::numeric AS with_previous, sum(e.other)::numeric AS changed_without_entry
    FROM event e JOIN project p ON p.note_key = e.note_key
    GROUP BY e.day, p.project_label, p.lane_label, p.archive_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.project_label, s.lane_label, s.archive_label,
       s.log_entries, s.days_since_previous, s.with_previous, s.changed_without_entry,
       d.coverage, 'vault.project_updates.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_work_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_project_updates_daily IS 'vault.project_updates.daily version 1, see gold.metric.';

-- Every observed change of a task, with its dates, and the change before it.
CREATE OR REPLACE VIEW silver.vault_task_state AS
SELECT f.task_key, f.ingestion_id, d.date_day, k.change_kind_code, s.task_status_code,
       due.date_day AS due_on,
       CASE s.task_status_code WHEN 'done' THEN done.date_day WHEN 'cancelled' THEN cancelled.date_day END AS closed_on,
       lag(due.date_day) OVER w AS due_before,
       lead(d.date_day) OVER w AS next_day,
       lead(CASE s.task_status_code WHEN 'done' THEN done.date_day WHEN 'cancelled' THEN cancelled.date_day END) OVER w
           AS next_closed_on,
       row_number() OVER w = 1 AS is_first
FROM silver.fact_task_change f
JOIN silver.dim_change_kind k USING (change_kind_sk)
JOIN silver.dim_task_status s USING (task_status_sk)
JOIN silver.dim_date d USING (date_sk)
LEFT JOIN silver.dim_date due ON due.date_sk = f.due_date_sk AND f.due_date_sk > 0
LEFT JOIN silver.dim_date done ON done.date_sk = f.done_date_sk AND f.done_date_sk > 0
LEFT JOIN silver.dim_date cancelled ON cancelled.date_sk = f.cancelled_date_sk AND f.cancelled_date_sk > 0
WHERE NOT f.is_deleted AND f.task_key > 0
WINDOW w AS (PARTITION BY f.task_key ORDER BY f.ingestion_id);
COMMENT ON VIEW silver.vault_task_state IS 'One row per observed change of a task: status and dates, and its neighbours.';

CREATE OR REPLACE VIEW silver.vault_task_class AS
SELECT t.task_key, t.priority_label, l.lane_label, t.created_on
FROM silver.task_current t
LEFT JOIN silver.note_current n ON n.note_key = t.note_key
JOIN silver.lane_current l ON l.lane_key = COALESCE(n.lane_key, -1)
WHERE t.task_key > 0;

-- One row per task that was ever in the vault: the day it was created, empty if unknown.
CREATE OR REPLACE VIEW silver.vault_task_creation AS
SELECT t.task_key,
       CASE WHEN t.created_on <= o.last_day THEN t.created_on
            WHEN s.change_kind_code = 'added' THEN s.date_day END AS created_day,
       CASE WHEN t.created_on <= o.last_day THEN 'stated'
            WHEN s.change_kind_code = 'added' THEN 'observed' END AS basis
FROM silver.task_current t
JOIN silver.vault_task_state s ON s.task_key = t.task_key AND s.is_first
CROSS JOIN silver.vault_observed o
WHERE s.task_status_code IS DISTINCT FROM 'non_task';

CREATE OR REPLACE VIEW gold.vault_tasks_created_daily AS
WITH created AS (
    SELECT c.created_day, k.lane_label, k.priority_label, count(*)::numeric AS tasks_created,
           count(*) FILTER (WHERE c.basis = 'stated')::numeric AS dated_by_vault,
           count(*) FILTER (WHERE c.basis = 'observed')::numeric AS dated_by_observation
    FROM silver.vault_task_creation c JOIN silver.vault_task_class k ON k.task_key = c.task_key
    WHERE c.created_day IS NOT NULL
    GROUP BY c.created_day, k.lane_label, k.priority_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       c.lane_label, c.priority_label, c.tasks_created, c.dated_by_vault, c.dated_by_observation,
       d.coverage, 'vault.tasks_created.daily'::text AS metric_code, 1 AS metric_version
FROM created c JOIN gold.vault_work_day d ON d.day = c.created_day;
COMMENT ON VIEW gold.vault_tasks_created_daily IS 'vault.tasks_created.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_task_days_daily AS
WITH active AS (
    SELECT created_day, created_day - lag(created_day) OVER (ORDER BY created_day) AS gap
    FROM (SELECT DISTINCT created_day FROM silver.vault_task_creation WHERE created_day IS NOT NULL) days
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       (a.created_day IS NOT NULL)::integer AS new_task_days, 1 AS days,
       COALESCE(a.gap, 0) AS days_since_previous, (a.gap IS NOT NULL)::integer AS with_previous,
       d.coverage, 'vault.task_days.daily'::text AS metric_code, 1 AS metric_version
FROM gold.vault_work_day d LEFT JOIN active a ON a.created_day = d.day;
COMMENT ON VIEW gold.vault_task_days_daily IS 'vault.task_days.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_tasks_done_daily AS
WITH latest AS (
    SELECT DISTINCT ON (task_key) task_key, due_on FROM silver.vault_task_state
    WHERE change_kind_code <> 'removed' ORDER BY task_key, ingestion_id DESC
), completed AS (
    SELECT t.completed_day, k.lane_label, k.priority_label, count(*)::numeric AS tasks_completed,
           count(*) FILTER (WHERE t.basis = 'stated')::numeric AS dated_by_vault,
           count(*) FILTER (WHERE t.basis = 'observed')::numeric AS dated_by_observation,
           count(l.due_on)::numeric AS completed_with_due_date,
           count(*) FILTER (WHERE t.completed_day <= l.due_on)::numeric AS completed_on_time,
           count(*) FILTER (WHERE t.completed_day > l.due_on)::numeric AS completed_late,
           COALESCE(sum(t.completed_day - l.due_on) FILTER (WHERE t.completed_day > l.due_on), 0)::numeric AS days_late
    FROM silver.task_completion t
    JOIN silver.vault_task_class k ON k.task_key = t.task_key
    LEFT JOIN latest l ON l.task_key = t.task_key
    WHERE t.completed_day IS NOT NULL
    GROUP BY t.completed_day, k.lane_label, k.priority_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       c.lane_label, c.priority_label, c.tasks_completed, c.dated_by_vault, c.dated_by_observation,
       c.completed_with_due_date, c.completed_on_time, c.completed_late, c.days_late,
       d.coverage, 'vault.tasks_completed.daily'::text AS metric_code, 2 AS metric_version
FROM completed c JOIN gold.vault_work_day d ON d.day = c.completed_day;
COMMENT ON VIEW gold.vault_tasks_done_daily IS 'vault.tasks_completed.daily version 2, see gold.metric.';

-- The days on which a task was open past its due date: from first_day up to but not including until_day, if closed.
CREATE OR REPLACE VIEW silver.vault_task_overdue AS
WITH span AS (
    -- Watched: while open, as the latest copy of the vault showed it, until it closed.
    SELECT s.task_key, s.due_on, greatest(s.due_on + 1, s.date_day) AS first_day,
           LEAST(s.next_day, s.next_closed_on) AS until_day
    FROM silver.vault_task_state s
    WHERE s.change_kind_code <> 'removed' AND s.task_status_code IN ('todo', 'in_progress') AND s.due_on IS NOT NULL
    UNION ALL
    -- Before: what the first copy of a task states.
    SELECT s.task_key, s.due_on, greatest(s.due_on + 1, t.created_on),
           CASE WHEN s.task_status_code IN ('todo', 'in_progress') THEN s.date_day ELSE s.closed_on END
    FROM silver.vault_task_state s
    JOIN silver.task_current t ON t.task_key = s.task_key
    WHERE s.is_first AND s.due_on IS NOT NULL
      AND ((s.task_status_code IN ('todo', 'in_progress') AND s.change_kind_code = 'baseline')
           OR (s.task_status_code IN ('done', 'cancelled') AND s.closed_on IS NOT NULL))
)
SELECT task_key, due_on, first_day, until_day FROM span WHERE until_day IS NULL OR first_day < until_day;
COMMENT ON VIEW silver.vault_task_overdue IS 'When tasks were open past their due date.';

CREATE OR REPLACE VIEW gold.vault_tasks_overdue_daily AS
WITH event AS (
    SELECT d.day, s.task_key, 1 AS overdue, d.day - s.due_on AS overdue_days, 0 AS moved, 0 AS days_moved
    FROM silver.vault_task_overdue s
    JOIN gold.vault_work_day d ON d.day >= s.first_day AND (s.until_day IS NULL OR d.day < s.until_day)
    UNION ALL
    SELECT date_day, task_key, 0, 0, 1, due_on - due_before
    FROM silver.vault_task_state
    WHERE change_kind_code = 'changed' AND due_on <> due_before
), summed AS (
    SELECT e.day, k.lane_label, k.priority_label, sum(e.overdue)::numeric AS overdue_tasks,
           sum(e.overdue_days)::numeric AS overdue_days, sum(e.moved)::numeric AS due_dates_moved,
           sum(e.days_moved)::numeric AS days_moved
    FROM event e JOIN silver.vault_task_class k ON k.task_key = e.task_key
    GROUP BY e.day, k.lane_label, k.priority_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.lane_label, s.priority_label, s.overdue_tasks, s.overdue_days, s.due_dates_moved, s.days_moved,
       d.coverage, 'vault.tasks_overdue.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_work_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_tasks_overdue_daily IS 'vault.tasks_overdue.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_notes_written_split_daily AS
WITH written AS (
    SELECT DISTINCT ON (d.date_day, f.note_key) d.date_day, f.note_key, n.note_type_label
    FROM silver.fact_note_state f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    JOIN silver.dim_note n ON n.note_sk = f.note_sk
    WHERE NOT f.is_deleted AND NOT COALESCE(n.is_template, false)
      AND (k.change_kind_code = 'added' OR (k.change_kind_code IN ('changed', 'renamed') AND f.body_changed))
    ORDER BY d.date_day, f.note_key, f.ingestion_id DESC
), summed AS (
    SELECT w.date_day, w.note_type_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label,
           c.subject_label, c.topic_label, sum(c.weight) AS note_days
    FROM written w JOIN silver.vault_note_class c ON c.note_key = w.note_key
    GROUP BY w.date_day, w.note_type_label, c.folder_label, c.archive_label, c.lane_label, c.subject_group_label,
             c.subject_label, c.topic_label
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.note_type_label, s.folder_label, s.archive_label, s.lane_label, s.subject_group_label, s.subject_label,
       s.topic_label, s.note_days,
       d.coverage, 'vault.notes_written.daily'::text AS metric_code, 2 AS metric_version
FROM summed s JOIN gold.vault_observed_day d ON d.day = s.date_day;
COMMENT ON VIEW gold.vault_notes_written_split_daily IS 'vault.notes_written.daily version 2, see gold.metric.';

DROP VIEW IF EXISTS gold.vault_tasks_completed_daily;
DROP VIEW IF EXISTS gold.vault_notes_written_daily;

CREATE OR REPLACE VIEW gold.metric_stock AS
SELECT * FROM (VALUES
    ('vault.projects.daily', 1, '{projects,dod_boxes,dod_ticked}'::text[]),
    ('vault.tasks_overdue.daily', 1, '{overdue_tasks,overdue_days}'),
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

-- The definitions: those of V31 with projects and tasks.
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
     'vault_notes_written_split_daily')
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
     '[]')
) AS q (metric_code, metric_version, source_code, coverage_relation, measures, dimensions, ratios);
COMMENT ON VIEW gold.metric_query IS
    'One row per metric of gold.metric: its source, the view of its covered days, additive measures, dimensions and ratios.';

SELECT gold.grant_readers();
