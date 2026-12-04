# Daily Anki answers

The [gold layer](gold.md) holds version 2 of this metric. This page is about version 1, which is still what the command
line reads.

`anki.answers.daily` version 1 counts answers across the entire Anki collection. Its grain is one Anki day. The definition lives in PostgreSQL V19 and counts learning, review, relearning and filtered entries. Manual changes and unknown entry kinds do not count. A card's deletion or move does not change the attribution of its reviews. Sum the integer counts to roll up covered days and report any partial or missing days separately.

An Anki day starts at the configured rollover hour in **Europe/Warsaw**. The calculation compares each UTC review timestamp with that Warsaw date’s rollover boundary. At a repeated hour it uses the standard-time occurrence. At a skipped hour it moves the boundary forward by the DST gap. Each validated run stores its rollover. If the source changes the configured hour, the next publication recomputes dates with the new hour and retains the old result under its original run.

## Read the metric

```sh
episteme anki daily-answers 2026-11-01 2026-11-30
episteme --json anki daily-answers 2026-11-01 2026-11-30
```

```sql
SELECT * FROM anki_answers_status_v1;
SELECT day, answers, coverage, run_id
FROM anki_answers_daily_v1
WHERE day BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'
ORDER BY day;
-- Replace 42 with a validated run ID obtained from anki_answers_runs.
SELECT * FROM anki_answers_daily_at_v1(42) ORDER BY day;
```

The observation window starts on the day of the earliest review ever observed for the collection and ends on the day of the accepted snapshot publication. The two boundary days are partial. Interior days are covered by the accepted review log and may report zero. Coverage describes the log seen in the snapshot. It does not prove that the log contains every review ever made upstream. Dates outside that window are absent in SQL and have null answers and `missing` coverage in the CLI. An empty initial review log has no observed days.

Check status alongside values. `snapshot_published_at` and `snapshot_age` describe the mirror. `ingested_at` describes the last successful validation and becomes stale after two hours. An unchanged copy can be revalidated without making its publication newer. Upstream freshness is **unknown** with the current bucket contract. AnkiCollection publishes on change and its manifest cannot tie an upstream sync timestamp to a specific digest. The status exposes this as a separate field. A failed attempt reports its outcome alongside the last validated run.

## Ingestion and correction

The Atlas PostgreSQL sync streams and verifies the collection snapshot before parsing review rows. A changed digest stages the complete normalized review log and compares review IDs and row contents. New or late reviews open revisions, corrections close and replace them, and withdrawals close them. Retries with the same digest add a verification record without duplicating review revisions or counts. Older publications, conflicting digests at the same timestamp, a different source bucket or collection creation date, invalid review times, extraction discrepancies and large withdrawals block publication. Removing all previously observed active reviews always blocks publication. Otherwise a withdrawal blocks when it removes at least 25 entries and more than a fifth of the previous log.

The run, review revisions and changed daily totals commit in one transaction. Failure rolls back that transaction and records an attempt separately when PostgreSQL is reachable. Last validated values remain queryable. A session advisory lock is acquired by Atlas sync, snapshot and health jobs before fetching inputs. A competing job fails promptly and can be retried. The publication transaction also takes an asset lock to serialize direct publication calls.

Review revisions and daily value revisions have no expiry. They permit as-of queries without recovering the SQLite file. The legacy Anki mirror and views remain available for existing clients. Use the daily answers interface for corrected historical counts. DuckDB and SQL Server keep their existing schemas.

## Raw retention on Atlas

For 30-day raw retention, configure `ATLAS_ANKI_RAW_BUCKET` to a dedicated private bucket writable and listable by Episteme, and set `ATLAS_ANKI_RAW_MAX_BYTES` below the bucket quota. Raw files contain card text and must have the same access restrictions as the source collection. The sync job stores one copy per validated SHA-256, skips publications already older than the retention window, and purges managed objects 30 days after upload. When the budget is reached, the job reports a failure and keeps unexpired objects and published analytics. Without a configured archive, raw files live only in job scratch. Provision the private bucket and set the capacity after measuring collection size and change rate. Monitor both the archive and database sizes through Atlas.

## Migration and rollout plan

1. Verify the Atlas PostgreSQL backup and an independent restore before upgrading. In an isolated V18 restore, record event counts and checksums, and measure scratch, memory and runtime with a representative collection.
2. Pause scheduled writers for the rollout after approval. Run the existing Atlas Flyway workflow with the new image. V19 adds separate analytical tables, views and functions. It does not rewrite existing data or edit applied migrations.
3. Run a sync manually in staging, then repeat against the same publication and check that revisions and daily values are stable. Verify CLI output, recovery after a rejected publication, and raw retention if configured. Check the latest snapshot digest and derived values in a separate restore.
4. Resume scheduled writers after validation. If V19 applied successfully and the new job fails, pause further runs and use a V19-compatible fix. The V18 binary refuses a newer schema. Recover a pre-upgrade backup into a separate target if a return to V18 is required. Preserve the upgraded database and any successful analytical runs before switching targets.

See [production readiness](anki-production-readiness.md) for the rehearsal, resource measurements, publisher proposal and rollout gates.
