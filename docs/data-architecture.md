# Data architecture

Episteme's database is an ETL database in three layers: **bronze**, **silver** and **gold**.

Sections marked *Decided* are the owner's decisions of 2026-12-03 and guide all later work. Sections marked
*Proposed* are the suggested way to carry them out and may change during design. The [bronze layer](bronze.md)
runs on Atlas since 2026-12-03 and the [silver layer](silver.md) is begun; see [What exists today](#what-exists-today).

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

### Shape

Decided: three tables, for inputs, changed records and texts. **Bodies of all notes and templates are kept**, so
that their changes can be followed. Since 2026-12-03 **flashcard text is kept too** (it was first left out), with
field names, card templates and styling. The tables, sources, payloads, quarantine and reading
rules are described in [bronze layer](bronze.md).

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
| `valid_from`, `valid_to` | Half-open validity period; the current version has `valid_to = 9999-01-01` (not `infinity`, which Python and some BI clients cannot read) |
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
- Labels may carry short source text where nothing else is readable (decided, below): a card's sort field and a
  task's text.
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
replaces rows: an explicit command empties the built tables and fills them again in one transaction (see
[rebuilding](silver.md#rebuilding)).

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
| Static dimensions | date, hour, source system, ingestion status, rating, review kind, card state, card availability, task status, change kind |
| Bridges | note to topic, Anki note to tag |
| Facts | review (one per review), card state (one per card change), note state (one per note change), task change, ingestion |

### Silver decisions of 2026-12-03

- **Card label:** the note's sort field without formatting, cut to 80 characters. The template name separates cards
  of one note; labels that still collide get the creation date.
- **Task label:** the task's text.
- **Renames:** a note is the same note under a new path when exactly one removed and one added note of an ingestion
  have identical content, or else (added 2026-12-04) the same file name and creation date. Otherwise they are two
  notes.
- **Area and lane** are one concept. A mismatch is an inconsistency of the vault that Episteme must catch and flag:
  silver keeps what each note says, offers one cleaned dimension, and records typos, spelling variants and
  conflicting keys as data quality findings. See [findings](silver.md#findings).
- **Cards that no longer exist** but have reviews get an inferred, deleted card. The review's "as is" key points to
  it; its "as was" key is Unknown.
- **Database memory** stays at 256 MiB for now. Silver builds in batches that fit it.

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

The EpistemeMCP reads through **its own read-only database user**, separate from the user of the
jobs. It reads gold.

### Guides (proposed)

- The user may select from `gold` only: no bronze or silver, no writes, with a statement timeout and bounded results.
  Gold views run with their owner's rights, so they need no grant on the layers below.
- The MCP connects directly and shares no code with the jobs.
- Atlas provides it as `restricted` database access (console 0.30.0): a user without memberships. Episteme grants it
  gold, see [gold layer](gold.md#access).

## Time basis of vault metrics (decided)

Decided on 2026-12-04: a vault metric uses the date the vault states, else the time Episteme observed the event.

## Operating guides (proposed)

- Bronze is the layer that cannot be rebuilt. Backups and restore tests are judged by it.
- A schema change is an additive Flyway migration. A change to gold must not require reloading bronze.
- Each run records what it loaded in each layer. A failed or rejected load leaves the last good silver and gold
  readable.
- Tests cover: the same input twice adds no records; a change, deletion and return reproduce correctly; "as was",
  "as is" and "as of" give hand-calculated results; triggers refuse what the contracts forbid; a rebuild of silver
  matches the incremental result; every gold metric against hand-calculated values; the MCP user cannot read
  outside gold or write.
- The layers are PostgreSQL only.

## Open decisions

| Question | Options and recommendation |
|---|---|
| How long is bronze kept? | Proposed: without limit, watching the size. |

## What exists today

The [bronze layer](bronze.md) is in the schema `bronze`, the [silver layer](silver.md) in `silver` and the
[gold layer](gold.md) in `gold`. The schema `episteme` holds only the migration history: the older tables were removed
after 0.18.0 (migration V35, see [PostgreSQL](postgres.md#the-old-layer)).

## Path from here (proposed)

1. **Bronze.** Implemented, see [bronze layer](bronze.md).
2. **Silver.** The static dimensions and the dimension and fact contracts first (written, see [silver layer](silver.md)); then reviews, cards and decks,
   then notes and tasks (written). The rebuild command (written).
3. **Gold.** Daily Anki answers moved here and checked against the older values, then further metrics (written, see
   [gold layer](gold.md)).
4. **Consumers.** The restricted database user in Atlas, then the [EpistemeMCP](mcp.md) (both written), then Power BI.
5. **Retire** the old tables and the tool that used them (done in 0.19.0, migration V35).

The data was disposable until 2026-12-05. Since then it is [important](#the-data-is-important).

## The data is important

*Decided* by the owner on 2026-12-05, after bronze had run on Atlas and both kinds of restore had been tested (see
[Atlas](atlas.md#restore-drills-of-2026-12-05)). This replaces the earlier rule that current data may be thrown away.

- The database is never reset or discarded, and no change deletes or rewrites what bronze holds, without the owner's
  explicit approval. The same holds for history in silver that bronze could not give again.
- A schema change migrates the data. Dropping a table or column that holds data needs the owner's approval, and a restore
  drill before the release.
- A release with a migration is first rehearsed as an upgrade with the built images, and goes out only while the latest
  backup and the archiving of changes are succeeding.
- A rebuild of silver stays an ordinary operation: bronze gives it again.

Atlas's `scripts/restore-database.py episteme` restores the backup, to the latest state or, with `--time`, to a chosen
moment, into a temporary instance, kept with `--keep`; the live database is left as it is. Putting restored data back
into the live database is not scripted and has not been rehearsed. Backups are kept for 30 days, so that is how far back
a restore can reach.

