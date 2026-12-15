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


async def fetch_board(http: httpx.AsyncClient, url: str):
    r = await http.get(url, headers={"accept": "application/ld+json, application/json;q=0.9"})
    if r.status_code >= 400:
        return f"http_{r.status_code}", None, f"HTTP {r.status_code}"
    if len(r.content) > MAX_FEED_BYTES:
        return "error", None, f"feed too large ({len(r.content)} B)"
    try:
        return "ok", parse_board(_decode(r.content)), None
    except (json.JSONDecodeError, NotABoard) as e:
        return "not_a_board", None, f"{type(e).__name__}: {e}"[:300]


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
            async with overall, hosts[host]:
                try:
                    status, parsed, error = await fetch_board(http, board["feed_url"])
                except (httpx.HTTPError, OSError) as e:
                    status, parsed, error = "error", None, f"{type(e).__name__}: {e}"[:300]
            total[status] += 1
            counts = None
            if parsed is not None:
                counts = store.sync_board(board["id"], parsed, seen_at)
                for k, v in counts.items():
                    total[k] += v
            else:
                store.record_failure(board["id"], status, error)
            if progress:
                progress(board["id"], status, counts)

        await asyncio.gather(*(one(b) for b in boards))
    return dict(total)
