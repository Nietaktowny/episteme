# Gold layer

Gold holds the metrics, and is what consumers read. It is PostgreSQL only, in the schema `gold`, and consists of views
over [silver](silver.md), so a changed rule needs a migration and no reload. See the
[data architecture](data-architecture.md#gold-decided). Begun with migration V25; V26 added the metrics beyond the
daily answers, V27 the [reader](#access), V28 subjects and the splits,
V29 the knowledge flow of the vault, V30 the growth of Anki areas, V31 the knowledge held, V32 projects and tasks, V33 daily notes and weekly reviews, V34 vault and Anki health and V36 the [calendar](#calendar). What is still to come is in
[Learning and productivity metrics](metrics.md).

| View | One row per | Holds |
|---|---|---|
| `gold.metric` | metric version | name, owner, grain, time basis, "as was" or "as is", filters, coverage rule and the view |
| `gold.metric_query` | metric version | source, view of the covered days, measures, dimensions and ratios |
| `gold.metric_exclusion` | metric that leaves items out | why, and how many now |
| `gold.source_freshness` | source | publication and observation time of the data, its age, the last attempt, ingestions waiting and open findings |
| `gold.anki_day`, `gold.anki_created_day`, `gold.vault_dated_day`, `gold.vault_observed_day` | covered day | calendar labels and coverage |
| `gold.anki_observed_day` | day from the first to the latest copy of the collection | calendar labels and coverage |
| `gold.metric_stock` | metric with stocks | which of its measures are stocks |
| a view per [metric](#metrics) | day, and the metric's dimensions | measures, coverage, calendar labels and the metric's name and version |

`freshness` is `recent` if the latest data in silver was observed within two hours, else `stale`; `missing` if there is
none. It describes when Episteme read the published copy, not whether Anki was synced to it.

## Calendar

`gold.calendar` is one date table for all metrics: one row per day, without gaps, from 1 January of the first year any
metric has a day to 31 December of the present year. It holds `day`, the labels and sort keys the metric views repeat
(`day_label`, `weekday_label`, `weekday_sort`, `week_label`, `week_sort`, `month_label`, `month_sort`, `year_label`,
`year_sort`), and `quarter_label`, `quarter_sort` and `is_weekend`. Weeks are ISO weeks, so a week label may name
another year than the day's. It says nothing about coverage: that differs between sources and stays with each metric. A
day in the calendar without a row in a metric is unknown for that metric, not zero.

The metric views keep their own calendar columns, so a single metric can be read without a join.

In Power BI:

1. Import `gold.calendar` and mark it as the date table, on `day`.
2. Relate `calendar[day]`, one to many and filtering one way, to `day` of each metric view you import. For the lists
   beside the metrics, relate it to `since_day`.
3. Sort each label by its key: `weekday_label` by `weekday_sort`, `week_label` by `week_sort`, `month_label` by
   `month_sort`, `quarter_label` by `quarter_sort`.
4. Take dates in visuals and slicers from the calendar, and hide the date columns of the metric views. Switch off
   **Auto date/time**, which would add hidden date tables of its own.

A stock, such as mature cards, still must not be added over the days of a month or a year: take its value on one day.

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
| `anki.cards_removed.daily` 1 | `anki_cards_removed_daily` | `cards_removed` | Anki splits |
| `anki.cards_moved.daily` 1 | `anki_cards_moved_daily` | `cards_moved` | `changed_label`, and `from_` and `to_` of subject group, subject, topic and deck |
| `anki.notes_edited.daily` 1 | `anki_notes_edited_daily` | `notes_edited`, `notes_retagged` | subject group, subject, topic, origin |
| `anki.collection_size.daily` 1 | `anki_collection_size_daily` | `cards` (stock), `cards_added`, `cards_removed`, `cards_moved_in`, `cards_moved_out` | Anki splits without origin |
| `vault.ankification_waiting.daily` 1 | `vault_ankification_waiting_daily` | `waiting_notes`, `waiting_days`, `with_creation_date` (all stocks); ratio `mean_days_waiting` | Vault splits |
| `anki.cards_held.daily` 1 | `anki_cards_held_daily` | `mature_cards`, `young_cards` (stocks) | Anki splits |
| `anki.backlog.daily` 1 | `anki_backlog_daily` | `due_cards`, `overdue_cards`, `overdue_days` (all stocks); ratio `mean_days_overdue` | Anki splits |
| `vault.notes_created.daily` 2 | `vault_notes_created_split_daily` | `notes_created`, `dated_by_vault`, `dated_by_observation` | `note_type_label`, Vault splits |
| `vault.sources_consumed.daily` 1 | `vault_sources_consumed_daily` | `sources_consumed` | `kind_label`, Vault splits |
| `vault.ankified.daily` 1 | `vault_ankified_daily` | `notes_ankified`, `days_to_ankify`, `with_creation_date`; ratio `mean_days_to_ankify` | Vault splits |
| `vault.knowledge_gaps.daily` 1 | `vault_knowledge_gaps_daily` | `open_gaps` (stock), `gaps_added`, `gaps_filled`, `gaps_removed` | `folder_label`, `lane_label`, as is |
| `vault.ankification.daily` 1 | `vault_ankification_daily` | `evergreen_notes`, `ankified_notes`, `changed_since_ankified` (all stocks); ratios `ankified_share`, `changed_share` | Vault splits |
| `vault.projects.daily` 1 | `vault_projects_daily` | `projects`, `dod_boxes`, `dod_ticked` (stocks); ratio `dod_ticked_share` | `status_label`, `lane_label`, `archive_label` |
| `vault.project_events.daily` 1 | `vault_project_events_daily` | `projects_started`, `projects_done`, `projects_abandoned`, `projects_paused`, `projects_resumed`, `days_to_close`, `closed_with_start_date`; ratio `mean_days_to_close` | `lane_label`, as is |
| `vault.project_updates.daily` 1 | `vault_project_updates_daily` | `log_entries`, `days_since_previous`, `with_previous`, `changed_without_entry`; ratio `mean_days_between_entries` | `project_label`, `lane_label`, `archive_label`, as is |
| `vault.tasks_created.daily` 1 | `vault_tasks_created_daily` | `tasks_created`, `dated_by_vault`, `dated_by_observation` | `lane_label`, `priority_label`, as is |
| `vault.task_days.daily` 1 | `vault_task_days_daily` | `new_task_days`, `days`, `days_since_previous`, `with_previous`; ratios `share_of_days`, `mean_days_between` | none |
| `vault.tasks_completed.daily` 2 | `vault_tasks_done_daily` | `tasks_completed`, `dated_by_vault`, `dated_by_observation`, `completed_with_due_date`, `completed_on_time`, `completed_late`, `days_late`; ratios `on_time_share`, `mean_days_late` | `lane_label`, `priority_label`, as is |
| `vault.tasks_overdue.daily` 1 | `vault_tasks_overdue_daily` | `overdue_tasks`, `overdue_days` (stocks), `due_dates_moved`, `days_moved`; ratio `mean_days_overdue` | `lane_label`, `priority_label`, as is |
| `vault.notes_written.daily` 2 | `vault_notes_written_split_daily` | `note_days` | `note_type_label` as was; Vault splits |
| `vault.daily_notes.daily` 1 | `vault_daily_notes_daily` | `days`, `days_with_note`, `days_with_own_text`, `daily_notes`, `words`, `days_since_previous_note`, `with_previous_note`, `days_since_previous_written`, `with_previous_written`; ratios `share_with_note`, `share_with_own_text`, `mean_words`, `mean_days_between_notes`, `mean_days_between_written` | none |
| `vault.reviews.daily` 1 | `vault_reviews_daily` | `reviews`, `with_range`, `range_days`, `daily_notes_covered`, `written_days_covered`, `days_since_previous`, `with_previous`, `days_not_covered`, `days_covered_twice`, `with_previous_range`, `with_my_review`, `my_review_filled`, `my_review_words`; ratios `mean_range_days`, `mean_daily_notes_covered`, `share_of_days_with_note`, `mean_days_between`, `my_review_filled_share` | `review_label` |
| `vault.review_age.daily` 1 | `vault_review_age_daily` | `days_since_review`, `days_since_covered` (stocks) | none |
| `vault.findings.daily` 1 | `vault_findings_daily` | `open_findings`, `open_days` (stocks), `findings_opened`, `findings_closed`; ratio `mean_days_open` | `finding_label`, `note_type_label`, `folder_label`, `archive_label`, as is |
| `anki.findings.daily` 1 | `anki_findings_daily` | as above | `finding_label`, `note_type_label`, as is |
| `vault.ages.daily` 1 | `vault_ages_daily` | `waiting_items`, `waiting_days`, `at_least` (stocks); ratio `mean_waiting_days` | `waiting_label`, `folder_label`, `archive_label`, `lane_label`, as is |
| `anki.card_health.daily` 1 | `anki_card_health_daily` | `cards`, `new_cards`, `new_waiting_days`, `suspended_cards`, `suspended_days`, `suspended_at_least`, `lapsed_cards`, `lapses` (stocks); ratios `new_share`, `mean_days_new`, `suspended_share`, `mean_days_suspended`, `lapsed_share` | Anki splits, `lapses_label` |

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
- **Changes of the collection** (added, removed, moved, edited, size) are known only from Episteme's first copy of it,
  by the day Episteme saw them. Several changes between two copies show as one. They are grouped **as was**: by the deck
  and tags the card had then.
- **Moves** are changes of a card's home deck or of its note's `domain::` or `topic::` tags. They are neither added nor
  removed. Renaming a deck and filtered decks are not moves. A card deleted and created again is one removed and one
  added.
- **Collection size** on a day is the day before, plus added and moved in, less removed and moved out. In a coarser
  split a move within one value appears on both sides.
- **Held** cards are mature at an interval of 21 days or more and young from 1 to 20 days. New cards, cards in learning
  or relearning steps and reset cards are neither; suspended cards count. History is rebuilt from the review log, and
  from the first copy of the collection also from what each copy showed. A card with an interval and no history
  appears only then. A card deleted before Episteme saw it counts up to its last review, so earlier totals are at
  least what was held.
- **Backlog** is the learning, review and relearning cards due on or before a day that are neither suspended nor
  buried; overdue are those due before it. It starts with the first copy. A day shows the state of its latest copy.
- **Waiting** Evergreen notes are written ones without an `ankified_date`; their age counts from `created`, where
  stated.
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
- **Projects** are the notes that declare `type: project`; a note typed only by its folder, such as a task list in
  `10_Projects`, is not one. Statuses over time and pauses are known from the first observation; starts and closings also
  from `created` and `closed_date`. A project closes when it has the status done or abandoned: on its `closed_date`,
  else when it was seen to go there from active or paused. Setting an old status such as `closed` to done is not a
  closing.
- **Log entries** are the days of headings under `## Log` that begin with a date, as the project states now.
- **Overdue** before the first observation is rebuilt from due and done dates, with the due date first seen.

```sql
SELECT month_label, sum(reviews_recalled)::numeric / nullif(sum(reviews), 0) AS recall
FROM gold.anki_recall_split_daily GROUP BY month_sort, month_label ORDER BY month_sort;
SELECT lane_label, sum(tasks_completed) AS tasks FROM gold.vault_tasks_done_daily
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

Measured on 2026-12-04, with V30, on copies of the local collection and vault in a PostgreSQL limited to 512 MiB, with
50 cards deleted, 300 moved and 200 notes edited or retagged in the copy: the metrics gave those figures, and the
18,464 cards held equalled a direct count. Reading all of the collection size or of the moved cards took under 0.7 s,
`knowledge_to_cards` 2.9 s and focus 3.1 s, and no process was killed.

Measured on 2026-12-04, with V31, on a copy of the local collection in a PostgreSQL limited to 512 MiB: today's 8,900
mature and 288 young cards and 445 due cards equalled counts made directly on the collection file, and so did 399
overdue cards with 14,189 days overdue, once the nine learning cards left from earlier days were counted too. Reading
all of the cards held took 2.5 s, the backlog 0.3 s, and no process was killed.

Measured on 2026-12-04, with V32, on a copy of the local vault in a PostgreSQL limited to 512 MiB: monthly counts of
59 projects started, 13 done, 1 abandoned and 347 log entries equalled a separate count of the files. Tasks created
(310), completed (302), completed late and their days late differed from it only by three task lines that this older
copy still held with an empty id. The 1,053 overdue task-days equalled those computed from the completed tasks. Each
metric took under 0.2 s and no process was killed.

Measured on 2026-12-05, with V33, on a copy of the local vault in a PostgreSQL limited to 512 MiB: the 245 days with a
daily note, the 214 of them with own text and the words of each equalled a separate count of the files, sampled empty
and written days read as such, and the 12 weekly reviews, their ranges and My review words matched the notes. Each
metric took under 0.2 s and no process was killed.

Measured on 2026-12-05, with V34, on copies of the local collection and vault in a PostgreSQL limited to 512 MiB:
cards, new, suspended and lapsed cards, lapses and the 4,342 notes without a domain tag equalled direct counts of the
collection file; the findings against the old health rules are in [Metrics](metrics.md#compared-with-the-old-rules).
Reading all of the card health took 5 s, the findings under 0.4 s, and no process was killed.

## Lists beside the metrics

`gold.vault_findings` and `gold.anki_findings` hold one row per finding: `finding_label`, `old_rule` (the health rule
of the earlier layers that found the same), `item_label`, `since_day`, `until_day`, `days_open`, `seen_at_first` (it
was there when first observed, so it may be older) and `state_label` (Open, Gone or Note gone). `gold.vault_ages`
lists what waits in the vault on the latest observed day, since when, and whether that is only a lower bound.
Findings carry no severity and no limit.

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

## Knowledge beside cards

`learning.knowledge_to_cards` version 1, the function `gold.knowledge_to_cards(last_day, window_days, level)`, puts
three signals of [focus](#focus) side by side for each subject group or subject: Evergreen notes created, Evergreen
notes ankified and Anki cards created in the window, each with its share. `share_difference_points` is the share of
notes created less the share of cards created, in percentage points: positive where more of the writing than of the
cards went to the subject. Levels are `group` and `subject` only, since Evergreen notes state no topics. A particular
note cannot be linked to its cards. `small_sample` marks fewer than 30 notes or cards.

```sql
SELECT * FROM gold.knowledge_to_cards(NULL, 90, 'subject');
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

**Against version 1,** the daily answers of the older tool, removed with its recorded runs by migration V35:

- An answer keeps the Anki day it had when Episteme took it in. Version 1 moved past answers to other days after a
  change of Anki's rollover hour. This is why version 2 is a new version.
- Version 2 has no values "as of" an earlier run.
- Version 2 follows silver, which the Atlas job fills for Anki only with `ATLAS_SILVER_ANKI=on`.

Compared on 2026-12-04 on a copy of a local Anki collection, loaded both ways into a PostgreSQL limited to 512 MiB:
all 1,978 days, 224,445 answers, had the same count and coverage. Reading the whole gold view took about 0.1 s, so it
stays a plain view. On Atlas, with 0.10.0 the same day, both versions agreed on all 1,977 days, 224,609 answers, in
count and coverage, before and after a rebuild of silver (see [Atlas](atlas.md)).

## Access

Gold has two readers, both Atlas users with `restricted` database access, which may connect to the database and hold no
memberships:

| User | Reader |
|---|---|
| `app_episteme_mcp_main` | the [EpistemeMCP](mcp.md); created by Atlas for the `episteme-mcp` app |
| `powerbi` | Power BI; added in the Atlas console as an external user of database `main` |

`gold.grant_readers()` gives each of them that exists `USAGE` on `gold` and `SELECT` on its relations, also those added
later. V27 and V30 call the function, and so does every Atlas `sync`, which covers a user created after the migration.
The readers have no grant on bronze or silver; gold views run with their owner's rights. Another
reader needs its name in the function, in a new migration: a restricted user otherwise connects and sees nothing.

Measured on 2026-12-04, with V28, on a copy of a local Anki collection and vault in a PostgreSQL limited to 512 MiB:
reading all of an Anki metric took 0.3 to 1.9 s, focus 1.6 to 1.8 s, and no process was killed. 224,445 answers added
up to the same total as in version 2.
