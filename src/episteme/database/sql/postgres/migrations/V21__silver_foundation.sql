-- The foundation of the silver layer: the contracts every silver table follows, the static dimensions, the fact of
-- the bronze ingestions and the table of rejected values. See docs/silver.md. Like bronze, the schema name is fixed, and a second
-- Episteme schema in the same database shares it, so everything here may run again.
CREATE SCHEMA IF NOT EXISTS silver;

-- Contracts ----------------------------------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION silver.refuse_removal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'silver.% keeps its rows: % is not allowed, mark rows deleted instead', TG_TABLE_NAME, TG_OP;
END
$$;

CREATE OR REPLACE FUNCTION silver.stamp_new_row() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.deleted_at := CASE WHEN NEW.is_deleted THEN COALESCE(NEW.deleted_at, clock_timestamp()) END;
    RETURN NEW;
END
$$;

-- Only soft deletion and bookkeeping may change a row. The trigger's arguments name further columns that may.
CREATE OR REPLACE FUNCTION silver.guard_row() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    mutable text[] := ARRAY['is_deleted', 'deleted_at', 'updated_at'] || COALESCE(TG_ARGV, ARRAY[]::text[]);
BEGIN
    IF to_jsonb(NEW) - mutable IS DISTINCT FROM to_jsonb(OLD) - mutable THEN
        RAISE EXCEPTION 'silver.% is immutable apart from %: append a new row instead', TG_TABLE_NAME, mutable;
    END IF;
    IF OLD.is_deleted AND NOT NEW.is_deleted THEN
        RAISE EXCEPTION 'A deleted row of silver.% stays deleted: append a new row instead', TG_TABLE_NAME;
    END IF;
    NEW.deleted_at := CASE WHEN OLD.is_deleted THEN OLD.deleted_at WHEN NEW.is_deleted THEN clock_timestamp() END;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END
$$;

-- A new version of an entity closes the one before it. The argument is the durable key column.
CREATE OR REPLACE FUNCTION silver.close_previous_version() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    entity bigint := (to_jsonb(NEW) ->> TG_ARGV[0])::bigint;
    later boolean;
BEGIN
    IF NOT NEW.is_current THEN
        RAISE EXCEPTION 'A version of silver.% is added as the current one', TG_TABLE_NAME;
    END IF;
    EXECUTE format('SELECT EXISTS (SELECT 1 FROM %s WHERE %I = $1 AND is_current AND valid_from >= $2)',
                   TG_RELID::regclass, TG_ARGV[0]) INTO later USING entity, NEW.valid_from;
    IF later THEN
        RAISE EXCEPTION 'A version of silver.% must begin after the current one', TG_TABLE_NAME;
    END IF;
    EXECUTE format('UPDATE %s SET valid_to = $2, is_current = false WHERE %I = $1 AND is_current',
                   TG_RELID::regclass, TG_ARGV[0]) USING entity, NEW.valid_from;
    RETURN NEW;
END
$$;

-- Every table: rows are never removed.
CREATE OR REPLACE FUNCTION silver.keep_rows(of_table regclass) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('CREATE OR REPLACE TRIGGER keep_rows BEFORE DELETE ON %s FOR EACH ROW
                    EXECUTE FUNCTION silver.refuse_removal()', of_table);
    EXECUTE format('CREATE OR REPLACE TRIGGER keep_all_rows BEFORE TRUNCATE ON %s FOR EACH STATEMENT
                    EXECUTE FUNCTION silver.refuse_removal()', of_table);
END
$$;

-- A fact (or other soft-deleted, append-only table): needs inserted_at, updated_at, is_deleted, deleted_at.
CREATE OR REPLACE FUNCTION silver.add_fact_contract(of_table regclass) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM silver.keep_rows(of_table);
    EXECUTE format('CREATE OR REPLACE TRIGGER stamp_new_row BEFORE INSERT ON %s FOR EACH ROW
                    EXECUTE FUNCTION silver.stamp_new_row()', of_table);
    EXECUTE format('CREATE OR REPLACE TRIGGER guard_row BEFORE UPDATE ON %s FOR EACH ROW
                    EXECUTE FUNCTION silver.guard_row()', of_table);
END
$$;

-- A versioned dimension silver.dim_<name>: also needs <name>_key, valid_from, valid_to (DEFAULT
-- '9999-01-01 00:00+00' for the current version: 'infinity' cannot be read by every client), is_current. Creates the view
-- silver.<name>_current with one row per entity. Run it again after adding a column, so that the view has it too.
CREATE OR REPLACE FUNCTION silver.add_dimension_contract(name text) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    of_table regclass := format('silver.%I', 'dim_' || name)::regclass;
    durable text := name || '_key';
BEGIN
    PERFORM silver.keep_rows(of_table);
    EXECUTE format('CREATE UNIQUE INDEX IF NOT EXISTS %I ON %s (%I) WHERE is_current',
                   'dim_' || name || '_current', of_table, durable);
    EXECUTE format('CREATE OR REPLACE TRIGGER stamp_new_row BEFORE INSERT ON %s FOR EACH ROW
                    EXECUTE FUNCTION silver.stamp_new_row()', of_table);
    EXECUTE format('CREATE OR REPLACE TRIGGER close_previous_version BEFORE INSERT ON %s FOR EACH ROW
                    EXECUTE FUNCTION silver.close_previous_version(%L)', of_table, durable);
    EXECUTE format('CREATE OR REPLACE TRIGGER guard_row BEFORE UPDATE ON %s FOR EACH ROW
                    EXECUTE FUNCTION silver.guard_row(''valid_to'', ''is_current'')', of_table);
    EXECUTE format('CREATE OR REPLACE VIEW silver.%I AS SELECT * FROM %s WHERE is_current', name || '_current', of_table);
END
$$;

-- Static dimensions --------------------------------------------------------------------------------------------------
-- One surrogate key and no versions. -1 is Unknown, -2 Not applicable.

CREATE TABLE IF NOT EXISTS silver.dim_date (
    date_sk          integer  GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    date_day         date     UNIQUE,
    date_label       text     NOT NULL UNIQUE,
    date_description text     NOT NULL,
    date_sort        integer  NOT NULL,
    weekday_label    text     NOT NULL,
    weekday_sort     smallint NOT NULL,
    is_weekend       boolean,
    week_label       text     NOT NULL,
    week_sort        integer  NOT NULL,
    month_label      text     NOT NULL,
    month_sort       integer  NOT NULL,
    quarter_label    text     NOT NULL,
    quarter_sort     integer  NOT NULL,
    year_label       text     NOT NULL,
    year_sort        integer  NOT NULL
);
COMMENT ON TABLE silver.dim_date IS 'One row per calendar day, with ISO weeks. Add days with silver.add_dates.';

CREATE OR REPLACE FUNCTION silver.add_dates(first_day date, last_day date) RETURNS void LANGUAGE sql AS $$
    INSERT INTO silver.dim_date (date_day, date_label, date_description, date_sort, weekday_label, weekday_sort,
        is_weekend, week_label, week_sort, month_label, month_sort, quarter_label, quarter_sort, year_label, year_sort)
    SELECT d, to_char(d, 'FMDD Mon YYYY'), to_char(d, 'FMDay, FMDD FMMonth YYYY'), to_char(d, 'YYYYMMDD')::integer,
           to_char(d, 'Dy'), extract(isodow FROM d), extract(isodow FROM d) > 5,
           to_char(d, 'IYYY"-W"IW'), to_char(d, 'IYYYIW')::integer, to_char(d, 'Mon YYYY'), to_char(d, 'YYYYMM')::integer,
           to_char(d, '"Q"Q YYYY'), to_char(d, 'YYYYQ')::integer, to_char(d, 'YYYY'), to_char(d, 'YYYY')::integer
    FROM (SELECT g::date AS d FROM generate_series(first_day::timestamp, last_day::timestamp, interval '1 day') g) days
    WHERE NOT EXISTS (SELECT 1 FROM silver.dim_date x WHERE x.date_day = d)
    ORDER BY d
$$;

INSERT INTO silver.dim_date
SELECT sk, NULL, label, description, 0, label, 0, NULL, label, 0, label, 0, label, 0, label, 0
FROM (VALUES (-1, 'Unknown', 'The date is not known.'),
             (-2, 'Not applicable', 'No date applies.')) AS special (sk, label, description)
ON CONFLICT DO NOTHING;
SELECT silver.add_dates(DATE '2000-01-01', DATE '2040-12-31');

CREATE TABLE IF NOT EXISTS silver.dim_hour (
    hour_sk          smallint PRIMARY KEY,
    hour_of_day      smallint UNIQUE CHECK (hour_of_day BETWEEN 0 AND 23),
    hour_label       text     NOT NULL UNIQUE,
    hour_description text     NOT NULL,
    hour_sort        smallint NOT NULL
);
COMMENT ON TABLE silver.dim_hour IS 'The hour of the day, in Europe/Warsaw.';
INSERT INTO silver.dim_hour VALUES
    (-1, NULL, 'Unknown', 'The hour is not known.', -1), (-2, NULL, 'Not applicable', 'No hour applies.', -2)
ON CONFLICT DO NOTHING;
INSERT INTO silver.dim_hour
SELECT h + 1, h, lpad(h::text, 2, '0') || ':00',
       format('From %s:00 to %s:59, Warsaw time.', lpad(h::text, 2, '0'), lpad(h::text, 2, '0')), h
FROM generate_series(0, 23) h
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_source_system (
    source_system_sk          smallint PRIMARY KEY,
    source_system_code        text     UNIQUE,
    source_system_label       text     NOT NULL UNIQUE,
    source_system_description text     NOT NULL,
    source_system_sort        smallint NOT NULL
);
INSERT INTO silver.dim_source_system VALUES
    (-1, NULL, 'Unknown', 'The source system is not known.', 0),
    (1, 'obsidian', 'Obsidian', 'The Obsidian vault: notes and their tasks.', 1),
    (2, 'anki', 'Anki', 'The Anki collection: cards and their reviews.', 2)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_ingestion_status (
    ingestion_status_sk          smallint PRIMARY KEY,
    ingestion_status_code        text     UNIQUE,
    ingestion_status_label       text     NOT NULL UNIQUE,
    ingestion_status_description text     NOT NULL,
    ingestion_status_sort        smallint NOT NULL
);
INSERT INTO silver.dim_ingestion_status VALUES
    (-1, NULL, 'Unknown', 'The status is not known.', 0),
    (1, 'accepted', 'Accepted', 'The input is part of the history.', 1),
    (2, 'quarantined', 'Quarantined', 'The input was stored but is ignored: it would have deleted too much.', 2),
    (3, 'failed', 'Failed', 'The input was not taken in.', 3)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_rating (
    rating_sk          smallint PRIMARY KEY,
    rating_code        smallint UNIQUE,
    rating_label       text     NOT NULL UNIQUE,
    rating_description text     NOT NULL,
    rating_sort        smallint NOT NULL
);
COMMENT ON TABLE silver.dim_rating IS 'The answer button of a review; rating_code is Anki''s ease.';
INSERT INTO silver.dim_rating VALUES
    (-1, NULL, 'Unknown', 'The rating is not known.', 0),
    (-2, 0, 'Not applicable', 'No button was pressed: the card was changed by hand or rescheduled.', 5),
    (1, 1, 'Again', 'The answer was not remembered.', 1),
    (2, 2, 'Hard', 'The answer was remembered with difficulty.', 2),
    (3, 3, 'Good', 'The answer was remembered.', 3),
    (4, 4, 'Easy', 'The answer was remembered without effort.', 4)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_review_kind (
    review_kind_sk          smallint PRIMARY KEY,
    review_kind_code        smallint UNIQUE,
    review_kind_label       text     NOT NULL UNIQUE,
    review_kind_description text     NOT NULL,
    review_kind_sort        smallint NOT NULL
);
COMMENT ON TABLE silver.dim_review_kind IS 'The kind of an entry of the review log; review_kind_code is Anki''s type.';
INSERT INTO silver.dim_review_kind VALUES
    (-1, NULL, 'Unknown', 'The kind is not known.', 0),
    (1, 0, 'Learning', 'An answer to a card being learned for the first time.', 1),
    (2, 1, 'Review', 'An answer to a card due for review.', 2),
    (3, 2, 'Relearning', 'An answer to a forgotten card being learned again.', 3),
    (4, 3, 'Filtered', 'An answer in a filtered deck, such as studying ahead.', 4),
    (5, 4, 'Manual', 'The card was changed by hand.', 5),
    (6, 5, 'Rescheduled', 'The scheduler moved the card without an answer.', 6)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_card_state (
    card_state_sk          smallint PRIMARY KEY,
    card_state_code        smallint UNIQUE,
    card_state_label       text     NOT NULL UNIQUE,
    card_state_description text     NOT NULL,
    card_state_sort        smallint NOT NULL
);
COMMENT ON TABLE silver.dim_card_state IS 'The learning state of a card; card_state_code is Anki''s card type.';
INSERT INTO silver.dim_card_state VALUES
    (-1, NULL, 'Unknown', 'The state is not known.', 0),
    (1, 0, 'New', 'Not studied yet.', 1),
    (2, 1, 'Learning', 'In its first learning steps.', 2),
    (3, 2, 'Review', 'Graduated, and reviewed at growing intervals.', 3),
    (4, 3, 'Relearning', 'Forgotten, and in relearning steps.', 4)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_card_availability (
    card_availability_sk          smallint PRIMARY KEY,
    card_availability_code        text     UNIQUE,
    card_availability_label       text     NOT NULL UNIQUE,
    card_availability_description text     NOT NULL,
    card_availability_sort        smallint NOT NULL
);
INSERT INTO silver.dim_card_availability VALUES
    (-1, NULL, 'Unknown', 'It is not known whether the card can come up.', 0),
    (1, 'active', 'Active', 'The card comes up when it is due.', 1),
    (2, 'suspended', 'Suspended', 'The card does not come up until it is unsuspended.', 2),
    (3, 'buried', 'Buried', 'The card is hidden until the next day.', 3)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_task_status (
    task_status_sk          smallint PRIMARY KEY,
    task_status_code        text     UNIQUE,
    task_status_label       text     NOT NULL UNIQUE,
    task_status_description text     NOT NULL,
    task_status_sort        smallint NOT NULL
);
INSERT INTO silver.dim_task_status VALUES
    (-1, NULL, 'Unknown', 'The status is not known.', 0),
    (1, 'todo', 'To do', 'The task is open. Custom checkbox symbols without a meaning of their own count here.', 1),
    (2, 'in_progress', 'In progress', 'The task has been started.', 2),
    (3, 'done', 'Done', 'The task was completed.', 3),
    (4, 'cancelled', 'Cancelled', 'The task was given up.', 4),
    (5, 'non_task', 'Not a task', 'A checkbox marked as no task.', 5)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS silver.dim_change_kind (
    change_kind_sk          smallint PRIMARY KEY,
    change_kind_code        text     UNIQUE,
    change_kind_label       text     NOT NULL UNIQUE,
    change_kind_description text     NOT NULL,
    change_kind_sort        smallint NOT NULL
);
INSERT INTO silver.dim_change_kind VALUES
    (-1, NULL, 'Unknown', 'The kind of change is not known.', 0),
    (1, 'baseline', 'Baseline', 'Already there when it was first observed: not a change of that day.', 1),
    (2, 'added', 'Added', 'Appeared since the observation before.', 2),
    (3, 'changed', 'Changed', 'Differs from the observation before.', 3),
    (4, 'renamed', 'Renamed', 'Moved to another path with the same content.', 4),
    (5, 'removed', 'Removed', 'No longer in the source.', 5)
ON CONFLICT DO NOTHING;

DO $$
DECLARE name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['date', 'hour', 'source_system', 'ingestion_status', 'rating', 'review_kind',
                                'card_state', 'card_availability', 'task_status', 'change_kind'] LOOP
        PERFORM silver.keep_rows(('silver.dim_' || name)::regclass);
    END LOOP;
END
$$;

-- The ingestion fact -------------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS silver.fact_ingestion (
    ingestion_sk        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_sk    smallint    NOT NULL REFERENCES silver.dim_source_system,
    ingestion_status_sk smallint    NOT NULL REFERENCES silver.dim_ingestion_status,
    observed_date_sk    integer     NOT NULL REFERENCES silver.dim_date,
    observed_hour_sk    smallint    NOT NULL REFERENCES silver.dim_hour,
    observed_at         timestamptz NOT NULL,
    published_at        timestamptz,
    payload_version     smallint    NOT NULL,
    producer            text        NOT NULL,
    status_reason       text,
    records_seen        bigint,
    records_added       bigint      NOT NULL,
    records_changed     bigint      NOT NULL,
    records_deleted     bigint      NOT NULL,
    ingestion_id        bigint      NOT NULL,
    inserted_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    is_deleted          boolean     NOT NULL DEFAULT false,
    deleted_at          timestamptz,
    CHECK (is_deleted = (deleted_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS fact_ingestion_live ON silver.fact_ingestion (ingestion_id) WHERE NOT is_deleted;
COMMENT ON TABLE silver.fact_ingestion IS
    'One live row per bronze ingestion. records_seen is empty if the input was not compared: unchanged or failed.';
SELECT silver.add_fact_contract('silver.fact_ingestion');

-- Rejected values ----------------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS silver.reject (
    reject_sk        bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_sk smallint    NOT NULL REFERENCES silver.dim_source_system,
    entity           text        NOT NULL,
    natural_key      text        NOT NULL,
    field            text        NOT NULL DEFAULT '',
    rejected_value   text,
    reason_code      text        NOT NULL CHECK (reason_code ~ '^[a-z_]+$'),
    reason           text        NOT NULL,
    ingestion_id     bigint      NOT NULL,
    inserted_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    is_deleted       boolean     NOT NULL DEFAULT false,
    deleted_at       timestamptz,
    CHECK (is_deleted = (deleted_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS reject_live ON silver.reject (source_system_sk, entity, natural_key, field, reason_code)
    WHERE NOT is_deleted;
COMMENT ON TABLE silver.reject IS
    'A record or value silver could not take as it is, with the reason. Soft-deleted when the problem is gone.';
SELECT silver.add_fact_contract('silver.reject');
