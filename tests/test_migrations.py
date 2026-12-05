"""The migration runner, and a database Flyway migrates, on PostgreSQL."""

from pathlib import Path

import pytest

from episteme.database import MigrationError, Migrations, PostgresEngine, open_database
from episteme.database.models import AppliedMigration
from episteme.settings import DataSettings

REAL_SQL_DIR = Path(__file__).parents[1] / "src/episteme/database/sql/postgres"
LATEST_SCHEMA = "36"


class SandboxEngine(PostgresEngine):
    """An engine whose migrations come from a temporary folder."""

    migrations_from: Path

    @property
    def sql_dir(self) -> Path:
        return self.migrations_from


class Sandbox:
    """A temporary ``sql/postgres/`` folder (the real queries, custom migrations) and an empty database."""

    def __init__(self, tmp_path: Path, url: str):
        self.sql_dir = tmp_path / "sql"
        self.migrations_dir = self.sql_dir / "migrations"
        self.migrations_dir.mkdir(parents=True)
        for folder in ("queries", "admin"):
            (self.sql_dir / folder).mkdir()
            for script in (REAL_SQL_DIR / folder).iterdir():
                (self.sql_dir / folder / script.name).write_bytes(script.read_bytes())
        self.url = url
        self.engines: list[SandboxEngine] = []

    def script(self, name: str, sql: str) -> None:
        (self.migrations_dir / name).write_text(sql, encoding="utf-8")

    def migrations(self) -> Migrations:
        """Open a new connection and return its migration runner."""
        engine_class = type("Engine", (SandboxEngine,), {"migrations_from": self.sql_dir})
        engine = engine_class(self.url)
        self.engines.append(engine)
        return Migrations(engine)

    def close(self) -> None:
        for engine in self.engines:
            engine.close()


@pytest.fixture
def sandbox(tmp_path: Path, postgres_url: str):
    sandbox = Sandbox(tmp_path, postgres_url)
    yield sandbox
    sandbox.close()


def tables(migrations: Migrations) -> set[str]:
    return relations(migrations.engine, migrations.engine.schema)


def relations(engine: PostgresEngine, schema: str) -> set[str]:
    return {row["name"] for row in engine.fetch_all(
        "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = $schema", {"schema": schema})}


class TestMigrate:
    def test_applies_all_in_order(self, sandbox: Sandbox):
        sandbox.script("V2__second.sql", "CREATE TABLE second AS SELECT 1 AS a")
        sandbox.script("V1__first.sql", "CREATE TABLE first (a INTEGER)")
        migrations = sandbox.migrations()
        applied = migrations.migrate()
        assert [m.version for m in applied] == ["1", "2"]
        assert {"first", "second"} <= tables(migrations)

    def test_records_the_history(self, sandbox: Sandbox):
        sandbox.script("V1__create_things.sql", "CREATE TABLE things (a INTEGER)")
        migrations = sandbox.migrations()
        migrations.migrate()
        (record,) = migrations.applied()
        assert isinstance(record, AppliedMigration)
        assert (record.installed_rank, record.version, record.description) == (1, "1", "create things")
        assert record.script == "V1__create_things.sql"
        assert record.checksum == migrations.available()[0].checksum
        assert record.execution_time_ms >= 0
        assert record.installed_on is not None

    def test_ranks_follow_application_order(self, sandbox: Sandbox):
        for version in ("1", "2", "3"):
            sandbox.script(f"V{version}__m.sql", "SELECT 1")
        migrations = sandbox.migrations()
        migrations.migrate()
        assert [record.installed_rank for record in migrations.applied()] == [1, 2, 3]

    def test_second_run_applies_nothing(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER)")
        migrations = sandbox.migrations()
        migrations.migrate()
        assert migrations.migrate() == []
        assert len(migrations.applied()) == 1

    def test_pending_before_and_after(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        migrations = sandbox.migrations()
        assert [m.version for m in migrations.pending()] == ["1"]
        migrations.migrate()
        assert migrations.pending() == []

    def test_current_version(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        sandbox.script("V2_1__b.sql", "SELECT 1")
        sandbox.script("V2_10__c.sql", "SELECT 1")
        migrations = sandbox.migrations()
        assert migrations.current_version() is None
        migrations.migrate()
        assert migrations.current_version() == "2.10"

    def test_no_migrations_is_fine(self, sandbox: Sandbox):
        migrations = sandbox.migrations()
        assert migrations.migrate() == []
        assert migrations.current_version() is None

    def test_only_new_migrations_are_applied_later(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER)")
        sandbox.migrations().migrate()
        sandbox.script("V2__b.sql", "CREATE TABLE b (x INTEGER)")
        migrations = sandbox.migrations()
        assert [m.version for m in migrations.migrate()] == ["2"]
        assert [record.installed_rank for record in migrations.applied()] == [1, 2]

    def test_history_persists_across_connections(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER)")
        first = sandbox.migrations()
        first.migrate()
        first.engine.close()
        assert sandbox.migrations().applied()[0].version == "1"

    def test_multi_statement_scripts(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER);\nINSERT INTO a VALUES (1);\nINSERT INTO a VALUES (2);")
        migrations = sandbox.migrations()
        migrations.migrate()
        assert migrations.engine.fetch_one("SELECT count(*) AS count FROM a") == {"count": 2}

    def test_crlf_scripts_work(self, sandbox: Sandbox):
        (sandbox.migrations_dir / "V1__a.sql").write_bytes(b"CREATE TABLE a (x INTEGER);\r\nINSERT INTO a VALUES (1);\r\n")
        migrations = sandbox.migrations()
        migrations.migrate()
        assert "a" in tables(migrations)


class TestFailures:
    def test_failing_migration_leaves_no_trace(self, sandbox: Sandbox):
        sandbox.script("V1__ok.sql", "CREATE TABLE ok (x INTEGER)")
        sandbox.script("V2__bad.sql", "CREATE TABLE half (x INTEGER); SELECT * FROM does_not_exist;")
        migrations = sandbox.migrations()
        with pytest.raises(Exception):
            migrations.migrate()
        assert "half" not in tables(migrations)  # rolled back, including the DDL
        assert [record.version for record in migrations.applied()] == ["1"]  # earlier ones stay applied

    def test_can_retry_after_fixing_the_script(self, sandbox: Sandbox):
        sandbox.script("V1__bad.sql", "SELECT * FROM does_not_exist")
        migrations = sandbox.migrations()
        with pytest.raises(Exception):
            migrations.migrate()
        sandbox.script("V1__bad.sql", "CREATE TABLE fixed (x INTEGER)")
        retry = sandbox.migrations()
        assert [m.version for m in retry.migrate()] == ["1"]
        assert "fixed" in tables(retry)

    def test_modified_script_is_detected(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER)")
        sandbox.migrations().migrate()
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER, y INTEGER)")
        with pytest.raises(MigrationError, match="checksum mismatch"):
            sandbox.migrations().migrate()
        with pytest.raises(MigrationError, match="checksum mismatch"):
            sandbox.migrations().validate()

    def test_line_ending_change_is_not_a_modification(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER);\nSELECT 1;\n")
        sandbox.migrations().migrate()
        (sandbox.migrations_dir / "V1__a.sql").write_bytes(b"CREATE TABLE a (x INTEGER);\r\nSELECT 1;\r\n")
        sandbox.migrations().validate()

    def test_database_from_a_newer_version_is_detected(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        sandbox.script("V2__b.sql", "SELECT 1")
        sandbox.migrations().migrate()
        (sandbox.migrations_dir / "V2__b.sql").unlink()
        with pytest.raises(MigrationError, match="newer"):
            sandbox.migrations().migrate()

    def test_out_of_order_migration_is_detected(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        sandbox.script("V3__c.sql", "SELECT 1")
        sandbox.migrations().migrate()
        sandbox.script("V2__b.sql", "SELECT 1")
        with pytest.raises(MigrationError, match="out of order"):
            sandbox.migrations().migrate()

    def test_validation_failure_applies_nothing(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER)")
        sandbox.migrations().migrate()
        sandbox.script("V1__a.sql", "CREATE TABLE a (x INTEGER, y INTEGER)")
        sandbox.script("V2__b.sql", "CREATE TABLE b (x INTEGER)")
        migrations = sandbox.migrations()
        with pytest.raises(MigrationError):
            migrations.migrate()
        assert "b" not in tables(migrations)

    def test_migration_error_is_a_runtime_error(self):
        assert issubclass(MigrationError, RuntimeError)


class TestAvailable:
    def test_ordered_numerically(self, sandbox: Sandbox):
        for name in ("V10__j.sql", "V2__b.sql", "V1__a.sql", "V2_1__c.sql"):
            sandbox.script(name, "SELECT 1")
        assert [m.version for m in sandbox.migrations().available()] == ["1", "2", "2.1", "10"]

    def test_empty_folder(self, sandbox: Sandbox):
        assert sandbox.migrations().available() == []

    def test_ignores_files_that_are_not_sql(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        (sandbox.migrations_dir / "notes.txt").write_text("hi")
        (sandbox.migrations_dir / "V2__b.sql.bak").write_text("hi")
        assert [m.version for m in sandbox.migrations().available()] == ["1"]

    def test_invalid_name_raises(self, sandbox: Sandbox):
        sandbox.script("create_notes.sql", "SELECT 1")
        with pytest.raises(MigrationError, match="not a valid migration file name"):
            sandbox.migrations().available()

    def test_duplicate_version_raises(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        sandbox.script("V1_0__b.sql", "SELECT 1")  # version "1.0" is not "1": allowed
        sandbox.script("V1__c.sql", "SELECT 1")
        with pytest.raises(MigrationError, match="Version 1 is used by both"):
            sandbox.migrations().available()

    @pytest.mark.parametrize("name", ["R__views.sql", "U__undo.sql"])
    def test_repeatable_and_undo_scripts_are_rejected(self, sandbox: Sandbox, name: str):
        sandbox.script(name, "SELECT 1")
        with pytest.raises(MigrationError, match="not supported"):
            sandbox.migrations().available()

    def test_reports_checksums(self, sandbox: Sandbox):
        sandbox.script("V1__a.sql", "SELECT 1")
        sandbox.script("V2__b.sql", "SELECT 2")
        first, second = sandbox.migrations().available()
        assert first.checksum != second.checksum


class TestBundledMigrations:
    def test_all_apply_to_an_empty_database_and_a_second_open_changes_nothing(self, postgres_url: str):
        with open_database(DataSettings(url=postgres_url)) as engine:
            migrations = Migrations(engine)
            versions = [m.version_key for m in migrations.available()]
            assert versions == sorted(set(versions)) and migrations.current_version() == LATEST_SCHEMA
            assert migrations.migrate() == []

    def test_the_old_schema_holds_only_the_history(self, postgres_url: str):
        with open_database(DataSettings(url=postgres_url)) as engine:
            assert relations(engine, "episteme") == {"schema_history"}
            assert engine.fetch_all("SELECT proname FROM pg_proc WHERE pronamespace = 'episteme'::regnamespace") == []
            assert all(relations(engine, layer) for layer in ("bronze", "silver", "gold"))

    def test_the_drop_takes_nothing_along(self):
        script = (REAL_SQL_DIR / "migrations/V35__drop_old_layer.sql").read_text(encoding="utf-8")
        assert "CASCADE;" not in script and "DROP SCHEMA" not in script


def hand_over_to_flyway(engine: PostgresEngine) -> None:
    """Make a migrated database look as Flyway leaves one: its history table (with the row it adds for creating the
    schema, and checksums of its own) instead of the runner's."""
    engine.execute_script(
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
        with open_database(DataSettings(url=postgres_url)) as engine:
            hand_over_to_flyway(engine)
        return postgres_url

    def change(self, url: str, statement: str) -> None:
        engine = PostgresEngine.from_settings(DataSettings(url=url))
        try:
            engine.execute(statement)
        finally:
            engine.close()

    @pytest.mark.parametrize("mode", ["auto", "flyway"])
    def test_flyway_history_is_the_only_one(self, flyway_url: str, mode: str):
        with open_database(DataSettings(url=flyway_url, migrations=mode)) as engine:
            migrations = Migrations(engine)
            assert migrations.current_version() == LATEST_SCHEMA
            assert migrations.pending() == [] and migrations.migrate() == []
            migrations.validate()  # Flyway's checksums are not ours and are left to Flyway
            assert "schema_history" not in relations(engine, "episteme")

    @pytest.mark.parametrize("mode", ["auto", "flyway"])
    def test_a_database_flyway_has_not_caught_up_is_refused_not_migrated(self, flyway_url: str, mode: str):
        self.change(flyway_url, f"DELETE FROM flyway_schema_history WHERE version = '{LATEST_SCHEMA}'")
        with pytest.raises(MigrationError, match=f"lacks migration\\(s\\) {LATEST_SCHEMA}"):
            open_database(DataSettings(url=flyway_url, migrations=mode))

    def test_a_newer_database_is_refused(self, flyway_url: str):
        self.change(flyway_url, "INSERT INTO flyway_schema_history VALUES (99, '999', 'later', 'SQL', 'V999__later.sql', 1, 'owner', now(), 1, TRUE)")
        with pytest.raises(MigrationError, match="the database is newer"):
            open_database(DataSettings(url=flyway_url))

    def test_another_schemas_flyway_history_does_not_count(self, flyway_url: str):
        with open_database(DataSettings(url=flyway_url, schema="other")) as other:
            assert "schema_history" in relations(other, "other")

    def test_flyway_mode_never_migrates(self, postgres_url: str):
        with pytest.raises(MigrationError, match="Flyway has not migrated this database"):
            open_database(DataSettings(url=postgres_url, migrations="flyway"))
        engine = PostgresEngine.from_settings(DataSettings(url=postgres_url))
        try:
            assert engine.fetch_one("SELECT count(*) AS n FROM information_schema.tables WHERE table_schema = 'episteme'") == {"n": 0}
        finally:
            engine.close()

    def test_no_script_holds_a_flyway_placeholder(self):
        """Flyway would try to fill in ``${...}``; Episteme's own runner would not."""
        scripts = PostgresEngine.sql_dir.fget(object.__new__(PostgresEngine)).joinpath("migrations")
        assert [s.name for s in scripts.iterdir() if s.name.endswith(".sql") and "${" in s.read_text(encoding="utf-8")] == []
