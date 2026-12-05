"""The Atlas jobs: downloading the published copies, and syncing them without ever inventing changes."""

import hashlib
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from anki_collection import sample_collection
from episteme.cli import atlas
from postgres_server import opened

NOW = datetime.now(UTC)
EDITED = int(datetime(2025, 3, 4, 5, 6, 7, tzinfo=UTC).timestamp() * 1000)


class NoSuchKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class Buckets:
    """The two publishers' buckets, as ObsidianVault and AnkiCollection fill them."""

    def __init__(self):
        self.objects: dict[tuple[str, str], bytes] = {}
        self.reads: list[str] = []

    def publish_vault(self, notes: dict[str, str], updated: datetime = NOW, times: bool = True):
        files = {}
        for key, text in {**notes, "110_Attachments/image.png": "not a note"}.items():
            data = text.encode()
            self.objects["vault", key] = data
            files[key] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), **({"mtimeMs": EDITED} if times else {})}
        self.objects["vault", atlas.MANIFEST] = json.dumps(
            {"version": 1, "updatedAt": updated.isoformat().replace("+00:00", "Z"), "files": files}).encode()

    def publish_collection(self, path: Path):
        data = path.read_bytes()
        self.objects["anki", "collection.anki2"] = data
        self.objects["anki", atlas.MANIFEST] = json.dumps({"version": 1, "key": "collection.anki2", "publishedAt": "2026-01-01T00:00:00+00:00",
                                                           "sha256": hashlib.sha256(data).hexdigest()}).encode()

    def get_object(self, Bucket, Key):
        self.reads.append(Key)
        if (Bucket, Key) not in self.objects:
            raise NoSuchKey(Key)
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def upload_file(self, filename, bucket, key):
        self.objects[bucket, key] = Path(filename).read_bytes()


def vault(count: int = 4) -> dict[str, str]:
    notes = {f"00_Inbox/Zażółć {i}.md": f"---\ntype: project\nstatus: active\ncreated: 2026-01-0{i + 1}\n---\nbody {i}" for i in range(count)}
    notes["10_Projects/Tasks.md"] = "---\ntype: project\nstatus: active\n---\n- [ ] one 🆔 t1 📅 2026-01-01\n"
    return notes


def fetch(buckets, destination, **kwargs):
    return atlas.fetch_vault(buckets, "vault", destination, **{"minimum_notes": 2, "sleep": lambda _: None, **kwargs})


class TestFetchingTheVault:
    def test_notes_arrive_with_their_own_times_and_nothing_else(self, tmp_path: Path):
        buckets = Buckets()
        buckets.publish_vault(vault())
        assert fetch(buckets, tmp_path / "v") == 5
        note = tmp_path / "v/00_Inbox/Zażółć 0.md"
        assert int(note.stat().st_mtime * 1000) == EDITED
        assert not (tmp_path / "v/110_Attachments").exists()

    @pytest.mark.parametrize("kwargs,message", [
        ({"updated": NOW - timedelta(hours=7)}, "hours ago"), ({"times": False}, "no file times"),
    ])
    def test_a_stale_or_old_style_publication_is_refused(self, tmp_path: Path, kwargs: dict, message: str):
        buckets = Buckets()
        buckets.publish_vault(vault(), **kwargs)
        with pytest.raises(atlas.SourceError, match=message):
            fetch(buckets, tmp_path / "v")

    def test_a_publication_with_too_few_notes_is_refused(self, tmp_path: Path):
        buckets = Buckets()
        buckets.publish_vault(vault())
        with pytest.raises(atlas.SourceError, match="fewer than the minimum"):
            fetch(buckets, tmp_path / "v", minimum_notes=100)

    @pytest.mark.parametrize("key", ["../escape.md", "/etc/escape.md", "a/../../escape.md"])
    def test_a_name_outside_the_vault_is_refused(self, tmp_path: Path, key: str):
        buckets = Buckets()
        buckets.publish_vault({**vault(), key: "x"})
        with pytest.raises(atlas.SourceError, match="outside the vault"):
            fetch(buckets, tmp_path / "v")
        assert not (tmp_path / "escape.md").exists()

    def test_a_copy_that_changes_while_read_is_read_again(self, tmp_path: Path):
        buckets = Buckets()
        buckets.publish_vault(vault())
        waits = []

        def republish(_seconds):
            waits.append(1)
            changed = vault()
            del changed["00_Inbox/Zażółć 3.md"]
            buckets.publish_vault(changed)

        buckets.objects["vault", "10_Projects/Tasks.md"] = b"newer than the manifest"
        assert fetch(buckets, tmp_path / "v", sleep=republish) == 4
        assert waits == [1] and not (tmp_path / "v/00_Inbox/Zażółć 3.md").exists()

    def test_a_copy_that_never_matches_fails(self, tmp_path: Path):
        buckets = Buckets()
        buckets.publish_vault(vault())
        buckets.objects["vault", "10_Projects/Tasks.md"] = b"wrong"
        with pytest.raises(atlas.SourceError, match="kept changing"):
            fetch(buckets, tmp_path / "v")


@pytest.fixture
def restored_environment():
    """A job writes its settings into the environment, as the one-job process on Atlas may. Undo that here."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def job(restored_environment, postgres_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run jobs as Atlas does: only environment variables, and no .env file within reach."""
    monkeypatch.setattr(atlas.time, "sleep", lambda _seconds: None)
    monkeypatch.chdir(tmp_path)  # Episteme reads .env from the working directory: never the developer's
    for name in list(os.environ):
        if name.startswith(("DATA__", "ATLAS_")) or name == "DATABASE_URL":
            monkeypatch.delenv(name)
    environment = {"OBSIDIAN_VAULT_S3_BUCKET_VAULT": "vault", "ANKI_COLLECTION_S3_BUCKET_COLLECTION": "anki",
                   "ATLAS_MINIMUM_NOTES": "2", "ATLAS_SILVER_ANKI": "on", "DATABASE_URL": postgres_url}
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    buckets = Buckets()
    buckets.publish_vault(vault())
    buckets.publish_collection(sample_collection(tmp_path / "source.anki2"))
    calls = []
    monkeypatch.setattr(atlas, "check_in", lambda url, ok, message: calls.append((url, ok)))

    class Job:
        def __init__(self):
            self.buckets, self.calls, self.url = buckets, calls, postgres_url

        def __call__(self, *arguments: str) -> int:
            return atlas.main(list(arguments), environment=os.environ, s3=buckets)

        def database(self):
            return opened(self.url)

        def one(self, sql: str) -> dict:
            with opened(self.url) as database:
                return database.engine.fetch_one(sql)

    return Job()


NOTES = "SELECT count(*) AS n FROM bronze.state_at('obsidian', (SELECT max(ingestion_id) FROM bronze.ingestion WHERE source_system = 'obsidian')) WHERE entity = 'note'"
CARDS = "SELECT count(*) AS n FROM silver.dim_card WHERE is_current AND NOT is_deleted AND card_sk > 0"


class TestJobs:
    def test_a_second_sync_of_an_unchanged_publication_changes_nothing(self, job, caplog):
        caplog.set_level("INFO")
        assert job("sync") == 0
        assert job.one(NOTES)["n"] == 5 and job.one(CARDS)["n"] > 0
        caplog.clear()
        assert job("sync") == 0
        assert "sync: 0 record(s) changed" in caplog.text, "fresh downloads must not look like changes"

    def test_an_edit_and_a_deletion_are_seen(self, job):
        assert job("sync") == 0
        changed = vault()
        del changed["00_Inbox/Zażółć 0.md"]
        changed["00_Inbox/Zażółć 1.md"] += " edited"
        job.buckets.publish_vault(changed, updated=NOW + timedelta(seconds=1))  # every publication has its own time
        assert job("sync") == 0
        assert job.one(NOTES)["n"] == 4

    def test_only_the_sync_checks_in_and_a_failure_is_reported(self, job, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HEARTBEAT_URL", "https://atlas.invalid/hb/x")
        assert job("sync") == 0 and job("ingestions") == 0
        job.buckets.publish_vault(vault(), updated=NOW - timedelta(days=1))
        assert job("sync") == 1
        assert [call for call in job.calls if call[0]] == [("https://atlas.invalid/hb/x", True), ("https://atlas.invalid/hb/x", False)]

    def test_a_broken_collection_fails_the_job_but_keeps_the_stored_data(self, job):
        assert job("sync") == 0
        cards = job.one(CARDS)["n"]
        job.buckets.objects["anki", "collection.anki2"] = b"corrupt"
        assert job("sync") == 1
        assert job.one(CARDS)["n"] == cards

    def test_the_inputs_can_be_listed(self, job, capsys):
        assert job("sync") == 0
        capsys.readouterr()
        assert job("ingestions", "5") == 0
        listed = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
        assert sorted((row[1], row[2]) for row in listed) == [("anki", "accepted"), ("obsidian", "accepted")]

    def test_a_quarantined_input_can_be_released(self, job, capsys):
        job.buckets.publish_vault(vault(100))
        assert job("sync") == 0
        job.buckets.publish_vault(vault(3), updated=NOW + timedelta(seconds=1))
        assert job("sync") == 1
        held = job.one("SELECT max(ingestion_id) AS id FROM bronze.ingestion WHERE status = 'quarantined'")["id"]
        capsys.readouterr()
        assert job("release", str(held)) == 0
        assert capsys.readouterr().out.startswith(f"Released ingestion {held} of obsidian.")
        assert job("release", str(held)) == 1

    def test_only_an_accepted_collection_is_retained(self, job, monkeypatch: pytest.MonkeyPatch):
        kept = []
        monkeypatch.setattr(atlas, "_retain_anki_copy", lambda *arguments: kept.append(arguments[1]))
        monkeypatch.setenv("ATLAS_ANKI_RAW_BUCKET", "raw")
        monkeypatch.setenv("ATLAS_ANKI_RAW_MAX_BYTES", "1000000")
        assert job("sync") == 0 and kept == ["raw"]
        job.buckets.objects["anki", "collection.anki2"] = b"corrupt"
        assert job("sync") == 1 and kept == ["raw"]

    def test_a_second_writer_is_refused(self, job):
        from episteme.database._postgres import PostgresEngine
        from episteme.settings import DataSettings

        holder = PostgresEngine.from_settings(DataSettings(url=job.url))
        try:
            atlas._take_writer_lock(holder)
            assert job("sync") == 1
        finally:
            holder.close()

    @pytest.mark.parametrize("arguments", [["sync", "now"], ["health"], ["snapshot"], ["release"], ["release", "x"], []])
    def test_an_unknown_command_is_refused(self, job, arguments):
        assert atlas.main(arguments, environment={}, s3=job.buckets) == 2


def test_retention_expires_deduplicates_and_keeps_to_its_budget(tmp_path):
    start = datetime(2026, 3, 20, tzinfo=UTC)

    class Archive:
        def __init__(self):
            self.items = {
                "anki-raw/" + "a" * 64 + ".anki2": (start - timedelta(days=31), 10),
                "anki-raw/" + "b" * 64 + ".anki2": (start - timedelta(days=10), 10),
                "anki-raw/unmanaged.txt": (start - timedelta(days=31), 10),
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
            self.items[key] = (start, 5)

    path = tmp_path / "source.anki2"
    path.write_bytes(b"12345")
    archive = Archive()
    atlas._retain_anki_copy(archive, "private", path, start, "c" * 64, start, 15)
    atlas._retain_anki_copy(archive, "private", path, start, "c" * 64, start, 15)
    assert set(archive.items) == {
        "anki-raw/" + "b" * 64 + ".anki2", "anki-raw/" + "c" * 64 + ".anki2", "anki-raw/unmanaged.txt",
    }
    with pytest.raises(atlas.SourceError, match="storage budget"):
        atlas._retain_anki_copy(archive, "private", path, start, "d" * 64, start, 15)
