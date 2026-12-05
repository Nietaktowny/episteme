# EpistemeMCP

The read-only way for agents to ask how learning changed over time. It answers from the [gold layer](gold.md) and
defines nothing itself: metrics, their measures, dimensions, ratios and covered days come from `gold.metric` and
`gold.metric_query`, so a new metric needs no change here. For the present state of notes or cards, and for changes,
ObsidianMCP and AnkiMCP remain the tools.

## Tools

| Tool | Answers |
|---|---|
| `list_items` | the findings in the vault and Anki and what waits in the vault, one by one or counted, from the lists beside the metrics ([gold](gold.md#lists-beside-the-metrics)) |
| `list_metrics` | every metric with its definition, measures, ratios, dimensions and covered days |
| `data_status` | how current each source is, the last read, open findings and what metrics leave out |
| `query_metric` | the measures of a metric added up by day, week, month, year or in total, optionally split and filtered by dimensions |
| `dimension_values` | the values a dimension takes in a range |
| `focus` | shares of Anki study time, cards started and cards created, and of vault Evergreen notes created and ankified or sources consumed, by subject group, subject or topic in a window of days, against the window before ([gold](gold.md#focus)) |
| `knowledge_to_cards` | by subject or group in a window: Evergreen notes created and ankified beside Anki cards created, with their shares ([gold](gold.md#knowledge-beside-cards)) |

`query_metric` returns, with the rows, the metric's version, time basis and coverage rule, the source's freshness, what
the metric leaves out, and per period the number of covered and partial days. Ratios are divided after adding up; over
nothing they are empty, and a ratio over too few items is named in the row's `small_sample`. A period without covered days has no row. A stock, a measure that says how much
there was, is not added over days: a period shows its last covered day. Without `from_day` the range is the year before
`to_day`.

Limits: 500 rows per answer, 15 s per statement, two questions at a time. A question that cannot be asked, such as an
unknown dimension, is refused with what would be accepted.

## Access

The server runs as its own Atlas app, `episteme-mcp`, from `gateway/` and `Dockerfile.mcp` of this repository. It
holds only the connection string of [its database user](gold.md#access), which may read gold and nothing else, and
opens every connection read-only. It does not open the Episteme facade.

It signs nobody in. It is public at `https://episteme-mcp.atlas.wmytych.dev/mcp` (the owner's decision of 2026-12-04)
with `auth: oauth`, which puts Atlas's sign-in in front of every path.

| Variable | Meaning |
|---|---|
| `EPISTEME_MAIN_DATABASE_URL` | the reader's connection string; Atlas sets it for the app's `uses` entry |
| `EPISTEME_MCP_ALLOWED_HOSTS` | host names, comma separated, a request must name; empty accepts any |
| `PORT` | default 8000 |

`/health` answers without the database; `/ready` needs it. The MCP endpoint is `/mcp`, streamable HTTP without sessions.

## Atlas

The declaration is in `deploy/mcp-atlas-app.yaml`, apart from the sealed password. The `episteme` app grants it `restricted` access to the database
`main`, which makes both files change together: grant it on the Database tab of the `episteme` app, or in Git with one
password sealed for both namespaces.

To connect a client such as Claude or ChatGPT, add a connector with the address
`https://episteme-mcp.atlas.wmytych.dev/mcp` and choose OAuth. Approve it on Atlas's consent page, which needs a
console sign-in of at most 15 minutes ago. The connection is listed with the app's API tokens and revoked there.

Deployed on 2026-12-04 with 0.11.0, see [Atlas](atlas.md). An OAuth connection for ChatGPT was approved that day; the
calls it made were not checked.

## Release

The image is `ghcr.io/nietaktowny/episteme-mcp`, built from the same commit and `VERSION` as the jobs:

```sh
podman build -f Dockerfile.mcp -t ghcr.io/nietaktowny/episteme-mcp:$(cat VERSION) .
```

Never publish a version twice; deploy the digest.
