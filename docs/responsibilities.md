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

Power BI, the read-only [EpistemeMCP](mcp.md), agents and SQL read Episteme's metrics. They filter,
join and format them. They do not redefine them: no DAX measure or tool decides on its own what counts as an
answer, a mature card or a covered day.

## What Episteme does not do

- Build summaries, reports in prose or advice. Consumers do that from the metrics.
- Replace the current view of AnkiMCP and ObsidianMCP.
- Write to the vault or to Anki as part of its service.

## What was removed

The tool Episteme was before also wrote to the vault, edited tasks, showed a terminal interface, ran its own scheduler
and sent health alerts, and could store its data in DuckDB or Azure SQL. All of it was removed after 0.18.0, with its
tables (migration V35). The health rules live on as historical findings in gold; ObsidianMCP covers writing.

## Order of work

1. This page.
2. [Bronze](data-architecture.md#path-from-here-proposed): record what cannot be rebuilt later.
3. Silver, then gold with versioned metrics.
4. Read-only access through an EpistemeMCP, then Power BI on the same gold metrics.

Which metrics answer these, and in which order they are built, is in [Learning and productivity metrics](metrics.md).
