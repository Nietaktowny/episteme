"""Building silver again from bronze, on PostgreSQL."""

from datetime import timedelta

import psycopg
import pytest
from test_atlas import job as atlas_job  # noqa: F401
from test_atlas import restored_environment  # noqa: F401
from test_silver_anki import FIRST, collection, connect, edit, take as take_anki  # noqa: F401
from test_silver_vault import VAULT, database, note, rows, take as take_vault  # noqa: F401

from episteme import silver
from episteme.cli.atlas import main

# What a rebuild may give other values: surrogate keys, by their order, and the times a row was written.
WRITTEN = {"inserted_at", "updated_at", "deleted_at", "topic_keys"}


def content(database):
    """Every built silver row, with each surrogate key replaced by its rank among the values of its column."""
    found = {}
    for table in [f"dim_{name}" for name in silver.VERSIONED] + list(silver.BUILT):
        columns = [row["c"] for row in rows(database, """SELECT column_name AS c FROM information_schema.columns
            WHERE table_schema = 'silver' AND table_name = $table ORDER BY ordinal_position""", table=table)]
        own = columns[0]  # the surrogate primary key, which gives the order rows were written in
        selected = []
        for column in columns:
            if column in WRITTEN:
                continue
            if column.endswith(("_sk", "_key")) and not column.endswith(("date_sk", "hour_sk", "natural_key")):
                selected.append(f"CASE WHEN {column} > 0 THEN dense_rank() OVER (PARTITION BY {column} > 0 "
                                f"ORDER BY {column}) ELSE {column} END AS {column}")
            else:
                selected.append(column)
        found[table] = rows(database, f"SELECT {', '.join(selected)} FROM silver.{table} t ORDER BY t.{own}")
    return found


def history(database, collection):
    take_vault(database, VAULT)
    later = dict(VAULT)
    later["40_Archive/Report.md"] = later.pop("10_Projects/Report.md").replace("status: active", "status: done")
    later["10_Projects/TODOs.md"] = "- [x] Write 🆔 aa1 ➕ 2026-11-01 ✅ 2026-11-03"
    take_vault(database, later, 1)
    take_anki(database, collection, FIRST)
    edit(collection, "UPDATE cards SET did = 12, reps = 13 WHERE id = 1001", "DELETE FROM cards WHERE id = 1003")
    take_anki(database, collection, FIRST + timedelta(days=1))


def test_a_rebuild_gives_what_loading_one_by_one_gave(database, collection):
    history(database, collection)
    before = content(database)
    kept = rows(database, "SELECT * FROM silver.value_alias ORDER BY 1")
    key = note(database, "40_Archive/Report.md")["note_key"]
    loaded = silver.rebuild(database.engine)
    assert (loaded.vault, loaded.anki) == (2, 2)
    assert content(database) == before
    assert rows(database, "SELECT * FROM silver.value_alias ORDER BY 1") == kept
    assert note(database, "40_Archive/Report.md")["note_key"] != key  # old keys are not given to other entities
    assert silver.load(database.engine) == silver.Loaded(0, 0)


def test_a_new_alias_reaches_all_of_history_on_a_rebuild(database):
    take_vault(database, VAULT)
    database.engine.execute("""INSERT INTO silver.value_alias (value_kind, alias_code, value_code, reason)
        VALUES ('topic', 'mysql', 'my_sql', 'A spelling.')""")
    topics = "SELECT topic_label AS t FROM silver.topic_current WHERE topic_key > 0 ORDER BY 1"
    assert [row["t"] for row in rows(database, topics)] == ["Mysql", "Power bi"]
    silver.rebuild(database.engine)
    assert [row["t"] for row in rows(database, topics)] == ["My sql", "Power bi"]
    assert rows(database, "SELECT 1 FROM silver.reject WHERE rejected_value = 'mysql' AND NOT is_deleted")


def test_a_failed_rebuild_leaves_silver_as_it_was(database, collection, monkeypatch):
    history(database, collection)
    before = content(database)

    def broken(engine, ingestion):
        raise RuntimeError("no")

    monkeypatch.setattr(silver, "load_anki", broken)
    with pytest.raises(RuntimeError):
        silver.rebuild(database.engine)
    assert content(database) == before
    with pytest.raises(psycopg.errors.RaiseException):  # the guard is back
        database.engine.execute("TRUNCATE silver.reject")


def test_the_locks_of_a_rebuild_do_not_grow_with_the_ingestions(database, collection):
    take_anki(database, collection, FIRST)

    def locks():
        with database.engine.transaction():
            silver.rebuild(database.engine)
            return database.engine.fetch_one(
                "SELECT count(*) AS n FROM pg_locks WHERE pid = pg_backend_pid()")["n"]

    def change(number):
        edit(collection, "UPDATE cards SET reps = reps + 1", "UPDATE notes SET flds = flds || '.'",
             f"INSERT INTO revlog VALUES ({1700000000000 + number}, 1001, 0, 3, 5, 1, 2500, 100, 1)")
        take_anki(database, collection, FIRST + timedelta(days=number))

    change(1)
    few = locks()
    for number in range(2, 8):
        change(number)
    assert locks() <= few + 10


def test_every_silver_table_is_either_kept_or_built(database):
    tables = {row["t"] for row in rows(database, """SELECT table_name AS t FROM information_schema.tables
        WHERE table_schema = 'silver' AND table_type = 'BASE TABLE'""")}
    assert tables == set(silver.KEPT) | {f"dim_{name}" for name in silver.VERSIONED} | set(silver.BUILT)


@pytest.mark.parametrize("atlas_job", ["postgres"], indirect=True)
def test_the_rebuild_command(atlas_job, caplog):  # noqa: F811
    assert atlas_job("sync") == 0
    caplog.set_level("INFO")
    assert main(["rebuild-silver"]) == 0
    assert "1 ingestion(s) of the vault and 1 of Anki applied" in caplog.text
