# Architecture evolution

!!! note
    [Responsibilities](responsibilities.md), decided on 2026-12-03, takes precedence over this proposal, including
    its order of releases. The [data architecture](data-architecture.md) replaces its storage proposal.

This proposal makes Episteme a historical analytics service for personal data. Start with one reproducible Anki time series and the evidence needed to trust it. Add Obsidian history and other consumers once the ingestion and publication contracts have held up in use.

## Audit baseline

Reviewed Episteme at `7679d87`, Atlas at `a2ab82c`, atlas-apps at `f1a0d54`, Obsidian-MCP at `f8435fc` and AnkiCollection at `5fdfd55`. Deployment findings are from GitOps declarations and recorded verification. They describe the declared configuration and the checks recorded in the repositories.

| Area | Reuse | Gap or technical debt |
|---|---|---|
| Vault ingestion | Manifest verification, preserved file times, note and task upserts, body hashes and transactional sync events | Each Atlas sync fetches all Markdown. State diffs only see changes between observations. Paths are mutable, task history depends on IDs, and a publication above the minimum note count can still imply a large deletion. |
| Anki ingestion | Read-only SQLite snapshot reader, typed models, transactional metadata sync and incremental review import | The review cursor compares counts through the highest stored ID. A same-count substitution or edit below that ID can go undetected. A detected mismatch replaces review history, so previously observed facts can disappear. |
| History and quality | Versioned event payloads, deduplication, sync facts, rule versions, violation episodes and Parquet export | Operational run events lack input fingerprints and complete publication lineage. Fetch can fail before the database opens. Health rules describe the vault, while dataset fitness needs its own checks and freshness contract. A local snapshot event can precede a failed bucket upload, and Atlas uses an overwriteable date-based key. |
| Analytical logic | Existing SQL views such as `anki_daily_reviews`, `activity_daily` and `fact_violations` | Views lack a public metric compatibility contract. `anki_deck_retention` attributes old reviews using current card and deck rows and excludes deleted cards. Three SQL dialects multiply change and parity costs. |
| Serving | Python facade, CLI, TUI and database views | Presenter-specific query paths are implementation details. The current Atlas client startup writes to the rule catalog, so it is unsuitable as the initialization path for a strictly read-only analytical client. Local note and task writes remain an existing compatibility surface. |
| Deployment | Atlas schedules two jobs, provisions PostgreSQL and Garage, handles Flyway and collects sync check-ins | `Forbid` applies per CronJob. Hourly sync and weekly snapshot can both write vault state, and manual runs can overlap. Garage lacks off-site bucket backup. The documented schema reset for the first Flyway adoption would destroy accumulated history if repeated. |
| Tests | Fixture-based Atlas runner tests, Anki SQLite fixtures, event and snapshot tests, migrations, three-engine CI and view parity checks | Add cases for equal-count review changes, sync/backfill overlap, partial publication and isolated restore. The Atlas deployment notes record a manually run snapshot and successful backups. Scheduled snapshot, a scheduled sync with changes, and Episteme database restore still lack recorded verification there. |

Implementation anchors include `cli/atlas.py`, `Database.sync_anki`, `Database._sync_anki_reviews`, `Database.snapshot`, the V8–V18 migrations and `.github/workflows/tests.yml`. See [Atlas deployment](atlas.md), [events](events.md), [snapshots](snapshots.md), [Anki](anki.md) and [PostgreSQL](postgres.md).

The Atlas runner currently fetches both inputs before invoking the combined sync. A fetch failure can block both sources. Once inside `Episteme.sync()`, the sources have independent transactions, so a failed job can also leave one source updated. The vault health check runs after its sync and catches and logs exceptions. A successful heartbeat therefore cannot establish that every dataset and check is current.

## Integration contracts

| Owner | Contract for Episteme |
|---|---|
| Atlas | Use the existing digest-pinned job image, Flyway-before-job rollout, private storage, scoped grants, backup and check-in facilities. Atlas owns cadence, credentials, operational alerts and recovery tooling. Episteme owns the decision that a dataset is fit to publish. The declared jobs run hourly at :07 and Sunday at 22:37 in Europe/Warsaw. The configured snapshots bucket is 256 MiB and the database is 512 MiB. |
| ObsidianVault | The `obsidian-vault` app is built from Obsidian-MCP. Its private `vault` bucket publishes visible files, then a v1 manifest with `updatedAt`, SHA-256, size and `mtimeMs`. Episteme consumes Markdown, verifies hashes and rejects old, small or incompatible inputs. The publisher can hold back physical deletions while still publishing a fresh manifest describing the smaller vault. Use the manifest as the inventory and gate large destructive deltas before applying deletes. Publisher status can add context. |
| AnkiCollection | Use read access to the `collection` bucket. The publisher uploads a clean SQLite copy, then a v1 manifest with key, hash, size, `collectionModified` and `publishedAt`. It publishes on change. An old publication can still be current. A checksum proves integrity of the copy, while upstream freshness needs last successful sync evidence associated with that copy. The service reports `lastSyncedAt`, conflict and unsent changes. Before using these as proof, confirm a scoped route and a way to correlate a healthy sync to the available digest. Otherwise report upstream freshness as unknown. The source file contains card text and remains transient in the job. |

References at the reviewed revisions: [Atlas data and recovery](https://github.com/Nietaktowny/atlas/blob/a2ab82c/docs/site/pages/data.md), [job controls](https://github.com/Nietaktowny/atlas/blob/a2ab82c/docs/app-controls.md), [Episteme app declaration](https://github.com/Nietaktowny/atlas-apps/blob/f1a0d54/apps/episteme.yaml), [vault mirror](https://github.com/Nietaktowny/Obsidian-MCP/blob/f8435fc/atlas-mirror.mjs), [vault deployment](https://github.com/Nietaktowny/Obsidian-MCP/blob/f8435fc/docs/atlas.md), [Anki mirror](https://github.com/Nietaktowny/AnkiCollection/blob/5fdfd55/anki_collection/mirror.py) and [Anki service status](https://github.com/Nietaktowny/AnkiCollection/blob/5fdfd55/anki_collection/service.py).

AnkiMCP and ObsidianMCP are the operational interfaces for current state and authorized writes. Episteme collects from the publishers and owns history, calculations and quality evidence. EpistemeMCP should expose bounded read-only queries for published historical data. Agents can use those results to reason about progress and use operational tools for current state or actions. A claim about progress should carry the dataset time range, version and quality status so it can be checked without conversation memory.

## Proposed architecture

### Historical storage

| Data | Recommended representation |
|---|---|
| Source events | Keep the normalized Anki review ID and UTC time, and record when Episteme first observed the row and which publication supplied it. Preserve revisions and explicit withdrawals observed in later accepted publications. A new review log entry is source evidence. An inferred vault event is evidence of a change between observations and carries its time basis. Initial vault discoveries establish a baseline. |
| Point-in-time state | Keep current mirrors for existing clients. Add periodic snapshots for questions about state at a date, such as vault composition or Anki backlog. Use actual observation times and label gaps. Preserve the existing Parquet format where it fits. Record hash, row count, format version and source identity, and publish an immutable object before committing its catalogue entry. Treat failed or orphaned uploads as unpublished. |
| Derived metrics | Start with SQL views or bounded SQL queries. Materialize only when query cost, historical revision or a publication guarantee requires it. PostgreSQL is the authoritative store for analytical facts, metric results that must be preserved, and run metadata. Use Parquet for interchange and portable snapshots. Give irreplaceable Parquet a verified independent copy before relying on Garage as its catalogue target. |

Use additive Flyway migrations. Verify an isolated restore against known counts and checksums before relying on newly retained history. Preserve historical tables and the event log through rollout and recovery. Keep DuckDB for local development and Parquet inspection. Continue to support existing SQL Server and DuckDB behavior. Decide explicitly which backends receive new analytical datasets before extending their SQL matrices.

### Execution and publication

Start with ordinary Python functions called by the existing job runner. The first dependency chain is verified collection → normalized review history → daily answers. Each asset has a stable name, explicit upstream inputs, grain and materialization policy. Store attempts with asset, logical window, code and metric version, input hash and upstream run IDs, start/end times, status, row counts and check results. Reuse run events for diagnostics and link them to the published result. A small dependency list is sufficient when a second pipeline shares an input. Run the existing Atlas jobs and use a PostgreSQL lock scoped to the affected source or asset to serialize competing writers, including manual runs and backfills.

Identify an Anki publication by its digest within an explicitly identified collection. Identify vault content by canonicalized relevant manifest entries, including file times when they affect events, and keep publication time separately. Record a successful verification even if the data is unchanged. For changed Anki publications, initially scan the normalized review rows and compare stable IDs and row fingerprints. Persist only inserts, corrections and withdrawals. Benchmark the scan against the Atlas limits before adding a cursor fast path. For large vaults, optimize downloads by verified hashes only after measuring the current full check.

Commit changed facts, their affected partitions and the published pointer together, or build a staging revision and atomically promote it after validation. On failure retain the last good revision and record the attempt separately if PostgreSQL is available. If PostgreSQL itself is unavailable, the job exit and Atlas check-in carry failure evidence. Process late reviews by their event day. Corrections can invalidate both the old and new partitions. Recompute affected windows from retained normalized inputs. Explicit backfills take a source or revision and date range, use the same definitions and validation path, and report missing inputs. Only the first accepted review log and later retained changes are replayable. Historical vault states between recorded observations and historical deck membership absent from the source remain unknown.

### Metric and consumer contracts

Document each metric beside its SQL, with a stable ID and version, owner, unit, input grain, output grain, allowed dimensions, time zone and rollover policy, filters, aggregation rules, null behavior, coverage and expected freshness. For ratios, expose numerator and denominator where rollups are supported. Add a new version for changes in meaning and keep the prior definition and published revision reproducible for the agreed retention window. Record the SQL or code revision separately from metric semantics. A late review revises data under the same definition. A change to qualifying review types changes the definition.

Publish a small set of versioned PostgreSQL views and a typed Python read interface over those same views. CLI and TUI format the results. Power BI can use read-only SQL views or an exported dataset including freshness and version metadata. EpistemeMCP can start with dataset discovery, definition lookup, bounded date-range queries and quality status, with a dedicated credential and no free-form SQL. Scope that credential to the published interface and verify database permissions for both views and underlying tables. If an Atlas database grant exposes broader tables, keep the gateway private until a scoped role or an isolated serving dataset is available. Keep display formatting and filters in clients, and centralize calculation and eligibility rules in Episteme.

Report last successful fetch and publication, input observation time, expected update interval, covered range, last attempted run and quality outcomes. Distinguish stale, incomplete and invalid inputs from an unknown upstream status. A failed structural or completeness check blocks promotion. A stale input keeps the last good values available with their timestamp and a stale status. Freshness and completeness are evaluated for the requested dataset and window, including each required upstream input for a joined dataset. A known covered zero can be displayed as zero. Missing coverage remains unknown. Keep these dataset checks alongside existing domain health rules, and let Atlas alert on job failure or missing check-ins.

Add a source when there is a concrete analytical question, a stable read contract, a defined identity and time basis, and an owner-approved approach to retention and privacy. Reuse the same input verification and publication pattern. Defer a general orchestrator, a metric language and agent features.

## Releases

| Release | Outcome | Release gate |
|---|---|---|
| 1. Daily Anki answers | A collection-wide, versioned time series with provenance and visible freshness, usable from SQL and one CLI command | Pass the milestone below and validate in isolated PostgreSQL with the current schema as the migration starting point. |
| 2. Vault history | A trustworthy periodic note inventory and observed note activity series | Protect against destructive deltas, identify immutable snapshots with checksums, and verify recovery from a separate target. Import old Parquet only with traceable observation dates and explicit gaps. |
| 3. Analytical access | Read-only EpistemeMCP and the first requested TUI or Power BI presentation over the same contracts | Verify identical values and status across consumers, bounded queries and least-privilege access. |
| 4. Selected follow-up data | Anki backlog snapshots, contextual dimensions or an additional source where a concrete question requires it | Demonstrate demand, reliable historical attribution, and acceptable cost. Add dependencies or persistence only where measurements justify them. |

## First implementation milestone

See [Daily Anki answers](anki-daily-answers.md) for the implemented metric and rollout plan.

Publish `anki.answers.daily` v1, one integer count per Anki day across one collection. Reuse the qualifying kinds from `anki_daily_reviews`: learning, review, relearning and filtered. Exclude manual changes. Use UTC source timestamps and an explicit, fixed timezone and rollover for the metric version, with Europe/Warsaw and the configured collection rollover as the proposed defaults at adoption. Preserve existing compatibility views. At launch, backfill from the first accepted collection, recording the observed extent of its review log and reporting earlier coverage as unknown. Retain the successful publication identity and enough normalized revisions to reproduce results. Keep raw SQLite temporary.

| Acceptance criterion | Validation |
|---|---|
| The SQL view and CLI return identical values, date bounds, version and quality status. Deck membership plays no role. | Use fixture review events around midnight, rollover and DST, plus all qualifying and excluded kinds. Compare SQL and CLI against hand-calculated totals. Include reviews whose cards later move or disappear. |
| Importing the same publication twice leaves facts and counts unchanged. A late row updates the right day. An edit or same-count substitution below the largest ID is detected. | Replay fixtures with identical digests, out-of-order rows, modified rows and same-count replacement. Check active values, prior revision reproduction and per-day counts. |
| An incomplete, unsupported or corrupt input leaves the last good result readable with the failure visible. An old unchanged publication with no verified upstream signal is labelled unknown for upstream freshness. | Force checksum mismatch, unsupported schema, read failure and rollback before promotion. Verify input and consumer status independently. Test an empty or sharply reduced review log against an established baseline before allowing withdrawals. |
| Backfill and scheduled acquisition can safely overlap. A reader sees one complete revision. The pipeline fits within the declared job budget. | Race two writers against isolated PostgreSQL, interrupt a run, and replay a bounded date range. Measure time, peak scratch and memory with a representative sanitized fixture. Target the existing 15-minute timeout and resource limits. |
| The migration and history recovery work from the existing Flyway-managed layout. | Apply the additive migration to a V18 fixture with existing events and current mirrors. Run the current suite, PostgreSQL integration tests and a scratch restore. Compare events, published values and input hashes before and after the restore. |

Use the Atlas fake-object-store tests and Anki fixtures as starting points. Test the job with isolated storage and credentials before proposing any production rollout. MCP, BI, deck-specific metrics and vault ingestion changes can wait until this slice is proven.

## Decisions for the owner

- **First use case.** Approve collection-wide daily answers as the first progress measure. If Main-only reporting is essential, decide whether present-day deck attribution is acceptable or whether it should wait for observed point-in-time membership.
- **Calendar and history.** Confirm the timezone and rollover to pin for v1, whether to seed from the full available review log, and which legacy databases or Parquet snapshots should be inventoried for later import.
- **Corrections and privacy.** Approve how long normalized review revisions, withdrawal evidence and vault snapshots may be kept. Decide which vault frontmatter keys are allowed in durable exports and whether user-requested purges must reach retained revisions and backups.
- **Freshness.** Confirm the age that makes an hourly dataset stale and whether Episteme may use a narrowly scoped upstream health signal for Anki. Until that is agreed, distinguish fetch recency from upstream freshness.
- **Consumers and engines.** Confirm whether PostgreSQL-first analytics with existing local compatibility is acceptable. Choose the first consumer beyond CLI and SQL, and which datasets it may read.
