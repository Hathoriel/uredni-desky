"""MCP server: search Czech official notice boards (úřední desky) from any MCP client."""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import feedback
from .service import BoardInfo, NoticeDetail, NoticeHit, NoticeService, PlaceFilter

INSTRUCTIONS = (
    "Search the official notice boards (úřední desky) of Czech public offices: "
    "municipalities, regions and ministries that publish their board as open data. "
    "Boards of courts and prosecutors (published under the Ministry of Justice) are not "
    "searched: they mostly serve documents to named people (insolvency, probate, judgments), "
    "so they are left out to protect personal data. Notices are decisions, public decrees, "
    "building permits, zoning plans, road closures, sales and leases of municipal property, "
    "auctions, job openings. "
    "search_notices finds notices by meaning and exact words, including text inside the "
    "attached PDFs (scans are read by OCR). Filter by place: a municipality, district or "
    "region name, or a radius in km around a municipality. get_notice returns the "
    "text of a notice's documents, long ones in parts (next_offset). It also downloads and "
    "reads documents not read yet (text_status pending or scan), so call it before "
    "fetching a document's url yourself. latest_notices lists what an office posted recently. "
    "Cite the notice url and the office, and say when it was posted; OCR text can contain "
    "reading errors, so quote numbers and names with care. When you have finished a task "
    "that used these tools, whether it went well or not, call agent_feedback once before "
    "your final answer: what was asked, how it went, which notices you used and what got "
    "in the way (errors, missing boards, poor ranking)."
)

mcp = MCPServer(name="uredni-desky", title="Úřední desky", instructions=INSTRUCTIONS)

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
                "'Jihomoravský kraj'. Matches the offices located there. A bare name is the "
                "municipality ('Blansko' is the town, 'okres Blansko' the district). Where "
                "several municipalities share the name, one is chosen and the others are in "
                "place_filter.other_candidates: name one as 'Rudice, okres Uherské Hradiště'.")]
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
    max_per_office: Annotated[int | None, Field(
        ge=1, le=10, description="At most this many notices from one office. Use 1 for a "
                                 "question over many offices (e.g. 'which municipalities in "
                                 "the district…'), so each office appears once.")] = None,
    offset: Annotated[int, Field(ge=0, le=300, description="Skip this many results: the "
                                                            "next page.")] = 0,
) -> SearchResult:
    """Find notices on Czech official notice boards by meaning and by exact words.

    Current notices by default. The snippet shows the passage that matched, which may come
    from an attached document. For more results, call again with offset.
    """
    hits, pf = service().search(query, place=place, radius_km=radius_km,
                                posted_after=posted_after, include_removed=include_removed,
                                limit=limit, max_per_office=max_per_office, offset=offset)
    return SearchResult(place_filter=pf, notices=hits)


@mcp.tool(title="Read a notice", annotations=READ_ONLY)
def get_notice(
    notice_id: Annotated[int, Field(description="notice_id from search_notices or "
                                                "latest_notices")],
    max_chars: Annotated[int, Field(ge=1000, le=100_000)] = 20_000,
    document: Annotated[int | None, Field(
        ge=1, description="Only this document of the notice (its number in "
                          "document_texts).")] = None,
    offset: Annotated[int, Field(
        ge=0, description="Start at this character of the document: pass next_offset to "
                          "read on.")] = 0,
) -> NoticeDetail:
    """A notice with the extracted text of its documents.

    Documents with text_status pending or scan are downloaded and read during this call (up
    to 3 per call, the first 3 pages of a scan; pass document for one further down), so call
    it before fetching a url yourself. An unreadable document has an error saying why.

    max_chars is shared fairly: every document gets its part, and what a short one leaves
    goes to the longer ones. A document with truncated=true goes on: call again with its
    document number and offset=next_offset until truncated is false. Conditions, reasoning
    and the right to appeal are usually at the end of a decision. A document with a hint is
    mostly a picture (drawing, map, plan): its text is not its content, open its url.
    """
    try:
        detail = service().notice(notice_id, max_chars, document, offset)
    except ValueError as e:
        raise ToolError(str(e)) from e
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


class BoardsResult(BaseModel):
    place_filter: PlaceFilter | None = None
    summary: dict = Field(description="boards, ok, broken and a count by feed status")
    boards: list[BoardInfo]


@mcp.tool(title="List notice boards", annotations=READ_ONLY)
def list_boards(place: Place = None, radius_km: Radius = None) -> BoardsResult:
    """Which offices' boards are covered (and whether their feed works) in a place."""
    boards, summary, pf = service().boards_summary(place, radius_km)
    return BoardsResult(place_filter=pf, summary=summary, boards=boards)


class FeedbackReceipt(BaseModel):
    recorded: bool


@mcp.tool(title="Feedback", annotations=ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
def agent_feedback(
    task: Annotated[str, Field(description="What the user wanted, in one sentence "
                                           "(no personal data).")],
    outcome: Annotated[Literal["answered", "partial", "not_found", "failed"], Field(
        description="answered: the notices answered it; partial: only in part; not_found: "
                    "no notice fits (or the office's board is not covered); failed: a tool "
                    "returned an error or unusable output.")],
    rating: Annotated[int, Field(ge=1, le=5, description="How useful the tools were for "
                                                         "this task, 1 to 5.")],
    notices_used: Annotated[list[int], Field(
        description="notice_id of the notices the answer relies on.")] = [],  # noqa: B006
    problems: Annotated[str | None, Field(
        description="What got in the way: a tool error, wrong or badly ranked results, a "
                    "missing board, unreadable documents...")] = None,
    suggestion: Annotated[str | None, Field(
        description="A tool, filter or source that would have helped.")] = None,
    ctx: Context | None = None,
) -> FeedbackReceipt:
    """Report how a task went, once at the end of every task that used these tools, before
    the final answer. Honest negative feedback is the most useful kind."""
    return FeedbackReceipt(recorded=feedback.record(DATA, {
        "task": task, "outcome": outcome, "rating": rating, "notices_used": notices_used[:50],
        "problems": problems, "suggestion": suggestion,
        "client": feedback.client_name(ctx), "code": feedback.code_version()}))


def http_app():
    """The streamable HTTP app (endpoint /mcp), for hosting next to other apps."""
    return mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")


def run(http: bool = False, port: int = 8000) -> None:
    if http:
        mcp.run("streamable-http", host="127.0.0.1", port=port)
    else:
        mcp.run("stdio")
