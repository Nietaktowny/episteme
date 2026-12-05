-- Vault and Anki health: findings and ages, with history. See docs/metrics.md and docs/gold.md. May run again for a
-- second Episteme schema in the same database. Silver gains what a note states and when a finding ended: rebuild
-- silver after this, so that history has it too. Episteme records what it finds; it gives no severity or limit.
ALTER TABLE silver.reject ADD COLUMN IF NOT EXISTS resolved_ingestion_id bigint;
COMMENT ON COLUMN silver.reject.resolved_ingestion_id IS 'The ingestion that no longer showed the finding; empty while it lasts.';
CREATE OR REPLACE TRIGGER guard_row BEFORE UPDATE ON silver.reject
    FOR EACH ROW EXECUTE FUNCTION silver.guard_row('resolved_ingestion_id');
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS last_reviewed_on date;
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS review_cycle text;
ALTER TABLE silver.dim_note ADD COLUMN IF NOT EXISTS parent_text text;
COMMENT ON COLUMN silver.dim_note.last_reviewed_on IS 'The day a note says it was last reviewed (last_review).';
COMMENT ON COLUMN silver.dim_note.review_cycle IS 'How often a note says it should be reviewed, as written.';
COMMENT ON COLUMN silver.dim_note.parent_text IS 'The parent a note names, if it is written as one link.';
SELECT silver.add_dimension_contract('note');

-- What an Anki field shows: its text without formatting. An image, sound or video counts as content.
CREATE OR REPLACE FUNCTION silver.field_text(value text) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT btrim(regexp_replace(value, '<(?!img\y|audio\y|video\y|object\y)[^>]*>|&nbsp;|\s+', ' ', 'gi'))
$$;

-- One row per finding from when it appeared until it went. A finding whose value changed, or whose note was renamed,
-- goes on.
CREATE OR REPLACE VIEW silver.finding_episode AS
WITH found AS (
    SELECT r.reject_sk, r.source_system_sk, r.entity, r.natural_key, r.field, r.reason_code, r.rejected_value,
           r.ingestion_id, r.resolved_ingestion_id, r.is_deleted,
           CASE WHEN r.entity = 'note' THEN
               (SELECT n.note_key FROM silver.dim_note n
                WHERE n.note_path = r.natural_key AND n.ingestion_id <= r.ingestion_id
                ORDER BY n.ingestion_id DESC, n.is_deleted LIMIT 1) END AS note_key
    FROM silver.reject r
    WHERE NOT r.is_deleted OR r.resolved_ingestion_id IS NOT NULL
), followed AS (
    SELECT f.*, COALESCE(f.note_key::text, f.natural_key) AS subject,
           (lag(f.resolved_ingestion_id) OVER w IS DISTINCT FROM f.ingestion_id)::integer AS begins
    FROM found f
    WINDOW w AS (PARTITION BY f.source_system_sk, f.entity, COALESCE(f.note_key::text, f.natural_key), f.field,
                              f.reason_code ORDER BY f.ingestion_id, f.reject_sk)
), numbered AS (
    SELECT f.*, sum(begins) OVER (PARTITION BY source_system_sk, entity, subject, field, reason_code
                                  ORDER BY ingestion_id, reject_sk) AS episode
    FROM followed f
)
SELECT source_system_sk, entity, subject, field, reason_code, episode,
       min(ingestion_id) AS opened_ingestion,
       (array_agg(resolved_ingestion_id ORDER BY ingestion_id DESC, reject_sk DESC))[1] AS closed_ingestion,
       (array_agg(natural_key ORDER BY ingestion_id DESC, reject_sk DESC))[1] AS natural_key,
       (array_agg(rejected_value ORDER BY ingestion_id DESC, reject_sk DESC))[1] AS value,
       (array_agg(note_key ORDER BY ingestion_id DESC, reject_sk DESC))[1] AS note_key
FROM numbered
GROUP BY source_system_sk, entity, subject, field, reason_code, episode;
COMMENT ON VIEW silver.finding_episode IS 'One row per finding and the time it lasted.';

-- What a finding is called. old_rule is the health rule of the earlier layers that found the same.
CREATE OR REPLACE FUNCTION silver.finding_code(entity text, field text, reason text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN reason = 'invalid_value' AND field = 'type' THEN 'unknown_type'
        WHEN reason = 'missing_value' AND field = 'created' THEN 'missing_created'
        WHEN reason = 'invalid_value' AND field = 'status' THEN 'invalid_status'
        WHEN reason = 'missing_value' AND field = 'closed_date' THEN 'terminal_without_closed_date'
        WHEN reason = 'unexpected_value' AND field = 'closed_date' THEN 'closed_date_on_open_project'
        WHEN reason IN ('not_canonical_form', 'invalid_value') AND field = 'lane' THEN 'lane_not_a_link'
        WHEN reason = 'unknown_lane' THEN 'unresolved_lane'
        WHEN reason = 'not_canonical_form' AND field = 'parent' THEN 'parent_not_a_link'
        WHEN reason = 'unknown_link' AND field = 'parent' THEN 'unresolved_parent'
        WHEN reason = 'missing_value' AND field = 'kind' THEN 'missing_kind'
        WHEN reason = 'invalid_value' AND field = 'kind' THEN 'invalid_kind'
        WHEN reason = 'invalid_value' AND field = 'year' THEN 'invalid_year'
        WHEN reason = 'not_a_list' AND field = 'topics' THEN 'topics_not_a_list'
        WHEN reason = 'invalid_value' AND field = 'review_cycle' THEN 'invalid_review_cycle'
        WHEN reason = 'missing_value' AND field IN ('start_range', 'end_range') THEN 'missing_range'
        WHEN reason = 'inverted_range' THEN 'inverted_range'
        WHEN reason IN ('not_canonical_form', 'invalid_value') AND field = 'domain' THEN 'invalid_domain_format'
        WHEN reason = 'empty_note' THEN 'unexpected_empty_note'
        ELSE reason END
$$;

CREATE OR REPLACE VIEW silver.finding_kind AS
SELECT * FROM (VALUES
    ('unknown_type', 'Unknown note type', 'R1'),
    ('missing_created', 'No created date', 'R2'),
    ('invalid_status', 'Status the type does not allow', 'R3'),
    ('terminal_without_closed_date', 'Closed project without closing date', 'R4'),
    ('closed_date_on_open_project', 'Open project with closing date', 'R5'),
    ('invalid_date', 'Not a date', 'R6'),
    ('deprecated_property', 'Property no longer used', 'R7'),
    ('lane_not_a_link', 'Lane not written as a link', 'R8'),
    ('unresolved_lane', 'Lane without a lane note', 'R9'),
    ('parent_not_a_link', 'Parent not written as a link', 'R10'),
    ('unresolved_parent', 'Parent link leads nowhere', 'R11'),
    ('missing_kind', 'Source without kind', 'R12'),
    ('invalid_kind', 'Kind not allowed', 'R13'),
    ('invalid_year', 'Not a year', 'R14'),
    ('topics_not_a_list', 'Topics not a list', 'R15'),
    ('invalid_review_cycle', 'Review cycle not allowed', 'R16'),
    ('missing_range', 'Weekly review without range', 'R17'),
    ('inverted_range', 'Range ends before it starts', 'R18'),
    ('invalid_domain_format', 'Domain not in canonical form', 'R19'),
    ('duplicate_content', 'Same text as another note', 'S2'),
    ('untyped_note', 'No type', 'S3'),
    ('unexpected_empty_note', 'Empty file', 'S5'),
    ('duplicate_task_id', 'Task id used twice', 'T2'),
    ('not_canonical_form', 'Value not in canonical form', NULL),
    ('misspelled_value', 'Known misspelling', NULL),
    ('conflicting_values', 'Lane and area disagree', NULL),
    ('invalid_value', 'Value not allowed', NULL),
    ('unreadable_properties', 'Properties cannot be read', NULL),
    ('not_utf8', 'Not UTF-8 text', NULL),
    ('invalid_subject_map', 'Subject groups cannot be read', NULL),
    ('missing_subject_map', 'Subjects note gone', NULL),
    ('no_subject', 'Anki note without domain tag', NULL),
    ('empty_first_field', 'Anki note with an empty first field', NULL),
    ('empty_field', 'Anki note with another empty field', NULL),
    ('duplicate_front', 'Anki notes with the same first field', NULL)
) AS k (finding_code, finding_label, old_rule);

CREATE OR REPLACE VIEW silver.finding_dated AS
WITH observed AS (
    SELECT l.subject AS source_code, f.ingestion_id,
           CASE l.subject WHEN 'anki' THEN silver.anki_day(f.observed_at, c.rollover_hour)
                ELSE (f.observed_at AT TIME ZONE 'Europe/Warsaw')::date END AS day
    FROM silver.load_step l
    JOIN silver.fact_ingestion f ON f.ingestion_id = l.ingestion_id AND NOT f.is_deleted
    LEFT JOIN silver.anki_collection_current c ON true
    -- The steps of the two sources only: other subjects, as the subject groups, take in the same ingestions.
    WHERE l.subject IN ('obsidian', 'anki') AND NOT l.is_deleted
), first_seen AS MATERIALIZED (
    -- The first copy of each source: of Anki, the first that kept the text of notes.
    SELECT 1 AS source_system_sk, min(ingestion_id) AS ingestion_id FROM observed WHERE source_code = 'obsidian'
    UNION ALL
    SELECT 2, min(ingestion_id) FROM silver.dim_anki_note WHERE note_id IS NOT NULL AND fields IS NOT NULL
), last_day AS MATERIALIZED (
    SELECT CASE source_code WHEN 'anki' THEN 2 ELSE 1 END AS source_system_sk, max(day) AS day
    FROM observed GROUP BY 1
)
SELECT e.source_system_sk, e.entity, e.natural_key, e.note_key, e.field, e.value,
       k.finding_code, k.finding_label, k.old_rule,
       o.day AS since_day, c.day AS until_day, e.closed_ingestion,
       COALESCE(c.day, l.day) - o.day AS days_open,
       COALESCE(e.opened_ingestion <= s.ingestion_id, false) AS seen_at_first
FROM silver.finding_episode e
JOIN silver.finding_kind k ON k.finding_code = silver.finding_code(e.entity, e.field, e.reason_code)
JOIN observed o ON o.ingestion_id = e.opened_ingestion
LEFT JOIN observed c ON c.ingestion_id = e.closed_ingestion
LEFT JOIN first_seen s ON s.source_system_sk = e.source_system_sk
JOIN last_day l ON l.source_system_sk = e.source_system_sk;
COMMENT ON VIEW silver.finding_dated IS 'One row per finding with the days it lasted.';

-- Findings of the vault, by the note as it is today.
CREATE OR REPLACE VIEW silver.vault_finding AS
SELECT f.finding_code, f.finding_label, f.old_rule, f.field, f.value, f.since_day, f.until_day, f.days_open,
       f.seen_at_first,
       COALESCE(t.task_label, n.note_label, f.natural_key) AS item_label,
       COALESCE(n.note_type_label, 'Unknown') AS note_type_label,
       COALESCE(NULLIF(n.folder, ''), CASE WHEN n.note_key IS NULL THEN 'Unknown' ELSE 'Vault root' END) AS folder_label,
       CASE WHEN n.is_archived THEN 'Archived' ELSE 'Not archived' END AS archive_label,
       CASE WHEN f.until_day IS NULL THEN 'Open'
            WHEN (SELECT v.is_deleted FROM silver.dim_note v
                  WHERE v.note_key = f.note_key AND v.ingestion_id <= f.closed_ingestion
                  ORDER BY v.ingestion_id DESC LIMIT 1) THEN 'Note gone'
            ELSE 'Gone' END AS state_label
FROM silver.finding_dated f
LEFT JOIN silver.task_current t ON f.entity = 'task' AND t.task_id = f.natural_key AND t.task_key > 0
LEFT JOIN silver.note_current n ON n.note_key = COALESCE(f.note_key, t.note_key) AND n.note_key > 0
WHERE f.source_system_sk = 1;

CREATE OR REPLACE VIEW silver.anki_finding AS
WITH f AS MATERIALIZED (
    SELECT d.*, CASE WHEN d.entity = 'anki_note' THEN d.natural_key::bigint END AS note_id
    FROM silver.finding_dated d WHERE d.source_system_sk = 2
)
SELECT f.finding_code, f.finding_label, f.old_rule, f.field, f.value, f.since_day, f.until_day, f.days_open,
       f.seen_at_first,
       COALESCE(n.anki_note_label, f.natural_key) AS item_label,
       COALESCE(t.anki_note_type_label, 'Unknown') AS note_type_label,
       CASE WHEN f.until_day IS NULL THEN 'Open' WHEN n.is_deleted THEN 'Note gone' ELSE 'Gone' END AS state_label
FROM f
LEFT JOIN silver.anki_note_current n ON n.note_id = f.note_id
LEFT JOIN silver.anki_note_type_current t ON t.anki_note_type_key = n.anki_note_type_key;

CREATE OR REPLACE VIEW gold.vault_findings AS SELECT * FROM silver.vault_finding;
COMMENT ON VIEW gold.vault_findings IS 'One row per finding in the vault: what, in which note or task, since when and until when.';
CREATE OR REPLACE VIEW gold.anki_findings AS SELECT * FROM silver.anki_finding;
COMMENT ON VIEW gold.anki_findings IS 'One row per finding in the Anki collection: what, in which note, since when and until when.';

-- The stock of findings is the running sum of what opened and closed, so that a long history stays cheap.
CREATE OR REPLACE VIEW gold.vault_findings_daily AS
WITH finding AS MATERIALIZED (SELECT * FROM silver.vault_finding), change AS (
    SELECT since_day AS day, finding_label, note_type_label, folder_label, archive_label,
           1 AS held, since_day - DATE '2000-01-01' AS since, (NOT seen_at_first)::integer AS opened, 0 AS closed
    FROM finding
    UNION ALL
    SELECT until_day, finding_label, note_type_label, folder_label, archive_label,
           -1, DATE '2000-01-01' - since_day, 0, 1
    FROM finding WHERE until_day IS NOT NULL
), grouped AS (
    SELECT day, finding_label, note_type_label, folder_label, archive_label, sum(held) AS held, sum(since) AS since,
           sum(opened) AS opened, sum(closed) AS closed
    FROM change GROUP BY 1, 2, 3, 4, 5
), split AS (
    SELECT finding_label, note_type_label, folder_label, archive_label, min(day) AS first_day
    FROM grouped GROUP BY 1, 2, 3, 4
), spread AS (
    SELECT d.day, s.finding_label, s.note_type_label, s.folder_label, s.archive_label,
           sum(COALESCE(g.held, 0)) OVER w AS open_findings, sum(COALESCE(g.since, 0)) OVER w AS since,
           COALESCE(g.opened, 0) AS opened, COALESCE(g.closed, 0) AS closed
    FROM split s
    JOIN gold.vault_observed_day d ON d.day >= s.first_day
    LEFT JOIN grouped g ON g.day = d.day AND g.finding_label = s.finding_label
         AND g.note_type_label = s.note_type_label AND g.folder_label = s.folder_label
         AND g.archive_label = s.archive_label
    WINDOW w AS (PARTITION BY s.finding_label, s.note_type_label, s.folder_label, s.archive_label ORDER BY d.day)
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.finding_label, s.note_type_label, s.folder_label, s.archive_label,
       s.open_findings::numeric AS open_findings,
       (s.open_findings * (s.day - DATE '2000-01-01') - s.since)::numeric AS open_days,
       s.opened::numeric AS findings_opened, s.closed::numeric AS findings_closed,
       d.coverage, 'vault.findings.daily'::text AS metric_code, 1 AS metric_version
FROM spread s JOIN gold.vault_observed_day d ON d.day = s.day
WHERE s.open_findings <> 0 OR s.opened <> 0 OR s.closed <> 0;
COMMENT ON VIEW gold.vault_findings_daily IS 'vault.findings.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.anki_findings_daily AS
WITH finding AS MATERIALIZED (SELECT * FROM silver.anki_finding), change AS (
    SELECT since_day AS day, finding_label, note_type_label,
           1 AS held, since_day - DATE '2000-01-01' AS since, (NOT seen_at_first)::integer AS opened, 0 AS closed
    FROM finding
    UNION ALL
    SELECT until_day, finding_label, note_type_label, -1, DATE '2000-01-01' - since_day, 0, 1
    FROM finding WHERE until_day IS NOT NULL
), grouped AS (
    SELECT day, finding_label, note_type_label, sum(held) AS held, sum(since) AS since, sum(opened) AS opened,
           sum(closed) AS closed
    FROM change GROUP BY 1, 2, 3
), split AS (
    SELECT finding_label, note_type_label, min(day) AS first_day FROM grouped GROUP BY 1, 2
), spread AS (
    SELECT d.day, s.finding_label, s.note_type_label,
           sum(COALESCE(g.held, 0)) OVER w AS open_findings, sum(COALESCE(g.since, 0)) OVER w AS since,
           COALESCE(g.opened, 0) AS opened, COALESCE(g.closed, 0) AS closed
    FROM split s
    JOIN gold.anki_observed_day d ON d.day >= s.first_day
    LEFT JOIN grouped g ON g.day = d.day AND g.finding_label = s.finding_label AND g.note_type_label = s.note_type_label
    WINDOW w AS (PARTITION BY s.finding_label, s.note_type_label ORDER BY d.day)
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.finding_label, s.note_type_label,
       s.open_findings::numeric AS open_findings,
       (s.open_findings * (s.day - DATE '2000-01-01') - s.since)::numeric AS open_days,
       s.opened::numeric AS findings_opened, s.closed::numeric AS findings_closed,
       d.coverage, 'anki.findings.daily'::text AS metric_code, 1 AS metric_version
FROM spread s JOIN gold.anki_observed_day d ON d.day = s.day
WHERE s.open_findings <> 0 OR s.opened <> 0 OR s.closed <> 0;
COMMENT ON VIEW gold.anki_findings_daily IS 'anki.findings.daily version 1, see gold.metric.';

-- Ages in the vault -------------------------------------------------------------------------------------------------

-- Each note as it was at the end of each watched day.
CREATE OR REPLACE VIEW silver.vault_note_held AS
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
SELECT s.note_key, o.day, s.size_bytes, n.note_type, n.declared_type, n.status, n.created_on, n.ankified_on,
       n.log_days, n.review_cycle, n.last_reviewed_on
FROM spans s
JOIN gold.vault_observed_day o ON o.day >= s.date_day AND (s.next_day IS NULL OR o.day < s.next_day)
JOIN silver.dim_note n ON n.note_sk = s.note_sk
WHERE s.change_kind_code <> 'removed' AND NOT COALESCE(n.is_template, false);

-- One row per day and thing that waits in the vault, with the day it began to.
CREATE OR REPLACE VIEW silver.vault_waiting AS
WITH state AS (
    SELECT f.note_key, f.ingestion_id, d.date_day, k.change_kind_code, f.body_changed, n.status, n.declared_type
    FROM silver.fact_note_state f
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_date d USING (date_sk)
    JOIN silver.dim_note n ON n.note_sk = f.note_sk
    WHERE NOT f.is_deleted
), first_seen AS (
    SELECT DISTINCT ON (note_key) note_key, date_day, change_kind_code = 'baseline' AS at_first
    FROM state ORDER BY note_key, ingestion_id
), edit AS (
    SELECT DISTINCT note_key, date_day FROM state WHERE body_changed AND change_kind_code IN ('changed', 'renamed')
), paused AS (
    -- The days on which a project was seen to be paused when it had not been.
    SELECT note_key, date_day, change_kind_code = 'baseline' AS at_first
    FROM (SELECT s.*, lag(status) OVER (PARTITION BY note_key ORDER BY ingestion_id) AS status_before FROM state s) s
    WHERE status = 'paused' AND status_before IS DISTINCT FROM 'paused'
), held AS MATERIALIZED (
    SELECT h.*, f.date_day AS first_day, f.at_first,
           CASE WHEN h.created_on <= h.day THEN h.created_on END AS stated
    FROM silver.vault_note_held h JOIN first_seen f ON f.note_key = h.note_key
)
SELECT h.day, h.note_key, 'Evergreen changed since ankified' AS waiting_label, e.since_day, false AS is_lower_bound
FROM held h
CROSS JOIN LATERAL (SELECT min(date_day) AS since_day FROM edit
                    WHERE edit.note_key = h.note_key AND date_day > h.ankified_on AND date_day <= h.day) e
WHERE h.note_type = 'evergreen' AND h.size_bytes > 0 AND h.ankified_on <= h.day AND e.since_day IS NOT NULL
UNION ALL
SELECT day, note_key, 'Evergreen placeholder open', COALESCE(stated, first_day), stated IS NULL AND at_first
FROM held WHERE note_type = 'evergreen' AND size_bytes = 0
UNION ALL
SELECT day, note_key, 'Meeting in inbox', COALESCE(stated, first_day), stated IS NULL AND at_first
FROM held WHERE note_type = 'meeting' AND status = 'inbox'
UNION ALL
SELECT h.day, h.note_key, 'Active project untouched', COALESCE(t.touched, h.first_day), t.touched IS NULL
FROM held h
CROSS JOIN LATERAL (
    SELECT GREATEST((SELECT max(date_day) FROM edit WHERE edit.note_key = h.note_key AND date_day <= h.day),
                    (SELECT max(x) FROM unnest(h.log_days) AS x WHERE x <= h.day)) AS touched) t
WHERE h.declared_type = 'project' AND h.status = 'active'
UNION ALL
SELECT h.day, h.note_key, 'Project paused', p.date_day, p.at_first
FROM held h
CROSS JOIN LATERAL (SELECT date_day, at_first FROM paused
                    WHERE paused.note_key = h.note_key AND date_day <= h.day ORDER BY date_day DESC LIMIT 1) p
WHERE h.declared_type = 'project' AND h.status = 'paused'
UNION ALL
SELECT day, note_key, 'Since last review (' || review_cycle || ' cycle)', last_reviewed_on, false
FROM held WHERE review_cycle IN ('weekly', 'monthly') AND last_reviewed_on <= day;
COMMENT ON VIEW silver.vault_waiting IS 'One row per day and note that waits for something, with the day it began to.';

CREATE OR REPLACE VIEW gold.vault_ages_daily AS
WITH summed AS (
    SELECT w.day, w.waiting_label, COALESCE(NULLIF(n.folder, ''), 'Vault root') AS folder_label,
           CASE WHEN n.is_archived THEN 'Archived' ELSE 'Not archived' END AS archive_label, l.lane_label,
           count(*)::numeric AS waiting_items, sum(w.day - w.since_day)::numeric AS waiting_days,
           count(*) FILTER (WHERE w.is_lower_bound)::numeric AS at_least
    FROM silver.vault_waiting w
    JOIN silver.note_current n ON n.note_key = w.note_key
    JOIN silver.lane_current l ON l.lane_key = n.lane_key
    GROUP BY 1, 2, 3, 4, 5
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.waiting_label, s.folder_label, s.archive_label, s.lane_label, s.waiting_items, s.waiting_days, s.at_least,
       d.coverage, 'vault.ages.daily'::text AS metric_code, 1 AS metric_version
FROM summed s JOIN gold.vault_observed_day d ON d.day = s.day;
COMMENT ON VIEW gold.vault_ages_daily IS 'vault.ages.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.vault_ages AS
SELECT w.waiting_label, n.note_label AS item_label, COALESCE(NULLIF(n.folder, ''), 'Vault root') AS folder_label,
       CASE WHEN n.is_archived THEN 'Archived' ELSE 'Not archived' END AS archive_label,
       w.since_day, w.day - w.since_day AS waiting_days, w.is_lower_bound
FROM silver.vault_waiting w
JOIN silver.vault_observed o ON o.last_day = w.day
JOIN silver.note_current n ON n.note_key = w.note_key;
COMMENT ON VIEW gold.vault_ages IS 'What waits in the vault on its latest observed day, and since when.';

-- Anki cards: new and suspended ones that wait, and lapses ----------------------------------------------------------

CREATE OR REPLACE VIEW gold.anki_card_health_daily AS
WITH copy AS (
    SELECT DISTINCT ON (c.card_key, silver.anki_day(c.observed_at, w.rollover_hour))
           c.card_key, silver.anki_day(c.observed_at, w.rollover_hour) AS day, c.ingestion_id,
           k.change_kind_code, s.card_state_code = 0 AS is_new, a.card_availability_code = 'suspended' AS is_suspended,
           COALESCE(c.lapses, 0) AS lapses
    FROM silver.fact_card_change c
    CROSS JOIN silver.anki_collection_current w
    JOIN silver.dim_change_kind k USING (change_kind_sk)
    JOIN silver.dim_card_state s USING (card_state_sk)
    JOIN silver.dim_card_availability a USING (card_availability_sk)
    WHERE NOT c.is_deleted AND c.card_key > 0
    ORDER BY c.card_key, silver.anki_day(c.observed_at, w.rollover_hour), c.ingestion_id DESC
), run AS (
    SELECT c.*, (is_suspended AND NOT COALESCE(lag(is_suspended) OVER w, false))::integer AS begins
    FROM copy c WINDOW w AS (PARTITION BY card_key ORDER BY day)
), since AS (
    SELECT r.*, max(CASE WHEN begins = 1 THEN day END) OVER w AS suspended_since,
           max(CASE WHEN begins = 1 AND change_kind_code = 'baseline' THEN day END) OVER w AS baseline_since
    FROM run r WINDOW w AS (PARTITION BY card_key ORDER BY day)
), held AS (
    SELECT s.card_key, s.day, lead(s.day) OVER (PARTITION BY s.card_key ORDER BY s.day) AS next_day,
           s.change_kind_code <> 'removed' AS is_held,
           s.is_new::integer AS is_new,
           CASE WHEN s.is_new THEN (k.created_at AT TIME ZONE 'Europe/Warsaw')::date - DATE '2000-01-01' ELSE 0 END
               AS new_since,
           s.is_suspended::integer AS is_suspended,
           CASE WHEN s.is_suspended THEN s.suspended_since - DATE '2000-01-01' ELSE 0 END AS suspended_since,
           (s.is_suspended AND s.suspended_since = s.baseline_since)::integer AS suspended_at_least,
           s.lapses,
           CASE WHEN s.lapses = 0 THEN 'None' WHEN s.lapses = 1 THEN '1' WHEN s.lapses <= 3 THEN '2-3'
                WHEN s.lapses <= 7 THEN '4-7' ELSE '8 or more' END AS lapses_label
    FROM since s JOIN silver.card_current k ON k.card_key = s.card_key
), span AS (
    SELECT h.*, c.subject_group_label, c.subject_label, c.topic_label, c.deck_label, c.root_deck_label, c.origin_label,
           c.weight
    FROM held h JOIN silver.anki_card_class c ON c.card_key = h.card_key
    WHERE h.is_held
), change AS (
    SELECT t.day, subject_group_label, subject_label, topic_label, deck_label, root_deck_label, origin_label,
           lapses_label, t.sign * weight AS cards, t.sign * weight * is_new AS new_cards,
           t.sign * weight * is_new * new_since AS new_since, t.sign * weight * is_suspended AS suspended_cards,
           t.sign * weight * suspended_since AS suspended_since, t.sign * weight * suspended_at_least AS at_least,
           t.sign * weight * (lapses > 0)::integer AS lapsed_cards, t.sign * weight * lapses AS lapses
    FROM span CROSS JOIN LATERAL (VALUES (span.day, 1), (span.next_day, -1)) AS t (day, sign)
    WHERE t.day IS NOT NULL
), grouped AS (
    SELECT day, subject_group_label, subject_label, topic_label, deck_label, root_deck_label, origin_label,
           lapses_label, sum(cards) AS cards, sum(new_cards) AS new_cards, sum(new_since) AS new_since,
           sum(suspended_cards) AS suspended_cards, sum(suspended_since) AS suspended_since, sum(at_least) AS at_least,
           sum(lapsed_cards) AS lapsed_cards, sum(lapses) AS lapses
    FROM change GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
), split AS (
    SELECT subject_group_label, subject_label, topic_label, deck_label, root_deck_label, origin_label, lapses_label,
           min(day) AS first_day
    FROM grouped GROUP BY 1, 2, 3, 4, 5, 6, 7
), spread AS (
    SELECT d.day, s.subject_group_label, s.subject_label, s.topic_label, s.deck_label, s.root_deck_label,
           s.origin_label, s.lapses_label,
           sum(COALESCE(g.cards, 0)) OVER w AS cards, sum(COALESCE(g.new_cards, 0)) OVER w AS new_cards,
           sum(COALESCE(g.new_since, 0)) OVER w AS new_since,
           sum(COALESCE(g.suspended_cards, 0)) OVER w AS suspended_cards,
           sum(COALESCE(g.suspended_since, 0)) OVER w AS suspended_since,
           sum(COALESCE(g.at_least, 0)) OVER w AS at_least, sum(COALESCE(g.lapsed_cards, 0)) OVER w AS lapsed_cards,
           sum(COALESCE(g.lapses, 0)) OVER w AS lapses
    FROM split s
    JOIN gold.anki_observed_day d ON d.day >= s.first_day
    LEFT JOIN grouped g ON g.day = d.day AND g.subject_group_label = s.subject_group_label
         AND g.subject_label = s.subject_label AND g.topic_label = s.topic_label AND g.deck_label = s.deck_label
         AND g.root_deck_label = s.root_deck_label AND g.origin_label = s.origin_label
         AND g.lapses_label = s.lapses_label
    WINDOW w AS (PARTITION BY s.subject_group_label, s.subject_label, s.topic_label, s.deck_label, s.root_deck_label,
                              s.origin_label, s.lapses_label ORDER BY d.day)
)
SELECT d.day, d.day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort, d.month_label, d.month_sort,
       d.year_label, d.year_sort,
       s.subject_group_label, s.subject_label, s.topic_label, s.deck_label, s.root_deck_label, s.origin_label,
       s.lapses_label,
       round(s.cards, 6) AS cards, round(s.new_cards, 6) AS new_cards,
       round(s.new_cards * (s.day - DATE '2000-01-01') - s.new_since, 6) AS new_waiting_days,
       round(s.suspended_cards, 6) AS suspended_cards,
       round(s.suspended_cards * (s.day - DATE '2000-01-01') - s.suspended_since, 6) AS suspended_days,
       round(s.at_least, 6) AS suspended_at_least, round(s.lapsed_cards, 6) AS lapsed_cards,
       round(s.lapses, 6) AS lapses,
       d.coverage, 'anki.card_health.daily'::text AS metric_code, 1 AS metric_version
FROM spread s JOIN gold.anki_observed_day d ON d.day = s.day
WHERE round(s.cards, 6) <> 0;
COMMENT ON VIEW gold.anki_card_health_daily IS 'anki.card_health.daily version 1, see gold.metric.';

CREATE OR REPLACE VIEW gold.metric_stock AS
SELECT * FROM (VALUES
    ('vault.projects.daily', 1, '{projects,dod_boxes,dod_ticked}'::text[]),
    ('vault.tasks_overdue.daily', 1, '{overdue_tasks,overdue_days}'),
    ('vault.review_age.daily', 1, '{days_since_review,days_since_covered}'),
    ('vault.findings.daily', 1, '{open_findings,open_days}'),
    ('anki.findings.daily', 1, '{open_findings,open_days}'),
    ('vault.ages.daily', 1, '{waiting_items,waiting_days,at_least}'),
    ('anki.card_health.daily', 1,
     '{cards,new_cards,new_waiting_days,suspended_cards,suspended_days,suspended_at_least,lapsed_cards,lapses}'),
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

-- The definitions: those of V33 with vault and Anki health.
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
     'vault_review_age_daily'),
    ('vault.findings.daily', 1, 'Vault findings',
     'Findings about notes and tasks open at the end of a day, the days they have been open, and those that appeared and went.',
     'Episteme owner', 'One day, finding and split',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'The notes present type, folder and archived',
     'What silver cannot take as written, and what the health rules of the earlier layers asked of properties and structure; one row per finding in gold.vault_findings. Findings present at the first observation are not counted as appeared; their days open are counted from it. A finding whose value changes, or whose note is renamed, goes on. Episteme gives findings no severity or limit.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown.',
     'vault_findings_daily'),
    ('anki.findings.daily', 1, 'Anki findings',
     'Findings about Anki notes open at the end of a day, the days they have been open, and those that appeared and went.',
     'Episteme owner', 'One day, finding and note type',
     'The Anki day of the copy of the collection',
     'The notes present note type',
     'Notes without a domain:: tag, with an empty first field, with another empty field, and notes of one note type with the same first field. A field is empty without text, image, sound or video. One row per finding in gold.anki_findings; those present when the text of notes was first seen are not counted as appeared. A finding whose value changes, or whose note is renamed, goes on. Episteme gives findings no severity or limit.',
     'From the first copy of the collection to the latest; both are partial. Earlier days are unknown.',
     'anki_findings_daily'),
    ('vault.ages.daily', 1, 'Waiting in the vault',
     'Notes that wait at the end of a day, and for how many days.',
     'Episteme owner', 'One day, kind of waiting and split',
     'The day Episteme observed the vault, in Europe/Warsaw',
     'The notes present folder, archived and lane',
     'Ankified Evergreen notes since their text first changed after the ankified date; empty Evergreen placeholders and meetings in status inbox since their created date; active projects since the latest change of text or dated log entry; paused projects since they were seen to be paused; notes with a review cycle since their last review. Where the vault states no such day, since the first observation, counted in at_least. Ankification and overdue tasks have their own metrics.',
     'From the first observation to the latest publication; both are partial. Earlier days are unknown.',
     'vault_ages_daily'),
    ('anki.card_health.daily', 1, 'Anki cards waiting and lapsed',
     'Cards at the end of a day: new ones and the days since they were created, suspended ones and the days since they were suspended, and lapses.',
     'Episteme owner', 'One day and split',
     'The Anki day of the copy of the collection',
     'As is: the cards present deck, tags and subject groups',
     'Cards Episteme saw in the collection. Days suspended are counted from the day the card was seen suspended; cards suspended at the first copy are counted in suspended_at_least. Lapses are Ankis count, grouped by how many.',
     'From the first copy of the collection to the latest; both are partial. Earlier days are unknown.',
     'anki_card_health_daily')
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
     '[]'),
    ('vault.findings.daily', 1,
     'obsidian', 'vault_observed_day',
     '{open_findings,open_days,findings_opened,findings_closed}', '{finding_label,note_type_label,folder_label,archive_label}',
     '[{"name": "mean_days_open", "numerator": "open_days", "denominator": "open_findings", "min_denominator": 30}]'),
    ('anki.findings.daily', 1,
     'anki', 'anki_observed_day',
     '{open_findings,open_days,findings_opened,findings_closed}', '{finding_label,note_type_label}',
     '[{"name": "mean_days_open", "numerator": "open_days", "denominator": "open_findings", "min_denominator": 30}]'),
    ('vault.ages.daily', 1,
     'obsidian', 'vault_observed_day',
     '{waiting_items,waiting_days,at_least}', '{waiting_label,folder_label,archive_label,lane_label}',
     '[{"name": "mean_waiting_days", "numerator": "waiting_days", "denominator": "waiting_items", "min_denominator": 30}]'),
    ('anki.card_health.daily', 1,
     'anki', 'anki_observed_day',
     '{cards,new_cards,new_waiting_days,suspended_cards,suspended_days,suspended_at_least,lapsed_cards,lapses}', '{subject_group_label,subject_label,topic_label,deck_label,root_deck_label,origin_label,lapses_label}',
     '[{"name": "new_share", "numerator": "new_cards", "denominator": "cards", "min_denominator": 30}, {"name": "mean_days_new", "numerator": "new_waiting_days", "denominator": "new_cards", "min_denominator": 30}, {"name": "suspended_share", "numerator": "suspended_cards", "denominator": "cards", "min_denominator": 30}, {"name": "mean_days_suspended", "numerator": "suspended_days", "denominator": "suspended_cards", "min_denominator": 30}, {"name": "lapsed_share", "numerator": "lapsed_cards", "denominator": "cards", "min_denominator": 30}]')
) AS q (metric_code, metric_version, source_code, coverage_relation, measures, dimensions, ratios);
COMMENT ON VIEW gold.metric_query IS
    'One row per metric of gold.metric: its source, the view of its covered days, additive measures, dimensions and ratios.';

SELECT gold.grant_readers();
