# Daily Anki answers production readiness

0.4.0 was rolled out on 2026-12-03 without the staging gates below, by the owner's decision that current data is
disposable; see [Atlas](atlas.md#verified-on-atlas-2026-12-01). The rest of this page describes the state before it. The isolated rehearsal used PostgreSQL 18 and backups made from synthetic data at the scale recorded by AnkiCollection. No production backup, live bucket inventory or Atlas job measurements were available in this workspace. The rehearsal is evidence for migration shape, logical recovery and expected order of magnitude.

## V19 migration and recovery

V19 adds three tables, three views, two SQL functions and an active-review index. V1–V18 and their checksums stay intact. V19 has no updates, deletes, table rewrites or backfill against the existing schema. The Atlas chart runs Flyway before new job manifests. An old binary rejects a newer schema, so pause both schedules and wait for manual jobs during the rollout.

The rehearsal seeded V18 with 1,061 notes, 15,000 Anki notes, 18,500 cards and 232,000 reviews, exported it with `pg_dump -Fc`, and restored into a separate database. V19 SQL ran transactionally with the configured `episteme` search path. The app opened in Flyway mode against a simulated Flyway history entry. The vault note, card and review counts and ordered event checksum matched before and after the migration. After initial ingestion, unchanged replay, correction and rejection, a second dump was restored into a fresh database. The restored daily rows, normalized review revisions and source digest matched their pre-backup checksums.

A second rehearsal used Flyway 13.12.1, the release pinned by Atlas, on Java 21. It created a real V18 history, seeded the same population, restored a V18 dump into a new database, applied exactly V19, and applied zero migrations on repeat. Legacy counts and the ordered event checksum matched before and after the migration, and the job subsequently ingested through the actual Flyway history. A read-only role on the first rehearsal's recovered database could query both the legacy and analytical views from a session with the default public search path and had no insert permission on review revisions. The Atlas container and CloudNativePG backup and WAL restore path remain rollout gates.

## Regression evidence

The PostgreSQL and DuckDB regression run collected 2,268 tests and doctests, with 2,264 passed, two skipped and two failures. One failure exposed an import-layer violation in the analytical module. The module now lives at the composition level. The other failure came from the workspace forcing color off. Both passed on targeted reruns with the corrected code and a color-capable test terminal. The final focused run passed 190 checks with one skip, and the added stale/conflicting-publication test passed separately. The strict documentation build passed. The broad invocation excluded 283 SQL Server cases because the local container storage could not support its image and writable test copy. Run those with the SQL Server service in CI before rollout.

## Resource measurements

The local job used synthetic SQLite and vault objects through the Atlas runner with a local PostgreSQL server. The reader streamed a 9.35 MB SQLite fixture. These measurements include both the analytical and legacy ingestion paths where applicable. RSS is peak process RSS, and scratch is file allocation measured before job cleanup. PostgreSQL temporary files, container page cache, remote transfer and the Atlas CPU quota are outside those numbers.

| Job | Time | Process RSS | Job scratch |
|---|---:|---:|---:|
| Initial history | 6.94 s | 155.5 MiB | 13.1 MiB |
| Same digest | 1.11 s | 155.0 MiB | 13.1 MiB |
| Same-count correction and late replacement | 6.04 s | 155.1 MiB | 13.1 MiB |
| Rejected empty review log | 0.53 s | 98.2 MiB | 13.1 MiB |

V19 relations and indexes occupied about 64.0 MiB after the first 232,000 review revisions and 1,425 daily value rows. The database grew from 49.1 MiB after V19 DDL to 113.4 MiB after initial ingestion. A same-digest verification created no review or daily value revisions and showed no allocated database growth. The correction added two review revisions and one daily value revision. Each correction and rejected attempt allocated another 8 KiB at whole-database level in this short run. Indefinite retention requires tracking per-table and index growth and base backup/WAL usage. The 512 MiB Atlas database limit is the ceiling, with its documented 80% warning. Project growth using observed changes and verification run counts.

At most one private raw object is retained per distinct accepted digest still within retention. Minimum capacity for uninterrupted optional archival is the sum of the actual byte sizes of those distinct inputs over the busiest rolling 30 days, plus headroom for upload and quota variance. At the synthetic file size, one distinct digest per day costs about 267 MiB per 30 days, and one per hour costs about 6.27 GiB. Even the daily scenario exceeds the 256 MiB vault snapshot bucket. The publisher's 15-minute sync cadence and Episteme's hourly acquisition do not establish how often content changes. Leave raw archival disabled for initial rollout. Capture digest, publication time and manifest size on each hourly fetch for a 30-day observation, or inventory a representative period from existing publisher logs. Use the actual maximum rolling sum and the retention benefit to decide whether to reserve a separate bucket. No new bucket is needed for review and metric recovery.

## Coverage, correction and compatibility review

- A covered zero means the accepted log contains no qualifying entries on an interior day. It does not certify complete AnkiWeb or device history. Before the earliest observed review and beyond the accepted publication day, the CLI reports missing and the SQL view emits no row. Both boundary days are partial. An empty initial log has no window.
- Europe/Warsaw rollover uses a single boundary per local date. V19 now resolves a repeated boundary at the standard-time occurrence and moves a nonexistent boundary forward by the DST gap. This fixes a nonmonotone case for rollover 02:00 before the migration is deployed. Rollover changes rebucket current materializations and preserve prior runs under their original setting.
- Full normalized comparison on changed digests catches late rows, equal-count edits and replacements below the old cursor. The same-digest fast path records verification without rewriting results. Publisher ordering is fail-closed on older artifacts and same-timestamp conflicts. A rejected or interrupted transaction leaves the last validated run readable. A later valid snapshot can recover automatically. Inspect and resolve large withdrawals at the source before retrying. Repeated inputs are not a way to override the guard.
- Existing PostgreSQL views and columns are preserved. DuckDB and SQL Server keep V18. Old PostgreSQL clients that initialize Episteme must upgrade with the jobs because the history guard rejects V19. Raw SQL consumers can keep their existing queries. Legacy Anki views retain their prior current-mirror behavior and may differ after an equal-count correction. Use the new interface for historical answer counts.
- This slice adds no workflow library. Atlas CronJobs invoke the Python job runner. Its order is explicit in code, and PostgreSQL serializes overlapping Atlas writers and commits analytical results transactionally. APScheduler is only available to local Episteme processes.

## Minimal AnkiCollection publisher proposal

Add an optional field to the existing v1 manifest. Old readers continue to verify the existing `sha256`, `size` and `publishedAt` fields as before.

```json
{
  "upstreamVerification": {
    "sha256": "<the same digest as the containing manifest>",
    "syncedAt": "2026-12-03T08:07:00Z"
  }
}
```

Record a witness for successful collection synchronization while holding the replica lock. Tie it to the resulting clean collection state. Invalidate the pending witness when a local mutation, unsent change, open journal or forced-operation conflict intervenes. When publishing bytes after a successful sync, associate the witness only with the snapshot taken from that same state. Write the bytes first and the manifest last. For a successful no-change sync, refresh only the manifest timestamp if the last published bytes are proven to represent that clean state. Keep `publishedAt`, `collectionModified`, size and digest fixed. If a restart loses the state-to-digest association, establish it again via a verified clean snapshot before making a freshness claim. Keep the previous proven witness on failure and let it age. Media freshness and readiness do not advance collection evidence.

Make this update during the existing publisher cycle after successful collection sync. Keep periodic, manual and retry cadence unchanged and let consumers read the bucket only. Test changed, unchanged, dirty, failed, conflicting, restarted and object-publish race cases. Episteme should treat a missing, mismatched, malformed or future witness as unknown, and separately report the age of a valid witness. This is a contract proposal, with no producer or consumer freshness change in this readiness work.

## Rollout and recovery gates

| Gate | Action and acceptance |
|---|---|
| Regression and compatibility | Pass milestone, CLI, view parity, scheduler and migration tests. Run SQL Server CI where its SQL Server service is available. Verify the upgraded CLI/TUI and representative existing readers against staging. Compare legacy views before and after V19 with equivalent inputs. Confirm names, columns and grants. |
| Production backup rehearsal | With an authorized, isolated Atlas restore target, choose a pre-rollout recovery point and use the Atlas restore drill. Record backup identity and recovery duration. Verify counts and checksums for notes, tasks, events, review IDs and schema history against the selected backup reference. Then use the pinned Atlas Flyway image to validate V18 and apply exactly V19 while preserving legacy checksums. Confirm a second Flyway run has zero pending changes. |
| Resource headroom | Run the stage image on a representative collection and vault under the declared Atlas limits with no raw archive. Record initial, repeated, changed and rejected inputs. Accept all successful jobs within 12 minutes, cgroup memory below 410 MiB and scratch below 80% of its configured quota. Require database consumption and the projected 90-day footprint below the 80% warning, including existing history and reasonable index headroom. Resolve any failures before enablement. |
| Acceptance before scheduling | Pause both schedules and wait for active jobs. Confirm the pre-upgrade backup and restore evidence. Review the image digest and migration result. Run manually on staging, confirm a second identical digest leaves fact and metric versions unchanged, test lock contention, and verify that a known rejected input keeps the prior result and reports failure. Keep the raw archive unset. Treat missing upstream freshness as expected until the producer contract ships and is validated. |
| Resume after production approval | Apply the reviewed declaration with schedules paused, check V19 and grants, then run one approved manual sync. Verify reviewed fixture outcomes, metrics, current-source views and check-in. Resume schedules only after success and inspect at least two hourly runs and the next weekly snapshot, with storage alerts active. |
| Recovery | On migration failure leave schedules paused, preserve Flyway logs and verify the original schemas and history before retrying. If V19 applied but the new runner fails, keep V19 and prefer a compatible fix. For a V18 fallback, back up the upgraded database, restore the pre-V19 point into a separate target and compare checksums before switching. Never edit applied migration history or reset the analytical schema. After recovery validate the job, retry an identical input, and verify historical queries against the expected revision. |

References: [Daily Anki answers](anki-daily-answers.md), [Atlas deployment](atlas.md), [Atlas restore tooling](https://github.com/Nietaktowny/atlas/blob/a2ab82c/scripts/restore-database.py), [AnkiCollection size and integration evidence](https://github.com/Nietaktowny/AnkiCollection/blob/5fdfd55/docs/atlas.md).

See [Stage the daily Anki answers release candidate](anki-atlas-staging.md) for the operator procedure.
