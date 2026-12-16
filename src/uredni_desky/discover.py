"""Find the notice boards of municipalities that do not publish theirs in the open data catalog.

Every municipality must keep a notice board, but only a few hundred publish it as OFN open
data. The rest show it only on their website. There is no official list of those pages:
the register of public authorities (Seznam OVM) has addresses and e-mails, not websites.
Wikidata has a website for nearly every municipality, so:

1. municipalities, their IČO and website from Wikidata;
2. skip the ones whose IČO already has a working board from the catalog;
3. open the website, follow the link to "úřední deska", open that page and note what
   software runs it (most municipal websites come from a handful of vendors) and whether it
   offers a feed (OFN JSON, RSS).

The result is a list (data/discovered.json) the harvest can then read board by board.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
from collections import defaultdict
from collections.abc import Callable
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .http import client

WIKIDATA = "https://query.wikidata.org/sparql"
# P7606: municipality code (ČSÚ), P4156: IČO, P856: official website
MUNICIPALITIES_QUERY = """
SELECT ?kod ?name (SAMPLE(?ico) AS ?ico) (SAMPLE(?web) AS ?web) WHERE {
  ?o wdt:P7606 ?kod .
  ?o rdfs:label ?name FILTER(lang(?name) = "cs")
  OPTIONAL { ?o wdt:P4156 ?ico }
  OPTIONAL { ?o wdt:P856 ?web }
} GROUP BY ?kod ?name
"""
MAX_PAGE = 2_000_000

_LINK = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_TAGS = re.compile(r"<[^>]+>")
_BOARD_TEXT = re.compile(r"[uú][rř]edn[ií]\s+desk|e-?desk", re.I)
_BOARD_URL = re.compile(r"uredni[-_]?desk|urednideska|/edeska|/ud/?$|/deska", re.I)
_FEED = re.compile(r"<link\b[^>]*application/(?:rss|atom)\+xml[^>]*>", re.I)
_OFN = re.compile(r"""href\s*=\s*["']([^"']*(?:\.jsonld|/ofn[/?]|format=ofn|ofn\.json)[^"']*)""",
                  re.I)


def load_municipalities() -> list[dict]:
    r = httpx.get(WIKIDATA, params={"query": MUNICIPALITIES_QUERY},
                  headers={"accept": "text/csv",
                           "user-agent": "uredni-desky-harvester/0.1 (open data research)"},
                  timeout=120)
    r.raise_for_status()
    rows = list(csv.DictReader(io.StringIO(r.text)))
    return [{"kod": x["kod"], "name": x["name"], "ico": (x["ico"] or "").zfill(8) or None,
             "web": x["web"] or None} for x in rows]


def board_links(page_url: str, html: str) -> list[str]:
    """Links that lead to the notice board, best first: by text, then by URL."""
    by_text, by_url = [], []
    for attrs, inner in _LINK.findall(html):
        m = _HREF.search(attrs)
        if not m or m.group(1).startswith(("mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(page_url, unescape(m.group(1).strip())).split("#")[0]
        text = unescape(_TAGS.sub(" ", inner))
        if _BOARD_TEXT.search(text):
            by_text.append(url)
        elif _BOARD_URL.search(url):
            by_url.append(url)
    return list(dict.fromkeys(by_text + by_url))


def _host(url: str) -> str:
    try:
        return urlsplit(url).netloc.lower().removeprefix("www.")
    except ValueError:  # malformed links ("http://[broken") are common in hand-made pages
        return ""


def platform(url: str, html: str) -> str:
    """The software behind a board page, from markers its vendor leaves in the HTML."""
    h, host = html.lower(), _host(url)
    if "official-desk-list" in h or "official-desk-detail" in h:
        return "galileo"
    if "official-desk__" in h:
        return "galileo2"
    if 'data-application="vismo' in h or "site_board__item" in h:
        return "vismo"
    if "automatizovaným přístupem" in h and "/vismo/" in h:
        # older vismo sites answer bots with a "click here" page; that is a request to stay
        # away, so these boards are listed but not harvested
        return "vismo-guarded"
    if "?action=atom" in h or "antee.cz" in h:
        return "antee"
    for marker, name in (("imunis.cz", "imunis"), ("alis.cz", "alis"), ("eud.cz", "eud"),
                         ("ginis", "ginis"), ("tritius", "tritius")):
        if marker in host:
            return name
    if "igalileo.cz" in h:
        return "galileo-other"
    if "wp-content" in h:
        return "wordpress"
    if 'content="joomla' in h:
        return "joomla"
    if "estranky" in h:
        return "estranky"
    m = re.search(r"""<meta[^>]+name=["']generator["'][^>]+content=["']([^"']+)""", html, re.I)
    if m:
        return "gen:" + m.group(1).split()[0].lower()[:30]
    return "unknown"


def vendor_credits(html: str) -> list[str]:
    """External domains linked from the page footer: web studios sign their sites there."""
    tail = html[int(len(html) * 0.75):]
    hosts = {_host(u)
             for u in re.findall(r"""href=["'](https?://[^"']+)""", tail, re.I)}
    social = ("facebook.", "instagram.", "youtube.", "twitter.", "x.com", "google.",
              "mapy.cz", "seznam.cz", "linkedin.", "gov.cz", "czechpoint", "tiktok.")
    return sorted(h for h in hosts if h and not any(s in h for s in social))[:8]


def feeds(page_url: str, html: str) -> dict:
    out = {}
    rss = []
    for tag in _FEED.findall(html):
        if m := _HREF.search(tag):
            title = re.search(r"""title=["']([^"']*)""", tag, re.I)
            rss.append({"url": urljoin(page_url, unescape(m.group(1))),
                        "title": unescape(title.group(1)) if title else None})
    if rss:
        out["rss"] = rss
    if ofn := [urljoin(page_url, unescape(u)) for u in _OFN.findall(html)]:
        out["ofn"] = list(dict.fromkeys(ofn))[:3]
    return out


async def _get(http: httpx.AsyncClient, url: str, timeout: float = 25) -> tuple[str, str]:
    r = await http.get(url, headers={"accept": "text/html,*/*;q=0.8"},
                       timeout=httpx.Timeout(timeout, connect=min(timeout, 20)))
    r.raise_for_status()
    return str(r.url), r.content[:MAX_PAGE].decode(r.encoding or "utf-8", errors="replace")


# Boards kept by a service outside the municipality's website, linked or embedded in a frame.
# (pattern, format, how to get its feed from the link)
EXTERNAL = (
    (re.compile(r"https?://urednideska\.alis\.cz/[\w-]+", re.I), "rss", lambda u: u + "/rss"),
    (re.compile(r"https?://[\w-]+\.imunis\.cz/edeska", re.I), "rss",
     lambda u: u + "/feed/rss"),
)
_EXTERNAL_ANY = re.compile(
    r"""(?:href|src)=["']((?:https?:)?//[^"']*(?:alis\.cz|imunis\.cz/edeska|ginis\.cloud|"""
    r"""munipolis\.c|eudeska|/eud/|edesky\.cz|e-deska|urednideska\.)[^"']*)""", re.I)
COMMON_PATHS = ("/uredni-deska", "/urad/uredni-deska/", "/obecni-urad/uredni-deska/",
                "/obec/uredni-deska/", "/urednideska", "/uredni-deska.html")


def external_boards(page_url: str, html: str) -> list[str]:
    return list(dict.fromkeys(
        urljoin(page_url, unescape(u)).split("#")[0] for u in _EXTERNAL_ANY.findall(html)))


async def probe(http: httpx.AsyncClient, m: dict) -> dict:
    out = {**m}
    home = None
    for attempt in range(2):  # slow small servers: one more try with a longer timeout
        try:
            home_url, home = await _get(http, m["web"], timeout=25 if attempt == 0 else 60)
            break
        except (httpx.HTTPError, OSError, ValueError) as e:
            out["error"] = f"web: {type(e).__name__}"
    if home is None:
        return out
    out.pop("error", None)
    out["home_url"] = home_url
    links = board_links(home_url, home)
    if not links:  # no link by its text: the addresses boards usually live at
        base = f"{urlsplit(home_url).scheme}://{urlsplit(home_url).netloc}"
        links = [base + p for p in COMMON_PATHS]
        out["guessed"] = True
    for link in links[:3 if not out.get("guessed") else len(links)]:
        try:
            board_url, board = await _get(http, link)
        except (httpx.HTTPError, OSError, ValueError) as e:
            out["error"] = f"board: {type(e).__name__}"
            continue
        if out.get("guessed") and not _BOARD_TEXT.search(board):
            continue  # a page at a guessed address that is not a board (a soft 404)
        out.pop("error", None)
        out.update(board_url=board_url, platform=platform(board_url, board),
                   home_platform=platform(home_url, home), credits=vendor_credits(home),
                   pdf_links=len(re.findall(r"\.pdf\b", board, re.I)), **feeds(board_url, board))
        if ext := external_boards(board_url, board) or external_boards(home_url, home):
            out["external"] = ext[:5]
        break
    else:
        out.setdefault("error", "no board link")
        out["home_platform"] = platform(home_url, home)
    return out


async def discover(municipalities: list[dict], *, concurrency: int = 32,
                   progress: Callable[[dict], None] | None = None) -> list[dict]:
    """Probe each municipality's website; one request at a time per host."""
    overall = asyncio.Semaphore(concurrency)
    hosts: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(1))
    async with client(concurrency * 2) as http:
        http.timeout = httpx.Timeout(25, connect=10)

        async def one(m: dict) -> dict:
            async with overall, hosts[_host(m["web"])]:
                try:
                    result = await probe(http, m)
                except Exception as e:  # one odd site must not lose the whole run
                    result = {**m, "error": f"probe: {type(e).__name__}: {e}"[:200]}
            if progress:
                progress(result)
            return result

        return await asyncio.gather(*(one(m) for m in municipalities if m.get("web")))


def covered_icos(store) -> set[str]:
    """IČOs that already have a working board from the catalog."""
    rows = store.db.execute(
        "SELECT operator_ico, publisher_ico FROM boards WHERE last_status='ok'"
        " AND format='ofn'").fetchall()
    return {(ico or "").zfill(8) for r in rows for ico in r if ico}


def save(results: list[dict], path: Path) -> None:
    path.write_text(json.dumps(sorted(results, key=lambda r: r["kod"]), ensure_ascii=False,
                               indent=1))


def _board_feed(r: dict) -> tuple[str, str] | None:
    """(format, feed URL) of a discovered board the harvest can read, else None."""
    if r.get("ofn"):
        return "ofn", r["ofn"][0]
    p, url = r.get("platform"), r.get("board_url")
    if p == "galileo2":
        from .webboards import galileo_full_list

        return p, galileo_full_list(url)
    if p in ("galileo", "vismo"):
        return p, url
    if p == "vismo-guarded":  # older vismo behind a click-through page (see vismo_unlock)
        return "vismo", url
    rss = [f for f in r.get("rss", []) if "desk" in (f["url"] + " " + (f["title"] or "")).lower()
           or f["url"].split("?")[0].rstrip("/") == url.split("?")[0].rstrip("/")]
    if rss:
        return "rss", rss[0]["url"]
    if p == "antee":  # every Antee page has an Atom feed of its own items
        return "rss", url.split("?")[0] + "?action=atom"
    for link in r.get("external", []):
        for pattern, fmt, feed in EXTERNAL:
            if m := pattern.match(link):
                return fmt, feed(m[0])
    # a link to a service we do not read (GINIS cloud, Munipolis) is often just an app badge:
    # try the page itself
    return "generic", url


def web_boards(results: list[dict]) -> list[dict]:
    """Discovered boards to harvest: not covered by the catalog, in a format we read."""
    boards = []
    for r in results:
        if r.get("covered") or not r.get("board_url") or not (feed := _board_feed(r)):
            continue
        fmt, feed_url = feed
        boards.append({
            "id": f"web:{r['kod']}",
            "title": f"Úřední deska – {r['name']}",
            "publisher": r["name"],
            "publisher_ico": r.get("ico"),
            "feed_url": feed_url,
            "page_url": r["board_url"],
            "format": fmt,
        })
    return boards


def run_discovery(store, data: Path, concurrency: int = 32, progress=None) -> dict:
    """Probe every municipality, save data/discovered.json, register the boards we read."""
    from collections import Counter

    municipalities = load_municipalities()
    covered = covered_icos(store)
    for m in municipalities:
        m["covered"] = m["ico"] in covered
    results = asyncio.run(discover(municipalities, concurrency=concurrency, progress=progress))
    save(results, data / "discovered.json")
    boards = web_boards(results)
    store.upsert_boards(boards)
    return {"municipalities": len(results),
            "board_found": sum(1 for r in results if r.get("board_url")),
            "registered": dict(Counter(b["format"] for b in boards))}
