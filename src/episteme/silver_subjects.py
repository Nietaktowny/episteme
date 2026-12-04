"""The subjects of silver: which group each belongs to, as the Subjects note of the vault says. See ``docs/silver.md``.

The note is read from bronze, one version after another, and only its ``Groups`` table. Values are taken as written.
A version that cannot be read, or the note's removal, leaves the groups as they were and raises a finding.
"""

import re

from episteme.database._postgres import PostgresEngine
from episteme.silver_vault import _Run, _words, code

#: The note of the vault that groups the subjects.
SUBJECTS_NOTE = "_system/My PKM/Subjects.md"
_COLUMNS = ["subject_code", "subject_label", "subject_description", "subject_sort", "subject_group_label",
            "subject_group_sort"]


def read_groups(body: str) -> list[tuple[str, str]]:
    """The (group, subject) rows of the table under the ``Groups`` heading.

    Raises:
        ValueError: There is no such table, or a row of it cannot be taken as written.

    Examples:
        >>> read_groups("## Groups\\n\\n| Group | Subject |\\n|---|---|\\n| Data | statistics |\\n\\n## Next")
        [('Data', 'statistics')]
    """
    lines = body.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if re.fullmatch(r"#{1,6}\s+Groups\s*", line)) + 1
    except StopIteration:
        raise ValueError("no Groups heading") from None
    table = []
    for line in lines[start:]:
        line = line.strip()
        if line.startswith("|"):
            table.append([cell.strip() for cell in line.strip("|").split("|")])
        elif table or line.startswith("#"):
            break
    if len(table) < 3 or [cell.lower() for cell in table[0]] != ["group", "subject"]:
        raise ValueError("no table with the columns Group and Subject")
    found: dict[str, str] = {}
    for row in table[2:]:
        if len(row) != 2 or not all(row):
            raise ValueError(f"a row without a group and a subject: {' | '.join(row)}")
        group, subject = row
        if code(subject) != subject:
            raise ValueError(f"not a subject in lowercase_snake_case: {subject}")
        if subject in found:
            raise ValueError(f"listed twice: {subject}")
        found[subject] = group
    return [(group, subject) for subject, group in found.items()]


def pending(engine: PostgresEngine) -> list[int]:
    """The accepted vault ingestions with a version of the note that is not taken in yet, oldest first."""
    rows = engine.fetch_all("""
        SELECT r.ingestion_id AS id FROM bronze.record r
        JOIN bronze.ingestion i ON i.ingestion_id = r.ingestion_id AND i.source_system = r.source_system
        WHERE r.source_system = 'obsidian' AND r.entity = 'note' AND r.natural_key = $path AND i.status = 'accepted'
          AND NOT EXISTS (SELECT 1 FROM silver.load_step s
                          WHERE s.subject = 'subjects' AND s.ingestion_id = r.ingestion_id AND NOT s.is_deleted)
        ORDER BY r.ingestion_id""", {"path": SUBJECTS_NOTE})
    return [row["id"] for row in rows]


def load_ingestion(engine: PostgresEngine, ingestion: int) -> None:
    """Apply the version of the note one ingestion brought. Call it inside a transaction, in order."""
    record = engine.fetch_one("""
        SELECT r.is_deleted, c.body, i.observed_at FROM bronze.record r
        JOIN bronze.ingestion i ON i.ingestion_id = r.ingestion_id AND i.source_system = r.source_system
        LEFT JOIN bronze.content c ON c.content_hash = r.payload->>'body_hash'
        WHERE r.source_system = 'obsidian' AND r.entity = 'note' AND r.natural_key = $path
          AND r.ingestion_id = $id""", {"path": SUBJECTS_NOTE, "id": ingestion})
    run = _Run(engine, ingestion, record["observed_at"], False)
    found: dict[tuple[str, str, str], str] = {}
    groups: list[tuple[str, str]] | None = None
    if record["is_deleted"]:
        found[SUBJECTS_NOTE, "", "missing_subject_map"] = ""
    else:
        try:
            groups = read_groups(record["body"] or "")
        except ValueError as error:
            found[SUBJECTS_NOTE, "", "invalid_subject_map"] = str(error)
    run.findings("subject_map", None, ["invalid_subject_map", "missing_subject_map"], found)
    if groups is not None:
        _version(run, groups)
    engine.execute("INSERT INTO silver.load_step (subject, ingestion_id) VALUES ('subjects', $id)", {"id": ingestion})


def _version(run: _Run, groups: list[tuple[str, str]]) -> None:
    current = run.current("subject")
    known = {row["subject_code"]: key for key, row in current.items()}
    missing = [subject for _, subject in groups if subject not in known]
    known.update(zip(missing, run.keys("subject", len(missing))))
    order = {group: n for n, group in enumerate(dict.fromkeys(group for group, _ in groups), 1)}
    desired = {key: {**row, "is_deleted": True} for key, row in current.items()}  # unless still listed
    for group, subject in groups:
        label = _words(subject)
        desired[known[subject]] = {
            "subject_code": subject, "subject_label": label,
            "subject_description": f"The subject {label}, in the group {group}.", "subject_sort": label.lower(),
            "subject_group_label": group, "subject_group_sort": order[group], "is_deleted": False}
    run.version("subject", _COLUMNS, current, desired)
