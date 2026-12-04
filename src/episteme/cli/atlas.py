"""Run Episteme as scheduled jobs on Atlas: ``python -m episteme.cli.atlas sync|snapshot|health|rebuild-silver``.

On Atlas the vault and the Anki collection are not folders on this machine. Other apps publish read-only
copies of them to S3 buckets: ObsidianVault the notes, AnkiCollection a snapshot of ``collection.anki2``.
A job downloads what it needs into a temporary folder, checks every file against the publisher's
checksums, and runs Episteme on it. **Nothing is ever written back to the vault or to Anki.**

The environment Atlas provides is turned into Episteme's settings:

* ``DATABASE_URL`` is the PostgreSQL database (unless ``DATA__URL`` is set).
* ``OBSIDIAN_VAULT_S3_BUCKET_VAULT`` and ``ANKI_COLLECTION_S3_BUCKET_COLLECTION`` are the source buckets.
* ``S3_BUCKET_SNAPSHOTS`` is this app's own bucket, where snapshots go.
* ``HEARTBEAT_URL``, if set, gets a check-in after a successful sync, and a failure report otherwise.

It needs the ``atlas`` extra (``uv sync --extra atlas``).
"""

import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

logger = logging.getLogger("episteme.cli.atlas")

MANIFEST = ".atlas-sync/manifest.json"
NOTE_SUFFIX = ".md"
DOWNLOADS_AT_ONCE = 8  # one note at a time would take minutes over a network with any delay


class SourceError(RuntimeError):
    """A published copy is missing, incomplete, stale or does not match its checksums."""


def _manifest(s3: Any, bucket: str) -> dict[str, Any]:
    try:
        manifest = json.loads(s3.get_object(Bucket=bucket, Key=MANIFEST)["Body"].read())
    except Exception as error:
        raise SourceError(f"The manifest of bucket '{bucket}' cannot be read ({type(error).__name__}).") from error
    if manifest.get("version") != 1:
        raise SourceError(f"The manifest of bucket '{bucket}' has an unknown version.")
    return manifest


def _fetch(s3: Any, bucket: str, key: str, expected_sha256: str) -> bytes | None:
    """An object's bytes, or ``None`` if they are not what the manifest says (it changed under us)."""
    try:
        data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return data if hashlib.sha256(data).hexdigest() == expected_sha256 else None


def _safe_relative(key: str) -> PurePosixPath:
    path = PurePosixPath(key)
    if path.is_absolute() or ".." in path.parts or "\\" in key or "\0" in key or not path.parts:
        raise SourceError("The vault manifest names a file outside the vault.")
    return path


def fetch_vault(s3: Any, bucket: str, destination: Path, minimum_notes: int = 100,
                max_age: timedelta = timedelta(hours=6), attempts: int = 3,
                sleep: Callable[[float], None] | None = None, now: Callable[[], datetime] = lambda: datetime.now(UTC),
                received: dict[str, Any] | None = None) -> int:
    """Download the notes of the published vault into the empty folder ``destination``.

    Each note gets the modification time the vault app published, so that its age is the note's and not the
    download's. A copy that changes while it is read is read again from its new manifest.

    Args:
        s3: A boto3 S3 client.
        bucket: The vault bucket.
        destination: An empty or not yet existing folder.
        minimum_notes: Fewer notes than this is taken to be a broken publication, not a vault that shrank:
            syncing it would record the missing notes as deleted.
        max_age: The publisher rewrites its manifest while it is in step with Obsidian. An older one means
            it has stopped, and syncing it would report stale notes as current.
        received: If given, it is filled with the manifest of the copy that was downloaded.

    Returns:
        The number of notes downloaded.

    Raises:
        SourceError: If the publication is stale, too small, lacks file times or never matches its checksums.
    """
    for attempt in range(1, attempts + 1):
        manifest = _manifest(s3, bucket)
        age = now() - datetime.fromisoformat(manifest["updatedAt"].replace("Z", "+00:00"))
        if age > max_age:
            raise SourceError(f"The vault copy was last published {age.total_seconds() / 3600:.1f} hours ago: "
                              "check the ObsidianVault app.")
        notes = {key: entry for key, entry in manifest["files"].items() if key.lower().endswith(NOTE_SUFFIX)}
        if len(notes) < minimum_notes:
            raise SourceError(f"The vault copy holds {len(notes)} notes, fewer than the minimum of {minimum_notes}.")
        if any("mtimeMs" not in entry for entry in notes.values()):
            raise SourceError("The vault copy has no file times: update ObsidianVault to 1.2.0 or newer.")
        # Every name is checked before anything is written.
        targets = {key: destination.joinpath(*_safe_relative(key).parts) for key in notes}

        def download(key: str) -> bool:
            data = _fetch(s3, bucket, key, notes[key]["sha256"])
            if data is None:
                return False
            targets[key].parent.mkdir(parents=True, exist_ok=True)
            targets[key].write_bytes(data)
            nanoseconds = int(notes[key]["mtimeMs"]) * 1_000_000
            os.utime(targets[key], ns=(nanoseconds, nanoseconds))
            return True

        with ThreadPoolExecutor(DOWNLOADS_AT_ONCE) as pool:
            complete = all(list(pool.map(download, notes)))
        if complete:
            # A note deleted between two attempts must not survive from the first one.
            for stale in destination.rglob(f"*{NOTE_SUFFIX}"):
                if stale.relative_to(destination).as_posix() not in notes:
                    stale.unlink()
            if received is not None:
                received.update(manifest)
            return len(notes)
        logger.warning("The vault copy changed while it was read (attempt %d of %d).", attempt, attempts)
        (sleep or time.sleep)(20 * attempt)
    raise SourceError("The vault copy kept changing, or does not match its checksums.")


def fetch_collection(s3: Any, bucket: str, destination: Path, attempts: int = 3,
                     sleep: Callable[[float], None] | None = None) -> tuple[str, str]:
    """Download a verified Anki collection and return its publication time and SHA-256."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, attempts + 1):
        manifest = _manifest(s3, bucket)
        digest = hashlib.sha256()
        size = 0
        try:
            body = s3.get_object(Bucket=bucket, Key=manifest["key"])["Body"]
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
                raise
        else:
            with closing(body), destination.open("wb") as target:
                while chunk := body.read(1024 * 1024):
                    target.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            if digest.hexdigest() == manifest["sha256"] and size == manifest.get("size", size):
                return manifest["publishedAt"], digest.hexdigest()
            destination.unlink()
        logger.warning("The Anki copy changed while it was read (attempt %d of %d).", attempt, attempts)
        (sleep or time.sleep)(10 * attempt)
    raise SourceError("The Anki copy does not match its checksum or size.")


def configure(environment: MutableMapping[str, str], work: Path) -> None:
    """Turn the environment Atlas provides into Episteme's settings, for this run.

    Examples:
        >>> env = {"DATABASE_URL": "postgresql://u:p@db/main", "ANKI_COLLECTION_S3_BUCKET_COLLECTION": "b"}
        >>> configure(env, Path("/tmp/work"))
        >>> env["DATA__ENGINE"], env["DATA__URL"], env["OBSIDIAN__FILE_CREATED_FROM"]
        ('postgres', 'postgresql://u:p@db/main', 'mtime')
        >>> env["ANKI__COLLECTION_PATH"]
        '/tmp/work/anki/collection.anki2'
    """
    if environment.get("DATABASE_URL"):
        environment.setdefault("DATA__ENGINE", "postgres")
        environment.setdefault("DATA__URL", environment["DATABASE_URL"])
    environment["OBSIDIAN__VAULT_ROOT"] = str(work / "vault")
    environment["OBSIDIAN__FILE_CREATED_FROM"] = "mtime"
    environment.setdefault("SCHEDULER__ENABLED", "false")  # Atlas schedules the jobs
    if environment.get("ANKI_COLLECTION_S3_BUCKET_COLLECTION"):
        environment["ANKI__COLLECTION_PATH"] = str(work / "anki" / "collection.anki2")


def s3_client(environment: MutableMapping[str, str]) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3", endpoint_url=environment["S3_ENDPOINT"], region_name=environment.get("AWS_REGION", "garage"),
        aws_access_key_id=environment["AWS_ACCESS_KEY_ID"], aws_secret_access_key=environment["AWS_SECRET_ACCESS_KEY"],
        config=Config(s3={"addressing_style": "path"}, request_checksum_calculation="when_required",
                      response_checksum_validation="when_required"),
    )


def check_in(url: str, ok: bool, message: str) -> None:
    """Tell the Atlas check-in how the run went; a check-in that fails does not fail the run."""
    if not url:
        return
    target = url.rstrip("/") + ("" if ok else "/fail")
    try:
        urllib.request.urlopen(urllib.request.Request(target, data=message.encode(), method="POST"), timeout=10).close()  # noqa: S310
    except Exception:
        logger.warning("The Atlas check-in failed.")


def run(command: str, environment: MutableMapping[str, str], work: Path, s3: Any) -> str:
    """Run one job. Returns a one-line summary; raises if the job did not fully succeed."""
    from episteme import Episteme
    from episteme.settings import EpistemeSettings

    configure(environment, work)
    settings = EpistemeSettings()
    lock = None
    if settings.data.engine == "postgres":
        from episteme.database._postgres import PostgresEngine

        lock = PostgresEngine.from_settings(settings.data)
    try:
        # Acquire before reading any publisher or opening the facade, which writes its catalogs.
        if lock is not None:
            _take_writer_lock(lock)
        episteme = Episteme(settings, engine=lock)
        lock = None  # The facade now owns this connection and its session lock.
        try:
            return _run_job(command, environment, work, s3, episteme)
        finally:
            episteme.data.close()
    finally:
        if lock is not None:
            lock.close()


def _take_writer_lock(engine) -> None:
    """Keep other jobs from writing, for as long as the connection is open."""
    if not engine.fetch_one(
        "SELECT pg_try_advisory_lock(hashtextextended(current_schema() || ':atlas-writer', 0)) AS acquired"
    )["acquired"]:
        raise RuntimeError("Another Episteme Atlas job is writing. Retry after it completes.")


def rebuild_silver(environment: MutableMapping[str, str], work: Path) -> str:
    """Build silver again from bronze. Downloads nothing."""
    from episteme import silver
    from episteme.database._postgres import PostgresEngine
    from episteme.settings import EpistemeSettings

    configure(environment, work)
    settings = EpistemeSettings()
    if settings.data.engine != "postgres":
        raise RuntimeError("Silver exists on PostgreSQL only.")
    started = time.perf_counter()
    with closing(PostgresEngine.from_settings(settings.data)) as engine:
        _take_writer_lock(engine)
        loaded = silver.rebuild(engine)
    return (f"rebuild-silver: {loaded.vault} ingestion(s) of the vault and {loaded.anki} of Anki applied in "
            f"{time.perf_counter() - started:.1f} s")


def _run_job(command, environment, work, s3, episteme):
    collection = environment.get("ANKI_COLLECTION_S3_BUCKET_COLLECTION") if command == "sync" else None
    path = work / "anki" / "collection.anki2"
    postgres = episteme.settings.data.engine == "postgres"
    failures: list[str] = []
    vault_error = None
    fetched = None
    if command == "sync" and postgres:
        # Bronze first, each source on its own: what one source or a later step refuses must not lose the other.
        manifest: dict[str, Any] = {}
        try:
            _download_vault(s3, environment, work, manifest)
        except Exception as error:  # nothing later may run on a partly downloaded vault
            vault_error = error
            _record_bronze_failure(episteme.data.engine, "obsidian", datetime.now(UTC), error, None)
        else:
            if not _bronze_vault(episteme.data.engine, work / "vault", manifest):
                failures.append("obsidian")
        if collection:
            try:
                fetched = _bronze_anki(s3, episteme.data.engine, collection, path)
            except Exception:
                logger.exception("The Anki copy was not taken into bronze.")
                failures.append("anki")
        if not _silver(episteme.data.engine, anki=environment.get("ATLAS_SILVER_ANKI") == "on"):
            failures.append("silver")
        if vault_error is not None:
            raise vault_error
    elif command in ("sync", "snapshot"):
        _download_vault(s3, environment, work)
    publication = None
    if collection:
        if postgres:
            publication = _publish_anki(s3, episteme.data.engine, collection, path, fetched)
        else:
            published, _ = fetch_collection(s3, collection, path)
            logger.info("Downloaded the Anki collection published %s.", published)
    if command == "sync":
        result = episteme.sync()
        if not result.ok:
            raise RuntimeError(f"Sync failed: {', '.join(result.failed)}")
        archive = environment.get("ATLAS_ANKI_RAW_BUCKET")
        if publication is not None and archive:
            if archive in {collection, environment.get("OBSIDIAN_VAULT_S3_BUCKET_VAULT"),
                           environment.get("S3_BUCKET_SNAPSHOTS")}:
                raise SourceError("Anki raw retention needs a dedicated private bucket.")
            _retain_anki_copy(s3, archive, path, publication, datetime.now(UTC),
                              int(environment["ATLAS_ANKI_RAW_MAX_BYTES"]))
        if failures:
            raise RuntimeError(f"Synced, but these layer loads failed: {', '.join(failures)}")
        return f"sync: {result.changed} change(s) in {result.duration_seconds:.1f} s"
    if command == "snapshot":
        snapshot = episteme.snapshot(overwrite=True)
        key = f"snapshots/{snapshot.path.name}"
        s3.upload_file(str(snapshot.path), environment["S3_BUCKET_SNAPSHOTS"], key)
        return f"snapshot: {snapshot.notes} note(s) stored as {key}"
    health = episteme.check_health()
    if health.delivery_failed:
        raise RuntimeError(f"{health.delivery_failed} alert(s) could not be delivered")
    return f"health: {health.findings} found, {health.opened} opened, {health.resolved} resolved"


def _download_vault(s3, environment, work: Path, received: dict[str, Any] | None = None) -> None:
    started = time.perf_counter()
    notes = fetch_vault(s3, environment["OBSIDIAN_VAULT_S3_BUCKET_VAULT"], work / "vault",
                        minimum_notes=int(environment.get("ATLAS_MINIMUM_NOTES", "100")), received=received)
    logger.info("Downloaded %d notes in %.1f s.", notes, time.perf_counter() - started)


def _silver(engine, anki: bool) -> bool:
    """Build silver from what bronze holds. A failure is logged and leaves silver as it was."""
    from episteme import silver

    try:
        loaded = silver.load(engine, anki=anki)
        granted = engine.fetch_one("SELECT gold.grant_readers() AS granted")["granted"]
    except Exception:
        logger.exception("Silver was not loaded.")
        return False
    if granted:
        logger.info("Gold: granted to %s.", ", ".join(granted))
    logger.info("Silver: %d ingestion(s) added, %d replaced, %d of the vault and %d of Anki applied.", loaded.added,
                loaded.replaced, loaded.vault, loaded.anki)
    return True


def _bronze_vault(engine, root: Path, manifest: dict[str, Any]) -> bool:
    """Take the downloaded vault into bronze. A failure is recorded and logged; returns whether it succeeded."""
    from episteme import bronze

    observed = datetime.now(UTC)
    source = None
    try:
        files = manifest["files"]
        source = bronze.Input("obsidian", bronze.vault_digest(files),
                              datetime.fromisoformat(manifest["updatedAt"].replace("Z", "+00:00")))
        _log_loaded(source, bronze.load(engine, source, bronze.vault_records(root, files), observed))
    except Exception as error:
        _record_bronze_failure(engine, "obsidian", observed, error, source)
        logger.exception("The vault was not taken into bronze.")
        return False
    return True


def _bronze_anki(s3, engine, collection: str, path: Path) -> tuple[str, str]:
    """Download the Anki copy and take it into bronze. Returns what was downloaded, for the steps after."""
    from episteme import bronze
    from episteme.anki import AnkiSnapshot

    observed = datetime.now(UTC)
    source = None
    try:
        published, digest = fetch_collection(s3, collection, path)
        source = bronze.Input("anki", digest, datetime.fromisoformat(published.replace("Z", "+00:00")))

        def records():  # opened only if the copy differs from the last accepted one
            with AnkiSnapshot.open(path) as snapshot:
                yield from bronze.anki_records(snapshot)

        _log_loaded(source, bronze.load(engine, source, records(), observed))
    except Exception as error:
        _record_bronze_failure(engine, "anki", observed, error, source)
        raise
    return published, digest


def _log_loaded(source, loaded) -> None:
    logger.info("Bronze %s: ingestion %d, %d record(s) changed.", source.source, loaded.ingestion_id, loaded.changed)


def _record_bronze_failure(engine, source: str, observed: datetime, error: Exception, fetched) -> None:
    from episteme import bronze

    if isinstance(error, bronze.Quarantined):  # already written, with its records
        return
    try:
        bronze.record_failure(engine, source, observed, error, fetched)
    except Exception:  # noqa: BLE001 - preserve the original failure if recording also fails
        logger.warning("Could not record the failed %s input in bronze.", source)


def _publish_anki(s3, engine, collection: str, path: Path, fetched: tuple[str, str] | None = None):
    from episteme.anki_answers import Publication, publish_copy, record_failure

    started = datetime.now(UTC)
    publication = None
    try:
        published, digest = fetched or fetch_collection(s3, collection, path)
        publication = Publication(collection, digest, datetime.fromisoformat(published))
        run_id = publish_copy(engine, path, publication, started)
    except Exception as error:
        try:
            record_failure(engine, collection, started, error, publication)
        except Exception:  # noqa: BLE001 - preserve the original failure if recording also fails
            logger.warning("Could not record the failed Anki publication in PostgreSQL.")
        raise
    logger.info("Validated daily Anki answers in run %d.", run_id)
    return publication


def _retain_anki_copy(s3, bucket: str, path: Path, publication, now: datetime, max_bytes: int) -> None:
    """Keep distinct validated inputs for 30 days within the dedicated bucket budget."""
    prefix = "anki-raw/"
    retained = {}
    cutoff = now - timedelta(days=30)
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not re.fullmatch(r"anki-raw/[0-9a-f]{64}\.anki2", key):
                continue
            if item["LastModified"] <= cutoff:
                s3.delete_object(Bucket=bucket, Key=key)
            else:
                retained[key] = item["Size"]
    key = f"{prefix}{publication.digest}.anki2"
    if key in retained or publication.published_at <= cutoff:
        return
    if sum(retained.values()) + path.stat().st_size > max_bytes:
        raise SourceError("Anki raw retention reached its storage budget.")
    s3.upload_file(str(path), bucket, key)


def main(argv: list[str] | None = None, environment: MutableMapping[str, str] | None = None, s3: Any = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    environment = os.environ if environment is None else environment
    if len(arguments) != 1 or arguments[0] not in ("sync", "snapshot", "health", "rebuild-silver"):
        print("usage: python -m episteme.cli.atlas sync|snapshot|health|rebuild-silver", file=sys.stderr)
        return 2
    command = arguments[0]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Only a sync reports to the check-in: it is what has to happen regularly.
    heartbeat = environment.get("HEARTBEAT_URL", "") if command == "sync" else ""
    try:
        with tempfile.TemporaryDirectory(prefix="episteme-") as folder:
            if command == "rebuild-silver":  # reads and writes the database only
                summary = rebuild_silver(environment, Path(folder))
            else:
                summary = run(command, environment, Path(folder), s3 or s3_client(environment))
    except Exception as error:
        logger.error("%s failed: %s: %s", command, type(error).__name__, error)
        check_in(heartbeat, False, f"{command} failed: {type(error).__name__}")
        return 1
    logger.info("%s", summary)
    check_in(heartbeat, True, summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
