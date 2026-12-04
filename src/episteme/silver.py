"""The silver layer: validated data modelled for analysis, built from bronze only.

PostgreSQL only. See ``docs/silver.md``. The migrations fill the static dimensions; loading adds the fact of the
bronze ingestions and applies the Anki ingestions (:mod:`episteme.silver_anki`) and those of the vault
(:mod:`episteme.silver_vault`).
"""

from collections.abc import Callable
from dataclasses import dataclass

from episteme.database._postgres import PostgresEngine
from episteme.silver_anki import load_ingestion as load_anki, pending as pending_anki
from episteme.silver_vault import load_ingestion as load_vault, pending as pending_vault


@dataclass(frozen=True)
class Loaded:
    added: int
    replaced: int
    anki: int = 0
    vault: int = 0


# Every bronze ingestion as the fact states it.
_INGESTIONS = """
    SELECT s.source_system_sk, t.ingestion_status_sk, COALESCE(d.date_sk, -1) AS observed_date_sk,
           h.hour_sk AS observed_hour_sk, i.observed_at, i.published_at, i.payload_version, i.producer,
           i.status_reason, c.seen AS records_seen, c.added AS records_added, c.changed AS records_changed,
           c.deleted AS records_deleted, i.ingestion_id
    FROM bronze.ingestion i
    JOIN silver.dim_source_system s ON s.source_system_code = i.source_system
    JOIN silver.dim_ingestion_status t ON t.ingestion_status_code = i.status
    LEFT JOIN silver.dim_date d ON d.date_day = (i.observed_at AT TIME ZONE 'Europe/Warsaw')::date
    JOIN silver.dim_hour h ON h.hour_of_day = extract(hour FROM i.observed_at AT TIME ZONE 'Europe/Warsaw')
    CROSS JOIN LATERAL (
        SELECT sum((e.value->>'seen')::bigint) AS seen,
               COALESCE(sum((e.value->>'added')::bigint), 0) AS added,
               COALESCE(sum((e.value->>'changed')::bigint), 0) AS changed,
               COALESCE(sum((e.value->>'deleted')::bigint), 0) AS deleted
        FROM jsonb_each(i.entity_counts) e
    ) c
"""

# A row whose ingestion has changed since, which happens when a quarantined one is released, is soft-deleted.
_RETIRE = f"""WITH retired AS (
    UPDATE silver.fact_ingestion f SET is_deleted = true
    FROM ({_INGESTIONS}) source
    WHERE f.ingestion_id = source.ingestion_id AND NOT f.is_deleted
      AND f.ingestion_status_sk <> source.ingestion_status_sk
    RETURNING 1
) SELECT count(*) AS n FROM retired"""

_ADD = f"""WITH added AS (
    INSERT INTO silver.fact_ingestion (source_system_sk, ingestion_status_sk, observed_date_sk, observed_hour_sk,
        observed_at, published_at, payload_version, producer, status_reason, records_seen, records_added,
        records_changed, records_deleted, ingestion_id)
    SELECT * FROM ({_INGESTIONS}) source
    WHERE NOT EXISTS (SELECT 1 FROM silver.fact_ingestion f
                      WHERE f.ingestion_id = source.ingestion_id AND NOT f.is_deleted)
    ORDER BY source.ingestion_id
    RETURNING 1
) SELECT count(*) AS n FROM added"""


_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('silver', 0))"


def load(engine: PostgresEngine, anki: bool = True) -> Loaded:
    """Bring silver up to date with bronze. Loading again changes nothing.

    With ``anki`` off the Anki ingestions are left alone.

    The ingestion facts are one transaction, and so is each ingestion of a source: a failure keeps those before it.
    The vault goes first: it is small, and does not wait for Anki.
    """
    with engine.transaction():
        engine.execute(_LOCK)
        replaced = engine.fetch_one(_RETIRE)["n"]
        added = engine.fetch_one(_ADD)["n"]
    vault = _apply(engine, pending_vault, load_vault)
    return Loaded(added, replaced, _apply(engine, pending_anki, load_anki) if anki else 0, vault)


def _apply(engine: PostgresEngine, pending: Callable[[PostgresEngine], list[int]],
           load_ingestion: Callable[[PostgresEngine, int], None]) -> int:
    """Take in the waiting ingestions of one source, each in a transaction. Returns how many."""
    applied = 0
    while True:
        with engine.transaction():
            engine.execute(_LOCK)
            waiting = pending(engine)
            if not waiting:
                return applied
            load_ingestion(engine, waiting[0])
        applied += 1
