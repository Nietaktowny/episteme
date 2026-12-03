# Bronze layer

The first layer of the [data architecture](data-architecture.md), in PostgreSQL (migration V20, schema `bronze`).
The hourly Atlas `sync` loads it before everything else. The older tables work as before.

The schema name is fixed: one database holds one Episteme warehouse.

## Tables

| Table | One row per |
|---|---|
| `bronze.ingestion` | fetched input: source system, digest, publication and observation time, status, counts per entity |
| `bronze.record` | new, changed or deleted source record: system, entity, natural key, ingestion, payload (JSON) |
| `bronze.content` | distinct text of a vault note body or of an Anki note's fields, by its SHA-256 |

All three are append-only; triggers refuse updates, deletes and truncation. The one allowed change is releasing a
quarantined ingestion.

## What is kept

| Source system | Entity | Natural key | Payload |
|---|---|---|---|
| `obsidian` | `note` (templates included) | path | `path`, `size`, `mtime`, `sha256`, `body_hash`, `head`, `frontmatter`, `frontmatter_error`, `lossy` |
| `obsidian` | `task` (with an id) | task id; `#2` and so on for repeats | `note_path`, `raw` line and the parsed fields |
| `anki` | `review` | review id | `id, cid, ease, ivl, lastIvl, factor, time, type` |
| `anki` | `card` | card id | `id, nid, did, odid, ord, mod, type, queue, due, odue, ivl, factor, reps, lapses, left, flags, data` |
| `anki` | `note` | note id | `id, guid, mid, mod, tags, flags, body_hash, lossy` |
| `anki` | `deck` | deck id | `id, name, mtime_secs, kind_b64, decoded` |
| `anki` | `deck_options` | preset id | `id, name, mtime_secs, config_b64, decoded` |
| `anki` | `note_type` | note type id | `id, name, mtime_secs, config_b64, decoded` (kind, sort field, styling), `fields`, `templates` |
| `anki` | `collection` | `collection` | `crt`, `mod`, `ver`, `config` (rollover, creationOffset, fsrs, schedVer) |

- A note file is `head` (everything up to the body, frontmatter fences included) followed by the body in
  `bronze.content`. A file that is not UTF-8, or holds NUL, is marked `lossy`.
- The fields of an Anki note are one text in `bronze.content`, separated by U+001F, in the order of its note type's
  `fields`. Review and card records hold no text, so queries over them do not read it. Media files are not kept,
  only the references in the text. NUL is replaced and the note marked `lossy`.
- No `usn`, no `sfld` or checksum (both derived), no deck study counts. A deck's raw `kind` setting includes the
  deck description.
- A renamed note is a deletion and a new path with the same `body_hash`.
- Note and card text is private data. Anyone with a read user of the database can read it, and it is in the backups.
  Text deleted in the vault or in Anki stays in bronze; there is no purge procedure yet. History of a text begins
  when bronze first captured it.

## Loading

Each source loads on its own. An unchanged input adds an ingestion without records. An input older than the last
accepted one, or with the same publication time and other content, is recorded as `failed`. A failure of either
source fails the job.

An input that would delete at least 25 records of an entity **and** more than 20% of them is **quarantined**:
stored, ignored, and the job fails. The same input is not stored again. If the deletions were real:

```console
$ episteme bronze ingestions
$ episteme bronze release 42
```

Release works until a later input of that source is accepted.

## Reading the past

```sql
-- The source as it was after the last input observed by a moment
SELECT * FROM bronze.state_at('obsidian', (
    SELECT max(ingestion_id) FROM bronze.ingestion
    WHERE source_system = 'obsidian' AND status = 'accepted' AND observed_at <= '2026-12-10 00:00+01'
));

-- One note's file as it is in a record
SELECT (r.payload->>'head') || c.body
FROM bronze.record r JOIN bronze.content c ON c.content_hash = r.payload->>'body_hash'
WHERE r.entity = 'note' AND r.natural_key = '10_Projects/TODOs.md';
```

When the shape of a payload changes, raise its source's number in `episteme.bronze.PAYLOAD_VERSIONS`: the next
input is then compared record by record even if it did not change.

An Anki note's text as it is in a record:

```sql
SELECT c.body FROM bronze.record r JOIN bronze.content c ON c.content_hash = r.payload->>'body_hash'
WHERE r.source_system = 'anki' AND r.entity = 'note' AND r.natural_key = '1650000000000';
```
