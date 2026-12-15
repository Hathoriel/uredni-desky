"""MCP server: search Czech official notice boards (úřední desky) from any MCP client."""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .service import BoardInfo, NoticeDetail, NoticeHit, NoticeService, PlaceFilter

mcp = MCPServer(
    name="uredni-desky",
    title="Úřední desky",
    instructions=(
        "Search the official notice boards (úřední desky) of Czech public offices: "
        "municipalities, regions, ministries, courts and prosecutors that publish their board "
        "as open data. Notices are decisions, public decrees, building permits, zoning plans, "
        "road closures, sales and leases of municipal property, auctions, job openings. "
        "search_notices finds notices by meaning and exact words, including text inside the "
        "attached PDFs (scans are read by OCR). Filter by place: a municipality, district or "
        "region name, or a radius in km around a municipality. get_notice returns the full "
        "text of a notice's documents. latest_notices lists what an office posted recently. "
        "Cite the notice url and the office, and say when it was posted; OCR text can contain "
        "reading errors, so quote numbers and names with care."
    ),
)

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
DATA = Path(os.environ.get("UREDNI_DESKY_DATA", "data"))


@cache
def service() -> NoticeService:
    return NoticeService(DATA)


class SearchResult(BaseModel):
    place_filter: PlaceFilter | None = Field(
        None, description="How the place was understood; check matched_boards and candidates")
    notices: list[NoticeHit]


Place = Annotated[str | None, Field(
    description="Municipality, district or region, e.g. 'Chrudim', 'okres Blansko', "
                "'Jihomoravský kraj'. Matches the offices located there.")]
Radius = Annotated[float | None, Field(
    ge=1, le=100, description="With place: offices within this many km of the municipality "
                               "instead of those located in it.")]


@mcp.tool(title="Search notices", annotations=READ_ONLY)
def search_notices(
    query: Annotated[str, Field(description="What you are looking for, in your own words "
                                            "(Czech works best).")],
    place: Place = None,
    radius_km: Radius = None,
    posted_after: Annotated[str | None, Field(
        description="Only notices posted on or after this date (YYYY-MM-DD).")] = None,
    include_removed: Annotated[bool, Field(
        description="Also notices already taken down (history kept since December 2026); "
                    "those match on title, office and the start of their document.")] = False,
    limit: Annotated[int, Field(ge=1, le=30)] = 10,
) -> SearchResult:
    """Find notices on Czech official notice boards by meaning and by exact words.

    Current notices by default. The snippet shows the passage that matched, which may come
    from an attached document.
    """
    hits, pf = service().search(query, place=place, radius_km=radius_km,
                                posted_after=posted_after, include_removed=include_removed,
                                limit=limit)
    return SearchResult(place_filter=pf, notices=hits)


@mcp.tool(title="Read a notice", annotations=READ_ONLY)
def get_notice(
    notice_id: Annotated[int, Field(description="notice_id from search_notices or "
                                                "latest_notices")],
    max_chars: Annotated[int, Field(ge=1000, le=100_000)] = 20_000,
) -> NoticeDetail:
    """A notice with the extracted text of its documents (trimmed to max_chars in total)."""
    detail = service().notice(notice_id, max_chars)
    if detail is None:
        raise ToolError(f"No notice {notice_id}.")
    return detail


@mcp.tool(title="Latest notices", annotations=READ_ONLY)
def latest_notices(
    place: Place = None,
    radius_km: Radius = None,
    days: Annotated[int, Field(ge=1, le=90, description="Posted in the last N days.")] = 14,
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
) -> SearchResult:
    """What offices in a place posted recently, newest first."""
    hits, pf = service().latest(place=place, radius_km=radius_km, days=days, limit=limit)
    return SearchResult(place_filter=pf, notices=hits)


@mcp.tool(title="List notice boards", annotations=READ_ONLY)
def list_boards(place: Place = None, radius_km: Radius = None) -> list[BoardInfo]:
    """Which offices' boards are covered (and whether their feed works) in a place."""
    return service().boards(place, radius_km)


def http_app():
    """The streamable HTTP app (endpoint /mcp), for hosting next to other apps."""
    return mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")


def run(http: bool = False, port: int = 8000) -> None:
    if http:
        mcp.run("streamable-http", host="127.0.0.1", port=port)
    else:
        mcp.run("stdio")
