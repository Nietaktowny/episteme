"""Silver for the vault, on PostgreSQL, from small vaults written note by note."""

from datetime import UTC, datetime, timedelta

import pytest
from postgres_server import opened

from episteme import bronze, silver

START = datetime(2026, 11, 2, 9, tzinfo=UTC)

PROJECT = "---\ntype: project\nstatus: active\ncreated: 2026-11-01\nlane: '[[2_Competence Enhancement]]'\n---\n"
VAULT = {
    "20_Lanes/2_Competence Enhancement.md": "---\ntype: lane\n---\nWhy.",
    "10_Projects/Report.md": PROJECT + "See [[Star schema]] and ![[plan.png]], later [[Missing note]].",
    "10_Projects/TODOs.md": "- [ ] Write 🆔 aa1 ⏫ ➕ 2026-11-01 📅 2026-11-10\n- [ ] Read 🆔 bb2\n- [ ] not a task",
    "30_Resources/Evergreen/Star schema.md": "---\ntype: evergreen\ndomain: data_engineering\n---\nFacts.",
    "30_Resources/Sources/Book.md": "---\ntype: source\nkind: book\ntopics: [power_bi, mysql]\nyear: 2020\n---\n",
}


@pytest.fixture
def database(postgres_url):
    with opened(postgres_url) as database:
        yield database


def take(database, vault, hours=0):
    """One publication of the vault into bronze, and silver from it."""
    records = []
    for path, text in sorted(vault.items()):
        record, tasks = bronze.note_record(path, text.encode(), hours * 1000)
        records.append(record)
        records += [bronze.Record("task", task.id, {"note_path": path, "raw": task.source,
                                                    **task.model_dump(mode="json", include=bronze._TASK_FIELDS)})
                    for _, task in tasks]
    stamp = START + timedelta(hours=hours)
    source = bronze.Input("obsidian", bronze.sha256(repr((vault, hours)).encode()), stamp)
    bronze.load(database.engine, source, records, stamp)
    return silver.load(database.engine)


def rows(database, sql, **values):
    return database.engine.fetch_all(sql, values or None)


def note(database, path):
    (row,) = rows(database, """SELECT n.*, l.lane_label, d.domain_label FROM silver.note_current n
        JOIN silver.lane_current l USING (lane_key) JOIN silver.domain_current d USING (domain_key)
        WHERE note_path = $path""", path=path)
    return row


def note_changes(database):
    return [(row["title"], row["change_kind_label"], row["body_changed"], row["properties_changed"]) for row in rows(
        database, """SELECT n.title, k.change_kind_label, f.body_changed, f.properties_changed
        FROM silver.fact_note_state f JOIN silver.dim_note n USING (note_sk)
        JOIN silver.dim_change_kind k USING (change_kind_sk)
        WHERE f.ingestion_id = (SELECT max(ingestion_id) FROM silver.load_step) ORDER BY n.title""")]


def links(database, path):
    return {(row["link_target"], row["is_embed"]): row["title"] or row["note_label"] for row in rows(
        database, """SELECT l.link_target, l.is_embed, t.title, t.note_label
        FROM silver.note_current n JOIN silver.bridge_note_link l ON l.note_sk = n.note_sk AND NOT l.is_deleted
        JOIN silver.note_current t ON t.note_key = l.target_note_key
        WHERE n.note_path = $path""", path=path)}


def findings(database):
    return {(row["natural_key"].rsplit("/", 1)[-1], row["field"], row["reason_code"], row["rejected_value"])
            for row in rows(database, "SELECT * FROM silver.reject WHERE NOT is_deleted")}


def task_changes(database):
    return [(row["task_id"], row["change"], row["status"], row["due"]) for row in rows(
        database, """SELECT t.task_id, k.change_kind_label AS change, s.task_status_label AS status, d.date_label AS due
        FROM silver.fact_task_change f JOIN silver.dim_task t USING (task_sk)
        JOIN silver.dim_change_kind k USING (change_kind_sk) JOIN silver.dim_task_status s USING (task_status_sk)
        JOIN silver.dim_date d ON d.date_sk = f.due_date_sk
        WHERE f.ingestion_id = (SELECT max(ingestion_id) FROM silver.load_step) ORDER BY t.task_id""")]


def test_the_first_load_is_a_baseline(database):
    assert take(database, VAULT).vault == 1
    assert silver.load(database.engine).vault == 0
    assert {kind for _, kind, _, _ in note_changes(database)} == {"Baseline"}
    report = note(database, "10_Projects/Report.md")
    assert (report["note_label"], report["note_type_label"], report["status_label"], report["lane_label"],
            report["domain_label"], str(report["created_on"])) == (
        "Report", "Project", "Active", "Competence Enhancement", "No domain", "2026-11-01")
    assert note(database, "10_Projects/TODOs.md")["note_type"] == "project"  # from its folder
    assert note(database, "30_Resources/Evergreen/Star schema.md")["domain_label"] == "Data engineering"
    assert links(database, "10_Projects/Report.md") == {
        ("Star schema", False): "Star schema", ("plan.png", True): "Not a note", ("Missing note", False): "Unknown",
        ("2_Competence Enhancement", False): "2_Competence Enhancement"}  # the lane link in its properties
    topics = rows(database, """SELECT t.topic_label FROM silver.note_current n
        JOIN silver.bridge_note_topic b USING (note_sk) JOIN silver.topic_current t USING (topic_key) ORDER BY 1""")
    assert [row["topic_label"] for row in topics] == ["Mysql", "Power bi"]
    (lane,) = rows(database, "SELECT * FROM silver.lane_current WHERE lane_key > 0")
    assert lane["is_defined"] and lane["lane_note_key"] == note(database, "20_Lanes/2_Competence Enhancement.md")["note_key"]
    assert task_changes(database) == [("aa1", "Baseline", "To do", "10 Nov 2026"),
                                      ("bb2", "Baseline", "To do", "Not applicable")]
    assert findings(database) == set()


def test_changes_make_versions_and_facts(database):
    take(database, VAULT)
    report = note(database, "10_Projects/Report.md")
    later = dict(VAULT)
    later["10_Projects/Report.md"] = VAULT["10_Projects/Report.md"].replace("status: active", "status: paused")
    later["30_Resources/Evergreen/Star schema.md"] += " More facts."
    later["30_Resources/Evergreen/Missing note.md"] = "Now here."
    later["10_Projects/TODOs.md"] = "- [x] Write 🆔 aa1 ⏫ ➕ 2026-11-01 📅 2026-11-10 ✅ 2026-11-03"
    take(database, later, 1)
    assert note_changes(database) == [
        ("Missing note", "Added", False, False), ("Report", "Changed", False, True),
        ("Star schema", "Changed", True, False), ("TODOs", "Changed", True, False)]
    now = note(database, "10_Projects/Report.md")
    assert (now["note_key"], now["status_label"]) == (report["note_key"], "Paused") and now["note_sk"] != report["note_sk"]
    # A text edit is a fact, not a version: nothing the dimension states has changed.
    assert len(rows(database, "SELECT 1 FROM silver.dim_note WHERE title = 'Star schema'")) == 1
    # The link of an unchanged target list now leads to the new note; the old version keeps what it led to.
    assert links(database, "10_Projects/Report.md")[("Missing note", False)] == "Missing note"
    assert task_changes(database) == [("aa1", "Changed", "Done", "10 Nov 2026"),
                                      ("bb2", "Removed", "Unknown", "Not applicable")]
    (was,) = rows(database, """SELECT n.status_label FROM silver.fact_note_state f JOIN silver.dim_note n USING (note_sk)
        WHERE f.note_key = $key ORDER BY f.ingestion_id LIMIT 1""", key=report["note_key"])
    assert was["status_label"] == "Active"
    take(database, later, 2)  # the same files, published again with other times
    assert note_changes(database) == [] and task_changes(database) == []


def test_a_link_follows_a_target_that_appears_later(database):
    take(database, VAULT)
    take(database, {**VAULT, "00_Inbox/Missing note.md": "x"}, 1)
    assert links(database, "10_Projects/Report.md")[("Missing note", False)] == "Missing note"
    retired = rows(database, "SELECT target_note_key FROM silver.bridge_note_link WHERE is_deleted")
    assert [row["target_note_key"] for row in retired] == [-1]
    take(database, VAULT, 2)
    assert links(database, "10_Projects/Report.md")[("Missing note", False)] == "Unknown"


def test_a_moved_note_keeps_its_key_when_its_content_does(database):
    take(database, VAULT)
    key = note(database, "30_Resources/Evergreen/Star schema.md")["note_key"]
    moved = dict(VAULT)
    moved["40_Archive/Star schema.md"] = moved.pop("30_Resources/Evergreen/Star schema.md")
    take(database, moved, 1)
    assert note(database, "40_Archive/Star schema.md")["note_key"] == key
    assert note_changes(database) == [("Star schema", "Renamed", False, False)]
    assert links(database, "10_Projects/Report.md")[("Star schema", False)] == "Star schema"

    # Moved and edited at once: nothing says it is the same note.
    edited = dict(moved)
    edited["10_Projects/Star schema.md"] = edited.pop("40_Archive/Star schema.md") + "!"
    take(database, edited, 2)
    assert note(database, "10_Projects/Star schema.md")["note_key"] != key
    assert sorted(kind for _, kind, _, _ in note_changes(database)) == ["Added", "Removed"]
    assert note(database, "40_Archive/Star schema.md")["is_deleted"]

    # A note that returns to its path is the same note again.
    take(database, {**edited, "40_Archive/Star schema.md": "back"}, 3)
    returned = note(database, "40_Archive/Star schema.md")
    assert (returned["note_key"], returned["is_deleted"]) == (key, False)


def test_a_note_moved_and_edited_at_once_is_known_by_its_name_and_creation_date(database):
    take(database, VAULT)
    key = note(database, "10_Projects/Report.md")["note_key"]
    closed = dict(VAULT)
    closed["40_Archive/Report.md"] = closed.pop("10_Projects/Report.md").replace(
        "status: active", "status: done\nclosed_date: 2026-11-03") + " Closed."
    take(database, closed, 1)
    moved = note(database, "40_Archive/Report.md")
    assert (moved["note_key"], moved["status_label"]) == (key, "Done")
    assert note_changes(database) == [("Report", "Renamed", True, True)]

    # Another creation date, or two candidates: nothing says which note is which.
    other = dict(closed)
    other["10_Projects/Report.md"] = other.pop("40_Archive/Report.md").replace("2026-11-01", "2026-11-02")
    take(database, other, 2)
    assert sorted(kind for _, kind, _, _ in note_changes(database)) == ["Added", "Removed"]
    twice = dict(other)
    text = twice.pop("10_Projects/Report.md")
    twice["a/Report.md"], twice["b/Report.md"] = text + "1", text + "2"
    take(database, twice, 3)
    assert sorted(kind for _, kind, _, _ in note_changes(database)) == ["Added", "Added", "Removed"]


def test_two_identical_copies_are_not_a_rename(database):
    take(database, {"a/N.md": "same", "b/N.md": "same"})
    take(database, {"c/N.md": "same", "d/N.md": "same"}, 1)
    assert sorted(kind for _, kind, _, _ in note_changes(database)) == ["Added", "Added", "Removed", "Removed"]
    labels = rows(database, "SELECT note_label FROM silver.note_current WHERE NOT is_deleted AND note_key > 0 ORDER BY 1")
    assert [row["note_label"] for row in labels] == ["N (c)", "N (d)"]


def test_inconsistencies_are_flagged_and_cleared_when_fixed(database):
    wrong = dict(VAULT)
    wrong["40_Archive/Old.md"] = ("---\ntype: project\nstatus: closed\narea: competence_enhacement\n"
                                  "lane: relationships\ncreated: soon\n---\n")
    wrong["30_Resources/Sources/Web.md"] = "---\ntype: source\nkind: blog\ntopics: [powerbi, Power-BI]\n---\n"
    wrong["30_Resources/Evergreen/Star schema.md"] = "---\ntype: evergreen\ndomain: data engineering\n---\nFacts."
    wrong["_system/skills/s/s.md"] = ("---\ntype: skill\nname: s\ndescription: d\nversion: '1.0'\ncreated: 2026-12-03\n"
                                      "updated: 2026-12-06\ntemplate_version: '1.0'\n---\n")
    wrong["30_Resources/Evergreen/Moved.md"] = "---\ntype: evergreen\nupdated: 2026-12-06\n---\nOther facts."
    wrong["99_Templates/t.md"] = "---\ntype: project\nstatus: a | b\ncreated: {{date}}\n---\n"
    take(database, wrong)
    assert findings(database) == {
        ("Old.md", "status", "invalid_value", "closed"),
        ("Old.md", "area", "misspelled_value", "competence_enhacement"),
        ("Old.md", "area", "deprecated_property", "competence_enhacement"),
        ("Old.md", "lane", "not_canonical_form", "relationships"),
        ("Old.md", "lane", "conflicting_values", "lane: relationships, area: competence_enhancement"),
        ("Old.md", "lane", "unknown_lane", "relationships"),
        ("Old.md", "created", "invalid_date", "soon"),
        ("Web.md", "kind", "invalid_value", "blog"),
        ("Web.md", "topics", "misspelled_value", "powerbi"),
        ("Web.md", "topics", "not_canonical_form", "Power-BI"),
        ("Star schema.md", "domain", "not_canonical_form", "data engineering"),
        ("Moved.md", "updated", "deprecated_property", "2026-12-06"),
        ("t.md", "", "unreadable_properties", "ConstructorError"),
    }
    old = note(database, "40_Archive/Old.md")
    assert (old["lane_label"], old["status_label"], old["lane_text"], old["area_text"]) == (
        "Relationships", "Closed", "relationships", "competence_enhacement")
    web, book = (note(database, f"30_Resources/Sources/{name}.md")["topic_keys"] for name in ("Web", "Book"))
    assert len(web) == 1 and web[0] in book  # all three spellings are one topic
    # The lane gets its note, and the archived note is fixed.
    fixed = dict(wrong)
    fixed["20_Lanes/1_Relationships.md"] = ""
    fixed["40_Archive/Old.md"] = "---\ntype: project\nstatus: done\nlane: '[[1_Relationships]]'\n---\n"
    take(database, fixed, 1)
    assert {(name, reason) for name, _, reason, _ in findings(database) if name in ("Old.md", "1_Relationships.md")} == {
        ("Old.md", "missing_value"), ("1_Relationships.md", "empty_note")}  # done without a date; the lane note is empty
    assert {name for name, *_ in findings(database)} == {
        "Web.md", "Star schema.md", "t.md", "Moved.md", "Old.md", "1_Relationships.md"}
    (gone,) = rows(database, """SELECT resolved_ingestion_id > ingestion_id AS ended FROM silver.reject
        WHERE is_deleted AND reason_code = 'unknown_lane'""")
    assert gone["ended"]
    assert note(database, "40_Archive/Old.md")["lane_label"] == "Relationships"
    (lane,) = rows(database, "SELECT * FROM silver.lane_current WHERE lane_code = 'relationships'")
    assert lane["is_defined"] and lane["lane_sort"] == "1_relationships"


def test_audiobook_and_podcast_are_registered_source_kinds(database):
    vault = dict(VAULT)
    for kind in ("audiobook", "podcast", "unknown_kind"):
        vault[f"30_Resources/Sources/{kind}.md"] = (
            f"---\ntype: source\nkind: {kind}\nconsumed_on: 2026-11-02\n---\n"
        )
    take(database, vault)
    for kind in ("audiobook", "podcast"):
        stored = note(database, f"30_Resources/Sources/{kind}.md")
        assert stored["kind"] == kind
        assert stored["kind_label"] == kind.capitalize()
    assert {(name, value) for name, field, reason, value in findings(database)
            if field == "kind" and reason == "invalid_value"} == {("unknown_kind.md", "unknown_kind")}


def test_repeated_task_ids_are_flagged_and_equal_texts_told_apart(database):
    records = [bronze.note_record("a.md", "- [ ] Same 🆔 x\n- [ ] Same 🆔 y ➕ 2026-11-01".encode(), 0)[0]]
    for key, created in (("x", None), ("y", "2026-11-01"), ("y#2", None)):
        records.append(bronze.Record("task", key, {"note_path": "a.md", "content": "Same", "state": "todo",
                                                   "created": created}))
    bronze.load(database.engine, bronze.Input("obsidian", "0" * 64, START), records, START)
    silver.load(database.engine)
    labels = rows(database, "SELECT task_label FROM silver.task_current WHERE task_key > 0 ORDER BY 1")
    assert [row["task_label"] for row in labels] == ["Same (created 1 Nov 2026)", "Same (id x)", "Same (id y#2)"]
    assert findings(database) == {("y#2", "id", "duplicate_task_id", "y"), ("a.md", "type", "untyped_note", "")}
