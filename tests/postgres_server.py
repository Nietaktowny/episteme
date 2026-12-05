"""A PostgreSQL server for the tests of the ``postgres`` engine, and a fresh database on it for each test.

The server is, in this order:

1. the one named by ``EPISTEME_TEST_POSTGRES_URL`` (``postgresql://user:password@host:port/postgres``), e.g. the
   service container of a CI job;
2. one on ``localhost:54329`` that is already running;
3. a container started for the test session from ``docker.io/library/postgres:18`` (needs Docker or Podman) and
   removed at its end.

Without any of them the tests that need it are skipped. Nothing here touches Atlas.
"""

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import pytest

PASSWORD = "Episteme_Test1!"
IMAGE = "docker.io/library/postgres:18"
LOCAL_URL = f"postgresql://postgres:{PASSWORD}@127.0.0.1:54329/postgres"


def with_database(url: str, database: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{database}"))


def _reachable(url: str) -> bool:
    try:
        import psycopg

        psycopg.connect(url, connect_timeout=3).close()
    except Exception:
        return False
    return True


def _start_container() -> Iterator[str | None]:
    engine = next((name for name in ("podman", "docker") if shutil.which(name)), None)
    if engine is None:
        yield None
        return
    name = f"episteme-test-postgres-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(
        [engine, "run", "-d", "--rm", "--name", name, "-e", f"POSTGRES_PASSWORD={PASSWORD}", "-p", "127.0.0.1::5432", IMAGE],
        capture_output=True, text=True,
    )
    if started.returncode != 0:
        yield None
        return
    try:
        mapping = subprocess.run([engine, "port", name, "5432/tcp"], capture_output=True, text=True).stdout.split()[0]
        url = f"postgresql://postgres:{PASSWORD}@127.0.0.1:{int(mapping.rsplit(':', 1)[1])}/postgres"
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not _reachable(url):
            time.sleep(1)
        yield url if _reachable(url) else None
    finally:
        subprocess.run([engine, "stop", name], capture_output=True)


@pytest.fixture(scope="session")
def postgres_server() -> Iterator[str]:
    """The URL of the test server's ``postgres`` database; skips the test when there is none."""
    pytest.importorskip("psycopg", reason="the postgres extra is not installed")
    configured = os.environ.get("EPISTEME_TEST_POSTGRES_URL")
    if configured and not _reachable(configured):
        pytest.fail("The PostgreSQL server specified by EPISTEME_TEST_POSTGRES_URL is unreachable.")
    for url in (configured, LOCAL_URL):
        if url and _reachable(url):
            yield url
            return
    container = _start_container()
    url = next(container)
    try:
        if url is None:
            pytest.skip("no PostgreSQL for the tests (set EPISTEME_TEST_POSTGRES_URL or install Podman or Docker)")
        yield url
    finally:
        for _ in container:
            pass


def _database(server: str) -> Iterator[str]:
    import psycopg

    name = f"episteme_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield with_database(server, name)
    finally:
        with psycopg.connect(server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def postgres_url(postgres_server: str) -> Iterator[str]:
    """The URL of an empty database; dropped after the test."""
    yield from _database(postgres_server)


@pytest.fixture(scope="module")
def postgres_shared_url(postgres_server: str) -> Iterator[str]:
    """Like :func:`postgres_url`, but one database for all the tests of a module."""
    yield from _database(postgres_server)


@contextmanager
def opened(url: str, **settings) -> Iterator[SimpleNamespace]:
    """A migrated database, as the jobs open it; ``.engine`` is the connection."""
    from episteme.database import open_database
    from episteme.settings import DataSettings

    engine = open_database(DataSettings(url=url, **settings))
    try:
        yield SimpleNamespace(engine=engine)
    finally:
        engine.close()
