"""The Anki reader: the copy it reads, and that the collection is never written to."""

import sqlite3
from pathlib import Path

import pytest

from anki_collection import WARSAW, CollectionBuilder, sample_collection
from episteme.anki import AnkiSnapshot, UnsupportedAnkiSchemaError


@pytest.fixture
def collection(tmp_path: Path) -> Path:
    return sample_collection(tmp_path / "collection.anki2")


@pytest.fixture
def snapshot(collection: Path):
    with AnkiSnapshot.open(collection, WARSAW) as snapshot:
        yield snapshot


def cards(snapshot: AnkiSnapshot) -> int:
    return sum(entity == "card" for entity, _, _ in snapshot.source_records())


class TestDecks:
    def test_decks_with_their_tree_and_options(self, snapshot: AnkiSnapshot):
        decks = {deck.name: deck for deck in snapshot.decks()}
        assert set(decks) == {"Default", "Languages", "Languages::Polish", "Programming", "Empty", "Custom study"}
        assert decks["Languages"].parent_name is None
        assert decks["Languages::Polish"].parent_name == "Languages"
        assert decks["Languages::Polish"].options_id == 2

    def test_a_deck_s_own_limits_override_the_preset(self, snapshot: AnkiSnapshot):
        decks = {deck.name: deck for deck in snapshot.decks()}
        polish, programming, languages = decks["Languages::Polish"], decks["Programming"], decks["Languages"]
        assert (polish.new_limit, polish.review_limit, polish.desired_retention) == (3, None, 0.8)
        assert (programming.new_limit, programming.review_limit) == (None, 30)
        assert (languages.new_limit, languages.review_limit, languages.desired_retention) == (None, None, None)

    def test_a_filtered_deck_has_no_options(self, snapshot: AnkiSnapshot):
        custom = next(deck for deck in snapshot.decks() if deck.name == "Custom study")
        assert custom.is_filtered is True and custom.options_id is None
        assert not any(deck.is_filtered for deck in snapshot.decks() if deck.name != "Custom study")


class TestDeckOptions:
    @pytest.fixture
    def options(self, snapshot: AnkiSnapshot) -> dict:
        return {preset.name: preset for preset in snapshot.deck_options()}

    def test_the_presets(self, options: dict):
        assert set(options) == {"Default", "Strict"}

    def test_the_limits_steps_and_intervals(self, options: dict):
        default = options["Default"]
        assert (default.new_per_day, default.reviews_per_day) == (20, 200)
        assert default.learn_steps_minutes == [1.0, 10.0] and default.relearn_steps_minutes == [10.0]
        assert (default.graduating_interval_good_days, default.graduating_interval_easy_days) == (1, 4)
        assert default.maximum_interval_days == 36500
        assert default.initial_ease_percent == 250
        assert (default.easy_multiplier, default.hard_multiplier, default.interval_multiplier) == (1.3, 1.2, 1.0)

    def test_the_leech_rules(self, options: dict):
        assert (options["Default"].leech_threshold, options["Default"].leech_action) == (8, "tag_only")
        assert (options["Strict"].leech_threshold, options["Strict"].leech_action) == (4, "suspend")

    def test_the_orders_are_named(self, options: dict):
        assert (options["Default"].review_order, options["Default"].new_card_gather_priority) == ("day", "deck")
        assert (options["Strict"].review_order, options["Strict"].new_card_gather_priority) == ("intervals_ascending", "lowest_position")

    def test_the_options_that_are_off_are_off(self, options: dict):
        assert options["Default"].bury_new is False and options["Strict"].bury_new is True

    def test_desired_retention_is_the_number_that_was_set(self, options: dict):
        assert (options["Default"].desired_retention, options["Strict"].desired_retention) == (0.9, 0.95)

    def test_fsrs_parameters_and_their_version(self, options: dict):
        assert options["Default"].fsrs_params == [] and options["Default"].fsrs_params_version is None
        assert options["Strict"].fsrs_params == [0.5, 1.5, 2.5] and options["Strict"].fsrs_params_version == 6

    def test_a_date_before_which_the_history_is_ignored(self, options: dict):
        assert (options["Default"].ignore_revlogs_before, options["Strict"].ignore_revlogs_before) == (None, "2022-01-01")

    def test_older_fsrs_parameters_are_used_when_there_are_no_newer(self, tmp_path: Path):
        builder = CollectionBuilder(tmp_path / "c.anki2").add_options(1, "Old", fsrs_params_5=[1.0] * 19)
        builder.add_options(2, "Older", fsrs_params_4=[2.0] * 17)
        with AnkiSnapshot.open(builder.build(), WARSAW) as snapshot:
            options = {preset.name: preset for preset in snapshot.deck_options()}
        assert (options["Old"].fsrs_params_version, len(options["Old"].fsrs_params)) == (5, 19)
        assert (options["Older"].fsrs_params_version, len(options["Older"].fsrs_params)) == (4, 17)


class TestTheCollectionIsOnlyRead:
    def test_it_is_not_changed(self, collection: Path):
        before = (collection.read_bytes(), collection.stat().st_mtime_ns)
        with AnkiSnapshot.open(collection, WARSAW) as snapshot:
            list(snapshot.source_records())
        assert (collection.read_bytes(), collection.stat().st_mtime_ns) == before
        assert sorted(path.name for path in collection.parent.iterdir()) == ["collection.anki2"]  # no journal, no copy left behind

    def test_the_snapshot_does_not_depend_on_the_file_afterwards(self, collection: Path):
        with AnkiSnapshot.open(collection, WARSAW) as snapshot:
            collection.unlink()
            assert cards(snapshot) == 9

    def test_a_snapshot_is_consistent_with_the_moment_it_was_taken(self, collection: Path):
        with AnkiSnapshot.open(collection, WARSAW) as snapshot:
            writer = sqlite3.connect(collection)
            writer.execute("DELETE FROM cards")
            writer.commit()
            writer.close()
            assert cards(snapshot) == 9

    def test_an_exclusive_lock_by_anki_is_worked_around(self, collection: Path):
        """Anki keeps the collection open in WAL mode with an exclusive lock, and its recent writes only in the log."""
        anki = sqlite3.connect(collection)
        anki.execute("PRAGMA journal_mode = wal")
        anki.execute("PRAGMA locking_mode = exclusive")
        anki.execute("UPDATE cards SET lapses = 77 WHERE id = 1003")  # written to the log, not yet to the file
        anki.commit()
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                sqlite3.connect(f"{collection.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1).execute("SELECT 1 FROM cards").fetchall()
            with AnkiSnapshot.open(collection, WARSAW) as snapshot:
                assert {p["id"]: p["lapses"] for entity, _, p in snapshot.source_records() if entity == "card"}[1003] == 77
        finally:
            anki.close()

    def test_a_file_that_is_not_a_collection_is_an_error(self, tmp_path: Path):
        path = tmp_path / "notes.txt"
        path.write_text("not a database" * 100)
        with pytest.raises(sqlite3.DatabaseError):
            AnkiSnapshot.open(path, WARSAW)

    def test_a_database_that_is_not_a_collection_is_an_error(self, tmp_path: Path):
        path = tmp_path / "other.sqlite"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE t (a)")
        connection.commit()
        connection.close()
        with pytest.raises(UnsupportedAnkiSchemaError, match="not an Anki collection"):
            AnkiSnapshot.open(path, WARSAW)

    def test_an_old_collection_is_refused_with_what_to_do(self, tmp_path: Path):
        path = CollectionBuilder(tmp_path / "old.anki2", version=11).build()
        with pytest.raises(UnsupportedAnkiSchemaError, match=r"schema 11.*Open it in a recent Anki"):
            AnkiSnapshot.open(path, WARSAW)
