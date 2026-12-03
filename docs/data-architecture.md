# Data architecture

Episteme's database is an ETL database in three layers: **bronze**, **silver** and **gold**.

Sections marked *Decided* are the owner's decisions of 2026-12-03 and guide all later work. Sections marked
*Proposed* are the suggested way to carry them out and may change during design. None of this is implemented yet;
see [What exists today](#what-exists-today).

## The layers (decided)

| | Bronze | Silver | Gold |
|---|---|---|---|
| Purpose | Traceability and reproduction | Validated, cleaned, deduplicated data modelled for OLAP | Learning, productivity and other metrics, easy to query |
| Shape | As few large tables as possible, even one | Star schema, or a snowflake variant: many tables | Wide, consumer-friendly relations |
| Built as | Tables | Tables, preferred over materialized views | Expected to be views or materialized views |
| Primary keys | Natural keys allowed, only where worth it | Surrogate keys only | Surrogate keys only for any primary key |
| Business logic | None | Little | Here |
| Changes | Very rarely | Rarely, once defined and contracted | Often, as learning and its rules change |

Data flows one way: sources, bronze, silver, gold. A layer reads only the layer directly before it. PostgreSQL
schemas `bronze`, `silver` and `gold` hold the layers (proposed names).

## Bronze (decided)

Bronze keeps enough to reproduce the state of the vault and of Anki **as it was**, and to rebuild everything
downstream from it, for example after a metric changes.

- It is built to survive change: properties stay in JSON, and only the few columns that are needed to find, order
  and load records are real columns.
- Every row names its source system, and every source system is clearly specified.
- Appending is easy: a new field, entity or source needs no change to the table.

### Shape (proposed)

Two tables:

| Table | One row per | Columns |
|---|---|---|
| `bronze.ingestion` | input that was fetched | ingestion id, source system, input digest, publication time, observation time, producer version, record counts, status, error |
| `bronze.record` | new, changed or vanished source record | source system, entity, natural key, ingestion id, content hash, payload version, deleted flag, payload (JSON) |

`bronze.record` uses the natural key (source system, entity, natural key, ingestion id) as its primary key.

- **Append only.** A row is never updated. A disappearance is a new row with the deleted flag. An unchanged input
  adds an ingestion and no records.
- **State as of an ingestion** is the latest record of each key from accepted ingestions up to it, leaving out the
  deleted ones.
- **Payloads are raw.** Keep source values and names. Cleaning and typing belong to silver.
- **Capture broadly.** What was not captured cannot be reproduced. Values that change only because time passes are
  not captured.
- **A suspicious input is quarantined**, for example one that would delete a large part of the vault. It is recorded,
  and silver and the state as of any time ignore it. It may be released only while no later input was accepted;
  otherwise fetch a fresh one.

### Source systems (proposed)

| Source system | Input | Entities and natural keys |
|---|---|---|
| `obsidian` | `vault` bucket of ObsidianVault | note (path), task (task id) |
| `anki` | `collection` bucket of AnkiCollection | review (review id), card (card id), note (note id), deck (deck id), deck options (preset id), note type (note type id), collection (one) |

A new source is added to this table with its input contract, entities, keys, time basis and privacy rules before
it is loaded.

### Content

Today Episteme stores no flashcard text and no note body, and bronze keeps that rule: notes carry their whole
frontmatter, size and a hash of the body. Reproduction therefore covers the captured fields. A future metric that
needs the text, such as word counts or links, can only start when its input is captured. Changing this is an open
decision.

## Silver (decided)

Silver holds validated, cleaned and deduplicated data, modelled for analysis in a star or snowflake schema.

- Durable source fields, such as a creation date from the properties, may become columns or dimensions.
- It carries little business logic.
- From here on, primary keys are surrogate keys. Natural keys stay as ordinary columns.
- Tables are preferred. Once a table is defined and contracted, it should seldom change.
- **Dimensions support both "as was" and "as is" reporting** where possible, track changes, and come with clear
  rules for working with them. Thin views over them may simplify queries for current values.
- **Every dimension has labels** for gold and for BI tools such as Power BI, so that a matrix pivoted over a
  dimension has readable column names.
- **Every dimension also has descriptions**, apart from its labels.
- **Every fact has a last-update field.** Facts are immutable, append-only events unless a change is truly necessary.
- **Soft deletion is preferred** over hard deletion.
- **Triggers may automate** work where needed.

### Dimension contract (proposed)

A dimension that changes is a slowly changing dimension of type 2 with two surrogate keys:

| Column | Meaning |
|---|---|
| `<name>_sk` | Primary key: one **version** of an entity |
| `<name>_key` | Durable surrogate key: the **entity**, the same in all its versions |
| natural key | The source identifier, such as a card id or a note path |
| `<name>_label` | Readable name of the entity in this version |
| `<name>_description` | What the entity or value is, in a sentence |
| `<name>_sort` | Order of the labels |
| attributes | Typed source values |
| `valid_from`, `valid_to` | Half-open validity period; the current version has `valid_to = 'infinity'` |
| `is_current` | Whether this is the latest version |
| `is_deleted`, `deleted_at` | Soft deletion |
| `inserted_at`, `updated_at` | Bookkeeping |
| `ingestion_id` | The bronze ingestion that produced the version |

`silver.<name>_current` is a thin view with exactly one row per `<name>_key`: the current version, including
deleted entities, which stay marked. So an "as is" join never drops facts.

**Rules for use:**

| Question | Join |
|---|---|
| As was: how was it when this happened? | `fact.<name>_sk` to the dimension |
| As is: grouped by how it is today | `fact.<name>_key` to `<name>_current` |
| As of a date | `<name>_key`, and `valid_from <= date < valid_to` |

- A fact stores both keys. Its version is the one valid at the time of the event.
- An event older than the first version of its entity gets the **Unknown** version as its "as was" key, unless it
  happened after the last accepted ingestion before that version, in which case it gets that first version. The
  review log goes back to 2021, but the decks and cards of those days were never observed, so most old reviews
  are "as is" only.
- A deletion adds a version marked deleted. A return adds another version under the same durable key.
- A change of a tracked attribute adds a version. Each dimension lists any attribute that is instead corrected in
  place, with the reason.
- Every dimension has **Unknown** and, where useful, **Not applicable** rows, so that fact keys are never null.
- Static dimensions, such as date or rating, have one surrogate key and no versions.

**Labels:**

- A label is a short, readable value, such as `Good`, `Nov 2026` or `Suspended`, never a code or an id.
- It is unique among the current entities of its dimension. Where two would collide, add what tells them apart.
- Coded values and flags get their own label and sort columns, and their own small dimension when facts use them:
  rating, review kind, card state.
- Label columns carry the dimension name (`deck_label`), so they stay distinct in a wide table. Gold passes them on
  with their sort columns.
- A label states what the source says. Groupings that follow a business rule are labelled in gold.

**Descriptions:**

- Every dimension row has a `<name>_description` in plain language, for tooltips and for agents. It is never null.
- Static dimensions have written descriptions, for example what the rating `Again` means.
- For entities from a source, use a description the source provides, else compose one from its attributes. Never
  use card text or a note body.
- Gold passes descriptions on with the labels.

### Fact contract (proposed)

- Primary key: a surrogate key. The grain is stated in the table's description, with a unique business key that
  makes loading idempotent.
- Columns on every fact: `inserted_at`, `updated_at`, `is_deleted`, `deleted_at`, `ingestion_id`.
- A correction appends a new row and soft-deletes the old one. Only deletion and bookkeeping columns of an existing
  row change. Updating a measure in place needs a written reason in the table's contract.
- A source withdrawal, such as a removed review, soft-deletes the row.
- Current queries filter `NOT is_deleted`; gold does this once so that consumers need not.

### Triggers (proposed)

Triggers do mechanical bookkeeping and protect the contracts:

- set `updated_at`, and `deleted_at` when a row is soft-deleted;
- close the previous version of an entity when a new one is inserted;
- refuse `DELETE`, and refuse updates of columns a contract calls immutable, in bronze and silver.

They hold no business logic, live in migrations and are tested. A rebuild of silver is the one operation that
replaces rows: it builds into empty tables and switches over, as an explicit command.

### Other guides (proposed)

- Records that fail validation go to a reject table with the reason. They are never dropped silently.
- Conforming belongs here: time zones, the Anki day of a review, link decoding, value types.
- Classification and thresholds belong in gold: what counts as an answer, a mature card, a backlog or a stale project.
- Silver can be rebuilt from bronze with the same content. Surrogate keys may differ after a rebuild, so consumers
  do not store them.

First model:

| Kind | Candidates |
|---|---|
| Versioned dimensions | vault note, card, deck, Anki note type, domain, lane, topic |
| Static dimensions | date, source system, rating, review kind, card state |
| Bridges | note to topic, Anki note to tag |
| Facts | review (one per review), card state (one per card change), note state (one per note change), task change, ingestion |

## Gold (decided)

Gold holds learning, productivity and other metrics in a form that is easy to query. It is the layer that
consumers read, and a thin EpistemeMCP looks there first. Business rules are expected to change often, so gold is
expected to consist of views or materialized views.

### Guides (proposed)

- Start with a view. Materialize when a measured query cost requires it, and refresh after silver has loaded.
- Each metric has a name, version, owner, grain, time basis, filters and coverage, documented next to its SQL.
- A change of meaning is a new version. Keep the old one while something reads it.
- Missing coverage is not zero.
- Say in a metric's definition whether it groups "as was" or "as is". Where both are useful, offer both under
  clear names.
- Gold also exposes what a consumer needs to judge a value: metric definitions, freshness and data quality.

## MCP access (decided)

The EpistemeMCP reads through **its own read-only database user**, separate from the user of the jobs and of the
laptop. It reads gold.

### Guides (proposed)

- The user may select from `gold` only: no bronze or silver, no writes, with a statement timeout and bounded results.
  Gold views run with their owner's rights, so they need no grant on the layers below.
- The MCP connects directly. It does not open the Episteme facade, which writes its catalogs on startup.
- **Atlas cannot provide this user yet.** Its database users and grants, `read` included, are members of
  `pg_read_all_data` and see every schema. Atlas needs a user without that membership; an Episteme migration then
  grants it `USAGE` on `gold` and `SELECT` on its views, also for views added later. The MCP does not go live on a
  user that can read the whole database.

## Operating guides (proposed)

- Bronze is the layer that cannot be rebuilt. Backups and restore tests are judged by it.
- A schema change is an additive Flyway migration. A change to gold must not require reloading bronze.
- Each run records what it loaded in each layer. A failed or rejected load leaves the last good silver and gold
  readable.
- Tests cover: the same input twice adds no records; a change, deletion and return reproduce correctly; "as was",
  "as is" and "as of" give hand-calculated results; triggers refuse what the contracts forbid; a rebuild of silver
  matches the incremental result; every gold metric against hand-calculated values; the MCP user cannot read
  outside gold or write.
- The new layers are PostgreSQL only. DuckDB and SQL Server get no new layers.

## Open decisions

| Question | Options and recommendation |
|---|---|
| Should bronze capture note bodies or card text? | Not recommended until a metric needs it. |
| How long is bronze kept? | Proposed: without limit, watching the size. |
| Which time basis do vault metrics use? | Proposed: observation time, with frontmatter dates where a note states them. |

## What exists today

Everything is in one schema, `episteme`: current mirrors (`notes`, `tasks`, `anki_*`), the
[event log](events.md), health views, a small star schema and the [daily Anki answers](anki-daily-answers.md)
tables. The event log page calls `events` "bronze"; that is an earlier, narrower use of the word, and `events` does
not allow state to be reproduced.

## Path from here (proposed)

1. **Bronze.** Create the two tables, with their protecting triggers, and load both sources beside the current sync. The first Anki load includes the
   whole review log; vault state starts with the first load.
2. **Silver.** The static dimensions and the dimension and fact contracts first; then reviews, cards and decks,
   then notes and tasks. Add the rebuild command.
3. **Gold.** Move daily Anki answers here, check it against the current values, then add further metrics.
4. **Consumers.** The restricted database user in Atlas, then the EpistemeMCP, then Power BI.
5. **Retire** the old tables once nothing reads them: the command line, TUI, health checks and reports use them now.

Current data is disposable until the owner says otherwise, so old tables may be dropped instead of migrated. Declare
the data important once bronze runs and a restore has been tested.

**Size.** On 2026-12-03 the database was 117 MB of 512 MiB. A first bronze load of roughly 270,000 records, plus
silver beside the old tables, is likely to use much of the rest. Measure the first load, and expect to raise the
database size.
