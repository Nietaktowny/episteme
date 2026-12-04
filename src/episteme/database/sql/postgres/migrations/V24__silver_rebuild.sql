-- Rebuilding silver from bronze empties its built tables. The guard against removal allows a TRUNCATE in a
-- transaction that has said it rebuilds; DELETE stays refused. See docs/silver.md. May run again for a second
-- Episteme schema in the same database.
CREATE OR REPLACE FUNCTION silver.refuse_removal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'TRUNCATE' AND current_setting('silver.rebuild', true) = 'on' THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'silver.% keeps its rows: % is not allowed, mark rows deleted instead', TG_TABLE_NAME, TG_OP;
END
$$;
