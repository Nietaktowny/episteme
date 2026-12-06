# Silver layer

The second layer of the [data architecture](data-architecture.md): validated data modelled for analysis, built from
[bronze](bronze.md) only. PostgreSQL, schema `silver`, migrations V21 to V23. The hourly Atlas `sync` loads it after bronze;
if that fails, silver stays as it was and the job fails.

It holds the contracts, the static dimensions, the fact of the ingestions, the table of rejected values,
[Anki](#anki) and [the vault](#the-vault).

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

`reject` holds values silver cannot take as they are, with a reason. The vault's [findings](#findings) are there.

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

## Subjects

`dim_subject` holds one version of each subject listed in the `Groups` table of the vault's
`_system/My PKM/Subjects.md`, with its group (migration V28). Only that table is read, and values are taken as
written; a subject is `lowercase_snake_case`. Each version of the note that bronze holds is applied in order, also
those from before silver knew subjects. A table that cannot be read, or the note's removal, leaves the groups as they
were and raises a finding (`entity` `subject_map`).

`silver.anki_note_class` gives each Anki note, as tagged today, a row per pair of its subjects and topics with weights
that add to 1; a subject without a listed group is `Ungrouped`. The Anki splits of [gold](gold.md#metrics) rest on it.

## The vault

| Table | One row per | Notes |
|---|---|---|
| `dim_note` | version of a note | path, title, folder, type, status, kind, lane, domain, topics, links, source properties and dates; of a project, its log days and Definition of Done boxes; words of a daily note's Thoughts and of a review's My review; the range, last review, review cycle and parent a note states |
| `dim_task` | version of a task with an id | text, note, priority, recurrence, creation date |
| `dim_lane` | version of a lane | whether a note in `20_Lanes` defines it, and which |
| `dim_domain`, `dim_topic` | cleaned value | |
| `bridge_note_topic` | topic of a note version | |
| `bridge_note_link` | link of a note version | target as written, whether embedded, and the note it leads to |
| `fact_note_state` | observed change of a note's file | size, lines, words, links, whether text or properties changed |
| `fact_task_change` | observed change of a task | status and the six task dates |
| `value_alias` | other spelling of a value | seeded with the known typo and one topic |

- **Projects.** Of a note of the type project, the days of the headings under `## Log` that begin with a date
  (`log_days`), and the checkboxes under `## Definition of Done`, all and ticked. Code blocks are not read.
- **Daily notes and reviews.** Of a note of the type daily_note, the words under `# Thoughts` (`thought_words`),
  without the template's placeholder; of a weekly_review, the words under `# My review` (`review_words`), without
  quoted lines, in which the template asks. Headings, checkbox marks and code blocks are not words. Empty without the
  heading. `start_range` and `end_range` become `range_start_on` and `range_end_on`. The words themselves are not kept
  in silver.
- **Versions.** A note gets a new version when something the dimension states changes: path, properties, topics, links,
  label, or what a project says of its log and boxes, or a daily note or review of its words. A text edit alone is only a fact. A change of the file's time alone is nothing.
- **Type.** The type a note writes; else the type its folder implies; templates are `template` whatever they write.
  The folder rules are Episteme's defaults, not the job's settings.
- **Renames.** The same note under a new path when exactly one removed and one added note of an ingestion have
  identical files (empty files do not count), or else the same file name and the same `created` date, as a project
  closed and archived within the hour does. A note renamed **and** edited between two publications, or moved and
  edited without a `created` date, is one removed and one new note.
- **Lanes.** `lane` and `area` are one concept, following the vault's `Properties` note: `lane` is canonical, as a link
  to a lane note. `lane_text` and `area_text` keep what the note says; `lane_key` is the cleaned value. A lane
  without a note in `20_Lanes` still gets a member, marked as not defined.
- **Links.** Found in text and properties, outside code. A link leads to a note by path or, nearest folder first, by
  name; `-1` if it leads to none, `-2` for other files. Current versions follow the vault: a target that appears or
  moves replaces the row. Rows of earlier versions keep what they led to.
- **Tasks.** Only tasks with an id. The label is the task's text; equal texts get the creation date, else the id.
- **Baseline.** The facts of the first load describe what was already there.
- **Rejected statuses and kinds** that are one word, such as `closed`, are kept as said and flagged. Anything else,
  such as a template's list of choices, is Unknown.

### Findings

A finding is a row of `reject` for a note (by path), a task (by id) or an Anki note (by id). While it lasts the row
is live; when the vault or the collection no longer shows it, the row is soft-deleted and `resolved_ingestion_id` says
by which ingestion. `silver.finding_episode` joins the rows of one finding into the time it lasted, also across a
rename or a change of its value. `rejected_value` holds what the note says.

| `reason_code` | Meaning |
|---|---|
| `unreadable_properties`, `not_utf8` | The note could not be read as written |
| `deprecated_property` | `area` or `updated` is used (a note of `type: skill` may state `updated`) |
| `conflicting_values` | `lane` and `area` name different lanes; `lane` wins |
| `unknown_lane` | No note in `20_Lanes` defines the lane |
| `misspelled_value` | A spelling listed in `value_alias` |
| `not_canonical_form` | A lane not written as a link, or a domain or topic not in `lowercase_snake_case` |
| `invalid_value`, `invalid_date` | A status, kind, year or date the property does not allow |
| `duplicate_task_id` | Two tasks share an id |
| `missing_value` | No `created` date on a typed note of a template 1.1 or later (not in `_system`), no `kind` on a source, no `closed_date` on a done or abandoned project, no range on a weekly review of 1.1 or later |
| `unexpected_value` | A `closed_date` on an active or paused project |
| `inverted_range`, `not_a_list` | A range that ends before it starts; `topics` that are not a list |
| `unknown_link` | A `parent` link that leads to no note |
| `untyped_note`, `empty_note`, `duplicate_content` | Outside the archive: no type (not in `_system` or the inbox), an empty file that is not an Evergreen placeholder, the same text as another note |
| `no_subject`, `empty_first_field`, `empty_field`, `duplicate_front` | Of Anki notes: no `domain::` tag, empty fields, the same first field as another note of the type |

`invalid_value` also covers a type the vault does not register, a review cycle other than weekly or monthly; `parent`
not written as one link is `not_canonical_form`; the properties `updated`, `lane_tag`, `related` and `ankified` are
`deprecated_property`, like `area`.

Templates are not checked, apart from whether their properties can be read. Archived notes are checked: join
`dim_note.is_archived` to leave them out, since the vault does not migrate history.

```sql
SELECT n.note_path, r.field, r.reason, r.rejected_value
FROM silver.reject r JOIN silver.note_current n ON n.note_path = r.natural_key
WHERE NOT r.is_deleted AND r.entity = 'note' AND NOT n.is_archived AND NOT n.is_template;
```

A new alias is a row in `value_alias`, added by a migration. It applies to notes read after it; a
[rebuild](#rebuilding) applies it to all.

On a copy of the real vault on 2026-12-04 (935 notes, 31 tasks, 22 ingestions) the load took 2 s on a PostgreSQL
limited to 256 MiB and added about 2 MB, with 192 findings: 122 in archived notes or templates, 66 about the spelling
of topics in other notes, and 4 active projects whose lane is not written as a link. The vault had not changed since bronze began, so changes, renames and deletions are covered by
tests only.

On Atlas, 0.9.0 applied all 23 vault ingestions on 2026-12-04 and the result matched the mirror tables
(see [Atlas](atlas.md)). It held 936 notes, 31 tasks, 14 domains and 232 topics; the lanes Career and Family are
used without a defining note. The findings numbered 192 again: 122 in archived notes or templates, and in the others
60 topics not in canonical form, 6 listed misspellings and the 4 lanes. The one note that had appeared since the
first observation was recorded as added; changes, renames and deletions have still not occurred there.

`silver.anki_collection_current` is a view with one row, the rollover hour silver last took in from the collection.

## Rebuilding

`python -m episteme.cli.atlas rebuild-silver` builds silver again from bronze, so that the present cleaning rules and
aliases apply to all of history. It downloads nothing. Use it after a release that changes how silver reads a value,
or adds an alias.

- It empties the built tables and applies every accepted ingestion again, in **one transaction**. Readers of silver
  wait until it ends and then see the new rows; a failure leaves the old ones.
- The static dimensions, the special members and `value_alias` stay.
- Surrogate keys change, and an old key is never given to another entity. Row times (`inserted_at`, `updated_at`)
  are those of the rebuild, and soft-deleted rows are only those that replaying bronze produces.
- Anki is always included, whatever `ATLAS_SILVER_ANKI` says.
- It holds the writer lock of the jobs: a `sync` that starts meanwhile fails and the next one catches up.
- Its time grows with the number of ingestions that changed something, and until it ends the disk holds both the old
  and the new silver. A copy of the local Anki collection with 31 ingestions took 80 s on a PostgreSQL limited to
  512 MiB, against 67 s to load them one by one, without running out of memory; the database did not grow.

On Atlas, a rebuild on 2026-12-04 took 35.6 s for 25 ingestions of each source and reproduced silver (see
[Atlas](atlas.md)).

Emptying uses `TRUNCATE`, which the contracts refuse except in a transaction that sets `silver.rebuild` (migration
V24). `DELETE` stays refused.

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
