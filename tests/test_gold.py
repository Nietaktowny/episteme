"""The gold layer, on PostgreSQL, from the sample collection."""

import json
from datetime import date, timedelta
from urllib.parse import urlsplit, urlunsplit

import pytest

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
    (metric,) = rows(database, "SELECT * FROM gold.metric WHERE metric_code = 'anki.answers.daily'")
    (row,) = rows(database, "SELECT DISTINCT metric_code, metric_version FROM gold.anki_answers_daily")
    assert (row["metric_code"], row["metric_version"]) == (metric["metric_code"], metric["metric_version"])
    assert rows(database, f"SELECT 1 FROM gold.{metric['relation_name']} LIMIT 1")


def by_day(database, sql):
    """day -> the other columns, of the rows that are not all zero."""
    found = {}
    for row in rows(database, sql):
        values = tuple(v for k, v in row.items() if k != "day")
        if any(values):
            found[row["day"].isoformat()[5:]] = values
    return found


def test_anki_metrics_against_hand_calculated_values(database, collection):
    take(database, collection, FIRST)
    assert by_day(database, "SELECT day, study_seconds, answers FROM gold.anki_study_time_daily") == {
        "03-09": (14, 2), "03-10": (5, 1), "03-11": (5, 1), "03-12": (10, 2), "03-15": (10, 2)}
    assert by_day(database, """SELECT day, reviews, reviews_recalled, mature_reviews, mature_reviews_recalled
                               FROM gold.anki_recall_daily""") == {
        "03-09": (2, 1, 0, 0), "03-11": (1, 1, 0, 0), "03-12": (1, 1, 0, 0), "03-15": (2, 1, 1, 1)}
    assert by_day(database, "SELECT day, cards_started FROM gold.anki_cards_started_daily") == {
        "03-09": (1,), "03-11": (1,), "03-12": (1,), "03-15": (1,)}
    decks = {(row["day"].day, row["deck_label"]): (row["answers"], row["reviews"], row["reviews_recalled"])
             for row in rows(database, "SELECT * FROM gold.anki_deck_activity_daily")}
    unknown = one(database, "SELECT deck_label FROM silver.deck_current WHERE deck_key = -1")["deck_label"]
    assert decks == {(9, "Languages"): (2, 2, 1), (10, "Languages"): (1, 0, 0), (11, "Languages :: Polish"): (1, 1, 1),
                     (12, "Languages :: Polish"): (1, 1, 1), (12, "Programming"): (1, 0, 0),
                     (15, "Languages :: Polish"): (1, 1, 1), (15, unknown): (1, 1, 0)}
    covered = one(database, "SELECT count(*) AS n FROM gold.anki_day")["n"]
    for relation in ("anki_study_time_daily", "anki_recall_daily", "anki_cards_started_daily"):
        assert one(database, f"SELECT count(*) AS n FROM gold.{relation}")["n"] == covered


TASKS = "10_Projects/TODOs.md"


def vault_rows(database, relation, *columns):
    return {(row["day"].isoformat()[5:], *(row[c] for c in columns[:-1])): row[columns[-1]]
            for row in rows(database, f"SELECT * FROM gold.{relation}")}


def test_vault_metrics_use_the_stated_date_else_the_observed_one(database):
    vault = dict(VAULT)
    vault[TASKS] = "- [ ] Write 🆔 aa1\n- [ ] Read 🆔 bb2\n- [x] Old 🆔 cc3\n- [x] Dated 🆔 dd4 ✅ 2026-10-20"
    take_vault(database, vault)  # 2 November
    assert vault_rows(database, "vault_tasks_completed_daily", "tasks_completed") == {("10-20",): 1}
    assert vault_rows(database, "vault_notes_created_daily", "note_type_label", "notes_created") == {
        ("11-01", "Project"): 1}
    assert vault_rows(database, "vault_notes_written_daily", "note_days") == {}  # the first load is no activity

    vault[TASKS] = "- [x] Write 🆔 aa1\n- [x] Read 🆔 bb2 ✅ 2026-11-02\n- [x] Old 🆔 cc3\n- [x] Dated 🆔 dd4 ✅ 2026-10-20"
    vault["30_Resources/Evergreen/Seen.md"] = "---\ntype: evergreen\n---\nNew."
    vault["30_Resources/Evergreen/Stated.md"] = "---\ntype: evergreen\ncreated: 2026-11-02\n---\nNew."
    take_vault(database, vault, 24)  # 3 November
    tasks = {(row["day"].isoformat()[5:], row["dated_by_vault"], row["dated_by_observation"])
             for row in rows(database, "SELECT * FROM gold.vault_tasks_completed_daily")}
    assert tasks == {("10-20", 1, 0), ("11-02", 1, 0), ("11-03", 0, 1)}
    notes = {(row["day"].isoformat()[5:], row["dated_by_vault"], row["dated_by_observation"])
             for row in rows(database, "SELECT * FROM gold.vault_notes_created_daily")}
    assert notes == {("11-01", 1, 0), ("11-02", 1, 0), ("11-03", 0, 1)}
    written = rows(database, "SELECT day, sum(note_days) AS n FROM gold.vault_notes_written_daily GROUP BY day")
    assert [(row["day"].day, row["n"]) for row in written] == [(3, 3)]  # two new notes and the changed task list

    # Reopened, then done again: the later day counts. A task taken out after it was done stays completed.
    vault[TASKS] = "- [ ] Write 🆔 aa1\n- [x] Old 🆔 cc3"
    take_vault(database, vault, 48)
    vault[TASKS] = "- [x] Write 🆔 aa1\n- [x] Old 🆔 cc3"
    take_vault(database, vault, 72)  # 5 November
    assert vault_rows(database, "vault_tasks_completed_daily", "tasks_completed") == {
        ("10-20",): 1, ("11-02",): 1, ("11-05",): 1}
    excluded = {row["metric_code"]: row["items"] for row in rows(database, "SELECT * FROM gold.metric_exclusion")}
    assert excluded["vault.tasks_completed.daily"] == 1  # done before anyone looked, without a date
    assert excluded["vault.notes_created.daily"] > 0
    days = {row["day"].isoformat()[5:]: row["coverage"] for row in rows(database, "SELECT * FROM gold.vault_dated_day")}
    assert min(days) == "10-20" and days["10-20"] == days["11-02"] == days["11-05"] == "partial"
    assert days["11-03"] == days["11-04"] == "covered"
    watched = [row["day"].day for row in rows(database, "SELECT day FROM gold.vault_observed_day ORDER BY day")]
    assert watched == [2, 3, 4, 5]

    before = [rows(database, f"SELECT * FROM gold.{name} ORDER BY 1, 11, 12") for name in
              ("vault_notes_created_daily", "vault_tasks_completed_daily", "vault_notes_written_daily")]
    silver.rebuild(database.engine)
    assert [rows(database, f"SELECT * FROM gold.{name} ORDER BY 1, 11, 12") for name in
            ("vault_notes_created_daily", "vault_tasks_completed_daily", "vault_notes_written_daily")] == before


def test_every_metric_can_be_queried_by_its_definition(database, collection):
    take(database, collection, FIRST)
    take_vault(database, VAULT)
    definitions = rows(database, "SELECT * FROM gold.metric JOIN gold.metric_query USING (metric_code, metric_version)")
    assert len(definitions) == len(rows(database, "SELECT 1 FROM gold.metric")) == 8
    for metric in definitions:
        columns = {row["column_name"] for row in rows(
            database, """SELECT column_name FROM information_schema.columns
                         WHERE table_schema = 'gold' AND table_name = $name""", name=metric["relation_name"])}
        wanted = {"day", "coverage", "metric_code", "metric_version", *metric["measures"], *metric["dimensions"]}
        assert wanted <= columns, metric["metric_code"]
        assert one(database, "SELECT DISTINCT pg_typeof(ratios)::text AS kind FROM gold.metric_query")["kind"] == "jsonb"
        ratios = metric["ratios"] if isinstance(metric["ratios"], list) else json.loads(metric["ratios"])
        assert all({r["numerator"], r["denominator"]} <= set(metric["measures"]) for r in ratios)
        assert rows(database, f"SELECT day, coverage FROM gold.{metric['coverage_relation']} LIMIT 1")
        for row in rows(database, f"SELECT metric_code, metric_version FROM gold.{metric['relation_name']} LIMIT 1"):
            assert (row["metric_code"], row["metric_version"]) == (metric["metric_code"], metric["metric_version"])


READER = "app_episteme_mcp_main"


def test_the_reader_reads_gold_and_nothing_else(database, postgres_url, collection):
    psycopg = pytest.importorskip("psycopg")
    take(database, collection, FIRST)
    database.engine.execute(f"DROP ROLE IF EXISTS {READER}")
    database.engine.execute(f"CREATE ROLE {READER} LOGIN PASSWORD 'Reader_Test1!'")
    try:
        grant = "SELECT gold.grant_readers() AS granted"
        assert one(database, grant)["granted"] == [READER]
        assert one(database, grant)["granted"] == []  # nothing left to grant
        database.engine.execute("CREATE VIEW gold.later AS SELECT 1 AS one")
        parts = urlsplit(postgres_url)
        url = urlunsplit(parts._replace(netloc=f"{READER}:Reader_Test1!@{parts.hostname}:{parts.port}"))
        with psycopg.connect(url, autocommit=True) as reader:
            for metric in rows(database, "SELECT relation_name FROM gold.metric"):
                reader.execute("SELECT * FROM gold.metric_query")
                reader.execute(f"SELECT * FROM gold.{metric['relation_name']} LIMIT 1")
            assert reader.execute("SELECT one FROM gold.later").fetchone() == (1,)
            assert reader.execute("SELECT count(*) FROM gold.source_freshness").fetchone() == (2,)
            for refused in ("SELECT * FROM silver.fact_review", "SELECT * FROM bronze.record",
                            "SELECT * FROM silver.note_current", "SELECT * FROM public.anki_reviews",
                            "SELECT gold.grant_readers()", "CREATE TABLE gold.mine (a integer)",
                            "DELETE FROM silver.reject"):
                with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedTable)):
                    reader.execute(refused)
    finally:
        database.engine.execute(f"DROP OWNED BY {READER}")
        database.engine.execute(f"DROP ROLE {READER}")
