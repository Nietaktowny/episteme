"""The ``episteme-mcp`` app: the gold layer as MCP tools over streamable HTTP.

It signs nobody in. Atlas puts OAuth in front of its public address, and only gold is within its database user's reach.
"""

import logging
import os
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse

from .gold import Gold, QuestionError

log = logging.getLogger("episteme.mcp")

INSTRUCTIONS = """Episteme holds the history of the owner's learning: metrics over an Anki collection and an Obsidian
vault. Use it for how something changed over time. For the present state of cards or notes, or to change them, use the
Anki and Obsidian tools instead.

For where attention went, and how that shifted, start with focus. Otherwise start with list_metrics, then
query_metric. For which notes or tasks are behind the finding and waiting metrics, use list_items. When you report a value, say which metric and range it is, and mention what
limits it: a stale source, partial days, or items a metric leaves out. A day that is not covered is unknown, not zero.
Do not add up or average ratios; query a longer period instead. A metric's stock_measures say how much there was at
the end of a day: over a period they are those of its last day."""

_READS = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def build(gold: Gold, hosts: list[str] | None = None, path: str = "/mcp") -> FastMCP:
    """The server over ``gold``. With ``hosts``, requests naming another host are refused."""
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(hosts), allowed_hosts=hosts or [],
        allowed_origins=[f"https://{host}" for host in hosts or []])
    server = FastMCP("episteme", instructions=INSTRUCTIONS, stateless_http=True, json_response=True,
                     streamable_http_path=path, transport_security=security)

    async def ask(question, *arguments):
        try:
            return await run_in_threadpool(question, *arguments)
        except QuestionError as error:
            raise ToolError(str(error)) from None
        except Exception:
            log.exception("A question failed.")
            raise ToolError("Episteme's database did not answer. Try again; if it persists, check data_status.") \
                from None

    @server.tool(annotations=_READS)
    async def list_metrics() -> list[dict[str, Any]]:
        """Every metric: what it counts, its time basis and filters, measures, ratios, dimensions and covered days."""
        return await ask(gold.list_metrics)

    @server.tool(annotations=_READS)
    async def data_status() -> dict[str, Any]:
        """How current the Anki and vault data are, how the last read went, and what the metrics leave out."""
        return await ask(gold.data_status)

    @server.tool(annotations=_READS)
    async def query_metric(metric: str, from_day: str | None = None, to_day: str | None = None,
                           period: str = "month", group_by: list[str] | None = None,
                           filters: dict[str, list[str]] | None = None) -> dict[str, Any]:
        """A metric added up over time.

        Args:
            metric: Code from list_metrics, such as anki.recall.daily.
            from_day: First day, YYYY-MM-DD. Default: a year before to_day, or the first covered day.
            to_day: Last day, YYYY-MM-DD. Default: the last covered day.
            period: day, week, month, year or total.
            group_by: Dimensions of the metric to split by, such as ["root_deck_label"].
            filters: Dimension to the exact values to keep, such as {"lane_label": ["Career"]}.
        """
        return await ask(gold.query, metric, from_day, to_day, period, group_by, filters)

    @server.tool(annotations=_READS)
    async def focus(end_day: str | None = None, days: int = 90, level: str = "group",
                    limit: int = 20) -> dict[str, Any]:
        """Where learning attention went: shares by subject or topic in a window of days ending on a date, and the
        change in percentage points from the window before. Signals: Anki study time, cards started and cards created;
        vault Evergreen notes created and ankified (group and subject levels); sources consumed (topic level). The
        signals are separate; do not blend them. Unknown is activity without a subject or topic.

        Args:
            end_day: Last day of the window, YYYY-MM-DD. Default: the last day both sources cover.
            days: Length of the window.
            level: group, subject or topic.
            limit: How many rows of each signal, largest first.
        """
        return await ask(gold.focus, end_day, days, level, limit)

    @server.tool(annotations=_READS)
    async def knowledge_to_cards(end_day: str | None = None, days: int = 90, level: str = "group") -> dict[str, Any]:
        """Knowledge written beside cards made, by subject, in a window of days: Evergreen notes created and ankified
        and Anki cards created, each with its share, and the share of notes less the share of cards in percentage
        points. A particular note cannot be linked to its cards. Unknown is without a subject.

        Args:
            end_day: Last day of the window, YYYY-MM-DD. Default: the last day both sources cover.
            days: Length of the window.
            level: group or subject.
        """
        return await ask(gold.knowledge_to_cards, end_day, days, level)

    @server.tool(annotations=_READS)
    async def dimension_values(metric: str, dimension: str, from_day: str | None = None,
                               to_day: str | None = None) -> dict[str, Any]:
        """The values a dimension of a metric takes in a range of days, to filter query_metric by."""
        return await ask(gold.dimension_values, metric, dimension, from_day, to_day)

    @server.tool(annotations=_READS)
    async def list_items(name: str, filters: dict[str, list[str]] | None = None, include_closed: bool = False,
                         count_by: list[str] | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """The items behind the finding and waiting metrics, one by one, as of the last read of the source. Episteme
        gives them no severity or limit.

        Args:
            name: vault_findings (what was found in notes and tasks), anki_findings (in Anki notes; item_label is the
                note's first field) or vault_ages (what waits in the vault, and for how long).
            filters: Column to the exact values to keep, such as {"finding_label": ["Closed project without closing
                date"]} or {"archive_label": ["Not archived"]}. Columns: finding_code, finding_label, old_rule, field,
                value, item_label, note_type_label, state_label; in the vault also folder_label and archive_label;
                for vault_ages waiting_label, item_label, folder_label and archive_label.
            include_closed: Also findings that are gone. Default: only open ones.
            count_by: Count the items by these columns instead of listing them. Start here when there are many.
            limit: Rows to return, at most 200; the longest open or waiting first.
            offset: Rows to skip.
        """
        return await ask(gold.list_items, name, filters, include_closed, count_by, limit, offset)

    @server.custom_route("/health", methods=["GET"])
    async def health(request):
        return PlainTextResponse("ok")

    @server.custom_route("/ready", methods=["GET"])
    async def ready(request):
        try:
            await run_in_threadpool(gold.ready)
        except Exception:
            log.exception("Not ready.")
            return PlainTextResponse("the database does not answer", status_code=503)
        return PlainTextResponse("ok")

    return server


def main(env=os.environ) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    url = env.get("EPISTEME_MAIN_DATABASE_URL", "")
    if not url:
        raise SystemExit("EPISTEME_MAIN_DATABASE_URL must name the database user that reads gold.")
    hosts = [h.strip() for h in env.get("EPISTEME_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    port = int(env.get("PORT", "8000"))
    server = build(Gold(url), hosts or None)
    log.info("episteme-mcp on port %s; host checks %s", port, "on" if hosts else "off")
    uvicorn.run(server.streamable_http_app(), host="0.0.0.0", port=port, access_log=False, log_config=None,
                timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
