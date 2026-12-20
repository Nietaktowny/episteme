"""Silver for the vault: what each accepted bronze ingestion changed, applied in order. See ``docs/silver.md``.

The vault is small, so the work is done here and not in SQL: the current rows of silver are read, the changed records
of bronze are laid over them, and what differs is appended. Silver keeps what a note says. Where a value is not in its
canonical form, it is cleaned for the dimensions and recorded as a finding in ``silver.reject``.
"""

import hashlib
import json
import posixpath
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import unquote

from episteme.database._postgres import PostgresEngine
from episteme.obsidian.tasks import iter_task_lines
from episteme.settings import DEFAULT_FORCED_TYPE_BY_FOLDER, DEFAULT_TYPE_BY_FOLDER

#: The folder whose notes define the lanes.
LANES_FOLDER = "20_Lanes"
#: The allowed values of ``status``, by note type, and of the ``kind`` of a source: the vault's Properties note.
STATUSES = {
    "project": {"active", "paused", "done", "abandoned"},
    "meeting": {"inbox", "processed"},
    "pkm_design": {"draft", "active", "frozen", "deprecated"},
}
SOURCE_KINDS = {"article", "book", "audiobook", "podcast", "docs", "video", "course", "chat"}
#: The types of note the Properties note registers.
NOTE_TYPES = {"pkm_design", "lane", "project", "evergreen", "source", "daily_note", "weekly_review", "weekly_status",
              "meeting", "roadmap", "words_list", "template", "skill"}
REVIEW_CYCLES = {"weekly", "monthly"}
#: Properties the vault no longer uses.
DEPRECATED_PROPERTIES = ("updated", "lane_tag", "related", "area", "ankified")
#: Date properties, and the column each becomes.
DATE_PROPERTIES = {"created": "created_on", "updated": "updated_on", "closed_date": "closed_on",
                   "consumed_on": "consumed_on", "ankified_date": "ankified_on",
                   "start_range": "range_start_on", "end_range": "range_end_on",
                   "last_review": "last_reviewed_on"}

_REASONS = {
    "unreadable_properties": "The properties of the note cannot be read.",
    "not_utf8": "The file is not valid UTF-8 text, so it is not kept exactly.",
    "deprecated_property": "The vault no longer uses this property.",
    "conflicting_values": "The note names one lane in lane and another in area. The one in lane is used.",
    "misspelled_value": "A known other spelling of a value.",
    "not_canonical_form": "The value is not written in its canonical form.",
    "invalid_value": "The value is not one the property allows.",
    "invalid_date": "The value is not a date as YYYY-MM-DD.",
    "unknown_lane": "No note in 20_Lanes defines this lane.",
    "missing_value": "A property the note should state is not stated.",
    "unexpected_value": "The note states a property it should not have yet.",
    "inverted_range": "The range ends before it starts.",
    "not_a_list": "The property should be a list.",
    "unknown_link": "The link leads to no note.",
    "untyped_note": "The note states no type, and its folder implies none.",
    "empty_note": "The file is empty and is not a placeholder of an Evergreen note.",
    "duplicate_content": "Another note has the same text.",
    "duplicate_task_id": "Another task has the same id.",
    "invalid_subject_map": "The Groups table of the Subjects note cannot be read; the last good one is used.",
    "missing_subject_map": "The Subjects note is gone; the last groups read are used.",
}

_WIKILINK = re.compile(r"(!?)\[\[([^\[\]]+?)\]\]")
_MARKDOWN_LINK = re.compile(r"""(!?)\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*(<[^<>]+>|[^()\s]+)(?:\s+"[^"]*")?\s*\)""")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+\1")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
_FILE = re.compile(r"\.(png|jpe?g|gif|svg|webp|bmp|pdf|mp3|m4a|wav|ogg|mp4|webm|canvas|base|csv|xlsx?|docx?|pptx?"
                   r"|zip|py|sql|json|ya?ml|txt|html?|drawio)$", re.I)
_ONE_LINK = re.compile(r"\[\[([^\[\]]+?)\]\]")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_CHECKBOX = re.compile(r"^[\s>]*[-*+]\s+\[(.)\](?:\s|$)")
_ENTRY_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})\b")
_CHECKBOX_MARK = re.compile(r"^[\s>]*[-*+]\s+\[.\]")
#: What the daily note template writes under "Thoughts" until the owner writes there.
_PLACEHOLDER = re.compile(re.escape("(What come to my mind today)"), re.I)


def code(value: str, lane: bool = False) -> str | None:
    """The cleaned form of a lane, domain or topic: lowercase words joined by ``_``.

    A link gives the name of its target. A lane also loses the number its note's name begins with.

    Examples:
        >>> code("[[2_Competence Enhancement]]", lane=True), code("data-engineering"), code("C++"), code(" - ")
        ('competence_enhancement', 'data_engineering', 'c++', None)
    """
    text = unicodedata.normalize("NFC", value).strip()
    link = _ONE_LINK.fullmatch(text)
    if link:
        text = re.split(r"[|#^]", link[1])[0].rstrip("\\").rsplit("/", 1)[-1]
    if lane:
        text = re.sub(r"^\d+[\s_.-]+", "", text.strip())
    return re.sub(r"[^\w+#]+|_+", "_", text.lower()).strip("_") or None


def _words(value: str) -> str:
    """A code as a label.

    Examples:
        >>> _words("pkm_design"), _words("data_engineering")
        ('PKM design', 'Data engineering')
    """
    words = value.replace("_", " ").replace("-", " ")
    return re.sub(r"\b(pkm|moc|ai)\b", lambda m: m[0].upper(), words[:1].upper() + words[1:], flags=re.I)


def links(text: str, properties: Any = None) -> list[str]:
    r"""The distinct targets a note links to, in its text and properties, without headings and display text.

    Embeds begin with ``!``. Code is not searched, and web addresses are not links between notes.

    Examples:
        >>> links("[[A|b]] [[A#h]] ![[i.png]] [x](../B%20c.md#h) [w](https://x.y) `[[code]]`\n```\n[[no]]\n```")
        ['!i.png', '../B c.md', 'A']
        >>> links("", {"parent": "[[Layers]]"})
        ['Layers']
    """
    found: set[str] = set()

    def add(embed: str, target: str) -> None:
        target = unicodedata.normalize("NFC", target).strip().rstrip("\\").strip()
        if target and "{{" not in target and "<%" not in target:
            found.add(embed + target)

    def walk(value: Any) -> None:
        if isinstance(value, str):
            for match in _WIKILINK.finditer(value):
                add(match[1], re.split(r"[|#^]", match[2])[0])
        elif isinstance(value, Mapping):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for line in iter_task_lines(text):  # the lines outside code blocks
        line = _INLINE_CODE.sub(" ", line)
        walk(line)
        for match in _MARKDOWN_LINK.finditer(line):
            address = match[2].strip("<>")
            if _SCHEME.match(address) or address.startswith("#"):
                continue
            target = unquote(address.split("#", 1)[0])
            if target.lower().endswith(".md") or _FILE.search(target):
                add(match[1], target)
    walk(properties)
    return sorted(found)


class LinkIndex:
    """The notes a link can lead to, found as Obsidian does: by path, or by name, the nearest first.

    Examples:
        >>> index = LinkIndex({"a/N.md": 1, "b/N.md": 2, "b/M.md": 3})
        >>> index.resolve("n", "b/x.md"), index.resolve("a/N", "b/x.md"), index.resolve("../a/N.md", "b/x.md")
        (2, 1, 1)
        >>> index.resolve("gone", "b/x.md"), index.resolve("map.png", "b/x.md")
        (-1, -2)
    """

    def __init__(self, notes: Mapping[str, int]):
        self.paths = {path.lower().removesuffix(".md"): (path, key) for path, key in notes.items()}
        self.names: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for name, (path, key) in self.paths.items():
            self.names[name.rsplit("/", 1)[-1]].append((path, key))

    def resolve(self, target: str, source: str) -> int:
        wanted = target.lower().removesuffix(".md")
        folder = posixpath.dirname(source)
        if wanted.startswith(("./", "../")):
            wanted = posixpath.normpath(posixpath.join(folder.lower(), wanted))
        if "/" in wanted:
            exact = self.paths.get(wanted.lstrip("/"))
            found = [exact] if exact else [v for name, v in self.paths.items() if name.endswith("/" + wanted)]
        else:
            found = self.names.get(wanted, [])
        if found:
            return min(found, key=lambda item: (posixpath.dirname(item[0]) != folder, len(item[0]), item[0]))[1]
        return -2 if _FILE.search(target) else -1


def project_sections(body: str) -> tuple[list[date], int, int]:
    r"""The days of the dated headings under ``## Log``, and the checkboxes under ``## Definition of Done``: how many,
    and how many of them are ticked. Code blocks are not searched.

    Examples:
        >>> text = "## Definition of Done\n- [x] a\n- [ ] b\n## Log\n### 2026-01-02\n- [ ] c\n#### More\n### 2026-01-02 pm"
        >>> project_sections(text)
        ([datetime.date(2026, 1, 2)], 2, 1)
        >>> project_sections("### 2026-01-02\n```\n## Log\n### 2026-01-03\n```")
        ([], 0, 0)
    """
    section, entries, boxes, ticked = "", set(), 0, 0
    for line in iter_task_lines(body):
        heading = _HEADING.match(line)
        if heading:
            level, title = len(heading[1]), heading[2]
            if level <= 2:
                section = title.lower() if level == 2 else ""
            elif section == "log":
                found = _ENTRY_DATE.match(title)
                day = _date(found[1]) if found else None
                if day:
                    entries.add(day)
            continue
        box = _CHECKBOX.match(line) if section == "definition of done" else None
        if box:
            boxes += 1
            ticked += box[1] in "xX"
    return sorted(entries), boxes, ticked


def section_words(body: str, title: str, prompts: bool = False) -> int | None:
    r"""The words written under the level-1 heading ``title``, up to the next one; ``None`` without such a heading.
    Headings, code blocks, checkbox marks and the placeholder of the daily note are not words, nor, with ``prompts``,
    are quoted lines: the review template asks its questions in them.

    Examples:
        >>> section_words("# Thoughts\n\n(What come to my mind today)\n# Tasks\nmore", "Thoughts")
        0
        >>> section_words("# Thoughts\n## Work\n- [x] done it\n> as said\n```\ncode\n```", "thoughts")
        4
        >>> section_words("# My review\n## What mattered?\n> A question.\n- \n- **Focus:** rest", "My review", prompts=True)
        2
        >>> section_words("## Thoughts\nx", "Thoughts") is None
        True
    """
    words, inside, found = 0, False, False
    for line in iter_task_lines(body):
        heading = _HEADING.match(line)
        if heading:
            if len(heading[1]) == 1:
                inside = heading[2].lower() == title.lower()
                found = found or inside
        elif inside and not (prompts and line.lstrip().startswith(">")):
            text = _CHECKBOX_MARK.sub("", _PLACEHOLDER.sub("", line))
            words += sum(any(map(str.isalnum, word)) for word in text.split())
    return words if found else None


@dataclass
class Note:
    """What one record of a note says. ``lane``, ``domain`` and ``topics`` are cleaned codes."""

    columns: dict[str, Any]
    lane: str | None = None
    domain: str | None = None
    topics: list[str] = field(default_factory=list)
    findings: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def finding(self, name: str, reason: str, value: Any = "") -> None:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        self.findings.setdefault((name, reason), []).append(text)


def _folder_type(rules: Mapping[str, str], folder: str) -> str | None:
    matching = [prefix for prefix in rules if folder == prefix or folder.startswith(prefix + "/")]
    return rules[max(matching, key=len)] if matching else None


def _date(value: Any) -> date | None:
    """The day a property states.

    Examples:
        >>> _date("2026-01-02"), _date("2026-01-02T10:00:00"), _date("2026-13-01"), _date("soon")
        (datetime.date(2026, 1, 2), datetime.date(2026, 1, 2), None, None)
    """
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (list, dict, bool)):
        return None
    return str(value).strip() or None


def _empty(value: Any) -> bool:
    return value is None or value == [] or (isinstance(value, str) and not value.strip())


def read_note(path: str, payload: Mapping[str, Any], body: str, aliases: Mapping[tuple[str, str], str]) -> Note:
    """The columns of ``dim_note`` that a note's record gives, its cleaned values and what is wrong with them."""
    path = unicodedata.normalize("NFC", path)
    folder, name = posixpath.split(path)
    properties = payload.get("frontmatter")
    readable = isinstance(properties, dict)
    properties = properties if readable else {}
    forced = _folder_type(DEFAULT_FORCED_TYPE_BY_FOLDER, folder)
    declared = _text(properties.get("type")) if isinstance(properties.get("type"), str) else None
    note_type = forced or declared or _folder_type(DEFAULT_TYPE_BY_FOLDER, folder)
    template = note_type == "template"
    title = name[:-3] if name.lower().endswith(".md") else name
    note = Note({
        "note_path": path, "title": title, "folder": folder, "top_folder": folder.split("/", 1)[0],
        "is_archived": folder.split("/", 1)[0] == "40_Archive", "is_template": template, "declared_type": declared,
        "note_type": note_type, "note_type_label": _words(note_type) if note_type else "Unknown",
        "status": None, "status_label": "Not set" if readable else "Unknown",
        "kind": None, "kind_label": "Not set" if readable else "Unknown",
        "lane_text": None, "area_text": None, "domain_text": None,
        "authors": [], "organization": None, "url": None, "publication_year": None, "template_version": None,
        **{column: None for column in DATE_PROPERTIES.values()},
        "has_readable_properties": readable, "link_targets": links(body, properties),
        "log_days": [], "dod_boxes": None, "dod_ticked": None, "thought_words": None, "review_words": None, "review_cycle": None, "parent_text": None,
    })
    if not readable:
        note.finding("", "unreadable_properties", payload.get("frontmatter_error") or "")
    if payload.get("lossy"):
        note.finding("", "not_utf8")
    if template:  # a template holds placeholders, not values
        return note
    columns = note.columns
    if note_type == "project":
        columns["log_days"], columns["dod_boxes"], columns["dod_ticked"] = project_sections(body)
    if note_type == "daily_note":
        columns["thought_words"] = section_words(body, "Thoughts")
    if note_type == "weekly_review":
        columns["review_words"] = section_words(body, "My review", prompts=True)
    for name_, column in (("status", "status"), ("kind", "kind")):
        value = properties.get(name_)
        if _empty(value):
            continue
        said = _text(value)
        cleaned = code(said) if said and re.fullmatch(r"[A-Za-z_ -]+", said) else None
        allowed = STATUSES.get(note_type) if name_ == "status" else SOURCE_KINDS if note_type == "source" else None
        if cleaned is None or (allowed is not None and cleaned not in allowed):
            note.finding(name_, "invalid_value", value)
        columns[column] = cleaned
        columns[f"{column}_label"] = _words(cleaned) if cleaned else "Unknown"
    _read_lane(note, properties, aliases)
    domain = properties.get("domain")
    if not _empty(domain):
        if isinstance(domain, str):
            columns["domain_text"] = domain
            note.domain = _clean(note, "domain", domain, "domain", aliases)
        if note.domain is None:
            note.finding("domain", "invalid_value", domain)
    topics = properties.get("topics")
    if not _empty(topics):
        if not isinstance(topics, list):
            note.finding("topics", "not_a_list", topics)
            topics = [topics]
        for topic in topics:
            cleaned = _clean(note, "topics", topic, "topic", aliases) if isinstance(topic, str) else None
            if cleaned is None:
                note.finding("topics", "invalid_value", topic)
            elif cleaned not in note.topics:
                note.topics.append(cleaned)
    author = properties.get("author")
    columns["authors"] = [a for a in map(_text, author if isinstance(author, list) else [author]) if a]
    columns["organization"] = _text(properties.get("organization"))
    columns["url"] = _text(properties.get("url"))
    columns["template_version"] = _text(properties.get("template_version"))
    year = properties.get("year")
    if not _empty(year):
        if re.fullmatch(r"[12]\d{3}", str(year).strip()):
            columns["publication_year"] = int(str(year).strip())
        else:
            note.finding("year", "invalid_value", year)
    for name_, column in DATE_PROPERTIES.items():
        value = properties.get(name_)
        if not _empty(value):
            columns[column] = _date(value)
            if columns[column] is None:
                note.finding(name_, "invalid_date", value)
    _check_properties(note, path, payload, properties)
    return note


def _template_version(properties: Mapping[str, Any]) -> float:
    try:
        return float(str(properties.get("template_version")))
    except ValueError:
        return 0.0


def _check_properties(note: Note, path: str, payload: Mapping[str, Any], properties: Mapping[str, Any]) -> None:
    """What the Properties note of the vault asks of a note, beyond what its values are. Tools write the notes of
    ``_system``, so their type and creation are not asked for. Notes of templates older than 1.1 predate ``created``
    and the range of a review."""
    columns, system = note.columns, path.startswith("_system/")
    current = _template_version(properties) >= 1.1
    declared, note_type = columns["declared_type"], columns["note_type"]
    if declared and declared not in NOTE_TYPES and not system:
        note.finding("type", "invalid_value", declared)
    readable = columns["has_readable_properties"]
    if readable and note_type and payload.get("size") and current and not system and _empty(properties.get("created")):
        note.finding("created", "missing_value")
    if note_type == "project":
        if columns["status"] in ("done", "abandoned") and _empty(properties.get("closed_date")):
            note.finding("closed_date", "missing_value", columns["status"])
        if columns["status"] in ("active", "paused") and not _empty(properties.get("closed_date")):
            note.finding("closed_date", "unexpected_value", properties["closed_date"])
    if note_type == "source" and _empty(properties.get("kind")):
        note.finding("kind", "missing_value")
    for name in DEPRECATED_PROPERTIES:
        # A skill states when it was changed: its versions are kept by its own `version` and `updated`.
        if name == "updated" and declared == "skill":
            continue
        # An area with a value is reported where lanes are read.
        if name in properties and (name != "area" or _empty(properties[name])):
            note.finding(name, "deprecated_property", properties[name])
    cycle = properties.get("review_cycle")
    if not _empty(cycle):
        columns["review_cycle"] = _text(cycle)
        if columns["review_cycle"] not in REVIEW_CYCLES:
            note.finding("review_cycle", "invalid_value", cycle)
    parent = properties.get("parent")
    if not _empty(parent):
        # An unquoted [[link]] is read by YAML as a list in a list.
        if isinstance(parent, list) and len(parent) == 1 and isinstance(parent[0], list) and len(parent[0]) == 1:
            parent = f"[[{parent[0][0]}]]"
        if isinstance(parent, str) and _ONE_LINK.fullmatch(parent.strip()):
            columns["parent_text"] = parent.strip()
        else:
            note.finding("parent", "not_canonical_form", parent)
    if note_type == "weekly_review":
        for name in ("start_range", "end_range"):
            if current and _empty(properties.get(name)):
                note.finding(name, "missing_value")
        start, end = columns["range_start_on"], columns["range_end_on"]
        if start and end and start > end:
            note.finding("end_range", "inverted_range", f"{start} > {end}")


def _clean(note: Note, name: str, value: str, kind: str, aliases: Mapping[tuple[str, str], str]) -> str | None:
    """The code of a value written as ``lowercase_snake_case``, noting where it is written otherwise."""
    cleaned = code(value)
    if cleaned is None:
        return None
    if (kind, cleaned) in aliases:
        note.finding(name, "misspelled_value", value)
        return aliases[kind, cleaned]
    if cleaned != value:
        note.finding(name, "not_canonical_form", value)
    return cleaned


def _read_lane(note: Note, properties: Mapping[str, Any], aliases: Mapping[tuple[str, str], str]) -> None:
    """Lane and area are one concept. ``lane`` is canonical, as a link; ``area`` is what the vault used before."""
    named: dict[str, str] = {}
    for name in ("lane", "area"):
        value = properties.get(name)
        if _empty(value):
            continue
        written = value
        # An unquoted [[link]] is read by YAML as a list in a list.
        if isinstance(value, list) and len(value) == 1 and isinstance(value[0], list) and len(value[0]) == 1:
            written = f"[[{value[0][0]}]]"
        cleaned = code(written, lane=True) if isinstance(written, str) else None
        note.columns[f"{name}_text"] = written if isinstance(written, str) else json.dumps(value, ensure_ascii=False)
        if cleaned is None:
            note.finding(name, "invalid_value", value)
            continue
        if ("lane", cleaned) in aliases:
            note.finding(name, "misspelled_value", written)
            cleaned = aliases["lane", cleaned]
        if name == "area":
            note.finding(name, "deprecated_property", written)
        elif written is not value or not _ONE_LINK.fullmatch(written.strip()):
            note.finding(name, "not_canonical_form", value)
        named[name] = cleaned
    if len(set(named.values())) > 1:
        note.finding("lane", "conflicting_values", f"lane: {named['lane']}, area: {named['area']}")
    note.lane = named.get("lane") or named.get("area")


# Loading ------------------------------------------------------------------------------------------------------------

#: The reasons that depend on other notes.
_VAULT_WIDE = ("unknown_lane", "unknown_link", "untyped_note", "empty_note", "duplicate_content")

NOTE_COLUMNS = [
    "note_path", "note_label", "note_description", "note_sort", "title", "folder", "top_folder", "is_archived",
    "is_template", "declared_type", "note_type", "note_type_label", "status", "status_label", "kind", "kind_label",
    "lane_key", "lane_text", "area_text", "domain_key", "domain_text", "topic_keys", "link_targets", "authors",
    "organization", "url", "publication_year", "template_version", *DATE_PROPERTIES.values(),
    "has_readable_properties", "log_days", "dod_boxes", "dod_ticked", "thought_words", "review_words", "review_cycle",
    "parent_text",
]
TASK_COLUMNS = ["task_id", "task_label", "task_description", "task_sort", "task_text", "note_key", "priority",
                "priority_label", "priority_sort", "recurrence", "depends_on", "created_on"]
LANE_COLUMNS = ["lane_code", "lane_label", "lane_description", "lane_sort", "is_defined", "lane_note_key"]
_PRIORITIES = {"lowest": 1, "low": 2, None: 3, "medium": 4, "high": 5, "highest": 6}
_TASK_DATES = {"created_date_sk": "created", "start_date_sk": "start_date", "scheduled_date_sk": "scheduled_date",
               "due_date_sk": "due_date", "done_date_sk": "done_date", "cancelled_date_sk": "cancelled_date"}
# The date and hour of an observation, in Warsaw.
_OBSERVED = """COALESCE((SELECT date_sk FROM silver.dim_date
                         WHERE date_day = ($observed_at::timestamptz AT TIME ZONE 'Europe/Warsaw')::date), -1),
               (SELECT hour_sk FROM silver.dim_hour
                WHERE hour_of_day = extract(hour FROM $observed_at::timestamptz AT TIME ZONE 'Europe/Warsaw'))"""


def pending(engine: PostgresEngine) -> list[int]:
    """The accepted vault ingestions silver has not taken in, oldest first."""
    rows = engine.fetch_all("""
        SELECT i.ingestion_id AS id FROM bronze.ingestion i
        WHERE i.source_system = 'obsidian' AND i.status = 'accepted' AND NOT EXISTS (
            SELECT 1 FROM silver.load_step s
            WHERE s.subject = 'obsidian' AND s.ingestion_id = i.ingestion_id AND NOT s.is_deleted)
        ORDER BY i.ingestion_id""")
    return [row["id"] for row in rows]


def load_ingestion(engine: PostgresEngine, ingestion: int) -> None:
    """Apply one ingestion. Call it inside a transaction, for the ingestions in order."""
    engine.execute("SET LOCAL jit = off")
    observed_at = engine.fetch_one(
        "SELECT observed_at FROM bronze.ingestion WHERE ingestion_id = $id", {"id": ingestion})["observed_at"]
    records = engine.fetch_all("""
        SELECT r.entity, r.natural_key, r.is_deleted, r.payload::text AS payload, c.body
        FROM bronze.record r
        LEFT JOIN bronze.content c ON r.entity = 'note' AND c.content_hash = r.payload->>'body_hash'
        WHERE r.source_system = 'obsidian' AND r.ingestion_id = $id
        ORDER BY r.entity, r.natural_key""", {"id": ingestion})
    if records:
        baseline = not engine.fetch_one(
            "SELECT 1 AS x FROM silver.load_step WHERE subject = 'obsidian' AND NOT is_deleted LIMIT 1")
        for record in records:
            record["payload"] = json.loads(record["payload"]) if record["payload"] else {}  # a deletion has none
        run = _Run(engine, ingestion, observed_at, baseline)
        run.notes([r for r in records if r["entity"] == "note"])
        run.tasks([r for r in records if r["entity"] == "task"])
    engine.execute("INSERT INTO silver.load_step (subject, ingestion_id) VALUES ('obsidian', $id)", {"id": ingestion})


class _Run:
    def __init__(self, engine: PostgresEngine, ingestion: int, observed_at: datetime, baseline: bool):
        self.engine = engine
        self.ingestion = ingestion
        self.observed_at = observed_at
        self.baseline = baseline
        self.change_kinds = {row["change_kind_code"]: row["change_kind_sk"] for row in engine.fetch_all(
            "SELECT change_kind_code, change_kind_sk FROM silver.dim_change_kind WHERE change_kind_sk > 0")}

    # Helpers ---------------------------------------------------------------------------------------------------------

    def current(self, dimension: str) -> dict[int, dict]:
        rows = self.engine.fetch_all(f"SELECT * FROM silver.{dimension}_current WHERE {dimension}_key > 0")
        return {row[f"{dimension}_key"]: row for row in rows}

    def keys(self, dimension: str, count: int) -> list[int]:
        rows = self.engine.fetch_all(
            f"SELECT nextval('silver.{dimension}_keys') AS key FROM generate_series(1, $count::integer)",
            {"count": count})
        return [row["key"] for row in rows]

    def insert(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        columns = list(rows[0])
        self.engine.execute_many(
            f"INSERT INTO silver.{table} ({', '.join(columns)}) VALUES ({', '.join('$' + c for c in columns)})",
            [dict(row) for row in rows])

    def version(self, dimension: str, columns: list[str], current: Mapping[int, Mapping], desired: Mapping[int, Mapping]
                ) -> set[int]:
        """Add a version for every entity that is new or differs from its current one. Returns their keys."""
        rows = []
        for key, wanted in sorted(desired.items()):
            now = current.get(key)
            if now is None and wanted["is_deleted"]:
                continue
            if now is not None and all(now[c] == wanted[c] for c in [*columns, "is_deleted"]):
                continue
            rows.append({f"{dimension}_key": key, **{c: wanted[c] for c in columns},
                         "is_deleted": wanted["is_deleted"], "valid_from": self.observed_at,
                         "ingestion_id": self.ingestion})
        self.insert(f"dim_{dimension}", rows)
        return {row[f"{dimension}_key"] for row in rows}

    def retire(self, table: str, key: str, rows: Sequence[int]) -> None:
        if rows:
            ended = ", resolved_ingestion_id = $ingestion" if table == "reject" else ""
            self.engine.execute(f"UPDATE silver.{table} SET is_deleted = true{ended} WHERE {key} = ANY($rows::bigint[])",
                                {"rows": list(rows), **({"ingestion": self.ingestion} if ended else {})})

    def findings(self, entity: str, natural_keys: Sequence[str] | None, reasons: Sequence[str],
                 found: Mapping[tuple[str, str, str], str]) -> None:
        """Bring the live findings of these keys (or of all, if ``None``) and reasons in line with ``found``."""
        wanted = {key: value[:200] for key, value in found.items()}  # (natural key, field, reason) -> value
        live = self.engine.fetch_all("""
            SELECT reject_sk, natural_key, field, reason_code, rejected_value FROM silver.reject
            WHERE NOT is_deleted AND source_system_sk = 1 AND entity = $entity AND reason_code = ANY($reasons::text[])
              AND ($every::boolean OR natural_key = ANY($keys::text[]))""",
            {"entity": entity, "reasons": list(reasons), "every": natural_keys is None,
             "keys": list(natural_keys or [])})
        gone = []
        for row in live:
            key = (row["natural_key"], row["field"], row["reason_code"])
            if wanted.get(key) == row["rejected_value"]:
                del wanted[key]
            else:
                gone.append(row["reject_sk"])
        self.retire("reject", "reject_sk", gone)
        self.insert("reject", [
            {"source_system_sk": 1, "entity": entity, "natural_key": natural, "field": name, "rejected_value": value,
             "reason_code": reason, "reason": _REASONS[reason], "ingestion_id": self.ingestion}
            for (natural, name, reason), value in sorted(wanted.items())])

    def observed_fact(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        columns = list(rows[0])
        self.engine.execute_many(
            f"""INSERT INTO silver.{table} ({', '.join(columns)}, observed_at, date_sk, hour_sk, ingestion_id)
                VALUES ({', '.join('$' + c for c in columns)}, $observed_at, {_OBSERVED}, $ingestion_id)""",
            [{**row, "observed_at": self.observed_at, "ingestion_id": self.ingestion} for row in rows])

    # Notes -----------------------------------------------------------------------------------------------------------

    def notes(self, records: list[dict]) -> None:
        if not records:
            return
        current = self.current("note")
        by_path: dict[str, int] = {}
        for key, row in sorted(current.items(), key=lambda item: not item[1]["is_deleted"]):
            by_path[row["note_path"]] = key  # a live note wins over a deleted one that had its path
        previous = {row["note_key"]: row for row in self.engine.fetch_all("""
            SELECT DISTINCT ON (note_key) note_key, file_sha256, body_hash, head_hash, size_bytes
            FROM silver.fact_note_state WHERE NOT is_deleted ORDER BY note_key, ingestion_id DESC""")}
        paths = {r["natural_key"]: unicodedata.normalize("NFC", r["natural_key"]) for r in records}
        live = {path: key for path, key in by_path.items() if not current[key]["is_deleted"]}
        removed = {paths[r["natural_key"]]: live[paths[r["natural_key"]]]
                   for r in records if r["is_deleted"] and paths[r["natural_key"]] in live}
        written = {paths[r["natural_key"]]: r for r in records if not r["is_deleted"]}
        renamed = self._renames(removed, {p: r for p, r in written.items() if p not in live}, previous, current)
        fresh = [p for p in written if p not in live and p not in renamed and p not in by_path]
        new_keys = dict(zip(fresh, self.keys("note", len(fresh))))
        keys = {path: renamed.get(path) or live.get(path) or by_path.get(path) or new_keys[path] for path in written}

        desired = {key: dict(row) for key, row in current.items()}
        for path, key in removed.items():
            if key not in renamed.values():
                desired[key]["is_deleted"] = True
        aliases = {(row["value_kind"], row["alias_code"]): row["value_code"] for row in self.engine.fetch_all(
            "SELECT value_kind, alias_code, value_code FROM silver.value_alias WHERE NOT is_deleted")}
        parsed = {path: read_note(path, r["payload"], r["body"] or "", aliases) for path, r in written.items()}
        for path, note in parsed.items():
            desired[keys[path]] = {**note.columns, "is_deleted": False}
        self._label_notes(desired)

        lanes = self._lanes(desired, {n.lane for n in parsed.values() if n.lane})
        domains = self._values("domain", {n.domain for n in parsed.values() if n.domain})
        topics = self._values("topic", {t for n in parsed.values() for t in n.topics})
        for path, note in parsed.items():
            wanted = desired[keys[path]]
            unread = -2 if note.columns["has_readable_properties"] else -1
            wanted["lane_key"] = lanes[note.lane] if note.lane else unread
            wanted["domain_key"] = domains[note.domain] if note.domain else unread
            wanted["topic_keys"] = sorted(topics[t] for t in note.topics)

        versioned = self.version("note", NOTE_COLUMNS, current, desired)
        sks = {row["note_key"]: row["note_sk"] for row in
               self.engine.fetch_all("SELECT note_key, note_sk FROM silver.note_current WHERE note_key > 0")}
        self.insert("bridge_note_topic", [
            {"note_sk": sks[key], "topic_key": topic, "ingestion_id": self.ingestion}
            for key in sorted(versioned) if not desired[key]["is_deleted"] for topic in desired[key]["topic_keys"]])
        self._links(desired, sks)
        self._note_states(records, paths, keys, removed, renamed, previous, current, desired, sks)
        self._note_findings(list(paths.values()), parsed, desired)

    @staticmethod
    def _renames(removed: Mapping[str, int], added: Mapping[str, dict], previous: Mapping[int, dict],
                 current: Mapping[int, Mapping]) -> dict[str, int]:
        """The new paths that are removed notes.

        First by content: exactly one removed and one added note have identical files. Empty files are all
        identical, so they say nothing. Then, of those left, by identity: exactly one removed and one added note
        have the same file name and state the same creation date, as a note moved and edited at once does.
        """
        def matched(gone: Mapping[Any, list[int]], come: Mapping[Any, list[str]]) -> dict[str, int]:
            return {come[mark][0]: keys[0] for mark, keys in gone.items()
                    if len(keys) == 1 and len(come.get(mark, [])) == 1}

        gone: dict[Any, list[int]] = defaultdict(list)
        for key in removed.values():
            state = previous.get(key)
            if state and state["size_bytes"]:
                gone[state["file_sha256"]].append(key)
        come: dict[Any, list[str]] = defaultdict(list)
        for path, record in added.items():
            come[record["payload"]["sha256"]].append(path)
        renamed = matched(gone, come)

        gone, come = defaultdict(list), defaultdict(list)
        for path, key in removed.items():
            if key not in renamed.values() and current[key]["created_on"]:
                gone[posixpath.basename(path), current[key]["created_on"]].append(key)
        for path, record in added.items():
            created = _date((record["payload"].get("frontmatter") or {}).get("created"))
            if path not in renamed and created:
                come[posixpath.basename(path), created].append(path)
        return renamed | matched(gone, come)

    @staticmethod
    def _label_notes(desired: Mapping[int, dict]) -> None:
        """A note is labelled by its title; where titles collide, by its folder too, else by its path."""
        live = [note for note in desired.values() if not note["is_deleted"]]
        titles = Counter(note["title"].lower() for note in live)

        def with_folder(note: Mapping) -> str:
            return f"{note['title']} ({posixpath.basename(note['folder']) or 'vault root'})"

        folders = Counter(with_folder(note).lower() for note in live if titles[note["title"].lower()] > 1)
        for note in live:
            if titles[note["title"].lower()] == 1:
                label = note["title"]
            elif folders[with_folder(note).lower()] == 1:
                label = with_folder(note)
            else:
                label = f"{note['title']} ({note['note_path'].removesuffix('.md')})"
            kind = f"{note['note_type_label']} note" if note["note_type"] else "Note of no stated type"
            note["note_label"] = label
            note["note_sort"] = label.lower()
            note["note_description"] = f"{kind} in {note['folder'] or 'the root of the vault'}."

    def _values(self, dimension: str, codes: set[str]) -> dict[str, int]:
        """The keys of domains or topics by code, adding those not seen before."""
        current = self.current(dimension)
        known = {row[f"{dimension}_code"]: key for key, row in current.items()}
        missing = sorted(codes - known.keys())
        desired = {}
        for value, key in zip(missing, self.keys(dimension, len(missing))):
            label = _words(value)
            known[value] = key
            desired[key] = {f"{dimension}_code": value, f"{dimension}_label": label,
                            f"{dimension}_description": f"The {dimension} {label}, as notes state it.",
                            f"{dimension}_sort": label.lower(), "is_deleted": False}
        columns = [f"{dimension}_{part}" for part in ("code", "label", "description", "sort")]
        self.version(dimension, columns, {}, desired)
        return known

    def _lanes(self, notes: Mapping[int, Mapping], codes: set[str]) -> dict[str, int]:
        """The keys of lanes by code. The notes in 20_Lanes define lanes; other values are lanes without such a note."""
        defined = {}
        for key, note in sorted(notes.items(), key=lambda item: item[1]["note_path"]):
            if note["folder"] == LANES_FOLDER and not note["is_deleted"]:
                value = code(note["title"], lane=True)
                if value:
                    defined.setdefault(value, (key, note["title"]))
        current = self.current("lane")
        known = {row["lane_code"]: key for key, row in current.items()}
        missing = sorted((codes | defined.keys()) - known.keys())
        known.update(zip(missing, self.keys("lane", len(missing))))
        desired = {}
        for value, key in known.items():
            if value in defined:
                note_key, title = defined[value]
                label = re.sub(r"^\d+[\s_.-]+", "", title)
                description, sort = f"The lane {label}, defined by its note in {LANES_FOLDER}.", title.lower()
            else:
                note_key, label = -1, current[key]["lane_label"] if key in current else _words(value)
                description = f"The lane {label}. Notes name it, and no note in {LANES_FOLDER} defines it."
                sort = f"~{label.lower()}"
            desired[key] = {"lane_code": value, "lane_label": label, "lane_description": description,
                            "lane_sort": sort, "is_defined": value in defined, "lane_note_key": note_key,
                            "is_deleted": False}
        self.version("lane", LANE_COLUMNS, current, desired)
        return known

    def _links(self, notes: Mapping[int, Mapping], sks: Mapping[int, int]) -> None:
        """Link rows for the current versions, each leading where its target leads now."""
        live = {key: note for key, note in notes.items() if not note["is_deleted"]}
        index = LinkIndex({note["note_path"]: key for key, note in live.items()})
        wanted = {}
        for key, note in live.items():
            for written in note["link_targets"]:
                target = written.removeprefix("!")
                wanted[sks[key], target, written != target] = index.resolve(target, note["note_path"])
        gone = []
        for row in self.engine.fetch_all("""
                SELECT l.note_link_sk, l.note_sk, l.link_target, l.is_embed, l.target_note_key
                FROM silver.bridge_note_link l JOIN silver.note_current n USING (note_sk)
                WHERE NOT l.is_deleted AND NOT n.is_deleted"""):
            key = (row["note_sk"], row["link_target"], row["is_embed"])
            if wanted.get(key) == row["target_note_key"]:
                del wanted[key]
            else:
                gone.append(row["note_link_sk"])
        self.retire("bridge_note_link", "note_link_sk", gone)
        self.insert("bridge_note_link", [
            {"note_sk": sk, "link_target": target, "is_embed": embed, "target_note_key": found,
             "ingestion_id": self.ingestion} for (sk, target, embed), found in sorted(wanted.items())])

    def _note_states(self, records, paths, keys, removed, renamed, previous, current, desired, sks) -> None:
        facts = []
        for record in records:
            path = paths[record["natural_key"]]
            empty = {"modified_at": None, "size_bytes": None, "line_count": None, "word_count": None,
                     "link_count": None, "body_changed": False, "properties_changed": False, "file_sha256": None,
                     "body_hash": None, "head_hash": None}
            if record["is_deleted"]:
                key = removed.get(path)
                if key is None or key in renamed.values():
                    continue
                facts.append({"note_sk": sks[key], "note_key": key, "change_kind_sk": self.change_kinds["removed"],
                              **empty})
                continue
            key, payload, body = keys[path], record["payload"], record["body"] or ""
            before = previous.get(key)
            head = _sha256(payload.get("head") or "")
            returned = key in current and current[key]["is_deleted"]
            if path in renamed:
                kind = "renamed"
            elif key not in current or returned:
                kind = "baseline" if self.baseline else "added"
            elif before and before["file_sha256"] == payload["sha256"]:
                continue  # only the file's time changed
            else:
                kind = "changed"
            known = before is not None and before["file_sha256"] is not None
            facts.append({
                "note_sk": sks[key], "note_key": key, "change_kind_sk": self.change_kinds[kind],
                "modified_at": datetime.fromisoformat(payload["mtime"]), "size_bytes": payload["size"],
                "line_count": len(body.splitlines()), "word_count": len(body.split()),
                "link_count": len(desired[key]["link_targets"]),
                "body_changed": known and before["body_hash"] != payload["body_hash"],
                "properties_changed": known and before["head_hash"] != head,
                "file_sha256": payload["sha256"], "body_hash": payload["body_hash"], "head_hash": head,
            })
        self.observed_fact("fact_note_state", facts)

    def _note_findings(self, paths: list[str], parsed: Mapping[str, Note], desired: Mapping[int, Mapping]) -> None:
        found = {(path, name, reason): ", ".join(values)
                 for path, note in parsed.items() for (name, reason), values in note.findings.items()}
        self.findings("note", paths, [r for r in _REASONS if r not in (*_VAULT_WIDE, "duplicate_task_id",
                                                         "invalid_subject_map", "missing_subject_map")], found)
        self.findings("note", None, _VAULT_WIDE, self._vault_findings(desired))
    def _vault_findings(self, desired: Mapping[int, Mapping]) -> dict[tuple[str, str, str], str]:
        """What depends on other notes, so every note is looked at: lanes without a note, parents that lead nowhere,
        untyped, empty and identical notes."""
        live = {key: note for key, note in desired.items() if key > 0 and not note["is_deleted"]}
        undefined = {row["lane_key"]: row["lane_code"] for row in self.engine.fetch_all(
            "SELECT lane_key, lane_code FROM silver.lane_current WHERE lane_key > 0 AND NOT is_defined")}
        found = {(note["note_path"], "lane", "unknown_lane"): undefined[note["lane_key"]]
                 for note in live.values() if note["lane_key"] in undefined}
        index = LinkIndex({note["note_path"]: key for key, note in live.items()})
        files = {row["note_key"]: row for row in self.engine.fetch_all("""
            SELECT DISTINCT ON (note_key) note_key, size_bytes, body_hash, word_count
            FROM silver.fact_note_state WHERE NOT is_deleted ORDER BY note_key, ingestion_id DESC""")}
        # Archived notes are not asked to be typed or filled, nor are they copies of anything.
        kept = {key: note for key, note in live.items() if not note["is_archived"] and files.get(key)}
        bodies = Counter(files[key]["body_hash"] for key in kept if files[key]["word_count"])  # no text, no copy
        for note in live.values():
            if note["parent_text"]:
                for target in links("", {"parent": note["parent_text"]}):
                    if index.resolve(target, note["note_path"]) == -1:
                        found[note["note_path"], "parent", "unknown_link"] = note["parent_text"]
        for key, note in kept.items():
            path, state = note["note_path"], files[key]
            if note["is_template"]:
                continue
            if note["note_type"] is None and not path.startswith(("_system/", "00_Inbox/")):
                found[path, "type", "untyped_note"] = ""
            if not state["size_bytes"]:
                if note["note_type"] != "evergreen":
                    found[path, "", "empty_note"] = ""
            elif state["word_count"] and bodies[state["body_hash"]] > 1:
                found[path, "", "duplicate_content"] = state["body_hash"][:12]
        return found

    # Tasks -----------------------------------------------------------------------------------------------------------

    def tasks(self, records: list[dict]) -> None:
        if not records:
            return
        current = self.current("task")
        by_id = {row["task_id"]: key for key, row in current.items()}
        notes = {row["note_path"]: row for row in self.engine.fetch_all(
            "SELECT note_path, note_key, note_sk FROM silver.note_current WHERE note_key > 0 AND NOT is_deleted")}
        fresh = [r["natural_key"] for r in records if not r["is_deleted"] and r["natural_key"] not in by_id]
        new_keys = dict(zip(fresh, self.keys("task", len(fresh))))
        desired = {key: dict(row) for key, row in current.items()}
        said: dict[int, dict] = {}
        for record in records:
            task_id, payload = record["natural_key"], record["payload"]
            key = by_id.get(task_id) or new_keys.get(task_id)
            if record["is_deleted"]:
                if key is not None and not current[key]["is_deleted"]:
                    desired[key]["is_deleted"] = True
                    said[key] = {}
                continue
            priority = (payload.get("priority") or "").removesuffix(" priority") or None
            note = notes.get(unicodedata.normalize("NFC", payload["note_path"]))
            desired[key] = {
                "task_id": task_id, "task_text": payload.get("content") or "",
                "note_key": note["note_key"] if note else -1, "priority": priority,
                "priority_label": _words(priority) if priority else "Normal",
                "priority_sort": _PRIORITIES.get(priority, 3), "recurrence": payload.get("recurring"),
                "depends_on": payload.get("depends_on"), "created_on": _date(payload.get("created")),
                "is_deleted": False,
            }
            said[key] = payload
        self._label_tasks(desired)
        versioned = self.version("task", TASK_COLUMNS, current, desired)
        self._task_changes(desired, current, said, versioned, notes)
        ids = [r["natural_key"] for r in records]
        self.findings("task", ids, ["duplicate_task_id"], {
            (r["natural_key"], "id", "duplicate_task_id"): r["natural_key"].split("#")[0]
            for r in records if not r["is_deleted"] and "#" in r["natural_key"]})

    @staticmethod
    def _label_tasks(desired: Mapping[int, dict]) -> None:
        """A task is labelled by its text; where texts collide, also by its creation date, else by its id."""
        live = [task for task in desired.values() if not task["is_deleted"]]
        texts = Counter((task["task_text"] or "Task without text").lower() for task in live)

        def dated(task: Mapping) -> str:
            when = f"created {task['created_on']:%-d %b %Y}" if task["created_on"] else "no creation date"
            return f"{task['task_text'] or 'Task without text'} ({when})"

        dates = Counter(dated(task).lower() for task in live)
        for task in live:
            base = task["task_text"] or "Task without text"
            if texts[base.lower()] == 1:
                label = base
            elif dates[dated(task).lower()] == 1:
                label = dated(task)
            else:
                label = f"{base} (id {task['task_id']})"
            task["task_label"] = label
            task["task_sort"] = label.lower()
            task["task_description"] = f"Task with the id {task['task_id']}."

    def _task_changes(self, desired, current, said, versioned, notes) -> None:
        statuses = {row["task_status_code"]: row["task_status_sk"] for row in self.engine.fetch_all(
            "SELECT task_status_code, task_status_sk FROM silver.dim_task_status WHERE task_status_sk > 0")}
        days = {_date(payload.get(name)) for payload in said.values() for name in _TASK_DATES.values()} - {None}
        date_keys = {row["date_day"]: row["date_sk"] for row in self.engine.fetch_all(
            "SELECT date_day, date_sk FROM silver.dim_date WHERE date_day = ANY($days::date[])", {"days": list(days)})}
        previous = {row["task_key"]: row for row in self.engine.fetch_all(f"""
            SELECT DISTINCT ON (task_key) task_key, task_status_sk, status_symbol, {', '.join(_TASK_DATES)}
            FROM silver.fact_task_change WHERE NOT is_deleted ORDER BY task_key, ingestion_id DESC""")}
        sks = {row["task_key"]: row["task_sk"] for row in
               self.engine.fetch_all("SELECT task_key, task_sk FROM silver.task_current WHERE task_key > 0")}
        note_sks = {row["note_key"]: row["note_sk"] for row in
                    self.engine.fetch_all("SELECT note_key, note_sk FROM silver.note_current")}
        facts = []
        for key, payload in sorted(said.items()):
            removed = desired[key]["is_deleted"]
            state = {"task_status_sk": -1 if removed else statuses.get(payload.get("state"), -1),
                     "status_symbol": payload.get("status_symbol")}
            for column, name in _TASK_DATES.items():
                day = _date(payload.get(name))
                state[column] = -2 if day is None else date_keys.get(day, -1)
            returned = key in current and current[key]["is_deleted"]
            if removed:
                kind = "removed"
            elif key not in current or returned:
                kind = "baseline" if self.baseline else "added"
            elif key not in versioned and all(previous.get(key, {}).get(c) == v for c, v in state.items()):
                continue
            else:
                kind = "changed"
            note_key = desired[key]["note_key"]
            facts.append({"task_sk": sks[key], "task_key": key, "note_sk": note_sks.get(note_key, -1),
                          "note_key": note_key, "change_kind_sk": self.change_kinds[kind], **state})
        self.observed_fact("fact_task_change", facts)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
