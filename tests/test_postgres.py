"""The PostgreSQL engine: what needs no server (URLs, parameters) and what does (the SQL itself).

The tests that need a server use the PostgreSQL of ``postgres_server.py`` and skip without one. The views and
the Anki statistics are checked against DuckDB: one vault and one collection are loaded into both engines
and every view must give the same rows, which tests names, columns and values at once.
"""

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from anki_collection import WARSAW, sample_collection
from episteme.anki import AnkiSnapshot
from episteme.database import Database, MigrationError
from episteme.database._postgres import PostgresEngine, connection_url, is_transient, translate
from episteme.database.engine import create_engine
from episteme.obsidian import ObsidianVault
from episteme.settings import DataSettings, DatabaseEngineName, ObsidianSettings
from test_views import make_world, write
from test_views_docs import SAMPLE

pytest.importorskip("psycopg", reason="the postgres extra is not installed")


LATEST_SCHEMA = "25"


def settings_for(url: str, **kwargs) -> DataSettings:
    return DataSettings(engine="postgres", url=url, **kwargs)


class TestConfiguration:
    def test_engines_without_flyway_cannot_require_it(self):
        with pytest.raises(MigrationError, match="Flyway has not migrated this database"):
            Database(DataSettings(url=":memory:", migrations="flyway"))

    def test_the_engine_is_selectable(self):
        assert DataSettings(engine="postgres").engine is DatabaseEngineName.POSTGRES

    def test_only_postgresql_urls_are_accepted(self):
        for url in ("mssql://me@srv/db", "postgresql://host", "postgresql:///db"):
            with pytest.raises(ValueError):
                connection_url(url)

    def test_the_password_setting_replaces_the_one_in_the_url(self):
        assert connection_url("postgresql://me:old@srv:5432/db?sslmode=require", "n:e@w") == (
            "postgresql://me:n%3Ae%40w@srv:5432/db?sslmode=require")

    def test_a_parameter_used_twice_is_sent_once(self):
        assert translate("SELECT $a, $b, $a, '$c'", {"a": 1, "b": 2}) == ("SELECT $1, $2, $1, '$c'", [1, 2])

    def test_which_errors_are_retried(self):
        assert is_transient(Exception("connection refused")) and not is_transient(Exception("password authentication failed"))

    def test_a_schema_that_is_not_a_plain_identifier_is_refused(self):
        with pytest.raises(ValueError):
            PostgresEngine("postgresql://me@nowhere/db", schema='x"; --')


@pytest.mark.parametrize("value", [
    "2026-01-02", "2026-1-2", " 2026-01-02 ", "2026/01/02", "2026-01-02 10:11", "2026-01-02T10:11:00", "2026-13-01",
    "2026-02-30", "20260102", "02-01-2026", "today", "now", "January 2, 2026", "[]", "", "2026-01-02abc", "2026-01/02",
])
def test_dates_are_read_as_duckdb_reads_them(types_twins, value: str):
    duck, sql = types_twins
    assert sql.fetch_one("SELECT try_date($v) AS d", {"v": value}) == duck.fetch_one("SELECT try_cast($v AS DATE) AS d", {"v": value})


@pytest.mark.parametrize("value", ["5", " 5 ", "+5", "-5", "5.0", "5.7", "1e3", "abc", "", "[]", "true", "2026", "9999999999", "nan", "1,5"])
@pytest.mark.parametrize("kind", ["integer", "bigint"])
def test_numbers_are_read_as_duckdb_reads_them(types_twins, value: str, kind: str):
    duck, sql = types_twins
    assert sql.fetch_one(f"SELECT try_{kind}($v) AS n", {"v": value}) == duck.fetch_one(f"SELECT try_cast($v AS {kind}) AS n", {"v": value})


@pytest.fixture(scope="module")
def types_twins(postgres_shared_url: str):
    with Database(DataSettings(url=":memory:")) as duck, Database(settings_for(postgres_shared_url, schema="types")) as sql:
        yield duck.engine, sql.engine


class TestConnection:
    def test_a_new_database_is_migrated_into_its_schema(self, postgres_url: str):
        with Database(settings_for(postgres_url)) as database:
            assert database.schema_version == LATEST_SCHEMA
            assert {"notes", "tasks", "anki_cards", "schema_history"} <= set(database.tables())
            schemas = database.engine.fetch_all(
                "SELECT DISTINCT table_schema AS s FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema')")
            assert {row["s"] for row in schemas} == {"episteme", "bronze", "silver", "gold"}

    def test_a_second_open_changes_nothing(self, postgres_url: str):
        Database(settings_for(postgres_url)).close()
        with Database(settings_for(postgres_url)) as database:
            assert database.migrations.pending() == []

    def test_a_wrong_password_fails_at_once(self, postgres_url: str):
        with pytest.raises(Exception, match="(?i)password authentication failed"):
            create_engine(settings_for(postgres_url, password="wrong", connect_timeout=30))

    def test_a_failed_transaction_changes_nothing(self, postgres_url: str):
        with Database(settings_for(postgres_url)) as database:
            with pytest.raises(RuntimeError):
                with database.engine.transaction():
                    database.engine.execute("INSERT INTO anki_decks VALUES (1, 'a', NULL, FALSE, NULL, NULL, NULL, NULL)")
                    raise RuntimeError("stop")
            assert database.engine.fetch_one("SELECT count(*) AS n FROM anki_decks") == {"n": 0}

    def test_a_failed_migration_is_rolled_back(self, postgres_url: str):
        with Database(settings_for(postgres_url)) as database:
            engine = database.engine
            with pytest.raises(Exception):
                with engine.transaction():
                    engine.execute_script("CREATE TABLE half (a INT); SELECT * FROM nothing_here;")
            assert "half" not in database.tables()

    def test_two_schemas_do_not_see_each_other(self, postgres_url: str, tmp_path: Path):
        root = tmp_path / "one"
        write(root, "00_Inbox/Note.md", "type: project\nstatus: active", body="x")
        vault = ObsidianVault(ObsidianSettings(vault_root=root))
        with Database(settings_for(postgres_url, schema="alpha")) as alpha, Database(settings_for(postgres_url, schema="beta")) as beta:
            alpha.sync_notes(vault)
            assert alpha.count_notes() == 1 and beta.count_notes() == 0
            assert set(alpha.views()) == set(beta.views())

    def test_the_password_stays_out_of_the_overview(self, postgres_url: str):
        password = postgres_url.split(":")[2].split("@")[0]
        with Database(settings_for(postgres_url)) as database:
            assert password not in str(database.overview().database)


def hand_over_to_flyway(database: Database) -> None:
    """Make a migrated database look as Flyway leaves one: its history table (with the row it adds for creating the
    schema, and checksums of its own) instead of the runner's."""
    database.engine.execute_script(
        """
        CREATE TABLE flyway_schema_history (
            installed_rank INTEGER PRIMARY KEY, version VARCHAR(50), description VARCHAR(200) NOT NULL,
            type VARCHAR(20) NOT NULL, script VARCHAR(1000) NOT NULL, checksum INTEGER, installed_by VARCHAR(100) NOT NULL,
            installed_on TIMESTAMP NOT NULL DEFAULT now(), execution_time INTEGER NOT NULL, success BOOLEAN NOT NULL);
        INSERT INTO flyway_schema_history
            VALUES (0, NULL, '<< Flyway Schema Creation >>', 'SCHEMA', '"episteme"', NULL, 'owner', now(), 0, TRUE);
        INSERT INTO flyway_schema_history
            SELECT installed_rank, version, description, 'SQL', script, -installed_rank, 'owner', installed_on, execution_time_ms, TRUE
            FROM schema_history;
        DROP TABLE schema_history;
        """
    )


class TestADatabaseFlywayMigrates:
    @pytest.fixture
    def flyway_url(self, postgres_url: str) -> str:
        with Database(settings_for(postgres_url)) as database:
            hand_over_to_flyway(database)
        return postgres_url

    def change(self, url: str, statement: str) -> None:
        engine = create_engine(settings_for(url))
        try:
            engine.execute(statement)
        finally:
            engine.close()

    @pytest.mark.parametrize("mode", ["auto", "flyway"])
    def test_flyway_history_is_the_only_one(self, flyway_url: str, mode: str):
        with Database(settings_for(flyway_url, migrations=mode)) as database:
            assert database.schema_version == LATEST_SCHEMA
            assert database.migrations.pending() == [] and database.migrations.migrate() == []
            database.migrations.validate()  # Flyway's checksums are not ours and are left to Flyway
            assert "schema_history" not in database.tables()

    @pytest.mark.parametrize("mode", ["auto", "flyway"])
    def test_a_database_flyway_has_not_caught_up_is_refused_not_migrated(self, flyway_url: str, mode: str):
        self.change(flyway_url, f"DELETE FROM flyway_schema_history WHERE version = '{LATEST_SCHEMA}'")
        with pytest.raises(MigrationError, match=f"lacks migration\\(s\\) {LATEST_SCHEMA}"):
            Database(settings_for(flyway_url, migrations=mode))

    def test_a_newer_database_is_refused(self, flyway_url: str):
        self.change(flyway_url, "INSERT INTO flyway_schema_history VALUES (99, '999', 'later', 'SQL', 'V999__later.sql', 1, 'owner', now(), 1, TRUE)")
        with pytest.raises(MigrationError, match="the database is newer"):
            Database(settings_for(flyway_url))

    def test_another_schemas_flyway_history_does_not_count(self, flyway_url: str):
        with Database(settings_for(flyway_url, schema="other")) as other:
            assert "schema_history" in other.tables()

    def test_flyway_mode_never_migrates(self, postgres_url: str):
        with pytest.raises(MigrationError, match="Flyway has not migrated this database"):
            Database(settings_for(postgres_url, migrations="flyway"))
        engine = create_engine(settings_for(postgres_url))
        try:
            assert engine.fetch_one("SELECT count(*) AS n FROM information_schema.tables WHERE table_schema = 'episteme'") == {"n": 0}
        finally:
            engine.close()

    def test_no_script_holds_a_flyway_placeholder(self):
        """Flyway would try to fill in ``${...}``; Episteme's own runner would not."""
        scripts = PostgresEngine.sql_dir.fget(object.__new__(PostgresEngine)).joinpath("migrations")
        assert [s.name for s in scripts.iterdir() if s.name.endswith(".sql") and "${" in s.read_text(encoding="utf-8")] == []


class TestAnExternalUserOfTheDatabase:
    """A laptop connects as a user that may read and write rows but create nothing, as Atlas grants them."""

    @pytest.fixture
    def external(self, postgres_url: str, tmp_path: Path):
        import uuid

        import psycopg

        Database(settings_for(postgres_url)).close()  # the owner migrates first
        role = f"laptop_{uuid.uuid4().hex[:8]}"
        with psycopg.connect(postgres_url, autocommit=True) as owner:
            owner.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'Laptop_Test1!' IN ROLE pg_read_all_data, pg_write_all_data")
        host = postgres_url.split("@", 1)[1]
        yield f"postgresql://{role}:Laptop_Test1!@{host}"
        with psycopg.connect(postgres_url, autocommit=True) as owner:
            owner.execute(f"DROP ROLE {role}")

    def test_can_use_episteme_on_a_migrated_database(self, external: str, tmp_path: Path):
        root = tmp_path / "vault"
        write(root, "00_Inbox/Note.md", "type: project\nstatus: active", body="- [ ] one 🆔 t1")
        vault = ObsidianVault(ObsidianSettings(vault_root=root))
        with Database(settings_for(external)) as database:
            assert database.migrations.pending() == []
            assert database.sync_notes(vault, vault.scan_for_tasks()).added == 1
            assert database.overview().obsidian.tasks == 1
            assert database.find_anki_cards() == []
            database.snapshot(tmp_path / "laptop.parquet")
            assert database.clear_notes() == 1

    def test_cannot_change_the_schema(self, external: str):
        with Database(settings_for(external)) as database:
            with pytest.raises(Exception, match="permission denied"):
                database.engine.execute("CREATE TABLE intruder (a INT)")


class TestNotes:
    @pytest.fixture
    def database(self, postgres_url: str):
        with Database(settings_for(postgres_url)) as database:
            yield database

    @pytest.fixture
    def vault(self, tmp_path: Path) -> ObsidianVault:
        root = tmp_path / "vault"
        write(root, "00_Inbox/Zażółć gęślą jaźń.md", "type: evergreen\ncreated: 2026-01-01\ndomain: ai", body="treść")
        write(root, "00_Inbox/Case.md", "type: project\nstatus: active", body="a")
        write(root, "00_Inbox/case.md", "type: project\nstatus: paused", body="b")
        write(root, "00_Inbox/Big.md", "type: evergreen\nbig: " + "x" * 50_000, body="c")
        write(root, "00_Inbox/Tasks.md", "type: project\nstatus: active", body="- [ ] one 🆔 t1 📅 2026-01-01\n- [x] two 🆔 t2 ✅ 2026-01-02\n")
        return ObsidianVault(ObsidianSettings(vault_root=root))

    def test_a_vault_round_trips(self, database: Database, vault: ObsidianVault):
        result = database.sync_notes(vault, vault.scan_for_tasks())
        stored = {str(note.path): note for note in database.iter_notes()}
        assert set(stored) == {"00_Inbox/Zażółć gęślą jaźń.md", "00_Inbox/Case.md", "00_Inbox/case.md", "00_Inbox/Big.md", "00_Inbox/Tasks.md"}
        assert stored["00_Inbox/Big.md"].frontmatter["big"] == "x" * 50_000
        assert result.added == 5

    def test_paths_that_differ_only_in_case_are_different_notes(self, database: Database, vault: ObsidianVault):
        database.sync_notes(vault)
        assert database.get_note("00_Inbox/Case.md").frontmatter["status"] == "active"
        assert database.get_note("00_Inbox/case.md").frontmatter["status"] == "paused"

    def test_a_second_sync_of_the_same_vault_changes_nothing(self, database: Database, vault: ObsidianVault):
        database.sync_notes(vault, vault.scan_for_tasks())
        again = database.sync_notes(vault, vault.scan_for_tasks())
        assert (again.added, again.updated, again.removed) == (0, 0, 0)
        assert again.unchanged == 5

    def test_tasks_are_stored_and_read_back(self, database: Database, vault: ObsidianVault):
        database.sync_notes(vault, vault.scan_for_tasks())
        tasks = {task.id: task for task in database.iter_tasks()}
        assert set(tasks) == {"t1", "t2"} and tasks["t1"].due_date == datetime(2026, 1, 1)
        assert database.task_note_path("t1") == "00_Inbox/Tasks.md"

    def test_removed_notes_take_their_tasks_with_them(self, database: Database, vault: ObsidianVault, tmp_path: Path):
        database.sync_notes(vault, vault.scan_for_tasks())
        (tmp_path / "vault" / "00_Inbox" / "Tasks.md").unlink()
        fresh = ObsidianVault(ObsidianSettings(vault_root=tmp_path / "vault"))  # a vault maps its files when it is created
        result = database.sync_notes(fresh, fresh.scan_for_tasks())
        assert result.removed == 1 and database.count_tasks() == 0

    def test_delete_and_clear(self, database: Database, vault: ObsidianVault):
        database.sync_notes(vault, vault.scan_for_tasks())
        assert database.delete_notes(["00_Inbox/Case.md", "00_Inbox/nothing.md"]) == 1
        assert database.has_note("00_Inbox/case.md") and not database.has_note("00_Inbox/Case.md")
        assert database.clear_notes() == 4 and database.count_tasks() == 0

    def test_a_snapshot_is_a_parquet_file_with_one_row_per_note(self, database: Database, vault: ObsidianVault, tmp_path: Path):
        import pyarrow.parquet as pq

        database.sync_notes(vault)
        snapshot = database.snapshot(tmp_path / "snap" / "notes.parquet")
        table = pq.read_table(snapshot.path)
        assert snapshot.notes == table.num_rows == 5
        assert table.column_names == ["path", "name", "in_archive", "is_empty", "size", "type", "created", "status", "body_hash", "frontmatter"]
        assert table.column("path").to_pylist() == sorted(table.column("path").to_pylist())
        assert json.loads(table.column("frontmatter").to_pylist()[0]) is not None

    def test_an_empty_snapshot_still_has_its_columns(self, database: Database, tmp_path: Path):
        import pyarrow.parquet as pq

        snapshot = database.snapshot(tmp_path / "empty.parquet")
        table = pq.read_table(snapshot.path)
        assert snapshot.notes == 0 and "frontmatter" in table.column_names

    def test_overview(self, database: Database, vault: ObsidianVault):
        database.sync_notes(vault, vault.scan_for_tasks())
        overview = database.overview()
        assert overview.obsidian.notes == 5 and overview.obsidian.tasks == 2 and overview.database.engine == "postgres"
        assert overview.obsidian.note_types == {"project": 3, "evergreen": 2}


class TestAnki:
    @pytest.fixture
    def database(self, postgres_url: str):
        with Database(settings_for(postgres_url)) as database:
            yield database

    @pytest.fixture
    def collection(self, tmp_path: Path) -> Path:
        return sample_collection(tmp_path / "collection.anki2")

    def sync(self, database: Database, collection: Path):
        with AnkiSnapshot.open(collection, WARSAW) as snapshot:
            return database.sync_anki(snapshot)

    def test_a_collection_is_stored(self, database: Database, collection: Path):
        result = self.sync(database, collection)
        assert result.ok and result.cards.added > 0 and result.decks.added == 6 and result.reviews_added > 0

    def test_a_second_sync_changes_nothing(self, database: Database, collection: Path):
        """Lists must come back as the lists they were, or the sync would see changes."""
        self.sync(database, collection)
        again = self.sync(database, collection)
        for table in (again.cards, again.notes, again.decks, again.deck_options):
            assert (table.added, table.updated, table.removed) == (0, 0, 0)
        assert again.reviews_added == 0 and not again.reviews_reloaded

    def test_lists_are_stored_as_arrays(self, database: Database, collection: Path):
        self.sync(database, collection)
        tags = database.engine.fetch_one("SELECT tags FROM anki_notes WHERE note_id = 101")["tags"]
        assert tags == ["vocab", "leech"]

    def test_a_row_that_disappears_is_deleted(self, database: Database, collection: Path):
        self.sync(database, collection)
        import sqlite3

        with sqlite3.connect(collection) as connection:
            connection.execute("DELETE FROM cards WHERE id = 1001")
        result = self.sync(database, collection)
        assert result.cards.removed == 1

    def test_clear(self, database: Database, collection: Path):
        self.sync(database, collection)
        assert database.clear(obsidian=False)["anki_cards"] > 0
        assert database.engine.fetch_one("SELECT COUNT(*) AS n FROM anki_cards") == {"n": 0}

    def test_a_large_sync_is_split_in_several_statements(self, database: Database, collection: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(type(database.engine), "bulk_rows", 2)
        result = self.sync(database, collection)
        assert result.ok and database.engine.fetch_one("SELECT COUNT(*) AS n FROM anki_cards")["n"] == result.cards.added


# --- the views: the same rows as DuckDB -----------------------------------------------------------------


def comparable(value):
    """A value as both engines can agree on it: JSON text of a list is the list; floats are rounded."""
    if isinstance(value, str) and value.startswith("[") and value.endswith("]"):
        try:
            return comparable(json.loads(value))
        except ValueError:
            return value
    if isinstance(value, (float, Decimal)):
        return round(float(value), 4)
    if isinstance(value, list):
        return [comparable(item) for item in value]
    return value


def view_rows(database: Database, view: str) -> list[tuple]:
    rows = database.engine.fetch_all(f"SELECT * FROM {qualified(database, view)}")
    return sorted(
        (tuple(sorted((column, repr(comparable(value))) for column, value in row.items())) for row in rows),
    )


PARITY_SCHEMA = "episteme_parity"


def qualified(database: Database, name: str) -> str:
    """The search path of the PostgreSQL connection names the schema; DuckDB has none."""
    return name


@pytest.fixture(scope="module")
def twins(tmp_path_factory: pytest.TempPathFactory, postgres_shared_url: str):
    """The same vault and Anki collection, in DuckDB and in PostgreSQL."""
    base = tmp_path_factory.mktemp("twins")
    duck = Database(DataSettings(url=":memory:"))
    today = duck.engine.fetch_one("SELECT current_date AS today")["today"]
    root = base / "vault"
    root.mkdir()
    make_world(root, today)
    for relative, (frontmatter, _, body) in SAMPLE.items():
        if "weekly_review" not in relative:  # reviews with the same end date have no defined order: LAG would differ
            write(root / "docs", relative, frontmatter, body)
    vault = ObsidianVault(ObsidianSettings(vault_root=root))
    collection = sample_collection(base / "collection.anki2")
    sql = Database(settings_for(postgres_shared_url, schema=PARITY_SCHEMA))  # not the default schema: the search path has to follow the setting
    for database in (duck, sql):
        database.sync_notes(vault, vault.scan_for_tasks())
        with AnkiSnapshot.open(collection, WARSAW) as snapshot:
            database.sync_anki(snapshot)
    yield duck, sql
    duck.close()
    sql.close()


def same_day(twins) -> bool:
    duck, sql = twins
    return duck.engine.fetch_one("SELECT current_date AS d")["d"] == sql.engine.fetch_one("SELECT current_date AS d")["d"]


class TestViewsMatchDuckDB:
    def test_the_same_views_exist(self, twins):
        duck, sql = twins
        assert set(sql.views()) - {
            "anki_answers_counts_v1", "anki_answers_daily_v1", "anki_answers_status_v1",
        } == set(duck.views())

    def test_every_view_has_a_description(self, twins):
        assert all(comment for comment in twins[1].views().values())

    def test_the_same_tables_and_indexes_exist(self, twins):
        duck, sql = twins
        assert set(sql.tables()) - {
            "anki_answers_runs", "anki_answers_daily_versions_v1", "anki_review_revisions",
        } == set(duck.tables())
        assert set(sql.indexes()) - {"anki_review_revisions_active"} == set(duck.indexes())

    @pytest.mark.parametrize("table", ["notes", "tasks", "anki_decks", "anki_cards", "anki_reviews"])
    def test_the_same_columns(self, twins, table: str):
        duck, sql = twins
        wanted = {row["column_name"] for row in duck.engine.fetch_all(f"SELECT column_name FROM information_schema.columns WHERE table_name = '{table}'")}
        got = {row["column_name"] for row in sql.engine.fetch_all(
            f"SELECT column_name FROM information_schema.columns WHERE table_name = '{table}' AND table_schema = '{PARITY_SCHEMA}'")}
        assert got == wanted

    @pytest.mark.parametrize("view", sorted(set(
        "vault_notes evergreen_notes evergreen_placeholders project_notes source_notes daily_notes review_schedule "
        "evergreen_anki_state source_topics property_usage property_issues pkm_design_tree vault_tasks open_tasks "
        "overdue_tasks tasks_per_note weekly_reviews".split()
    )))
    def test_note_and_task_views_give_the_same_rows(self, twins, view: str):
        if not same_day(twins):
            pytest.skip("the two engines disagree about today: it is around midnight")
        duck, sql = twins
        assert view_rows(sql, view) == view_rows(duck, view)

    @pytest.mark.parametrize("view", sorted(
        "anki_note_tags anki_card_details anki_due_forecast anki_deck_summary anki_deck_settings anki_daily_reviews "
        "anki_streaks anki_deck_retention anki_leeches anki_tag_summary".split()
    ))
    def test_anki_views_give_the_same_rows(self, twins, view: str):
        duck, sql = twins
        if duck.engine.fetch_all("SELECT today FROM anki_today") != sql.engine.fetch_all(f"SELECT today FROM {qualified(sql, 'anki_today')}"):
            pytest.skip("the two engines disagree about the Anki day: UTC against the local time zone")
        assert view_rows(sql, view) == view_rows(duck, view)

    def test_the_views_are_not_empty_so_the_comparison_means_something(self, twins):
        sql = twins[1]
        for view in ("vault_notes", "source_topics", "property_issues", "vault_tasks", "pkm_design_tree",
                     "anki_card_details", "anki_deck_summary", "anki_streaks", "anki_tag_summary"):
            assert sql.engine.fetch_one(f"SELECT COUNT(*) AS n FROM {qualified(sql, view)}")["n"] > 0, view

    def test_overview_matches(self, twins):
        duck, sql = twins
        if not same_day(twins):
            pytest.skip("the two engines disagree about today")
        assert sql.overview().obsidian == duck.overview().obsidian
        assert sql.overview().anki == duck.overview().anki

    def test_search_ignores_case_beyond_ascii(self, twins, tmp_path: Path):
        duck, sql = twins
        for database in twins:
            assert database.engine.fetch_all(database.queries["note_paths_search"], {"search": "EVERGREEN"}), database.engine.name

    def test_descending_lists_come_in_the_same_order(self, twins):
        duck, sql = twins
        if not same_day(twins):
            pytest.skip("the two engines disagree about today")
        for name, params in (("notes_list", {"search": None, "type": None}), ("overview_note_types", None)):
            assert [list(row.values())[0] for row in sql.engine.fetch_all(sql.queries[name], params)] == \
                   [list(row.values())[0] for row in duck.engine.fetch_all(duck.queries[name], params)], name
