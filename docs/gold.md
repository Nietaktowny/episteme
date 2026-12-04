# Gold layer

Gold holds the metrics, and is what consumers read. It is PostgreSQL only, in the schema `gold`, and consists of views
over [silver](silver.md), so a changed rule needs a migration and no reload. See the
[data architecture](data-architecture.md#gold-decided). Begun with migration V25; V26 added the metrics beyond the
daily answers, V27 the [reader](#access) and V28 subjects and the splits. What is still to come is in
[Learning and productivity metrics](metrics.md).

| View | One row per | Holds |
|---|---|---|
| `gold.metric` | metric version | name, owner, grain, time basis, "as was" or "as is", filters, coverage rule and the view |
| `gold.metric_query` | metric version | source, view of the covered days, measures, dimensions and ratios |
| `gold.metric_exclusion` | metric that leaves items out | why, and how many now |
| `gold.source_freshness` | source | publication and observation time of the data, its age, the last attempt, ingestions waiting and open findings |
| `gold.anki_day`, `gold.anki_created_day`, `gold.vault_dated_day`, `gold.vault_observed_day` | covered day | calendar labels and coverage |
| a view per [metric](#metrics) | day, and the metric's dimensions | measures, coverage, calendar labels and the metric's name and version |

`freshness` is `recent` if the latest data in silver was observed within two hours, else `stale`; `missing` if there is
none. It describes when Episteme read the published copy, not whether Anki was synced to it.

## Metrics

Every metric view has `day`, calendar labels with their sorts, `coverage`, `metric_code` and `metric_version`. Its
measures can be added over days and over its dimensions. A ratio is divided only after adding.

| Metric | View | Measures | Dimensions |
|---|---|---|---|
| `anki.answers.daily` 3 | `anki_answers_split_daily` | `answers` | Anki splits |
| `anki.study_time.daily` 2 | `anki_study_time_split_daily` | `study_seconds`, `answers`; ratio `seconds_per_answer` | Anki splits |
| `anki.recall.daily` 2 | `anki_recall_split_daily` | `reviews`, `reviews_recalled` and the same for mature cards; ratios `recall`, `mature_recall` | Anki splits |
| `anki.ratings.daily` 1 | `anki_ratings_daily` | `rated`, `again`, `hard`, `good`, `easy`; their shares | Anki splits |
| `anki.study_days.daily` 1 | `anki_study_days_daily` | `study_days`, `days`; ratio `share_of_days` | none |
| `anki.cards_started.daily` 2 | `anki_cards_started_split_daily` | `cards_started` | Anki splits |
| `anki.cards_created.daily` 1 | `anki_cards_created_daily` | `cards_created` | Anki splits |
| `vault.notes_created.daily` 2 | `vault_notes_created_split_daily` | `notes_created`, `dated_by_vault`, `dated_by_observation` | `note_type_label`, Vault splits |
| `vault.sources_consumed.daily` 1 | `vault_sources_consumed_daily` | `sources_consumed` | `kind_label`, Vault splits |
| `vault.ankified.daily` 1 | `vault_ankified_daily` | `notes_ankified`, `days_to_ankify`, `with_creation_date`; ratio `mean_days_to_ankify` | Vault splits |
| `vault.knowledge_gaps.daily` 1 | `vault_knowledge_gaps_daily` | `open_gaps` (stock), `gaps_added`, `gaps_filled`, `gaps_removed` | `folder_label`, `lane_label`, as is |
| `vault.ankification.daily` 1 | `vault_ankification_daily` | `evergreen_notes`, `ankified_notes`, `changed_since_ankified` (all stocks); ratios `ankified_share`, `changed_share` | Vault splits |
| `vault.tasks_completed.daily` 1 | `vault_tasks_completed_daily` | `tasks_completed`, `dated_by_vault`, `dated_by_observation` | `lane_label`, as is |
| `vault.notes_written.daily` 1 | `vault_notes_written_daily` | `note_days` | `note_type_label`, `lane_label`, as was |

The exact filters and coverage rules are in `gold.metric`.

- **Anki splits** are `subject_group_label`, `subject_label`, `topic_label`, `deck_label`, `root_deck_label` and
  `origin_label`, all as is: today's tags, decks and groups, also for old answers. Subjects and topics come from the
  note's `domain::` and `topic::` tags, ignoring case; groups from the vault's `Subjects` note
  ([silver](silver.md#subjects)). A note with several is split equally, so measures can be fractions and add up to the
  whole. `origin_label` says whether the note is tagged `auto_generated`; without the tag it is not known who made it.
  Cards deleted before Episteme saw them are Unknown in every split.
- **Small samples:** a ratio over fewer than 30 reviews or answers is named in the row's `small_sample` by the
  EpistemeMCP; the limit is in `gold.metric_query.ratios`.
- **Vault splits** are `folder_label`, `archive_label`, `lane_label`, `subject_group_label`, `subject_label` and
  `topic_label`, as is. A note's subject is its `domain`; sources have none. A note with several topics is split equally.
- **Stocks** (`gold.metric_stock`) say how much there was at the end of a day. Add them over dimensions, never over
  days: over a period, take its last covered day, as the EpistemeMCP does.
- **Empty files** are not notes yet: they do not count as created. Empty Evergreen files are the knowledge gaps.
- **Ankifying** is what `ankified_date` states. Only the latest date of a note is known from before the first
  observation. A change of text after it is seen only from the first observation.
- **Study days** has no splits, since a day with two subjects would count twice.
- **Cards created** counts every card Episteme knows, by the creation time in its id. Imported cards keep the date
  they were made, so days before the first review exist and are partial.
- **Recall** counts answers to due cards (kind Review): remembered means Hard, Good or Easy. A card is mature when its
  interval before the review was at least 21 days.
- **Views with dimensions** have rows only where something happened. Which days are covered is in the view that
  `gold.metric_query` names as `coverage_relation`.
- **Vault dates** (decided 2026-12-04): the date the vault states, else the day Episteme observed the event. What was
  already there at the first observation without a date has no day; `gold.metric_exclusion` counts it.
- **Vault coverage:** before the first observation, a day holds only what the vault still states, so it is `partial`.
  `vault.notes_written.daily` is observation only and starts at the first observation.
- **Notes created** counts notes still in the vault, so a note renamed beyond recognition is not counted twice.
  **Tasks completed** counts a task also after it left the vault, since its id identifies it.

```sql
SELECT month_label, sum(reviews_recalled)::numeric / nullif(sum(reviews), 0) AS recall
FROM gold.anki_recall_split_daily GROUP BY month_sort, month_label ORDER BY month_sort;
SELECT lane_label, sum(tasks_completed) AS tasks FROM gold.vault_tasks_completed_daily
WHERE day >= DATE '2026-11-01' GROUP BY lane_label ORDER BY tasks DESC;
```

Measured on 2026-12-04 on a copy of a local Anki collection and vault, in a PostgreSQL limited to 512 MiB: reading all
of an Anki metric took 0.5 s, activity by deck 1.3 s, a vault metric under 0.1 s, and no process was killed. The deck
view's answers, study time, reviews and recalled reviews added up to the collection-wide metrics. 543 notes and 23
completed tasks had a stated date; 392 notes without one had been there from the start.

Measured on 2026-12-04 on a copy of the local vault, in a PostgreSQL limited to 512 MiB: each vault metric took under
0.1 s and focus 1.5 s, and no process was killed. Notes created (543), sources consumed (150) and Evergreen notes
ankified (42) equalled a separate count of the files by month, once two flaws of that count were corrected; 73 open
gaps and 127 written Evergreen notes matched too.

## Focus

`learning.focus` version 2, the function `gold.focus(last_day, window_days, level)`, gives each subject group's,
subject's or topic's share of each signal in the window of days ending on `last_day` (default: the last day both Anki
and the vault cover, 90 days, groups): `study_time` in seconds, `cards_started` and `cards_created` of Anki;
`evergreen_created` and `evergreen_ankified` of the vault, by group and subject; `sources_consumed`, by topic, since
sources have no subject. Beside each stand the share in the window of the
same length before and the change in percentage points. The signals are separate and never blended. Unknown is part of
the whole. The window before is empty unless the signal's source reaches back to its first day; before the first observation the
vault holds only what it still states. `small_sample` marks a row
resting on fewer than 30 answers or cards in both windows.

```sql
SELECT * FROM gold.focus(DATE '2026-11-30', 90, 'subject') WHERE signal = 'study_time';
```

## Daily Anki answers, version 2

Version 3 of the metric, above, splits these answers. The view of version 2 stays, as the covered days of the Anki
metrics are its days.

`anki.answers.daily` counts answers across the whole collection per Anki day: review log entries of the kinds
Learning, Review, Relearning and Filtered, whatever happened to the card since.

```sql
SELECT * FROM gold.source_freshness WHERE source_code = 'anki';
SELECT day, answers, coverage FROM gold.anki_answers_daily
WHERE day BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'
ORDER BY day;
SELECT month_label, sum(answers) AS answers, count(*) FILTER (WHERE coverage = 'partial') AS partial_days
FROM gold.anki_answers_daily GROUP BY month_sort, month_label ORDER BY month_sort;
```

Rows run from the day of the earliest review ever seen to the day of the latest copy silver has taken in. Those two
days are `partial`; the others are `covered` and may be zero. A day without a row is unknown, not zero. Coverage
describes the log as it was seen, not every review ever made.

**Against version 1** ([daily Anki answers](anki-daily-answers.md)):

- An answer keeps the Anki day it had when Episteme took it in. After a change of Anki's rollover hour, version 1
  moves past answers to other days and version 2 does not. This is why it is a new version.
- Version 2 has no values "as of" an earlier run. Version 1's `anki_answers_daily_at_v1` keeps that.
- Version 2 follows silver, which the Atlas job fills for Anki only with `ATLAS_SILVER_ANKI=on`.

Compared on 2026-12-04 on a copy of a local Anki collection, loaded both ways into a PostgreSQL limited to 512 MiB:
all 1,978 days, 224,445 answers, had the same count and coverage. Reading the whole gold view took about 0.1 s, so it
stays a plain view. The tests compare both versions after corrections, moved and new reviews, a deleted card and a
rebuild of silver.

Version 1, its command `episteme anki daily-answers` and its tables stay.

On Atlas, with 0.10.0 on 2026-12-04, versions 1 and 2 agreed on all 1,977 days, 224,609 answers, in count and
coverage, before and after a rebuild of silver (see [Atlas](atlas.md)).

## Access

The [EpistemeMCP](mcp.md) reads through its own user, `app_episteme_mcp_main`. Atlas creates it from the `restricted`
database access of the `episteme-mcp` app: it may connect to the database and holds no memberships.
`gold.grant_readers()` gives it `USAGE` on `gold` and `SELECT` on its relations, also those added later. V27 calls the
function, and so does every Atlas `sync`, which covers a user created after the migration. The user has no grant on
bronze, silver or the older tables; gold views run with their owner's rights.

Measured on 2026-12-04, with V28, on a copy of a local Anki collection and vault in a PostgreSQL limited to 512 MiB:
reading all of an Anki metric took 0.3 to 1.9 s, focus 1.6 to 1.8 s, and no process was killed. 224,445 answers added
up to the same total as in version 2.
