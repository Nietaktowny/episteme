"""The tasks of a note, in the format of the Obsidian Tasks plugin (see ``docs/tasks.md``). Read only."""

import re
from collections.abc import Iterator
from datetime import datetime
from enum import StrEnum, auto
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

class Priority(StrEnum):
    LOWEST = "lowest priority"
    LOW = "low priority"
    MEDIUM = "medium priority"
    HIGH = "high priority"
    HIGHEST = "highest priority"


# Emoji of the Obsidian Tasks plugin. ``️`` (emoji variation selector) is stripped before parsing.
_PRIORITY_EMOJI = {
    Priority.HIGHEST: "🔺",
    Priority.HIGH: "⏫",
    Priority.MEDIUM: "🔼",
    Priority.LOW: "🔽",
    Priority.LOWEST: "⏬",
}
_DATE_EMOJI = {
    "created": "➕",
    "start_date": "🛫",
    "scheduled_date": "⏳",
    "due_date": "📅",
    "done_date": "✅",
    "cancelled_date": "❌",
}
_TEXT_EMOJI = {"recurring": "🔁", "on_completion": "🏁", "id": "🆔", "depends_on": "⛔"}
_ID = re.compile(r"[\w-]+")
# What the Task Archiver plugin appends when it moves a finished task: the day, and the headings it was under.
_ARCHIVE_SUFFIX = re.compile(r"\s*🔒\ufe0f?\s*\[\[[^\]]*\]\](?:\s*🕸.*)?$")
_TASK_LINE = re.compile(r"^(?P<indent>\s*)[-*+]\s+\[(?P<status>.)\]\s?(?P<text>.*)$")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

_FENCE = re.compile(r"^\s{0,3}(?P<mark>`{3,}|~{3,})")


def _parse_date(value: str) -> datetime | None:
    """Parse ``YYYY-MM-DD`` strictly; ``None`` for anything else, including impossible dates."""
    if not _DATE.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


class TaskState(StrEnum):
    """Status type of a task, as in the Obsidian Tasks plugin.

    The plugin lets a vault define custom checkbox symbols (``[>]``, ``[!]``...), each mapped to
    one of these types. :attr:`Task.status_symbol` keeps the exact symbol.
    """

    TODO = auto()
    IN_PROGRESS = auto()
    DONE = auto()
    CANCELLED = auto()
    NON_TASK = auto()


# Default symbol of each state, and the state of the plugin's core symbols. Unknown symbols are TODO.
_STATE_SYMBOL = {
    TaskState.TODO: " ",
    TaskState.IN_PROGRESS: "/",
    TaskState.DONE: "x",
    TaskState.CANCELLED: "-",
    TaskState.NON_TASK: "~",
}
_SYMBOL_STATE = {**{symbol: state for state, symbol in _STATE_SYMBOL.items()}, "X": TaskState.DONE}


class Task(BaseModel):
    r"""A task of a note, read from the Obsidian Tasks emoji format.

    Examples:
        >>> task = Task.from_markdown("- [ ] Pay rent 🆔 rent01 🔁 every month ⏫ 📅 2026-12-01", "Home.md")
        >>> task.content, task.priority, task.recurring, task.due_date.date().isoformat()
        ('Pay rent', <Priority.HIGH: 'high priority'>, 'every month', '2026-12-01')
        >>> Task.from_markdown("- [x] Done ✅ 2026-01-02", "a.md").state
        <TaskState.DONE: 'done'>
        >>> custom = Task.from_markdown("- [>] Forwarded", "a.md")
        >>> custom.state, custom.status_symbol, custom.id, custom.id_saved
        (<TaskState.TODO: 'todo'>, '>', None, False)
        >>> Task.from_markdown("not a task", "a.md") is None
        True
    """

    note_path: PurePosixPath = Field(..., description="Path of the note containing the task, relative to the vault root")
    content: str = Field(..., description="Text of the task, without the checkbox marker and metadata")
    state: TaskState = Field(default=TaskState.TODO, description="Status type of the task")
    status_symbol: str | None = Field(
        default=None, min_length=1, max_length=1,
        description="Exact character inside the checkbox, for custom statuses; None means the state's default",
    )
    id: str | None = Field(default=None, description="Identifier of the task (🆔), as written in the note")
    due_date: datetime | None = Field(default=None, description="Due date of the task, if any")
    scheduled_date: datetime | None = Field(default=None, description="Scheduled date of the task, if any")
    start_date: datetime | None = Field(default=None, description="Start date of the task, if any")
    priority: Priority | None = Field(default=None, description="Priority; None is the plugin's 'normal'")
    created: datetime | None = Field(default=None, description="Creation date of the task (➕)")
    cancelled_date: datetime | None = Field(default=None, description="Cancellation date of the task (❌), if any")
    recurring: str | None = Field(default=None, description="Recurring pattern of the task, if any")
    done_date: datetime | None = Field(default=None, description="Completion date of the task (✅), if any")
    on_completion: str | None = Field(default=None, description="Action on completion (🏁), if any")
    depends_on: str | None = Field(default=None, description="Comma-separated ids of tasks this one depends on (⛔)")
    archive_suffix: str | None = Field(
        default=None,
        description="What the Task Archiver plugin wrote after the task (🔒 [[day]] 🕸️ headings), kept as it is",
    )
    id_saved: bool = Field(default=False, description="Whether the id is written in the note (the line has a 🆔)")
    line_number: int | None = Field(default=None, ge=1, description="1-based line of the task in its note")
    source: str | None = Field(default=None, repr=False, description="Exact line the task was read from")

    @classmethod
    def from_markdown(cls, line: str, note_path: PurePosixPath | str, line_number: int | None = None) -> "Task | None":
        """Parse one markdown task line (``- [ ] text 📅 2026-01-01``).

        The checkbox symbol gives the state: ``x``/``X`` done, ``-`` cancelled, ``/`` in progress,
        ``~`` non-task; any other (custom) symbol is a to-do whose symbol is kept in ``status_symbol``.
        Metadata is read from the end of the line, so emoji inside the description are left alone.
        What the Task Archiver plugin appends after the metadata is set aside and kept in ``archive_suffix``.

        Args:
            line: A single line of a note.
            note_path: Path of the note, relative to the vault root.
            line_number: 1-based line of the task in its note, if known. Together with the line
                itself (kept in ``source``) it lets the task be found again to update or delete it.

        Returns:
            The task, or ``None`` when the line is not a markdown task.
        """
        line_body = line.rstrip()
        archived = _ARCHIVE_SUFFIX.search(line_body)
        match = _TASK_LINE.match(line_body[:archived.start()] if archived else line_body)
        if match is None:
            return None
        status = match["status"]
        text = match["text"].replace("️", "")
        fields: dict[str, Any] = {}

        markers = {emoji: field for field, emoji in {**_DATE_EMOJI, **_TEXT_EMOJI}.items()}
        markers.update({emoji: priority for priority, emoji in _PRIORITY_EMOJI.items()})
        while True:
            position = max((text.rfind(emoji) for emoji in markers), default=-1)
            if position < 0:
                break
            emoji, value = text[position], text[position + 1:].strip()
            target = markers[emoji]
            if isinstance(target, Priority):
                valid = not value
            elif target in _DATE_EMOJI:
                valid = _parse_date(value) is not None
            elif target == "id":
                valid = _ID.fullmatch(value) is not None
            else:
                valid = bool(value)
            if not valid or (target in fields):
                break
            if isinstance(target, Priority):
                fields["priority"] = target
            elif target in _DATE_EMOJI:
                fields[target] = _parse_date(value)
            else:
                fields[target] = value
            text = text[:position].rstrip()

        if archived:
            fields["archive_suffix"] = archived.group().strip()
        return cls(
            id_saved="id" in fields,
            note_path=PurePosixPath(note_path),
            line_number=line_number,
            source=line.rstrip("\r\n"),
            content=text.strip(),
            state=_SYMBOL_STATE.get(status, TaskState.TODO),
            status_symbol=None if status in _SYMBOL_STATE else status,
            **fields,
        )


def iter_numbered_task_lines(text: str, first_line: int = 1) -> Iterator[tuple[int, str]]:
    r"""Yield ``(line number, line)`` for the lines of ``text`` that can hold a task.

    Lines inside fenced code blocks (```` ``` ```` or ``~~~``) are skipped, because a checkbox in
    a code sample is not a task. Lines are split on ``\n`` only, as Obsidian does, and a trailing
    ``\r`` is dropped.

    Args:
        text: Text to search.
        first_line: Number of the first line of ``text`` in its file.

    Examples:
        >>> text = "- [ ] real\n```\n- [ ] sample\n```\n- [x] also real"
        >>> list(iter_numbered_task_lines(text))
        [(1, '- [ ] real'), (5, '- [x] also real')]
    """
    fence: str | None = None  # the opening fence while inside a code block
    for number, line in enumerate(text.split("\n"), first_line):
        line = line.rstrip("\r")
        match = _FENCE.match(line)
        if fence is None:
            if match:
                fence = match["mark"]
                continue
            yield number, line
        elif match and match["mark"][0] == fence[0] and len(match["mark"]) >= len(fence) \
                and not line.strip().strip(fence[0]):
            fence = None  # a closing fence has no text after the marks


def iter_task_lines(text: str) -> Iterator[str]:
    r"""Like :func:`iter_numbered_task_lines`, without the numbers.

    Examples:
        >>> text = "- [ ] real\n```\n- [ ] sample\n```\n- [x] also real"
        >>> list(iter_task_lines(text))
        ['- [ ] real', '- [x] also real']
    """
    return (line for _, line in iter_numbered_task_lines(text))
