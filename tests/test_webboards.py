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
    parse_generic,
    parse_rss,
    parse_vismo,
    vismo_by_date,
    vismo_pages,
    vismo_unlock,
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
    assert _board_feed({**base, "platform": "vismo-guarded"}) == ("vismo", base["board_url"])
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


VISMO_GUARD = ("""Pro zobrazení požadované stránky prosím klikněte <a href="/vismo/zobraz_dok.asp?ud=2&amp;xpr=1">
zde</a>.<br/>Toto opatření nám pomáhá chránit web před nadměrným automatizovaným přístupem
""").encode()

VISMO_OLD = """<html><body><h3 class="ud">stav ke dni 16.12.2026</h3>
<div class="strlistovani"><a href="/vismo/zobraz_dok.asp?ud=2&amp;xpr=1&amp;tzv=1&amp;pocet=25&amp;stranka=2">2</a></div>
<h3 class="ud urd-list">Dotace - rok 2024</h3><ul class="ui"><li class="urd-line">
<div class="urd-left"><strong><a href="/assets/File.ashx?id_org=8268&amp;id_dokumenty=40436">Smlouva o dotaci</a>
</strong></div><div class="urd-right"><div class="urd-from">vyvěšeno&nbsp;od: 14.3.2024</div>
<div class="urd-to">vyvěšeno&nbsp;do: 31.3.2027</div></div></li></ul>
<h4 class="ud">Hospodaření 2025</h4><table class="seznam"><tbody>
<tr class="b2"><td>7.5.2026</td><td>31.12.2026</td><td><strong>
<a href="/zprava/d-10248">Zpráva o přezkoumání</a></strong></td><td><a href="/o-1774">Aleš</a></td></tr>
</tbody></table><a href="/vismo/zobraz_dok.asp?x=1">zobraz_dok.asp</a></body></html>"""


def test_vismo_click_through_page_and_older_markup():
    base = "https://obec.cz/uredni-deska/2"
    assert vismo_unlock(VISMO_GUARD, base) == "https://obec.cz/vismo/zobraz_dok.asp?ud=2&xpr=1"
    assert vismo_unlock(VISMO_OLD.encode(), base) is None
    board = parse_vismo(VISMO_OLD, base)
    first, second = board.notices
    assert (first.posted, first.relevant_until, first.agendas) == (
        date(2024, 3, 14), date(2027, 3, 31), ("Dotace - rok 2024",))
    assert [d.url for d in first.documents] == [first.url]  # the row links the file itself
    assert (second.title, second.posted, second.agendas, second.documents) == (
        "Zpráva o přezkoumání", date(2026, 5, 7), ("Hospodaření 2025",), ())
    assert vismo_pages(VISMO_OLD, base)[0].endswith("stranka=2")
    empty = """<h3 class="ud">stav ke dni 16.12.2026</h3><a href="/vismo/zobraz_dok.asp?ud=1">x</a>"""
    assert parse_vismo(empty, base).notices == []


def test_generic_page_builder_modal_files_json_table_and_dated_rows():
    from uredni_desky.webboards import parse_generic

    base = "https://obec.cz/urad/uredni-deska/"
    elementor = """<html><body><div class="elementor-widget"><h3><a href="/wp-content/uploads/a.pdf">
    Pozvánka na zastupitelstvo</a></h3><p>Vyvěšeno 1.12.2026</p></div>
    <div class="elementor-widget"><h3><a href="/wp-content/uploads/b.pdf">Rozpočtové opatření</a>
    </h3><p>Vyvěšeno 2.12.2026</p></div></body></html>"""
    assert sorted(n.title for n in parse_generic(elementor, base).notices) == [
        "Pozvánka na zastupitelstvo", "Rozpočtové opatření"]
    modal = """<table><tr><td>Rozpočet 2027</td><td>05.12.2026</td><td><a href="#"
    data-documents="/up/1.pdf^Návrh|/up/2.pdf^Vyvěšeno 6.12.2026">zobrazit</a></td></tr></table>"""
    (n,) = parse_generic(modal, base).notices
    assert (n.title, n.posted, [d.url for d in n.documents]) == (
        "Rozpočet 2027", date(2026, 12, 5), ["https://obec.cz/up/1.pdf", "https://obec.cz/up/2.pdf"])
    table = """<script>var d = [{"title":{"display":"<a href=\\"/urad/uredni-deska/40-ro\\">RO 7/2025</a>"},
    "published":{"display":"14.10.2025"},"taken_off":{"display":"30.10.2025"},
    "files":"<a href=\\"/webfiles/ro_7.pdf\\">PDF</a>"}];</script>"""
    (n,) = parse_generic(table, base).notices
    assert (n.url, n.title, n.posted, n.relevant_until, len(n.documents)) == (
        "https://obec.cz/urad/uredni-deska/40-ro", "RO 7/2025", date(2025, 10, 14),
        date(2025, 10, 30), 1)
    divs = """<div class="list"><div class="r"><div class="t"><a href="/dokument/68f9/">Program dotací 2026</a>
    </div><div><small>23.10.2025</small></div></div><div class="r"><div class="t"><a href="/dokument/7a1/">
    Smlouva o dotaci</a></div><div><small>24.10.2025</small></div></div>
    <div><a href="/kontakt/">Kontakt</a></div></div>"""
    assert {(n.url, n.posted) for n in parse_generic(divs, base).notices} == {
        ("https://obec.cz/dokument/68f9/", date(2025, 10, 23)),
        ("https://obec.cz/dokument/7a1/", date(2025, 10, 24))}


def test_generic_same_page_details_table_dates_and_file_lists_in_cells():
    from uredni_desky.webboards import parse_generic

    ginis = """<table><tr><td>OULU 858/2026<br><a href="/lukavice/?cs=OULUs%20719">OULUs 719</a></td>
    <td><a href="/lukavice/?id=OULU1-0&kategorie=Obec">Pozvánka na zastupitelstvo obce č.3</a></td>
    <td>Obec Lukavice</td><td>08.12.2026</td><td>17.12.2026</td></tr></table>
    <a href="/lukavice/?kategorie=Obec">Obec</a>"""
    (n,) = parse_generic(ginis, "https://ude.ginis.cloud/lukavice/").notices
    assert (n.url, n.title, n.posted, n.relevant_until) == (
        "https://ude.ginis.cloud/lukavice/?id=OULU1-0&kategorie=Obec",
        "Pozvánka na zastupitelstvo obce č.3", date(2026, 12, 8), date(2026, 12, 17))
    joomla = """<table><tr><td>7.12.2026</td><td> 17.12.2026 </td><td> Pozvánka na zasedání </td>
    <td><ul class="files"><li><a href="/uredni-deska/urednideska/1100?task=download">[<span>pdf</span>]</a>
    [207 kB]</li></ul></td></tr></table>"""
    (n,) = parse_generic(joomla, "https://obec.cz/uredni-deska").notices
    assert (n.title, n.posted, n.relevant_until, len(n.documents)) == (
        "Pozvánka na zasedání", date(2026, 12, 7), date(2026, 12, 17), 1)
    eobec = "<table><tr><td>" + "".join(
        f"""<div class="block_deska"><div><a href="urednideska.php?soubor={i}">Dokument {i}</a></div>
        <div>Vyvěšeno: <strong>0{i}.&nbsp;12.&nbsp;2026</strong> Sejmout: <strong>31.&nbsp;12.&nbsp;2027
        </strong></div></div>""" for i in range(1, 6)) + "</td></tr></table>"
    notices = parse_generic(eobec, "https://obec-ud.e-obec.cz/urednideska.php").notices
    assert sorted((n.title, n.posted, n.relevant_until) for n in notices)[0] == (
        "Dokument 1", date(2026, 12, 1), date(2027, 12, 31))
    assert len(notices) == 5


def test_discovery_guesses_and_checks_sites_and_skips_documents_as_board_links():
    from uredni_desky.discover import candidate_sites, is_their_site

    assert "https://www.obec-nova-ves.cz/" in candidate_sites("Nová Ves")
    assert "https://www.novaves.cz/" in candidate_sites("Nová Ves")
    m = {"name": "Oslavička", "ico": "00378097", "unique_name": True}
    assert is_their_site("<footer>IČ: 003 78 097</footer>", m)
    assert is_their_site("<title>Obec Oslavička</title>", m)
    assert not is_their_site("<title>Obec Oslavička</title>", {**m, "unique_name": False})
    assert not is_their_site("<title>Bedding shop</title>", m)
    home = """<a href="/deska/vyhlaska.pdf">Úřední deska – vyhláška</a>
    <a href="/uredni-deska/oznameni-o-zverejneni-navrhu-rozpoctu-obce-na-uredni-desce-1201.html">
    Oznámení o zveřejnění návrhu rozpočtu obce na úřední desce a elektronické úřední desce</a>
    <a href="/urad/uredni-deska/">Úřední deska</a>"""
    assert board_links("https://obec.cz/", home)[0] == "https://obec.cz/urad/uredni-deska/"
    assert _board_feed({"platform": "unknown", "board_url": "https://portal.mesto.cz/wab/eud/Eud.action"}) == (
        "ofn", "https://portal.mesto.cz/wab/eud/ODExportData.action")


def test_short_years_notice_blocks_board_sections_and_news():
    from uredni_desky.ofn import Board, Notice
    from uredni_desky.webboards import content_links, looks_official, parse_generic

    assert czech_date("14.12.26") == date(2026, 12, 14)
    assert czech_date("verze 1.1.01") is None
    drupal = """<table><tr><td><span>14.12.26</span></td><td><a href="/content/oop-uprava">OOP úprava
    provozu</a></td></tr><tr><td>01.12.26</td><td><a href="/content/vodne">Vodné 2027</a></td></tr></table>"""
    assert {n.posted for n in parse_generic(drupal, "https://obec.cz/edeska").notices} == {
        date(2026, 12, 14), date(2026, 12, 1)}
    blocks = "".join(f"""<div class="panel panel-report"><h4>Záměr prodeje p.č. {i}</h4>
    <em>{i}. 11. 2025 13:09</em><table><tr><td>zamer.pdf</td><td>
    <a href="/files/attachments/{i}/zamer.pdf">Zobrazit</a></td></tr></table></div>""" for i in (1, 2))
    notices = parse_generic(blocks, "https://obec.cz/default/5288_oznameni").notices
    assert sorted((n.title, n.posted) for n in notices) == [
        ("Záměr prodeje p.č. 1", date(2025, 11, 1)), ("Záměr prodeje p.č. 2", date(2025, 11, 2))]
    index = """<nav><a href="/kontakt">Kontakt</a></nav><div><a href="/default/5288_oznameni">Oznámení</a>
    <a href="/default/5289_vyhlasky">Vyhlášky</a><a href="/fotogalerie">Fotogalerie</a></div>"""
    assert content_links(index, "https://obec.cz/default/4940_uredni-deska") == [
        "https://obec.cz/default/5288_oznameni", "https://obec.cz/default/5289_vyhlasky"]
    assert content_links(index, "https://obec.cz/") == []

    def board(*titles):
        return [Board(page_url=None, operator_ico=None, notices=[
            Notice(key=t, iri=None, url=t, title=t, posted=None, relevant_until=None,
                   ref_number=None) for t in titles])]
    assert looks_official(board("Pozvánka na zasedání zastupitelstva", "Návrh rozpočtu 2027"))
    assert not looks_official(board("Prodej živých ryb", "Únik vody", "Betlém"))


def test_agovernment_empty_boards_sub_pages_and_utility_classes():
    from uredni_desky.webboards import (
        agovernment_list,
        agovernment_parts,
        parse_generic,
        sub_links,
    )

    page = '<script src="/assets/js/640/ajax-ou_new.js"></script>'
    assert agovernment_parts(page, "https://www.oznice.cz/urad/uredni-deska/") == (
        "https://www.oznice.cz/user/gen/incl/urad/uredni-deska.php")
    fragment = '<a href="search-all.php?rsvelikost=tableinline&amp;rstext=all&amp;item=3&amp;rstema=4">x</a>'
    assert agovernment_list(fragment, "https://www.oznice.cz/urad/uredni-deska/") == (
        "https://www.oznice.cz/search-all.php?rsvelikost=tableinline&rstext=all&item=3&rstema=4")
    empty = "<main><h1>Úřední deska</h1><p>Úřední deska aktuálně neobsahuje žádné dokumenty.</p></main>"
    assert parse_generic(empty, "https://obec.cz/urad/uredni-deska/").notices == []
    menu = """<nav><a href="/uredni-deska/archiv-uredni-desky">Archiv</a>
    <a href="/uredni-deska/aktualni-uredni-deska">Aktuální úřední deska</a></nav>"""
    assert sub_links(menu, "https://obec.cz/uredni-deska") == [
        "https://obec.cz/uredni-deska/aktualni-uredni-deska"]
    tailwind = "".join(f"""<div class="grid border-b"><div><span>Vyvěšeno od:</span><span> {d}. 12. 2026 </span></div>
    <div class="flex justify-between items-start"><a href="/uredni-deska/n{d}"> Oznámení {d} </a></div></div>"""
                       for d in (14, 15))
    assert sorted(n.posted for n in parse_generic(tailwind, "https://obec.cz/uredni-deska/").notices) == [
        date(2026, 12, 14), date(2026, 12, 15)]


def test_generic_file_label_link_takes_title_from_first_cell():
    html = """<html><body><h1>Úřední deska</h1><table>
    <tr><th>Název dokumentu</th><th>Odbor</th><th>Vyvěšeno</th><th>Sejmutí</th><th>Příloha</th></tr>
    <tr><td>Oznámení o vydání právního předpisu</td><td>Město</td><td>15.12.2026</td><td>04.01.2027</td>
    <td><a href="/media/uredni-deska.php?id=1&amp;h=a" title="Stáhnout soubor: PDF&nbsp;[274&nbsp;kB] - Oznámení">PDF&nbsp;[274,8&nbsp;kB]</a></td></tr>
    <tr><td>Veřejná vyhláška o zahájení řízení</td><td>Úřad</td><td>16.12.2026</td><td>04.01.2027</td>
    <td><a href="/media/uredni-deska.php?id=2&amp;h=b" title="Stáhnout soubor: PDF&nbsp;[3,26&nbsp;MB] - Vyhláška">PDF&nbsp;[3,26&nbsp;MB]</a></td></tr>
    </table></body></html>"""
    board = parse_generic(html, "https://www.example.cz/mestsky-urad/uredni-deska")
    titles = {n.title for n in board.notices}
    assert titles == {"Oznámení o vydání právního předpisu", "Veřejná vyhláška o zahájení řízení"}
    assert all(n.documents for n in board.notices)


def test_generic_row_with_list_of_files_is_one_notice():
    html = """<html><body><h1>Úřední deska</h1><table>
    <tr><td>2.6.2021</td><td>17.6.2021</td><td>Návrh závěrečného účtu VAK Znojemsko za rok 2020</td>
    <td><ul class="files"><li><a href="/uredni-deska/urednideska/50?task=download"><span>pdf</span></a> [83 kB]</li>
    <li><a href="/uredni-deska/urednideska/52?task=download"><span>pdf</span></a> [86 kB]</li></ul></td></tr>
    <tr><td>3.6.2021</td><td>18.6.2021</td><td>Rozpočtové opatření č. 3</td>
    <td><ul class="files"><li><a href="/uredni-deska/urednideska/60?task=download"><span>pdf</span></a> [90 kB]</li></ul></td></tr>
    </table></body></html>"""
    board = parse_generic(html, "https://www.example.cz/uredni-deska")
    by_title = {n.title: len(n.documents) for n in board.notices}
    assert by_title == {"Návrh závěrečného účtu VAK Znojemsko za rok 2020": 2, "Rozpočtové opatření č. 3": 1}


def test_board_link_is_never_the_home_page():
    # the logo / home link often carries the board in its text or title; following it made
    # the home page (news, events) the "board" of ~200 municipalities
    html = """<a href="/"><span>Obec Býkovice</span> úřední deska, aktuality</a>
    <a href="https://www.obecbykovice.cz/#main">Úřední deska</a>
    <a href="/vismo/zobraz_dok.asp?ud=2">Úřední deska</a>"""
    assert board_links("https://www.obecbykovice.cz/", html) == [
        "https://www.obecbykovice.cz/vismo/zobraz_dok.asp?ud=2"]
