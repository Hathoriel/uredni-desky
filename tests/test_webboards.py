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


# --- dates, labels and duplicates on web boards (feedback 2026-12-17) ---------------------------

def test_generic_date_in_title_is_not_posted():
    """Vísky: "Pozvánka … - 21.12.2026" was posted on 4.12., a meeting date is no posting date."""
    html = """<html><body><main><div class="list">
    <div class="portlet-dokument-container"><div class="nazev">
      <a href="https://obec.cz/dokument/abc/">Pozvánka na jednání zastupitelstva obce - 21.12.2026</a>
    </div><div><small>Dokumenty orgánů obce</small></div>
    <div><small>04.12.2026</small></div><div><small>22.12.2026</small></div></div>
    <div class="portlet-dokument-container"><div class="nazev">
      <a href="https://obec.cz/dokument/def/">Návrh rozpočtu obce na rok 2027</a>
    </div><div><small>03.12.2026</small></div><div><small>---</small></div></div>
    </div></main></body></html>"""
    board = parse_generic(html, "https://obec.cz/uredni-deska/")
    by_url = {n.url: n for n in board.notices}
    pozvanka = by_url["https://obec.cz/dokument/abc/"]
    assert pozvanka.posted == date(2026, 12, 4)
    assert "21.12.2026" in pozvanka.title


def test_generic_vyveseno_label_wins_over_a_date_in_the_title():
    """Rudice: "Vyhláška - zasedání … 16.12.2026 | Vyvěšeno: 7.12.2026 | Sejmuto: 17.12.2026"."""
    html = """<table><tr class="heading"><td>Název</td><td>Vyvěšeno</td><td>Sejmuto</td><td>Dokument</td></tr>
    <tr class="row0"><td><span>Název dokumentu:</span> Vyhláška - zasedání zastupitelstva obce 16.12.2026</td>
    <td><span>Vyvěšeno:</span>7.12.2026</td><td><span>Sejmuto:</span> 17.12.2026</td>
    <td><ul class="files"><li><a href="/uredni-deska/urednideska/699?task=download">[<span>pdf</span>]</a> [169 kB]</li></ul></td></tr>
    <tr class="row1"><td><span>Název dokumentu:</span> Oznámení o vyhlášení právního předpisu</td>
    <td><span>Vyvěšeno:</span>16.12.2026</td><td><span>Sejmuto:</span> 1.1.2027</td>
    <td><ul class="files"><li><a href="/uredni-deska/urednideska/703?task=download">[<span>pdf</span>]</a></li></ul></td></tr>
    </table>"""
    board = parse_generic(html, "https://www.obec.cz/uredni-deska")
    n = next(x for x in board.notices if "699" in x.url)
    assert (n.posted, n.relevant_until) == (date(2026, 12, 7), date(2026, 12, 17))


ACCORDION = """<html><body><main><div class="panel-group">
<div class="panel panel-default pt-cv-content-item"><div class="panel-heading pt-cv-title">
 <a class="panel-title" href="https://obec.cz/pozvanka-na-zasedani-dne-21-12-2026/"> Pozvánka na zasedání zastupitelstva obce dne 21.12.2026 </a>
</div><div class="panel-collapse collapse"><div class="panel-body"><div class="pt-cv-content">
 <p><a href="https://obec.cz/wp-content/uploads/2026/12/pozvanka.pdf">Pozvánka na zasedání zastupitelstva obce dne 21.12.2026</a></p>
 <p>Vyvěšeno: 13.12.2026</p></div>
 <div class="pt-cv-meta-fields"><time datetime="2026-12-13">13. 12. 2026</time></div></div></div></div>
<div class="panel panel-default pt-cv-content-item"><div class="panel-heading pt-cv-title">
 <a class="panel-title" href="https://obec.cz/svazek-vodovodu/"> Svazek vodovodů a kanalizací </a>
</div><div class="panel-collapse collapse"><div class="panel-body"><div class="pt-cv-content">
 <p><a href="https://obec.cz/wp-content/uploads/2026/12/oznameni.pdf">Oznámení o zveřejnění</a>
    <a href="https://obec.cz/wp-content/uploads/2026/12/rozpocet.pdf">Rozpočet Svazku na rok 2027</a></p>
 <p><a href="https://obec.cz/wp-content/uploads/2026/12/plan.pdf">Střednědobý plán Svazku</a></p>
 </div><div class="pt-cv-meta-fields"><time>16. 12. 2026</time></div></div></div></div>
</div></main></body></html>"""


def test_generic_accordion_body_files_belong_to_the_heading_notice():
    """Velenov: the heading links the notice's page, the body its PDFs: one notice each."""
    board = parse_generic(ACCORDION, "https://obec.cz/uredni-deska/")
    assert sorted(n.url for n in board.notices) == [
        "https://obec.cz/pozvanka-na-zasedani-dne-21-12-2026/", "https://obec.cz/svazek-vodovodu/"]
    by_url = {n.url: n for n in board.notices}
    pozvanka = by_url["https://obec.cz/pozvanka-na-zasedani-dne-21-12-2026/"]
    assert pozvanka.posted == date(2026, 12, 13)
    assert [d.url for d in pozvanka.documents] == ["https://obec.cz/wp-content/uploads/2026/12/pozvanka.pdf"]
    assert len(by_url["https://obec.cz/svazek-vodovodu/"].documents) == 3


def test_generic_link_labels_and_social_links_are_not_notices():
    """Rudice's rental calendar box and Okrouhlá's weather box sit next to the board."""
    html = """<html><body><main><table>
    <tr><td><a href="/uredni-deska/zamer-prodeje-1.html">Záměr prodeje pozemku</a></td><td>1.12.2026</td></tr>
    <tr><td><a href="/uredni-deska/rozpocet-2.html">Návrh rozpočtu 2027</a></td><td>2.12.2026</td></tr>
    </table>
    <div class="box"><p>17.12.2026 <a href="/aktuality/predpoved-pocasi/">Zobrazit více</a></p></div>
    <div class="moduletable terminy"><h3>Obsazenost</h3>
      <p><a href="/obsazenost-pronajimanych-prostor">Zobrazit kalendář &gt;&gt;</a> 25.12.2026</p></div>
    <p><a href="https://www.facebook.com/profile.php?id=615955">Obec na Facebooku</a></p>
    </main></body></html>"""
    board = parse_generic(html, "https://www.obec.cz/uredni-deska")
    titles = sorted(n.title for n in board.notices)
    assert titles == ["Návrh rozpočtu 2027", "Záměr prodeje pozemku"]
    assert not detail_documents('<a href="https://www.facebook.com/profile.php?id=1">FB</a>',
                                "https://www.obec.cz/x")


def test_generic_datatable_inside_json_parse_unescapes_its_quotes():
    """RaabWeb (Vysočany): JSON.parse('[{"title":{"display":"<a href=\\\\\\"\\/x\\\\\\">"…'):
    the links came out as https://obec.cz/\\"/uredni-deska/…\\"."""
    js = ('<html><body><script>var bulletin = JSON.parse(\'[{"title":{"display":"<a href=\\\\\\"'
          '\\/uredni-deska\\/136-pozvanka\\\\\\">Pozv\\u00e1nka na zased\\u00e1n\\u00ed<\\/a>"},'
          '"published":{"display":"8.12.2026"},"taken_off":{"display":null},'
          '"files":"<a href=\\\\\\"\\/webfiles\\/dokumenty\\/a.pdf\\\\\\">a.pdf<\\/a>"},'
          '{"title":{"display":"<a href=\\\\\\"\\/uredni-deska\\/133-vyhlaska\\\\\\">Veřejná vyhláška<\\/a>"},'
          '"published":{"display":"30.11.2026"},"taken_off":{"display":null},'
          '"files":"<a href=\\\\\\"\\/webfiles\\/dokumenty\\/b.pdf\\\\\\">b.pdf<\\/a>"}]\');'
          '</script></body></html>')
    board = parse_generic(js, "https://www.obec.cz/uredni-deska")
    urls = sorted(n.url for n in board.notices)
    assert urls == ["https://www.obec.cz/uredni-deska/133-vyhlaska",
                    "https://www.obec.cz/uredni-deska/136-pozvanka"]
    assert all('"' not in d.url for n in board.notices for d in n.documents)


def test_settle_web_notices_drops_future_dates_and_attachment_duplicates(tmp_path):
    from uredni_desky.harvest import settle_web_notices
    from uredni_desky.ofn import Board, Document, Notice

    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "web:1", "feed_url": "https://obec.cz/uredni-deska/",
                          "format": "generic"}])

    def notice(key, posted=None, docs=()):
        return Notice(key=key, iri=None, url=key, title=f"Oznámení {key[-6:]}", posted=posted,
                      relevant_until=None, ref_number=None,
                      documents=tuple(Document(url=u, name=None) for u in docs))

    pdf = "https://obec.cz/files/pozvanka.pdf"
    first = [notice("https://obec.cz/a/", date(2026, 12, 1)),
             notice("https://obec.cz/b/", date(2026, 12, 25), [pdf])]
    board = store.boards()[0]
    today = date(2026, 12, 17)
    settled = settle_web_notices(store, board, first, today)
    assert [n.posted for n in settled] == [date(2026, 12, 1), None]  # first read: undated
    store.sync_board("web:1", Board(page_url=None, operator_ico=None, notices=settled))

    board = store.boards()[0]
    later = [*first, notice(pdf, date(2026, 12, 13), [pdf]), notice("https://obec.cz/c/")]
    settled = settle_web_notices(store, board, later, today)
    assert [n.key for n in settled] == ["https://obec.cz/a/", "https://obec.cz/b/",
                                         "https://obec.cz/c/"]
    assert settled[-1].posted == today  # new on a board read before: the day it appeared


def test_notices_a_fixed_parser_no_longer_lists_are_deleted_not_kept_as_history(tmp_path):
    from uredni_desky.harvest import drop_misread
    from uredni_desky.ofn import Board, Document, Notice

    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "web:1", "feed_url": "https://obec.cz/ud", "format": "generic"}])

    def notice(url, title, docs=()):
        return Notice(key=url, iri=None, url=url, title=title, posted=None, relevant_until=None,
                      ref_number=None, documents=tuple(Document(url=u, name=None) for u in docs))

    pdf = "https://obec.cz/pozvanka.pdf"
    before = [notice("https://obec.cz/pozvanka/", "Pozvánka"), notice(pdf, "Pozvánka", [pdf]),
              notice("https://obec.cz/kalendar", "Zobrazit kalendář >>"),
              notice("https://obec.cz/stara", "Oznámení, které úřad sejmul")]
    store.sync_board("web:1", Board(None, None, before), "2026-12-16T05:00:00+00:00")
    store.db.execute("UPDATE documents SET status='text', text='Zasedání 21.12.' WHERE url=?", (pdf,))
    after = [notice("https://obec.cz/pozvanka/", "Pozvánka", [pdf])]
    store.sync_board("web:1", Board(None, None, after), "2026-12-17T05:00:00+00:00")
    assert drop_misread(store, "web:1", "2026-12-17T05:00:00+00:00") == 2
    left = {r["url"]: r["removed_at"] for r in store.db.execute("SELECT url, removed_at FROM notices")}
    assert left == {"https://obec.cz/pozvanka/": None,
                    "https://obec.cz/stara": "2026-12-17T05:00:00+00:00"}  # a real take-down
    assert [tuple(r) for r in store.db.execute("SELECT status, text FROM documents")] == [
        ("text", "Zasedání 21.12.")]
