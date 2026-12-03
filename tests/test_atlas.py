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
from episteme.database import Database
from episteme.settings import DataSettings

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


@pytest.fixture(params=["duckdb", "postgres"])
def job(restored_environment, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run jobs as Atlas does: only environment variables, and no .env file within reach."""
    monkeypatch.setattr(atlas.time, "sleep", lambda _seconds: None)
    monkeypatch.chdir(tmp_path)  # Episteme reads .env from the working directory: never the developer's
    for name in list(os.environ):
        if name.startswith(("DATA__", "ANKI__", "OBSIDIAN__", "SCHEDULER__", "ALERTS__", "HEALTH__")) or name == "DATABASE_URL":
            monkeypatch.delenv(name)
    environment = {"OBSIDIAN_VAULT_S3_BUCKET_VAULT": "vault", "ANKI_COLLECTION_S3_BUCKET_COLLECTION": "anki",
                   "S3_BUCKET_SNAPSHOTS": "mine", "ATLAS_MINIMUM_NOTES": "2", "ANKI__TIMEZONE": "Europe/Warsaw"}
    if request.param == "postgres":
        environment["DATABASE_URL"] = request.getfixturevalue("postgres_url")
        settings = DataSettings(engine="postgres", url=environment["DATABASE_URL"])
    else:
        environment["DATA__URL"] = str(tmp_path / "episteme.duckdb")
        settings = DataSettings(url=environment["DATA__URL"])
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    buckets = Buckets()
    buckets.publish_vault(vault())
    buckets.publish_collection(sample_collection(tmp_path / "source.anki2"))
    calls = []
    monkeypatch.setattr(atlas, "check_in", lambda url, ok, message: calls.append((url, ok)))

    class Job:
        def __init__(self):
            self.buckets, self.calls = buckets, calls

        def __call__(self, command: str) -> int:
            return atlas.main([command], environment=os.environ, s3=buckets)

        def database(self) -> Database:
            return Database(settings)

    return Job()


class TestJobs:
    def test_a_second_sync_of_an_unchanged_publication_changes_nothing(self, job, caplog):
        caplog.set_level("INFO")
        assert job("sync") == 0
        with job.database() as database:
            first = database.overview()
            stored = {str(note.path): (note.created_at, note.updated_at) for note in database.iter_notes()}
        assert first.obsidian.notes == 5 and first.obsidian.tasks == 1 and first.anki.cards > 0
        caplog.clear()
        assert job("sync") == 0
        assert "sync: 0 change(s)" in caplog.text, "fresh downloads must not look like changes"
        with job.database() as database:
            assert {str(n.path): (n.created_at, n.updated_at) for n in database.iter_notes()} == stored
        assert all(created == updated for created, updated in stored.values())

    def test_an_edit_and_a_deletion_are_seen(self, job):
        assert job("sync") == 0
        changed = vault()
        del changed["00_Inbox/Zażółć 0.md"]
        changed["00_Inbox/Zażółć 1.md"] += " edited"
        job.buckets.publish_vault(changed, updated=NOW + timedelta(seconds=1))  # every publication has its own time
        assert job("sync") == 0
        with job.database() as database:
            assert database.count_notes() == 4
            kinds = {event.event_type for event in database.iter_events(system="obsidian")}
        assert {"note.updated", "note.deleted"} <= kinds

    def test_a_snapshot_goes_to_the_apps_own_bucket_and_not_into_the_vault(self, job):
        assert job("snapshot") == 0
        stored = [key for bucket, key in job.buckets.objects if bucket == "mine"]
        assert len(stored) == 1 and stored[0].startswith("snapshots/notes_") and stored[0].endswith(".parquet")
        assert job.buckets.objects["mine", stored[0]][:4] == b"PAR1"
        assert not [key for bucket, key in job.buckets.objects if bucket == "vault" and key.endswith(".parquet")]

    def test_health_runs_on_the_stored_data(self, job):
        assert job("sync") == 0
        job.buckets.reads.clear()
        assert job("health") == 0 and job.buckets.reads == []

    def test_only_the_sync_checks_in_and_a_failure_is_reported(self, job, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HEARTBEAT_URL", "https://atlas.invalid/hb/x")
        assert job("sync") == 0 and job("health") == 0
        job.buckets.publish_vault(vault(), updated=NOW - timedelta(days=1))
        assert job("sync") == 1
        assert [call for call in job.calls if call[0]] == [("https://atlas.invalid/hb/x", True), ("https://atlas.invalid/hb/x", False)]

    def test_a_broken_collection_fails_the_job_but_keeps_the_stored_data(self, job):
        assert job("sync") == 0
        job.buckets.objects["anki", "collection.anki2"] = b"corrupt"
        assert job("sync") == 1
        with job.database() as database:
            assert database.overview().anki.cards > 0

    def test_an_unknown_command_is_refused(self, job):
        assert atlas.main(["sync", "now"], environment={}, s3=job.buckets) == 2
