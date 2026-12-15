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
