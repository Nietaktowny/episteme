"""The silver layer, on PostgreSQL."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from test_atlas import job as atlas_job  # noqa: F401
from test_atlas import restored_environment  # noqa: F401

from episteme import bronze, silver
from episteme.database import Database
from episteme.settings import DataSettings

START = datetime(2026, 10, 24, 22, 30, tzinfo=UTC)  # 00:30 on the 25th in Warsaw


@pytest.fixture
def database(postgres_url):
    with Database(DataSettings(engine="postgres", url=postgres_url)) as database:
        yield database


def take(database, records, days=0):
    stamp = START + timedelta(days=days)
    source = bronze.Input("anki", bronze.sha256(repr((records, days)).encode()), stamp)
    return bronze.load(database.engine, source, [bronze.Record("probe", str(n), {"n": n}) for n in records], stamp)


def facts(database, where="NOT is_deleted"):
    return database.engine.fetch_all(f"""SELECT f.ingestion_id, s.ingestion_status_label AS status, d.date_label AS day,
        h.hour_label AS hour, f.records_seen, f.records_added, f.records_deleted
        FROM silver.fact_ingestion f JOIN silver.dim_ingestion_status s USING (ingestion_status_sk)
        JOIN silver.dim_date d ON d.date_sk = f.observed_date_sk
        JOIN silver.dim_hour h ON h.hour_sk = f.observed_hour_sk
        WHERE {where} ORDER BY f.ingestion_sk""")


def test_ingestions_become_facts_once_and_a_release_replaces_its_row(database):
    first = take(database, range(100))
    bronze.record_failure(database.engine, "obsidian", START, RuntimeError("x"))
    with pytest.raises(bronze.Quarantined):
        take(database, range(10), 1)
    assert silver.load(database.engine) == silver.Loaded(3, 0, 1)
    assert silver.load(database.engine) == silver.Loaded(0, 0)
    rows = facts(database)
    assert [row["status"] for row in rows] == ["Accepted", "Failed", "Quarantined"]
    assert (rows[0]["day"], rows[0]["hour"], rows[0]["records_seen"], rows[0]["records_added"]) == ("25 Oct 2026", "00:00", 100, 100)
    assert rows[1]["records_seen"] is None and rows[2]["records_deleted"] == 90
    held = rows[2]["ingestion_id"]
    bronze.release(database.engine, held)
    assert silver.load(database.engine) == silver.Loaded(1, 1, 1)
    assert [row["status"] for row in facts(database) if row["ingestion_id"] == held] == ["Accepted"]
    assert [row["status"] for row in facts(database, "is_deleted")] == ["Quarantined"]
    assert first.ingestion_id == rows[0]["ingestion_id"]


def test_the_static_dimensions_are_complete_and_labelled(database):
    tables = [row["t"] for row in database.engine.fetch_all(
        "SELECT table_name AS t FROM information_schema.tables WHERE table_schema = 'silver' AND table_name LIKE 'dim\\_%'")]
    assert len(tables) == 20
    for table in tables:
        name = table.removeprefix("dim_")
        if name == "probe":
            continue
        row = database.engine.fetch_one(
            f"""SELECT count(*) AS rows, count(DISTINCT {name}_label) AS labels,
                       count(*) FILTER (WHERE {name}_description = '') AS blank,
                       count(*) FILTER (WHERE {name}_sk = -1 AND {name}_label = 'Unknown') AS unknown
                FROM silver.{table}""")
        assert row["rows"] == row["labels"] and row["blank"] == 0 and row["unknown"] == 1, table
    day = database.engine.fetch_one("SELECT * FROM silver.dim_date WHERE date_day = '2027-01-01'")
    assert (day["date_label"], day["date_description"], day["weekday_label"], day["week_label"], day["month_label"],
            day["quarter_label"], day["is_weekend"]) == (
        "1 Jan 2027", "Friday, 1 January 2027", "Fri", "2026-W53", "Jan 2027", "Q1 2027", False)
    database.engine.execute("SELECT silver.add_dates('2040-12-30', '2041-01-02')")
    assert database.engine.fetch_one("SELECT count(*) AS n FROM silver.dim_date WHERE date_day >= '2040-12-30'")["n"] == 4


@pytest.mark.parametrize("statement", [
    "DELETE FROM silver.dim_rating", "TRUNCATE silver.dim_hour CASCADE", "DELETE FROM silver.fact_ingestion",
    "TRUNCATE silver.reject", "UPDATE silver.fact_ingestion SET records_added = 0",
    "UPDATE silver.fact_ingestion SET is_deleted = false WHERE is_deleted",
])
def test_silver_refuses_to_lose_or_rewrite(database, statement):
    take(database, range(3))
    silver.load(database.engine)
    if "is_deleted = false" in statement:
        database.engine.execute("UPDATE silver.fact_ingestion SET is_deleted = true")
    with pytest.raises(psycopg.errors.RaiseException):
        database.engine.execute(statement)


def test_the_dimension_contract_keeps_versions(database):
    engine = database.engine
    engine.execute("""CREATE TABLE silver.dim_probe (
        probe_sk bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, probe_key bigint NOT NULL, probe_label text NOT NULL,
        valid_from timestamptz NOT NULL, valid_to timestamptz NOT NULL DEFAULT '9999-01-01 00:00+00',
        is_current boolean NOT NULL DEFAULT true, is_deleted boolean NOT NULL DEFAULT false, deleted_at timestamptz,
        inserted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
    engine.execute("SELECT silver.add_dimension_contract('probe')")
    insert = "INSERT INTO silver.dim_probe (probe_key, probe_label, valid_from, is_deleted) VALUES (1, $label, $from, $gone)"
    for label, days, gone in (("a", 0, False), ("b", 1, False), ("b", 2, True), ("c", 3, False)):
        engine.execute(insert, {"label": label, "from": START + timedelta(days=days), "gone": gone})
    rows = engine.fetch_all("SELECT * FROM silver.dim_probe ORDER BY valid_from")
    assert [row["is_current"] for row in rows] == [False, False, False, True]
    assert [row["valid_to"] for row in rows[:3]] == [row["valid_from"] for row in rows[1:]]
    assert [row["deleted_at"] is not None for row in rows] == [False, False, True, False]
    assert [row["probe_label"] for row in engine.fetch_all("SELECT * FROM silver.probe_current")] == ["c"]
    for statement in (
        "UPDATE silver.dim_probe SET probe_label = 'z' WHERE is_current", "DELETE FROM silver.dim_probe",
    ):
        with pytest.raises(psycopg.errors.RaiseException):
            engine.execute(statement)
    with pytest.raises(psycopg.errors.RaiseException, match="begin after"):
        engine.execute(insert, {"label": "d", "from": START, "gone": False})


@pytest.mark.parametrize("atlas_job", ["postgres"], indirect=True)
def test_the_sync_job_loads_silver_and_survives_its_failure(atlas_job, monkeypatch):  # noqa: F811
    assert atlas_job("sync") == 0
    with atlas_job.database() as database:
        assert len(facts(database)) == 2
        steps = "SELECT count(*) AS n FROM silver.load_step WHERE subject = $subject"
        assert database.engine.fetch_one(steps, {"subject": "anki"})["n"] == 0  # Anki is off
        assert database.engine.fetch_one(steps, {"subject": "obsidian"})["n"] == 1
    monkeypatch.setenv("ATLAS_SILVER_ANKI", "on")
    assert atlas_job("sync") == 0
    with atlas_job.database() as database:
        assert database.engine.fetch_one(steps, {"subject": "anki"})["n"] == 2

    def broken(engine, anki):
        raise RuntimeError("no silver")

    monkeypatch.setattr(silver, "load", broken)
    assert atlas_job("sync") == 1
    with atlas_job.database() as database:
        assert len(facts(database)) == 4
        assert database.engine.fetch_one("SELECT count(*) AS n FROM bronze.ingestion")["n"] == 6
