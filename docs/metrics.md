# Learning metrics

Accepted by the owner on 2026-12-04. This page says which metrics Episteme is to have, by which rules, and in which
order they are built. What exists today, with its exact definition, is in `gold.metric` and [Gold](gold.md).

## Rules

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
| `anki.cards_held` | cards at intervals of 21 days or more on a date | rebuilt from reviews, with limits for deleted cards | 3 |
| `anki.backlog` | cards due and overdue | Episteme's first load | 3 |
| `vault.notes_created` | notes by type, without empty placeholders | stated `created` dates | 2 |
| `vault.sources_consumed` | sources, by kind and topic | `consumed_on` | 2 |
| `vault.knowledge_gaps` | empty Evergreen placeholders open, added, filled | first load | 2 |
| `vault.ankification` | share of Evergreen notes ankified, those changed since, days from creation to the latest ankifying | shares over time from the first load | 2 |
| `vault.notes_written` | days on which a note changed | first load | 4 |
| `vault.projects` | active, started, done and abandoned, by lane | stated dates | 4 |
| `vault.tasks_completed` | completed tasks that have an id | stated dates | 4 |

`anki.deck_activity` is replaced by the deck splits.

## Steps

| Step | Delivers | Accepted when |
|---|---|---|
| 1. Subjects and focus | subject dimension; Anki splits, ratings, study days, cards created; focus from Anki signals | totals equal those before, and months the owner remembers look right |
| 2. Knowledge flow | notes created redefined, sources, gaps, ankification; vault signals in focus | counts match hand checks in the vault |
| 3. Knowledge held | cards held, backlog | today's figures reconcile with Anki, differences explained |
| 4. Execution | projects; splits of tasks and notes written | project counts match the vault |
| 5. Afterwards | documentation search and site for the EpistemeMCP, then [Anki freshness](anki-production-readiness.md#minimal-ankicollection-publisher-proposal) | |

## What stays incomplete

- Decks without `domain::` tags are Unknown until they are tagged.
- Answers of cards deleted before Episteme saw them have no subject or deck.
- Evergreen notes have no topics.
- A particular note cannot be linked to the cards made from it.
- Work that leaves no trace in Anki or the vault does not show.
