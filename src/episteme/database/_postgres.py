"""PostgreSQL engine.

Everything specific to it lives here and in ``sql/postgres/``. It needs the ``postgres`` extra
(``uv sync --extra postgres``, or ``pip install episteme[postgres]``), which brings ``psycopg`` and ``pyarrow``.

How it differs from the DuckDB engine, as far as the SQL of Episteme is concerned:

* Parameters are written ``$name`` like everywhere and translated to PostgreSQL's own ``$1``, ``$2``
  (so a ``%`` in SQL needs no escaping).
* A list of rows or a dictionary is sent as JSON text; the SQL reads rows back with
  ``jsonb_populate_recordset`` (see ``queries/anki_cards_upsert.sql``). A list of plain values is sent
  as an array, for ``= ANY(...)``.
* Everything is created in one schema (``DATA__SCHEMA``, ``episteme`` by default), which the connection
  puts on its search path, so the SQL names its tables without it.
* The session's time zone is this machine's, so that ``current_date`` is the same day as with DuckDB.
  Stored times have no time zone and are UTC where DuckDB's are.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote, urlsplit, urlunsplit

from episteme.database.engine import DatabaseEngine, Params, Row
from episteme.settings import DataSettings

logger = logging.getLogger("episteme")

# What is left alone when `$name` parameters are looked for: string literals, quoted identifiers, comments.
_TOKEN = re.compile(
    r"""
    (?P<skip>
        '(?:[^']|'')*'              # string literal
      | "(?:[^"]|"")*"              # quoted identifier
      | --[^\n]*                    # line comment
      | /\*.*?\*/                   # block comment
    )
  | \$(?P<name>[A-Za-z_]\w*)
    """,
    re.VERBOSE | re.DOTALL,
)

# Errors that mean "not now". A wrong password or a missing database does not go away by waiting.
_TRANSIENT_TEXT = (
    "connection refused", "timeout expired", "timed out", "is starting up", "is shutting down",
    "connection reset", "could not translate host name", "temporary failure in name resolution",
    "the database system is in recovery mode", "server closed the connection unexpectedly", "too many clients",
)


def is_transient(error: BaseException) -> bool:
    """Whether a connection error is one that goes away by itself, such as a database restarting.

    Examples:
        >>> is_transient(Exception("connection failed: Connection refused"))
        True
        >>> is_transient(Exception('FATAL:  password authentication failed for user "me"'))
        False
    """
    text = str(error).lower()
    return "authentication failed" not in text and any(phrase in text for phrase in _TRANSIENT_TEXT)


def _json_default(value: Any) -> Any:
    """How values that JSON has no type for are written in a list or dictionary parameter."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"{type(value).__name__} cannot be sent to the database as JSON.")


def adapt(value: Any) -> Any:
    """A parameter as the driver sends it.

    Examples:
        >>> adapt([{"a": 1}]), adapt({"a": [1]}), adapt(["x", "y"]), adapt([])
        ('[{"a": 1}]', '{"a": [1]}', ['x', 'y'], [])
    """
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict) or (isinstance(value, (list, tuple)) and any(isinstance(item, dict) for item in value)):
        return json.dumps(value, default=_json_default)
    if isinstance(value, (list, tuple, set, frozenset)):
        return [adapt(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return value


def translate(sql: str, params: Params | None) -> tuple[str, list[Any]]:
    """Turn SQL with ``$name`` parameters into SQL with ``$1``, ``$2`` and the values in that order.

    A name used twice is one parameter. Parameters inside string literals, quoted identifiers and comments
    are left alone. Without parameters the SQL is returned unchanged, so a ``$`` in a query typed by a user
    is not an error.

    Raises:
        KeyError: If the SQL uses a parameter that was not given.

    Examples:
        >>> translate("SELECT * FROM t WHERE a = $a OR b = $a AND c = $c", {"a": 1, "c": 2})
        ('SELECT * FROM t WHERE a = $1 OR b = $1 AND c = $2', [1, 2])
        >>> translate("SELECT '$a', $b -- $a", {"b": [1, 2]})
        ("SELECT '$a', $1 -- $a", [[1, 2]])
        >>> translate("SELECT $missing", {"a": 1})
        Traceback (most recent call last):
        ...
        KeyError: "Query parameter '$missing' was not given."
        >>> translate("SELECT '100%'", None)
        ("SELECT '100%'", [])
    """
    if not params:
        return sql, []
    numbers: dict[str, int] = {}
    values: list[Any] = []

    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        if name is None:
            return match.group(0)
        if name not in params:
            raise KeyError(f"Query parameter '${name}' was not given.")
        if name not in numbers:
            values.append(adapt(params[name]))
            numbers[name] = len(values)
        return f"${numbers[name]}"

    return _TOKEN.sub(replace, sql), values


def connection_url(url: str, password: str | None = None) -> str:
    """Check a ``postgresql://`` URL and put the separately given password into it.

    Raises:
        ValueError: If it is not a PostgreSQL URL, or names no host or no database.

    Examples:
        >>> connection_url("postgresql://me:pw@db.example:5432/episteme?sslmode=require")
        'postgresql://me:pw@db.example:5432/episteme?sslmode=require'
        >>> connection_url("postgres://me@localhost/db", password="p@ss/word")
        'postgres://me:p%40ss%2Fword@localhost/db'
        >>> connection_url("episteme.duckdb")
        Traceback (most recent call last):
        ...
        ValueError: A PostgreSQL URL looks like postgresql://user:password@host:5432/database.
    """
    parts = urlsplit(url)
    if parts.scheme not in {"postgresql", "postgres"} or not parts.hostname or not parts.path.strip("/"):
        raise ValueError("A PostgreSQL URL looks like postgresql://user:password@host:5432/database.")
    if password is None:
        return url
    user_info, _, host = parts.netloc.rpartition("@")
    user = user_info.partition(":")[0]
    return urlunsplit(parts._replace(netloc=f"{user}:{quote(password, safe='')}@{host}"))


class PostgresEngine(DatabaseEngine):
    """Stores data in PostgreSQL.

    The connection is opened when the engine is created, retrying errors that pass by themselves (see
    :func:`is_transient`) until ``connect_timeout`` seconds have passed. Only connecting is retried: a
    statement that fails is never repeated.

    Attributes:
        schema: Schema of everything Episteme creates.
        connection: The open connection. It is in autocommit mode; :meth:`transaction` opens a transaction.
    """

    name = "postgres"
    bulk_rows = 5_000

    def __init__(
        self,
        url: str,
        connect_timeout: float = 120,
        schema: str = "episteme",
        timezone: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Connect.

        Args:
            url: ``postgresql://`` URL; its query options (``sslmode`` and so on) go to the driver.
            connect_timeout: Seconds to keep trying while the errors are transient.
            schema: Schema of everything Episteme creates; it is created if it does not exist.
            timezone: IANA time zone of the session (default: this machine's).
            sleep: How to wait between attempts (for tests).
            clock: Monotonic clock in seconds (for tests).

        Raises:
            ImportError: If the ``postgres`` extra is not installed.
            Exception: The driver's error, if it is not transient or the time ran out.
        """
        try:
            import psycopg
            from psycopg.types.numeric import FloatLoader
            from psycopg.types.string import TextLoader
        except ImportError as error:
            raise ImportError(
                "The 'postgres' engine needs psycopg: install it with `uv sync --extra postgres` (or `pip install episteme[postgres]`)."
            ) from error
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", schema):
            raise ValueError(f"'{schema}' is not a usable schema name.")
        self.schema = schema.lower()
        self._depth = 0
        self.connection = self._connect(psycopg, url, connect_timeout, sleep, clock)
        # Rows look like the other engines': JSON as its text, and no Decimal.
        for json_type in ("json", "jsonb"):
            self.connection.adapters.register_loader(json_type, TextLoader)
        self.connection.adapters.register_loader("numeric", FloatLoader)
        # Asked only when it is missing: a role without the right to create may still use an existing schema.
        if self.fetch_one(self._admin("schema_missing"), {"name": f'"{self.schema}"'})["missing"]:
            self.execute(self._admin("schema_create").format(schema=self.schema))
        self.execute(self._admin("session"), {"schema": self.schema, "timezone": timezone or self._local_timezone()})

    def _admin(self, name: str) -> str:
        return self.sql_dir.joinpath("admin", f"{name}.sql").read_text(encoding="utf-8").strip()

    def flyway_history(self) -> list[Row] | None:
        if self.fetch_one(self._admin("flyway_missing"), {"name": f'"{self.schema}".flyway_schema_history'})["missing"]:
            return None
        return self.fetch_all(self._admin("flyway_history"))

    @staticmethod
    def _local_timezone() -> str:
        try:
            from tzlocal import get_localzone_name

            return get_localzone_name() or "UTC"
        except Exception:  # no usable local zone: UTC is the stored times' zone
            return "UTC"

    @staticmethod
    def _connect(psycopg: Any, url: str, timeout: float, sleep: Callable[[float], None], clock: Callable[[], float]) -> Any:
        started, delay = clock(), 1.0
        while True:
            try:
                return psycopg.connect(url, autocommit=True, prepare_threshold=None,
                                       connect_timeout=max(2, min(int(timeout), 15)))
            except psycopg.OperationalError as error:
                remaining = timeout - (clock() - started)
                if not is_transient(error) or remaining <= 0:
                    if is_transient(error):
                        raise ConnectionError(f"Could not connect to the database within {timeout:g} seconds: {error}") from error
                    raise
                wait = min(delay, remaining)
                logger.warning("Database not available yet (%s); retrying in %.0f s.", str(error).splitlines()[0][:120], wait)
                sleep(wait)
                delay = min(delay * 2, 15.0)

    @classmethod
    def from_settings(cls, settings: DataSettings) -> Self:
        password = settings.password.get_secret_value() if settings.password is not None else None
        return cls(connection_url(settings.url, password), settings.connect_timeout, settings.schema_name)

    @property
    def sql_dir(self) -> Traversable:
        return files("episteme.database").joinpath("sql", self.name)

    def _query(self, sql: str, params: Params | None) -> tuple[list[str], list[Row]]:
        """Run a statement and read all its rows; no columns for a statement that gives none."""
        from psycopg import RawCursor

        translated, values = translate(sql, params)
        with RawCursor(self.connection) as cursor:
            cursor.execute(translated, values or None)
            if cursor.description is None:
                return [], []
            columns = [column.name for column in cursor.description]
            return columns, [dict(zip(columns, row)) for row in cursor.fetchall()]

    def execute(self, sql: str, params: Params | None = None) -> None:
        self._query(sql, params)

    def execute_script(self, sql: str) -> None:
        self._query(sql, None)  # without parameters PostgreSQL runs several statements at once

    def execute_many(self, sql: str, rows: Sequence[Params]) -> None:
        if not rows:
            return
        from psycopg import RawCursor

        translated = [translate(sql, row) for row in rows]
        with self.transaction(), RawCursor(self.connection) as cursor:
            cursor.executemany(translated[0][0], [values for _, values in translated])  # sent as one pipeline

    def fetch_all(self, sql: str, params: Params | None = None) -> list[Row]:
        return self._query(sql, params)[1]

    def iterate(self, sql: str, params: Params | None = None, batch_size: int = 500) -> Iterator[Row]:
        # Read in full before the first row is yielded: the caller may run another statement between two rows.
        yield from self._query(sql, params)[1]

    def export_parquet(self, sql: str, path: Path, params: Params | None = None) -> int:
        """Write the rows of a query to a zstd-compressed Parquet file with ``pyarrow``.

        Column types are those of the values (a column without any value is text).
        """
        import pyarrow as pa
        import pyarrow.parquet as pq

        columns, rows = self._query(sql.strip().rstrip(";"), params)
        table = pa.Table.from_pylist(rows) if rows else pa.table({column: pa.array([], type=pa.string()) for column in columns})
        table = table.cast(pa.schema([
            pa.field(field.name, pa.string() if pa.types.is_null(field.type) else field.type) for field in table.schema
        ]))
        pq.write_table(table, path, compression="zstd")
        return table.num_rows

    @contextmanager
    def transaction(self) -> Generator[None]:
        if self._depth:  # already inside one: it is the outer one that commits or rolls back
            yield
            return
        self.connection.execute("BEGIN")
        self._depth = 1
        try:
            yield
        except BaseException:
            self._depth = 0
            self.connection.execute("ROLLBACK")
            raise
        self._depth = 0
        self.connection.execute("COMMIT")

    def close(self) -> None:
        self.connection.close()
