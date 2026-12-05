"""The EpistemeMCP, over gold filled from the sample collection and vault, as its own database user."""

from urllib.parse import urlsplit, urlunsplit

import pytest

pytest.importorskip("mcp")
pytest.importorskip("psycopg")

from starlette.testclient import TestClient

from episteme_mcp.gold import Gold, QuestionError
from episteme_mcp.server import build
from test_gold import real_card_ids, READER
from test_silver_anki import FIRST, collection, take  # noqa: F401
from test_silver_vault import VAULT, database, take as take_vault  # noqa: F401

HEADERS = {"Accept": "application/json, text/event-stream", "Host": "episteme-mcp.example"}


@pytest.fixture
def gold(database, postgres_url, collection):
    real_card_ids(collection)
    take(database, collection, FIRST)
    take_vault(database, VAULT)
    database.engine.execute(f"DROP ROLE IF EXISTS {READER}")
    database.engine.execute(f"CREATE ROLE {READER} LOGIN PASSWORD 'Reader_Test1!'")
    try:
        database.engine.execute("SELECT gold.grant_readers()")
        parts = urlsplit(postgres_url)
        yield Gold(urlunsplit(parts._replace(netloc=f"{READER}:Reader_Test1!@{parts.hostname}:{parts.port}")))
    finally:
        database.engine.execute(f"DROP OWNED BY {READER}")
        database.engine.execute(f"DROP ROLE {READER}")


def test_metrics_are_listed_with_what_they_cover(gold):
    found = {metric["metric"]: metric for metric in gold.list_metrics()}
    assert len(found) == 34
    assert found["anki.recall.daily"]["ratios"] == ["recall", "mature_recall"]
    assert (found["anki.recall.daily"]["first_day"], found["anki.recall.daily"]["last_day"]) == ("2023-03-09",
                                                                                              found["anki.answers.daily"]["last_day"])
    status = gold.data_status()
    assert [source["source_code"] for source in status["sources"]] == ["anki", "obsidian"]


def test_measures_are_added_up_and_then_divided(gold):
    answer = gold.query("anki.recall.daily", "2023-03-09", "2023-03-15", "total")
    (row,) = answer["rows"]
    assert (row["reviews"], row["reviews_recalled"], row["recall"], row["mature_recall"]) == (6, 4, 0.6667, 1.0)
    assert row["days_covered"] + row["days_partial"] == 7 and answer["source"]["source_code"] == "anki"

    days = gold.query("anki.recall.daily", "2023-03-13", "2023-03-14", "day")["rows"]
    assert [(d["day_label"], d["reviews"], d["recall"]) for d in days] == [("13 Mar 2023", 0, None), ("14 Mar 2023", 0, None)]

    decks = gold.query("anki.answers.daily", "2023-03-01", "2023-03-31", "month", ["root_deck_label"])["rows"]
    assert sum(row["answers"] for row in decks) == 8 and {row["month_label"] for row in decks} == {"Mar 2023"}
    kept = gold.query("anki.answers.daily", "2023-03-01", "2023-03-31", "total",
                      filters={"deck_label": ["Programming"]})["rows"]
    assert [row["answers"] for row in kept] == [1]
    none = gold.query("anki.answers.daily", "2023-03-01", "2023-03-31", "total",
                      filters={"deck_label": ["No such deck' OR true --"]})["rows"]
    assert [row["answers"] for row in none] == [0]
    assert "Programming" in gold.dimension_values("anki.answers.daily", "deck_label", "2023-03-01")["values"]
    assert row_of(gold, "anki.recall.daily")["small_sample"] == ["recall", "mature_recall"]
    assert row_of(gold, "anki.study_days.daily")["study_days"] == 5


def row_of(gold, metric):
    (row,) = gold.query(metric, "2023-03-09", "2023-03-15", "total")["rows"]
    return row


def test_focus_shares_each_signal_apart(gold):
    answer = gold.focus(days=7, level="subject", limit=1)
    anki = {"study_time", "cards_started", "cards_created"}
    assert set(answer["signals"]) == anki | {"evergreen_created", "evergreen_ankified"}
    assert set(gold.focus(level="topic")["signals"]) == anki | {"sources_consumed"}
    recent = gold.focus(end_day="2026-11-02", days=60)["signals"]
    assert recent["evergreen_created"]["source"] == "obsidian" and recent["study_time"]["total"] == 0
    study = answer["signals"]["study_time"]
    assert len(study["rows"]) == 1 and study["omitted"] >= 0 and study["total"] > 0
    assert answer["window"]["first_day"] > answer["previous_window"]["last_day"]
    assert gold.focus(days=3000)["signals"]["study_time"]["previous_covered"] is False
    for wrong in ({"level": "deck"}, {"days": 0}, {"end_day": "1999-01-01"}):
        with pytest.raises(QuestionError):
            gold.focus(**wrong)


def test_every_metric_answers_every_period(gold):
    for metric in gold.list_metrics():
        for period in ("day", "week", "month", "year", "total"):
            gold.query(metric["metric"], period=period) if metric["first_day"] else None
            if metric["first_day"] and metric["dimensions"]:
                gold.query(metric["metric"], period=period, group_by=metric["dimensions"])


@pytest.mark.parametrize("question, said", [
    ({"metric": "anki.nothing"}, "The metrics are"),
    ({"metric": "anki.recall.daily", "period": "decade"}, "period must be"),
    ({"metric": "anki.recall.daily", "group_by": ["lane_label"]}, "no dimension"),
    ({"metric": "anki.recall.daily", "filters": {"day": ["x"]}}, "no dimension"),
    ({"metric": "anki.recall.daily", "from_day": "March"}, "YYYY-MM-DD"),
    ({"metric": "anki.recall.daily", "from_day": "2030-01-01", "to_day": "2029-01-01"}, "after"),
])
def test_a_question_that_cannot_be_asked_says_why(gold, question, said):
    with pytest.raises(QuestionError, match=said):
        gold.query(**question)


def test_too_many_rows_are_refused(gold, monkeypatch):
    monkeypatch.setattr("episteme_mcp.gold.ROW_LIMIT", 3)
    with pytest.raises(QuestionError, match="more than 3 rows"):
        gold.query("anki.answers.daily", period="day")


def test_over_http(gold):
    server = build(gold, ["episteme-mcp.example"])
    with TestClient(server.streamable_http_app(), base_url="http://episteme-mcp.example") as client:
        assert client.get("/health").text == "ok" and client.get("/ready").status_code == 200

        def call(method, **params):
            reply = client.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                               "params": params})
            assert reply.status_code == 200, reply.text
            return reply.json()["result"]

        tools = call("tools/list")["tools"]
        assert {tool["name"] for tool in tools} == {"list_metrics", "data_status", "query_metric", "dimension_values", "focus",
                                                  "knowledge_to_cards", "list_items"}
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
        answer = call("tools/call", name="query_metric",
                      arguments={"metric": "anki.answers.daily", "period": "total", "from_day": "2023-03-01",
                                 "to_day": "2023-03-31"})
        assert not answer.get("isError") and answer["structuredContent"]["rows"][0]["answers"] == 8
        shares = call("tools/call", name="focus", arguments={"days": 7})
        assert not shares.get("isError") and "study_time" in shares["structuredContent"]["signals"]
        wrong = call("tools/call", name="query_metric", arguments={"metric": "no.such"})
        assert wrong["isError"] and "The metrics are" in wrong["content"][0]["text"]
        assert client.post("/mcp", headers=HEADERS | {"Host": "elsewhere.example"}, json={}).status_code == 421


def test_stock_measures_are_those_of_the_last_day(gold, database):
    vault = dict(VAULT)
    vault["30_Resources/Evergreen/Gap.md"] = ""
    take_vault(database, vault, 24)  # 3 November
    del vault["30_Resources/Evergreen/Gap.md"]
    vault["30_Resources/Evergreen/Other gap.md"] = ""
    vault["30_Resources/Evergreen/Third gap.md"] = ""
    take_vault(database, vault, 48)  # 4 November
    for period in ("month", "total"):
        (row,) = gold.query("vault.knowledge_gaps.daily", "2026-11-02", "2026-11-04", period)["rows"]
        assert (row["open_gaps"], row["gaps_added"], row["gaps_removed"]) == (2, 3, 1)
    (row,) = gold.query("vault.knowledge_gaps.daily", "2026-11-02", "2026-11-03", "total")["rows"]
    assert row["open_gaps"] == 1
    days = gold.query("vault.knowledge_gaps.daily", "2026-11-02", "2026-11-04", "day")["rows"]
    assert [d["open_gaps"] for d in days] == [0, 1, 2]
    split = gold.query("vault.knowledge_gaps.daily", "2026-11-02", "2026-11-04", "total", ["folder_label"])["rows"]
    assert [(r["folder_label"], r["open_gaps"]) for r in split] == [("30_Resources/Evergreen", 2)]
    ankification = gold.query("vault.ankification.daily", "2026-11-02", "2026-11-04", "total")["rows"][0]
    assert (ankification["evergreen_notes"], ankification["ankified_share"]) == (1, 0.0)
    assert {m["metric"]: m["stock_measures"] for m in gold.list_metrics()}["vault.knowledge_gaps.daily"] == ["open_gaps"]


def test_items_are_listed_and_counted(gold, database):
    vault = dict(VAULT)
    vault["10_Projects/Stray.md"] = ""
    take_vault(database, vault, 24)  # 3 November
    del vault["10_Projects/Stray.md"]
    take_vault(database, vault, 48)  # 4 November

    for name in ("vault_findings", "anki_findings", "vault_ages"):
        everything = gold.list_items(name, limit=200)
        assert everything["total_items"] >= len(everything["rows"]) and everything["source"]["source_code"]
        label = "waiting_label" if name == "vault_ages" else "finding_label"
        counted = gold.list_items(name, count_by=[label])
        assert sum(row["items"] for row in counted["counts"]) == counted["total_items"] == everything["total_items"]
    opened = gold.list_items("vault_findings", {"item_label": ["Stray"]})
    closed = gold.list_items("vault_findings", {"item_label": ["Stray"]}, include_closed=True)
    assert (opened["total_items"], opened["rows"], opened["has_more"]) == (0, [], False)
    assert closed["total_items"] >= 1 and {row["state_label"] for row in closed["rows"]} == {"Note gone"}
    every = gold.list_items("anki_findings", limit=200)
    one = gold.list_items("anki_findings", limit=1)
    assert (one["total_items"], len(one["rows"]), one["has_more"]) == (every["total_items"], 1, True)
    past = gold.list_items("anki_findings", limit=1, offset=every["total_items"])
    assert (past["total_items"], past["rows"], past["has_more"]) == (every["total_items"], [], False)
    past = gold.list_items("anki_findings", count_by=["finding_label"], offset=50)
    assert (past["total_items"], past["counts"], past["has_more"]) == (every["total_items"], [], False)


@pytest.mark.parametrize("question, said", [
    ({"name": "notes"}, "The lists are"),
    ({"name": "vault_findings", "filters": {"since_day": ["2026-11-01"]}}, "cannot be filtered"),
    ({"name": "anki_findings", "count_by": ["folder_label"]}, "cannot be filtered"),
    ({"name": "vault_findings", "filters": {"item_label": []}}, "names no value"),
    ({"name": "vault_findings", "limit": 201}, "limit must be"),
    ({"name": "vault_findings", "offset": -1}, "offset"),
    ({"name": "vault_ages", "include_closed": True}, "no closed items"),
])
def test_a_list_that_cannot_be_asked_says_why(gold, question, said):
    with pytest.raises(QuestionError, match=said):
        gold.list_items(**question)


def test_knowledge_beside_cards(gold):
    answer = gold.knowledge_to_cards(end_day="2026-11-02", days=3660, level="subject")
    assert answer["window"]["last_day"] == "2026-11-02" and answer["rows"]
    with pytest.raises(QuestionError, match="no topics"):
        gold.knowledge_to_cards(level="topic")
    (size,) = gold.query("anki.collection_size.daily", period="total")["rows"]
    assert size["cards"] > 0 and size["cards_added"] == 0
