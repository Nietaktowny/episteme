"""The bronze layer, on PostgreSQL."""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from anki_collection import SECRET, sample_collection, text, uint
from test_atlas import NOW
from test_atlas import job as atlas_job  # noqa: F401
from test_atlas import restored_environment, vault  # noqa: F401
from typer.testing import CliRunner

from episteme import bronze
from episteme.anki import AnkiSnapshot
from episteme.cli import build_app
from episteme.database import Database
from episteme.settings import DataSettings

START = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture
def database(postgres_url):
    with Database(DataSettings(engine="postgres", url=postgres_url)) as database:
        yield database


def take(database, notes: dict[str, bytes], days: int = 0, tmp_path=None):
    """Load a vault of ``notes``, published ``days`` after the start."""
    root = tmp_path / f"vault-{days}-{len(notes)}-{hashlib.sha256(repr(sorted(notes.items())).encode()).hexdigest()[:8]}"
    files = {}
    for path, data in notes.items():
        target = root.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        files[path] = {"sha256": bronze.sha256(data), "mtimeMs": 1_750_000_000_000}
    stamp = START + timedelta(days=days)
    source = bronze.Input("obsidian", bronze.vault_digest(files), stamp)
    return bronze.load(database.engine, source, bronze.vault_records(root, files), stamp)


def count(database, table: str) -> int:
    return database.engine.fetch_one(f"SELECT count(*) AS n FROM bronze.{table}")["n"]


def state(database, ingestion: int) -> dict[tuple[str, str], dict]:
    rows = database.engine.fetch_all("SELECT * FROM bronze.state_at('obsidian', $id)", {"id": ingestion})
    return {(row["entity"], row["natural_key"]): json.loads(row["payload"]) for row in rows}


def rebuilt(database, ingestion: int) -> dict[str, bytes]:
    """The files of the vault as they were, from bronze alone."""
    bodies = {row["content_hash"]: row["body"] for row in database.engine.fetch_all("SELECT * FROM bronze.content")}
    return {key: (payload["head"] + bodies[payload["body_hash"]]).encode()
            for (entity, key), payload in state(database, ingestion).items() if entity == "note"}


ORIGINAL = {
    "a.md": "---\ntype: evergreen\ncreated: 2026-01-02\n---\nZażółć\r\n- [ ] one 🆔 t1\n```\n- [ ] sample 🆔 no\n```\n".encode(),
    "dir/b.md": "- [x] two 🆔 t1 ✅ 2026-01-03\n- [ ] without an id".encode(),
    "99_Templates/t.md": b"---\ntype: evergreen\n---\n{{title}}",
    "empty.md": b"",
}


def test_the_vault_is_reproduced_exactly_after_changes(database, tmp_path):
    first = take(database, ORIGINAL, 0, tmp_path)
    changed = {**ORIGINAL, "a.md": b"---\ntype: source\n---\nnew", "c.md": b"added"}
    del changed["empty.md"]
    second = take(database, changed, 1, tmp_path)
    third = take(database, ORIGINAL, 2, tmp_path)
    assert rebuilt(database, first.ingestion_id) == ORIGINAL
    assert rebuilt(database, second.ingestion_id) == changed
    assert rebuilt(database, third.ingestion_id) == ORIGINAL
    assert {key for entity, key in state(database, first.ingestion_id) if entity == "task"} == {"t1", "t1#2"}
    assert second.counts["note"] == {"seen": 4, "before": 4, "added": 1, "changed": 1, "deleted": 1}
    assert database.engine.fetch_one(
        "SELECT count(*) AS n FROM bronze.record WHERE is_deleted AND natural_key = 'empty.md'")["n"] == 1


def test_the_same_input_adds_no_records_and_a_property_edit_no_body(database, tmp_path):
    take(database, ORIGINAL, 0, tmp_path)
    records, bodies = count(database, "record"), count(database, "content")
    again = take(database, ORIGINAL, 1, tmp_path)
    assert (again.status, again.changed, count(database, "record"), count(database, "ingestion")) == ("accepted", 0, records, 2)
    edited = {**ORIGINAL, "99_Templates/t.md": b"---\ntype: source\n---\n{{title}}"}
    assert take(database, edited, 2, tmp_path).changed == 1
    assert count(database, "content") == bodies


def test_an_older_or_conflicting_input_is_refused(database, tmp_path):
    take(database, ORIGINAL, 1, tmp_path)
    for days in (0, 1):
        with pytest.raises(bronze.Refused):
            take(database, {"a.md": b"other"}, days, tmp_path)
    assert count(database, "ingestion") == 1


def test_a_mass_deletion_is_quarantined_until_released(database, tmp_path):
    many = {f"{n}.md": f"note {n}".encode() for n in range(100)}
    first = take(database, many, 0, tmp_path)
    few = dict(list(many.items())[:50])
    with pytest.raises(bronze.Quarantined, match="note: 50 of 100"):
        take(database, few, 1, tmp_path)
    held = database.engine.fetch_one("SELECT max(ingestion_id) AS id FROM bronze.ingestion")["id"]
    assert rebuilt(database, held) == many  # ignored
    records = count(database, "record")
    with pytest.raises(bronze.Refused, match="quarantined"):
        take(database, few, 2, tmp_path)
    assert count(database, "record") == records
    assert bronze.release(database.engine, held) == "obsidian"
    assert rebuilt(database, held) == few and rebuilt(database, first.ingestion_id) == many
    assert take(database, few, 3, tmp_path).changed == 0
    with pytest.raises(bronze.BronzeError):
        bronze.release(database.engine, held)


def test_a_quarantine_cannot_be_released_after_a_later_input(database, tmp_path):
    many = {f"{n}.md": b"x" for n in range(100)}
    take(database, many, 0, tmp_path)
    with pytest.raises(bronze.Quarantined):
        take(database, {"0.md": b"x"}, 1, tmp_path)
    held = database.engine.fetch_one("SELECT max(ingestion_id) AS id FROM bronze.ingestion")["id"]
    take(database, {**many, "new.md": b"y"}, 2, tmp_path)
    with pytest.raises(psycopg.errors.RaiseException, match="later input"):
        bronze.release(database.engine, held)


@pytest.mark.parametrize("statement", [
    "UPDATE bronze.record SET payload_version = 2", "DELETE FROM bronze.record", "TRUNCATE bronze.record",
    "UPDATE bronze.content SET body = ''", "DELETE FROM bronze.content", "TRUNCATE bronze.content",
    "DELETE FROM bronze.ingestion", "UPDATE bronze.ingestion SET status_reason = 'x'",
    "UPDATE bronze.ingestion SET status = 'failed', status_reason = 'x'",
    """INSERT INTO bronze.record SELECT source_system, 'note', 'z', ingestion_id, 1, true, NULL, NULL
       FROM bronze.ingestion WHERE status = 'failed'""",
])
def test_history_cannot_be_rewritten(database, tmp_path, statement):
    take(database, ORIGINAL, 0, tmp_path)
    bronze.record_failure(database.engine, "obsidian", START, RuntimeError("secret text"))
    with pytest.raises(psycopg.errors.RaiseException):
        database.engine.execute(statement)
    assert database.engine.fetch_one(
        "SELECT status_reason FROM bronze.ingestion WHERE status = 'failed'")["status_reason"] == "RuntimeError"


def test_anki_is_kept_with_its_card_text_apart_from_the_records(database, tmp_path):
    path = sample_collection(tmp_path / "source.anki2")
    with sqlite3.connect(path) as db:
        db.create_collation("unicase", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
        db.execute("INSERT INTO fields VALUES (1, 0, 'Front', x''), (1, 1, 'Back', x'')")
        db.execute("UPDATE notetypes SET config = ? WHERE id = 1", (uint(2, 1) + text(3, ".card {}"),))
        db.execute("INSERT INTO templates VALUES (1, 0, 'Card 1', 0, 7, ?)", (text(1, "{{Front}}") + text(2, "{{Back}}"),))
    source = bronze.Input("anki", bronze.sha256(path.read_bytes()), START)
    with AnkiSnapshot.open(path) as snapshot:
        loaded = bronze.load(database.engine, source, bronze.anki_records(snapshot), START)
    assert set(loaded.counts) == {"review", "card", "note", "note_type", "deck", "deck_options", "collection"}
    with sqlite3.connect(path) as db:
        for entity, table in (("review", "revlog"), ("card", "cards"), ("note", "notes")):
            assert loaded.counts[entity]["added"] == db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        texts = dict(db.execute("SELECT id, flds FROM notes"))
    stored = database.engine.fetch_all(
        """SELECT r.natural_key, c.body FROM bronze.record r JOIN bronze.content c ON c.content_hash = r.payload->>'body_hash'
           WHERE r.entity = 'note'""")
    assert {int(row["natural_key"]): row["body"] for row in stored} == texts
    note_type = json.loads(database.engine.fetch_one(
        "SELECT payload FROM bronze.record WHERE entity = 'note_type' AND natural_key = '1'")["payload"])
    assert note_type["decoded"] == {"kind": 0, "sort_field": 1, "css": ".card {}"}
    assert [field["name"] for field in note_type["fields"]] == ["Front", "Back"]
    assert note_type["templates"][0]["decoded"] == {"question": "{{Front}}", "answer": "{{Back}}"}
    assert "usn" not in note_type["templates"][0]
    everything = database.engine.fetch_one("SELECT string_agg(payload::text, ' ') AS text FROM bronze.record")["text"]
    assert texts and SECRET not in everything  # the text is only in bronze.content
    keys = database.engine.fetch_one(
        "SELECT payload FROM bronze.record WHERE entity = 'note' LIMIT 1")["payload"]
    assert set(json.loads(keys)) == {"id", "guid", "mid", "mod", "tags", "flags", "body_hash", "lossy"}
    with sqlite3.connect(path) as db:
        db.execute("UPDATE revlog SET ease = 1 WHERE id = (SELECT min(id) FROM revlog)")
        db.execute("UPDATE cards SET usn = usn + 1")  # sync bookkeeping is not a change
        db.execute("UPDATE notes SET usn = usn + 1")
    source = bronze.Input("anki", bronze.sha256(path.read_bytes()), START + timedelta(days=1))
    with AnkiSnapshot.open(path) as snapshot:
        assert bronze.load(database.engine, source, bronze.anki_records(snapshot), START).changed == 1


def test_the_command_line_lists_ingestions(database, tmp_path, monkeypatch):
    take(database, ORIGINAL, 0, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA__ENGINE", "postgres")
    monkeypatch.setenv("DATA__URL", database.settings.url)
    result = CliRunner().invoke(build_app(), ["--json", "bronze", "ingestions"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)[0]["status"] == "accepted"
    assert CliRunner().invoke(build_app(), ["bronze", "release", "1"]).exit_code != 0


@pytest.mark.parametrize("atlas_job", ["postgres"], indirect=True)
def test_the_sync_job_loads_bronze_and_a_broken_collection_does_not_stop_the_vault(atlas_job):  # noqa: F811
    assert atlas_job("sync") == 0 and atlas_job("sync") == 0
    with atlas_job.database() as database:
        rows = database.engine.fetch_all(
            "SELECT source_system, status, entity_counts::text AS counts FROM bronze.ingestion ORDER BY ingestion_id")
        assert [(row["source_system"], row["status"]) for row in rows] == [("obsidian", "accepted"), ("anki", "accepted")] * 2
        assert [row["counts"] for row in rows[2:]] == ["{}", "{}"]
    atlas_job.buckets.publish_vault(vault(6), updated=NOW + timedelta(seconds=1))
    del atlas_job.buckets.objects["anki", "collection.anki2"]
    assert atlas_job("sync") == 1
    with atlas_job.database() as database:
        latest = database.engine.fetch_all(
            "SELECT source_system, status FROM bronze.ingestion ORDER BY ingestion_id DESC LIMIT 2")
        assert latest == [{"source_system": "anki", "status": "failed"}, {"source_system": "obsidian", "status": "accepted"}]
