# Learning and productivity metrics

Accepted by the owner on 2026-12-04; productivity and health were added and the order changed later that day. This
page says which metrics Episteme is to have, by which rules, and in which order they are built. What exists today, with its exact definition, is in `gold.metric` and [Gold](gold.md).

## Rules

- **Episteme collects and measures; it does not judge.** It has no targets, warnings, severities or limits that call
  a value good or bad. It records what happened and how long, how many or how often; the owner or another system
  decides what that means.
- **Subjects.** Anki and the vault use one vocabulary, a rule kept in the vault. Episteme takes values as written:
  it does not translate or alias them. `domain::` and `topic::` tags give an Anki note its subjects and topics, `domain`
  a note of the vault, `topics` a source. Sources have no subject.
- **Groups.** The `Groups` table of `_system/My PKM/Subjects.md` puts each subject in a group. Nothing else is read
  from that note. A subject it does not list is `Ungrouped`. A note that cannot be read leaves the last good table in
  place and raises a finding.
- **Unknown is shown.** An item without a subject or topic counts as `Unknown`. An item with several is split
  equally, so the parts add up to the whole.
- **As is.** History is grouped by today's tags, decks and groups.
- **Focus is observed, never declared.** The focus at a date is how activity was spread over the 90 days up to it,
  or any other window. The signals stay separate; there is no blended score.
- **Small samples are flagged.** A share or ratio resting on fewer than 30 items says so.

## Metrics

Anki metrics split by subject group, subject, topic, deck, top-level deck and whether a note is tagged as generated.
Vault metrics split by note type, folder, lane and archived, plus subject or topic where a note has one.

| Metric | Measures | History from | Step |
|---|---|---|---|
| `learning.focus` | each group's, subject's and topic's share of each signal in a window, and its change from the window before | as its signals | 1, vault signals in 2 |
| `anki.answers` | answers | 2021 | 1 |
| `anki.study_time` | time, seconds per answer | 2021 | 1 |
| `anki.recall` | recall, mature recall | 2021 | 1 |
| `anki.ratings` | shares of Again, Hard, Good, Easy | 2021 | 1 |
| `anki.study_days` | days with at least one answer; no splits, as days do not add up over subjects | 2021 | 1 |
| `anki.cards_started` | cards studied for the first time | 2021 | 1 |
| `anki.cards_created` | cards created, of those Episteme knows | creation dates | 1 |
| `anki.cards_held` | cards at intervals of 21 days or more on a date, and those from 1 to 20 days | rebuilt from reviews, with limits for deleted cards | 3 |
| `anki.backlog` | cards due and overdue, and the days they are overdue | Episteme's first load | 3 |
| `vault.notes_created` | notes by type, without empty placeholders | stated `created` dates | 2 |
| `vault.sources_consumed` | sources, by kind and topic | `consumed_on` | 2 |
| `vault.knowledge_gaps` | empty Evergreen placeholders open, added, filled | first load | 2 |
| `vault.ankification` | share of Evergreen notes ankified and those changed since (`vault.ankification`); days from creation to the latest ankifying (`vault.ankified`) | shares over time from the first load | 2 |
| `vault.notes_written` | days on which a note changed | first load | 4 |
| `vault.projects` | projects active, paused, started, done and abandoned, by lane; days from start to close; ticked boxes of the definition of done | stated dates; pauses from the first load | 4 |
| `vault.project_updates` | dated log entries of a project and the days between them; other changes of its text separately | log headings; other changes from the first load | 4 |
| `vault.tasks_created` | tasks with an id created; days with a new task and the gaps between them | stated dates | 4 |
| `vault.tasks_completed` | completed tasks that have an id; share done by the due date, days late | stated dates | 4 |
| `vault.tasks_overdue` | open tasks past their due date on a day | stated dates; moved due dates from the first load | 4 |
| `vault.daily_notes` | days with a daily note, days with own text under Thoughts (not empty or the placeholder), words, gaps | every daily note, archived too; copies of a day count once | 5 |
| `vault.reviews`, `vault.review_age` | weekly reviews, the days and daily notes each covers, days since and between them, whether "My review" is filled in | ranges where a review states them, else its date | 5 |

Task counts say nothing about the size of the work and are context for the rhythm and the due dates.

## How Anki areas grow

Asked for and accepted by the owner on 2026-12-04. Cards created by subject, topic and deck, and the share of Evergreen
notes ankified by subject, existed already.

| Metric | Measures | History from |
|---|---|---|
| `anki.cards_removed` | cards deleted, by the subject, topic and deck they last had | Episteme's first copy of the collection, 2026-12-03 |
| `anki.cards_moved` | cards whose deck, subject or topic changed, from where to where; neither added nor removed | 2026-12-03 |
| `anki.notes_edited` | notes whose field text changed; changes of tags alone apart | 2026-12-03 |
| `anki.collection_size` | cards in each area on a date, and its change by added, removed, moved in and out | 2026-12-03; earlier only by creation dates |
| `learning.knowledge_to_cards` | by subject and group in a window: Evergreen notes written, ankified, and cards created, with their shares and the difference between them | stated dates |
| `vault.ankification_waiting` | written Evergreen notes not ankified, by subject: how many and how long | ages from `created`; counts from 2026-12-03 |

Evergreen notes state no topics, so they compare with Anki by subject and group only. A particular note cannot be
linked to its cards. A card deleted and created again counts as one removed and one added.

## Vault and Anki health

The logic of the old [health rules](events.md#health-rules) is kept, as facts: what was found, since when, until when.
Severities, escalation and alerts are not carried over, and a rule with an age limit becomes the age itself (how long
an Evergreen has gone without ankifying, how long a project has been untouched or paused). History starts at the first
load.

| Old rules | In the new layers |
|---|---|
| R1–R19 (properties), S2, S3, S5 (duplicate, untyped, empty) | findings |
| K1–K3, D1, D2, D4–D6, T1 | measured ages, gaps and overdue tasks; K2 by observed changes of the text |
| D3, K4 | the gaps of `vault.daily_notes` and `anki.study_days` |
| T2 (duplicate task id) | a finding; silver already sees it |
| S4 (type and folder disagree) | waits for the folder mapping |
| Y1–Y4 (sync and check runs) | data status, not vault health |
| E1–E5 (questions of the log) | not rules; the history answers them |

For Anki the old rules have almost nothing. Added: notes without a `domain::` tag, empty fields, duplicate
fronts, repeatedly failed cards, and how long new and suspended cards have waited.

| Metric | Measures | History from |
|---|---|---|
| `vault.findings` | findings open on a day, the days they have been open, those that appeared and went | first load |
| `vault.ages` | ankified Evergreens changed since, open placeholders, meetings in inbox, active projects untouched, paused projects, notes since their last review: how many and for how long | stated days, else first load |
| `anki.findings` | Anki notes without a domain tag, with an empty field, with the same first field as another | domain tags from the first load, 2026-12-03; fields from the first copy with text, 2026-12-04 |
| `anki.card_health` | new and suspended cards and how long they have waited, lapses | first load, 2026-12-03 |

The findings and what waits are listed one by one in `gold.vault_findings`, `gold.anki_findings` and
`gold.vault_ages`. An Evergreen waiting to be ankified (K1) is `vault.ankification_waiting`, overdue tasks (T1)
`vault.tasks_overdue`, and gaps between weekly reviews (D2) `vault.reviews`.

### Compared with the old rules

On 2026-12-05, on one copy of the local vault, the old rules and the new findings named the same notes for R3 (28),
R4 (2), S2 (10) and S5 (1), neither found any for R2, R5, R10 to R15, R17, R18, D2, D4, K2 or T1, and both found 79
Evergreens waiting 60 days or more (K1) and 3 notes past their review cycle (D1). The differences:

| Rule | Old, new | Why |
|---|---|---|
| R1, R6, R7, R8, R16 | 9, 8; 2, 1; 172, 171; 16, 14; 4, 2 | archived templates and one template with unreadable properties are not checked as notes |
| R9 | 0, 24 | `area` counts as a lane, so archived notes naming an area without a lane note are found |
| R19 | 0, 5 | every note's domain is checked, not only Evergreens': archived MOCs |
| K3, D5, D6 | by file time | ages come from stated days, log entries and observed changes of the text, and from the first load where there are none |

Notes without any text are not copies of each other (S2). A rename keeps a finding open; the old rules closed it and
opened another.

`anki.deck_activity` is replaced by the deck splits.

## Steps

| Step | Delivers | Accepted when |
|---|---|---|
| 1. Subjects and focus (done) | subject dimension; Anki splits, ratings, study days, cards created; focus from Anki signals | totals equal those before, and months the owner remembers look right |
| 2. Knowledge flow (done) | notes created redefined, sources, gaps, ankification; vault signals in focus; [how Anki areas grow](#how-anki-areas-grow) | counts match hand checks in the vault |
| 3. Knowledge held (done) | cards held, backlog | today's figures reconcile with Anki, differences explained |
| 4. Projects and tasks (done) | projects, project updates, tasks; splits of notes written | monthly counts match the vault |
| 5. Daily notes and reviews (done) | daily notes, weekly reviews | empty and written days match sampled notes |
| 6. Vault and Anki health (done) | findings and ages, with history | the same findings as the old rules, differences explained |
| 7. Afterwards | documentation search and site for the EpistemeMCP, then [Anki freshness](anki-production-readiness.md#minimal-ankicollection-publisher-proposal) | |

Before step 2, 0.12.1 made Episteme read the tasks moved by the Task Archiver plugin (see [Tasks](tasks.md#parsing-and-writing)).
On a copy of the vault it read 310 tasks instead of about 30, and completed tasks by month matched the vault.

## What stays incomplete

- Decks without `domain::` tags are Unknown until they are tagged.
- Answers of cards deleted before Episteme saw them have no subject or deck.
- Evergreen notes have no topics.
- A particular note cannot be linked to the cards made from it.
- Work that leaves no trace in Anki or the vault does not show.
- Checkboxes without an id are not tasks.
- The 27 archived projects marked `closed` were changed to `done` on 2026-12-04; they state no closing date.
