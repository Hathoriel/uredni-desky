"""Read notice boards that exist only as web pages (see discover.py for how they were found).

Each format turns a page into the same `Board` the OFN parser makes, so the store, search
and history work the same way:

- `galileo`, `galileo2`: the board page of Galileo websites (two generations of markup);
  notices grouped by category, each with a detail page holding the attachments.
- `vismo`: vismo websites; the list is switched to "by date" and followed page by page.
- `rss`: an RSS or Atom feed of the board (Antee websites have one on every board);
  attachments are the file links in each item's description or its enclosures.

List pages do not carry attachments, so for notices the store has not seen yet the harvest
opens their detail page (`detail_documents`).
"""

from __future__ import annotations

import re
from datetime import date
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from selectolax.lexbor import LexborHTMLParser

from .ofn import Board, Document, NotABoard, Notice

WEB_FORMATS = ("galileo", "galileo2", "vismo", "rss", "generic")
NEEDS_DETAIL = ("galileo", "galileo2", "vismo")  # list pages without attachments
# RSS items name their attachments on some sites only; the others get their detail page too
MAX_PAGES = 20

_CZ_DATE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")
_FILE = re.compile(
    r"\.(pdf|docx?|odt|rtf|xlsx?|ods|zip|jpe?g|png|tiff?)(?:$|[?#&])"
    r"|e_download\.php|download\.php|/file/\d|/file\?id=|files?\.php\?|/download/|getfile|/priloh",
    re.I)
_URL = re.compile(r"https?://[^\s<>\"']+")
_HTML_ENTITY = re.compile(rb"&([A-Za-z][A-Za-z0-9]*);")
_XML_ENTITIES = {b"amp", b"lt", b"gt", b"quot", b"apos"}


def czech_date(text: str | None) -> date | None:
    if not text or not (m := _CZ_DATE.search(text)):
        return None
    try:
        return date(int(m[3]), int(m[2]), int(m[1]))
    except ValueError:
        return None


def _iso_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat((value or "")[:10])
    except ValueError:
        return None


def _clean_text(node) -> str:
    return re.sub(r"\s+", " ", unescape(node.text(separator=" "))).strip() if node else ""


def _drop_params(url: str, *names: str) -> str:
    """A stable key: the same notice is linked with a category or tracking parameter."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in names and not k.startswith("utm_")]
    return urlunsplit(parts._replace(query=urlencode(query), fragment=""))


def _notice(url: str, title: str, posted, until, agenda: str | None = None,
            documents: tuple[Document, ...] = ()) -> Notice:
    return Notice(key=url, iri=None, url=url, title=title, posted=posted, relevant_until=until,
                  ref_number=None, agendas=(agenda,) if agenda else (), documents=documents)


# --- Galileo ---------------------------------------------------------------------------------

def _galileo_agenda(item) -> str | None:
    """The item's own category label, else the heading of the category block it sits in."""
    if label := _clean_text(item.css_first(".official-desk__category-value")):
        return label
    node = item.parent
    while node is not None and node.tag != "body":
        cls = node.attributes.get("class") or ""
        if "category" in cls.split() or "official-desk__category-item" in cls:
            return _clean_text(node.css_first(".category-name, .official-desk__header")) or None
        node = node.parent
    return None


def galileo_full_list(url: str) -> str:
    """Newer Galileo boards open on "the 5 newest"; the full list is at -/aktualni/."""
    if "/-/" in url:
        return url
    return url.split("?")[0].rstrip("/") + "/-/aktualni/"


def parse_galileo(html: str, base: str) -> Board:
    """Both generations: `.official-desk-list .item` and `.official-desk__item`."""
    tree = LexborHTMLParser(html)
    notices: dict[str, Notice] = {}
    for item in tree.css(".official-desk-list .item, .official-desk__item"):
        link = item.css_first("a.item-href, a.official-desk__body-heading, .item-heading a")
        if not link or not link.attributes.get("href"):
            continue
        url = _drop_params(urljoin(base, link.attributes["href"]), "kshow")
        dates = [_clean_text(d) for d in item.css(
            ".item-date-from, .official-desk__date--from, .item-date-to,"
            " .official-desk__date--to")]
        posted = next((czech_date(d) for d in dates if "sejm" not in d.lower()
                       and czech_date(d)), None)
        until = next((czech_date(d) for d in dates if "sejm" in d.lower()), None)
        if until is None:
            until = czech_date(_clean_text(item.css_first(".official-desk__date--to")))
        notices.setdefault(url, _notice(url, _clean_text(link), posted, until,
                                        _galileo_agenda(item)))
    if not notices and "official-desk" not in html:
        raise NotABoard("no Galileo board markup")
    return Board(page_url=base, operator_ico=None, notices=list(notices.values()))


# --- vismo -----------------------------------------------------------------------------------

def vismo_by_date(html: str, url: str) -> str | None:
    """The URL of the same board ordered by date (the default groups it by category and
    shows only the first few notices of each)."""
    if m := re.search(r'name="(elparam-\d+)-type"', html):
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        if query.get(f"{m[1]}-type") != "2":
            query[f"{m[1]}-type"] = "2"
            return urlunsplit(parts._replace(query=urlencode(query)))
    return None


def vismo_pages(html: str, url: str) -> list[str]:
    pages = {}
    for href in re.findall(r'href="([^"]*elparam-\d+-page=(\d+)[^"]*)"', html):
        pages[int(href[1])] = urljoin(url, unescape(href[0]))
    return [pages[k] for k in sorted(pages) if k > 1][:MAX_PAGES - 1]


def parse_vismo(html: str, base: str) -> Board:
    tree = LexborHTMLParser(html)
    notices: dict[str, Notice] = {}
    for item in tree.css(".site_board__item"):
        link = item.css_first("a.site_board__link")
        if not link or not link.attributes.get("href"):
            continue
        url = urljoin(base, link.attributes["href"])
        title = _clean_text(item.css_first(".site_board__title")) or _clean_text(link)
        description = _clean_text(item.css_first(".site_board__description"))
        if description and description not in title:
            title = f"{title}: {description}"
        times = {("to" if "-to" in (t.parent.attributes.get("class") or "") else "from"):
                 _iso_date(t.attributes.get("datetime")) for t in item.css("time[datetime]")}
        folder = item.css_first(".site_board__folder__link")
        notices.setdefault(url, _notice(url, title[:500], times.get("from"), times.get("to"),
                                        _clean_text(folder) or None))
    if not notices and "site_board" not in html:
        raise NotABoard("no vismo board markup")
    return Board(page_url=base, operator_ico=None, notices=list(notices.values()))


# --- RSS / Atom ------------------------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str):
    return next((c for c in el if _local(c.tag) == name), None)


def parse_rss(content: bytes, base: str) -> Board:
    # feeds written by hand-made templates use HTML entities (&nbsp;) XML does not know
    content = _HTML_ENTITY.sub(
        lambda m: m[0] if m[1] in _XML_ENTITIES else unescape(m[0].decode()).encode(), content)
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as e:
        raise NotABoard(f"feed is not XML: {e}") from None
    items = [el for el in root.iter() if _local(el.tag) in ("item", "entry")]
    if _local(root.tag) not in ("rss", "feed", "RDF"):
        raise NotABoard("not an RSS or Atom feed")
    notices: dict[str, Notice] = {}
    for item in items:
        title_el = _child(item, "title")
        title = re.sub(r"\s+", " ", title_el.text or "").strip() if title_el is not None else ""
        link_el = _child(item, "link")
        link = None
        if link_el is not None:
            link = (link_el.text or "").strip() or link_el.attrib.get("href")
        guid = _child(item, "guid") if _child(item, "guid") is not None else _child(item, "id")
        key_url = (guid.text or "").strip() if guid is not None and guid.text else link
        if not (title and (link or key_url)):
            continue
        when = None
        for name in ("pubDate", "published", "updated", "date"):
            if (el := _child(item, name)) is not None and el.text:
                try:
                    when = parsedate_to_datetime(el.text.strip()).date()
                except (TypeError, ValueError):
                    when = _iso_date(el.text.strip())
                break
        docs = []
        for el in item:
            if _local(el.tag) == "enclosure" and el.attrib.get("url"):
                docs.append(el.attrib["url"])
            if _local(el.tag) == "link" and el.attrib.get("rel") == "enclosure":
                docs.append(el.attrib.get("href", ""))
            if _local(el.tag) in ("description", "summary", "content", "encoded") and el.text:
                docs += [u for u in _URL.findall(unescape(el.text)) if _FILE.search(u)]
        documents = tuple(Document(url=_drop_params(urljoin(base, u)), name=None)
                          for u in dict.fromkeys(d for d in docs if d))
        url = _drop_params(urljoin(base, link or key_url))
        key = _drop_params(urljoin(base, key_url or link))
        category = _child(item, "category")
        agenda = (category.text or category.attrib.get("term") or "").strip() if category is not None else ""
        notices.setdefault(key, Notice(key=key, iri=None, url=url, title=title[:500],
                                       posted=when, relevant_until=None, ref_number=None,
                                       agendas=(agenda,) if agenda else (),
                                       documents=documents))
    return Board(page_url=base, operator_ico=None, notices=list(notices.values()))


# --- detail pages ----------------------------------------------------------------------------

_CHROME = ("footer, header, nav, aside, [class*=footer], [id*=footer], [class*=cookie],"
           " [class*=menu], [id*=menu], [class*=breadcrumb], [class*=sidebar], [id*=sidebar],"
           " [class*=widget]")


def file_links(html: str, base: str, skip_chrome: bool = False) -> dict[str, str | None]:
    """url -> link text of every link to a file on the page; with skip_chrome, not those in
    the site's header, menus and footer (a privacy policy PDF on every page, say)."""
    out: dict[str, str | None] = {}
    tree = LexborHTMLParser(html)
    if skip_chrome:
        for node in tree.css(_CHROME):
            # Galileo puts "menu138" on <body>; never drop what holds the notice itself
            if node.tag not in ("html", "body", "main") and node.css_first("h1") is None:
                node.decompose()
    for a in tree.css("a[href]"):
        href = unescape(a.attributes.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "#")):
            continue
        url = urljoin(base, href)
        # Galileo titles every attachment link "Soubor ke stáhnutí: name, Typ: ..."
        if _FILE.search(url) or (a.attributes.get("title") or "").startswith("Soubor ke st"):
            out.setdefault(url, _clean_text(a) or None)
    return out


def detail_documents(html: str, base: str) -> tuple[Document, ...]:
    """Attachments of one notice: the file links of its page outside the site chrome."""
    return tuple(Document(url=u, name=name)
                 for u, name in file_links(html, base, skip_chrome=True).items())


def parse_web(fmt: str, content: bytes, base: str, encoding: str | None = None) -> Board:
    if fmt == "rss":
        return parse_rss(content, base)
    html = decode(content, encoding)
    if fmt == "generic":
        return parse_generic(html, base)
    if fmt in ("galileo", "galileo2"):
        return parse_galileo(html, base)
    if fmt == "vismo":
        return parse_vismo(html, base)
    raise NotABoard(f"unknown format {fmt}")


# --- any other board page ----------------------------------------------------------------------

_GENERIC_WORDS = re.compile(
    r"^(st[aá]hnout( soubor)?|download|pdf|docx?|v[ií]ce|detail|zobrazit|otev[rř][ií]t"
    r"|p[rř][ií]loh[ay]?|dokument|soubor|zde|odkaz|n[aá]hled|\d{4}|\W*)$", re.I)
_JUNK = re.compile(r"skip to|p[rř]ej[ií]t na|archi[vů]|registrace|hled[aá]n[ií]|rss|"
                   r"p[rř]ihl[aá]sit|cookies|tisk|mapa str[aá]nek|^dal[sš][ií]|^p[rř]edchoz", re.I)
_ROW_TAGS = ("li", "tr", "article", "dd", "p", "h2", "h3", "h4")
_PAGING = re.compile(r"[?&](page|strana|start|offset|p)=\d+|/strana-\d+|/page/\d+", re.I)


def _row(node):
    """The list item, table row or paragraph a link sits in: its notice's text."""
    hops, cur = 0, node.parent
    while cur is not None and hops < 6 and cur.tag not in ("body", "main"):
        if cur.tag in _ROW_TAGS or "item" in (cur.attributes.get("class") or ""):
            return cur
        cur, hops = cur.parent, hops + 1
    return node.parent


def parse_generic(html: str, base: str) -> Board:
    """A board page of unknown software: each file link, or link to a page under the
    board's address, with the text and Czech dates around it is a notice.

    Links in the site's header, menus, sidebars and footer are dropped first. A row's first
    date is taken as posted, a date after "sejm"/"do" as the take-down date."""
    tree = LexborHTMLParser(html)
    for node in tree.css(_CHROME):
        if node.tag not in ("html", "body", "main") and node.css_first("h1") is None:
            node.decompose()
    board_path = urlsplit(base).path.rstrip("/")
    notices: dict[int, dict] = {}  # by row
    for a in tree.css("a[href]"):
        href = unescape(a.attributes.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "#", "tel:")):
            continue
        url = urljoin(base, href).split("#")[0]
        parts = urlsplit(url)
        is_file = bool(_FILE.search(url))
        is_detail = (not is_file and parts.netloc == urlsplit(base).netloc and board_path
                     and parts.path.rstrip("/").startswith(board_path + "/")
                     and parts.path.rstrip("/") != board_path and not _PAGING.search(url))
        if not (is_file or is_detail):
            continue
        row = _row(a)
        entry = notices.setdefault(id(row.mem_id) if hasattr(row, "mem_id") else id(row),
                                   {"row": row, "detail": None, "files": {}, "texts": []})
        text = _clean_text(a)
        if is_file:
            entry["files"].setdefault(url, text or None)
        elif entry["detail"] is None:
            entry["detail"] = url
        if text and not _GENERIC_WORDS.match(text):
            entry["texts"].append(text)
    out: dict[str, Notice] = {}
    for entry in notices.values():
        row_text = _clean_text(entry["row"])
        title = entry["texts"][0] if entry["texts"] else _CZ_DATE.sub("", row_text).strip(" -–|:")
        title = re.sub(r"\s*\((?:pdf|docx?)[^)]*\)\s*$", "", title, flags=re.I)
        title = re.sub(r"\.(pdf|docx?|odt|rtf)$", "", title, flags=re.I).strip()
        if len(title) < 4 or _GENERIC_WORDS.match(title) or _JUNK.search(title[:40]):
            continue
        dates = list(_CZ_DATE.finditer(row_text))
        posted = until = None
        for i, m in enumerate(dates):
            d = czech_date(m[0])
            before = row_text[max(0, m.start() - 25):m.start()].lower()
            in_range = i > 0 and re.fullmatch(r"\s*[-–—]\s*",
                                              row_text[dates[i - 1].end():m.start()])
            if ("sejm" in before or " do" in before or in_range) and until is None:
                until = d
            elif posted is None:
                posted = d
        # "Návrh rozpočtu 27.11.2026 – 31.12.2026": the dates are not part of the title
        title = re.sub(r"\s*\d{1,2}\.\s*\d{1,2}\.\s*\d{4}(\s*[-–—]\s*\d{1,2}\.\s*\d{1,2}\."
                       r"\s*\d{4})?\s*$", "", title).strip(" -–|:") or title
        key = entry["detail"] or next(iter(entry["files"]))
        docs = tuple(Document(url=u, name=n) for u, n in entry["files"].items())
        out.setdefault(key, Notice(key=key, iri=None, url=key, title=title[:500], posted=posted,
                                   relevant_until=until, ref_number=None, documents=docs))
    if not out:
        raise NotABoard("no notices recognised on the page")
    return Board(page_url=base, operator_ico=None, notices=list(out.values()))


def looks_like_board(board: Board) -> bool:
    """Most notices of a real board carry a date or an attachment; a page of category links
    or a menu does not."""
    n = len(board.notices)
    if n == 0:
        return False
    marked = sum(1 for x in board.notices if x.posted or x.documents)
    return marked >= max(1, n * 0.5)


def category_links(board: Board) -> list[str]:
    """Undated links without attachments: on an index page, its categories."""
    return [x.url for x in board.notices if not x.posted and not x.documents][:30]


def decode(content: bytes, header_encoding: str | None) -> str:
    """Many municipal sites are windows-1250 and say so only in a <meta> tag."""
    m = re.search(rb"""<meta[^>]+charset=["']?([\w-]+)""", content[:4000], re.I)
    for enc in (m.group(1).decode() if m else None, header_encoding, "utf-8"):
        if enc:
            try:
                return content.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
    return content.decode("utf-8", errors="replace")
