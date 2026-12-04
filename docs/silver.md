# Silver layer

The second layer of the [data architecture](data-architecture.md): validated data modelled for analysis, built from
[bronze](bronze.md) only. PostgreSQL, schema `silver`, migration V21. The hourly Atlas `sync` loads it after bronze;
if that fails, silver stays as it was and the job fails.

So far it holds the foundation: the contracts, the static dimensions, the fact of the ingestions and the table of
rejected values. Cards, reviews, notes and tasks come next.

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
