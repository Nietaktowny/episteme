"""The PostgreSQL publication path for collection-wide daily Anki answers."""

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from episteme.anki import AnkiSnapshot
from episteme.database._postgres import PostgresEngine
from episteme.models.events import producer
from episteme.settings import DataSettings


@dataclass(frozen=True)
class Publication:
    source: str
    digest: str
    published_at: datetime


class InvalidPublication(ValueError):
    """The review input did not pass critical checks."""


def record_failure(engine: PostgresEngine, source: str, started_at: datetime,
                   error: Exception, publication: Publication | None) -> None:
    engine.execute(
        """INSERT INTO anki_answers_runs (source, started_at, producer, error, digest, published_at)
           VALUES ($source, $started, $producer, $error, $digest, $published)""",
        {"source": source, "started": started_at, "producer": producer(),
         "error": str(error) if isinstance(error, InvalidPublication) else type(error).__name__,
         "digest": publication.digest if publication else None,
         "published": publication.published_at if publication else None},
    )


def publish_answers(engine: PostgresEngine, snapshot: AnkiSnapshot, publication: Publication,
                    started_at: datetime) -> int:
    """Validate a complete mirror, retain review changes and publish daily counts atomically."""
    info = snapshot.info()
    params = {"source": publication.source, "digest": publication.digest,
              "published": publication.published_at, "started": started_at,
              "created": info.created_date, "rollover": info.rollover_hour, "producer": producer()}
    with engine.transaction():
        engine.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':anki.answers.daily', 0))")
        previous = engine.fetch_one(
            "SELECT * FROM anki_answers_runs WHERE error IS NULL ORDER BY run_id DESC LIMIT 1"
        )
        if publication.published_at.tzinfo is None or publication.published_at > started_at + timedelta(minutes=5):
            raise InvalidPublication("Invalid snapshot publication time.")
        if previous and (previous["source"] != publication.source or previous["collection_created"] != info.created_date):
            raise InvalidPublication("The snapshot belongs to a different collection.")
        if previous and (
            publication.published_at < previous["published_at"]
            or (publication.published_at == previous["published_at"] and publication.digest != previous["digest"])
        ):
            raise InvalidPublication("Snapshot is older than or conflicts with the last validated publication.")

        unchanged = previous and previous["digest"] == publication.digest
        if unchanged:
            params.update(count=previous["review_count"], first=previous["first_seen_review_at"])
        else:
            _stage_reviews(engine, snapshot)
            staged = engine.fetch_one(
                "SELECT count(*) AS count, min(reviewed_at) AS first, max(reviewed_at) AS last FROM answers_input"
            )
            if staged["count"] != snapshot.count_reviews():
                raise InvalidPublication("Review extraction did not account for every review.")
            # The publisher truncates its wall-clock timestamp to whole seconds.
            if staged["last"] and staged["last"] >= publication.published_at + timedelta(seconds=1):
                raise InvalidPublication("Review timestamp is later than the snapshot publication.")
            if previous:
                missing = engine.fetch_one(
                    """SELECT count(*) AS count FROM anki_review_revisions r
                       WHERE r.until_run IS NULL AND NOT EXISTS (
                           SELECT 1 FROM answers_input i WHERE i.review_id = r.review_id
                       )"""
                )["count"]
                if (missing and not staged["count"]) or (
                    missing >= 25 and missing * 5 > previous["review_count"]
                ):
                    raise InvalidPublication("Snapshot would withdraw too many previously validated reviews.")
            first = previous["first_seen_review_at"] if previous else None
            params.update(count=staged["count"], first=min(filter(None, (first, staged["first"])), default=None))

        run_id = engine.fetch_one(
            """INSERT INTO anki_answers_runs
               (source, digest, published_at, started_at, collection_created, rollover, producer,
                review_count, first_seen_review_at)
               VALUES ($source, $digest, $published, $started, $created, $rollover, $producer, $count, $first)
               RETURNING run_id""",
            params,
        )["run_id"]
        if not unchanged:
            _apply_reviews(engine, run_id)
        if not unchanged or previous["rollover"] != info.rollover_hour:
            _materialize(engine, run_id)
        engine.execute("UPDATE anki_answers_runs SET finished_at = clock_timestamp() WHERE run_id = $run", {"run": run_id})
    return run_id


def _stage_reviews(engine: PostgresEngine, snapshot: AnkiSnapshot) -> None:
    from psycopg.types.json import Jsonb

    engine.execute("""CREATE TEMP TABLE answers_input (
        review_id bigint PRIMARY KEY, reviewed_at timestamptz NOT NULL, review jsonb NOT NULL
    ) ON COMMIT DROP""")
    with engine.connection.cursor() as cursor, cursor.copy(
        "COPY answers_input (review_id, reviewed_at, review) FROM STDIN"
    ) as copy:
        for review in snapshot.reviews():
            data = review.model_dump(mode="json", exclude={"review_id", "reviewed_at", "review_day"})
            copy.write_row((review.review_id, review.reviewed_at.replace(tzinfo=UTC), Jsonb(data)))
    engine.execute("ANALYZE answers_input")


def _apply_reviews(engine: PostgresEngine, run_id: int) -> None:
    engine.execute(
        """UPDATE anki_review_revisions r SET until_run = $run
           WHERE r.until_run IS NULL AND NOT EXISTS (
               SELECT 1 FROM answers_input i WHERE i.review_id = r.review_id AND i.review = r.review
           )""", {"run": run_id},
    )
    engine.execute(
        """INSERT INTO anki_review_revisions (review_id, from_run, reviewed_at, review)
           SELECT i.review_id, $run, i.reviewed_at, i.review FROM answers_input i WHERE NOT EXISTS (
               SELECT 1 FROM anki_review_revisions r WHERE r.review_id = i.review_id AND r.until_run IS NULL
           )""", {"run": run_id},
    )


def _materialize(engine: PostgresEngine, run_id: int) -> None:
    engine.execute(
        """WITH previous AS (
               SELECT DISTINCT ON (day) day, answers FROM anki_answers_daily_versions_v1
               ORDER BY day, run_id DESC
           )
           INSERT INTO anki_answers_daily_versions_v1 (day, run_id, answers)
           SELECT COALESCE(current.day, previous.day), $run, COALESCE(current.answers, 0)
           FROM anki_answers_counts_v1 current FULL JOIN previous USING (day)
           WHERE COALESCE(current.answers, 0) <> COALESCE(previous.answers, 0)""",
        {"run": run_id},
    )


def publish_copy(engine: PostgresEngine, path: Path, publication: Publication, started_at: datetime) -> int:
    with AnkiSnapshot.open(path, ZoneInfo("Europe/Warsaw")) as snapshot:
        return publish_answers(engine, snapshot, publication, started_at)


def read_answers(settings: DataSettings, start: date, end: date) -> dict:
    """Read values and status from one consistent statement, without initializing the write facade."""
    engine = PostgresEngine.from_settings(settings)
    try:
        row = engine.fetch_one(
            """SELECT to_jsonb(status) AS status, COALESCE((
                   SELECT jsonb_agg(jsonb_build_object(
                       'day', $start::date + days.n, 'answers', daily.answers,
                       'coverage', COALESCE(daily.coverage, 'missing')
                   ) ORDER BY days.n)
                   FROM generate_series(0, $end::date - $start::date) days(n)
                   LEFT JOIN anki_answers_daily_v1 daily ON daily.day = $start::date + days.n
               ), '[]'::jsonb) AS days
               FROM anki_answers_status_v1 status""",
            {"start": start, "end": end},
        )
        return {key: json.loads(value) for key, value in row.items()}
    finally:
        engine.close()
