# PostgreSQL

Episteme can store its data in PostgreSQL 16 or newer. Install the driver with `uv sync --extra postgres`
(or `pip install episteme[postgres]`) and set:

    DATA__ENGINE=postgres
    DATA__URL=postgresql://user@host:5432/database?sslmode=require
    DATA__PASSWORD=...            # optional: replaces a password in the URL, with no encoding needed
    DATA__SCHEMA=episteme         # created if missing; everything of Episteme lives in it
    DATA__MIGRATIONS=auto         # or flyway: never apply migrations here (see below)

The database must exist. The first open runs the migrations, which needs the right to create in the schema.
Afterwards a user that can only read and write rows can use Episteme, until a newer version brings a new
migration.

The tables, views and their columns are the same as with DuckDB; the tests load one vault and one collection
into both and require every view to give the same rows. Two things to know when you write your own SQL:

- Text columns compare and sort by bytes, as in DuckDB. For case-insensitive matching beyond ASCII add a
  collation: `name COLLATE "und-x-icu" ILIKE '%ż%'`.
- The connection puts the schema on the search path. Another client names it: `episteme.vault_notes`.

## Developing

The PostgreSQL tests use the server of `EPISTEME_TEST_POSTGRES_URL`, else one on `localhost:54329`, else a
`postgres:18` container started with Podman or Docker. Without any they are skipped.

## Who migrates

Episteme applies its migrations itself and records them in `schema_history`. Where Flyway migrates the schema
(its `flyway_schema_history` table is there), Episteme applies nothing and refuses to run unless every script it
knows is applied and no newer one is. `DATA__MIGRATIONS=flyway` also refuses a database without Flyway's
history. Atlas uses this; see [Atlas](atlas.md#migrations).
