# Stage the daily Anki answers release candidate

This procedure stages `0.4.0-rc.1` from the exact candidate commit. The production app, production GitOps files and source publishers stay untouched. Keep raw archival disabled by leaving both `ATLAS_ANKI_RAW_BUCKET` and `ATLAS_ANKI_RAW_MAX_BYTES` unset. Atlas CronJobs remain the scheduler. The digest-bound upstream freshness contract is approved for a separate milestone. Upstream freshness is expected to read `unknown` in this candidate.

## 1. Candidate and CI

- Prefer the `episteme-candidate-image` artifact from the candidate's **Tests** run. Check `revision.txt` against the approved commit, run `sha256sum -c SHA256SUMS`, then load with `docker load -i image.tar.gz`. Verify the loaded image ID against `image-id.txt`. The workflow tests the image in a networkless, read-only container and leaves publication to the operator.
- Alternatively, build from the candidate commit with `docker build --platform linux/amd64 --label org.opencontainers.image.revision="$(git rev-parse HEAD)" -t episteme:0.4.0-rc.1 .`. Confirm the label and embedded V19 migration. Publish the chosen image to the private registry only for staging and record the registry manifest digest. Pin the staging app to that digest.
- Require the repository's **Tests** workflow on this commit, including live PostgreSQL and SQL Server, and the strict docs check. Use a pull request targeting `main` or dispatch **Tests** on the candidate branch. The Docs workflow on a pull request builds without deploying. Keep the candidate unmerged.
- For local SQL Server verification, provide disposable test servers with accounts that can create and drop test databases. Set `EPISTEME_TEST_POSTGRES_URL` and `EPISTEME_TEST_MSSQL_URL` to those servers before running the workflow's test command. Keep those credentials outside the repository. Never point either variable to Atlas production.

## 2. Recover a production-derived V18 backup

This step requires the owner's Atlas kubeconfig and tunnel, or an authorized export made from the isolated restore. Use Atlas's dedicated `./scripts/kube.sh` for cluster commands.

1. Choose a recorded UTC recovery point covered by a production base backup and archived WAL. From the Atlas checkout run `./scripts/restore-database.py episteme --time "$RECOVERY_POINT" --keep`. Use the timestamped mode so the helper skips switching production WAL and creates only the temporary recovery cluster. Record the backup identity, recovery point and elapsed recovery time. If `episteme-db-check` already exists, stop and identify its owner before proceeding.
2. Verify the helper's temporary cluster is healthy, and read its recovery and Flyway history. Expect a V18 schema and the existing Episteme event and source data. Compare to the reference for that recovery point. The PostgreSQL state at the current wall clock can differ legitimately from a point-in-time restore.
3. Export `main` from the restored primary with `pg_dump -Fc --no-owner --no-acl`. Keep the dump in restricted scratch and record its SHA-256. Use the restored primary's name from the temporary cluster status. Confirm it belongs to `episteme-db-check` before using it. Treat the dump as private data.
4. Create an owner-approved staging-only app with a distinct name such as `episteme-stage`, a private PostgreSQL database called `main`, and isolated staging input and snapshot buckets. Give staging read access to verified copies of the input publications. Use the existing staging bucket grants or make the copies from an authorized export. Leave production declarations, bucket permissions and credentials alone. Use fresh vault objects and their original manifest hashes and file times. Keep all staging CronJobs suspended, leave migrations off until the restore is loaded, and omit production heartbeat and alert endpoints.
5. Restore the custom-format dump into the empty staging database as the staging database owner with `pg_restore --exit-on-error --single-transaction --no-owner --no-acl`. Use a localhost-only forwarded staging endpoint and the staging credential. The restored objects, including Flyway history, must belong to the staging owner so Flyway can migrate them. Check the endpoint, database, role and V18 history before proceeding.

Record counts and deterministic ordered checksums for `notes`, `tasks`, `events`, `anki_reviews` and `flyway_schema_history`. Atlas's restore helper has the fingerprint procedure. Keep the V18 dump available for recovery testing.

## 3. Apply and verify V19

Pin the candidate digest in **staging only**. Configure the standard Atlas Flyway workflow with database `main`, schema `episteme` and migration location `/app/src/episteme/database/sql/postgres/migrations`. Set `DATA__SCHEMA=episteme`, `DATA__MIGRATIONS=flyway`, `TZ=Europe/Warsaw` and `ANKI__TIMEZONE=Europe/Warsaw`. Keep both schedules suspended while Argo CD runs the migration. Save the migrator log and the resulting history.

Accept one new successful migration, V19, with all earlier history entries and legacy data fingerprints preserved. Confirm repeated migration validation yields zero pending changes. With the candidate CLI/TUI and the staging endpoint, exercise existing overview, task, Anki and health screens and representative legacy SQL reports. Test the actual staging reader grants with a bounded query against `anki_answers_status_v1` and `anki_answers_daily_v1`. Record whether any existing PostgreSQL client needs a concurrent binary upgrade. A V18 binary refuses V19 at startup.

## 4. Exercise suspended jobs manually

Run the candidate from staging with the same resource requests, limits and scratch quota as production. Use Atlas **Run now** on the staging Jobs tab. For measurement, use a staging-only copy of the sync job with the shell command below in place of its normal command, keeping the image, credentials, mounts, timeouts and resources identical.

```sh
start=$(date +%s)
python -m episteme.cli.atlas sync &
worker=$!
trap 'kill "$worker" 2>/dev/null || true' TERM INT
peak_scratch=0
while kill -0 "$worker" 2>/dev/null; do
  current=$(du -sk /tmp 2>/dev/null | awk '{print $1}')
  if [ "${current:-0}" -gt "$peak_scratch" ]; then peak_scratch=$current; fi
  sleep 1
done
status=0
wait "$worker" || status=$?
printf 'runtime_seconds=%s sampled_scratch_kib=%s exit=%s\n' "$(( $(date +%s) - start ))" "$peak_scratch" "$status"
if [ -r /sys/fs/cgroup/memory.peak ]; then
  printf 'cgroup_peak_bytes='
  cat /sys/fs/cgroup/memory.peak
fi
exit "$status"
```

Record pod termination status and the configured limits with the measurements. If the cgroup peak is unavailable, obtain a peak from Atlas telemetry instead. Compare scratch against the actual volume quota and report that the one-second samples can miss short spikes. Record database and relation sizes before and after each run, plus existing free headroom and the 90-day growth projection. Capture real mirror sizes and digest frequency for evidence only. Raw archival stays off.

| Run | Acceptance evidence |
|---|---|
| Initial or backfill | Source hash matches the staged manifest. Last validated metric exists with the expected review count, rollover, date range and partial boundary days. Sample dates agree with an independent count of qualifying events. |
| Unchanged digest | A new attempt can record verification. Review revision counts, daily version counts and the ordered metric value checksum stay identical. |
| Late/corrected staging copy | On a disposable copy of the Anki publication, preserve the total row count while editing or replacing an older review. Generate a new manifest with the correct digest and size and a newer publication time. Check affected day values and verify the prior run through `anki_answers_daily_at_v1`. |
| Rejected staging copy | Corrupt the staging object or manifest. Confirm the job fails and the last validated run ID, digest and daily values survive. Republish a valid isolated input and check that the next job succeeds. |
| Overlap | Hold the staging writer lock or run sync and snapshot concurrently. Confirm one writer proceeds and the other reports contention. Retry after the lock is free. |
| Resource limit | Successful runs finish within 12 minutes, peak cgroup memory stays below 410 MiB, and scratch stays below 80% of its quota. The current and projected 90-day database footprint stays below the Atlas 80% warning threshold. Record failures separately. |

Useful database checks, with the candidate schema first on the session search path:

```sql
SET search_path = episteme;
SELECT version, success FROM flyway_schema_history ORDER BY installed_rank;
SELECT * FROM anki_answers_status_v1;
SELECT count(*) FROM anki_review_revisions;
SELECT count(*) FROM anki_answers_daily_versions_v1;
SELECT count(*), md5(string_agg(
    jsonb_build_array(day, answers, coverage)::text, ',' ORDER BY day
)) FROM anki_answers_daily_v1;
SELECT pg_database_size(current_database());
SELECT relname, pg_total_relation_size(oid) AS bytes
FROM pg_class WHERE relnamespace = 'episteme'::regnamespace AND relkind = 'r'
ORDER BY bytes DESC;
```

## 5. Recovery and approval

Take a staging V19 backup after a validated run. Restore it to a second isolated target and compare the latest published digest, metric checksum, review revision counts and older run results. Rehearse a V18 fallback using the retained pre-migration dump and V18 binary against a different isolated target. Verify legacy checksums and job access before considering a future switch. Restore failures, unresolved compatibility issues or unavailable resource measurements block production approval.

Record links to the candidate commit and CI, the registry digest, the Atlas staging namespace and job evidence, backup and recovery points, fingerprints and all limits. Present that evidence and the existing [production rollout and recovery gates](anki-production-readiness.md) for owner approval before changing the production image, migration state or schedule.
