-- The read-only user of the EpistemeMCP: gold and nothing else. Atlas creates it, as a user without memberships,
-- from the "restricted" access of the episteme-mcp app. Its gold views run with their owner's rights, so it needs no
-- grant on the layers below. See docs/gold.md#access.
CREATE OR REPLACE FUNCTION gold.grant_readers() RETURNS text[] LANGUAGE plpgsql AS $$
DECLARE
    reader  text;
    granted text[] := '{}';
BEGIN
    FOREACH reader IN ARRAY ARRAY['app_episteme_mcp_main'] LOOP
        CONTINUE WHEN NOT EXISTS (SELECT FROM pg_roles WHERE rolname = reader);
        -- Nothing to do, and nothing to lock, when it already holds everything.
        CONTINUE WHEN has_schema_privilege(reader, 'gold', 'USAGE') AND NOT EXISTS (
            SELECT FROM pg_class c WHERE c.relnamespace = 'gold'::regnamespace AND c.relkind IN ('r', 'v', 'm')
              AND NOT has_table_privilege(reader, c.oid, 'SELECT'));
        EXECUTE format('GRANT USAGE ON SCHEMA gold TO %I', reader);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA gold TO %I', reader);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA gold GRANT SELECT ON TABLES TO %I', reader);
        granted := granted || reader;
    END LOOP;
    RETURN granted;
END $$;
COMMENT ON FUNCTION gold.grant_readers() IS 'Grants the readers of gold that exist what they lack; returns those.';
REVOKE ALL ON FUNCTION gold.grant_readers() FROM PUBLIC;

SELECT gold.grant_readers();
