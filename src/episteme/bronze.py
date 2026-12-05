"""The bronze layer: every verified input of a source system, and every record that changed, kept as it was.

PostgreSQL only. See ``docs/bronze.md``. Records are append-only: an unchanged input adds an ingestion and
nothing else, a change adds a record, a disappearance adds a record marked deleted. The state of a source after
any ingestion can be read back with ``bronze.state_at``.
"""

import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from episteme.anki import AnkiSnapshot
from episteme.database._postgres import PostgresEngine
from episteme.obsidian import _FrontmatterLoader, split_frontmatter
from episteme.obsidian.tasks import Task, iter_numbered_task_lines

#: Version of the payloads of each source system. Raise it when the shape of a payload changes.
PAYLOAD_VERSIONS = {"obsidian": 1, "anki": 2}

#: An input is quarantined when an entity would lose at least this many records and more than this share of them.
QUARANTINE_AT_LEAST = 25
QUARANTINE_SHARE = 0.2

_TASK_FIELDS = {
    "id", "content", "state", "status_symbol", "priority", "created", "start_date", "scheduled_date", "due_date",
    "done_date", "cancelled_date", "recurring", "on_completion", "depends_on",
}


@dataclass(frozen=True)
class Record:
    """One source record. ``body`` is the text of a note (vault or Anki), stored once in ``bronze.content``."""

    entity: str
    key: str
    payload: dict[str, Any]
    body: str | None = None


@dataclass(frozen=True)
class Input:
    """What identifies a fetched copy: its source system, digest and publication time."""

    source: str
    digest: str
    published_at: datetime


@dataclass(frozen=True)
class Loaded:
    ingestion_id: int
    status: str
    counts: dict[str, dict[str, int]]

    @property
    def changed(self) -> int:
        return sum(c["added"] + c["changed"] + c["deleted"] for c in self.counts.values())


class BronzeError(RuntimeError):
    """An input was not accepted into bronze."""


class Quarantined(BronzeError):
    """The input was stored but is ignored until it is released."""


class Refused(BronzeError):
    """The input was not stored: it is older than, or conflicts with, what was accepted, or is already quarantined."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(payload: Mapping[str, Any]) -> str:
    r"""The one JSON text of a payload, from which its hash is taken.

    Examples:
        >>> canonical({"b": 1, "a": "ż"})
        '{"a":"ż","b":1}'
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _storable(value: Any) -> Any:
    """A value PostgreSQL's ``jsonb`` can hold: keys and dates as text, no NUL, no lone surrogate, no NaN."""
    if isinstance(value, str):
        return value.replace("\0", "�").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, Mapping):
        return {_storable(str(key)): _storable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_storable(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return _storable(str(value))


def note_record(path: str, data: bytes, mtime_ms: int) -> tuple[Record, list[tuple[int, Task]]]:
    r"""The record of one note, and its tasks with their line numbers.

    ``payload["head"]`` is everything before the body (the frontmatter with its fences), so that head and body
    together give back the file. A file that is not UTF-8, or holds NUL, cannot be kept exactly: it is marked
    ``lossy``.

    Examples:
        >>> record, tasks = note_record("a.md", "---\ntype: x\n---\nText\n- [ ] do 🆔 t1".encode(), 0)
        >>> record.payload["head"] + record.body == "---\ntype: x\n---\nText\n- [ ] do 🆔 t1"
        True
        >>> record.payload["frontmatter"], record.payload["lossy"], [task.id for _, task in tasks]
        ({'type': 'x'}, False, ['t1'])
    """
    try:
        text, lossy = data.decode("utf-8"), False
    except UnicodeDecodeError:
        text, lossy = data.decode("utf-8", "replace"), True
    if "\0" in text:
        text, lossy = text.replace("\0", "�"), True
    yaml_text, body = split_frontmatter(text)
    frontmatter, error = None, None
    try:
        parsed = yaml.load(yaml_text, Loader=_FrontmatterLoader) if yaml_text else None
        if parsed is None or isinstance(parsed, dict):
            frontmatter = _storable(parsed or {})
        else:
            error = "The frontmatter is not a set of properties."
    except (yaml.YAMLError, ValueError, RecursionError) as problem:
        error = type(problem).__name__
    body_hash = sha256(body.encode("utf-8"))
    payload = {
        "path": path,
        "size": len(data),
        "mtime": datetime.fromtimestamp(mtime_ms / 1000, UTC).isoformat(),
        "sha256": sha256(data),
        "body_hash": body_hash,
        "head": text[: len(text) - len(body)],
        "frontmatter": frontmatter,
        "frontmatter_error": error,
        "lossy": lossy,
    }
    first_line = text.count("\n", 0, len(text) - len(body)) + 1
    tasks = []
    for number, line in iter_numbered_task_lines(body, first_line):
        task = Task.from_markdown(line, path, number)
        if task is not None and task.id_saved:
            tasks.append((number, task))
    return Record("note", path, payload, body), tasks


def vault_records(root: Path, files: Mapping[str, Mapping[str, Any]]) -> Iterator[Record]:
    """The notes of a downloaded vault and their tasks. ``files`` is the manifest's inventory."""
    seen: dict[str, int] = {}
    for path in sorted(key for key in files if key.lower().endswith(".md")):
        data = root.joinpath(*path.split("/")).read_bytes()
        record, tasks = note_record(path, data, int(files[path]["mtimeMs"]))
        yield record
        for _, task in tasks:
            seen[task.id] = seen.get(task.id, 0) + 1
            key = task.id if seen[task.id] == 1 else f"{task.id}#{seen[task.id]}"
            # The line number is left out: it moves with every line added above the task.
            payload = {"note_path": path, "raw": task.source, **task.model_dump(mode="json", include=_TASK_FIELDS)}
            yield Record("task", key, _storable(payload))


def vault_digest(files: Mapping[str, Mapping[str, Any]]) -> str:
    """The identity of a vault publication: its notes, their checksums and times (not when it was published)."""
    inventory = sorted(
        (path, entry["sha256"], int(entry["mtimeMs"])) for path, entry in files.items() if path.lower().endswith(".md")
    )
    return sha256(json.dumps(inventory, ensure_ascii=False).encode("utf-8", "surrogatepass"))


def anki_records(snapshot: AnkiSnapshot) -> Iterator[Record]:
    for entity, key, payload in snapshot.source_records():
        body = None
        if entity == "note":
            text = payload.pop("flds")
            body = text.replace("\0", "\ufffd")  # PostgreSQL holds no NUL
            payload["body_hash"] = sha256(body.encode("utf-8"))
            payload["lossy"] = body != text
        yield Record(entity, key, _storable(payload), body)


def producer() -> str:
    """The Episteme version that took an input in."""
    try:
        return f"episteme {version('episteme')}"
    except PackageNotFoundError:  # running from a checkout that is not installed
        return "episteme unknown"


_LAST_ACCEPTED = """SELECT * FROM bronze.ingestion
    WHERE source_system = $source AND status = 'accepted' ORDER BY ingestion_id DESC LIMIT 1"""


def load(engine: PostgresEngine, source: Input, records: Iterable[Record], observed_at: datetime) -> Loaded:
    """Take one verified input into bronze, in one transaction.

    ``records`` is read only if the input differs from the last accepted one.

    Raises:
        Refused: If the input is older than or conflicts with the last accepted one, or is already quarantined.
        Quarantined: If it was stored but would delete too much. The ingestion is committed.
    """
    version = PAYLOAD_VERSIONS[source.source]
    with engine.transaction():
        engine.execute("SELECT pg_advisory_xact_lock(hashtextextended('bronze:' || $source, 0))",
                       {"source": source.source})
        last = engine.fetch_one(_LAST_ACCEPTED, {"source": source.source})
        if last and (source.published_at < last["published_at"]
                     or (source.published_at == last["published_at"] and source.digest != last["input_digest"])):
            raise Refused("The input is older than, or conflicts with, the last accepted publication.")
        if last and last["input_digest"] == source.digest and last["payload_version"] == version:
            return Loaded(_add_ingestion(engine, source, observed_at, "accepted"), "accepted", {})
        held = engine.fetch_one(
            """SELECT ingestion_id FROM bronze.ingestion
               WHERE source_system = $source AND status = 'quarantined' AND input_digest = $digest
                 AND payload_version = $version AND ingestion_id > $after""",
            {"source": source.source, "digest": source.digest, "version": version,
             "after": last["ingestion_id"] if last else 0},
        )
        if held:
            raise Refused(f"The same input is quarantined as ingestion {held['ingestion_id']}.")
        _stage(engine, records)
        counts = _compare(engine, source.source, last["ingestion_id"] if last else 0)
        losses = [
            f"{entity}: {c['deleted']} of {c['before']}" for entity, c in counts.items()
            if c["deleted"] >= QUARANTINE_AT_LEAST and c["deleted"] > c["before"] * QUARANTINE_SHARE
        ]
        status = "quarantined" if losses else "accepted"
        reason = f"Would delete too much ({'; '.join(losses)})." if losses else None
        ingestion = _add_ingestion(engine, source, observed_at, status, reason, counts)
        _store(engine, source.source, ingestion, version)
    if losses:
        raise Quarantined(f"Ingestion {ingestion} of {source.source} is quarantined. {reason}")
    return Loaded(ingestion, status, counts)


def _add_ingestion(engine: PostgresEngine, source: Input, observed_at: datetime, status: str,
                   reason: str | None = None, counts: dict | None = None) -> int:
    return engine.fetch_one(
        """INSERT INTO bronze.ingestion (source_system, input_digest, published_at, observed_at, producer,
               payload_version, status, status_reason, entity_counts)
           VALUES ($source, $digest, $published, $observed, $producer, $version, $status, $reason, $counts::jsonb)
           RETURNING ingestion_id""",
        {"source": source.source, "digest": source.digest, "published": source.published_at, "observed": observed_at,
         "producer": producer(), "version": PAYLOAD_VERSIONS[source.source], "status": status, "reason": reason,
         "counts": json.dumps(counts or {})},
    )["ingestion_id"]


def _stage(engine: PostgresEngine, records: Iterable[Record]) -> None:
    engine.execute("""CREATE TEMP TABLE bronze_input (
        entity text, natural_key text, content_hash text NOT NULL, payload jsonb NOT NULL,
        PRIMARY KEY (entity, natural_key)) ON COMMIT DROP""")
    engine.execute("CREATE TEMP TABLE bronze_bodies (content_hash text, body text, size_bytes integer) ON COMMIT DROP")
    bodies: dict[str, str] = {}
    with engine.connection.cursor() as cursor, cursor.copy(
        "COPY bronze_input (entity, natural_key, content_hash, payload) FROM STDIN"
    ) as copy:
        for record in records:
            text = canonical(record.payload)
            copy.write_row((record.entity, record.key, sha256(text.encode("utf-8")), text))
            if record.body is not None:
                bodies[record.payload["body_hash"]] = record.body
    with engine.connection.cursor() as cursor, cursor.copy(
        "COPY bronze_bodies (content_hash, body, size_bytes) FROM STDIN"
    ) as copy:
        for content_hash, body in bodies.items():
            copy.write_row((content_hash, body, len(body.encode("utf-8"))))
    engine.execute("ANALYZE bronze_input")


def _compare(engine: PostgresEngine, source: str, after_ingestion: int) -> dict[str, dict[str, int]]:
    """Compare the staged input with the current state; fill ``bronze_delta`` and count per entity."""
    # The same state as bronze.state_at, without carrying the payloads through the sort.
    engine.execute(f"""CREATE TEMP TABLE bronze_current ON COMMIT DROP AS
        SELECT entity, natural_key, content_hash FROM (
            SELECT DISTINCT ON (r.entity, r.natural_key) r.entity, r.natural_key, r.content_hash, r.is_deleted
            FROM bronze.record r JOIN bronze.ingestion i USING (ingestion_id, source_system)
            WHERE r.source_system = $source AND i.status = 'accepted' AND r.ingestion_id <= {int(after_ingestion)}
            ORDER BY r.entity, r.natural_key, r.ingestion_id DESC
        ) latest WHERE NOT is_deleted""", {"source": source})
    engine.execute("ANALYZE bronze_current")
    engine.execute("""CREATE TEMP TABLE bronze_delta ON COMMIT DROP AS
        SELECT COALESCE(n.entity, c.entity) AS entity, COALESCE(n.natural_key, c.natural_key) AS natural_key,
               n.content_hash, n.payload,
               CASE WHEN c.natural_key IS NULL THEN 'added' WHEN n.natural_key IS NULL THEN 'deleted'
                    ELSE 'changed' END AS change
        FROM bronze_input n FULL JOIN bronze_current c ON c.entity = n.entity AND c.natural_key = n.natural_key
        WHERE n.content_hash IS DISTINCT FROM c.content_hash""")
    rows = engine.fetch_all("""
        WITH seen AS (SELECT entity, count(*) AS seen FROM bronze_input GROUP BY entity),
             had AS (SELECT entity, count(*) AS before FROM bronze_current GROUP BY entity),
             delta AS (SELECT entity,
                 count(*) FILTER (WHERE change = 'added') AS added,
                 count(*) FILTER (WHERE change = 'changed') AS changed,
                 count(*) FILTER (WHERE change = 'deleted') AS deleted
                 FROM bronze_delta GROUP BY entity)
        SELECT entity, COALESCE(seen, 0) AS seen, COALESCE(before, 0) AS before, COALESCE(added, 0) AS added,
               COALESCE(changed, 0) AS changed, COALESCE(deleted, 0) AS deleted
        FROM seen FULL JOIN had USING (entity) FULL JOIN delta USING (entity) ORDER BY entity""")
    return {row.pop("entity"): row for row in rows}


def _store(engine: PostgresEngine, source: str, ingestion: int, version: int) -> None:
    engine.execute("""INSERT INTO bronze.content (content_hash, body, size_bytes)
        SELECT content_hash, body, size_bytes FROM bronze_bodies
        WHERE content_hash IN (SELECT payload->>'body_hash' FROM bronze_delta WHERE entity = 'note')
        ON CONFLICT (content_hash) DO NOTHING""")
    engine.execute(
        """INSERT INTO bronze.record (source_system, entity, natural_key, ingestion_id, payload_version,
               is_deleted, content_hash, payload)
           SELECT $source, entity, natural_key, $ingestion, $version, change = 'deleted', content_hash, payload
           FROM bronze_delta""",
        {"source": source, "ingestion": ingestion, "version": version},
    )


def record_failure(engine: PostgresEngine, source: str, observed_at: datetime, error: Exception,
                   fetched: Input | None = None) -> None:
    """Note an input that could not be taken. Only Episteme's own reasons are written: others may quote data."""
    engine.execute(
        """INSERT INTO bronze.ingestion (source_system, input_digest, published_at, observed_at, producer,
               payload_version, status, status_reason)
           VALUES ($source, $digest, $published, $observed, $producer, $version, 'failed', $reason)""",
        {"source": source, "digest": fetched.digest if fetched else None,
         "published": fetched.published_at if fetched else None, "observed": observed_at, "producer": producer(),
         "version": PAYLOAD_VERSIONS[source],
         "reason": str(error) if isinstance(error, BronzeError) else type(error).__name__},
    )


def release(engine: PostgresEngine, ingestion_id: int) -> str:
    """Accept a quarantined ingestion after all. Returns its source system.

    Raises:
        BronzeError: If there is no such quarantined ingestion.
        Exception: The database's error, if a later input of the source was accepted since.
    """
    row = engine.fetch_one(
        """UPDATE bronze.ingestion SET status = 'accepted'
           WHERE ingestion_id = $id AND status = 'quarantined' RETURNING source_system""",
        {"id": ingestion_id},
    )
    if not row:
        raise BronzeError(f"There is no quarantined ingestion {ingestion_id}.")
    return row["source_system"]


def ingestions(engine: PostgresEngine, limit: int = 20) -> list[dict[str, Any]]:
    """The latest ingestions, newest first."""
    rows = engine.fetch_all(
        """SELECT ingestion_id, source_system, status, observed_at, published_at, status_reason, entity_counts
           FROM bronze.ingestion ORDER BY ingestion_id DESC LIMIT $limit""",
        {"limit": limit},
    )
    return [{**row, "entity_counts": json.loads(row["entity_counts"])} for row in rows]
