-- The bronze layer: every verified input, and every new, changed or vanished source record, kept as it was.
-- See docs/data-architecture.md. The schema name is fixed: one database holds one Episteme warehouse, so a second
-- Episteme schema in the same database shares it.
CREATE SCHEMA IF NOT EXISTS bronze;

CREATE TABLE IF NOT EXISTS bronze.ingestion (
    ingestion_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system   text        NOT NULL CHECK (source_system IN ('obsidian', 'anki')),
    input_digest    text        CHECK (input_digest ~ '^[0-9a-f]{64}$'),
    published_at    timestamptz,
    observed_at     timestamptz NOT NULL,
    producer        text        NOT NULL,
    payload_version smallint    NOT NULL CHECK (payload_version > 0),
    status          text        NOT NULL CHECK (status IN ('accepted', 'quarantined', 'failed')),
    status_reason   text,
    entity_counts   jsonb       NOT NULL DEFAULT '{}',
    inserted_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (ingestion_id, source_system),
    CHECK (status = 'failed' OR (input_digest IS NOT NULL AND published_at IS NOT NULL)),
    CHECK (status = 'accepted' OR status_reason IS NOT NULL)
);
COMMENT ON TABLE bronze.ingestion IS 'One row per fetched input of a source system: accepted, quarantined or failed.';

CREATE TABLE IF NOT EXISTS bronze.record (
    source_system   text        NOT NULL,
    entity          text        NOT NULL CHECK (entity ~ '^[a-z_]+$'),
    natural_key     text        NOT NULL,
    ingestion_id    bigint      NOT NULL,
    payload_version smallint    NOT NULL CHECK (payload_version > 0),
    is_deleted      boolean     NOT NULL DEFAULT false,
    content_hash    text,
    payload         jsonb,
    inserted_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (source_system, entity, natural_key, ingestion_id),
    FOREIGN KEY (ingestion_id, source_system) REFERENCES bronze.ingestion (ingestion_id, source_system),
    CHECK (is_deleted = (payload IS NULL)),
    CHECK (is_deleted = (content_hash IS NULL))
);
CREATE INDEX IF NOT EXISTS record_ingestion ON bronze.record (ingestion_id);
COMMENT ON TABLE bronze.record IS 'Append-only: one row per new, changed or deleted source record, as the source had it.';

CREATE TABLE IF NOT EXISTS bronze.content (
    content_hash    text        PRIMARY KEY CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    body            text        NOT NULL,
    size_bytes      integer     NOT NULL,
    inserted_at     timestamptz NOT NULL DEFAULT clock_timestamp()
);
COMMENT ON TABLE bronze.content IS 'Append-only: each distinct note body once, by its SHA-256. Records name it in payload.body_hash.';

CREATE OR REPLACE FUNCTION bronze.state_at(source text, at_ingestion bigint)
RETURNS SETOF bronze.record LANGUAGE sql STABLE AS $$
    SELECT * FROM (
        SELECT DISTINCT ON (r.entity, r.natural_key) r.*
        FROM bronze.record r
        JOIN bronze.ingestion i USING (ingestion_id, source_system)
        WHERE r.source_system = source AND i.status = 'accepted' AND r.ingestion_id <= at_ingestion
        ORDER BY r.entity, r.natural_key, r.ingestion_id DESC
    ) latest
    WHERE NOT latest.is_deleted
$$;
COMMENT ON FUNCTION bronze.state_at(text, bigint) IS 'The records of a source system as they were after an ingestion.';

CREATE OR REPLACE FUNCTION bronze.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'bronze.% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP;
END
$$;

CREATE OR REPLACE TRIGGER record_append_only BEFORE UPDATE OR DELETE ON bronze.record
    FOR EACH ROW EXECUTE FUNCTION bronze.refuse_change();
CREATE OR REPLACE TRIGGER record_no_truncate BEFORE TRUNCATE ON bronze.record
    FOR EACH STATEMENT EXECUTE FUNCTION bronze.refuse_change();
CREATE OR REPLACE TRIGGER content_append_only BEFORE UPDATE OR DELETE ON bronze.content
    FOR EACH ROW EXECUTE FUNCTION bronze.refuse_change();
CREATE OR REPLACE TRIGGER content_no_truncate BEFORE TRUNCATE ON bronze.content
    FOR EACH STATEMENT EXECUTE FUNCTION bronze.refuse_change();
CREATE OR REPLACE TRIGGER ingestion_no_delete BEFORE DELETE ON bronze.ingestion
    FOR EACH ROW EXECUTE FUNCTION bronze.refuse_change();
CREATE OR REPLACE TRIGGER ingestion_no_truncate BEFORE TRUNCATE ON bronze.ingestion
    FOR EACH STATEMENT EXECUTE FUNCTION bronze.refuse_change();

CREATE OR REPLACE FUNCTION bronze.check_added_records() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM added a JOIN bronze.ingestion i USING (ingestion_id) WHERE i.status = 'failed') THEN
        RAISE EXCEPTION 'A failed ingestion holds no records';
    END IF;
    RETURN NULL;
END
$$;
CREATE OR REPLACE TRIGGER record_not_of_failed AFTER INSERT ON bronze.record
    REFERENCING NEW TABLE AS added FOR EACH STATEMENT EXECUTE FUNCTION bronze.check_added_records();

-- The one change an ingestion allows: releasing a quarantined input, while it is still the newest word of its source.
CREATE OR REPLACE FUNCTION bronze.check_release() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'quarantined' OR NEW.status <> 'accepted'
       OR to_jsonb(NEW) - 'status' - 'updated_at' IS DISTINCT FROM to_jsonb(OLD) - 'status' - 'updated_at' THEN
        RAISE EXCEPTION 'The only change of an ingestion is releasing a quarantined one';
    END IF;
    IF EXISTS (SELECT 1 FROM bronze.ingestion i WHERE i.source_system = OLD.source_system
               AND i.status = 'accepted' AND i.ingestion_id > OLD.ingestion_id) THEN
        RAISE EXCEPTION 'A later input of % was accepted: fetch a fresh one instead', OLD.source_system;
    END IF;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END
$$;
CREATE OR REPLACE TRIGGER ingestion_release_only BEFORE UPDATE ON bronze.ingestion
    FOR EACH ROW EXECUTE FUNCTION bronze.check_release();
