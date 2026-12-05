# episteme
The historical view of my learning: Episteme collects and validates data from my Obsidian vault and Anki collection,
refines it into history and is the single place where learning metrics are defined. The current view and changes
belong to ObsidianMCP and AnkiMCP. See [responsibilities](docs/responsibilities.md) and the [data architecture](docs/data-architecture.md).

It runs as scheduled jobs [on Atlas](docs/atlas.md) that read published copies of the vault and the Anki collection and
keep their history in [PostgreSQL](docs/postgres.md). History is read through SQL, Power BI and the
[EpistemeMCP](docs/mcp.md).

The earlier tool (command line, terminal interface, DuckDB and Azure SQL storage, health alerts and task editing) was
removed after 0.18.0. It is in the Git history.
