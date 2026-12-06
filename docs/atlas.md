# Episteme on Atlas

On [Atlas](https://github.com/Nietaktowny/atlas-template-container/blob/main/docs/atlas.md) Episteme is not a
running server. It is a scheduled job that keeps history in a PostgreSQL database, read through gold.
`deploy/atlas-app.yaml` is the non-secret draft. Version 0.2.0 was deployed on 2026-12-01.
Version 0.3.0, deployed the same day, hands the schema to Atlas's Flyway; see [Migrations](#migrations).
Version 0.4.0, deployed on 2026-12-03, adds daily Anki answers (removed after 0.18.0).
Version 0.5.0, deployed the same day, adds the [bronze layer](bronze.md).
Version 0.6.0, deployed on 2026-12-04, adds Anki card text to bronze.
Version 0.7.0, deployed the same day, begins the [silver layer](silver.md). Version 0.8.1, also that day, replaced the
failed 0.8.0 and kept silver for Anki switched off.
Version 0.8.2, also that day, switched it on with a 512 MiB database.
Version 0.9.0, also that day, adds silver for the vault.
Version 0.10.0, also that day, adds the silver rebuild and the first of the [gold layer](gold.md).
Version 0.11.0, also that day, adds more metrics and the [EpistemeMCP](mcp.md).
Version 0.12.0, also that day, splits the Anki metrics by subject, topic and deck and adds focus.
Version 0.12.1, also that day, reads the tasks moved by the Task Archiver plugin (see [Rollout of 0.12.1](#rollout-of-0121)).

Version 0.13.0, also that day, adds the knowledge flow of the vault, how Anki areas grow and Power BI's read access to
gold (see [Rollout of 0.13.0](#rollout-of-0130)).

Version 0.14.0, also that day, adds the knowledge held: young and mature cards, and the backlog (see
[Rollout of 0.14.0](#rollout-of-0140)).

Version 0.15.0, also that day, adds projects and tasks (see [Rollout of 0.15.0](#rollout-of-0150)).

Version 0.16.0, on 2026-12-05, adds daily notes and weekly reviews (see [Rollout of 0.16.0](#rollout-of-0160)).
Version 0.17.0, the same day, adds vault and Anki health (see [Rollout of 0.17.0](#rollout-of-0170)).
Version 0.18.0, the same day, lets the EpistemeMCP list findings and what waits (see [Rollout of 0.18.0](#rollout-of-0180)).
Version 0.19.0, the same day, removes the older tool and its tables (see [Rollout of 0.19.0](#rollout-of-0190)).
Version 0.20.0 adds `gold.calendar` (see [Rollout of 0.20.0](#rollout-of-0200)).

## What the jobs do

| Job | When | What |
|---|---|---|
| `sync` | hourly, at :07 | Downloads the notes and the Anki collection, takes them into [bronze](bronze.md), builds [silver](silver.md) |

It runs as `python -m episteme.cli.atlas sync`. A job exits with an error if anything in it failed, so a failed job
shows in Atlas. With `ATLAS_ANKI_RAW_BUCKET` and `ATLAS_ANKI_RAW_MAX_BYTES` set, it also keeps an accepted copy of the
collection in a private bucket of its own, within that size; it is not set in the declaration.

Run by hand when needed, as a one-off job from the `sync` job with its command replaced:
`rebuild-silver` ([rebuilding silver](silver.md#rebuilding)), `ingestions [limit]` and `release <id>`
([loading](bronze.md#loading)).

The weekly `snapshot` job was retired on 2026-12-03: the [bronze layer](bronze.md) records the notes hourly, bodies
included. Its files stay in the `snapshots` bucket.

## Where the data comes from

| Source | Published by | Read as |
|---|---|---|
| `vault` bucket of `obsidian-vault` | ObsidianVault 1.2.0 or newer | The notes (`.md` only) |
| `collection` bucket of `anki-collection` | AnkiCollection | `collection.anki2` |

Atlas grants Episteme **read** access to both. **Episteme on Atlas never writes to the vault or to Anki.**

Every downloaded file is checked against the publisher's SHA-256. A job refuses a vault copy that:

- was last published more than 6 hours ago (ObsidianVault is not in step with Obsidian);
- holds fewer than 100 notes (`ATLAS_MINIMUM_NOTES`): syncing it would record the others as deleted;
- has no file times (an older ObsidianVault).

**File times.** A note's modification time is the one ObsidianVault publishes. A note's semantic creation date is
`created` in its frontmatter.

## Migrations

Atlas runs Flyway with the scripts in the image (`spec.migrate`, see `deploy/atlas-app.yaml`) before it moves the
jobs to a new version. If a migration fails, the jobs stay on the old version and Atlas raises an alert. This
needs an Atlas whose chart orders scheduled jobs after the migration and has `migrate.flyway.schema`.

`DATA__MIGRATIONS=flyway` is set for the jobs, so they never migrate: they check that Flyway has applied every
script they know, and nothing newer, and fail otherwise. Elsewhere the default, `auto`, does the same wherever
Flyway's history table is, and applies migrations itself where it is not.

Flyway keeps its history in `flyway_schema_history` and checks that applied scripts were not edited. A script
must not contain `${...}`, which Flyway would try to fill in.

**Moving a database that Episteme 0.2.0 migrated.** Flyway refuses a schema that has tables but no Flyway
history, and Atlas has no setting to adopt the old one. Suspend both jobs, empty the `episteme` schema (this
deletes everything Episteme recorded, including the history of events), turn the migrations on together with the
new image, run `sync` once and resume the jobs. Current notes, tasks and Anki data come back from the sources.
An old job that runs while the schema is empty would migrate it itself again, which is why they are suspended.

## Settings

Atlas provides `DATABASE_URL`, `S3_ENDPOINT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`OBSIDIAN_VAULT_S3_BUCKET_VAULT` and `ANKI_COLLECTION_S3_BUCKET_COLLECTION`. The runner takes `DATA__URL` from
`DATABASE_URL`. `ATLAS_SILVER_ANKI=on` builds silver for Anki; `ATLAS_MINIMUM_NOTES` (100) guards against a partial
vault. `HEARTBEAT_URL` (sealed, optional) is an Atlas check-in: only `sync` reports to it, success or failure.

Job logs name notes when something about them goes wrong. Atlas shows logs only to its owner.

The jobs are the **only** writers of this database. To read it from elsewhere, add an external user in the Atlas console
and connect with `sslmode=verify-full&sslrootcert=<your system's CA bundle>`; grant such a reader gold
([access](gold.md#access)).

## The older tool

0.19.0 removed it and, with migration V35, its tables, views and functions. 0.18.0 refuses a database with V35, so going
back needs a restore. Version 1 of the daily Anki answers went with its recorded runs; bronze, silver, gold and their
readers were not touched.

## First deployment

1. Deploy ObsidianVault 1.2.0, and check that its manifest has `mtimeMs`. Migrations (above) are part of the app's
   declaration from the start.
2. Publish the image. Create the app with the digest, the `snapshots` bucket, a database `main`, a paused
   check-in and no schedule running yet.
3. Grant read access to the two source buckets.
4. Run `sync` once by hand. The first sync records everything as discovered, and raises no alerts for what
   was already wrong. Run it again: it should report no changes unless you edited something in between.
5. Compare note, task and card counts with your laptop. Then let the schedules run and unpause the check-in.

The current Azure SQL database is not migrated: Episteme starts again from the sources.

## Verified on Atlas, 2026-12-01

The first `sync` job succeeded and the next one reported no changes; a `snapshot` job stored its file in the
app's bucket. A laptop connected as the external write user with `sslmode=verify-full`, could not create in
the schema, and read counts that matched the sources. The check-in reported up. The database reported
continuous archiving and a successful backup.

The `sync` schedule then started a run itself, at 16:07 Warsaw time. It succeeded with no changes, and the
check-in recorded the success. It did not exercise a scheduled run that writes changes.

**Flyway (0.3.0).** With the old schema still there, Flyway refused it, and after Argo CD's five retries both
jobs were still on 0.2.0 and the database was unchanged. With the schema emptied, Flyway applied all 18
migrations, the jobs moved to 0.3.0, a `sync` run by hand rebuilt the data (the next one reported no changes),
note, task and card counts matched the first deployment, and the external laptop user opened the database.
The next `sync` started by its schedule, at 17:07 Warsaw time,
succeeded on 0.3.0 with no changes. A migration that fails part way through a new script was not tried on Atlas.

**Daily Anki answers (0.4.0).** Deployed on 2026-12-03 (atlas-apps `18e0003`, image digest `sha256:de43bc94...`).
The owner declared current Episteme data disposable, so the staging procedure, the
production restore rehearsal and the resource measurements on Atlas were skipped, and the schedules were not
paused. Flyway applied V19. Two `sync` runs started by hand (18:08 Warsaw time) validated runs 1 and 2: 232,014
review revisions and 1,363 daily value rows, unchanged by the second run, as was the metric checksum. The metric
covered 1,977 days from 2021-07-06, and its 224,534 answers matched a count from the `anki_reviews` mirror on
every day. The laptop user may read the new view. The database was 117 MB. A scheduled run on 0.4.0, a changed or
rejected publication on Atlas, and memory use were not checked.

**Bronze (0.5.0).** Deployed on 2026-12-03 (atlas-apps `f6074a6`, image digest `sha256:3bc14483...`). The database
limit was raised from 512 MiB to 2 GiB; this changes Atlas's alerts and disk budget only, the volume stays as it
was. Flyway applied V20. A `sync` run by hand at 22:10 Warsaw time loaded 966 vault and 265,422 Anki records; the
next one added none. Bronze took 121 MB (834 distinct note bodies, 2 MB) and the database grew to 238 MB. The job's
memory peaked at 214 MiB of 512 MiB. A job rebuilt all 935 notes from bronze, and each matched the checksum in
ObsidianVault's manifest. The frontmatter of 26 templates (13 in `99_Templates`, 13 archived) does not parse
as YAML and is kept as text in `head`. The laptop user can read
bronze. At that time a scheduled run on 0.5.0, a changed or quarantined input on Atlas, the size of the next backups and a
restore were not checked.

**Snapshot retired and database restart.** The `snapshot` job was removed from the app on 2026-12-03 (atlas-apps
`d4abd71`); Argo CD deleted its CronJob. The same evening, a manual analysis query over bronze ran PostgreSQL out of
its 256 MiB memory limit: the database container was OOM-killed at 22:59:48 Warsaw time and recovered by itself. The
scheduled 23:07 `sync` on 0.5.0 then succeeded, adding 50 Anki records and no vault records. After it, WAL archiving
had one successful and no failed attempts since the restart. Keep ad-hoc queries over bronze small, and design
silver builds to fit this limit.

**Card text in bronze (0.6.0).** Deployed on 2026-12-04 (atlas-apps `a5f19e6`, image digest `sha256:52ae6c27...`); no
migration was needed. A `sync` run by hand at 08:19 Warsaw time added 14,751 changed note records, 69 changed note
type records and 14,750 texts; the next one added none. Bronze texts grew from 2 MB to 10 MB, records from 119 MB to
125 MB and the database from 238 MB to 253 MB. The job's memory peaked at 214 MiB of 512 MiB, as before. A job
compared the fields of all 14,751 notes in the collection with bronze: all identical. The database container was not
restarted. Its cgroup had reached the 256 MiB limit and reclaimed page cache, with no OOM kill since the restart of
the day before. A scheduled run on 0.6.0, a later card edit and the next backup were not checked.

**Silver foundation (0.7.0).** The scheduled 09:07 `sync` on 0.6.0 had succeeded before. 0.7.0 was deployed on
2026-12-04 (atlas-apps `5606cb1`, image digest `sha256:b8f20e7e...`) and Flyway applied V21. A `sync` run by hand at 09:14
Warsaw time added 32 ingestions to silver; the next added the two of that run. All 34 live facts matched bronze in
status, time and counts, with none rejected. The database was 257 MB, of which silver 4 MB, and was not restarted.
The laptop user can read silver. A scheduled run on 0.7.0 was not checked.

**Failed silver build (0.8.0) and 0.8.1.** All times Warsaw, 2026-12-04.

| Time | Event |
|---|---|
| 09:54 | 0.8.0 deployed (atlas-apps `5040958`); Flyway applied V22. A `sync` was started by hand. |
| 09:55 | Building silver for Anki, the database was OOM-killed at its 256 MiB limit. |
| 10:07 | The scheduled `sync` loaded bronze, then stayed in one review-load statement until its 15-minute limit. |
| 10:23 | The database was OOM-killed again, just after that job ended. |
| 10:47 | The sync was paused through Git (atlas-apps `bea04f1`). |
| 11:03 | 0.8.1 deployed with silver for Anki off, and the sync resumed (atlas-apps `54c1658`, image digest `sha256:c9d76f7b...`). |
| 11:07 | The scheduled `sync` succeeded: bronze loaded, 2 ingestion facts added. The app was Synced and Healthy. |

Silver for Anki rolled back completely and holds no Anki rows. The database grew from 257 MB to 313 MB, presumably
dead rows of the rolled-back loads. WAL archiving showed no failure after the last restart (checked at 10:39).
Rolling back to 0.7.0 was not possible: it refuses a database with migration V22. The load test before the release
gave the whole 256 MiB to a local PostgreSQL and passed; on Atlas other processes share that limit.

**Silver for Anki on Atlas (0.8.2).** All times Warsaw, 2026-12-04.

| Time | Event |
|---|---|
| 11:40 | The database got 512 MiB through `spec.postgres.memory`, new in Atlas (console 0.29.0, atlas `7e53df7`; atlas-apps `c335910`). It restarted and was ready again after about half a minute. |
| 11:45 | 0.8.2, which turns JIT off for the silver load, was deployed with `ATLAS_SILVER_ANKI=on` and the sync paused (atlas-apps `2c1091c`, image digest `sha256:2dd4bf77...`). |
| 11:46 | A `sync` run by hand applied 21 Anki ingestions to silver in 33 s; the whole job took 42 s, its memory peaking at 213 MiB. |
| 11:48 | The sync was resumed (atlas-apps `92b73ab`). |
| 12:07 | The scheduled `sync` succeeded and applied 1 Anki ingestion. |

The database was not killed or restarted by either run. Its cgroup memory, which includes file cache, reached the
512 MiB limit during the first build; anonymous memory stayed under 80 MiB in samples taken about every 18 s. After the
build the database was 434 MB. All 232,089 reviews of the mirror table were in `fact_review` with the same time and Anki
day, and the 18,514 cards and 14,751 notes matched in number. 5,362 deleted cards were inferred and nothing was
rejected. WAL archiving showed 26 segments archived and none failed since the restart (12:07). Because memory and JIT
changed together, this does not show whether either alone would have been enough.

**Silver for the vault on Atlas (0.9.0).** All times Warsaw, 2026-12-04.

| Time | Event |
|---|---|
| 12:45 | 0.9.0 released (image digest `sha256:e3031be3...`). |
| 12:46 | Deployed (atlas-apps `8ac0813`); Flyway applied V23. |
| 12:53 | A `sync` run by hand applied 23 vault ingestions and 1 of Anki to silver; the silver step took under 2 s and the job's memory peaked at 215 MiB. |
| 13:07 | The scheduled `sync` succeeded and applied 1 vault ingestion and 1 of Anki. |

The database was not killed or restarted, and was 437 MB afterwards. All 936 current notes matched the mirror table
`notes` by path, size and text hash, and all 31 tasks matched `tasks` by id, status symbol, note, and due and done
dates where the mirror states them. After the scheduled run the findings still numbered 192, and WAL archiving showed 30
segments archived and none failed.

**Silver rebuild and the first gold views on Atlas (0.10.0).** All times Warsaw, 2026-12-04.

| Time | Event |
|---|---|
| 14:31 | 0.10.0 released (image digest `sha256:3fa4a952...`) and deployed (atlas-apps `a30646d`); Flyway applied V24 and V25. |
| 14:36 | `gold.anki_answers_daily` and version 1 agreed on all 1,977 days, 224,609 answers, in count and coverage. |
| 14:37 | A one-off `rebuild-silver` job applied 25 ingestions of the vault and 25 of Anki in 35.6 s. |
| 15:07 | The scheduled sync added one ingestion of each source after the rebuild, with no changed records, in 2.8 s. Gold still agreed with version 1, the counts, labels and findings were unchanged, WAL archiving showed 50 segments and no failure, and the database had no out-of-memory kill. |

The rebuild did not kill or restart the database. In samples taken about every 18 s its cgroup memory, which includes
file cache, reached 508 of 512 MiB, and its anonymous memory 64 MiB. Before and after it, the row counts of silver, the total answer time, the card labels, the notes' paths, labels,
lanes and statuses, the 192 findings and the comparison of gold with version 1 were the same. The database went from
437 MB to 386 MB: emptying the tables freed the space that earlier loads had left behind.

**Restore drill (2026-12-04).** Atlas's `restore-database.py episteme` restored the database from the off-site backup
of that day and the archived changes into a temporary instance, healthy about 3 minutes after it was created. All 51
tables had the same row counts and checksums as the live database. The whole run took from 15:21 to 15:32 Warsaw time
and did not kill or restart the live database.

**More metrics and the EpistemeMCP (0.11.0).** All times Warsaw, 2026-12-04.

| Time | Event |
|---|---|
| 16:09 | 0.11.0 built from one commit as two images (`episteme` `sha256:fb0aac04...`, `episteme-mcp` `sha256:9b7d637e...`). Before publishing, the Flyway version Atlas runs applied V26 and V27 to a local V25 database. |
| 16:10 | The `episteme` app granted `episteme-mcp` restricted access and the public app was added (atlas-apps `ff3264c`). Atlas created the user `app_episteme_mcp_main`; the app was not ready, being refused gold. |
| 16:15 | 0.11.0 deployed (atlas-apps `f5a8de0`); Flyway applied V26 and V27, and the MCP became ready. |
| 16:17 | Unsigned requests to the public address, and one with a made-up token, were answered 401 with the OAuth metadata address. |
| 16:17 | On the database, the reader held no memberships, could read all 15 relations of gold, had no usage of silver, bronze or the older schema, and could write nowhere. |
| 16:18 | A manual `sync` on 0.11.0 added one ingestion of each source in 3.0 s; gold and version 1 still agreed, 224,609 answers. |

The live MCP, asked through a loopback port forward, answered each of the 8 metrics over its whole range in 0.9 to
1.7 s. The database's cgroup memory stayed at 491 to 492 MiB with 35 MiB anonymous and no out-of-memory kill; the MCP
used 58 MiB of its 192. Over its whole range, recall of due reviews was 89 % and of mature ones 90 %. The metrics held
544 notes and 23 completed tasks with a stated date; 364 notes without one had been there from the first observation.

**Subjects, splits and focus (0.12.0).** All times Warsaw, 2026-12-04.

| Time | Observed |
|---|---|
| 18:42 | 0.12.0 built from one commit as two images (`episteme` `sha256:779b35cf...`, `episteme-mcp` `sha256:6e6f78ff...`). The Flyway version Atlas runs applied V28 to a local V27 database. |
| 18:43 | Promoted (atlas-apps `bf0cbf7`). |
| 18:45 | Flyway applied V28 on Atlas; the MCP became ready on the new image. |
| 18:53 | A `sync` run from the console succeeded. The Subjects note gave 27 subjects in 7 groups, without a finding. Answers equalled version 2 on all 1,977 days, 224,609 in total. |
| 18:56 | Through the MCP over a loopback port-forward, each metric in total took 0.9 to 2.7 s and focus 2.7 s. The database stayed near 460 to 480 MiB of 512, with no process killed. |

## Not yet verified

An OAuth client connected to the EpistemeMCP.

## Rollout of 0.12.1

All times Warsaw, 2026-12-04. Built from commit `dd0a045` as `episteme` `sha256:bdfd1ccc...` and `episteme-mcp`
`sha256:a993a5a4...`; promoted by atlas-apps commit `eac4a9f`. There is no new migration.

A sync the owner started at 19:49 ran 0.12.1 and succeeded: 937 notes, 313 tasks (31 before), no findings of an
out-of-memory kill on PostgreSQL. Completed tasks by month, all dated by the vault: February 16, March 39, April 50,
May 40, June 15, July 21, August 22, September 54, October 23, November 25. They equal the count on a local copy of
the vault, plus one each in March, July and August for the three task lines that were given a missing id that day.
Both Argo CD applications were Synced and Healthy, and an unsigned request to the MCP endpoint got 401.

## Rollout of 0.13.0

All times Warsaw, 2026-12-04. Built from commit `5193e67` as `episteme` `sha256:e9a81743...` and `episteme-mcp`
`sha256:daa03ccc...`; promoted by atlas-apps commit `03c576c`. Before the release, 2475 tests passed and one
was skipped, and the upgrade from V28 was rehearsed with the built images.

At 21:44 the migration job applied V29 and V30. A sync started by hand right after (`episteme-sync-manual-0130`)
succeeded: 937 notes, 313 tasks, 67 changes. Both Argo CD applications were Synced and Healthy, an unsigned request to
the MCP endpoint got 401, and PostgreSQL recorded no out-of-memory kill.

Checked read-only on the live database:

- `powerbi` and `app_episteme_mcp_main` each read all 31 relations of gold and none of silver, bronze or `episteme`.
- 19 metrics. Cards held, 18,514, equalled a count of silver. No card had been removed or moved and no note edited
  since the first copy of the collection.
- 127 written Evergreen notes, 42 ankified, 85 waiting; 73 open knowledge gaps.
- As `powerbi`: reading all of the collection size took 0.7 s and `knowledge_to_cards` 1.9 s.

## Rollout of 0.14.0

All times Warsaw, 2026-12-04. Built from commit `efa5f25` as `episteme` `sha256:3dacfccf...` and `episteme-mcp`
`sha256:8102b643...`; promoted by atlas-apps commit `0c83625`. Before the release, 2476 tests passed and one
was skipped, and the upgrade from V30 was rehearsed with the built images.

At 22:24 the migration job applied V31, and a sync started by hand (`episteme-sync-manual-0140`) succeeded at 22:25.
Both Argo CD applications were Synced and Healthy, an unsigned request to the MCP endpoint got 401, and PostgreSQL
recorded no out-of-memory kill.

Today's figures, read as `powerbi`, beside searches in the Anki collection just synced with AnkiWeb:

| Figure | Episteme | Anki |
|---|---|---|
| Mature cards | 8,916 | 8,916 (`is:review prop:ivl>=21`) |
| Young cards | 274 | 284 (`is:review prop:ivl>=1 prop:ivl<21`), of which 10 are relearning, which Episteme does not count |
| Due cards | 400 | 400 (`is:due`) |
| Overdue cards | 359 | 359 (`is:due prop:due<0`) |

The 359 cards were overdue by 14,149 days together. Reading today's cards held took 1.0 s, the backlog 0.2 s.

## Rollout of 0.15.0

All times Warsaw, 2026-12-04. Built from commit `3b60c5c` as `episteme` `sha256:b03172a4...` and `episteme-mcp`
`sha256:17766b45...`; promoted by atlas-apps commit `6e0d1e3`. Before the release, 2477 tests passed and one
was skipped, the upgrade was rehearsed with the built images, and data loaded by 0.14.0 was upgraded and rebuilt on
copies.

At 23:54 the migration job applied V32. A one-off job, `episteme-rebuild-silver-0150`, made from the `sync` job with
its command replaced, applied 39 ingestions of the vault and 39 of Anki in 39.4 s. A sync started by hand at 23:56
succeeded with no changes. Both Argo CD applications were Synced and Healthy, an unsigned request to the MCP endpoint
got 401, and PostgreSQL recorded no out-of-memory kill.

Checked read-only as `powerbi`:

- 27 metrics. 59 projects: 14 active, 2 paused, 41 done and 2 abandoned, as many as the notes of the vault that
  declare `type: project` without the three templates.
- 59 projects started, 14 done and 1 abandoned have a day; 28 closed ones state none, and the 27 changed from `closed`
  to done that day count as no closing. 347 log entries.
- 313 tasks created and 305 completed; of 298 with a due date, 151 on time and 147 late, by 1,202 days together. No task
  was open past its due date.
- Anki answers and mature cards (8,916) were as before the rebuild.

## Rollout of 0.16.0

All times Warsaw, 2026-12-05. Built from commit `1439e7e` as `episteme` `sha256:5c3d1507...` and `episteme-mcp`
`sha256:18f9b755...`; promoted by atlas-apps commit `a414d56`. Before the release, the full suite had 2459 passed, 19
skipped and one failed: a health-rule test on SQL Server that fails just after local midnight, while the server is
still on the previous day in UTC, and passes in UTC. The upgrade was rehearsed with the built images, and data loaded
by 0.15.0 was upgraded and rebuilt on copies.

At 00:41 the migration job applied V33. A one-off job, `episteme-rebuild-silver-0160`, made from the `sync` job with
its command replaced, applied 41 ingestions of the vault and 41 of Anki in 38.3 s. A sync started by hand at 00:43
succeeded with no changes. Both Argo CD applications were Synced and Healthy, an unsigned request to the MCP endpoint
got 401, and PostgreSQL recorded no out-of-memory kill.

Checked read-only as `powerbi`:

- 30 metrics. 246 days have a daily note, 253 notes in all, and 214 of those days have own text. Four notes read in
  the vault matched: the empty 29 November and 4 December, and 24 and 39 words on 27 and 24 November.
- 12 weekly reviews, 7 with a range, without gaps or overlaps between ranges; the 5 with "My review" have it filled
  in. The latest was 13 days before.
- 347 log entries, 313 tasks created, 305 completed, 14 projects done and 8,916 mature cards, as before the rebuild.

## Rollout of 0.17.0

All times Warsaw, 2026-12-05. Built from commit `bfe7169` as `episteme` `sha256:b1d2e2ba...` and `episteme-mcp`
`sha256:0165db74...`; promoted by atlas-apps commit `7a8133b`. Before the release, a rehearsal showed every vault finding of
an ingestion with the subject groups note counted twice; fixed before the merge, after which the full suite had 2480
passed and 1 skipped. The upgrade was rehearsed with the built images, and data loaded by 0.16.0 was upgraded and
rebuilt on copies.

At 07:42 the migration job applied V34. A one-off job, `episteme-rebuild-silver-0170`, applied 49 ingestions of the
vault and 49 of Anki in 45.2 s. A sync started by hand at 07:44 succeeded with 189 changes. Both Argo CD applications
were Synced and Healthy, an unsigned request to the MCP endpoint got 401, and PostgreSQL recorded no out-of-memory
kill.

Checked read-only as `powerbi`:

- 34 metrics. 413 vault findings, none listed twice; 384 open, 28 of them closed projects without a closing date.
- 7,423 open Anki findings: 4,342 notes without a domain tag, 3,017 with another empty field, 56 with the same first
  field and 8 with an empty first field. The text findings begin on 4 December, the first copy that kept the text.
  161 notes without a domain tag appeared on the 4th and were gone on the 5th.
- 92 items waiting in the vault.
- 18,687 cards, 412 suspended and 2,556 lapsed, as Anki MCP counts them; 9,463 new cards and 4,855 lapses.

## Rollout of 0.18.0

All times Warsaw, 2026-12-05. Built from commit `f1be492` as `episteme` `sha256:4c11f3c3...` and `episteme-mcp`
`sha256:7b0596ac...`; promoted by atlas-apps commit `96ba83e`. It adds `list_items` to the EpistemeMCP and no migration, so
silver was not rebuilt. The full suite had 2488 passed and 1 skipped, and the built images were rehearsed.

At 08:58 the migration job found the schema at V34, and a sync started by hand at 08:59 succeeded. Both Argo CD
applications were Synced and Healthy, an unsigned request to the MCP endpoint got 401, and PostgreSQL recorded no
out-of-memory kill.

Called inside the cluster on the server's own port: 384 open vault findings, 7,423 open Anki findings and 92 items
waiting, as in gold, each counted in at most 0.14 s and 200 rows listed in at most 0.15 s. Not tested: the tool through
the claude.ai connector, behind its sign-in.

## Rollout of 0.19.0

All times Warsaw, 2026-12-05. Built from commit `427d73d` as `episteme` `sha256:8a623c17...` and `episteme-mcp`
`sha256:7bf2a9f3...`; promoted by atlas-apps commit `4cbe5b1`, which also drops the unused `ANKI__TIMEZONE`. Before the release,
288 tests passed, the built image ran as the Atlas job on generated sources, and an upgrade was rehearsed with the built
images: after a 0.18.0 sync and V35, every gold view held as many rows as before. The live schema `episteme` held only
what V35 drops, all owned by the app, with nothing outside depending on it; the night's backup had completed.

At 10:34 the migration job applied V35. A sync started at 10:40 through the console's own run code succeeded with no
changes. Silver was not rebuilt. Both Argo CD applications were Synced and Healthy, an unsigned request to the MCP
endpoint got 401, and PostgreSQL had not restarted.

Checked after the sync:

- The schema `episteme` holds only Flyway's history. The database went from 393 MB to 284 MB.
- 34 metrics; 224,682 answers over 1,979 days. `powerbi` may use gold and not silver.
- Through the MCP inside the cluster: 384 open vault findings, 7,423 open Anki findings and 92 items waiting, as with
  0.18.0.

Not tested: the tools through the claude.ai connector, and Power BI refreshing.

## Rollout of 0.20.0

All times Warsaw, 2026-12-05. Built from commit `eab6a78` as `episteme` `sha256:1e11d698...` and `episteme-mcp`
`sha256:f8446874...`; promoted by atlas-apps commit `65e6839`. Before the release, 289 tests passed and an upgrade was
rehearsed with the built images: after a 0.19.0 sync and V36, `gold.calendar` was the only new gold view, every other
gold view held as many rows as before, and `powerbi` could read the calendar.

At 11:51 the migration job applied V36. Both Argo CD applications were Synced and Healthy. A sync started at 11:52 through
the console's own run code succeeded with 7 records changed. Checked after it, as `powerbi` in a read-only transaction:

- `gold.calendar` holds 6,574 days without gaps, 2009-01-01 to 2026-12-31; counting them took 0.3 s.
- In all 46 gold views with a `day` or `since_day` column, every date is in the calendar, and every `day_label` matches.
- An unsigned request to the MCP endpoint got 401.

Not tested: Power BI importing the table.

## Restore drills of 2026-12-05

All times Warsaw. Both ran Atlas's `scripts/restore-database.py episteme`, each into a temporary instance from the
off-site backup and the archived changes; both instances were deleted afterwards, and the live database was not restarted.

- **Latest state (12:22 to 12:29).** All 36 tables had the same row counts and checksums as the live database. The
  instance was healthy about 3 minutes after it was created. Atlas recorded the drill.
- **A chosen moment (12:31 to 12:36): 10:20,** before migration V35 ran at 10:34. The restored database was at V34,
  held the 16 tables of the old layer and no `gold.calendar`. Its 108 ingestions, 282,242 bronze records and 15,928
  texts had the same checksums as the live rows inserted up to 10:20.

**0.20.1 (2026-12-06).** Notes of `type: skill` may state `updated` (the vault's skills carry `version`, `created`, `updated` and `template_version`), and `skill` is a registered note type. Deployed with atlas-apps `c41f4f0`, image `sha256:716a7282…5a0`; the 20:07 Warsaw sync ran on it and no skill note has a finding. No migration.
