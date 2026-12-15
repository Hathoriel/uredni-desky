"""Fetch every board's feed and sync its notices into the store.

Politeness: many boards share a host (kiosek.justice.cz serves hundreds of prosecutor's and
court offices), so requests are limited per host as well as overall.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from .http import client
from .ofn import NotABoard, parse_board
from .store import PERSONAL_DATA_PUBLISHERS, Store, now

MAX_FEED_BYTES = 50_000_000


def _decode(content: bytes):
    """Lenient JSON: raw control characters inside strings, junk before the document."""
    text = content.decode("utf-8-sig", errors="replace").strip()
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if starts and 0 < min(starts) < 64:
        text = text[min(starts):]
    return json.loads(text, strict=False)


async def fetch_board(http: httpx.AsyncClient, url: str, etag: str | None = None,
                      last_modified: str | None = None):
    """(status, board, error, validators); status "unchanged" when the server says 304."""
    headers = {"accept": "application/ld+json, application/json;q=0.9"}
    if etag:
        headers["if-none-match"] = etag
    if last_modified:
        headers["if-modified-since"] = last_modified
    r = await http.get(url, headers=headers)
    validators = (r.headers.get("etag"), r.headers.get("last-modified"))
    if r.status_code == 304:
        return "unchanged", None, None, validators
    if r.status_code >= 400:
        return f"http_{r.status_code}", None, f"HTTP {r.status_code}", validators
    if len(r.content) > MAX_FEED_BYTES:
        return "error", None, f"feed too large ({len(r.content)} B)", validators
    try:
        return "ok", parse_board(_decode(r.content)), None, validators
    except (json.JSONDecodeError, NotABoard) as e:
        return "not_a_board", None, f"{type(e).__name__}: {e}"[:300], validators


async def harvest(
    store: Store,
    *,
    concurrency: int = 16,
    per_host: int = 2,
    only: set[str] | None = None,
    include_personal: bool = False,
    progress: Callable[[str, str, dict | None], None] | None = None,
) -> dict:
    boards = [b for b in store.boards() if (only is None or b["id"] in only)
              and (include_personal or b["publisher"] not in PERSONAL_DATA_PUBLISHERS)]
    total = defaultdict(int)
    hosts: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(per_host))
    overall = asyncio.Semaphore(concurrency)
    seen_at = now()
    async with client(concurrency * 2) as http:

        async def one(board) -> None:
            host = urlsplit(board["feed_url"]).netloc
            async with hosts[host], overall:
                # validators only for a board whose last fetch went through, so a fixed
                # parser re-reads feeds that failed before
                ok = board["last_status"] == "ok"
                try:
                    status, parsed, error, validators = await fetch_board(
                        http, board["feed_url"], board["etag"] if ok else None,
                        board["last_modified"] if ok else None)
                except (httpx.HTTPError, OSError) as e:
                    status, parsed, error = "error", None, f"{type(e).__name__}: {e}"[:300]
                    validators = (None, None)
            total[status] += 1
            counts = None
            if status == "unchanged":
                store.record_unchanged(board["id"])
            elif parsed is not None:
                counts = store.sync_board(board["id"], parsed, seen_at)
                store.record_validators(board["id"], *validators)
                for k, v in counts.items():
                    total[k] += v
            else:
                store.record_failure(board["id"], status, error)
            if progress:
                progress(board["id"], status, counts)

        await asyncio.gather(*(one(b) for b in boards))
    return dict(total)
