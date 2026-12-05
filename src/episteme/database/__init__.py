"""The PostgreSQL database of Episteme: the connection and the schema migrations.

The tables and views of the bronze, silver and gold layers are defined by the migrations in
``sql/postgres/migrations/``, named in the Flyway convention. On Atlas, Flyway applies them.
"""

from episteme.database._postgres import PostgresEngine
from episteme.database.migrations import MigrationError, Migrations
from episteme.settings import DataSettings

__all__ = ["MigrationError", "Migrations", "PostgresEngine", "open_database"]


def open_database(settings: DataSettings) -> PostgresEngine:
    """Connect and make sure the schema is up to date (see :meth:`Migrations.migrate`).

    Raises:
        MigrationError: If the database is newer than this version, or Flyway migrates it and has not caught up.
    """
    engine = PostgresEngine.from_settings(settings)
    try:
        Migrations(engine, require_flyway=settings.migrations == "flyway").migrate()
    except BaseException:
        engine.close()
        raise
    return engine
