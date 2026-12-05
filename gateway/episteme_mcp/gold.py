"""Questions to the gold layer, over a connection that can only read it.

Nothing here knows a metric: which exist, how to add them up and which days they cover is read from ``gold.metric`` and
``gold.metric_query``. Names that reach SQL come from those views or from the lists below, values only as parameters.
"""

from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import BoundedSemaphore

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

#: The columns that name and order a period, and group the rows into it.
PERIODS = {"day": ("day", "day_label"), "week": ("week_sort", "week_label"), "month": ("month_sort", "month_label"),
           "year": ("year_sort", "year_label"), "total": ()}
ROW_LIMIT = 500
ITEM_LIMIT = 200
_FINDING = ("finding_code", "finding_label", "old_rule", "field", "value", "item_label", "note_type_label")
#: The lists of gold beside the metrics: their source, the text columns to filter and count by, the dates and numbers
#: shown with them, the order of the rows and, for findings, the condition that one is still open.
LISTS = {"vault_findings": {"source": "obsidian", "text": _FINDING + ("folder_label", "archive_label", "state_label"),
                            "more": ("since_day", "until_day", "days_open", "seen_at_first"), "open": "until_day IS NULL",
                            "order": "days_open DESC, item_label, finding_code, field, value, since_day"},
         "anki_findings": {"source": "anki", "text": _FINDING + ("state_label",),
                           "more": ("since_day", "until_day", "days_open", "seen_at_first"), "open": "until_day IS NULL",
                           "order": "days_open DESC, item_label, finding_code, field, value, since_day"},
         "vault_ages": {"source": "obsidian", "text": ("waiting_label", "item_label", "folder_label", "archive_label"),
                        "more": ("since_day", "waiting_days", "is_lower_bound"), "open": None,
                        "order": "waiting_days DESC, waiting_label, item_label, since_day"}}
#: The signals of gold.focus: their source, unit and the levels they exist at.
SIGNALS = {"study_time": ("anki", "seconds", ("group", "subject", "topic")),
           "cards_started": ("anki", "cards", ("group", "subject", "topic")),
           "cards_created": ("anki", "cards", ("group", "subject", "topic")),
           "evergreen_created": ("obsidian", "notes", ("group", "subject")),
           "evergreen_ankified": ("obsidian", "notes", ("group", "subject")),
           "sources_consumed": ("obsidian", "sources", ("topic",))}
#: The database is small and shared with the jobs: few queries at once, none long, none compiled or parallel.
SESSION = ("-c default_transaction_read_only=on -c statement_timeout=15000 -c lock_timeout=5000 "
           "-c idle_in_transaction_session_timeout=30000 -c jit=off -c work_mem=4MB -c max_parallel_workers_per_gather=0")
_AT_ONCE = 2


class QuestionError(ValueError):
    """The question cannot be answered as asked; the message says how to ask it."""


def _plain(value):
    """A value as JSON has it."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else round(float(value), 3)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return round(value.total_seconds())
    return value


def _row(row: dict) -> dict:
    return {name: _plain(value) for name, value in row.items()}


def _day(text: str | None, name: str) -> date | None:
    if text is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise QuestionError(f"{name} must be a day written YYYY-MM-DD, not {text!r}.") from None


class Gold:
    """The gold layer of one database.

    Args:
        url: Connection string of a user that may read gold.
    """

    def __init__(self, url: str):
        self.url = url
        self._turn = BoundedSemaphore(_AT_ONCE)

    @contextmanager
    def _cursor(self):
        if not self._turn.acquire(timeout=20):
            raise QuestionError("Episteme is busy with other questions; ask again in a moment.")
        try:
            # One snapshot for all statements of a question, so that a definition and its values agree.
            with psycopg.connect(self.url, options=SESSION, connect_timeout=5, row_factory=dict_row) as connection:
                connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                with connection.cursor() as cursor:
                    yield cursor
        finally:
            self._turn.release()

    @staticmethod
    def _definitions(cursor) -> dict[str, dict]:
        cursor.execute("""SELECT * FROM gold.metric JOIN gold.metric_query USING (metric_code, metric_version)
                          LEFT JOIN gold.metric_stock USING (metric_code, metric_version)
                          ORDER BY metric_code, metric_version""")
        return {row["metric_code"]: row for row in cursor.fetchall()}  # the latest version of each

    def _definition(self, cursor, metric: str) -> dict:
        definitions = self._definitions(cursor)
        if metric not in definitions:
            raise QuestionError(f"There is no metric {metric!r}. The metrics are: {', '.join(definitions)}.")
        return definitions[metric]

    @staticmethod
    def _covered(cursor, definition: dict) -> dict:
        cursor.execute(sql.SQL("SELECT min(day) AS first_day, max(day) AS last_day FROM gold.{}").format(
            sql.Identifier(definition["coverage_relation"])))
        return _row(cursor.fetchone())

    @staticmethod
    def _freshness(cursor, source: str | None = None) -> list[dict]:
        cursor.execute("""SELECT source_code, source_label, freshness, data_published_at, data_observed_at,
                                 last_attempt_at, last_attempt_status, ingestions_waiting, open_findings
                          FROM gold.source_freshness
                          WHERE %(source)s::text IS NULL OR source_code = %(source)s ORDER BY source_code""",
                       {"source": source})
        return [_row(row) for row in cursor.fetchall()]

    def ready(self) -> None:
        with self._cursor() as cursor:
            cursor.execute("SELECT 1 FROM gold.metric_query LIMIT 1")

    def data_status(self) -> dict:
        """How current each source is, and what the metrics leave out."""
        with self._cursor() as cursor:
            sources = self._freshness(cursor)
            cursor.execute("SELECT metric_code, reason, items FROM gold.metric_exclusion WHERE items > 0 ORDER BY 1")
            return {"sources": sources, "left_out": [_row(row) for row in cursor.fetchall()]}

    def list_metrics(self) -> list[dict]:
        with self._cursor() as cursor:
            found = []
            for definition in self._definitions(cursor).values():
                found.append({
                    "metric": definition["metric_code"], "version": definition["metric_version"],
                    "label": definition["metric_label"], "description": definition["metric_description"],
                    "source": definition["source_code"], "time_basis": definition["time_basis"],
                    "grouping": definition["grouping"], "filters": definition["filters"],
                    "coverage_rule": definition["coverage_rule"], "measures": definition["measures"],
                    "ratios": [r["name"] for r in definition["ratios"]], "dimensions": definition["dimensions"],
                    "stock_measures": definition["stock_measures"] or [],
                    **self._covered(cursor, definition),
                })
            return found

    def _where(self, definition: dict, filters: dict[str, list[str]], values: dict) -> sql.Composable:
        clauses = [sql.SQL("day BETWEEN %(first)s AND %(last)s")]
        for position, (dimension, wanted) in enumerate(sorted(filters.items())):
            self._check_dimension(definition, dimension)
            if not wanted:
                raise QuestionError(f"The filter on {dimension} names no value.")
            values[f"filter{position}"] = list(wanted)
            clauses.append(sql.SQL("{} = ANY({})").format(sql.Identifier(dimension),
                                                          sql.Placeholder(f"filter{position}")))
        return sql.SQL(" AND ").join(clauses)

    @staticmethod
    def _check_dimension(definition: dict, dimension: str) -> None:
        if dimension not in definition["dimensions"]:
            known = ", ".join(definition["dimensions"]) or "none"
            raise QuestionError(f"{definition['metric_code']} has no dimension {dimension!r}; its dimensions: {known}.")

    def _range(self, cursor, definition: dict, from_day: str | None, to_day: str | None) -> tuple[date, date, dict]:
        covered = self._covered(cursor, definition)
        if covered["first_day"] is None:
            raise QuestionError(f"{definition['metric_code']} covers no day yet.")
        last = _day(to_day, "to_day") or date.fromisoformat(covered["last_day"])
        first = _day(from_day, "from_day") or max(date.fromisoformat(covered["first_day"]), last - timedelta(days=365))
        if first > last:
            raise QuestionError(f"from_day {first} is after to_day {last}.")
        return first, last, covered

    def dimension_values(self, metric: str, dimension: str, from_day: str | None = None,
                         to_day: str | None = None) -> dict:
        with self._cursor() as cursor:
            definition = self._definition(cursor, metric)
            self._check_dimension(definition, dimension)
            first, last, _ = self._range(cursor, definition, from_day, to_day)
            cursor.execute(sql.SQL("""SELECT DISTINCT {column} AS value FROM gold.{relation}
                                      WHERE day BETWEEN %(first)s AND %(last)s ORDER BY 1 LIMIT %(limit)s""").format(
                column=sql.Identifier(dimension), relation=sql.Identifier(definition["relation_name"])),
                {"first": first, "last": last, "limit": ROW_LIMIT + 1})
            found = [row["value"] for row in cursor.fetchall()]
        return {"metric": metric, "dimension": dimension, "from_day": first.isoformat(), "to_day": last.isoformat(),
                "values": found[:ROW_LIMIT], "more": len(found) > ROW_LIMIT}

    def list_items(self, name: str, filters: dict[str, list[str]] | None = None, include_closed: bool = False,
                   count_by: list[str] | None = None, limit: int = 100, offset: int = 0) -> dict:
        """The rows of one list of gold, or how many there are of each value of some of its columns."""
        if name not in LISTS:
            raise QuestionError(f"There is no list {name!r}. The lists are: {', '.join(LISTS)}.")
        found = LISTS[name]
        if not 1 <= limit <= ITEM_LIMIT:
            raise QuestionError(f"limit must be between 1 and {ITEM_LIMIT}.")
        if offset < 0:
            raise QuestionError("offset must not be negative.")
        if include_closed and found["open"] is None:
            raise QuestionError(f"{name} holds only what waits now; it has no closed items.")
        groups = list(dict.fromkeys(count_by or []))
        for column in [*(filters or {}), *groups]:
            if column not in found["text"]:
                raise QuestionError(f"{name} cannot be filtered or counted by {column!r}; its columns for that: "
                                    f"{', '.join(found['text'])}.")
        values: dict = {"limit": limit, "offset": offset}
        clauses = [sql.SQL(found["open"])] if found["open"] and not include_closed else [sql.SQL("true")]
        for position, (column, wanted) in enumerate(sorted((filters or {}).items())):
            if not wanted:
                raise QuestionError(f"The filter on {column} names no value.")
            values[f"filter{position}"] = list(wanted)
            clauses.append(sql.SQL("{} = ANY({})").format(sql.Identifier(column), sql.Placeholder(f"filter{position}")))
        relation, where = sql.SQL("gold.{}").format(sql.Identifier(name)), sql.SQL(" AND ").join(clauses)
        comma = sql.SQL(", ").join
        if groups:
            keys = comma(sql.Identifier(column) for column in groups)
            statement = sql.SQL("""SELECT {keys}, count(*) AS items, sum(count(*)) OVER () AS total,
                    count(*) OVER () AS found FROM {relation} WHERE {where} GROUP BY {keys}
                ORDER BY items DESC, {keys} LIMIT %(limit)s OFFSET %(offset)s""")
        else:
            keys = comma(sql.Identifier(column) for column in found["text"] + found["more"])
            statement = sql.SQL("""SELECT {keys}, count(*) OVER () AS total, count(*) OVER () AS found
                FROM {relation} WHERE {where} ORDER BY {order} LIMIT %(limit)s OFFSET %(offset)s""")
        with self._cursor() as cursor:
            cursor.execute(statement.format(keys=keys, relation=relation, where=where, order=sql.SQL(found["order"])),
                           values)
            rows = cursor.fetchall()
            if rows:
                total, matching = int(rows[0]["total"]), rows[0]["found"]
            else:  # past the end, or nothing at all
                cursor.execute(sql.SQL("SELECT count(*) AS total, count(DISTINCT ({keys})) AS found FROM {relation} "
                                       "WHERE {where}").format(
                    keys=comma(sql.Identifier(c) for c in groups or found["text"]), relation=relation, where=where),
                    values)
                counted = cursor.fetchone()
                total, matching = counted["total"], counted["found"] if groups else counted["total"]
            freshness = self._freshness(cursor, found["source"])
        for row in rows:
            del row["total"], row["found"]
        return {"list": name, "open_only": bool(found["open"]) and not include_closed, "total_items": total,
                "offset": offset, "has_more": offset + len(rows) < matching,
                "source": freshness[0] if freshness else None,
                "counts" if groups else "rows": [_row(row) for row in rows]}

    def focus(self, end_day: str | None = None, days: int = 90, level: str = "group", limit: int = 20) -> dict:
        """The shares of gold.focus, the largest of each signal first."""
        if level not in ("group", "subject", "topic"):
            raise QuestionError(f"level must be group, subject or topic, not {level!r}.")
        if not 1 <= days <= 3660:
            raise QuestionError("days must be between 1 and 3660.")
        if not 1 <= limit <= 100:
            raise QuestionError("limit must be between 1 and 100.")
        end = _day(end_day, "end_day")
        with self._cursor() as cursor:
            cursor.execute("""SELECT 'anki' AS source, min(day) AS first_day, max(day) AS last_day FROM gold.anki_day
                              UNION ALL
                              SELECT 'obsidian', min(day), max(day) FROM gold.vault_knowledge_day""")
            covered = {row["source"]: row for row in cursor.fetchall() if row["last_day"] is not None}
            if not covered:
                raise QuestionError("No day is covered yet.")
            earliest = min(row["first_day"] for row in covered.values())
            latest = max(row["last_day"] for row in covered.values())
            end = end or min(row["last_day"] for row in covered.values())  # a day every source has reached
            if not earliest <= end <= latest:
                raise QuestionError(f"end_day must be between {earliest} and {latest}.")
            cursor.execute("SELECT * FROM gold.focus(%(end)s::date, %(days)s::integer, %(level)s::text)",
                           {"end": end, "days": days, "level": level})
            found = cursor.fetchall()
            freshness = self._freshness(cursor)
        first = end - timedelta(days=days - 1)
        before = first - timedelta(days=days)
        # A signal with nothing in either window is there, and empty.
        signals: dict[str, dict] = {}
        for name, (source, unit, levels) in SIGNALS.items():
            if level not in levels:
                continue
            reach = covered.get(source)
            known = reach is not None and before >= reach["first_day"]
            signals[name] = {"source": source, "unit": unit, "covered_until": reach and reach["last_day"].isoformat(),
                             "previous_covered": known, "total": 0, "previous_total": 0 if known else None,
                             "rows": [], "omitted": 0}
        for row in found:
            signal = signals[row["signal"]]
            signal["total"] += row["amount"]
            if signal["previous_covered"]:
                signal["previous_total"] += row["previous_amount"]
            signal["rows"].append(row)
        for signal in signals.values():
            ranked = sorted(signal["rows"], key=lambda r: (-max(r["share"] or 0, r["previous_share"] or 0),
                                                           r["value_label"]))
            signal["omitted"] = max(0, len(ranked) - limit)
            signal["rows"] = [_row({k: row[k] for k in ("value_label", "amount", "share", "previous_amount",
                                                         "previous_share", "change_points", "small_sample")})
                              for row in ranked[:limit]]
            signal["total"] = _plain(signal["total"])
            signal["previous_total"] = _plain(signal["previous_total"])
        return {
            "metric": "learning.focus", "version": 2, "level": level, "grouping": "As is: today's tags and groups",
            "window": {"first_day": first.isoformat(), "last_day": end.isoformat()},
            "previous_window": {"first_day": before.isoformat(), "last_day": (first - timedelta(days=1)).isoformat()},
            "sources": freshness, "signals": signals,
        }

    def knowledge_to_cards(self, end_day: str | None = None, days: int = 90, level: str = "group") -> dict:
        """The rows of gold.knowledge_to_cards."""
        if level not in ("group", "subject"):
            raise QuestionError(f"level must be group or subject, not {level!r}: Evergreen notes state no topics.")
        if not 1 <= days <= 3660:
            raise QuestionError("days must be between 1 and 3660.")
        end = _day(end_day, "end_day")
        with self._cursor() as cursor:
            cursor.execute("SELECT * FROM gold.knowledge_to_cards(%(end)s::date, %(days)s::integer, %(level)s::text)",
                           {"end": end, "days": days, "level": level})
            found = [_row(row) for row in cursor.fetchall()]
            freshness = self._freshness(cursor)
        window = {"first_day": found[0]["window_first"], "last_day": found[0]["window_last"]} if found else None
        for row in found:
            del row["window_first"], row["window_last"]
        return {"metric": "learning.knowledge_to_cards", "version": 1, "level": level,
                "grouping": "As is: today's tags and groups", "window": window, "sources": freshness, "rows": found}

    def query(self, metric: str, from_day: str | None = None, to_day: str | None = None, period: str = "month",
              group_by: list[str] | None = None, filters: dict[str, list[str]] | None = None) -> dict:
        """The measures of a metric added up by period and dimensions, with the days each period covers."""
        if period not in PERIODS:
            raise QuestionError(f"period must be one of {', '.join(PERIODS)}, not {period!r}.")
        groups = list(dict.fromkeys(group_by or []))
        with self._cursor() as cursor:
            definition = self._definition(cursor, metric)
            for dimension in groups:
                self._check_dimension(definition, dimension)
            first, last, covered = self._range(cursor, definition, from_day, to_day)
            values: dict = {"first": first, "last": last, "limit": ROW_LIMIT + 1}
            where = self._where(definition, filters or {}, values)
            keys = [sql.Identifier(name) for name in PERIODS[period]]
            dimensions = [sql.Identifier(name) for name in groups]
            measures = [sql.Identifier(name) for name in definition["measures"]]
            comma = sql.SQL(", ").join

            def grouped(columns):
                return sql.SQL(" GROUP BY {}").format(comma(columns)) if columns else sql.SQL("")

            stock = set(definition["stock_measures"] or [])

            def added(measure):
                if measure not in stock:
                    return sql.SQL("sum({0}) AS {0}").format(sql.Identifier(measure))
                # How much there was at the end: that of the last covered day of the period.
                return sql.SQL("sum({0}) FILTER (WHERE day = period_last_day) AS {0}").format(sql.Identifier(measure))

            relation = sql.SQL("gold.{}").format(sql.Identifier(definition["relation_name"]))
            if stock:
                matching = sql.SQL(" AND ").join(sql.SQL("p.{0} = r.{0}").format(k) for k in keys) if keys \
                    else sql.SQL("true")
                relation = sql.SQL("(SELECT r.*, p.last_day AS period_last_day FROM {} r JOIN c p ON {}) s").format(
                    relation, matching)

            calendar = sql.SQL("""SELECT {select}min(day) AS first_day, max(day) AS last_day,
                    count(*) FILTER (WHERE coverage = 'covered') AS days_covered,
                    count(*) FILTER (WHERE coverage = 'partial') AS days_partial
                FROM gold.{relation} WHERE day BETWEEN %(first)s AND %(last)s{group} HAVING count(*) > 0""").format(
                select=sql.SQL("").join(sql.SQL("{}, ").format(k) for k in keys),
                relation=sql.Identifier(definition["coverage_relation"]), group=grouped(keys))
            total = sql.SQL("""SELECT {select}{sums} FROM {relation} WHERE {where}{group}""").format(
                select=sql.SQL("").join(sql.SQL("{}, ").format(c) for c in keys + dimensions),
                sums=comma(added(m) for m in definition["measures"]),
                relation=relation, where=where, group=grouped(keys + dimensions))
            # A period with covered days and nothing in it is zero; split by a dimension, only what occurred is listed.
            join = sql.SQL("JOIN" if groups else "LEFT JOIN")
            on = sql.SQL(" AND ").join(sql.SQL("v.{0} = c.{0}").format(k) for k in keys) if keys else sql.SQL("true")
            shown = [sql.SQL("c.{}").format(sql.Identifier(PERIODS[period][-1]))] if keys else []
            shown += [sql.SQL("v.{}").format(d) for d in dimensions]
            shown += [sql.SQL("COALESCE(v.{0}, 0) AS {0}").format(m) for m in measures]
            shown += [sql.SQL(c) for c in ("c.first_day", "c.last_day", "c.days_covered", "c.days_partial")]
            order = [sql.SQL("c.{}").format(keys[0])] if keys else []
            order += [sql.SQL("v.{}").format(d) for d in dimensions]
            statement = sql.SQL("""WITH c AS ({calendar}), v AS ({total})
                SELECT {shown} FROM c {join} v ON {on}{order} LIMIT %(limit)s""").format(
                calendar=calendar, total=total, shown=comma(shown), join=join, on=on,
                order=sql.SQL(" ORDER BY {}").format(comma(order)) if order else sql.SQL(""))
            # Without keys or dimensions the totals are one row even over no values, which the LEFT JOIN turns to zero.
            cursor.execute(statement, values)
            found = cursor.fetchall()
            if len(found) > ROW_LIMIT:
                raise QuestionError(f"The answer has more than {ROW_LIMIT} rows. Use a longer period, a shorter range, "
                                    "fewer group_by dimensions or a filter.")
            freshness = self._freshness(cursor, definition["source_code"])
            cursor.execute("SELECT reason, items FROM gold.metric_exclusion WHERE metric_code = %(code)s AND items > 0",
                           {"code": metric})
            left_out = [_row(row) for row in cursor.fetchall()]
        for row in found:
            small = []
            for ratio in definition["ratios"]:
                below = row[ratio["denominator"]]
                row[ratio["name"]] = round(float(row[ratio["numerator"]]) / float(below), 4) if below else None
                if below and below < ratio.get("min_denominator", 0):
                    small.append(ratio["name"])
            if small:
                row["small_sample"] = small
        return {
            "metric": metric, "version": definition["metric_version"], "label": definition["metric_label"],
            "time_basis": definition["time_basis"], "grouping": definition["grouping"],
            "coverage_rule": definition["coverage_rule"], "period": period,
            "from_day": first.isoformat(), "to_day": last.isoformat(),
            "metric_covers": covered, "source": freshness[0] if freshness else None, "left_out": left_out,
            "rows": [_row(row) for row in found],
        }
