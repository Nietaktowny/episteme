# Responsibilities

Decided by the owner on 2026-12-03. Where another page or the code disagrees, this page says what Episteme is
meant to be.

Episteme provides the **historical view** of learning. Its leading question is: **how has my learning changed
over time?**

## Who does what

| Question | Answered by |
|---|---|
| What is the state of my vault or collection now? What should be changed in it? | ObsidianMCP and AnkiMCP: current view and authorized writes |
| How has my learning changed? What was the state on a past day? | Episteme |

## What Episteme is responsible for

1. **Collecting** data from the published copies of the vault and the Anki collection.
2. **Validating** it. An input that fails its checks is not published, and the last good result stays readable.
3. **Refining** it into history in [bronze, silver and gold layers](data-architecture.md), with provenance.
4. **Defining learning metrics.** Episteme is the single place where a historical learning metric is defined.
   Each has a name, a version, a grain, a time basis and its coverage.
5. **Serving** that history to consumers.

## Consumers

Power BI, the read-only [EpistemeMCP](mcp.md), agents, the command line and SQL read Episteme's metrics. They filter,
join and format them. They do not redefine them: no DAX measure or tool decides on its own what counts as an
answer, a mature card or a covered day.

## What Episteme does not do

- Build summaries, reports in prose or advice. Consumers do that from the metrics.
- Replace the current view of AnkiMCP and ObsidianMCP.
- Write to the vault or to Anki as part of its service.

## What the code still does beyond this

| Feature | Decision |
|---|---|
| Health rules | Kept as data quality checks and as historical measures, such as open violations over time |
| Alert delivery to sinks | Not developed further |
| Creating notes, changing tasks, the TUI, the local scheduler | Frozen: no new features. Writing is to be removed later, as ObsidianMCP covers it |

Removing any of them is a separate change.

## Order of work

1. This page.
2. [Bronze](data-architecture.md#path-from-here-proposed): record what cannot be rebuilt later.
3. Silver, then gold with versioned metrics.
4. Evidence of upstream freshness for the Anki copy ([proposal](anki-production-readiness.md#minimal-ankicollection-publisher-proposal)).
5. Read-only access through an EpistemeMCP, then Power BI on the same gold metrics.

| Question | Candidate metrics | History available |
|---|---|---|
| How much do I study? | Answers (published), study time, active days | The review log |
| How well do I remember? | Retention, rating distribution | The review log |
| Is what I know growing? | Mature cards, backlog | From the first bronze load on |
| Is my knowledge base growing? | Evergreen notes, sources consumed | Partly from frontmatter dates, fully from the first bronze load on |
| Do notes become cards? | Ankified share, time to ankify | Partly from `ankified_date` |

Only [daily Anki answers](anki-daily-answers.md) is implemented.
