CREATE TABLE anki_answers_runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    source text NOT NULL,
    digest text CHECK (digest ~ '^[0-9a-f]{64}$'),
    published_at timestamptz,
    collection_created date,
    rollover smallint CHECK (rollover BETWEEN 0 AND 23),
    first_seen_review_at timestamptz,
    review_count bigint,
    producer text NOT NULL,
    error text,
    CHECK (error IS NOT NULL OR (digest IS NOT NULL AND published_at IS NOT NULL
        AND collection_created IS NOT NULL AND rollover IS NOT NULL AND review_count >= 0
        AND review_count IS NOT NULL))
);

CREATE TABLE anki_review_revisions (
    review_id bigint NOT NULL,
    from_run bigint NOT NULL REFERENCES anki_answers_runs,
    until_run bigint REFERENCES anki_answers_runs,
    reviewed_at timestamptz NOT NULL,
    review jsonb NOT NULL,
    PRIMARY KEY (review_id, from_run),
    CHECK (until_run > from_run)
);

CREATE UNIQUE INDEX anki_review_revisions_active
    ON anki_review_revisions (review_id) WHERE until_run IS NULL;

CREATE TABLE anki_answers_daily_versions_v1 (
    day date NOT NULL,
    run_id bigint NOT NULL REFERENCES anki_answers_runs,
    answers bigint NOT NULL CHECK (answers >= 0),
    PRIMARY KEY (day, run_id)
);

CREATE FUNCTION anki_answers_day_v1(moment timestamptz, rollover smallint)
RETURNS date LANGUAGE sql STABLE STRICT AS $$
    -- Resolve the local boundary once. PostgreSQL uses the standard-time offset
    -- for a repeated or nonexistent wall time, so the day never goes backwards.
    SELECT CASE WHEN moment < (local_day + make_interval(hours => rollover)) AT TIME ZONE 'Europe/Warsaw'
                THEN local_day - 1 ELSE local_day END
    FROM (SELECT (moment AT TIME ZONE 'Europe/Warsaw')::date AS local_day) local
$$;

CREATE VIEW anki_answers_counts_v1 AS
SELECT anki_answers_day_v1(r.reviewed_at, run.rollover) AS day, count(*) AS answers
FROM anki_review_revisions r
CROSS JOIN LATERAL (
    SELECT rollover FROM anki_answers_runs WHERE error IS NULL ORDER BY run_id DESC LIMIT 1
) run
WHERE r.until_run IS NULL AND r.review->>'kind' IN ('learning', 'review', 'relearning', 'filtered')
GROUP BY 1;
COMMENT ON VIEW anki_answers_counts_v1 IS 'Calculation for anki.answers.daily v1, over the active review revisions.';

CREATE FUNCTION anki_answers_daily_at_v1(requested_run bigint)
RETURNS TABLE (day date, answers bigint, coverage text)
LANGUAGE sql STABLE SET search_path FROM CURRENT AS $$
    WITH bounds AS (
        SELECT anki_answers_day_v1(first_seen_review_at, rollover) AS first_day,
               anki_answers_day_v1(published_at, rollover) AS last_day
        FROM anki_answers_runs WHERE run_id = requested_run AND error IS NULL
    ), versions AS (
        SELECT DISTINCT ON (v.day) v.day, v.answers
        FROM anki_answers_daily_versions_v1 v
        WHERE v.run_id <= requested_run ORDER BY v.day, v.run_id DESC
    )
    SELECT b.first_day + n, COALESCE(v.answers, 0),
           CASE WHEN n = 0 OR b.first_day + n = b.last_day THEN 'partial' ELSE 'covered' END
    FROM bounds b
    CROSS JOIN LATERAL generate_series(0, b.last_day - b.first_day) AS days(n)
    LEFT JOIN versions v ON v.day = b.first_day + n
$$;

CREATE VIEW anki_answers_status_v1 AS
SELECT 'anki.answers.daily'::text AS metric_id, 1 AS metric_version,
       'Europe/Warsaw'::text AS timezone, good.rollover,
       good.run_id, good.digest, good.published_at AS snapshot_published_at,
       good.finished_at AS ingested_at, good.review_count,
       clock_timestamp() - good.published_at AS snapshot_age,
       NULL::timestamptz AS upstream_synced_at, 'unknown'::text AS upstream_freshness,
       latest.finished_at AS last_attempt_at, latest.error AS last_error,
       CASE WHEN good.run_id IS NULL THEN 'missing'
            WHEN clock_timestamp() - good.finished_at > interval '2 hours' THEN 'stale'
            ELSE 'recent' END AS ingestion_freshness,
       CASE WHEN latest.error IS NOT NULL THEN 'failed'
            WHEN good.run_id IS NULL THEN 'missing' ELSE 'validated' END AS validation_status
FROM (VALUES (1)) anchor(n)
LEFT JOIN LATERAL (SELECT * FROM anki_answers_runs ORDER BY run_id DESC LIMIT 1) latest ON true
LEFT JOIN LATERAL (SELECT * FROM anki_answers_runs WHERE error IS NULL ORDER BY run_id DESC LIMIT 1) good ON true;
COMMENT ON VIEW anki_answers_status_v1 IS 'Provenance, independent freshness evidence and latest validation outcome for daily Anki answers.';

CREATE VIEW anki_answers_daily_v1 AS
SELECT daily.*, status.run_id, status.metric_id, status.metric_version
FROM anki_answers_status_v1 status
CROSS JOIN LATERAL anki_answers_daily_at_v1(status.run_id) daily;
COMMENT ON VIEW anki_answers_daily_v1 IS 'Latest validated collection-wide daily answers, one row per observed Anki day.';
