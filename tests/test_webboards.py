from datetime import date

import pytest

from uredni_desky.discover import _board_feed, board_links, platform
from uredni_desky.ofn import NotABoard
from uredni_desky.store import Store
from uredni_desky.webboards import (
    czech_date,
    detail_documents,
    galileo_full_list,
    parse_galileo,
    parse_rss,
    parse_vismo,
    vismo_by_date,
    vismo_pages,
)

GALILEO = """<html><body class="body_uredni_deska menu138">
<ul class="menu"><li class="item"><a href="/obec/historie/">Historie</a></li></ul>
<div class="official-desk-list"><div class="category card">
 <h2 class="category-name"><button>Rozpočet a hospodaření</button></h2>
 <div class="item"><div class="item-heading">
  <a class="item-href" href="/urad/uredni-deska/navrh-rozpoctu-1447.html?kshow=15">Návrh rozpočtu</a>
 </div><div class="item-data">
  <span class="item-date item-date-from">Vyvěšeno: 26. 11. 2026</span>
  <span class="item-date item-date-to">Datum sejmutí: 31. 3. 2027</span>
 </div></div>
</div></div>
<footer><a href="/files/gdpr.pdf">Ochrana osobních údajů</a></footer>
</body></html>"""

GALILEO2_FLAT = """<div class="official-desk__body">
 <div class="official-desk__item"><h3>
  <a class="official-desk__body-heading" href="/urad/uredni-deska/jednaci-rad-420.html">Jednací řád</a>
 </h3><div class="official-desk__data">
  <div class="official-desk__date official-desk__date--from">
   <span class="official-desk__date-value">5. 12. 2018</span></div>
 </div></div>
</div>
<ul><li class="item"><a href="/obec/">Obec</a></li></ul>"""

VISMO = """<select name="elparam-53-type"><option value="1">rubrik</option></select>
<ul><li class="site_board__item">
 <div class="site_board__container">
  <a href="/svazek-pocidlinsko-2" class="site_board__link"><h4 class="site_board__title">Svazek</h4></a>
  <p class="site_board__description">Schválený rozpočet 2027</p>
  <span class="site_board__folder">Rubrika: <a class="site_board__folder__link">Dokumenty jiných úřadů</a></span>
 </div>
 <div class="site_board__container -dates">
  <span class="site_board__date -from">od <time datetime="2026-12-15">15. 12. 2026</time></span>
  <span class="site_board__date -to">do <time datetime="2027-12-31">31. 12. 2027</time></span>
 </div></li></ul>
<a href="https://obec.cz/uredni-deska?elparam-53-type=2&amp;elparam-53-page=2">2</a>"""

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Úřední deska</title>
 <item><title>Zasedání&nbsp;zastupitelstva</title>
  <link>https://www.vrato.cz/uredni-deska?id=429&amp;utm_source=rss&amp;action=detail</link>
  <description>Přílohy: https://www.vrato.cz/file.php?oid=14176495&amp;utm_source=rss</description>
  <guid>https://www.vrato.cz/uredni-deska?id=429&amp;action=detail</guid>
  <pubDate>Sat, 12 Dec 2026 00:00:00 +0100</pubDate></item>
</channel></rss>""".encode()


def test_czech_date():
    assert czech_date("Vyvěšeno: 2. 9. 2026") == date(2026, 9, 2)
    assert czech_date("bez data") is None


def test_galileo_categories_dates_and_stable_key():
    board = parse_galileo(GALILEO, "https://obec.cz/urad/uredni-deska/")
    [n] = board.notices
    assert n.key == "https://obec.cz/urad/uredni-deska/navrh-rozpoctu-1447.html"  # no ?kshow
    assert (n.posted, n.relevant_until) == (date(2026, 11, 26), date(2027, 3, 31))
    assert n.agendas == ("Rozpočet a hospodaření",)


def test_galileo_without_categories_ignores_site_menu():
    board = parse_galileo(GALILEO2_FLAT, "https://obec.cz/urad/uredni-deska/")
    assert [n.title for n in board.notices] == ["Jednací řád"]
    assert board.notices[0].posted == date(2018, 12, 5)


def test_galileo2_item_category_and_full_list():
    html = """<div class="official-desk"><h2>Nejnovější záznamy</h2>
     <div class="official-desk__item"><h3><a class="official-desk__body-heading"
      href="/urad/uredni-deska/rozpocet-6268.html">Rozpočet svazku</a></h3>
      <div class="official-desk__data"><div class="official-desk__date official-desk__date--from">
       <span class="official-desk__date-value">11. 12. 2026</span></div>
       <div class="official-desk__category"><span class="official-desk__category-value">
        Informace z jiných úřadů</span></div></div></div></div>"""
    [n] = parse_galileo(html, "https://obec.cz/urad/uredni-deska/").notices
    assert n.agendas == ("Informace z jiných úřadů",) and n.posted == date(2026, 12, 11)
    assert galileo_full_list("https://obec.cz/urad/uredni-deska/") == (
        "https://obec.cz/urad/uredni-deska/-/aktualni/")
    assert galileo_full_list("https://obec.cz/ud/-/aktualni/") == "https://obec.cz/ud/-/aktualni/"


def test_galileo_rejects_other_pages():
    with pytest.raises(NotABoard):
        parse_galileo("<html><p>Stránka nenalezena</p></html>", "https://obec.cz/")


def test_vismo_list_date_order_and_pages():
    url = "https://obec.cz/uredni-deska"
    [n] = parse_vismo(VISMO, url).notices
    assert n.title == "Svazek: Schválený rozpočet 2027"
    assert (n.posted, n.relevant_until) == (date(2026, 12, 15), date(2027, 12, 31))
    assert n.agendas == ("Dokumenty jiných úřadů",)
    assert vismo_by_date(VISMO, url) == url + "?elparam-53-type=2"
    assert vismo_pages(VISMO, url) == [url + "?elparam-53-type=2&elparam-53-page=2"]


def test_rss_with_html_entities_and_attachments_in_description():
    [n] = parse_rss(RSS, "https://www.vrato.cz/uredni-deska").notices
    assert n.title == "Zasedání zastupitelstva"
    assert n.key == "https://www.vrato.cz/uredni-deska?id=429&action=detail"
    assert n.posted == date(2026, 12, 12)
    assert [d.url for d in n.documents] == ["https://www.vrato.cz/file.php?oid=14176495"]


def test_detail_documents_skip_site_chrome():
    detail = GALILEO.replace(
        "</footer>", "</footer><div class='content'><a href='/e_download.php?file=/data/x.pdf'"
        " title='Soubor ke stáhnutí: Rozpočet.pdf'>Rozpočet.pdf</a>"
        "<a href='/edeska/file?id=44827'>Usnesení</a></div>")
    docs = detail_documents(detail, "https://obec.cz/urad/uredni-deska/x.html")
    assert [(d.url, d.name) for d in docs] == [
        ("https://obec.cz/e_download.php?file=/data/x.pdf", "Rozpočet.pdf"),
        ("https://obec.cz/edeska/file?id=44827", "Usnesení")]  # not the footer's gdpr.pdf


def test_discovery_finds_board_link_and_platform():
    home = """<a href="/obec/">Obec</a><a href="/urad/uredni-deska/">Úřední deska</a>
              <a href="/dokumenty/uredni-deska-archiv">Archiv</a>"""
    assert board_links("https://obec.cz/", home)[0] == "https://obec.cz/urad/uredni-deska/"
    assert platform("https://obec.cz/x", GALILEO) == "galileo"
    assert platform("https://obec.cz/x", VISMO) == "vismo"
    guarded = "nadměrným automatizovaným přístupem <a href='/vismo/zobraz_dok.asp'>zde</a>"
    assert platform("https://obec.cz/x", guarded) == "vismo-guarded"


def test_board_feed_choice():
    base = {"board_url": "https://obec.cz/uredni-deska"}
    assert _board_feed({**base, "platform": "galileo"}) == ("galileo", base["board_url"])
    assert _board_feed({**base, "platform": "antee"}) == (
        "rss", "https://obec.cz/uredni-deska?action=atom")
    news_only = {**base, "platform": "wordpress",
                 "rss": [{"url": "https://obec.cz/aktuality/feed", "title": "Aktuality"}]}
    assert _board_feed(news_only) == ("generic", base["board_url"])  # not the news feed
    assert _board_feed({**base, "platform": "vismo-guarded"}) is None
    alis = {**base, "platform": "unknown",
            "external": ["https://urednideska.alis.cz/obec-prusy-boskuvky?inputSearch="]}
    assert _board_feed(alis) == ("rss", "https://urednideska.alis.cz/obec-prusy-boskuvky/rss")
    assert _board_feed({**base, "platform": "unknown",
                        "external": ["https://ude.ginis.cloud/uhelna/"]}) == ("generic",
                                                                               base["board_url"])


def test_web_board_details_are_retried_until_attachments(tmp_path):
    from uredni_desky.ofn import Board, Document, Notice

    store = Store(tmp_path / "d.sqlite")
    store.upsert_boards([{"id": "web:1", "feed_url": "https://obec.cz/ud", "format": "galileo"}])
    plain = Notice(key="a", iri=None, url="https://obec.cz/a", title="A", posted=None,
                   relevant_until=None, ref_number=None)
    store.sync_board("web:1", Board(None, None, [plain]))
    assert store.detailed_keys("web:1") == set()  # no attachment yet: try the detail again
    with_doc = Notice(**{**plain.__dict__, "documents": (Document("https://obec.cz/a.pdf", None),)})
    store.sync_board("web:1", Board(None, None, [with_doc]))
    assert store.detailed_keys("web:1") == {"a"}
    assert store.boards()[0]["format"] == "galileo"


def test_generic_board_rows_dates_and_files():
    from uredni_desky.webboards import looks_like_board, parse_generic

    html = """<html><body><nav><a href="/files/gdpr.pdf">GDPR</a></nav><main><ul>
     <li><a href="/uredni-deska/uredni-deska/856">Návrh rozpočtu 27.11.2026 – 31.12.2026</a></li>
     <li>Vyvěšeno 1. 12. 2026 <a href="/progres/lib/files.php?id=1232&table=files_board">
       Pozvánka na zasedání.pdf</a> (PDF 56 kB)</li>
     <li><a href="/uredni-deska/strana-2">2</a></li></ul></main></body></html>"""
    board = parse_generic(html, "https://www.drinov.cz/uredni-deska/uredni-deska/")
    by_title = {n.title: n for n in board.notices}
    assert set(by_title) == {"Návrh rozpočtu", "Pozvánka na zasedání"}
    n = by_title["Návrh rozpočtu"]
    assert (n.posted, n.relevant_until) == (date(2026, 11, 27), date(2026, 12, 31))
    p = by_title["Pozvánka na zasedání"]
    assert p.posted == date(2026, 12, 1)
    assert [d.url for d in p.documents] == [
        "https://www.drinov.cz/progres/lib/files.php?id=1232&table=files_board"]
    assert looks_like_board(board)
