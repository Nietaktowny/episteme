"""Settings of Episteme: the PostgreSQL database, read from the environment and ``.env``.

On Atlas the jobs set them (see :mod:`episteme.cli.atlas`). Nested settings use ``__`` (``DATA__SCHEMA``).
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_TYPE_BY_FOLDER = {
    "10_Projects": "project",
    "10_Projects/Learning roadmaps": "roadmap",
    "20_Lanes": "lane",
    "30_Resources/Evergreen": "evergreen",
    "30_Resources/Sources": "source",
    "00_Inbox/daily_log": "daily_note",
    "00_Inbox/weekly_review": "weekly_review",
}
"""Where the notes of each type live in the PKM: what a note without a ``type`` is taken to be."""

DEFAULT_FORCED_TYPE_BY_FOLDER = {
    "99_Templates": "template",
    "40_Archive/Archived Templates": "template",
}
"""Folders whose notes are of one type whatever they write: a template says ``type: evergreen`` because notes made from
it will, but it is a template."""


class DataSettings(BaseModel):
    """Where Episteme keeps its data: a PostgreSQL database.

    Examples:
        >>> settings = DataSettings(url="postgresql://me@host/db", password="s3cret")
        >>> "s3cret" in repr(settings), settings.schema_name, settings.migrations
        (False, 'episteme', 'auto')
        >>> DataSettings(schema="x]; DROP TABLE y; --")
        Traceback (most recent call last):
        ...
        pydantic_core._pydantic_core.ValidationError: 1 validation error for DataSettings
        schema
        ...
    """

    model_config = ConfigDict(populate_by_name=True)

    url: str = Field("postgresql://localhost:5432/episteme", description="postgresql://user:password@host:5432/database, driver options in the query")
    schema_name: str = Field("episteme", alias="schema", description="Schema of the migration history; created if missing")
    password: SecretStr | None = Field(None, description="Password of the database user (overrides the one in the URL)")
    connect_timeout: int = Field(120, gt=0, description="Seconds a connection may take, retries included")
    migrations: Literal["auto", "flyway"] = Field("auto", description="Who migrates the schema: 'auto' leaves it to Flyway where Flyway's history exists and otherwise applies migrations itself; 'flyway' never applies them")

    @field_validator("schema_name")
    @classmethod
    def _plain_schema(cls, name: str) -> str:
        """A schema name is put into SQL, so it is a plain identifier."""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", name) or name.lower() == "information_schema":
            raise ValueError(f"'{name}' is not a usable schema name: use letters, digits and underscores, not starting with a digit.")
        return name


class EpistemeSettings(BaseSettings):
    """All settings. Keys of removed features in an old ``.env`` are ignored."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", env_nested_delimiter="__", extra="ignore")

    data: DataSettings = Field(default_factory=DataSettings)
