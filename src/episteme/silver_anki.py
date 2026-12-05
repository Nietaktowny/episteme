"""Silver for Anki: what each accepted bronze ingestion changed, applied in order. See ``docs/silver.md``.

Every statement reads bronze through its keys and in bounded pieces: the database may have little memory.
"""

import html
import json
import re

from episteme.database._postgres import PostgresEngine

#: Reviews taken in per statement.
REVIEW_BATCH = 20_000
#: Notes whose text is read and cleaned at a time.
NOTE_BATCH = 2_000
TITLE_LENGTH = 80

#: Why an Anki note is reported.
_NOTE_REASONS = {
    "no_subject": "The note has no domain tag.",
    "empty_first_field": "The first field of the note is empty.",
    "empty_field": "Another field of the note is empty.",
    "duplicate_front": "Another note of the same type has the same first field.",
}

_SOUND = re.compile(r"\[sound:[^\]]*\]")
_CLOZE = re.compile(r"\{\{c\d+::(.*?)(?:::[^{}]*?)?\}\}", re.S)
_HIDDEN = re.compile(r"<(style|script)\b.*?</\1>", re.S | re.I)
_IMAGE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']?([^"'>\s]+)[^>]*>""", re.I)
_TAG = re.compile(r"<[^>]*>")


def title(field: str) -> str | None:
    """The text of a field without its formatting, cut to a label's length. An image alone gives its file name.

    Examples:
        >>> title("<div>Stolica {{c1::Polski::kraj}}&nbsp;to</div> [sound:a.mp3]")
        'Stolica Polski to'
        >>> title('<img src="map.png">'), title("  ")
        ('map.png', None)
    """
    def clean(text: str) -> str:
        return " ".join(html.unescape(_TAG.sub(" ", text)).split())

    text = _CLOZE.sub(r"\1", _HIDDEN.sub(" ", _SOUND.sub(" ", field)))
    result = clean(text) or clean(_IMAGE.sub(r" \1 ", text))
    return result[:TITLE_LENGTH].rstrip() or None


def pending(engine: PostgresEngine) -> list[int]:
    """The accepted Anki ingestions silver has not taken in, oldest first."""
    rows = engine.fetch_all("""
        SELECT i.ingestion_id AS id FROM bronze.ingestion i
        WHERE i.source_system = 'anki' AND i.status = 'accepted' AND NOT EXISTS (
            SELECT 1 FROM silver.load_step s
            WHERE s.subject = 'anki' AND s.ingestion_id = i.ingestion_id AND NOT s.is_deleted)
        ORDER BY i.ingestion_id""")
    return [row["id"] for row in rows]


def load_ingestion(engine: PostgresEngine, ingestion: int) -> None:
    """Apply one ingestion. Call it inside a transaction, for the ingestions in order."""
    # Compiling these long statements costs more memory than a small database has, and saves nothing.
    engine.execute("SET LOCAL jit = off")
    at = engine.fetch_one("SELECT observed_at FROM bronze.ingestion WHERE ingestion_id = $id", {"id": ingestion})
    changed = {row["entity"] for row in engine.fetch_all(
        "SELECT DISTINCT entity FROM bronze.record WHERE ingestion_id = $id", {"id": ingestion})}
    baseline = not engine.fetch_one(
        "SELECT 1 AS x FROM silver.load_step WHERE subject = 'anki' AND NOT is_deleted LIMIT 1")
    run = _Run(engine, ingestion, at["observed_at"])
    if "note_type" in changed:
        run.note_types()
    if changed & {"deck", "deck_options"}:
        run.decks()
    if changed & {"note", "note_type"}:
        run.notes()
        run.tags()
        run.findings()
    if changed & {"card", "note", "note_type", "deck", "deck_options"}:
        run.cards()
    if "card" in changed:
        run.card_changes(baseline)
    if "review" in changed:
        run.reviews()
    engine.execute("INSERT INTO silver.load_step (subject, ingestion_id) VALUES ('anki', $id)", {"id": ingestion})


# The records of one entity in the ingestion being applied.
_DELTA = """SELECT natural_key, is_deleted, payload FROM bronze.record
    WHERE source_system = 'anki' AND entity = '{entity}' AND ingestion_id = $ingestion"""


class _Run:
    def __init__(self, engine: PostgresEngine, ingestion: int, observed_at):
        self.engine = engine
        self.values = {"ingestion": ingestion, "at": observed_at}

    def execute(self, sql: str, **values) -> None:
        wanted = {**self.values, **values}
        self.engine.execute(sql, {name: value for name, value in wanted.items() if re.search(rf"\${name}\b", sql)})

    def stage(self, name: str, sql: str) -> None:
        """Fill the temporary table ``name`` with the rows of ``sql``."""
        if self.exists(name):
            self.execute(f"TRUNCATE pg_temp.{name}")
            self.execute(f"INSERT INTO pg_temp.{name} {sql}")
        else:
            self.execute(f"CREATE TEMP TABLE {name} ON COMMIT DROP AS {sql}")
        self.execute(f"ANALYZE {name}")

    def empty(self, name: str, columns: str) -> None:
        """An empty temporary table ``name``."""
        if self.exists(name):
            self.execute(f"TRUNCATE pg_temp.{name}")
        else:
            self.execute(f"CREATE TEMP TABLE {name} ({columns}) ON COMMIT DROP")

    def exists(self, name: str) -> bool:
        # A rebuild applies every ingestion in one transaction. Dropping and creating a table for each would keep a
        # lock on every one until the commit, more than the database has room for, so a table is used again.
        return self.engine.fetch_one("SELECT to_regclass($name) AS t", {"name": f"pg_temp.{name}"})["t"] is not None

    def version(self, dimension: str, natural: str, columns: list[str]) -> None:
        """Add a version for every row of ``stage_<dimension>`` that differs from the current one, or is new."""
        names = ", ".join(columns)
        staged = ", ".join(f"s.{column}" for column in columns)
        current = ", ".join(f"c.{column}" for column in columns)
        self.execute(f"""
            INSERT INTO silver.dim_{dimension} ({dimension}_key, {natural}, {names}, is_deleted, valid_from, ingestion_id)
            SELECT COALESCE(c.{dimension}_key, nextval('silver.{dimension}_keys')), s.{natural}, {staged}, s.is_deleted,
                   $at, $ingestion
            FROM stage_{dimension} s
            LEFT JOIN silver.dim_{dimension} c ON c.{natural} = s.{natural} AND c.is_current
            WHERE (c.{natural} IS NULL AND NOT s.is_deleted)
               OR (c.{natural} IS NOT NULL AND ROW({staged}, s.is_deleted) IS DISTINCT FROM ROW({current}, c.is_deleted))
            ORDER BY s.{natural}""")

    # Dimensions ------------------------------------------------------------------------------------------------------

    def note_types(self) -> None:
        columns = ["anki_note_type_label", "anki_note_type_description", "anki_note_type_sort", "is_cloze",
                   "sort_field", "field_names", "template_names"]
        self.stage("stage_anki_note_type", f"""
            WITH delta AS ({_DELTA.format(entity="note_type")}),
            seen AS (
                SELECT natural_key::bigint AS note_type_id, payload->>'name' AS name,
                       (payload->'decoded'->>'kind')::integer = 1 AS is_cloze,
                       (payload->'decoded'->>'sort_field')::integer AS sort_field,
                       ARRAY(SELECT f->>'name' FROM jsonb_array_elements(payload->'fields') f
                             ORDER BY (f->>'ord')::integer) AS field_names,
                       ARRAY(SELECT t->>'name' FROM jsonb_array_elements(payload->'templates') t
                             ORDER BY (t->>'ord')::integer) AS template_names
                FROM delta WHERE NOT is_deleted
            )
            SELECT note_type_id, name AS anki_note_type_label,
                   format('Anki note type with the fields %s and the card templates %s.',
                          COALESCE(NULLIF(array_to_string(field_names, ', '), ''), '(unknown)'),
                          COALESCE(NULLIF(array_to_string(template_names, ', '), ''), '(unknown)'))
                       AS anki_note_type_description,
                   lower(name) AS anki_note_type_sort, is_cloze, sort_field,
                   COALESCE(field_names, '{{}}') AS field_names, COALESCE(template_names, '{{}}') AS template_names,
                   false AS is_deleted
            FROM seen
            UNION ALL
            SELECT c.note_type_id, {", ".join("c." + column for column in columns)}, true
            FROM delta d JOIN silver.dim_anki_note_type c ON c.note_type_id = d.natural_key::bigint AND c.is_current
            WHERE d.is_deleted""")
        self.version("anki_note_type", "note_type_id", columns)

    def decks(self) -> None:
        columns = ["deck_label", "deck_description", "deck_sort", "deck_name", "root_deck_label", "parent_deck_key",
                   "depth", "is_filtered", "preset_id", "preset_name", "new_per_day", "reviews_per_day",
                   "desired_retention"]
        # Decks and presets are few, and a deck's version depends on both: take their state as of this ingestion.
        self.stage("anki_decks", """
            SELECT * FROM (
                SELECT DISTINCT ON (r.entity, r.natural_key) r.entity, r.natural_key, r.is_deleted, r.payload
                FROM bronze.record r JOIN bronze.ingestion i USING (ingestion_id, source_system)
                WHERE r.source_system = 'anki' AND r.entity IN ('deck', 'deck_options') AND i.status = 'accepted'
                  AND r.ingestion_id <= $ingestion
                ORDER BY r.entity, r.natural_key, r.ingestion_id DESC
            ) latest WHERE NOT is_deleted""")
        # Keys of new decks first, so that a child can name its parent's.
        self.stage("deck_keys_now", """
            SELECT d.natural_key::bigint AS deck_id, replace(d.payload->>'name', chr(31), '::') AS path,
                   COALESCE(c.deck_key, nextval('silver.deck_keys')) AS deck_key
            FROM anki_decks d
            LEFT JOIN silver.dim_deck c ON c.deck_id = d.natural_key::bigint AND c.is_current
            WHERE d.entity = 'deck'""")
        self.stage("stage_deck", f"""
            WITH seen AS (
                SELECT k.deck_id, k.deck_key, string_to_array(k.path, '::') AS parts,
                       (d.payload->'decoded'->>'is_filtered')::boolean AS is_filtered,
                       (d.payload->'decoded'->>'options_id')::bigint AS preset_id,
                       p.payload->'decoded'->>'name' AS preset_name,
                       COALESCE((d.payload->'decoded'->>'new_limit')::integer,
                                (p.payload->'decoded'->>'new_per_day')::integer) AS new_per_day,
                       COALESCE((d.payload->'decoded'->>'review_limit')::integer,
                                (p.payload->'decoded'->>'reviews_per_day')::integer) AS reviews_per_day,
                       COALESCE((d.payload->'decoded'->>'desired_retention')::real,
                                (p.payload->'decoded'->>'desired_retention')::real) AS desired_retention,
                       up.deck_key AS parent_deck_key
                FROM deck_keys_now k
                JOIN anki_decks d ON d.entity = 'deck' AND d.natural_key::bigint = k.deck_id
                LEFT JOIN anki_decks p ON p.entity = 'deck_options'
                     AND p.natural_key = d.payload->'decoded'->>'options_id'
                LEFT JOIN deck_keys_now up ON up.path = regexp_replace(k.path, '::(?:(?!::).)*$', '') AND up.path <> k.path
            )
            SELECT deck_id, deck_key, array_to_string(parts, ' :: ') AS deck_label,
                   format('%s deck%s.', CASE WHEN is_filtered THEN 'Filtered' ELSE 'Anki' END,
                          COALESCE(' with the options preset ' || preset_name, '')) AS deck_description,
                   lower(array_to_string(parts, ' :: ')) AS deck_sort, parts[cardinality(parts)] AS deck_name,
                   parts[1] AS root_deck_label, COALESCE(parent_deck_key, -1) AS parent_deck_key,
                   cardinality(parts) AS depth, is_filtered, preset_id, preset_name, new_per_day, reviews_per_day,
                   desired_retention, false AS is_deleted
            FROM seen
            UNION ALL
            SELECT c.deck_id, c.deck_key, {", ".join("c." + column for column in columns)}, true
            FROM silver.dim_deck c
            WHERE c.is_current AND c.deck_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM deck_keys_now k WHERE k.deck_id = c.deck_id)""")
        names = ", ".join(columns)
        staged = ", ".join(f"s.{column}" for column in columns)
        current = ", ".join(f"c.{column}" for column in columns)
        self.execute(f"""
            INSERT INTO silver.dim_deck (deck_key, deck_id, {names}, is_deleted, valid_from, ingestion_id)
            SELECT s.deck_key, s.deck_id, {staged}, s.is_deleted, $at, $ingestion
            FROM stage_deck s
            LEFT JOIN silver.dim_deck c ON c.deck_id = s.deck_id AND c.is_current
            WHERE c.deck_id IS NULL OR ROW({staged}, s.is_deleted) IS DISTINCT FROM ROW({current}, c.is_deleted)
            ORDER BY s.deck_id""")

    def notes(self) -> None:
        """Read and clean the text of the notes this ingestion changed, then version every note that differs."""
        self.empty("note_input", """note_id bigint PRIMARY KEY, note_type_id bigint, tags text[], flags integer,
            title text, fields jsonb, is_deleted boolean""")
        # Changed notes, and the notes of changed note types: their field names or sort field may differ.
        self.stage("note_ids", f"""
            SELECT natural_key FROM ({_DELTA.format(entity="note")}) d
            UNION
            SELECT c.note_id::text FROM silver.dim_anki_note c
            JOIN silver.dim_anki_note_type t ON t.anki_note_type_key = c.anki_note_type_key AND t.is_current
            WHERE c.is_current AND NOT c.is_deleted AND t.ingestion_id = $ingestion""")
        types = {row["note_type_id"]: row for row in self.engine.fetch_all(
            "SELECT note_type_id, sort_field, field_names FROM silver.dim_anki_note_type WHERE is_current")}
        after = ""
        while True:
            rows = self.engine.fetch_all(f"""
                SELECT n.natural_key, r.is_deleted, r.payload->>'mid' AS mid, r.payload->>'tags' AS tags,
                       r.payload->>'flags' AS flags, b.body
                FROM (SELECT natural_key FROM note_ids WHERE natural_key > $after
                      ORDER BY natural_key LIMIT {NOTE_BATCH}) n
                CROSS JOIN LATERAL (
                    SELECT r.is_deleted, r.payload FROM bronze.record r
                    JOIN bronze.ingestion i USING (ingestion_id, source_system)
                    WHERE r.source_system = 'anki' AND r.entity = 'note' AND r.natural_key = n.natural_key
                      AND i.status = 'accepted' AND r.ingestion_id <= $ingestion
                    ORDER BY r.ingestion_id DESC LIMIT 1
                ) r
                LEFT JOIN bronze.content b ON b.content_hash = r.payload->>'body_hash'
                ORDER BY n.natural_key""", {"after": after, "ingestion": self.values["ingestion"]})
            if not rows:
                break
            after = rows[-1]["natural_key"]
            with self.engine.connection.cursor() as cursor, cursor.copy(
                "COPY note_input (note_id, note_type_id, tags, flags, title, fields, is_deleted) FROM STDIN"
            ) as copy:
                for row in rows:
                    copy.write_row(_note_row(row, types))
        columns = ["anki_note_label", "anki_note_description", "anki_note_sort", "title", "anki_note_type_key", "tags",
                   "flags", "fields", "created_at"]
        self.stage("stage_anki_note", """
            WITH proposed AS (
                SELECT note_id, title, COALESCE(t.anki_note_type_key, -1) AS anki_note_type_key, i.tags, i.flags,
                       i.fields, to_timestamp(note_id / 1000.0) AS created_at, false AS is_deleted
                FROM note_input i
                LEFT JOIN silver.dim_anki_note_type t ON t.note_type_id = i.note_type_id AND t.is_current
                WHERE NOT i.is_deleted
                UNION ALL
                SELECT c.note_id, c.title, c.anki_note_type_key, c.tags, c.flags, c.fields, c.created_at,
                       c.is_deleted OR COALESCE(i.is_deleted, false)
                FROM silver.dim_anki_note c LEFT JOIN note_input i ON i.note_id = c.note_id
                WHERE c.is_current AND c.note_id IS NOT NULL AND (i.note_id IS NULL OR i.is_deleted)
            ), named AS (
                SELECT p.*, COALESCE(p.title, 'Note without text') AS base,
                       to_char(p.created_at AT TIME ZONE 'Europe/Warsaw', 'FMDD Mon YYYY HH24:MI:SS') AS added,
                       to_char(p.created_at AT TIME ZONE 'Europe/Warsaw', 'MS') AS millis
                FROM proposed p
            ), counted AS (
                SELECT n.*, count(*) OVER (PARTITION BY lower(base), is_deleted) AS same_base,
                       count(*) OVER (PARTITION BY lower(base), added, is_deleted) AS same_second
                FROM named n
            )
            SELECT c.note_id,
                   CASE WHEN c.is_deleted THEN old.anki_note_label
                        WHEN same_base = 1 AND c.title IS NOT NULL THEN base
                        WHEN same_second = 1 THEN format('%s (added %s)', base, added)
                        ELSE format('%s (added %s.%s)', base, added, millis) END AS anki_note_label,
                   CASE WHEN c.is_deleted THEN old.anki_note_description
                        ELSE format('Anki note of type %s, added %s.', COALESCE(t.anki_note_type_label, 'Unknown'), added)
                   END AS anki_note_description,
                   lower(CASE WHEN c.is_deleted THEN old.anki_note_sort ELSE base END) AS anki_note_sort,
                   c.title, c.anki_note_type_key, c.tags, c.flags, c.fields, c.created_at, c.is_deleted
            FROM counted c
            LEFT JOIN silver.dim_anki_note old ON old.note_id = c.note_id AND old.is_current
            LEFT JOIN silver.dim_anki_note_type t ON t.anki_note_type_key = c.anki_note_type_key AND t.is_current""")
        self.version("anki_note", "note_id", columns)

    def findings(self) -> None:
        """Bring the live findings about notes in line with the notes as they are now: without a subject, with an
        empty field, or with the same first field as another note of their type."""
        reasons = ", ".join(f"('{code}', '{text}')" for code, text in _NOTE_REASONS.items())
        self.stage("wanted_finding", """
            WITH note AS (
                SELECT n.note_id::text AS natural_key, n.anki_note_type_key, n.tags, n.fields, t.field_names
                FROM silver.dim_anki_note n
                LEFT JOIN silver.dim_anki_note_type t
                     ON t.anki_note_type_key = n.anki_note_type_key AND t.is_current
                WHERE n.is_current AND NOT n.is_deleted AND n.note_id IS NOT NULL
            ), field AS (
                SELECT n.natural_key, n.anki_note_type_key, f.name, f.position,
                       silver.field_text(n.fields ->> f.name) AS shown
                FROM note n CROSS JOIN LATERAL unnest(n.field_names) WITH ORDINALITY AS f (name, position)
                WHERE n.fields ? f.name
            ), front AS (
                SELECT natural_key, anki_note_type_key, md5(lower(shown)) AS mark,
                       count(*) OVER (PARTITION BY anki_note_type_key, md5(lower(shown))) AS same
                FROM field WHERE position = 1 AND shown <> ''
            )
            SELECT natural_key, 'tags' AS field, 'no_subject' AS reason_code, '' AS rejected_value
            FROM note n
            WHERE NOT EXISTS (SELECT 1 FROM unnest(n.tags) AS tag WHERE lower(tag) LIKE 'domain::_%')
            UNION ALL
            SELECT natural_key, '', 'empty_first_field', left(name, 200) FROM field WHERE position = 1 AND shown = ''
            UNION ALL
            SELECT natural_key, '', 'empty_field', left(string_agg(name, ', ' ORDER BY position), 200)
            FROM field WHERE position > 1 AND shown = '' GROUP BY natural_key
            UNION ALL
            SELECT natural_key, '', 'duplicate_front', left(mark, 12) FROM front WHERE same > 1""")
        same = """r.natural_key = w.natural_key AND r.field = w.field AND r.reason_code = w.reason_code
                  AND r.rejected_value = w.rejected_value"""
        mine = "r.source_system_sk = 2 AND r.entity = 'anki_note' AND NOT r.is_deleted"
        self.execute(f"""
            UPDATE silver.reject r SET is_deleted = true, resolved_ingestion_id = $ingestion
            WHERE {mine} AND NOT EXISTS (SELECT 1 FROM wanted_finding w WHERE {same})""")
        self.execute(f"""
            INSERT INTO silver.reject
                (source_system_sk, entity, natural_key, field, rejected_value, reason_code, reason, ingestion_id)
            SELECT 2, 'anki_note', w.natural_key, w.field, w.rejected_value, w.reason_code, k.reason, $ingestion
            FROM wanted_finding w JOIN (VALUES {reasons}) AS k (reason_code, reason) USING (reason_code)
            WHERE NOT EXISTS (SELECT 1 FROM silver.reject r WHERE {mine} AND {same})
            ORDER BY w.natural_key, w.reason_code""")

    def tags(self) -> None:
        columns = ["anki_tag_label", "anki_tag_description", "anki_tag_sort", "root_tag_label", "depth"]
        self.stage("stage_anki_tag", f"""
            WITH used AS (
                SELECT lower(tag) AS anki_tag, min(tag COLLATE "C") AS spelled
                FROM silver.dim_anki_note n CROSS JOIN LATERAL unnest(n.tags) tag
                WHERE n.is_current AND NOT n.is_deleted GROUP BY lower(tag)
            ), kept AS (
                SELECT u.anki_tag, COALESCE(c.anki_tag_label, replace(u.spelled, '::', ' :: ')) AS label
                FROM used u LEFT JOIN silver.dim_anki_tag c
                     ON c.anki_tag = u.anki_tag AND c.is_current AND NOT c.is_deleted
            )
            SELECT anki_tag, label AS anki_tag_label, format('Anki tag %s.', label) AS anki_tag_description,
                   anki_tag AS anki_tag_sort, split_part(label, ' :: ', 1) AS root_tag_label,
                   cardinality(string_to_array(label, ' :: ')) AS depth, false AS is_deleted
            FROM kept
            UNION ALL
            SELECT c.anki_tag, {", ".join("c." + column for column in columns)}, true
            FROM silver.dim_anki_tag c
            WHERE c.is_current AND c.anki_tag IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM used u WHERE u.anki_tag = c.anki_tag)""")
        self.version("anki_tag", "anki_tag", columns)
        self.execute("""
            INSERT INTO silver.bridge_anki_note_tag (anki_note_sk, anki_tag_key, ingestion_id)
            SELECT DISTINCT n.anki_note_sk, t.anki_tag_key, $ingestion
            FROM silver.dim_anki_note n
            CROSS JOIN LATERAL unnest(n.tags) tag
            JOIN silver.dim_anki_tag t ON t.anki_tag = lower(tag) AND t.is_current
            WHERE n.ingestion_id = $ingestion AND NOT n.is_deleted""")

    def cards(self) -> None:
        columns = ["card_label", "card_description", "card_sort", "anki_note_id", "anki_note_key", "anki_note_type_key",
                   "deck_id", "deck_key", "template_index", "template_name", "created_at", "is_inferred"]
        self.stage("stage_card", f"""
            WITH delta AS (
                SELECT natural_key::bigint AS card_id, is_deleted, (payload->>'nid')::bigint AS anki_note_id,
                       COALESCE(NULLIF((payload->>'odid')::bigint, 0), (payload->>'did')::bigint) AS deck_id,
                       (payload->>'ord')::integer AS template_index
                FROM ({_DELTA.format(entity="card")}) d
            ), proposed AS (
                SELECT card_id, anki_note_id, deck_id, template_index, false AS is_deleted FROM delta WHERE NOT is_deleted
                UNION ALL
                SELECT c.card_id, c.anki_note_id, c.deck_id, c.template_index, c.is_deleted OR d.card_id IS NOT NULL
                FROM silver.dim_card c LEFT JOIN delta d ON d.card_id = c.card_id
                WHERE c.is_current AND c.card_id IS NOT NULL AND NOT c.is_inferred AND (d.card_id IS NULL OR d.is_deleted)
            ), described AS (
                SELECT p.*, COALESCE(n.anki_note_key, -1) AS anki_note_key,
                       COALESCE(t.anki_note_type_key, -1) AS anki_note_type_key, COALESCE(k.deck_key, -1) AS deck_key,
                       k.deck_label, t.anki_note_type_label,
                       CASE WHEN t.is_cloze THEN 'cloze ' || (p.template_index + 1)
                            ELSE t.template_names[p.template_index + 1] END AS template_name,
                       t.is_cloze OR cardinality(t.template_names) > 1 AS needs_template,
                       n.title, to_timestamp(p.card_id / 1000.0) AS created_at,
                       to_char(to_timestamp(p.card_id / 1000.0) AT TIME ZONE 'Europe/Warsaw', 'FMDD Mon YYYY HH24:MI:SS')
                           AS added,
                       to_char(to_timestamp(p.card_id / 1000.0), 'MS') AS millis
                FROM proposed p
                LEFT JOIN silver.dim_anki_note n ON n.note_id = p.anki_note_id AND n.is_current
                LEFT JOIN silver.dim_anki_note_type t ON t.anki_note_type_key = n.anki_note_type_key AND t.is_current
                LEFT JOIN silver.dim_deck k ON k.deck_id = p.deck_id AND k.is_current
            ), named AS (
                SELECT d.*, COALESCE(title, 'Card without text')
                       || COALESCE(' · ' || CASE WHEN needs_template THEN template_name END, '') AS base
                FROM described d
            ), counted AS (
                SELECT n.*, count(*) OVER (PARTITION BY lower(base), is_deleted) AS same_base,
                       count(*) OVER (PARTITION BY lower(base), added, is_deleted) AS same_second
                FROM named n
            )
            SELECT c.card_id,
                   CASE WHEN c.is_deleted THEN old.card_label
                        WHEN same_base = 1 AND c.title IS NOT NULL THEN base
                        WHEN same_second = 1 THEN format('%s (added %s)', base, added)
                        ELSE format('%s (added %s.%s)', base, added, millis) END AS card_label,
                   CASE WHEN c.is_deleted THEN old.card_description
                        ELSE format('Card of an Anki note of type %s in the deck %s, added %s.',
                                    COALESCE(anki_note_type_label, 'Unknown'), COALESCE(deck_label, 'Unknown'), added)
                   END AS card_description,
                   CASE WHEN c.is_deleted THEN old.card_sort ELSE lower(base) END AS card_sort,
                   c.anki_note_id,
                   CASE WHEN c.is_deleted THEN old.anki_note_key ELSE c.anki_note_key END AS anki_note_key,
                   CASE WHEN c.is_deleted THEN old.anki_note_type_key ELSE c.anki_note_type_key END AS anki_note_type_key,
                   c.deck_id, CASE WHEN c.is_deleted THEN old.deck_key ELSE c.deck_key END AS deck_key,
                   c.template_index,
                   CASE WHEN c.is_deleted THEN old.template_name ELSE c.template_name END AS template_name,
                   c.created_at, false AS is_inferred, c.is_deleted
            FROM counted c LEFT JOIN silver.dim_card old ON old.card_id = c.card_id AND old.is_current""")
        self.version("card", "card_id", columns)

    # Facts -----------------------------------------------------------------------------------------------------------

    def card_changes(self, baseline: bool) -> None:
        self.execute(f"""
            WITH collection AS (
                SELECT COALESCE((r.payload->'config'->>'rollover')::integer, 4) AS rollover,
                       ((to_timestamp((r.payload->>'crt')::bigint) AT TIME ZONE 'UTC') - make_interval(
                           mins => COALESCE((r.payload->'config'->>'creationOffset')::integer, 0)))::date AS created
                FROM bronze.record r JOIN bronze.ingestion i USING (ingestion_id, source_system)
                WHERE r.source_system = 'anki' AND r.entity = 'collection' AND r.natural_key = 'collection'
                  AND i.status = 'accepted' AND r.ingestion_id <= $ingestion
                ORDER BY r.ingestion_id DESC LIMIT 1
            ), delta AS (
                SELECT natural_key::bigint AS card_id, is_deleted, (payload->>'type')::integer AS type,
                       (payload->>'queue')::integer AS queue,
                       CASE WHEN (payload->>'odid')::bigint <> 0 AND (payload->>'type')::integer IN (0, 2)
                            THEN (payload->>'odue')::bigint ELSE (payload->>'due')::bigint END AS due,
                       (payload->>'ivl')::bigint AS ivl, (payload->>'factor')::integer AS factor,
                       (payload->>'reps')::integer AS reps, (payload->>'lapses')::integer AS lapses,
                       (payload->>'flags')::integer & 7 AS flag, (payload->>'odid')::bigint <> 0 AS filtered,
                       silver.try_jsonb(payload->>'data') AS memory
                FROM ({_DELTA.format(entity="card")}) d
            )
            INSERT INTO silver.fact_card_change (card_sk, card_key, deck_sk, deck_key, change_kind_sk, card_state_sk,
                card_availability_sk, observed_at, date_sk, hour_sk, interval_days, ease_permille, repetitions, lapses,
                due_date, due_at, new_position, stability_days, difficulty, desired_retention, last_review_at, flag,
                in_filtered_deck, ingestion_id)
            SELECT c.card_sk, c.card_key, COALESCE(k.deck_sk, -1), c.deck_key, kind.change_kind_sk,
                   COALESCE(state.card_state_sk, -1), COALESCE(availability.card_availability_sk, -1), $at,
                   COALESCE(day.date_sk, -1), hour.hour_sk,
                   CASE WHEN d.ivl >= 0 THEN d.ivl ELSE -d.ivl / 86400.0 END, NULLIF(d.factor, 0), d.reps, d.lapses,
                   CASE WHEN d.type <> 0 AND NOT (d.type <> 2 AND d.due >= 100000000) AND d.due BETWEEN 0 AND 1000000
                        THEN col.created + d.due::integer END,
                   CASE WHEN d.type IN (1, 3) AND d.due >= 100000000 THEN to_timestamp(d.due) END,
                   CASE WHEN d.type = 0 THEN d.due END,
                   (d.memory->>'s')::double precision, (d.memory->>'d')::double precision,
                   (d.memory->>'dr')::double precision, to_timestamp((d.memory->>'lrt')::double precision),
                   d.flag, d.filtered, $ingestion
            FROM delta d
            CROSS JOIN (SELECT COALESCE((SELECT rollover FROM collection), 4) AS rollover,
                               (SELECT created FROM collection) AS created) col
            JOIN silver.dim_card c ON c.card_id = d.card_id AND c.is_current
            LEFT JOIN silver.dim_deck k ON k.deck_key = c.deck_key AND k.is_current
            JOIN silver.dim_change_kind kind ON kind.change_kind_code = CASE
                WHEN d.is_deleted THEN 'removed'
                WHEN $baseline THEN 'baseline'
                WHEN EXISTS (SELECT 1 FROM silver.fact_card_change f WHERE f.card_key = c.card_key AND NOT f.is_deleted)
                     THEN 'changed'
                ELSE 'added' END
            LEFT JOIN silver.dim_card_state state ON state.card_state_code = d.type
            LEFT JOIN silver.dim_card_availability availability ON availability.card_availability_code =
                CASE WHEN d.queue = -1 THEN 'suspended' WHEN d.queue IN (-2, -3) THEN 'buried'
                     WHEN d.queue IS NOT NULL THEN 'active' END
            LEFT JOIN silver.dim_date day ON day.date_day = silver.anki_day($at, col.rollover)
            JOIN silver.dim_hour hour ON hour.hour_of_day = extract(hour FROM $at::timestamptz AT TIME ZONE 'Europe/Warsaw')
            ORDER BY d.card_id""", baseline=baseline)

    def reviews(self) -> None:
        # When each accepted input was observed, and the one before it: see _version_at.
        self.stage("anki_inputs", """
            SELECT ingestion_id, observed_at, lag(observed_at) OVER (ORDER BY ingestion_id) AS previous_at
            FROM bronze.ingestion WHERE source_system = 'anki' AND status = 'accepted'""")
        self.empty("review_batch", """natural_key text, review_id bigint, is_deleted boolean, card_id bigint,
            reviewed_at timestamptz, payload jsonb""")
        after = ""
        while True:
            self.execute("TRUNCATE review_batch")
            self.execute(f"""
                INSERT INTO review_batch
                SELECT natural_key, natural_key::bigint, is_deleted, (payload->>'cid')::bigint,
                       to_timestamp(natural_key::bigint / 1000.0), payload
                FROM ({_DELTA.format(entity="review")} AND natural_key > $after
                      ORDER BY natural_key LIMIT {REVIEW_BATCH}) d""", after=after)
            last = self.engine.fetch_one("SELECT max(natural_key) AS key FROM review_batch")["key"]
            if last is None:
                return
            after = last
            self.execute("ANALYZE review_batch")
            self._inferred_cards()
            self._review_facts()

    def _inferred_cards(self) -> None:
        """A card that is gone but was reviewed gets a deleted member of its own."""
        self.execute("""
            INSERT INTO silver.dim_card (card_key, card_id, card_label, card_description, card_sort, created_at,
                is_inferred, is_deleted, valid_from, ingestion_id)
            SELECT nextval('silver.card_keys'), card_id, label,
                   'A card that no longer exists, known only from its reviews.', lower(label), created_at, true, true,
                   $at, $ingestion
            FROM (
                SELECT card_id, to_timestamp(card_id / 1000.0) AS created_at,
                       'Deleted card (added ' || to_char(to_timestamp(card_id / 1000.0) AT TIME ZONE 'Europe/Warsaw',
                                                        'FMDD Mon YYYY HH24:MI:SS.MS') || ')' AS label
                FROM (SELECT DISTINCT card_id FROM review_batch WHERE NOT is_deleted) seen
                WHERE NOT EXISTS (SELECT 1 FROM silver.dim_card c WHERE c.card_id = seen.card_id)
            ) missing
            ORDER BY card_id""")

    def _review_facts(self) -> None:
        self.execute("""
            UPDATE silver.fact_review f SET is_deleted = true FROM review_batch b
            WHERE f.review_id = b.review_id AND NOT f.is_deleted""")
        self.execute(f"""
            WITH rollover AS (
                SELECT COALESCE((
                    SELECT (r.payload->'config'->>'rollover')::integer
                    FROM bronze.record r JOIN bronze.ingestion i USING (ingestion_id, source_system)
                    WHERE r.source_system = 'anki' AND r.entity = 'collection' AND r.natural_key = 'collection'
                      AND i.status = 'accepted' AND r.ingestion_id <= $ingestion
                    ORDER BY r.ingestion_id DESC LIMIT 1), 4) AS hour
            )
            INSERT INTO silver.fact_review (review_id, reviewed_at, date_sk, hour_sk, card_sk, card_key, anki_note_sk,
                anki_note_key, deck_sk, deck_key, anki_note_type_sk, anki_note_type_key, rating_sk, review_kind_sk,
                duration_ms, interval_days, previous_interval_days, ease_permille, ingestion_id)
            SELECT b.review_id, b.reviewed_at, COALESCE(day.date_sk, -1), hour.hour_sk,
                   COALESCE(card.card_sk, -1), current.card_key,
                   COALESCE(note.anki_note_sk, -1), current.anki_note_key,
                   COALESCE(deck.deck_sk, -1), COALESCE(card.deck_key, -1),
                   COALESCE(type.anki_note_type_sk, -1), current.anki_note_type_key,
                   COALESCE(rating.rating_sk, -1), COALESCE(kind.review_kind_sk, -1),
                   (b.payload->>'time')::integer,
                   CASE WHEN (b.payload->>'ivl')::bigint >= 0 THEN (b.payload->>'ivl')::bigint
                        ELSE -(b.payload->>'ivl')::bigint / 86400.0 END,
                   CASE WHEN (b.payload->>'lastIvl')::bigint >= 0 THEN (b.payload->>'lastIvl')::bigint
                        ELSE -(b.payload->>'lastIvl')::bigint / 86400.0 END,
                   NULLIF((b.payload->>'factor')::integer, 0), $ingestion
            FROM review_batch b
            CROSS JOIN rollover
            JOIN silver.dim_card current ON current.card_id = b.card_id AND current.is_current
            {_version_at("card", "card", "current.card_key", extra="AND NOT v.is_inferred")}
            {_version_at("note", "anki_note", "current.anki_note_key")}
            {_version_at("deck", "deck", "card.deck_key")}
            {_version_at("type", "anki_note_type", "current.anki_note_type_key")}
            LEFT JOIN silver.dim_rating rating ON rating.rating_code = (b.payload->>'ease')::integer
            LEFT JOIN silver.dim_review_kind kind ON kind.review_kind_code = (b.payload->>'type')::integer
            LEFT JOIN silver.dim_date day ON day.date_day = silver.anki_day(b.reviewed_at, rollover.hour)
            JOIN silver.dim_hour hour ON hour.hour_of_day = extract(hour FROM b.reviewed_at AT TIME ZONE 'Europe/Warsaw')
            WHERE NOT b.is_deleted
            ORDER BY b.review_id""")


def _version_at(alias: str, dimension: str, key: str, extra: str = "") -> str:
    """Join the version of an entity "as it was" when the review of ``review_batch b`` happened.

    That is the version valid then. A moment before the entity's first version gets that version only if it came
    after the input accepted before the one that brought it: earlier than that, nobody saw the entity.
    """
    return f"""LEFT JOIN LATERAL (
        SELECT v.* FROM silver.dim_{dimension} v LEFT JOIN anki_inputs a ON a.ingestion_id = v.ingestion_id
        WHERE v.{dimension}_key = {key} AND v.{dimension}_key <> -1 {extra} AND b.reviewed_at < v.valid_to
          AND (b.reviewed_at >= v.valid_from OR (b.reviewed_at > a.previous_at AND NOT EXISTS (
              SELECT 1 FROM silver.dim_{dimension} o
              WHERE o.{dimension}_key = v.{dimension}_key AND o.valid_from < v.valid_from)))
        ORDER BY v.valid_from LIMIT 1
    ) {alias} ON true"""


def _note_row(row: dict, types: dict) -> tuple:
    note_id = int(row["natural_key"])
    if row["is_deleted"]:
        return note_id, None, None, None, None, None, True
    note_type = types.get(int(row["mid"]))
    fields = named = None
    if row["body"] is not None:  # the first ingestions of bronze kept no text
        values = row["body"].split("\x1f")
        names = list(note_type["field_names"]) if note_type else []
        names += [f"Field {n}" for n in range(len(names) + 1, len(values) + 1)]
        named = json.dumps(dict(zip(names, values)), ensure_ascii=False)
        index = (note_type["sort_field"] or 0) if note_type else 0
        fields = title(values[index] if 0 <= index < len(values) else values[0])
    return note_id, int(row["mid"]), (row["tags"] or "").split(), int(row["flags"] or 0), fields, named, False
