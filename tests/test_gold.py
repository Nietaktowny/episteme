"""The gold layer, on PostgreSQL, from the sample collection."""

import json
from datetime import date, timedelta
from urllib.parse import urlsplit, urlunsplit

import pytest

from test_silver_anki import FIRST, collection, edit, one, rows, take  # noqa: F401
from test_silver_vault import VAULT, database, take as take_vault  # noqa: F401
from anki_collection import local_ms

from episteme import silver
from episteme.bronze import sha256

DAYS = "SELECT day, answers, coverage FROM gold.anki_answers_daily ORDER BY day"


def rows_of(path, sql):
    import sqlite3
    with sqlite3.connect(path) as connection:
        return connection.execute(sql).fetchall()


def real_card_ids(path):
    """The sample's cards have ids of 1970; a real id is the time the card was added, here 1 March 2023."""
    base = local_ms(2023, 3, 1, 12)
    edit(path, f"UPDATE cards SET id = id + {base}", f"UPDATE revlog SET cid = cid + {base}")


def answers(database, path, days=0):
    """The days of gold after one more copy went through bronze and silver."""
    take(database, path, FIRST + timedelta(days=days))
    return rows(database, DAYS)


def test_daily_answers_follow_corrections_and_survive_a_rebuild(database, collection):
    gold = answers(database, collection)
    assert gold[0]["coverage"] == gold[-1]["coverage"] == "partial"
    assert {row["coverage"] for row in gold[1:-1]} == {"covered"}
    assert sum(row["answers"] for row in gold) == 8  # the manual entry does not count

    # A correction, a moved review, a new one, a deleted card and days without any.
    edit(collection,
         f"UPDATE revlog SET type = 4 WHERE id = {local_ms(2023, 3, 9, 10)}",
         f"UPDATE revlog SET id = {local_ms(2023, 3, 14, 12)} WHERE id = {local_ms(2023, 3, 15, 14)}",
         f"INSERT INTO revlog VALUES ({local_ms(2023, 3, 17, 3)}, 1001, 0, 3, 5, 1, 2500, 100, 1)",
         "DELETE FROM cards WHERE id = 1001")
    gold = answers(database, collection, 4)
    found = {row["day"]: row["answers"] for row in gold}
    assert found[date(2023, 3, 16)] == 1 and found[date(2023, 3, 18)] == 0

    silver.rebuild(database.engine)
    assert rows(database, DAYS) == gold


def test_a_new_rollover_hour_leaves_past_days_as_they_were(database, collection):
    first = answers(database, collection)
    edit(collection, "DELETE FROM config WHERE key = 'rollover'", "INSERT INTO config VALUES ('rollover', 0, 0, x'30')")
    gold = answers(database, collection, 1)
    assert one(database, "SELECT rollover_hour FROM silver.anki_collection_current")["rollover_hour"] == 0
    old = {row["day"]: row["answers"] for row in first}
    assert {day: n for day, n in ((row["day"], row["answers"]) for row in gold) if day in old} == old


def test_definitions_and_freshness_come_with_the_values(database, collection):
    assert rows(database, DAYS) == []
    assert {row["freshness"] for row in rows(database, "SELECT freshness FROM gold.source_freshness")} == {"missing"}
    take(database, collection, FIRST)
    take_vault(database, VAULT)
    found = {row["source_code"]: row for row in rows(database, "SELECT * FROM gold.source_freshness")}
    assert found["anki"]["freshness"] == "stale"  # observed in the past
    assert (found["anki"]["last_attempt_status"], found["anki"]["ingestions_waiting"],
            found["anki"]["open_findings"]) == ("Accepted", 0, 7)
    (metric,) = rows(database, "SELECT * FROM gold.metric WHERE metric_code = 'anki.answers.daily'")
    (row,) = rows(database, f"SELECT DISTINCT metric_code, metric_version FROM gold.{metric['relation_name']}")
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
    real_card_ids(collection)
    take(database, collection, FIRST)
    assert by_day(database, """SELECT day, sum(study_seconds)::float AS s, sum(answers)::float AS a
                               FROM gold.anki_study_time_split_daily GROUP BY day""") == {
        "03-09": (14, 2), "03-10": (5, 1), "03-11": (5, 1), "03-12": (10, 2), "03-15": (10, 2)}
    assert by_day(database, """SELECT day, sum(reviews)::float AS a, sum(reviews_recalled)::float AS b,
                                      sum(mature_reviews)::float AS c, sum(mature_reviews_recalled)::float AS d
                               FROM gold.anki_recall_split_daily GROUP BY day""") == {
        "03-09": (2, 1, 0, 0), "03-11": (1, 1, 0, 0), "03-12": (1, 1, 0, 0), "03-15": (2, 1, 1, 1)}
    assert by_day(database, """SELECT day, sum(cards_started)::float AS n
                               FROM gold.anki_cards_started_split_daily GROUP BY day""") == {
        "03-09": (1,), "03-11": (1,), "03-12": (1,), "03-15": (1,)}
    def by_deck(relation, measures):
        sums = ", ".join(f"sum({m})::float AS {m}" for m in measures)
        return {(row["day"].day, row["deck_label"]): tuple(row[m] for m in measures)
                for row in rows(database, f"SELECT day, deck_label, {sums} FROM gold.{relation} GROUP BY 1, 2")}

    unknown = one(database, "SELECT deck_label FROM silver.deck_current WHERE deck_key = -1")["deck_label"]
    assert by_deck("anki_answers_split_daily", ["answers"]) == {
        (9, "Languages"): (2,), (10, "Languages"): (1,), (11, "Languages :: Polish"): (1,),
        (12, "Languages :: Polish"): (1,), (12, "Programming"): (1,), (15, "Languages :: Polish"): (1,),
        (15, unknown): (1,)}
    assert by_deck("anki_recall_split_daily", ["reviews", "reviews_recalled"]) == {
        (9, "Languages"): (2, 1), (11, "Languages :: Polish"): (1, 1), (12, "Languages :: Polish"): (1, 1),
        (15, "Languages :: Polish"): (1, 1), (15, unknown): (1, 0)}
    assert one(database, "SELECT sum(study_days) AS n, count(*) AS days FROM gold.anki_study_days_daily") == {
        "n": 5, "days": one(database, "SELECT count(*) AS n FROM gold.anki_day")["n"]}
    ratings = one(database, """SELECT sum(rated)::float AS rated, sum(again + hard + good + easy)::float AS parts
                               FROM gold.anki_ratings_daily""")
    assert ratings["rated"] == ratings["parts"] == 8
    created = one(database, "SELECT sum(cards_created)::float AS n FROM gold.anki_cards_created_daily")["n"]
    assert round(created, 6) == one(database, "SELECT count(*) AS n FROM silver.card_current WHERE card_key > 0")["n"]


SUBJECTS = "_system/My PKM/Subjects.md"


def groups(*listed):
    table = "".join(f"| {group} | {subject} |\n" for group, subject in listed)
    return f"---\ntype: pkm_design\n---\n# Subjects\n\n## Groups\n\n| Group | Subject |\n|---|---|\n{table}\n## Other\n"


def tag(collection, note_id, tags):
    edit(collection, f"UPDATE notes SET tags = ' {tags} ', mod = mod + 1 WHERE id = {note_id}")


def totals(database, column, relation="anki_answers_split_daily", measure="answers"):
    return {row["v"]: round(row["n"], 6) for row in rows(
        database, f"SELECT {column} AS v, sum({measure})::float AS n FROM gold.{relation} GROUP BY 1")}


def test_answers_split_by_subject_group_and_topic(database, collection):
    cards = rows_of(collection, "SELECT id, nid FROM cards ORDER BY id")
    notes = sorted({nid for _, nid in cards})
    for nid in notes:
        tag(collection, nid, "")
    tag(collection, notes[0], "Domain::Statistics domain::history topic::variance auto_generated")
    take(database, collection, FIRST)
    whole = 8
    assert sum(totals(database, "subject_label").values()) == pytest.approx(whole)
    first = totals(database, "subject_label")
    assert first["Statistics"] == first["History"] > 0  # split equally
    assert set(totals(database, "subject_group_label")) == {"Ungrouped", "Unknown"}  # no Subjects note yet
    assert totals(database, "topic_label")["Variance"] == pytest.approx(first["Statistics"] * 2)
    assert totals(database, "origin_label")["Tagged as generated"] == pytest.approx(first["Statistics"] * 2)

    take_vault(database, {**VAULT, SUBJECTS: groups(("Data", "statistics"))})
    by_group = totals(database, "subject_group_label")
    assert by_group["Data"] == pytest.approx(first["Statistics"]) and by_group["Ungrouped"] == by_group["Data"]

    # A broken table keeps the last groups and is a finding; a corrected one replaces them.
    take_vault(database, {**VAULT, SUBJECTS: "## Groups\n\nSoon."}, 24)
    assert totals(database, "subject_group_label") == by_group
    finding = "SELECT reason_code FROM silver.reject WHERE entity = 'subject_map' AND NOT is_deleted"
    assert [row["reason_code"] for row in rows(database, finding)] == ["invalid_subject_map"]
    take_vault(database, {**VAULT, SUBJECTS: groups(("Past", "history"))}, 48)
    assert rows(database, finding) == []
    now = totals(database, "subject_group_label")  # as is: old answers move with the table
    assert now["Past"] == pytest.approx(first["History"]) and "Data" not in now

    before = totals(database, "subject_group_label")
    silver.rebuild(database.engine)
    assert totals(database, "subject_group_label") == before


def test_focus_compares_a_window_with_the_one_before(database, collection):
    take(database, collection, FIRST)
    last = one(database, "SELECT max(day) AS d FROM gold.anki_day")["d"]
    found = rows(database, "SELECT * FROM gold.focus(window_days => 3) WHERE signal = 'study_time'")
    assert {row["window_last"] for row in found} == {last}
    assert sum(row["share"] for row in found) == pytest.approx(1, abs=0.001)
    assert sum(row["amount"] for row in found) == one(database, """
        SELECT sum(study_seconds) AS s FROM gold.anki_study_time_split_daily WHERE day > $day""",
        day=last - timedelta(days=3))["s"]
    assert all(row["small_sample"] for row in found)
    long = rows(database, "SELECT * FROM gold.focus(window_days => 3000)")
    assert all(row["previous_share"] is None and row["change_points"] is None for row in long)


TASKS = "10_Projects/TODOs.md"


def vault_rows(database, relation, *columns):
    return {(row["day"].isoformat()[5:], *(row[c] for c in columns[:-1])): row[columns[-1]]
            for row in rows(database, f"SELECT * FROM gold.{relation}")}


def test_vault_metrics_use_the_stated_date_else_the_observed_one(database):
    vault = dict(VAULT)
    vault[TASKS] = "- [ ] Write 🆔 aa1\n- [ ] Read 🆔 bb2\n- [x] Old 🆔 cc3\n- [x] Dated 🆔 dd4 ✅ 2026-10-20"
    take_vault(database, vault)  # 2 November
    assert vault_rows(database, "vault_tasks_done_daily", "tasks_completed") == {("10-20",): 1}
    assert vault_rows(database, "vault_notes_created_split_daily", "note_type_label", "notes_created") == {
        ("11-01", "Project"): 1}
    assert vault_rows(database, "vault_notes_written_split_daily", "note_days") == {}  # the first load is no activity

    vault[TASKS] = "- [x] Write 🆔 aa1\n- [x] Read 🆔 bb2 ✅ 2026-11-02\n- [x] Old 🆔 cc3\n- [x] Dated 🆔 dd4 ✅ 2026-10-20"
    vault["30_Resources/Evergreen/Seen.md"] = "---\ntype: evergreen\n---\nNew."
    vault["30_Resources/Evergreen/Stated.md"] = "---\ntype: evergreen\ncreated: 2026-11-02\n---\nNew."
    take_vault(database, vault, 24)  # 3 November
    tasks = {(row["day"].isoformat()[5:], row["dated_by_vault"], row["dated_by_observation"])
             for row in rows(database, "SELECT * FROM gold.vault_tasks_done_daily")}
    assert tasks == {("10-20", 1, 0), ("11-02", 1, 0), ("11-03", 0, 1)}
    notes = {(row["day"].isoformat()[5:], row["dated_by_vault"], row["dated_by_observation"])
             for row in rows(database, """SELECT day, sum(dated_by_vault) AS dated_by_vault,
                 sum(dated_by_observation) AS dated_by_observation FROM gold.vault_notes_created_split_daily
                 GROUP BY day""")}
    assert notes == {("11-01", 1, 0), ("11-02", 1, 0), ("11-03", 0, 1)}
    written = rows(database, "SELECT day, sum(note_days) AS n FROM gold.vault_notes_written_split_daily GROUP BY day")
    assert [(row["day"].day, row["n"]) for row in written] == [(3, 3)]  # two new notes and the changed task list

    # Reopened, then done again: the later day counts. A task taken out after it was done stays completed.
    vault[TASKS] = "- [ ] Write 🆔 aa1\n- [x] Old 🆔 cc3"
    take_vault(database, vault, 48)
    vault[TASKS] = "- [x] Write 🆔 aa1\n- [x] Old 🆔 cc3"
    take_vault(database, vault, 72)  # 5 November
    assert vault_rows(database, "vault_tasks_done_daily", "tasks_completed") == {
        ("10-20",): 1, ("11-02",): 1, ("11-05",): 1}
    excluded = {row["metric_code"]: row["items"] for row in rows(database, "SELECT * FROM gold.metric_exclusion")}
    assert excluded["vault.tasks_completed.daily"] == 1  # done before anyone looked, without a date
    assert excluded["vault.notes_created.daily"] > 0
    days = {row["day"].isoformat()[5:]: row["coverage"] for row in rows(database, "SELECT * FROM gold.vault_dated_day")}
    assert min(days) == "10-20" and days["10-20"] == days["11-02"] == days["11-05"] == "partial"
    assert days["11-03"] == days["11-04"] == "covered"
    watched = [row["day"].day for row in rows(database, "SELECT day FROM gold.vault_observed_day ORDER BY day")]
    assert watched == [2, 3, 4, 5]

    before = [rows(database, f"SELECT * FROM gold.{name} ORDER BY 1, 11, 12, 13, 14, 15") for name in
              ("vault_notes_created_split_daily", "vault_tasks_done_daily", "vault_notes_written_split_daily")]
    silver.rebuild(database.engine)
    assert [rows(database, f"SELECT * FROM gold.{name} ORDER BY 1, 11, 12, 13, 14, 15") for name in
            ("vault_notes_created_split_daily", "vault_tasks_done_daily", "vault_notes_written_split_daily")] == before


def knowledge_vault():
    evergreen = "30_Resources/Evergreen"
    return {
        "_system/My PKM/Subjects.md": groups(("Data", "data_engineering")),
        f"{evergreen}/Old.md": "---\ntype: evergreen\ncreated: 2026-10-01\nankified_date: 2026-10-11\ndomain: data_engineering\n---\nText.",
        f"{evergreen}/Plain.md": "---\ntype: evergreen\ncreated: 2026-10-05\ndomain: electronics\n---\nText.",
        f"{evergreen}/Gap.md": "",
        f"{evergreen}/Doomed.md": "",
        "30_Resources/Sources/Book.md": "---\ntype: source\nkind: book\ncreated: 2026-10-02\nconsumed_on: 2026-10-20\ntopics: [sql, python]\ndomain: data_engineering\n---\n",
        "30_Resources/Sources/Later.md": "---\ntype: source\nkind: article\ncreated: 2026-10-03\n---\n",
    }


def measured(database, relation, measure, *columns):
    listed = ", ".join(columns)
    return {tuple(str(row[c]) for c in columns): float(row["n"]) for row in rows(
        database, f"SELECT {listed}, sum({measure}) AS n FROM gold.{relation} GROUP BY {listed} HAVING sum({measure}) <> 0")}


def test_knowledge_flow_of_the_vault(database):
    vault = knowledge_vault()
    take_vault(database, vault)  # 2 November
    assert measured(database, "vault_notes_created_split_daily", "notes_created", "note_type_label", "subject_label") == {
        ("Evergreen", "Data engineering"): 1, ("Evergreen", "Electronics"): 1, ("Source", "Unknown"): 2}  # no empty file
    assert measured(database, "vault_sources_consumed_daily", "sources_consumed", "kind_label", "subject_label",
                    "topic_label") == {("Book", "Unknown", "Sql"): 0.5, ("Book", "Unknown", "Python"): 0.5}
    (ankified,) = rows(database, "SELECT * FROM gold.vault_ankified_daily")
    assert (str(ankified["day"]), ankified["subject_group_label"], float(ankified["days_to_ankify"])) == (
        "2026-10-11", "Data", 10)
    assert measured(database, "vault_knowledge_gaps_daily", "open_gaps", "day") == {("2026-11-02",): 2}
    assert measured(database, "vault_knowledge_gaps_daily", "gaps_added", "day") == {}  # there from the start

    evergreen = "30_Resources/Evergreen"
    vault[f"{evergreen}/Old.md"] += " Changed after the cards were made."
    vault[f"{evergreen}/Gap.md"] = "---\ntype: evergreen\ncreated: 2026-11-03\ndomain: electronics\n---\nFilled."
    vault[f"{evergreen}/New gap.md"] = ""
    del vault[f"{evergreen}/Doomed.md"]
    take_vault(database, vault, 24)  # 3 November
    take_vault(database, vault, 72)  # 5 November: nothing changed, the state carries over 4 November
    gaps = {str(row["day"]): tuple(float(row[c]) for c in ("o", "a", "f", "r")) for row in rows(database, """
        SELECT day, sum(open_gaps) AS o, sum(gaps_added) AS a, sum(gaps_filled) AS f, sum(gaps_removed) AS r
        FROM gold.vault_knowledge_gaps_daily GROUP BY day""")}
    assert gaps == {"2026-11-02": (2, 0, 0, 0), "2026-11-03": (1, 1, 1, 1), "2026-11-04": (1, 0, 0, 0),
                    "2026-11-05": (1, 0, 0, 0)}
    held = {str(row["day"]): tuple(float(row[c]) for c in ("n", "a", "c")) for row in rows(database, """
        SELECT day, sum(evergreen_notes) AS n, sum(ankified_notes) AS a, sum(changed_since_ankified) AS c
        FROM gold.vault_ankification_daily GROUP BY day""")}
    assert held == {"2026-11-02": (2, 1, 0), "2026-11-03": (3, 1, 1), "2026-11-04": (3, 1, 1),
                    "2026-11-05": (3, 1, 1)}

    focus = {(row["signal"], row["value_label"]): float(row["amount"]) for row in rows(
        database, "SELECT * FROM gold.focus(DATE '2026-11-05', 60, 'subject')")}
    assert focus == {("evergreen_created", "Data engineering"): 1, ("evergreen_created", "Electronics"): 2,
                     ("evergreen_ankified", "Data engineering"): 1}
    topics = {(row["signal"], row["value_label"]) for row in rows(
        database, "SELECT * FROM gold.focus(DATE '2026-11-05', 60, 'topic')")}
    assert topics == {("sources_consumed", "Sql"), ("sources_consumed", "Python")}

    names = ("vault_knowledge_gaps_daily", "vault_ankification_daily", "vault_ankified_daily",
             "vault_sources_consumed_daily")

    def everything():
        return [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names]

    before = everything()
    silver.rebuild(database.engine)
    assert everything() == before


def amounts(database, relation, measures, *columns, where="true"):
    listed = "".join(f"{c}, " for c in columns)
    group = f" GROUP BY {', '.join(columns)}" if columns else ""
    found = {}
    for row in rows(database, f"""SELECT {listed}{', '.join(f'sum({m}) AS {m}' for m in measures)}
            FROM gold.{relation} WHERE {where}{group}"""):
        values = tuple(round(float(row[m] or 0), 6) for m in measures)
        if any(values):
            found[tuple(str(row[c]) for c in columns)] = values
    return found


FLOW = ("cards", "cards_added", "cards_removed", "cards_moved_in", "cards_moved_out")


def test_anki_cards_are_added_removed_and_moved(database, collection):
    real_card_ids(collection)
    cards = dict(rows_of(collection, "SELECT id, nid FROM cards ORDER BY id"))
    ids = list(cards)
    decks = dict(rows_of(collection, "SELECT id, did FROM cards"))
    for nid in set(cards.values()):
        tag(collection, nid, "")
    first_note = cards[ids[0]]
    tag(collection, first_note, "domain::statistics vocab")
    take(database, collection, FIRST)  # 16 March
    held = len(ids)
    start = amounts(database, "anki_collection_size_daily", FLOW, "day")
    assert start == {("2023-03-16",): (held, 0, 0, 0, 0)}  # what was there is not activity

    siblings = sum(nid == first_note for nid in cards.values())
    other = next(i for i in ids if cards[i] != first_note)
    gone = next(i for i in reversed(ids) if cards[i] not in (first_note, cards[other]))
    new_deck = next(d for d in decks.values() if d != decks[other])
    added = local_ms(2023, 3, 17, 9)
    tag(collection, first_note, "domain::history vocab")  # its cards change subject
    edit(collection,
         f"UPDATE cards SET did = {new_deck}, odid = 0, mod = mod + 1 WHERE id = {other}",
         f"DELETE FROM cards WHERE id = {gone}",
         f"""INSERT INTO cards SELECT {added}, nid, did, 7, mod, usn, type, queue, due, ivl, factor, reps, lapses, left,
             odue, odid, flags, data FROM cards WHERE id = {other}""",
         f"UPDATE notes SET flds = flds || ' more', mod = mod + 1 WHERE id = {cards[other]}")
    take(database, collection, FIRST + timedelta(days=1))
    take(database, collection, FIRST + timedelta(days=3))  # nothing changed: the size carries over

    size = amounts(database, "anki_collection_size_daily", FLOW, "day")
    assert size["2023-03-17",] == (held, 1, 1, siblings + 1, siblings + 1)
    assert size["2023-03-18",] == size["2023-03-19",] == (held, 0, 0, 0, 0)
    by_subject = amounts(database, "anki_collection_size_daily", ("cards",), "day", "subject_label")
    assert by_subject["2023-03-16", "Statistics"] == (siblings,) and by_subject["2023-03-17", "History"] == (siblings,)
    assert ("2023-03-17", "Statistics") not in by_subject
    # Held is what was held, plus what came, less what went, in every split.
    for split in ("subject_label", "deck_label"):
        each = amounts(database, "anki_collection_size_daily", FLOW, "day", split)
        before = {v: n for (d, v), n in each.items() if d == "2023-03-16"}
        for (day, value), (now, plus, minus, into, out) in each.items():
            if day == "2023-03-17":
                assert now == pytest.approx(before.get(value, (0,))[0] + plus + into - minus - out)

    moved = amounts(database, "anki_cards_moved_daily", ("cards_moved",), "changed_label")
    assert moved == {("Subject or topic",): (siblings,), ("Deck",): (1,)}
    assert amounts(database, "anki_cards_moved_daily", ("cards_moved",), "from_subject_label", "to_subject_label",
                   where="changed_label = 'Subject or topic'") == {("Statistics", "History"): (siblings,)}
    assert amounts(database, "anki_cards_removed_daily", ("cards_removed",), "day") == {("2023-03-17",): (1,)}
    edited = amounts(database, "anki_notes_edited_daily", ("notes_edited", "notes_retagged"), "day")
    assert edited == {("2023-03-17",): (1, 1)}

    names = ("anki_collection_size_daily", "anki_cards_moved_daily", "anki_cards_removed_daily", "anki_notes_edited_daily")
    before = [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names]
    silver.rebuild(database.engine)
    assert [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names] == before


def test_knowledge_beside_cards_and_what_waits(database, collection):
    real_card_ids(collection)
    take(database, collection, FIRST)
    take_vault(database, knowledge_vault())  # 2 November
    waiting = amounts(database, "vault_ankification_waiting_daily", ("waiting_notes", "waiting_days"), "day", "subject_label")
    assert waiting == {("2026-11-02", "Electronics"): (1, 28)}
    found = {row["value_label"]: row for row in rows(
        database, "SELECT * FROM gold.knowledge_to_cards(DATE '2026-11-02', 3660, 'subject')")}
    assert float(found["Data engineering"]["evergreen_created"]) == 1
    assert float(found["Electronics"]["evergreen_created_share"]) == 0.5
    assert found["Electronics"]["evergreen_ankified_share"] == 0 and found["Electronics"]["small_sample"]
    assert sum(row["cards_created"] for row in found.values()) > 0 and float(found["Unknown"]["cards_created_share"]) > 0
    assert float(found["Electronics"]["share_difference_points"]) == 50


def test_every_metric_can_be_queried_by_its_definition(database, collection):
    take(database, collection, FIRST)
    take_vault(database, VAULT)
    definitions = rows(database, "SELECT * FROM gold.metric JOIN gold.metric_query USING (metric_code, metric_version)")
    assert len(definitions) == len(rows(database, "SELECT 1 FROM gold.metric")) == 34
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


def test_cards_held_and_backlog(database, collection):
    real_card_ids(collection)
    take(database, collection, FIRST)  # 16 March

    def held():
        return {k[0][5:]: v for k, v in amounts(database, "anki_cards_held_daily", ("mature_cards", "young_cards"), "day").items()}

    def backlog():
        return {k[0][5:]: v for k, v in amounts(database, "anki_backlog_daily",
                                                ("due_cards", "overdue_cards", "overdue_days"), "day").items()}

    # Rebuilt from the review log up to the 15th; on the 16th the copy shows cards that have no history.
    assert held() == {"03-10": (0, 1), "03-11": (0, 2), "03-12": (1, 1), "03-13": (2, 0), "03-14": (2, 0),
                      "03-15": (2, 1), "03-16": (3, 2)}
    assert backlog() == {"03-16": (2, 2, 826)}  # two reviews due on day 100; the buried one waits

    today = 100 + (date(2023, 3, 17) - date(2022, 1, 27)).days  # day 100 of the collection was 27 January 2022
    ids = [row[0] for row in rows_of(collection, "SELECT id FROM cards ORDER BY id")]
    later, suspended, deleted = ids[1], ids[8], ids[7]
    edit(collection, f"UPDATE cards SET due = {today} WHERE id = {later}",
         f"UPDATE cards SET queue = -1 WHERE id = {suspended}")
    take(database, collection, FIRST + timedelta(days=1))
    edit(collection, f"DELETE FROM cards WHERE id = {deleted}")
    take(database, collection, FIRST + timedelta(days=3))

    found = backlog()
    assert (found["03-17"], found["03-18"], found["03-19"]) == ((2, 1, 414), (2, 2, 416), (2, 2, 418))
    found = held()
    assert found["03-17"] == found["03-18"] == (3, 2) and found["03-19"] == (2, 2)  # suspended cards are still held

    before = [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}")))
              for name in ("anki_cards_held_daily", "anki_backlog_daily")]
    silver.rebuild(database.engine)
    assert [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}")))
            for name in ("anki_cards_held_daily", "anki_backlog_daily")] == before


def test_projects_and_tasks(database):
    archived = "40_Archive/Archived Projects"

    def report(status, entries, text=""):
        log = "".join(f"### {day}\n- Did.\n" for day in entries)
        return (f"---\ntype: project\nstatus: {status}\ncreated: 2026-10-01\n---\n# Report\n{text}\n"
                f"## Definition of Done\n- [x] a\n- [ ] b\n## Log\n{log}")

    vault = {
        "10_Projects/Report.md": report("active", ["2026-10-01", "2026-10-11"]),
        f"{archived}/Done.md": "---\ntype: project\nstatus: done\ncreated: 2026-09-01\nclosed_date: 2026-09-21\n---\n",
        f"{archived}/Silent.md": "---\ntype: project\nstatus: done\n---\n",
        TASKS: "- [ ] Late 🆔 t1 ➕ 2026-10-01 📅 2026-10-30\n- [x] Done late 🆔 t2 ➕ 2026-10-01 📅 2026-10-05 ✅ 2026-10-07\n"
               "- [x] Undated 🆔 t3 📅 2026-10-01\n- [ ] No dates 🆔 t4",
    }
    take_vault(database, vault)  # 2 November
    vault["10_Projects/Report.md"] = report("paused", ["2026-10-01", "2026-10-11", "2026-11-03"])
    vault[TASKS] = vault[TASKS].replace("📅 2026-10-30", "📅 2026-11-10") + "\n- [ ] New 🆔 t5"
    take_vault(database, vault, 24)  # 3 November
    vault["10_Projects/Report.md"] = report("active", ["2026-10-01", "2026-10-11", "2026-11-03"], "More text.")
    take_vault(database, vault, 48)  # 4 November
    vault["10_Projects/Report.md"] = report("done", ["2026-10-01", "2026-10-11", "2026-11-03"], "More text.")
    vault[TASKS] = vault[TASKS].replace("- [ ] Late 🆔 t1 ➕ 2026-10-01 📅 2026-11-10",
                                        "- [x] Late 🆔 t1 ➕ 2026-10-01 📅 2026-11-10 ✅ 2026-11-05")
    take_vault(database, vault, 72)  # 5 November

    def found(relation, measures, *columns, where="true"):
        return {(k[0][5:], *k[1:]): v for k, v in amounts(database, relation, measures, "day", *columns, where=where).items()
                if any(v)}

    assert found("vault_projects_daily", ("projects", "dod_boxes", "dod_ticked"), "status_label") == {
        ("11-02", "Active"): (1, 2, 1), ("11-02", "Done"): (2, 0, 0), ("11-03", "Paused"): (1, 2, 1),
        ("11-03", "Done"): (2, 0, 0), ("11-04", "Active"): (1, 2, 1), ("11-04", "Done"): (2, 0, 0),
        ("11-05", "Done"): (3, 2, 1)}
    events = ("projects_started", "projects_done", "projects_paused", "projects_resumed", "days_to_close")
    assert found("vault_project_events_daily", events) == {
        ("09-01",): (1, 0, 0, 0, 0), ("09-21",): (0, 1, 0, 0, 20), ("10-01",): (1, 0, 0, 0, 0),
        ("11-03",): (0, 0, 1, 0, 0), ("11-04",): (0, 0, 0, 1, 0), ("11-05",): (0, 1, 0, 0, 35)}
    updates = ("log_entries", "days_since_previous", "with_previous", "changed_without_entry")
    assert found("vault_project_updates_daily", updates) == {
        ("10-01",): (1, 0, 0, 0), ("10-11",): (1, 10, 1, 0), ("11-03",): (1, 23, 1, 0), ("11-04",): (0, 0, 0, 1)}
    assert found("vault_tasks_created_daily", ("tasks_created", "dated_by_observation")) == {
        ("10-01",): (2, 0), ("11-03",): (1, 1)}
    (rhythm,) = rows(database, """SELECT sum(new_task_days) AS a, sum(days_since_previous) AS b,
                                  sum(with_previous) AS c FROM gold.vault_task_days_daily""")
    assert (rhythm["a"], rhythm["b"], rhythm["c"]) == (2, 33, 1)
    done = ("tasks_completed", "completed_with_due_date", "completed_on_time", "completed_late", "days_late")
    assert found("vault_tasks_done_daily", done) == {("10-07",): (1, 1, 0, 1, 2), ("11-05",): (1, 1, 1, 0, 0)}
    overdue = ("overdue_tasks", "overdue_days", "due_dates_moved", "days_moved")
    assert found("vault_tasks_overdue_daily", overdue) == {
        ("10-06",): (1, 1, 0, 0), ("10-31",): (1, 1, 0, 0), ("11-01",): (1, 2, 0, 0), ("11-02",): (1, 3, 0, 0),
        ("11-03",): (0, 0, 1, 11)}
    excluded = {row["metric_code"]: row["items"] for row in rows(database, "SELECT * FROM gold.metric_exclusion")}
    assert (excluded["vault.project_events.daily"], excluded["vault.tasks_created.daily"],
            excluded["vault.tasks_overdue.daily"]) == (1, 2, 1)

    names = ("vault_projects_daily", "vault_project_events_daily", "vault_project_updates_daily",
             "vault_tasks_created_daily", "vault_task_days_daily", "vault_tasks_done_daily", "vault_tasks_overdue_daily")
    before = [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names]
    silver.rebuild(database.engine)
    assert [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names] == before


def test_daily_notes_and_weekly_reviews(database):
    logs, archive, reviews = "00_Inbox/daily_log", "40_Archive/Archived Inputs/daily_logs", "00_Inbox/weekly_review"

    def daily(thoughts):
        return f"---\ntype: daily_note\n---\n# Thoughts\n\n{thoughts}\n\n# Tasks overview\nNot a thought.\n"

    def review(created, start, end, text):
        return (f"---\ntype: weekly_review\ncreated: {created}\nstart_range: {start}\nend_range: {end}\n---\n"
                f"# Weekly Review\nGenerated.\n# My review\n## What mattered?\n> A question.\n\n{text}\n# Next period\nLater.")

    vault = {
        f"{archive}/2026-10-27.md": daily("(What come to my mind today)"),
        f"{archive}/2026-10-27 1.md": daily("Two words"),
        f"{archive}/2026-10-30.md": daily("(What come to my mind today)\nGood day today"),
        f"{archive}/2026-10-31_Takeover.md": daily("Not a daily note"),
        f"{logs}/2026-11-01.md": "# Thoughts\n\n# Tasks overview\n",
        f"{reviews}/weekly_review_2026-10-28.md": "# Weekly Review\nOld form.",
        f"{reviews}/weekly_review_2026-10-29.md": review("2026-10-29", "2026-10-24", "2026-10-28", "- "),
        f"{reviews}/weekly_review_2026-11-02.md": review("2026-11-01", "2026-10-30", "2026-11-01", "- It went well"),
        "99_Templates/daily.md": daily("(What come to my mind today)"),
    }
    take_vault(database, vault)  # 2 November

    def found(relation, measures, where="true"):
        return {k[0][5:]: v for k, v in amounts(database, relation, measures, "day", where=where).items()}

    days = ("days", "days_with_note", "days_with_own_text", "daily_notes", "words", "days_since_previous_note",
            "with_previous_note", "days_since_previous_written", "with_previous_written")
    assert found("vault_daily_notes_daily", days) == {
        "10-27": (1, 1, 1, 2, 2, 0, 0, 0, 0), "10-28": (1, 0, 0, 0, 0, 0, 0, 0, 0),
        "10-29": (1, 0, 0, 0, 0, 0, 0, 0, 0), "10-30": (1, 1, 1, 1, 3, 3, 1, 3, 1),
        "10-31": (1, 0, 0, 0, 0, 0, 0, 0, 0), "11-01": (1, 1, 0, 1, 0, 2, 1, 0, 0),
        "11-02": (1, 0, 0, 0, 0, 0, 0, 0, 0)}
    covered = ("reviews", "with_range", "range_days", "daily_notes_covered", "written_days_covered")
    assert found("vault_reviews_daily", covered) == {
        "10-28": (1, 0, 0, 0, 0), "10-29": (1, 1, 5, 1, 1), "11-01": (1, 1, 3, 2, 1)}
    between = ("days_since_previous", "with_previous", "days_not_covered", "days_covered_twice", "with_previous_range")
    assert found("vault_reviews_daily", between) == {"10-29": (1, 1, 0, 0, 0), "11-01": (3, 1, 1, 0, 1)}
    filled = ("with_my_review", "my_review_filled", "my_review_words")
    assert found("vault_reviews_daily", filled) == {"10-29": (1, 0, 0), "11-01": (1, 1, 3)}
    assert found("vault_review_age_daily", ("days_since_review", "days_since_covered")) == {
        "10-29": (0, 1), "10-30": (1, 2), "10-31": (2, 3), "11-02": (1, 1)}

    vault[f"{logs}/2026-11-01.md"] = "# Thoughts\nWritten later\n"
    take_vault(database, vault, 24)  # 3 November
    assert found("vault_daily_notes_daily", ("days_with_own_text", "words"), "day = DATE '2026-11-01'") == {
        "11-01": (1, 2)}

    names = ("vault_daily_notes_daily", "vault_reviews_daily", "vault_review_age_daily")
    before = [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names]
    silver.rebuild(database.engine)
    assert [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names] == before


def test_vault_findings_and_what_waits(database):
    def project(status, text="", extra=""):
        return f"---\ntype: project\nstatus: {status}\ncreated: 2026-10-01\n{extra}---\n## Log\n### 2026-10-30\n{text}"

    vault = {
        "10_Projects/Report.md": project("active"),
        "10_Projects/Wait.md": project("paused", "Waiting.", "closed_date: 2026-10-02\n"),
        "00_Inbox/meeting.md": "---\ntype: meeting\nstatus: inbox\ncreated: 2026-10-31\n---\nNotes.",
        "30_Resources/Evergreen/Gap.md": "",
        "30_Resources/Evergreen/Done.md": "---\ntype: evergreen\nankified_date: 2026-10-01\n---\nOld.",
        "30_Resources/Areas/A.md": "---\ntype: area\ncreated: 2026-10-01\nparent: '[[Nowhere]]'\nreview_cycle: weekly\nlast_review: 2026-10-20\n"
                                   "template_version: 1.2\n---\nTwin.",
        "30_Resources/Areas/B.md": "---\nparent: Gap\nupdated: 2026-01-01\n---\nTwin.",
        "00_Inbox/weekly_review/w.md": "---\ntype: weekly_review\ncreated: 2026-11-01\ntemplate_version: 2.0\n"
                                       "start_range: 2026-11-01\nend_range: 2026-10-01\n---\n",
        # The note of subject groups is applied by its own step over the same ingestion: nothing may count twice.
        "_system/My PKM/Subjects.md": "---\ntype: pkm_design\n---\n## Groups\n\n| Group | Subject |\n|---|---|\n"
                                      "| Data | data_engineering |\n",
    }
    take_vault(database, vault)  # 2 November
    vault["30_Resources/Evergreen/Done.md"] += " More."
    vault["10_Projects/Report.md"] = project("paused")
    vault["30_Resources/Areas/Nowhere.md"] = "---\ntype: area\n---\nHere now."
    take_vault(database, vault, 24)  # 3 November
    vault["40_Archive/Wait.md"] = vault.pop("10_Projects/Wait.md")
    take_vault(database, vault, 48)  # 4 November

    def findings():
        found = [(row["item_label"], row["finding_label"], row["since_day"].day,
                 row["until_day"] and row["until_day"].day, row["seen_at_first"], row["state_label"])
                 for row in rows(database, "SELECT * FROM gold.vault_findings")]
        assert len(found) == len(set(found))
        return set(found)

    assert findings() == {
        ("Wait", "Open project with closing date", 2, None, True, "Open"),  # renamed on the 4th: it goes on
        ("A", "Unknown note type", 2, None, True, "Open"),
        ("Nowhere", "Unknown note type", 3, None, False, "Open"),
        ("A", "Parent link leads nowhere", 2, 3, True, "Gone"),
        ("B", "Parent not written as a link", 2, None, True, "Open"),
        ("B", "Property no longer used", 2, None, True, "Open"),
        ("B", "No type", 2, None, True, "Open"),
        ("A", "Same text as another note", 2, None, True, "Open"),
        ("B", "Same text as another note", 2, None, True, "Open"),
        ("w", "Range ends before it starts", 2, None, True, "Open"),
    }
    stock = amounts(database, "vault_findings_daily", ("open_findings", "open_days", "findings_opened",
                                                       "findings_closed"), "day")
    assert {day[0][5:]: values for day, values in stock.items()} == {
        "11-02": (9, 0, 0, 0), "11-03": (9, 8, 1, 1), "11-04": (9, 17, 0, 0)}

    waiting = {(row["item_label"], row["waiting_label"], row["since_day"].isoformat()[5:], row["is_lower_bound"])
               for row in rows(database, "SELECT * FROM gold.vault_ages")}
    assert waiting == {
        ("Report", "Project paused", "11-03", False), ("Wait", "Project paused", "11-02", True),
        ("meeting", "Meeting in inbox", "10-31", False), ("Gap", "Evergreen placeholder open", "11-02", True),
        ("Done", "Evergreen changed since ankified", "11-03", False),
        ("A", "Since last review (weekly cycle)", "10-20", False)}
    ages = amounts(database, "vault_ages_daily", ("waiting_items", "waiting_days"), "waiting_label",
                   where="day = DATE '2026-11-02'")
    assert ages == {("Active project untouched",): (1, 3), ("Project paused",): (1, 0), ("Meeting in inbox",): (1, 2),
                    ("Evergreen placeholder open",): (1, 0), ("Since last review (weekly cycle)",): (1, 13)}

    names = ("vault_findings", "vault_findings_daily", "vault_ages", "vault_ages_daily")
    before = [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names]
    silver.rebuild(database.engine)
    assert [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names] == before


def test_anki_findings_and_card_health(database, collection):
    real_card_ids(collection)
    cards = dict(rows_of(collection, "SELECT id, nid FROM cards ORDER BY id"))
    first = list(cards)[0]
    take(database, collection, FIRST)  # 16 March
    total = len(cards)

    def stock(day):
        (row,) = rows(database, f"""SELECT sum(cards) AS cards, sum(new_cards) AS new, sum(suspended_cards) AS suspended,
            sum(suspended_days) AS days, sum(suspended_at_least) AS at_least, sum(lapsed_cards) AS lapsed,
            sum(lapses) AS lapses FROM gold.anki_card_health_daily WHERE day = DATE '{day}'""")
        return {k: round(float(v or 0), 6) for k, v in row.items()}

    expected = dict(rows_of(collection, """SELECT 'new', count(*) FILTER (WHERE type = 0) FROM cards
        UNION ALL SELECT 'suspended', count(*) FILTER (WHERE queue = -1) FROM cards
        UNION ALL SELECT 'lapsed', count(*) FILTER (WHERE lapses > 0) FROM cards
        UNION ALL SELECT 'lapses', sum(lapses) FROM cards"""))
    before = stock("2023-03-16")
    assert before == {"cards": total, "days": 0, "at_least": expected["suspended"], **expected}
    untagged = len(rows_of(collection, "SELECT id FROM notes WHERE lower(tags) NOT LIKE '%domain::_%'"))
    found = amounts(database, "anki_findings", ("days_open",), "finding_label")
    count = rows(database, """SELECT count(*) AS n FROM gold.anki_findings
        WHERE finding_label = 'Anki note without domain tag' AND seen_at_first AND until_day IS NULL""")
    assert count[0]["n"] == untagged and found is not None

    edit(collection, f"UPDATE cards SET queue = -1, mod = mod + 1 WHERE id = {first}")
    tag(collection, cards[first], "domain::statistics")
    take(database, collection, FIRST + timedelta(days=1))
    take(database, collection, FIRST + timedelta(days=3))
    after = stock("2023-03-19")
    fresh = int(dict(rows_of(collection, f"SELECT id, queue FROM cards WHERE id = {first}"))[first] == -1)
    assert after["suspended"] == expected["suspended"] + fresh
    assert after["days"] == expected["suspended"] * 3 + 2 and after["at_least"] == expected["suspended"]
    (row,) = rows(database, f"""SELECT count(*) AS n FROM gold.anki_findings
        WHERE finding_label = 'Anki note without domain tag' AND state_label = 'Gone' AND days_open = 1""")
    assert row["n"] == 1
    daily = amounts(database, "anki_findings_daily", ("findings_closed",), "day",
                    where="finding_label = 'Anki note without domain tag'")
    assert {k[0][5:]: v for k, v in daily.items()} == {"03-17": (1,)}

    one_note, other = [row[0] for row in rows_of(collection, """SELECT id FROM notes
        WHERE mid = (SELECT mid FROM notes GROUP BY mid HAVING count(*) > 1 LIMIT 1) ORDER BY id LIMIT 2""")]
    edit(collection, f"UPDATE notes SET flds = '<div>Same&nbsp;front</div>' || char(31) || '<br>', mod = mod + 1 WHERE id = {one_note}",
         f"UPDATE notes SET flds = 'same front' || char(31) || '<img src=\"a.png\">', mod = mod + 1 WHERE id = {other}")
    take(database, collection, FIRST + timedelta(days=4))
    found = {(row["finding_code"], row["n"]) for row in rows(database, """SELECT finding_code, count(*) AS n
        FROM silver.anki_finding f JOIN silver.anki_note_current c ON c.anki_note_label = f.item_label
        WHERE c.note_id = ANY($ids::bigint[]) AND until_day IS NULL
          AND finding_code IN ('duplicate_front', 'empty_field') GROUP BY 1""", ids=[one_note, other])}
    assert found == {("duplicate_front", 2), ("empty_field", 1)}

    names = ("anki_findings", "anki_findings_daily", "anki_card_health_daily")
    before = [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names]
    silver.rebuild(database.engine)
    assert [sorted(map(repr, rows(database, f"SELECT * FROM gold.{name}"))) for name in names] == before


def test_one_calendar_holds_every_day_of_every_metric(database, collection):
    assert rows(database, "SELECT * FROM gold.calendar") == []  # nothing loaded: no days
    real_card_ids(collection)
    take(database, collection, FIRST)
    take_vault(database, VAULT)
    calendar = rows(database, "SELECT * FROM gold.calendar ORDER BY day")
    days = [row["day"] for row in calendar]
    assert days == [days[0] + timedelta(days=n) for n in range(len(days))]  # no gaps, each day once
    assert (days[0].month, days[0].day, days[-1].month, days[-1].day) == (1, 1, 12, 31)
    assert days[-1].year >= date.today().year
    labels = {row["day"]: row for row in calendar}
    shared = ("day_label", "weekday_label", "weekday_sort", "week_label", "week_sort", "month_label", "month_sort",
              "year_label", "year_sort")
    used = 0
    relations = {row["relation_name"] for row in rows(database, "SELECT relation_name FROM gold.metric")}
    relations |= {row["table_name"] for row in rows(database, "SELECT table_name FROM information_schema.columns "
                  "WHERE table_schema = 'gold' AND column_name = 'day' AND table_name <> 'calendar'")}
    for relation in sorted(relations):
        for row in rows(database, f"SELECT DISTINCT day, {', '.join(shared)} FROM gold.{relation}"):
            assert {name: labels[row["day"]][name] for name in shared} == {name: row[name] for name in shared}, relation
            used += 1
    assert used > 50 and min(days).year == 2023  # the year the sample's first card was added
    for listed in ("vault_findings", "anki_findings", "vault_ages"):
        assert {row["since_day"] for row in rows(database, f"SELECT since_day FROM gold.{listed}")} <= set(labels), listed
    weekend = labels[date(2023, 3, 18)]
    assert (weekend["is_weekend"], weekend["quarter_label"], weekend["quarter_sort"]) == (True, "Q1 2023", 20231)
