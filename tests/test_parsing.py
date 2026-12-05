"""Reading the Markdown of notes: frontmatter and tasks."""

import re
from datetime import datetime
from pathlib import PurePosixPath

import pytest
import yaml

from episteme.obsidian import _FrontmatterLoader, split_frontmatter
from episteme.obsidian.tasks import Priority, Task, TaskState


class TestSplitFrontmatter:
    @pytest.mark.parametrize(
        ("content", "frontmatter", "body"),
        [
            ("---\ntitle: A\n---\nBody", "title: A", "Body"),
            ("---\ntitle: A\n---\n\nTwo\nlines\n", "title: A", "\nTwo\nlines\n"),
            ("---\n---\nBody", "", "Body"),
            ("---\ntitle: A\n---", "title: A", ""),
            ("No frontmatter", "", "No frontmatter"),
            ("", "", ""),
            ("---\ntitle: A\nnever closed", "", "---\ntitle: A\nnever closed"),
            ("text\n---\ntitle: A\n---\nBody", "", "text\n---\ntitle: A\n---\nBody"),
        ],
        ids=["normal", "blank line after", "empty frontmatter", "no body", "none", "empty file", "unclosed", "not at the start"],
    )
    def test_split(self, content: str, frontmatter: str, body: str):
        assert split_frontmatter(content) == (frontmatter, body)



@pytest.mark.parametrize("text", ["12:00", "1:30.5"])
def test_times_are_read_as_text_as_obsidian_reads_them(text):
    assert yaml.load(f"at: {text}", Loader=_FrontmatterLoader) == {"at": text}


def parse(line: str) -> Task:
    task = Task.from_markdown(line, "a.md")
    assert task is not None
    return task


class TestParsingTaskLines:
    @pytest.mark.parametrize("line", ["", "plain text", "- item", "-[ ] no space", "- [] empty", "1. [ ] numbered", "# - [ ] heading"])
    def test_non_tasks_give_none(self, line: str):
        assert Task.from_markdown(line, "a.md") is None

    @pytest.mark.parametrize("bullet", ["-", "*", "+"])
    def test_bullets(self, bullet: str):
        assert parse(f"{bullet} [ ] Buy milk").content == "Buy milk"

    def test_indentation_is_ignored(self):
        assert parse("    - [ ] Nested").content == "Nested"

    def test_plain_task_has_no_metadata(self):
        task = parse("- [ ] Buy milk")
        assert task.note_path == PurePosixPath("a.md")
        assert task.state is TaskState.TODO and task.status_symbol is None
        assert task.priority is None and task.created is None
        assert task.id is None and not task.id_saved
        assert task.due_date is task.scheduled_date is task.start_date is None
        assert task.done_date is task.cancelled_date is task.recurring is None

    def test_trailing_whitespace_is_ignored(self):
        assert parse("- [ ] Buy milk   ").content == "Buy milk"


class TestTaskStates:
    @pytest.mark.parametrize(
        ("symbol", "state"),
        [(" ", TaskState.TODO), ("/", TaskState.IN_PROGRESS), ("x", TaskState.DONE), ("X", TaskState.DONE),
         ("-", TaskState.CANCELLED), ("~", TaskState.NON_TASK)],
    )
    def test_standard_symbols(self, symbol: str, state: TaskState):
        task = parse(f"- [{symbol}] t")
        assert task.state is state and task.status_symbol is None

    @pytest.mark.parametrize("symbol", [">", "!", "?", "d"])
    def test_custom_symbols_are_todo_and_kept(self, symbol: str):
        task = parse(f"- [{symbol}] t 🆔 a1")
        assert task.state is TaskState.TODO and task.status_symbol == symbol


class TestTaskMetadata:
    @pytest.mark.parametrize(
        ("emoji", "field"),
        [("➕", "created"), ("🛫", "start_date"), ("⏳", "scheduled_date"), ("📅", "due_date"),
         ("✅", "done_date"), ("❌", "cancelled_date")],
    )
    def test_dates(self, emoji: str, field: str):
        task = parse(f"- [ ] Do it {emoji} 2026-03-04")
        assert getattr(task, field) == datetime(2026, 3, 4)
        assert task.content == "Do it"

    @pytest.mark.parametrize(
        ("emoji", "priority"),
        [("🔺", Priority.HIGHEST), ("⏫", Priority.HIGH), ("🔼", Priority.MEDIUM),
         ("🔽", Priority.LOW), ("⏬", Priority.LOWEST)],
    )
    def test_priorities(self, emoji: str, priority: Priority):
        task = parse(f"- [ ] Do it {emoji}")
        assert task.priority is priority and task.content == "Do it"

    def test_text_fields(self):
        task = parse("- [ ] Do it 🆔 abc123 ⛔ x1,x2 🔁 every week when done 🏁 delete")
        assert (task.id, task.depends_on, task.recurring, task.on_completion) == (
            "abc123", "x1,x2", "every week when done", "delete")
        assert task.content == "Do it"

    def test_all_fields_in_the_plugin_order(self):
        task = parse("- [x] Do it 🆔 a ⛔ b ⏫ 🔁 every day 🏁 keep ➕ 2026-01-01 🛫 2026-01-02 ⏳ 2026-01-03 📅 2026-01-04 ✅ 2026-01-05")
        assert task.content == "Do it" and task.priority is Priority.HIGH
        assert task.created == datetime(2026, 1, 1) and task.done_date == datetime(2026, 1, 5)

    def test_order_of_metadata_does_not_matter(self):
        task = parse("- [ ] Do it 📅 2026-01-04 ⏫ 🔁 every day")
        assert task.due_date == datetime(2026, 1, 4) and task.priority is Priority.HIGH
        assert task.recurring == "every day" and task.content == "Do it"

    def test_cancelled_date_is_separate_from_done_date(self):
        task = parse("- [-] Skip ❌ 2026-02-03")
        assert task.state is TaskState.CANCELLED and task.cancelled_date == datetime(2026, 2, 3) and task.done_date is None

    def test_emoji_variation_selectors_are_ignored(self):
        task = parse("- [ ] Do it ⏳\ufe0f 2026-01-03 ➕\ufe0f 2026-01-01")
        assert task.scheduled_date == datetime(2026, 1, 3) and task.created == datetime(2026, 1, 1)
        assert task.content == "Do it"

    def test_emoji_inside_the_description_stay(self):
        task = parse("- [ ] Call 📅 team about 🔼 plans 📅 2026-01-04")
        assert task.content == "Call 📅 team about 🔼 plans" and task.due_date == datetime(2026, 1, 4)

    def test_invalid_value_stops_parsing_and_stays_in_content(self):
        task = parse("- [ ] Call 📅 soon")
        assert task.content == "Call 📅 soon" and task.due_date is None

    def test_invalid_date_is_not_a_date(self):
        assert parse("- [ ] Do it 📅 2026-1-4").due_date is None

    def test_wikilinks_and_tags_stay_in_content(self):
        task = parse("- [ ] Read [[Book]] #reading 📅 2026-01-04")
        assert task.content == "Read [[Book]] #reading"


@pytest.mark.parametrize(
    "suffix",
    ["🔒 [[2026-05-08]] 🕸️ 10_Projects/Plan.md > Tasks", "🔒\ufe0f [[2026-05-08]] 🕸 Log ✅ done 📅 x", "🔒 [[2026-05-08]]"],
)
def test_task_moved_by_the_archiver_keeps_its_metadata(suffix):
    line = f"- [x] Ship it 🆔 abc123 ⏫ ➕ 2026-05-01 📅 2026-05-03 ✅ 2026-05-02 {suffix}"
    task = Task.from_markdown(line, "a.md")
    assert (task.content, task.id, task.id_saved) == ("Ship it", "abc123", True)
    assert [f"{day:%Y-%m-%d}" for day in (task.created, task.due_date, task.done_date)] == [
        "2026-05-01", "2026-05-03", "2026-05-02"]
    assert task.archive_suffix == suffix


def test_lock_emoji_in_a_description_is_not_an_archive_suffix():
    task = Task.from_markdown("- [ ] Fix 🔒 [[Door]] handle 🆔 abc123 ➕ 2026-05-01", "a.md")
    assert (task.content, task.id, task.archive_suffix) == ("Fix 🔒 [[Door]] handle", "abc123", None)
