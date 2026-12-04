"""Silver for Anki, on PostgreSQL, from the sample collection."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from anki_collection import local_ms, sample_collection, text, uint

from episteme import bronze, silver, silver_anki
from episteme.anki import AnkiSnapshot
from episteme.database import Database
from episteme.settings import DataSettings

FIRST = datetime(2023, 3, 16, 12, tzinfo=UTC)


@pytest.fixture
def database(postgres_url):
    with Database(DataSettings(engine="postgres", url=postgres_url)) as database:
        yield database


@pytest.fixture
def collection(tmp_path):
    path = sample_collection(tmp_path / "source.anki2")
    edit(path, "INSERT INTO fields VALUES (1, 0, 'Front', x''), (1, 1, 'Back', x'')",
         "INSERT INTO fields VALUES (2, 0, 'Text', x'')")
    with connect(path) as db:
        db.execute("UPDATE notetypes SET config = ? WHERE id = 2", (uint(1, 1),))
        db.execute("INSERT INTO templates VALUES (1, 0, 'Card 1', 0, 0, ?)", (text(1, "{{Front}}"),))
        db.execute("UPDATE notes SET flds = '<b>Kot</b>' || char(31) || 'cat' WHERE id IN (101, 103)")
    return path


def connect(path):
    db = sqlite3.connect(path)
    db.create_collation("unicase", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
    return db


def edit(path, *statements):
    with connect(path) as db:
        for statement in statements:
            db.execute(statement)


def take(database, path, at):
    source = bronze.Input("anki", bronze.sha256(path.read_bytes()), at)
    with AnkiSnapshot.open(path) as snapshot:
        bronze.load(database.engine, source, bronze.anki_records(snapshot), at)
    return silver.load(database.engine)


def rows(database, sql, **values):
    return database.engine.fetch_all(sql, values or None)


def one(database, sql, **values):
    (row,) = rows(database, sql, **values)
    return row


REVIEWS = """SELECT f.review_id, d.date_label AS day, h.hour_label AS hour, r.rating_label AS rating,
    f.card_sk, now.card_label AS card, now.is_inferred, was.card_label AS card_was, k.deck_label AS deck,
    f.interval_days, f.duration_ms
    FROM silver.fact_review f
    JOIN silver.dim_date d USING (date_sk) JOIN silver.dim_hour h USING (hour_sk)
    JOIN silver.dim_rating r USING (rating_sk)
    JOIN silver.card_current now ON now.card_key = f.card_key
    JOIN silver.dim_card was ON was.card_sk = f.card_sk
    JOIN silver.dim_deck k ON k.deck_sk = f.deck_sk
    WHERE NOT f.is_deleted ORDER BY f.review_id"""


def test_the_first_load(database, collection, monkeypatch):
    monkeypatch.setattr(silver_anki, "REVIEW_BATCH", 4)
    monkeypatch.setattr(silver_anki, "NOTE_BATCH", 2)
    assert take(database, collection, FIRST).anki == 1
    assert silver.load(database.engine).anki == 0
    found = rows(database, REVIEWS)
    assert len(found) == 9
    # 03:30 on 10 March belongs to the Anki day before; every old review is "as is" only.
    assert (found[1]["day"], found[1]["hour"], found[1]["rating"]) == ("9 Mar 2023", "03:00", "Again")
    assert {row["card_sk"] for row in found} == {-1} and {row["deck"] for row in found} == {"Unknown"}
    assert found[1]["interval_days"] == pytest.approx(600 / 86400)
    assert [row["rating"] for row in found if row["duration_ms"] == 0] == ["Not applicable"]
    assert [row["card"].startswith("Deleted card (added 1 Jan 1970") for row in found if row["is_inferred"]] == [True]
    labels = [row["card_label"] for row in rows(database, "SELECT card_label FROM silver.card_current")]
    assert len(labels) == len(set(labels)) == 11  # nine cards, the deleted one, Unknown
    kot = rows(database, "SELECT anki_note_label AS l FROM silver.anki_note_current WHERE title = 'Kot' ORDER BY note_id")
    assert [row["l"] for row in kot] == ["Kot (added 1 Jan 1970 01:00:00.101)", "Kot (added 1 Jan 1970 01:00:00.103)"]
    assert one(database, "SELECT deck_label, root_deck_label, depth, new_per_day FROM silver.deck_current WHERE deck_id = 11") == {
        "deck_label": "Languages :: Polish", "root_deck_label": "Languages", "depth": 2, "new_per_day": 3}
    assert one(database, """SELECT p.deck_label FROM silver.deck_current c JOIN silver.deck_current p
        ON p.deck_key = c.parent_deck_key WHERE c.deck_id = 11""")["deck_label"] == "Languages"
    # The card in a filtered deck belongs to its home deck.
    assert one(database, "SELECT deck_id FROM silver.card_current WHERE card_id = 1007")["deck_id"] == 11
    states = one(database, """SELECT count(*) AS n, count(*) FILTER (WHERE k.change_kind_label = 'Baseline') AS baseline,
        count(*) FILTER (WHERE a.card_availability_label = 'Suspended') AS suspended
        FROM silver.fact_card_change f JOIN silver.dim_change_kind k USING (change_kind_sk)
        JOIN silver.dim_card_availability a USING (card_availability_sk)""")
    assert states == {"n": 9, "baseline": 9, "suspended": 1}
    vocab = one(database, """SELECT count(*) AS notes FROM silver.bridge_anki_note_tag b
        JOIN silver.anki_tag_current t ON t.anki_tag_key = b.anki_tag_key WHERE t.anki_tag = 'vocab'""")
    assert vocab == {"notes": 2}


def test_changes_make_versions_and_reviews_see_the_card_of_their_time(database, collection):
    take(database, collection, FIRST)
    between = local_ms(2023, 3, 16, 20)
    edit(collection,
         "UPDATE cards SET did = 12, reps = 13 WHERE id = 1001",
         "DELETE FROM cards WHERE id = 1003",
         "UPDATE notes SET flds = 'Pies' || char(31) || 'dog', tags = ' animal ' WHERE id = 101",
         f"INSERT INTO revlog VALUES ({between}, 1001, 0, 3, 5, 1, 2500, 100, 1)")
    take(database, collection, FIRST + timedelta(days=1))
    later = local_ms(2023, 3, 17, 20)
    edit(collection, f"INSERT INTO revlog VALUES ({later}, 1001, 0, 4, 9, 5, 2500, 100, 1)")
    take(database, collection, FIRST + timedelta(days=2))
    found = {row["review_id"]: row for row in rows(database, REVIEWS)}
    # Reviewed after the first input and before the second: the card as it was then, in its old deck.
    assert found[between]["deck"] == "Languages" and found[between]["card_was"].startswith("Kot")
    assert found[later]["deck"] == "Programming" and found[later]["card_was"].startswith("Pies")
    assert found[later]["card"] == found[later]["card_was"]
    versions = rows(database, "SELECT card_label, is_current FROM silver.dim_card WHERE card_id = 1001 ORDER BY valid_from")
    assert [row["is_current"] for row in versions] == [False, True]
    gone = one(database, "SELECT is_deleted, is_inferred FROM silver.card_current WHERE card_id = 1003")
    assert gone == {"is_deleted": True, "is_inferred": False}
    kinds = rows(database, """SELECT k.change_kind_label AS kind, count(*) AS n FROM silver.fact_card_change f
        JOIN silver.dim_change_kind k USING (change_kind_sk) GROUP BY 1 ORDER BY 1""")
    assert kinds == [{"kind": "Baseline", "n": 9}, {"kind": "Changed", "n": 1}, {"kind": "Removed", "n": 1}]
    # The other note called Kot no longer needs telling apart.
    assert one(database, "SELECT anki_note_label AS l FROM silver.anki_note_current WHERE note_id = 103")["l"] == "Kot"
    tags = {row["t"]: row["is_deleted"] for row in rows(database, "SELECT anki_tag AS t, is_deleted FROM silver.anki_tag_current WHERE anki_tag IS NOT NULL")}
    assert tags["animal"] is False and tags["leech"] is True


def test_a_failing_ingestion_keeps_those_before_it(database, collection, monkeypatch):
    take(database, collection, FIRST)
    edit(collection, "UPDATE cards SET reps = reps + 1 WHERE id = 1001")

    def broken(self, baseline):
        raise RuntimeError("stop")

    monkeypatch.setattr(silver_anki._Run, "card_changes", broken)
    with pytest.raises(RuntimeError, match="stop"):
        take(database, collection, FIRST + timedelta(days=1))
    assert len(silver_anki.pending(database.engine)) == 1
    assert one(database, "SELECT count(*) AS n FROM silver.dim_card WHERE card_id = 1001")["n"] == 1


def test_inputs_without_text_come_first_and_the_text_makes_new_versions(database, collection):
    """The first bronze loads kept neither note text nor the parts of a note type."""
    with AnkiSnapshot.open(collection) as snapshot:
        records = list(bronze.anki_records(snapshot))
    old = []
    for record in records:
        payload = {name: value for name, value in record.payload.items()
                   if name not in {"body_hash", "lossy", "fields", "templates"}
                   and not (record.entity == "note_type" and name in {"config_b64", "decoded"})}
        old.append(bronze.Record(record.entity, record.key, payload))
    bronze.load(database.engine, bronze.Input("anki", "0" * 64, FIRST), old, FIRST)
    silver.load(database.engine)
    card = "SELECT card_label FROM silver.card_current WHERE card_id = 1001"
    assert one(database, card)["card_label"].startswith("Card without text (added ")
    take(database, collection, FIRST + timedelta(days=1))
    assert one(database, card)["card_label"].startswith("Kot")
    assert one(database, "SELECT count(*) AS n FROM silver.fact_card_change")["n"] == 9
    assert one(database, "SELECT count(*) AS n FROM silver.fact_review WHERE NOT is_deleted")["n"] == 9
