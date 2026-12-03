"""``episteme bronze``: the inputs Episteme took in, as they were (PostgreSQL)."""

from typing import Annotated

import typer

from episteme.cli.output import emit, fail, table
from episteme.cli.registry import Extension
from episteme.cli.state import state_of

app = typer.Typer(help="Inspect the bronze layer and release quarantined inputs (PostgreSQL).", no_args_is_help=True)


def _engine(ctx: typer.Context):
    """A plain connection: opening the whole facade would write its catalogs."""
    settings = state_of(ctx).settings.data
    if settings.engine != "postgres":
        raise fail("The bronze layer exists in PostgreSQL only.")
    from episteme.database._postgres import PostgresEngine

    return PostgresEngine.from_settings(settings)


@app.command()
def ingestions(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="How many to show.")] = 20,
) -> None:
    """The latest fetched inputs and what each one changed."""
    from episteme import bronze

    engine = _engine(ctx)
    try:
        found = bronze.ingestions(engine, limit)
    finally:
        engine.close()
    rows = [
        [row["ingestion_id"], row["source_system"], row["status"], row["observed_at"],
         sum(c["added"] + c["changed"] + c["deleted"] for c in row["entity_counts"].values()), row["status_reason"]]
        for row in found
    ]
    emit(state_of(ctx), found, table("Bronze ingestions", ["Id", "Source", "Status", "Observed", "Changes", "Reason"], rows))


@app.command()
def release(
    ctx: typer.Context,
    ingestion_id: Annotated[int, typer.Argument(help="A quarantined ingestion.")],
) -> None:
    """Accept a quarantined input: its deletions were real."""
    from episteme import bronze

    engine = _engine(ctx)
    try:
        source = bronze.release(engine, ingestion_id)
    except Exception as error:
        raise fail(str(error).splitlines()[0]) from None
    finally:
        engine.close()
    emit(state_of(ctx), {"ingestion_id": ingestion_id, "source_system": source, "status": "accepted"},
         f"Released ingestion {ingestion_id} of {source}.")


extension = Extension(name="bronze", app=app, help="Inputs as they were: ingestions and quarantine.", order=45)
