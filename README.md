# episteme
The historical view of my learning: Episteme collects and validates data from my Obsidian vault and Anki collection,
refines it into history and is the single place where learning metrics are defined. The current view and changes
belong to ObsidianMCP and AnkiMCP. See [responsibilities](docs/responsibilities.md) and the [data architecture](docs/data-architecture.md).

Data is stored in DuckDB (the default), Azure SQL / SQL Server, or [PostgreSQL](docs/postgres.md). It can also run
as scheduled jobs [on Atlas](docs/atlas.md), reading copies of the vault and the Anki collection.

See the [architecture evolution proposal](docs/architecture-evolution.md) for the audit behind it.
