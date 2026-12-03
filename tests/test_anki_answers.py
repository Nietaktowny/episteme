"""End-to-end tests for the PostgreSQL daily answers publication."""
import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from anki_collection import local_ms, sample_collection
from test_atlas import job as atlas_job  # noqa: F401
from test_atlas import restored_environment  # noqa: F401
from test_postgres import LATEST_SCHEMA, hand_over_to_flyway
from typer.testing import CliRunner

from episteme import anki_answers as answers
from episteme.cli import build_app
from episteme.database import Database
from episteme.database._postgres import PostgresEngine
from episteme.database.migrations import Migrations
from episteme.models.events import Event
from episteme.settings import DataSettings

START = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture
def database(postgres_url):
    with Database(DataSettings(engine="postgres", url=postgres_url)) as database:
        yield database


def publish(database, path, days=0):
    stamp = START + timedelta(days=days)
    publication = answers.Publication("collection", hashlib.sha256(path.read_bytes()).hexdigest(), stamp)
    return answers.publish_copy(database.engine, path, publication, stamp)


def test_replay_correction_and_withdrawal(database, tmp_path):
    path = sample_collection(tmp_path / "source.anki2")
    first = publish(database, path)
    replay = publish(database, path)
    engine = database.engine
    assert engine.fetch_one("SELECT count(*) AS n FROM anki_review_revisions")["n"] == 9
    assert not engine.fetch_one("SELECT count(*) AS n FROM anki_answers_daily_versions_v1 WHERE run_id = $id",
                                {"id": replay})["n"]
    with sqlite3.connect(path) as source:
        source.execute("UPDATE revlog SET type = 4 WHERE id = ?", (local_ms(2023, 3, 9, 10),))
        source.execute("UPDATE revlog SET id = ? WHERE id = ?", (local_ms(2023, 3, 14, 12), local_ms(2023, 3, 15, 14)))
    second = publish(database, path, 1)
    result = answers.read_answers(database.settings, date(2023, 3, 8), date(2023, 3, 15))
    assert [(row["answers"], row["coverage"]) for row in result["days"]] == [
        (None, "missing"), (1, "partial"), (1, "covered"), (1, "covered"),
        (2, "covered"), (0, "covered"), (1, "covered"), (1, "covered"),
    ]
    assert result["status"]["run_id"] == second
    assert result["status"]["upstream_freshness"] == "unknown"
    assert result["status"]["rollover"] == 4
    assert engine.fetch_all(
        """SELECT answers FROM anki_answers_daily_at_v1($run)
           WHERE day IN ('2023-03-09', '2023-03-14', '2023-03-15') ORDER BY day""", {"run": first}
    ) == [{"answers": 2}, {"answers": 0}, {"answers": 2}]
    assert engine.fetch_one("SELECT count(*) AS n FROM anki_review_revisions WHERE until_run = $run",
                            {"run": second})["n"] == 2


def test_rejected_input_and_interrupted_materialization_keep_the_last_output(database, tmp_path, monkeypatch):
    path = sample_collection(tmp_path / "source.anki2")
    first = publish(database, path)
    with sqlite3.connect(path) as source:
        source.execute("DELETE FROM revlog")
    with pytest.raises(answers.InvalidPublication, match="withdraw"):
        publish(database, path, 1)
    path = sample_collection(tmp_path / "next.anki2")
    with sqlite3.connect(path) as source:
        source.execute("UPDATE revlog SET type = 4 WHERE id = (SELECT min(id) FROM revlog)")
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise RuntimeError("interrupted")

        patch.setattr(answers, "_materialize", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            publish(database, path, 1)
    engine = database.engine
    assert engine.fetch_one("SELECT run_id FROM anki_answers_status_v1")["run_id"] == first
    assert engine.fetch_one("SELECT count(*) AS n FROM anki_review_revisions")["n"] == 9
    assert publish(database, path, 1) > first


def test_old_and_conflicting_publications_cannot_replace_the_latest(database, tmp_path):
    path = sample_collection(tmp_path / "source.anki2")
    accepted = publish(database, path, 1)
    with pytest.raises(answers.InvalidPublication, match="older than or conflicts"):
        publish(database, path)
    with sqlite3.connect(path) as source:
        source.execute("UPDATE revlog SET type = 4 WHERE id = (SELECT min(id) FROM revlog)")
    with pytest.raises(answers.InvalidPublication, match="older than or conflicts"):
        publish(database, path, 1)
    assert database.engine.fetch_one("SELECT run_id FROM anki_answers_status_v1")["run_id"] == accepted
    assert publish(database, path, 2) > accepted


def test_atlas_writer_lock_fetch_failure_and_cli(atlas_job):  # noqa: F811 - imported pytest fixture
    with atlas_job.database() as database:
        if database.settings.engine != "postgres":
            pytest.skip("Analytical publication is PostgreSQL-only")
        with PostgresEngine.from_settings(database.settings).connection as connection:
            connection.execute("SELECT pg_advisory_lock(hashtextextended(current_schema() || ':atlas-writer', 0))")
            assert atlas_job("snapshot") == 1
            assert not atlas_job.buckets.reads
        assert atlas_job("sync") == 0
        before = database.engine.fetch_one("SELECT run_id FROM anki_answers_status_v1")["run_id"]
        atlas_job.buckets.objects["anki", "collection.anki2"] = b"bad"
        assert atlas_job("sync") == 1
        status = database.engine.fetch_one("SELECT * FROM anki_answers_status_v1")
        assert status["run_id"] == before
        assert status["validation_status"] == "failed"
        result = CliRunner().invoke(build_app(), ["--json", "anki", "daily-answers", "2023-03-08", "2023-03-09"])
        assert result.exit_code == 0, result.output
        assert [row["answers"] for row in json.loads(result.output)["days"]] == [None, 2]


def test_v19_flyway_upgrade_preserves_v18_event_history(postgres_url, monkeypatch):
    available = Migrations.available
    with monkeypatch.context() as patch:
        patch.setattr(Migrations, "available", lambda self: [m for m in available(self) if int(m.version) < 19])
        with Database(DataSettings(engine="postgres", url=postgres_url)) as database:
            assert database.schema_version == "18"
            database.record_events([Event(event_type="sync.completed", system="anki", occurred_at=START)])
            old_events = list(database.iter_events())
            hand_over_to_flyway(database)
            for migration in [m for m in available(database.migrations) if int(m.version) >= 19]:
                database.engine.execute_script(migration.sql)
                database.engine.execute(
                    """INSERT INTO flyway_schema_history
                       VALUES ($rank, $version, 'later', 'SQL', $script, -1, 'owner', now(), 0, TRUE)""",
                    {"rank": int(migration.version), "version": migration.version, "script": migration.script},
                )
    with Database(DataSettings(engine="postgres", url=postgres_url, migrations="flyway")) as database:
        assert database.schema_version == LATEST_SCHEMA
        assert list(database.iter_events()) == old_events
        assert database.engine.fetch_one("SELECT validation_status FROM anki_answers_status_v1") == {
            "validation_status": "missing"
        }


@pytest.mark.parametrize(("moment", "expected"), [
    ("2026-03-29T01:59:00+00:00", date(2026, 3, 28)),
    ("2026-03-29T02:00:00+00:00", date(2026, 3, 29)),
    ("2026-10-25T02:59:00+00:00", date(2026, 10, 24)),
    ("2026-10-25T03:00:00+00:00", date(2026, 10, 25)),
])
def test_warsaw_day_rollover_across_dst(database, moment, expected):
    assert database.engine.fetch_one(
        "SELECT anki_answers_day_v1($moment, 4::smallint) AS day",
        {"moment": datetime.fromisoformat(moment)},
    ) == {"day": expected}


def test_archive_expiry_deduplication_and_budget(tmp_path):
    from episteme.cli.atlas import SourceError, _retain_anki_copy

    class Archive:
        def __init__(self):
            self.items = {
                "anki-raw/" + "a" * 64 + ".anki2": (START - timedelta(days=31), 10),
                "anki-raw/" + "b" * 64 + ".anki2": (START - timedelta(days=10), 10),
                "anki-raw/unmanaged.txt": (START - timedelta(days=31), 10),
            }

        def get_paginator(self, operation):
            assert operation == "list_objects_v2"
            return self

        def paginate(self, Bucket, Prefix):
            yield {"Contents": [{"Key": key, "LastModified": stamp, "Size": size}
                                for key, (stamp, size) in self.items.items()]}

        def delete_object(self, Bucket, Key):
            del self.items[Key]

        def upload_file(self, filename, bucket, key):
            assert key not in self.items
            self.items[key] = (START, 5)

    path = tmp_path / "source.anki2"
    path.write_bytes(b"12345")
    archive = Archive()
    publication = answers.Publication("collection", "c" * 64, START)
    _retain_anki_copy(archive, "private", path, publication, START, 15)
    _retain_anki_copy(archive, "private", path, publication, START, 15)
    assert set(archive.items) == {
        "anki-raw/" + "b" * 64 + ".anki2", "anki-raw/" + "c" * 64 + ".anki2", "anki-raw/unmanaged.txt",
    }
    with pytest.raises(SourceError, match="storage budget"):
        _retain_anki_copy(archive, "private", path, answers.Publication("collection", "d" * 64, START), START, 15)


@pytest.mark.parametrize(("moment", "expected"), [
    ("2026-03-29T00:59:59+00:00", date(2026, 3, 28)),
    ("2026-03-29T01:00:00+00:00", date(2026, 3, 29)),
    ("2026-10-25T00:30:00+00:00", date(2026, 10, 24)),
    ("2026-10-25T01:30:00+00:00", date(2026, 10, 25)),
])
def test_rollover_at_a_repeated_or_nonexistent_hour(database, moment, expected):
    assert database.engine.fetch_one(
        "SELECT anki_answers_day_v1($moment, 2::smallint) AS day",
        {"moment": datetime.fromisoformat(moment)},
    ) == {"day": expected}


def test_rollover_change_preserves_prior_publication(database, tmp_path):
    path = sample_collection(tmp_path / "source.anki2")
    first = publish(database, path)
    with sqlite3.connect(path) as source:
        source.execute("UPDATE config SET val = ? WHERE key = 'rollover'", (b"3",))
    second = publish(database, path, 1)
    query = "SELECT answers FROM anki_answers_daily_at_v1($run) WHERE day = '2023-03-09'"
    assert database.engine.fetch_one(query, {"run": first})["answers"] == 2
    assert database.engine.fetch_one(query, {"run": second})["answers"] == 1
    assert database.engine.fetch_one("SELECT count(*) AS n FROM anki_review_revisions")["n"] == 9
