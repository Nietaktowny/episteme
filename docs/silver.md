# Silver layer

The second layer of the [data architecture](data-architecture.md): validated data modelled for analysis, built from
[bronze](bronze.md) only. PostgreSQL, schema `silver`, migrations V21 and V22. The hourly Atlas `sync` loads it after bronze;
if that fails, silver stays as it was and the job fails.

So far it holds the contracts, the static dimensions, the fact of the ingestions, the table of rejected values and
[Anki](#anki). Vault notes and tasks come next.

## Static dimensions

Each has a surrogate key `<name>_sk`, a `<name>_label`, a `<name>_description` and a `<name>_sort`. The key `-1` is
**Unknown**; `-2`, where it exists, **Not applicable**.

| Table | Rows |
|---|---|
| `dim_date` | every day of 2000-2040, with weekday, ISO week, month, quarter and year labels and their sorts |
| `dim_hour` | the hour of the day in Europe/Warsaw |
| `dim_source_system` | Obsidian, Anki |
| `dim_ingestion_status` | Accepted, Quarantined, Failed |
| `dim_rating` | Again, Hard, Good, Easy, Not applicable |
| `dim_review_kind` | Learning, Review, Relearning, Filtered, Manual, Rescheduled |
| `dim_card_state` | New, Learning, Review, Relearning |
| `dim_card_availability` | Active, Suspended, Buried |
| `dim_task_status` | To do, In progress, Done, Cancelled, Not a task |
| `dim_change_kind` | Baseline, Added, Changed, Renamed, Removed |

`*_code` columns hold the source's own value, for loading.

## Facts and rejects

`fact_ingestion` has one live row per bronze ingestion, with its source, status, observation date and hour (Warsaw)
and record counts. `records_seen` is empty if the input was not compared, because it was unchanged or failed.
Releasing a quarantined ingestion soft-deletes its row and adds a new one.

`reject` is for values silver cannot take as they are, with a reason. Nothing writes to it yet.

## Anki

The Atlas job applies Anki ingestions only with `ATLAS_SILVER_ANKI=on`, set since 0.8.2. The first attempt, with a
256 MiB database, ran it out of memory; the build succeeded with 512 MiB and JIT off (see [Atlas](atlas.md)).

| Table | One row per | Notes |
|---|---|---|
| `dim_deck` | version of a deck | full path as label, parent, root, depth, options preset, daily limits, desired retention |
| `dim_anki_note_type` | version of a note type | field and template names, whether cloze |
| `dim_anki_note` | version of an Anki note | text of the fields, cleaned sort field (`title`), note type, tags, flags |
| `dim_anki_tag` | version of a tag | tags are matched ignoring case |
| `dim_card` | version of a card | note, note type, home deck, template; scheduling is not here |
| `bridge_anki_note_tag` | tag of a note version | |
| `fact_review` | entry of the review log | Anki day, Warsaw hour, card, note, deck and note type, rating, kind, duration, intervals, ease |
| `fact_card_change` | observed change of a card | state, availability, due, interval, ease, repetitions, lapses, FSRS state |
| `load_step` | bronze ingestion silver has applied | |

- **Order.** Accepted Anki ingestions are applied one by one, each in a transaction. A failure keeps those before it,
  and the next run continues.
- **Labels.** A note is labelled by its sort field, without formatting, cut to 80 characters. A card adds the template
  or cloze number when its note type has several. Labels that collide get the time the note or card was added.
- **As was.** `*_sk` on a review is the version valid when it happened. A review older than the first version, and
  older than the input before the one that brought it, gets Unknown: nobody saw the card then. All reviews of the
  first load are therefore "as is" only. The deck of such a review is Unknown too; group "by today's deck" through
  `card_current.deck_key`.
- **Deleted cards.** A card that has reviews but was gone before bronze saw it gets a deleted member marked
  `is_inferred`.
- **Baseline.** The card changes of the first load describe what was already there. Leave Baseline out of activity.
- **Anki day.** The day of a review begins at the collection's rollover hour in Europe/Warsaw. Reviews already loaded
  keep their day if the setting changes.
- **Early inputs** of bronze, from before it kept card text, give notes and cards without text; the first input with
  text adds a new version of each.
- Card templates and styling stay in bronze.

On a copy of a real collection (14,771 notes, 232,000 reviews) a first build took 73 s on a PostgreSQL limited to
256 MiB, with no process killed, and added about 90 MB; 5,356 cards were inferred. A small later input took 2 s. This
test did not predict Atlas.

Reproduced afterwards with 210 MiB, half a CPU and no autovacuum: the review load was killed for memory, its plan
compiled by PostgreSQL's JIT. With `jit` off for the load, the same replay of an early and a later input finished
without a kill. At 195 MiB it already failed in the first bronze load, so the margin was small. On Atlas the database
now has 512 MiB.

## Contracts

Triggers enforce the rules of the [data architecture](data-architecture.md#silver-decided). A table opts in with a
function, in its migration:

| Call | The table gets |
|---|---|
| `silver.keep_rows(table)` | no `DELETE` or `TRUNCATE`; for static dimensions |
| `silver.add_fact_contract(table)` | the same, and updates only for soft deletion, which cannot be undone |
| `silver.add_dimension_contract(name)` | for `silver.dim_<name>` with versions: a new version closes the one before, rows are otherwise immutable, and the view `silver.<name>_current` shows one row per `<name>_key` |

After adding a column to a versioned dimension, call `add_dimension_contract` again so that the view has it.

## Using it

```sql
SELECT d.date_label, s.source_system_label, sum(f.records_changed) AS changed
FROM silver.fact_ingestion f
JOIN silver.dim_date d ON d.date_sk = f.observed_date_sk
JOIN silver.dim_source_system s USING (source_system_sk)
WHERE NOT f.is_deleted
GROUP BY d.date_sort, d.date_label, s.source_system_label
ORDER BY d.date_sort;
```
