# PostgreSQL

Episteme stores everything in PostgreSQL 16 or newer. The jobs read these settings from the environment or `./.env`;
on Atlas the runner fills them (see [Atlas](atlas.md#settings)).

    DATA__URL=postgresql://user@host:5432/database?sslmode=require
    DATA__PASSWORD=...            # optional: replaces a password in the URL, with no encoding needed
    DATA__SCHEMA=episteme         # created if missing; holds the migration history
    DATA__MIGRATIONS=auto         # or flyway: never apply migrations here (see below)

The layers live in the schemas `bronze`, `silver` and `gold`, whatever `DATA__SCHEMA` is: one database holds one
Episteme warehouse. The schema of `DATA__SCHEMA` holds the migration history.

The database must exist. The first open runs the migrations, which needs the right to create schemas.

## Developing

The tests use the server of `EPISTEME_TEST_POSTGRES_URL`, else one on `localhost:54329`, else a `postgres:18`
container started with Podman or Docker. Without any, the tests that need a database are skipped.

## Who migrates

Episteme applies its migrations itself and records them in `schema_history`. Where Flyway migrates the schema
(its `flyway_schema_history` table is there), Episteme applies nothing and refuses to run unless every script it
knows is applied and no newer one is. `DATA__MIGRATIONS=flyway` also refuses a database without Flyway's
history. Atlas uses this; see [Atlas](atlas.md#migrations).

## The old layer

Migration V35 removes the tables, views and functions of the tool Episteme was before the layers: the mirrors of notes,
tasks and Anki, the event log, the health views, a first star schema and version 1 of the daily Anki answers with its
recorded runs. Nothing in bronze, silver or gold reads them. Their migrations stay, so that Flyway's history holds.
