# State history

!!! note "Design, not implemented"
    Nothing on this page exists yet.

The review log says what was answered. It does not say how many cards were mature or overdue on a day, which
deck a card was in, or which notes existed. Episteme keeps only the current mirror of these, so every day that
is not recorded is lost.

## What is recorded

| Dataset | Key | Columns whose change opens a new version |
|---|---|---|
| Cards | card id | note, deck (the home deck), state, suspended, buried, due date, interval, stability, difficulty, reviews, lapses, leech |
| Decks | deck id | name |
| Notes | path | type, created, archived, size, body hash, selected frontmatter properties |

No card text and no note body. Values that follow from the clock, such as retrievability, are not stored.

Proposed frontmatter properties: `status`, `domain`, `lane`, `kind`, `topics`, `ankified_date`, `consumed_on`,
`closed_date`. The owner confirms the list before it is implemented.

## How

Storing every card every day would add about 18,500 rows a day and fill the database within months. Instead:

- An **observation** is one accepted input: dataset, input digest, publication time, observation time, row count.
- A **version** of a card, deck or note is valid from the observation that first showed it until the one that
  showed a change or its disappearance.

An unchanged input adds an observation and no versions. Changes are recorded as often as the hourly sync sees
them; daily values are read from them. Several changes between two observations appear as one.

Observations and versions are written in one transaction, from the same verified copy that is published. This is
PostgreSQL only, in a new migration that only adds objects.

## Reading a past day

The state of a day is the state at the last observation within that day (Anki days for cards and decks, Warsaw
days for notes). A day without an observation is **missing**, not equal to the day before. Nothing is
reconstructed for days before the first observation.

An observation of the Anki copy shows what the copy held. Until the publisher provides evidence of its last
synchronization, its upstream freshness stays unknown.

## Checks before publishing

- Older publications and conflicting digests are refused, as for [daily answers](anki-daily-answers.md).
- An input that would end at least 25 versions of existing items **and** more than a fifth of them is refused, so
  a half-published vault is not recorded as a mass deletion.
- A refused input leaves the history as it was and is recorded as a failed attempt.

## Size

On 2026-12-03 the database was 117 MB of 512 MiB, and the current card mirror took about 245 bytes per card with
its indexes. The first observation of 18,514 cards should therefore add a few MB. At an assumed 100 to 500
changed cards a day, versions would add roughly 10 to 55 MB a year; rescheduling or retagging the whole
collection adds a few MB each time. These are estimates: measure the growth over the first two weeks.

## Done when

- Importing the same input twice adds no versions.
- A change, a disappearance and a return each read correctly for the days around them.
- A day without an observation reads as missing.
- A refused input changes nothing.
- Job time, memory and database growth fit the Atlas limits.
- A restore of the database has been tried. From the first observation on, this history cannot be rebuilt.

## To decide

- The frontmatter properties above.
- How long versions are kept (proposed: without limit, watching the database size).
- Whether tasks belong in the first version (proposed: no; their changes are already [events](events.md)).
