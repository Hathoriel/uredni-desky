from datetime import date

import pytest

from uredni_desky.ofn import NotABoard, parse_board
from uredni_desky.store import Store


def feed(*items):
    return {
        "@context": "https://ofn.gov.cz/úřední-desky/2021-07-20/kontexty/úřední-deska.jsonld",
        "typ": "Úřední deska",
        "stránka": "https://example.cz/deska",
        "provozovatel": {"typ": "Osoba", "ičo": "00270211"},
        "informace": list(items),
    }


def notice(n, **extra):
    base = {
        "typ": ["Digitální objekt", "Informace na úřední desce"],
        "iri": f"https://example.cz/deska/{n}",
        "url": f"https://example.cz/deska/{n}",
        "název": {"cs": f"Oznámení {n}"},
        "vyvěšení": {"typ": "Časový okamžik", "datum": "2026-12-14"},
        "relevantní_do": {"typ": "Časový okamžik", "datum": "2026-12-29"},
        "dokument": [{"typ": "Digitální objekt", "název": {"cs": f"{n}.pdf"},
                      "url": f"https://example.cz/files/{n}.pdf"}],
    }
    base.update(extra)
    return base


def test_parses_ofn_board():
    board = parse_board(feed(notice(1, **{"číslo_jednací": "MUCR 1/2026",
                                           "agenda": [{"název": {"cs": "Stavební úřad"}}]})))
    assert board.operator_ico == "00270211"
    n = board.notices[0]
    assert n.title == "Oznámení 1"
    assert n.posted == date(2026, 12, 14)
    assert n.relevant_until == date(2026, 12, 29)
    assert n.ref_number == "MUCR 1/2026"
    assert n.agendas == ("Stavební úřad",)
    assert n.documents[0].url == "https://example.cz/files/1.pdf"


def test_tolerates_loose_publishers():
    loose = {
        "název": "Plain string title",
        "vyvěšení": {"datum_a_čas": "2026-12-01T08:00:00+01:00"},
        "relevantní_do": {"nespecifikovaný": True},
        "dokument": {"url": "https://example.cz/one.pdf", "název": "one.pdf"},
    }
    board = parse_board(feed(loose, {"garbage": 1}, "not a dict"))
    assert len(board.notices) == 1
    n = board.notices[0]
    assert n.title == "Plain string title"
    assert n.posted == date(2026, 12, 1)
    assert n.relevant_until is None
    assert n.key.startswith("sha1:")  # no IRI or URL: keyed by content


def test_rejects_non_board():
    with pytest.raises(NotABoard):
        parse_board({"error": "not found"})


def test_sync_tracks_removed_and_returning_notices(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "b1", "feed_url": "https://example.cz/opendata"}])

    c1 = store.sync_board("b1", parse_board(feed(notice(1), notice(2))), "2026-12-01")
    assert c1["new"] == 2

    c2 = store.sync_board("b1", parse_board(feed(notice(2))), "2026-12-02")
    assert c2 == {"new": 0, "updated": 1, "removed": 1, "returned": 0}
    removed = store.db.execute("SELECT key, removed_at FROM notices WHERE removed_at IS NOT NULL")
    assert [tuple(r) for r in removed] == [("https://example.cz/deska/1", "2026-12-02")]

    c3 = store.sync_board("b1", parse_board(feed(notice(1), notice(2))), "2026-12-03")
    assert c3["returned"] == 1
    assert store.stats()["notices_current"] == 2
    # documents are attached once per notice, not duplicated by re-syncs
    assert store.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2


def test_english_keyed_vendor_feed():
    board = parse_board({
        "Context": "https://ofn.gov.cz/úřední-desky/2021-07-20/kontexty/úřední-deska.jsonld",
        "Operator": {"Type": "Osoba", "IC": "00284301"},
        "Information": [{
            "Url": "https://deska.example.cz/Detail/1",
            "Name": {"cs": "Rozpočet"},
            "Category": {"cs": "Ostatní"},
            "PublishedFrom": {"Date": "2026-10-15"},
            "PublishedTo": {"Date": "2026-10-30"},
            "Documents": [{"Name": {"cs": "r.pdf"}, "Url": "https://deska.example.cz/d/1"}],
        }],
    })
    n = board.notices[0]
    assert board.operator_ico == "00284301"
    assert (n.title, n.posted, n.relevant_until) == ("Rozpočet", date(2026, 10, 15),
                                                      date(2026, 10, 30))
    assert n.agendas == ("Ostatní",)
    assert n.documents[0].url == "https://deska.example.cz/d/1"


def test_empty_board_is_a_board():
    assert parse_board({"typ": "Úřední deska", "stránka": "https://x"}).notices == []


def test_lenient_json():
    from uredni_desky.harvest import _decode

    assert _decode(b'2026-12-14{"a": "line\nbreak"}')["a"] == "line\nbreak"
    assert _decode(b'\xef\xbb\xbf[1]') == [1]


@pytest.mark.parametrize("title, personal", [
    ("NOVÁK JAN, roz. NOVÁK - sdělení", True),
    ("Veřejná vyhláška - oznámení o uložení písemnosti pro: X Y, nar. 30.09.1967", True),
    ("Oznámení ze dne 4. 9. 2019 o možnosti převzít písemnost", True),
    ("Doručení veřejnou vyhláškou - č.j. UPCR-OT-2022/429985", True),
    ("Veřejná vyhláška V-10947/2026-405 Vyrozumění o provedení vkladu Kučerová", True),
    ("Záměr prodeje pozemku parc. č. 123 v k.ú. Lošov", False),
    ("SDĚLENÍ o udělení oprávnění k využívání čísel", False),
    ("Veřejná vyhláška - oznámení o návrhu opatření obecné povahy", False),
])
def test_personal_notices(title, personal):
    from uredni_desky.personal import is_personal

    assert is_personal(title) is personal


def test_personal_notices_are_flagged_on_sync(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "b1", "feed_url": "https://example.cz/opendata"}])
    store.sync_board("b1", parse_board(feed(
        notice(1, **{"název": {"cs": "NOVÁK JAN, roz. NOVÁK - výzva"}}), notice(2))))
    flags = dict(store.db.execute("SELECT title, personal FROM notices").fetchall())
    assert flags == {"NOVÁK JAN, roz. NOVÁK - výzva": 1, "Oznámení 2": 0}
    assert store.pending_documents() and all(
        r["url"].endswith("/2.pdf") for r in store.pending_documents())


def test_valid_ico():
    from uredni_desky.places import valid_ico

    assert valid_ico("00270211") == "00270211"  # Město Chrudim
    assert valid_ico("64581") == "00064581"  # Hlavní město Praha, zero-padded
    assert valid_ico("12345678") is None
    assert valid_ico("XXXXX") is None
    assert valid_ico("00270212") is None  # wrong check digit


def test_html_escaped_strings_are_unescaped():
    board = parse_board(feed(notice(1, **{
        "název": {"cs": "Oprava &quot;U Lípy&quot;"},
        "url": "https://x.cz/d?a=1&amp;b=2",
        "dokument": [{"url": "https://x.cz/File.ashx?id_org=1&amp;id=2", "název": {"cs": "a"}}],
    })))
    n = board.notices[0]
    assert n.title == 'Oprava "U Lípy"'
    assert n.url == "https://x.cz/d?a=1&b=2"
    assert n.documents[0].url == "https://x.cz/File.ashx?id_org=1&id=2"


async def test_unchanged_feed_is_not_downloaded_again(tmp_path):
    import httpx
    import respx

    from uredni_desky.harvest import harvest

    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "b1", "feed_url": "https://example.cz/deska.json"}])
    import json

    body = json.dumps(feed(notice(1)), ensure_ascii=False)
    with respx.mock:
        route = respx.get("https://example.cz/deska.json")
        route.side_effect = lambda req: (
            httpx.Response(304) if req.headers.get("if-none-match") == '"v1"'
            else httpx.Response(200, text=body, headers={"etag": '"v1"'}))
        assert (await harvest(store))["ok"] == 1
        assert (await harvest(store))["unchanged"] == 1
        assert route.calls[1].request.headers["if-none-match"] == '"v1"'
    row = store.db.execute("SELECT last_status, etag FROM boards").fetchone()
    assert tuple(row) == ("ok", '"v1"')
    assert store.db.execute("SELECT COUNT(*) FROM notices WHERE removed_at IS NULL").fetchone()[0] == 1


async def test_harvest_in_several_processes_gives_the_same_store(tmp_path):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler
    from socketserver import TCPServer  # HTTPServer would look up the host name (slow)

    from uredni_desky.harvest import harvest

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            n = int(self.path.strip("/"))
            self.send_response(404 if n == 3 else 200)
            self.end_headers()
            self.wfile.write(json.dumps(feed(notice(n)), ensure_ascii=False).encode())

        def log_message(self, *args):
            pass

    sites = [TCPServer(("127.0.0.1", 0), Site) for _ in range(6)]  # by port: several shards
    for site in sites:
        threading.Thread(target=site.serve_forever, daemon=True).start()
    boards = [{"id": f"b{n}", "feed_url": f"http://127.0.0.1:{s.server_address[1]}/{n}"}
              for n, s in enumerate(sites)]
    totals, rows = [], []
    for processes in (1, 3):
        store = Store(tmp_path / f"{processes}.sqlite")
        store.upsert_boards(boards)
        totals.append(await harvest(store, processes=processes))
        rows.append([tuple(r) for r in store.db.execute(
            "SELECT board_id, title FROM notices ORDER BY 1")])
    for site in sites:
        site.shutdown()
    assert totals[0] == totals[1] and totals[0]["ok"] == 5 and totals[0]["http_404"] == 1
    assert rows[0] == rows[1] and len(rows[0]) == 5


async def test_harvest_is_gentle_to_a_shared_server_and_tries_silent_boards_again(
        tmp_path, monkeypatch):
    import asyncio

    import httpx

    from uredni_desky import harvest

    async def one_server(urls):
        return {f"obec{n}.cz": "192.0.2.0/24" for n in range(8)}

    active, peak, calls = 0, 0, {}

    async def fetch(http, url, etag, last_modified):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        calls[url] = calls.get(url, 0) + 1
        if "obec1.cz" in url and calls[url] == 1 or "obec2.cz" in url:
            raise httpx.ConnectTimeout("")
        return "ok", parse_board(feed(notice(1))), None, (None, None)

    monkeypatch.setattr(harvest, "servers_of", one_server)
    monkeypatch.setattr(harvest, "fetch_board", fetch)
    monkeypatch.setattr(harvest, "RETRY_AFTER", (0, 0))
    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": f"b{n}", "feed_url": f"https://obec{n}.cz/ud"} for n in range(8)])
    totals = await harvest.harvest(store)
    assert peak == harvest.PER_SERVER
    assert totals["ok"] == 7 and totals["error"] == 1
    assert calls["https://obec2.cz/ud"] == 3  # two more rounds, not forever


async def test_harvest_leaves_a_dead_server_alone(tmp_path, monkeypatch):
    import httpx

    from uredni_desky import harvest

    async def one_server(urls):
        return {f"obec{n}.cz": "192.0.2.0/24" for n in range(100)}

    calls = []

    async def fetch(http, url, etag, last_modified):
        calls.append(url)
        raise httpx.ConnectTimeout("")

    monkeypatch.setattr(harvest, "servers_of", one_server)
    monkeypatch.setattr(harvest, "fetch_board", fetch)
    monkeypatch.setattr(harvest, "RETRY_AFTER", (0, 0))
    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": f"b{n}", "feed_url": f"https://obec{n}.cz/ud"} for n in range(100)])
    assert (await harvest.harvest(store))["error"] == 100
    assert len(calls) <= 3 * (harvest.GIVE_UP_AFTER + harvest.PER_SERVER)


async def test_requests_to_one_server_are_spaced_out(monkeypatch):
    import time

    import httpx

    from uredni_desky import http

    monkeypatch.setattr(http, "SERVER_INTERVAL", 0.05)
    pace = http.Pace({"a.cz": "net", "b.cz": "net"})
    started = time.perf_counter()
    for host in ("a.cz", "b.cz", "a.cz"):
        await pace(httpx.Request("GET", f"https://{host}/"))
    assert time.perf_counter() - started >= 0.09  # the third waited for two intervals
    started = time.perf_counter()
    await pace(httpx.Request("GET", "https://elsewhere.cz/"))
    assert time.perf_counter() - started < 0.04


def test_only_a_silent_server_is_worth_another_try():
    import httpx

    from uredni_desky.harvest import _no_answer

    assert _no_answer(httpx.ConnectTimeout(""))
    assert _no_answer(httpx.ConnectError("All connection attempts failed"))
    assert not _no_answer(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate"))
    assert not _no_answer(httpx.ConnectError("[Errno -2] Name or service not known"))
