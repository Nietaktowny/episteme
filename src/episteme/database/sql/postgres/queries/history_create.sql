-- Only when missing: PostgreSQL refuses even CREATE TABLE IF NOT EXISTS to a role that may not create, such
-- as an external user of the database who may read and write its rows.
DO $$
BEGIN
    IF to_regclass('schema_history') IS NULL THEN
        CREATE TABLE schema_history (
            installed_rank    INTEGER PRIMARY KEY,
            version           TEXT NOT NULL UNIQUE,
            description       TEXT NOT NULL,
            script            TEXT NOT NULL,
            checksum          TEXT NOT NULL,
            installed_on      TIMESTAMP NOT NULL DEFAULT current_timestamp,
            execution_time_ms INTEGER NOT NULL
        );
    END IF;
END
$$
