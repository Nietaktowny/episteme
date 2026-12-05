"""Reading the published copy of an Anki collection (``collection.anki2``, a SQLite database), for bronze.

:class:`AnkiSnapshot` copies the file into memory and reads the copy; the original is never written to. Only
collections of schema 18 (Anki 2.1.50 and later) are supported. The current view of the collection and changes to
it belong to AnkiMCP.
"""

import base64
import json
import logging
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from importlib.resources import files
from pathlib import Path

from episteme.anki.models import AnkiDeck, AnkiDeckOptions
from episteme.anki.protobuf import Message

logger = logging.getLogger("episteme")

__all__ = ["AnkiSnapshot", "UnsupportedAnkiSchemaError"]

SUPPORTED_SCHEMA = 18
"""The collection schema Episteme reads (Anki 2.1.50 and later)."""


class UnsupportedAnkiSchemaError(RuntimeError):
    """The collection has a schema Episteme does not read (an Anki older than 2.1.50 wrote it)."""


class _Queries:
    """The reader's SQL, kept in ``sql/*.sql`` and read once."""

    def __init__(self):
        self._location = files("episteme.anki") / "sql"
        self._cache: dict[str, str] = {}

    def __getitem__(self, name: str) -> str:
        if name not in self._cache:
            self._cache[name] = self._location.joinpath(*f"{name}.sql".split("/")).read_text(encoding="utf-8").strip()
        return self._cache[name]


_QUERIES = _Queries()


SUPPORTED_SCHEMA = 18
"""The collection schema Episteme reads (Anki 2.1.50 and later)."""
_EPOCH = datetime(1970, 1, 1)
_DEFAULT_ROLLOVER_HOUR = 4
_NEW_CARD_INSERT_ORDER = {0: "due", 1: "random"}
_NEW_CARD_GATHER_PRIORITY = {
    0: "deck", 1: "lowest_position", 2: "highest_position", 3: "random_notes", 4: "random_cards", 5: "deck_then_random_notes",
}
_NEW_CARD_SORT_ORDER = {
    0: "template", 1: "no_sort", 2: "template_then_random", 3: "random_note_then_template", 4: "random_card",
}
_REVIEW_CARD_ORDER = {
    0: "day", 1: "day_then_deck", 2: "deck_then_day", 3: "intervals_ascending", 4: "intervals_descending",
    5: "ease_ascending", 6: "ease_descending", 7: "retrievability_ascending", 8: "random", 9: "added",
    10: "reverse_added", 11: "retrievability_descending", 12: "relative_overdueness",
}
_REVIEW_MIX = {0: "mix_with_reviews", 1: "after_reviews", 2: "before_reviews"}
_LEECH_ACTION = {0: "suspend", 1: "tag_only"}
_LOCK_PATIENCE_SECONDS = 2.0
"""How long a backup waits for a locked collection before the copy of its files is read instead."""
def _utc(milliseconds: int) -> datetime:
    """A naive UTC datetime from milliseconds since 1970, exactly."""
    return _EPOCH + timedelta(milliseconds=milliseconds)


def _backup(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    """Copy a database into another, giving up if the source stays locked.

    SQLite's backup retries a busy source *forever*, and Anki keeps its collection locked exclusively while it
    runs, so the wait is bounded: after :data:`_LOCK_PATIENCE_SECONDS` of being locked this raises ``database is locked``.
    """
    busy_since: list[float] = []

    def progress(status: int, remaining: int, total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            busy_since.append(time.monotonic())
            if time.monotonic() - busy_since[0] > _LOCK_PATIENCE_SECONDS:
                raise sqlite3.OperationalError("database is locked")
        else:
            busy_since.clear()

    source.backup(target, progress=progress, sleep=0.05)


def _load(path: Path) -> sqlite3.Connection:
    """Copy a collection into memory, consistently, without ever writing to it.

    SQLite's online backup gives a consistent copy even if another program is writing. When Anki holds the file
    exclusively (``database is locked``), the file and its write-ahead log are copied to a temporary folder and
    read there instead; SQLite recovers the log when it opens the copy.
    """
    memory = sqlite3.connect(":memory:")
    try:
        source = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_LOCK_PATIENCE_SECONDS)
        try:
            _backup(source, memory)
        finally:
            source.close()
    except sqlite3.OperationalError as error:
        if "locked" not in str(error).lower():
            memory.close()
            raise
        logger.info("Anki holds the collection locked: reading a copy of its files instead.")
        try:
            with tempfile.TemporaryDirectory(prefix="episteme-anki-") as folder:
                copy = Path(folder) / "collection.anki2"
                shutil.copy2(path, copy)
                wal = path.with_name(path.name + "-wal")
                if wal.is_file():
                    shutil.copy2(wal, copy.with_name(copy.name + "-wal"))
                source = sqlite3.connect(copy)
                try:
                    _backup(source, memory)
                finally:
                    source.close()
        except BaseException:
            memory.close()
            raise
    except BaseException:
        memory.close()
        raise
    return memory


class AnkiSnapshot:
    """A consistent copy of an Anki collection, read in memory.

    Create it with :meth:`open`. It is a context manager: leaving the ``with`` block closes it.

    Attributes:
        schema_version: Schema version of the collection.

    Raises:
        UnsupportedAnkiSchemaError: When created from a collection of an unsupported schema.
    """

    def __init__(self, connection: sqlite3.Connection, timezone: tzinfo | None = None):
        self._connection = connection
        # Anki compares names with its own collation, which the reader never relies on but SQLite wants to know.
        connection.create_collation("unicase", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
        self.timezone: tzinfo = timezone if timezone is not None else (datetime.now().astimezone().tzinfo or UTC)
        tables = {row[0] for row in connection.execute(_QUERIES["tables"])}
        if "col" not in tables:
            raise UnsupportedAnkiSchemaError("The file is not an Anki collection (it has no 'col' table).")
        self._created, self._modified, self.schema_version = connection.execute(_QUERIES["collection"]).fetchone()
        missing = {"decks", "deck_config", "notetypes", "config"} - tables
        if self.schema_version < SUPPORTED_SCHEMA or missing:
            raise UnsupportedAnkiSchemaError(
                f"The collection has schema {self.schema_version}; Episteme reads schema {SUPPORTED_SCHEMA} "
                "(Anki 2.1.50 and later). Open it in a recent Anki once to upgrade it."
            )
        self._config = {key: json.loads(value) for key, value in connection.execute(_QUERIES["config"])}
        self.rollover_hour: int = int(self._config.get("rollover", _DEFAULT_ROLLOVER_HOUR))
        offset = self._config.get("creationOffset")  # minutes west of UTC at the collection's creation
        created_zone = timezone_from_offset(offset) if isinstance(offset, int) else self.timezone
        self.created_date: date = datetime.fromtimestamp(self._created, created_zone).date()

    @classmethod
    def open(cls, path: Path | str, timezone: tzinfo | None = None) -> "AnkiSnapshot":
        """Copy the collection file at ``path`` and read the copy.

        Args:
            path: The ``collection.anki2`` file.
            timezone: Time zone that decides which day a review belongs to; this machine's by default.

        Raises:
            UnsupportedAnkiSchemaError: If the collection is older than schema 18.
            sqlite3.DatabaseError: If the file is not a SQLite database.
        """
        connection = _load(Path(path))
        try:
            return cls(connection, timezone)
        except BaseException:
            connection.close()
            raise

    def decks(self) -> list[AnkiDeck]:
        """Every deck, with the options preset and limits it uses. Descriptions are not read."""
        decks = []
        for deck_id, name, kind in self._connection.execute(_QUERIES["decks"]):
            container = Message.parse(kind)
            normal = container.message(1)
            name = name.replace("\x1f", "::")
            decks.append(AnkiDeck(
                deck_id=deck_id,
                name=name,
                parent_name=name.rpartition("::")[0] or None,
                is_filtered=normal is None and container.message(2) is not None,
                options_id=normal.uint(1) if normal is not None else None,
                new_limit=normal.maybe_uint(7) if normal is not None else None,
                review_limit=normal.maybe_uint(6) if normal is not None else None,
                desired_retention=(normal.maybe_float32(10) or None) if normal is not None else None,
            ))
        return decks

    def deck_options(self) -> list[AnkiDeckOptions]:
        """Every options preset."""
        presets = []
        for options_id, name, modified, blob in self._connection.execute(_QUERIES["deck_options"]):
            config = Message.parse(blob)
            fsrs = next(
                ((version, params) for version, field in ((6, 6), (5, 5), (4, 3)) if (params := config.float32s(field))),
                (None, []),
            )
            presets.append(AnkiDeckOptions(
                options_id=options_id,
                name=name,
                modified_at=_utc(modified * 1000),
                new_per_day=config.uint(9),
                reviews_per_day=config.uint(10),
                new_per_day_minimum=config.uint(35),
                learn_steps_minutes=config.float32s(1),
                relearn_steps_minutes=config.float32s(2),
                graduating_interval_good_days=config.uint(18),
                graduating_interval_easy_days=config.uint(19),
                initial_ease_percent=round(config.float32(11) * 100),
                easy_multiplier=config.float32(12),
                hard_multiplier=config.float32(13),
                lapse_multiplier=config.float32(14),
                interval_multiplier=config.float32(15),
                maximum_interval_days=config.uint(16),
                minimum_lapse_interval_days=config.uint(17),
                leech_threshold=config.uint(22),
                leech_action=_LEECH_ACTION.get(config.uint(21), str(config.uint(21))),
                bury_new=config.boolean(27),
                bury_reviews=config.boolean(28),
                bury_interday_learning=config.boolean(29),
                new_card_insert_order=_NEW_CARD_INSERT_ORDER.get(config.uint(20), str(config.uint(20))),
                new_card_gather_priority=_NEW_CARD_GATHER_PRIORITY.get(config.uint(34), str(config.uint(34))),
                new_card_sort_order=_NEW_CARD_SORT_ORDER.get(config.uint(32), str(config.uint(32))),
                review_order=_REVIEW_CARD_ORDER.get(config.uint(33), str(config.uint(33))),
                new_mix=_REVIEW_MIX.get(config.uint(30), str(config.uint(30))),
                interday_learning_mix=_REVIEW_MIX.get(config.uint(31), str(config.uint(31))),
                desired_retention=config.float32(37) or None,
                historical_retention=config.float32(40) or None,
                fsrs_params=fsrs[1],
                fsrs_params_version=fsrs[0],
                easy_days_percentages=config.float32s(4),
                ignore_revlogs_before=config.string(46) or None,
            ))
        return presets

    def source_records(self) -> Iterator[tuple[str, str, dict]]:
        """Yield ``(entity, natural key, payload)`` for everything bronze keeps, with the source's names and values.

        A note includes its text (``flds``, fields separated by U+001F), and a note type its fields, card templates
        and styling, so that bronze can reproduce cards. Blobs of settings are kept raw (base64) and decoded.
        """
        decoded = {
            "deck": {str(deck.deck_id): deck.model_dump(mode="json") for deck in self.decks()},
            "deck_options": {str(item.options_id): item.model_dump(mode="json") for item in self.deck_options()},
        }
        fields, templates = self._note_type_parts("field"), self._note_type_parts("template")
        for entity in ("review", "card", "note", "note_type", "deck", "deck_options"):
            for payload in self._source_rows(entity):
                if entity == "note_type":
                    config = Message.parse(base64.b64decode(payload["config_b64"]))
                    payload["decoded"] = {"kind": config.uint(1), "sort_field": config.uint(2), "css": config.string(3)}
                    payload["fields"] = fields.get(payload["id"], [])
                    payload["templates"] = templates.get(payload["id"], [])
                    for template in payload["templates"]:
                        config = Message.parse(base64.b64decode(template["config_b64"]))
                        template["decoded"] = {"question": config.string(1), "answer": config.string(2)}
                key = str(payload["id"])
                if entity in decoded:
                    payload["decoded"] = decoded[entity].get(key)
                yield entity, key, payload
        yield "collection", "collection", {
            "crt": self._created, "mod": self._modified, "ver": self.schema_version, "config": self._config,
        }

    def _source_rows(self, name: str) -> Iterator[dict]:
        cursor = self._connection.execute(_QUERIES[f"bronze/{name}"])
        columns = [column[0] for column in cursor.description]
        for row in cursor:
            payload: dict = {}
            for column, value in zip(columns, row):
                if isinstance(value, bytes):
                    payload[f"{column}_b64"] = base64.b64encode(value).decode("ascii")
                else:
                    payload[column] = value
            yield payload

    def _note_type_parts(self, name: str) -> dict[int, list[dict]]:
        parts: dict[int, list[dict]] = {}
        for row in self._source_rows(name):
            parts.setdefault(row.pop("ntid"), []).append(row)
        return parts

    def close(self) -> None:
        """Close the snapshot, freeing the copy."""
        self._connection.close()

    def __enter__(self) -> "AnkiSnapshot":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def timezone_from_offset(minutes_west: int) -> timezone:
    """A fixed time zone from the offset Anki records: minutes *west* of UTC (``-120`` is UTC+2).

    Examples:
        >>> timezone_from_offset(-120).utcoffset(None)
        datetime.timedelta(seconds=7200)
    """
    return timezone(timedelta(minutes=-minutes_west))
