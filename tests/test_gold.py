"""The gold layer, on PostgreSQL, from the sample collection."""

from datetime import date, timedelta

from test_silver_anki import FIRST, collection, edit, one, rows, take  # noqa: F401
from test_silver_vault import VAULT, database, take as take_vault  # noqa: F401
from anki_collection import local_ms

from episteme import anki_answers, silver
from episteme.anki_answers import Publication
from episteme.bronze import sha256

DAYS = "SELECT day, answers, coverage FROM gold.anki_answers_daily ORDER BY day"
BEFORE = "SELECT day, answers, coverage FROM anki_answers_daily_v1 ORDER BY day"


def both(database, path, days=0):
    """The same copy through the publication of version 1 and through bronze and silver."""
    at = FIRST + timedelta(days=days)
    anki_answers.publish_copy(database.engine, path, Publication("collection", sha256(path.read_bytes()), at), at)
    take(database, path, at)
    return rows(database, DAYS), rows(database, BEFORE)


def test_daily_answers_agree_with_version_1(database, collection):
    gold, before = both(database, collection)
    assert gold == before
    assert gold[0]["coverage"] == gold[-1]["coverage"] == "partial"
    assert {row["coverage"] for row in gold[1:-1]} == {"covered"}
    assert sum(row["answers"] for row in gold) == 8  # the manual entry does not count

    # A correction, a moved review, a new one, a deleted card and days without any.
    edit(collection,
         f"UPDATE revlog SET type = 4 WHERE id = {local_ms(2023, 3, 9, 10)}",
         f"UPDATE revlog SET id = {local_ms(2023, 3, 14, 12)} WHERE id = {local_ms(2023, 3, 15, 14)}",
         f"INSERT INTO revlog VALUES ({local_ms(2023, 3, 17, 3)}, 1001, 0, 3, 5, 1, 2500, 100, 1)",
         "DELETE FROM cards WHERE id = 1001")
    gold, before = both(database, collection, 4)
    assert gold == before
    found = {row["day"]: row["answers"] for row in gold}
    assert found[date(2023, 3, 16)] == 1 and found[date(2023, 3, 18)] == 0

    silver.rebuild(database.engine)
    assert rows(database, DAYS) == before


def test_a_new_rollover_hour_leaves_past_days_as_they_were(database, collection):
    first, _ = both(database, collection)
    edit(collection, "DELETE FROM config WHERE key = 'rollover'", "INSERT INTO config VALUES ('rollover', 0, 0, x'30')")
    gold, before = both(database, collection, 1)
    assert one(database, "SELECT rollover_hour FROM silver.anki_collection_current")["rollover_hour"] == 0
    old = {row["day"]: row["answers"] for row in first}
    assert {day: n for day, n in ((row["day"], row["answers"]) for row in gold) if day in old} == old
    assert [row["answers"] for row in before] != [row["answers"] for row in gold]  # version 1 moves them


def test_definitions_and_freshness_come_with_the_values(database, collection):
    assert rows(database, DAYS) == []
    assert {row["freshness"] for row in rows(database, "SELECT freshness FROM gold.source_freshness")} == {"missing"}
    take(database, collection, FIRST)
    take_vault(database, VAULT)
    found = {row["source_code"]: row for row in rows(database, "SELECT * FROM gold.source_freshness")}
    assert found["anki"]["freshness"] == "stale"  # observed in the past
    assert (found["anki"]["last_attempt_status"], found["anki"]["ingestions_waiting"],
            found["anki"]["open_findings"]) == ("Accepted", 0, 0)
    (metric,) = rows(database, "SELECT * FROM gold.metric")
    (row,) = rows(database, "SELECT DISTINCT metric_code, metric_version FROM gold.anki_answers_daily")
    assert (row["metric_code"], row["metric_version"]) == (metric["metric_code"], metric["metric_version"])
    assert rows(database, f"SELECT 1 FROM gold.{metric['relation_name']} LIMIT 1")
