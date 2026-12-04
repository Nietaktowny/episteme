-- The first of the gold layer: metric definitions, the freshness of the sources and the daily Anki answers, as views
-- over silver. See docs/gold.md. Like bronze and silver, the schema name is fixed, and everything here may run again
-- for a second Episteme schema in the same database.
CREATE SCHEMA IF NOT EXISTS gold;

-- The rollover hour of the collection as silver last took it in. A row of Anki's configuration, not yet a table.
CREATE OR REPLACE VIEW silver.anki_collection_current AS
SELECT COALESCE((
    SELECT (r.payload->'config'->>'rollover')::integer
    FROM bronze.record r
    JOIN silver.load_step s ON s.subject = 'anki' AND s.ingestion_id = r.ingestion_id AND NOT s.is_deleted
    WHERE r.source_system = 'anki' AND r.entity = 'collection' AND r.natural_key = 'collection'
    ORDER BY r.ingestion_id DESC LIMIT 1), 4) AS rollover_hour;
COMMENT ON VIEW silver.anki_collection_current IS 'One row: the rollover hour of the Anki day, 4 if none is known.';

CREATE OR REPLACE VIEW gold.metric AS
SELECT * FROM (VALUES
    ('anki.answers.daily', 2, 'Daily Anki answers',
     'How many times a card was answered, across the whole collection.',
     'Episteme owner', 'One Anki day', 'The Anki day of the answer, in Europe/Warsaw, under the rollover hour in force when Episteme took the answer in',
     'As was',
     'Review log entries of the kinds Learning, Review, Relearning and Filtered. Manual changes, rescheduling and unknown kinds do not count. Withdrawn entries do not count.',
     'From the day of the earliest review ever seen to the day of the latest copy taken in; both are partial. Days between may be zero. Other days have no row.',
     'anki_answers_daily')
) AS m (metric_code, metric_version, metric_label, metric_description, owner, grain, time_basis, grouping,
        filters, coverage_rule, relation_name);
COMMENT ON VIEW gold.metric IS 'The definitions of the metrics of gold. A change of meaning is a new version.';

CREATE OR REPLACE VIEW gold.source_freshness AS
SELECT s.source_system_code AS source_code, s.source_system_label AS source_label,
       good.published_at AS data_published_at, good.observed_at AS data_observed_at,
       clock_timestamp() - good.published_at AS data_age,
       CASE WHEN good.observed_at IS NULL THEN 'missing'
            WHEN clock_timestamp() - good.observed_at > interval '2 hours' THEN 'stale'
            ELSE 'recent' END AS freshness,
       latest.observed_at AS last_attempt_at, latest.ingestion_status_label AS last_attempt_status,
       latest.status_reason AS last_attempt_reason, waiting.ingestions AS ingestions_waiting,
       findings.open AS open_findings
FROM silver.dim_source_system s
LEFT JOIN LATERAL (
    SELECT f.published_at, f.observed_at FROM silver.fact_ingestion f
    JOIN silver.load_step l ON l.subject = s.source_system_code AND l.ingestion_id = f.ingestion_id AND NOT l.is_deleted
    WHERE f.source_system_sk = s.source_system_sk AND NOT f.is_deleted
    ORDER BY f.ingestion_id DESC LIMIT 1) good ON true
LEFT JOIN LATERAL (
    SELECT f.observed_at, t.ingestion_status_label, f.status_reason FROM silver.fact_ingestion f
    JOIN silver.dim_ingestion_status t USING (ingestion_status_sk)
    WHERE f.source_system_sk = s.source_system_sk AND NOT f.is_deleted
    ORDER BY f.ingestion_id DESC LIMIT 1) latest ON true
CROSS JOIN LATERAL (
    SELECT count(*) AS ingestions FROM silver.fact_ingestion f
    JOIN silver.dim_ingestion_status t USING (ingestion_status_sk)
    WHERE f.source_system_sk = s.source_system_sk AND NOT f.is_deleted AND t.ingestion_status_code = 'accepted'
      AND NOT EXISTS (SELECT 1 FROM silver.load_step l
                      WHERE l.subject = s.source_system_code AND l.ingestion_id = f.ingestion_id AND NOT l.is_deleted)
) waiting
CROSS JOIN LATERAL (
    SELECT count(*) AS open FROM silver.reject r WHERE r.source_system_sk = s.source_system_sk AND NOT r.is_deleted
) findings
WHERE s.source_system_sk > 0;
COMMENT ON VIEW gold.source_freshness IS
    'One row per source: how current the data of gold is, how the last attempt to read the source went and what is open.';

CREATE OR REPLACE VIEW gold.anki_answers_daily AS
WITH logged AS (  -- every day with a review ever seen, and its answers
    SELECT f.date_sk,
           count(*) FILTER (WHERE NOT f.is_deleted AND k.review_kind_code IN (0, 1, 2, 3)) AS answers
    FROM silver.fact_review f
    JOIN silver.dim_review_kind k USING (review_kind_sk)
    WHERE f.date_sk > 0
    GROUP BY f.date_sk
), days AS (
    SELECT d.date_day, l.answers FROM logged l JOIN silver.dim_date d USING (date_sk)
), bounds AS (
    SELECT (SELECT min(date_day) FROM days) AS first_day,
           silver.anki_day(f.data_published_at, c.rollover_hour) AS last_day
    FROM gold.source_freshness f CROSS JOIN silver.anki_collection_current c
    WHERE f.source_code = 'anki'
)
SELECT d.date_day AS day, d.date_label AS day_label, d.weekday_label, d.weekday_sort, d.week_label, d.week_sort,
       d.month_label, d.month_sort, d.year_label, d.year_sort,
       COALESCE(days.answers, 0) AS answers,
       CASE WHEN d.date_day IN (b.first_day, b.last_day) THEN 'partial' ELSE 'covered' END AS coverage,
       'anki.answers.daily'::text AS metric_code, 2 AS metric_version
FROM bounds b
JOIN silver.dim_date d ON d.date_day BETWEEN b.first_day AND b.last_day
LEFT JOIN days ON days.date_day = d.date_day;
COMMENT ON VIEW gold.anki_answers_daily IS 'anki.answers.daily version 2, see gold.metric: one row per covered Anki day.';
