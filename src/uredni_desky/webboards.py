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

import dataclasses
import json
import re
import unicodedata
from datetime import date
from email.utils import parsedate_to_datetime
from html import escape, unescape
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from selectolax.lexbor import LexborHTMLParser

from .ofn import Board, Document, NotABoard, Notice

WEB_FORMATS = ("galileo", "galileo2", "vismo", "rss", "generic")
NEEDS_DETAIL = ("galileo", "galileo2", "vismo")  # list pages without attachments
# RSS items name their attachments on some sites only; the others get their detail page too
MAX_PAGES = 20

_CZ_DATE = re.compile(r"(?<![\d.])(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4}|(?:1[5-9]|[23]\d)(?![\d.]))")  # "14.12.26" too
_FILE = re.compile(
    r"\.(pdf|docx?|odt|rtf|xlsx?|ods|zip|jpe?g|png|tiff?)(?:$|[?#&])"
    r"|e_download\.php|download\.php|File\.ashx\?|[?&]soubor=\d|soubor(_\d+)?\.php\?|[?&]task=download|/file/\d|/file\?id=|(?<![a-z])files?\.php\?|/download/|getfile|/priloh",
    re.I)
_URL = re.compile(r"https?://[^\s<>\"']+")
# a profile on a social network is never a notice's attachment ("profile.php?id=" on facebook)
_SOCIAL = re.compile(r"(^|\.)(facebook|fb|instagram|twitter|x|youtube|youtu|linkedin|tiktok)"
                     r"\.(com|be|me)$", re.I)


def is_social(url: str) -> bool:
    return bool(_SOCIAL.search(urlsplit(url).netloc.split(":")[0]))
_HTML_ENTITY = re.compile(rb"&([A-Za-z][A-Za-z0-9]*);")
_XML_ENTITIES = {b"amp", b"lt", b"gt", b"quot", b"apos"}


def czech_date(text: str | None) -> date | None:
    if not text or not (m := _CZ_DATE.search(text)):
        return None
    try:
        year = int(m[3])
        return date(year + 2000 if year < 100 else year, int(m[2]), int(m[1]))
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


_GUARD_LINK = re.compile(r'href="([^"]*[?&](?:amp;)?xpr=1[^"]*)"')


def vismo_unlock(content: bytes, url: str) -> str | None:
    """Older vismo sites answer scripts with a short page asking to click through ("chránit web
    před nadměrným automatizovaným přístupem"): the URL of that link, which the site serves
    when asked with the page as referer. We read each board once a day, one request at a
    time, which is not the excessive access the page guards against."""
    if len(content) > 3000 or b"automatizovan" not in content:
        return None
    m = _GUARD_LINK.search(content.decode("utf-8", errors="replace"))
    return urljoin(url, unescape(m[1])) if m else None


def vismo_pages(html: str, url: str) -> list[str]:
    """Further pages of a vismo board (newer: elparam-NN-page, older: stranka)."""
    pages = {}
    for href in re.findall(
            r'href="([^"]*(?:elparam-\d+-page|[?&](?:amp;)?stranka)=(\d+)[^"]*)"', html):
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
    # older vismo: li.urd-line rows, or rows of table.seznam, under h3/h4.ud folder headings
    agenda = None
    for node in tree.css("h3.ud, h4.ud, li.urd-line, table.seznam tbody tr"):
        if node.tag in ("h3", "h4"):
            text = _clean_text(node)
            agenda = None if text.lower().startswith("stav ke dni") else text or None
            continue
        if node.tag == "li":
            link = node.css_first(".urd-left a[href]")
            posted = czech_date(_clean_text(node.css_first(".urd-from")))
            until = czech_date(_clean_text(node.css_first(".urd-to")))
        else:
            cells = node.css("td")
            link = next((a for td in cells[2:3] for a in td.css("a[href]")), None)
            posted, until = (czech_date(_clean_text(td)) for td in (cells + [None, None])[:2])
        if not link:
            continue
        url = urljoin(base, link.attributes["href"])
        title = _clean_text(link)
        docs = (Document(url=url, name=title),) if _FILE.search(url) else ()
        notices.setdefault(url, _notice(url, title[:500], posted, until, agenda, docs))
    old_vismo = 'class="ud' in html and "zobraz_dok.asp" in html  # an empty older board
    if not notices and "site_board" not in html and not old_vismo:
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
           " [class*=widget], [class*=moduletable]")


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
        if is_social(url):
            continue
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
    r"^(st[aá]hnout( soubor)?|download|pdf|docx?|v[ií]ce( informac[ií])?|[cč][ií]st d[aá]l|cel[yý] [cč]l[aá]nek|detail|zobrazit|otev[rř][ií]t"
    r"|p[rř][ií]loh[ay]?|dokument|soubor|zde|odkaz|n[aá]hled|\d{4}|\W*"
    r"|(soubor ke sta[žz]en[ií]\W*)?(pdf|docx?|odt|rtf|xlsx?|ods|zip)\W*[\d.,]+\s*[kmg]?i?b)$", re.I)  # "PDF [3,26 MB]"
# what a link says instead of a title: "Zobrazit kalendář >>", "Zobrazit více", "Číst dál »"
_LINK_LABEL = re.compile(
    r"^(zobraz\w*|v[ií]ce|[cč][ií]st\w*|cel[yý]|detail\w*|st[aá]hn\w*|ke sta[zž]en[ií]|zde"
    r"|klikn\w*|pokra[cč]\w*|otev[rř]\w*|prohl[eé]dn\w*|n[aá]hled|pdf|docx?|xlsx?|zip|odt|rtf|download)\b[^.:]{0,30}$"
    r"|(>>|»|→|›)\s*$", re.I)


# a field's name and value as a link ("Datum zveřejnění: 19.12.2025"): no title either
_FIELD_LABEL = re.compile(r"^(datum|vyv[eě][sš]eno|sejmuto|zve[rř]ejn[eě]no|platnost)\b"
                          r"[^.]{0,25}(:|$)", re.I)


def is_label(text: str) -> bool:
    text = text.strip("[]() ")
    return bool(_GENERIC_WORDS.match(text) or _LINK_LABEL.search(text)
                or _FIELD_LABEL.search(text))


# a date the row says the notice was put up on ("Vyvěšeno: 7.12.2026", "vyvěšení dne")
_POSTED_LABEL = re.compile(r"vyv[eě][sš]\w*|zve[rř]ejn[eě]n\w*|publikov[aá]n\w*", re.I)
# a link to a file whose address does not say so: "Stáhnout soubor: PDF [3 MB] - name"
_FILE_TITLE = re.compile(r"^(st[aá]hnout soubor|soubor ke st)", re.I)
_JUNK = re.compile(r"ochran\w* osobn|gdpr|prohl[aá][sš]en[ií] o p[rř][ií]stupnosti|"
                   r"ochrana-osobnich|prohlaseni-o-ochrane|skip to|p[rř]ej[ií]t na|archi[vů]|registrace|hled[aá]n[ií]|rss|"
                   r"p[rř]ihl[aá]sit|cookies|tisk|mapa str[aá]nek|^dal[sš][ií]|^p[rř]edchoz|"
                   r"po[cč]as[ií]|p[rř]edpov[eě][dď]", re.I)
_UNTIL = re.compile(r"(sejm\w*|\bdo)\W*$", re.I)  # "sejmuto:", "vyvěšeno do"
_ROW_TAGS = ("li", "tr", "article", "dd", "p", "h2", "h3", "h4")
_PAGING = re.compile(r"[?&](page|strana|start|offset|p)=\d+|/strana-\d+|/page/\d+", re.I)


# "Úřední deska aktuálně neobsahuje žádné dokumenty": a board, empty today
_EMPTY_BOARD = re.compile(r"(deska|desce)[^.]{0,40}(neobsahuje|nejsou)[^.]{0,30}zadn|"
                          r"zadne (dokumenty|zaznamy|vyvesene)|nebyly nalezeny zadne", re.I)
_HOSTED_NOTICE = re.compile(r"ginis\.cloud/.*[?&]id=|/eud/|urednideska\.|e-obec\.cz|alis\.cz", re.I)
_LIGHT_CHROME = "footer, nav, [class*=cookie], [id*=cookie], [class*=breadcrumb]"


def _strip(tree, selector: str) -> None:
    for node in tree.css(selector):
        # Galileo puts "menu138" on <body>; never drop what holds the page's content
        if node.tag not in ("html", "body", "main") and node.css_first("h1") is None:
            node.decompose()


_ITEM_CLASS = re.compile(r"(^|[\s_-])(item|card|post|entry|record|zaznam|notice|report)([\s_-]|$)"
                         r"|panel-", re.I)


def _row(node, owns, base_url=""):
    """The list item, table row or paragraph a link sits in: its notice's text. When that
    holds no date (a list of files under the notice's heading), the nearest enclosing block
    that does and holds no other notice's link. In a layout of plain <div>s, the largest
    block around the link that holds no other notice's link."""
    first, hops, cur, group = None, 0, node.parent, set()
    # a date in the link's own text ("Pozvánka … dne 21.12.2026") does not date its row
    own_dates = len(_CZ_DATE.findall(node.text()))
    while cur is not None and hops < 8 and cur.tag not in ("body", "main"):
        candidate = cur.tag in _ROW_TAGS or _ITEM_CLASS.search(cur.attributes.get("class") or "")
        if candidate or first is not None:
            n = len(_CZ_DATE.findall(cur.text()))
            if n > 4:  # a layout table or list holding them all
                break
            if first is not None and not owns(cur, group):
                return first
            if first is None:
                first = cur
                # the other files of the list it sits in belong to the same notice
                group = {urljoin(base_url, unescape(x.attributes.get("href") or "")).split("#")[0]
                         for x in (cur.parent.css("a[href]") if cur.tag == "li" and cur.parent else [])}
            if n > own_dates or (n and cur.tag in ("li", "tr")):  # a list's row is its row
                return cur
        cur, hops = cur.parent, hops + 1
    if first is not None:
        return first
    best, cur = node.parent, node.parent
    for _ in range(6):
        cur = cur.parent
        if cur is None or cur.tag in ("body", "main") or not owns(cur):
            break
        best = cur
    return best


def _data_documents(html: str) -> str:
    """Files listed in a data attribute for a modal ("url^name|url^name"), as links."""
    def links(m):
        parts = (p.partition("^") for p in unescape(m[1]).split("|"))
        return "".join(f'<a href="{escape(u)}" title="{escape(n or u)}">příloha</a> '
                       for u, _, n in parts if u) + m[0]
    return re.sub(r'<a\b[^>]*\bdata-documents="([^"]+)"[^>]*>', links, html)


def _datatable_rows(html: str) -> str:
    """Boards that ship their table as JSON for a script ({"title": {"display": "<a ...>"},
    "published": {"display": "4.11.2025"}, "files": "<a ...>"}), as HTML rows."""
    rows = []
    for m in re.finditer(r'\[\s*\{\s*"title"\s*:\s*\{\s*"display"', html):
        try:
            items, _ = json.JSONDecoder().raw_decode(html[m.start():])
        except ValueError:
            continue
        for it in items if isinstance(items, list) else ():
            if not isinstance(it, dict):
                continue

            def show(key, it=it):
                v = it.get(key)
                v = (v.get("display") if isinstance(v, dict) else v) or ""
                # JSON.parse('…') in a script: the HTML's quotes stay escaped once more
                return str(v).replace('\\"', '"')

            rows.append(f"<tr><td>{show('title')}</td><td>{show('published')}</td>"
                        f"<td>sejmuto {show('taken_off')}</td><td>{show('files')}</td></tr>")
    return f"<table>{''.join(rows)}</table>" if rows else ""


def _merge_into_pages(out: dict[str, Notice], rows: dict, files: set[str], base: str) -> None:
    """A file listed as a notice of its own whose block also holds exactly one notice page
    (an accordion: the notice's heading links its page, the body its PDF) is that notice's
    attachment, not a second notice."""
    pages = {k for k in out if k not in files}
    rows = dict(rows)
    if not pages:
        return
    for key in [k for k in out if k in files]:
        node, hops = rows.get(key), 0
        # a list or table holds notices side by side: never climb into it
        while node is not None and hops < 6 and node.tag not in (
                "body", "main", "html", "ul", "ol", "dl", "table", "tbody"):
            urls = {urljoin(base, unescape(a.attributes.get("href") or "")).split("#")[0]
                    for a in node.css("a[href]")}
            own_files = {d.url for d in out[key].documents} | {key}
            # the block may hold a few more of the notice's files, never a list of notices
            others = (urls & set(out)) - pages - own_files
            if len(others) > 3 or len(_CZ_DATE.findall(node.text())) > 4:
                break
            inside = urls & pages
            if len(inside) > 1:
                break
            if inside:
                page = inside.pop()
                prev, item = out[page], out.pop(key)
                dates = [d for d in (prev.posted, item.posted) if d]
                out[page] = dataclasses.replace(
                    prev, posted=min(dates) if dates else None,
                    relevant_until=prev.relevant_until or item.relevant_until,
                    documents=prev.documents + tuple(d for d in item.documents
                                                     if d not in prev.documents))
                break
            node, hops = node.parent, hops + 1


def parse_generic(html: str, base: str) -> Board:
    """A board page of unknown software: each file link, or link to a page under the
    board's address, with the text and Czech dates around it is a notice; a link to another
    page of the site counts too when its row is dated.

    Links in the site's header, menus, sidebars and footer are dropped first (when that leaves
    nothing, as on page builders that call every block a widget, only the footer and
    navigation are). A row's first date is taken as posted, a date after "sejm"/"do" as the
    take-down date."""
    html = _data_documents(html)
    if extra := _datatable_rows(html):
        html = html.replace("</body>", extra + "</body>") if "</body>" in html else html + extra
    board = None
    for chrome in (_CHROME, _LIGHT_CHROME):
        try:
            board = _parse_generic(html, base, chrome)
        except NotABoard:
            continue
        if looks_like_board(board):
            return board
    if board is None:
        raise NotABoard("no notices recognised on the page")
    return board


def _parse_generic(html: str, base: str, chrome: str) -> Board:
    tree = LexborHTMLParser(html)
    _strip(tree, chrome)
    host = urlsplit(base).netloc
    board_path = urlsplit(base).path.rstrip("/")
    base_query = urlsplit(base).query
    links = []  # (a, url, kind)
    for a in tree.css("a[href]"):
        href = unescape(a.attributes.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "#", "tel:")):
            continue
        url = urljoin(base, href).split("#")[0]
        if is_social(url):
            continue
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        if _FILE.search(url) or _FILE_TITLE.match(a.attributes.get("title") or ""):
            kind = "file"
        elif parts.netloc != host and board_path and _HOSTED_NOTICE.search(url):
            kind = "loose"  # a notice kept by a hosted board (GINIS cloud), if its row is dated
        elif parts.netloc != host or _PAGING.search(url) or path == "" or (
                path == board_path and (not parts.query or parts.query == base_query)):
            continue
        elif path == board_path:
            kind = "loose"  # ?id=…: a notice of this page when its row is dated
        elif board_path and path.startswith(board_path + "/"):
            kind = "detail"
        elif board_path:
            kind = "loose"  # another page of the site: a notice only if its row is dated
        else:
            continue  # on a home page those are the news
        links.append((a, url, kind))
    pages = {url for _, url, kind in links if kind != "file"}
    files = {url for _, url, kind in links if kind == "file"}

    def owns(url):
        own = pages | files if url in files else pages

        def check(node, group=frozenset()):
            return len(_CZ_DATE.findall(node.text())) <= 4 and all(
                u == url or u not in own or (u in files and u in group)
                       for u in (urljoin(base, unescape(x.attributes.get("href") or ""))
                                 .split("#")[0] for x in node.css("a[href]")))
        return check

    notices: dict[int, dict] = {}  # by row
    rows: dict[str, object] = {}  # notice key -> its row
    for a, url, kind in links:
        row = _row(a, owns(url), base)
        entry = notices.setdefault(row.mem_id, {"row": row, "detail": None, "loose": None,
                                                "detail_len": 0, "loose_len": 0, "files": {}, "texts": [], "loose_texts": []})
        text = _clean_text(a)
        if kind == "file":
            named = text if text and not is_label(text) else None
            hint = re.sub(r"^st[aá]hnout soubor:\s*(.*?\]\s*-\s*)?", "",
                          a.attributes.get("title") or "", flags=re.I).strip()
            entry["files"].setdefault(url, named or hint or text or None)
        elif entry[kind] is None or len(text) > entry[kind + "_len"]:
            # of a row's links to pages, the notice's is the one with the longest text (not
            # the file number's)
            entry[kind], entry[kind + "_len"], entry[kind + "_text"] = url, len(text), text
        if text and not is_label(text):
            entry["loose_texts" if kind == "loose" else "texts"].append(text)
    out: dict[str, Notice] = {}
    for entry in notices.values():
        if not (entry["files"] or entry["detail"] or entry["loose"]):
            continue
        row_text = _clean_text(entry["row"])
        texts = entry["texts"] or entry["loose_texts"]
        chosen = entry.get("detail_text") or entry.get("loose_text")
        if chosen and not is_label(chosen):
            texts = [chosen]
        if not texts and (h := entry["row"].css_first("h2, h3, h4, h5")):  # a block's heading
            texts = [t for t in [_clean_text(h)] if t]
        if not texts and entry["row"].tag == "tr":  # a table: the first cell of text
            texts = [t for td in entry["row"].css("td")
                     if (t := _clean_text(td)) and not _CZ_DATE.fullmatch(t)][:1]
        if texts:
            title = texts[0]
        else:  # the row's own text, without its "Zobrazit více" links
            title = row_text
            for a in entry["row"].css("a[href]"):
                if (t := _clean_text(a)) and is_label(t):
                    title = title.replace(t, " ")
            title = re.sub(r"\s+", " ", _CZ_DATE.sub("", title)).strip(" -–|:")
        title_raw = title
        title = re.sub(r"^(n[aá]zev( dokumentu)?|p[rř]edm[eě]t)\s*:\s*", "", title, flags=re.I)
        title = re.sub(r"\s+(zobrazit|[cč][ií]st d[aá]l|v[ií]ce)\b[^.]{0,20}$", "", title,
                       flags=re.I)  # "… Zobrazit detail"
        title = re.sub(r"\s*[(\[]\s*(?:pdf|docx?|xlsx?|odt|rtf|zip)\b[^)\]]*[)\]]?\s*$", "", title,
                       flags=re.I)  # "(PDF 56 kB)", "[ PDF , 724 kB ]"
        title = re.sub(r"\.(pdf|docx?|odt|rtf)$", "", title, flags=re.I).strip()
        if len(title) < 4 or is_label(title) or _JUNK.search(title[:40]):
            continue
        # a date in the title is what the notice is about (a meeting on 21.12.), not when it
        # was put up: read the row's dates without it, unless it holds no other
        date_text = row_text
        for t in {title_raw, *entry["texts"], *entry["loose_texts"]}:
            if t and _CZ_DATE.search(t):
                date_text = date_text.replace(t, " ")
        in_title = [czech_date(m[0]) for m in _CZ_DATE.finditer(title_raw)]
        if not _CZ_DATE.search(date_text):
            date_text = row_text
        dates = list(_CZ_DATE.finditer(date_text))
        posted = until = labelled = None
        for i, m in enumerate(dates):
            d = czech_date(m[0])
            before = date_text[max(0, m.start() - 25):m.start()].lower()
            in_range = i > 0 and re.fullmatch(r"\s*[-–—]\s*",
                                              date_text[dates[i - 1].end():m.start()])
            if (_UNTIL.search(before) or in_range) and until is None:
                until = d
            elif labelled is None and _POSTED_LABEL.search(before[-15:]):
                labelled = d
            elif posted is None:
                posted = d
        posted = labelled or posted or (in_title[0] if in_title else None)
        if entry["row"].tag == "tr":  # cells holding only a date: posted, then take-down
            cells = [czech_date(t) for td in entry["row"].css("td")
                     if _CZ_DATE.fullmatch(t := _clean_text(td))]
            if cells:
                posted, until = cells[0], cells[1] if len(cells) > 1 else until
        if not (entry["files"] or entry["detail"]) and (
                posted is None or entry["row"].tag in ("body", "html", "main")
                or len(dates) > 4):
            continue  # an undated link to another page: navigation, not a notice
        # "Návrh rozpočtu 27.11.2026 – 31.12.2026": the dates are not part of the title
        # ("Pozvánka na zasedání dne 21.12.2026" keeps the meeting's date)
        if (m := re.search(r"\s*(\d{1,2}\.\s*\d{1,2}\.\s*\d{4})(\s*[-–—]\s*\d{1,2}\.\s*\d{1,2}\."
                           r"\s*\d{4})?\s*$", title)) and (m[2] or czech_date(m[1]) in (posted, until)):
            title = title[:m.start()].strip(" -–|:") or title
        key = entry["detail"] or (entry["loose"] if not entry["files"] or entry["texts"] == []
                                  and entry["loose"] else None) or next(iter(entry["files"]))
        docs = tuple(Document(url=u, name=n) for u, n in entry["files"].items())
        if key in out:  # the same notice linked from two blocks (an icon, then its title)
            prev = out[key]
            out[key] = dataclasses.replace(
                prev, title=max(prev.title, title[:500], key=len),
                posted=prev.posted or posted, relevant_until=prev.relevant_until or until,
                documents=prev.documents + tuple(d for d in docs if d not in prev.documents))
            continue
        out[key] = Notice(key=key, iri=None, url=key, title=title[:500], posted=posted,
                          relevant_until=until, ref_number=None, documents=docs)
        rows[key] = entry["row"]
    _merge_into_pages(out, rows, files, base)
    if not out:
        if _EMPTY_BOARD.search(_fold_cz(tree.body.text() if tree.body else "")):
            return Board(page_url=base, operator_ico=None, notices=[])
        raise NotABoard("no notices recognised on the page")
    return Board(page_url=base, operator_ico=None, notices=list(out.values()))


_NOT_BOARD_FRAME = re.compile(r"google|mapy|map\.php|mapa\.php|meteo|pocasi|weather|youtube|"
                              r"facebook|clock|calendar|kalendar|widget|chatbot|advbox|"
                              r"^about:|^data:", re.I)


def iframe_links(html: str, base: str) -> list[str]:
    """Frames that may hold the board (a hosted board embedded in the site's page)."""
    tree = LexborHTMLParser(html)
    out = []
    for f in tree.css("iframe[src]"):
        src = re.sub(r"\s+", "", f.attributes.get("src") or "")
        if src and not _NOT_BOARD_FRAME.search(src):
            out.append(urljoin(base, src))
    return out[:3]


def looks_like_board(board: Board) -> bool:
    """Most notices of a real board carry a date or an attachment; a page of category links
    or a menu does not."""
    n = len(board.notices)
    if n < 2:  # one dated link is as likely a stray news item as a board
        return False
    marked = sum(1 for x in board.notices if x.posted or x.documents)
    return marked >= max(1, n * 0.5)


def looks_official(boards: list[Board]) -> bool:
    """Most titles name what boards post (oznámení, vyhláška, rozpočet, …), not news."""
    titles = [n.title for b in boards for n in b.notices]
    return bool(titles) and sum(1 for t in titles if _BOARD_SECTION.search(_fold_cz(t))) >= (
        len(titles) / 2)


def category_links(board: Board) -> list[str]:
    """Undated links without attachments: on an index page, its categories."""
    return [x.url for x in board.notices if not x.posted and not x.documents][:30]


# what a board's sections are called (Oznámení, Vyhlášky, Rozpočet, Usnesení, Záměry, …)
_BOARD_SECTION = re.compile(
    r"oznam|vyhlas|rozpo|usnes|zastupitel|verejn|desk|dokument|urad|zamer|smlouv|narizen|"
    r"opatren|rizeni|stavebn|volb|ostatni|jinych|dso|svazek|mikroregion|finan|hospodar|"
    r"zakazk|draz|exekuc|pozvank|zapis|ozv|poplat|uzemn|aktualni", re.I)


def _fold_cz(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower())
                   if not unicodedata.combining(c))


def agovernment_parts(html: str, url: str) -> str | None:
    """aGovernment sites load a page's content by script from /user/gen/incl/urad/<page>.php:
    its address."""
    if "ajax-ou_new" not in html:
        return None
    parts = urlsplit(url)
    page = parts.path.rstrip("/").rsplit("/", 1)[-1]
    return urlunsplit(parts._replace(path=f"/user/gen/incl/urad/{page}.php", query=""))


def agovernment_list(fragment: str, url: str) -> str | None:
    """The board's full list (search-all.php?rsvelikost=tableinline…), linked from its
    content fragment."""
    if m := re.search(r'href="([^"]*search-all\.php\?[^"]*rsvelikost=tableinline[^"]*)"',
                      fragment):
        root = urlunsplit(urlsplit(url)._replace(path="/", query="", fragment=""))
        return urljoin(root, unescape(m[1]))  # the site's <base> is its root
    return None


def content_links(html: str, base: str) -> list[str]:
    """Links in the page's content (outside menus and footer) to the board's sections: on a
    board that lists only its categories, the categories. None from a site's home page."""
    board_path = urlsplit(base).path.rstrip("/")
    if not board_path:
        return []
    tree = LexborHTMLParser(html)
    _strip(tree, _CHROME)
    host, out = urlsplit(base).netloc, []
    for a in tree.css("a[href]"):
        href = unescape(a.attributes.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "#", "tel:")):
            continue
        url = urljoin(base, href).split("#")[0]
        text = _clean_text(a)
        if (urlsplit(url).netloc == host and url.rstrip("/") != base.rstrip("/")
                and not _FILE.search(url) and not _PAGING.search(url)
                and 2 <= len(text) <= 60 and not _JUNK.search(text)
                and (_BOARD_SECTION.search(_fold_cz(text))
                     or (board_path and urlsplit(url).path.startswith(board_path + "/")))):
            out.append(url)
    return list(dict.fromkeys(out))[:15]


def sub_links(html: str, base: str) -> list[str]:
    """Pages under the board's address linked anywhere on it, menus included ("Aktuální
    úřední deska" under "Úřední deska"); current ones first, archives left out."""
    board_path = urlsplit(base).path.rstrip("/")
    if not board_path:
        return []
    host, out = urlsplit(base).netloc, []
    for href in re.findall(r'href="([^"]+)"', html):
        url = urljoin(base, unescape(href)).split("#")[0]
        parts = urlsplit(url)
        if (parts.netloc == host and parts.path.rstrip("/").startswith(board_path + "/")
                and not _FILE.search(url) and not re.search(r"archiv", url, re.I)):
            out.append(url)
    out = list(dict.fromkeys(out))
    return sorted(out, key=lambda u: "aktu" not in u.lower())[:10]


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
