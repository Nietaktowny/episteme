# Gold layer

Gold holds the metrics, and is what consumers read. It is PostgreSQL only, in the schema `gold`, and consists of views
over [silver](silver.md), so a changed rule needs a migration and no reload. See the
[data architecture](data-architecture.md#gold-decided). Begun with migration V25.

| View | One row per | Holds |
|---|---|---|
| `gold.metric` | metric version | name, owner, grain, time basis, "as was" or "as is", filters, coverage rule and the view |
| `gold.source_freshness` | source | publication and observation time of the data, its age, the last attempt, ingestions waiting and open findings |
| `gold.anki_answers_daily` | covered Anki day | answers, coverage, calendar labels and the metric's name and version |

`freshness` is `recent` if the latest data in silver was observed within two hours, else `stale`; `missing` if there is
none. It describes when Episteme read the published copy, not whether Anki was synced to it.

## Daily Anki answers, version 2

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

Nothing but the owner and the jobs can read gold yet. The read-only user the
[data architecture](data-architecture.md#mcp-access-decided) asks for does not exist in Atlas.
