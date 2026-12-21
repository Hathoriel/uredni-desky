"""Fetch every board's feed and sync its notices into the store.

Politeness: many boards share a host (kiosek.justice.cz serves hundreds of prosecutor's and
court offices) or a server (hosting companies), so requests are limited per host, per server
and overall.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import multiprocessing
import queue
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urljoin, urlsplit

import httpx

from .discover import board_links
from .http import client, servers_of
from .ofn import Board, NotABoard, parse_board
from .store import PERSONAL_DATA_PUBLISHERS, Store, now
from .webboards import (
    MAX_PAGES,
    NEEDS_DETAIL,
    agovernment_list,
    agovernment_parts,
    category_links,
    content_links,
    detail_documents,
    iframe_links,
    is_label,
    looks_like_board,
    looks_official,
    parse_web,
    sub_links,
    vismo_by_date,
    vismo_pages,
    vismo_unlock,
)

MAX_FEED_BYTES = 50_000_000
PER_SERVER = 3  # boards read at once from one server address
GIVE_UP_AFTER = 8  # failed connections in a row: leave the server alone for this round
RETRY_AFTER = (300.0, 900.0)  # seconds before each new round of boards that did not answer
_BOARD_HOST = re.compile(r"^(ud|ude|deska|edeska|e-deska|urednideska|uredni-deska)[.-]|"
                         r"-ud\.", re.I)  # ud.obec.cz, obec-ud.e-obec.cz
MAX_DETAILS = 200  # detail pages opened per web board and run (first run of a big board)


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


async def _get(http: httpx.AsyncClient, url: str) -> httpx.Response:
    r = await http.get(url)
    if r.status_code < 400 and (unlocked := vismo_unlock(r.content, str(r.url))):
        r = await http.get(unlocked, headers={"referer": str(r.url)})
    return r


async def fetch_web_board(http: httpx.AsyncClient, fmt: str, url: str, known: set[str],
                          page_url: str | None = None) -> tuple[str, Board | None, str | None]:
    """A board that is a web page (or its RSS): the list, its further pages, and the detail
    pages of notices not seen before, for their attachments."""
    if fmt == "vismo" and urlsplit(url).path in ("", "/"):
        # a vismo site whose board link discovery did not find: a board link on the home
        # page (older vismo numbers its boards, ud=2 is common), then the usual addresses
        home = await _get(http, url)
        found = board_links(str(home.url), home.text) if home.status_code < 400 else []
        for link in [*found[:3], *(urljoin(url, p)
                                   for p in ("/uredni-deska", "/vismo/zobraz_dok.asp?ud=1"))]:
            r = await _get(http, link)
            if r.status_code < 400 and ("site_board" in r.text or "urd-line" in r.text
                                        or 'class="ud' in r.text):
                break
    else:
        r = await _get(http, url)
    if r.status_code >= 400:
        return f"http_{r.status_code}", None, f"HTTP {r.status_code}"
    if fmt == "generic" and (part := agovernment_parts(r.text, str(r.url))):
        # aGovernment: the page is filled by script; its list is a page of its own
        fragment = await _get(http, part)
        if fragment.status_code < 400 and (full := agovernment_list(fragment.text, str(r.url))):
            listed = await _get(http, full)
            if listed.status_code < 400:
                r = listed
    if len(r.content) > MAX_FEED_BYTES:
        return "error", None, f"page too large ({len(r.content)} B)"
    pages = [r]
    if fmt == "vismo":
        html = r.text
        if by_date := vismo_by_date(html, str(r.url)):
            r = await _get(http, by_date)
            pages = [r]
        for page in vismo_pages(r.text, str(r.url))[:MAX_PAGES - 1]:
            more = await _get(http, page)
            if more.status_code < 400:
                pages.append(more)
    try:
        boards = [parse_web(fmt, p.content, str(p.url), p.encoding) for p in pages]
    except NotABoard as e:
        if fmt != "generic":
            return "not_a_board", None, f"NotABoard: {e}"[:300]
        boards, unread = [Board(page_url=str(pages[0].url), operator_ico=None, notices=[])], True
    else:
        unread = False
    empty = fmt == "generic" and not unread and not boards[0].notices  # says it is empty
    if fmt == "generic" and not empty and not looks_like_board(boards[0]):
        # a board embedded from another service, or an index of categories: read each
        # frame, or category page, one level down
        found = []
        page_html, page_base = pages[0].text, str(pages[0].url)
        links = dict.fromkeys([*iframe_links(page_html, page_base), *category_links(boards[0]),
                               *content_links(page_html, page_base),
                               *sub_links(page_html, page_base)])
        for link in list(links)[:MAX_PAGES]:
            try:
                sub = await _get(http, link)
                if sub.status_code < 400:
                    found.append(parse_web(fmt, sub.content, str(sub.url), sub.encoding))
            except (httpx.HTTPError, OSError, NotABoard):
                continue
        boards = [b for b in found if looks_like_board(b)]
        if not boards:
            return "not_a_board", None, "no notices recognised on the page or its categories"
    home = (urlsplit(url).path in ("", "/") and not urlsplit(url).query
            and not _BOARD_HOST.search(urlsplit(url).netloc))
    if fmt == "generic" and home and not looks_official(boards):
        # a site's home page (discovery found no board link) lists news, not notices
        return "not_a_board", None, "a home page listing news, not notices"
    notices = {n.key: n for b in boards for n in b.notices}
    board_pages = {url, page_url, *(str(p.url) for p in pages)}
    todo = [k for k in notices if k not in known
            and (fmt in NEEDS_DETAIL or not notices[k].documents)
            and notices[k].url not in board_pages  # an item linking the board itself
            and not any(d.url == notices[k].url for d in notices[k].documents)]  # a file
    if todo:
        todo = sorted(todo, key=lambda k: notices[k].posted or date.min, reverse=True)
        found: dict[str, tuple] = {}
        for key in todo[:MAX_DETAILS]:  # newest first; the rest on the next runs
            try:
                d = await _get(http, notices[key].url)
            except (httpx.HTTPError, OSError):
                continue
            if d.status_code < 400 and "html" in d.headers.get("content-type", "html"):
                found[key] = detail_documents(d.text, str(d.url))
        # a file on most detail pages belongs to the site (a "latest documents" box), not to
        # each notice
        counts = Counter(doc.url for docs in found.values() for doc in docs)
        shared = {u for u, c in counts.items() if len(found) >= 3 and c >= max(3, len(found) / 2)}
        for key, docs in found.items():
            notices[key] = dataclasses.replace(
                notices[key], documents=tuple(doc for doc in docs if doc.url not in shared))
    # page_url stays the one found by discovery (for RSS the parsed base is the feed)
    return "ok", Board(page_url=None, operator_ico=None, notices=list(notices.values())), None


def settle_web_notices(store: Store, board, notices: list, today: date | None = None) -> list:
    """What a web board says, made safe to store.

    A posted date after today is an event's date (a meeting, a rental calendar), not when the
    notice went up: it is dropped. A notice without a usable date keeps the one stored before;
    a notice that appears on a board read before gets the day it was first seen, while the
    notices of a board's first read stay undated (that day says nothing about them). A notice
    whose address is an attachment of another notice on the board is that attachment."""
    today = today or date.today()
    stored = {r["key"]: r for r in store.db.execute(
        "SELECT key, posted, first_seen FROM notices WHERE board_id=?", (board["id"],))}
    current = {n.key for n in notices}
    # attachment address -> the notice it belongs to (this read's, then the stored ones')
    attached = {r[0]: r[1] for r in store.db.execute(
        "SELECT d.url, n.key FROM documents d JOIN notices n ON n.id=d.notice_id"
        " WHERE n.board_id=?", (board["id"],)) if r[1] in current}
    # (a file listed as a notice has itself as its document: another notice's claim wins)
    attached.update({d.url: n.key for n in notices for d in n.documents if d.url != n.url})
    new = [n for n in notices if n.key not in stored]
    # a fixed parser can make a whole board look new: then first-seen dates mean nothing
    trickle = board["last_ok_at"] is not None and len(new) <= max(20, len(stored) // 5)
    out = []
    for n in notices:
        if attached.get(n.url, n.key) != n.key:
            continue  # the PDF of a notice listed again on its own
        posted = n.posted if n.posted and n.posted <= today else None
        if posted is None:
            row = stored.get(n.key)
            before = date.fromisoformat(row["posted"][:10]) if row and row["posted"] else None
            if before and before <= today:
                posted = before
            elif row is None and trickle:
                posted = today
        if posted != n.posted:
            n = dataclasses.replace(n, posted=posted)
        out.append(n)
    return out


def drop_misread(store: Store, board_id: str, seen_at: str) -> int:
    """Notices a fixed parser no longer lists are not taken-down notices: delete the ones
    that were another notice's attachment, a link's label ("Zobrazit kalendář >>") or a
    broken address, instead of keeping them as history. Text already read from an
    attachment moves to the notice that now holds it."""
    db = store.db
    gone = db.execute("SELECT id, url, title FROM notices WHERE board_id=? AND removed_at=?",
                      (board_id, seen_at)).fetchall()
    if not gone:
        return 0
    held = {r[0]: r[1] for r in db.execute(
        "SELECT d.url, d.id FROM documents d JOIN notices n ON n.id=d.notice_id"
        " WHERE n.board_id=? AND n.removed_at IS NULL", (board_id,))}
    misread = [r for r in gone if r["url"] in held or is_label(r["title"])
               or '\\"' in (r["url"] or "")]
    with db:
        for r in misread:
            for d in db.execute("SELECT * FROM documents WHERE notice_id=? AND status!='pending'",
                                (r["id"],)).fetchall():
                if d["url"] in held:
                    db.execute(
                        "UPDATE documents SET status=?, content_type=?, bytes=?, pages=?, text=?,"
                        " fetched_at=?, error=?, text_z=? WHERE id=? AND status='pending'",
                        (d["status"], d["content_type"], d["bytes"], d["pages"], d["text"],
                         d["fetched_at"], d["error"], d["text_z"], held[d["url"]]))
            db.execute("DELETE FROM documents WHERE notice_id=?", (r["id"],))
            db.execute("DELETE FROM notices WHERE id=?", (r["id"],))
    return len(misread)


async def harvest(
    store: Store,
    *,
    concurrency: int = 16,
    per_host: int = 2,
    only: set[str] | None = None,
    include_personal: bool = False,
    progress: Callable[[str, str, dict | None], None] | None = None,
    processes: int = 1,
) -> dict:
    week_ago = (datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds")
    boards = [b for b in store.boards() if (only is None or b["id"] in only)
              and (include_personal or b["publisher"] not in PERSONAL_DATA_PUBLISHERS)
              # a web page we could not read as a board: try again weekly, not daily
              and not (only is None and b["format"] != "ofn"
                       and b["last_status"] == "not_a_board"
                       and (b["last_fetch_at"] or "") > week_ago)]
    total = defaultdict(int)
    seen_at = now()

    def save(board, status: str, parsed: Board | None, error: str | None, validators) -> None:
        total[status] += 1
        counts = None
        if status == "unchanged":
            store.record_unchanged(board["id"])
        elif parsed is not None:
            if board["format"] != "ofn":
                parsed = dataclasses.replace(
                    parsed, notices=settle_web_notices(store, board, parsed.notices))
            counts = store.sync_board(board["id"], parsed, seen_at)
            if board["format"] != "ofn":
                counts["misread"] = drop_misread(store, board["id"], seen_at)
                counts["removed"] -= counts["misread"]
            store.record_validators(board["id"], *validators)
            for k, v in counts.items():
                total[k] += v
        else:
            store.record_failure(board["id"], status, error)
        if progress:
            progress(board["id"], status, counts)

    def known(board) -> set[str]:
        return store.detailed_keys(board["id"]) if board["format"] != "ofn" else set()

    servers = await servers_of(b["feed_url"] for b in boards)
    if processes <= 1:
        await _fetch_all(boards, known, save, concurrency, per_host, servers)
        return dict(total)

    # Reading pages keeps one core busy, and a busy event loop times out on connections that
    # were fine. So several processes fetch and parse; only this one writes to the store.
    by_id = {b["id"]: b for b in boards}
    shards: list[list[tuple[dict, set[str]]]] = [[] for _ in range(processes)]
    groups = defaultdict(list)
    for b in boards:  # one server stays in one process, so its limit holds
        groups[servers[urlsplit(b["feed_url"]).hostname or ""]].append(b)
    for group in sorted(groups.values(), key=len, reverse=True):
        min(shards, key=len).extend((dict(b), known(b)) for b in group)
    context = multiprocessing.get_context("spawn")
    results = context.Queue(maxsize=200)
    workers = [context.Process(target=_fetch_shard, daemon=True,
                               args=(shard, results, max(1, concurrency // processes), per_host,
                                     servers))
               for shard in shards]
    for w in workers:
        w.start()
    running = len(workers)
    while running:
        try:
            result = await asyncio.to_thread(results.get, True, 60)
        except queue.Empty:
            if any(w.exitcode for w in workers):
                raise RuntimeError("a fetching process died") from None
            continue
        if result is None:
            running -= 1
        else:
            board_id, *rest = result
            save(by_id[board_id], *rest)
    for w in workers:
        w.join()
    return dict(total)


def _no_answer(e: Exception) -> bool:
    """The server did not take the connection or did not answer: worth another try later,
    unlike a bad certificate or a name that does not exist."""
    if isinstance(e, httpx.ConnectError):
        return not re.search(r"CERTIFICATE|SSL|Name or service|nodename|No address", str(e))
    return isinstance(e, httpx.TimeoutException)


async def _fetch_all(boards, known: Callable, done: Callable, concurrency: int,
                     per_host: int, servers: dict[str, str]) -> None:
    """Fetch and parse the boards; done(board, status, parsed, error, validators) for each.
    Boards whose server did not answer are tried again at the end."""
    silent: list = []
    failures: Counter[str] = Counter()  # in a row, per server
    hosts: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(per_host))
    per_server: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PER_SERVER))
    overall = asyncio.Semaphore(concurrency)
    async with client(concurrency * 2, servers) as http:

        async def one(board, last_try: bool = False) -> None:
            url = urlsplit(board["feed_url"])
            server = servers.get(url.hostname or "", url.netloc)
            async with hosts[url.netloc], per_server[server], overall:
                if failures[server] >= GIVE_UP_AFTER:
                    if last_try:
                        done(board, "error", None, "server stopped answering", (None, None))
                    else:
                        silent.append(board)
                    return
                # validators only for a board whose last fetch went through, so a fixed
                # parser re-reads feeds that failed before
                ok = board["last_status"] == "ok"
                try:
                    if board["format"] != "ofn":
                        validators = (None, None)
                        status, parsed, error = await fetch_web_board(
                            http, board["format"], board["feed_url"], known(board),
                            board["page_url"])
                    else:
                        status, parsed, error, validators = await fetch_board(
                            http, board["feed_url"], board["etag"] if ok else None,
                            board["last_modified"] if ok else None)
                    failures[server] = 0
                except (httpx.HTTPError, OSError) as e:
                    if _no_answer(e):
                        failures[server] += 1
                        if not last_try:
                            silent.append(board)
                            return
                    status, parsed, error = "error", None, f"{type(e).__name__}: {e}"[:300]
                    validators = (None, None)
            done(board, status, parsed, error, validators)

        await asyncio.gather(*(one(b) for b in boards))
        for i, pause in enumerate(RETRY_AFTER, 1):
            if not silent:
                break
            again = silent.copy()
            silent.clear()
            await asyncio.sleep(pause)
            failures.clear()
            await asyncio.gather(*(one(b, last_try=i == len(RETRY_AFTER)) for b in again))


def _fetch_shard(shard: list[tuple[dict, set[str]]], results, concurrency: int,
                 per_host: int, servers: dict[str, str]) -> None:
    """In a process of its own: fetch some boards, send what they hold to harvest()."""
    known = {board["id"]: keys for board, keys in shard}

    def done(board, *result) -> None:
        results.put((board["id"], *result))

    asyncio.run(_fetch_all([board for board, _ in shard], lambda b: known[b["id"]], done,
                           concurrency, per_host, servers))
    results.put(None)
