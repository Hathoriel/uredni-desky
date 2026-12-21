import zipfile
from datetime import date

import httpx
import pytest
import respx

from uredni_desky import documents
from uredni_desky.documents import (
    carry_transient,
    extract,
    http_error,
    looks_like_text,
    process_documents,
    sniff_suffix,
)
from uredni_desky.ofn import parse_board
from uredni_desky.store import Store

from .test_ofn_store import feed, notice


def test_binary_read_as_text_is_not_text():
    assert not looks_like_text("–œ\x11‡°±\x1a·")  # textutil on an .xls
    assert not looks_like_text("���PK��")
    assert not looks_like_text("–œ‡°±· ‡° ±·–")  # no letters at all
    assert looks_like_text("Záměr prodeje pozemku parc. č. 30, výměra 134 m2")
    assert looks_like_text("Rozpočet | 2027\n1 | 250 000 | 300 000")
    assert looks_like_text("")


def test_xlsx_is_told_from_docx_and_read(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "doc"
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Rozpočet"
    ws.append(["Položka", "2027"])
    ws.append(["Daňové příjmy", 1250000.0])
    book.save(path)
    # PK magic makes guess_suffix say .docx; the contents say .xlsx
    assert sniff_suffix(path, ".docx") == ".xlsx"
    result = extract(path, ".docx")
    assert result.status == "text"
    assert "Daňové příjmy | 1250000" in result.text


def test_ods_is_read_from_its_xml(tmp_path):
    path = tmp_path / "doc"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        z.writestr("content.xml", "<office:document-content><table:table>"
                   "<table:table-row><table:table-cell><text:p>Příjmy</text:p></table:table-cell>"
                   "<table:table-cell><text:p>500</text:p></table:table-cell></table:table-row>"
                   "</table:table></office:document-content>")
    assert sniff_suffix(path, ".docx") == ".ods"
    result = extract(path, ".docx")
    assert (result.status, result.text) == ("text", "Příjmy | 500")


def test_ole_workbook_is_xls_not_doc(tmp_path):
    path = tmp_path / "doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 100 + "Workbook".encode("utf-16-le"))
    assert sniff_suffix(path, ".doc") == ".xls"
    # not a real workbook: a failure, never text made of the binary
    assert extract(path, ".doc").status == "failed"
    word = tmp_path / "w"
    word.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 100 + "WordDocument".encode("utf-16-le"))
    assert sniff_suffix(word, ".doc") == ".doc"


def test_other_zip_is_skipped(tmp_path):
    path = tmp_path / "doc"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("a.txt", "x")
    assert extract(path, ".docx").status == "skipped"


def test_garbage_html_is_skipped(tmp_path):
    path = tmp_path / "doc"
    path.write_bytes(b"\x00\x01\x02\x03\x04\x05garbage\x06\x07\x08")
    assert extract(path, ".txt").status == "skipped"


def test_http_error_names_redirect_target():
    req = httpx.Request("GET", "https://x.cz/a.pdf")
    assert http_error(httpx.Response(404, request=req), "http://x.cz/a.pdf") == (
        "HTTP 404 after redirect to https://x.cz/a.pdf")
    assert http_error(httpx.Response(404, request=req), "https://x.cz/a.pdf") == "HTTP 404"


def test_transient_failure_stays_pending_for_two_weeks():
    status, error = carry_transient(None, "ReadError: ", today=date(2026, 12, 1))
    assert (status, error) == ("pending", "transient since 2026-12-01: ReadError: ")
    status, error2 = carry_transient(error, "ReadTimeout: ", today=date(2026, 12, 15))
    assert (status, error2) == ("pending", "transient since 2026-12-01: ReadTimeout: ")
    assert carry_transient(error2, "ReadTimeout: ", today=date(2026, 12, 16)) == (
        "failed", "ReadTimeout: ")


def _store(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "b1", "feed_url": "https://example.cz/opendata"}])
    store.sync_board("b1", parse_board(feed(notice(2))))
    (doc,) = store.pending_documents()
    return store, doc["url"]


def _row(store):
    return tuple(store.db.execute("SELECT status, error FROM documents").fetchone())


async def test_redirect_is_followed_and_404_reason_recorded(tmp_path, monkeypatch):
    store, url = _store(tmp_path)
    https = url.replace("http://", "https://", 1) if url.startswith("http://") else url + ".moved"
    with respx.mock:
        respx.get(url).mock(return_value=httpx.Response(301, headers={"location": https}))
        respx.get(https).mock(return_value=httpx.Response(404))
        await process_documents(store)
    assert _row(store) == ("failed", f"HTTP 404 after redirect to {https}")


async def test_connection_reset_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "RETRY_DELAYS", (0, 0))
    store, url = _store(tmp_path)
    with respx.mock:
        respx.get(url).mock(side_effect=[httpx.ReadError(""), httpx.Response(
            200, text="Oznámení o prodeji pozemku", headers={"content-type": "text/plain"})])
        await process_documents(store)
    assert _row(store) == ("text", None)


async def test_lasting_transient_failure_is_retried_next_night(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "RETRY_DELAYS", (0, 0))
    store, url = _store(tmp_path)
    with respx.mock:
        respx.get(url).mock(side_effect=httpx.ReadError(""))
        await process_documents(store)
    status, error = _row(store)
    assert status == "pending" and error.startswith("transient since ")
    assert store.pending_documents()


def test_symbol_fonts_and_spaced_letters_are_text():
    assert looks_like_text("Vlak 15951  Havlíčkův Brod - Humpolec  km 12")
    assert looks_like_text("Na ř í zen í p ro t i od le sňován í EUDR ( EU 2023 / 1115 )")


def test_windows_1250_text_is_decoded(tmp_path):
    path = tmp_path / "doc"
    path.write_bytes("Oznámení o zveřejnění § 39".encode("cp1250"))
    assert extract(path, ".txt").text == "Oznámení o zveřejnění § 39"


async def test_a_silent_server_is_left_alone_and_its_documents_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "RETRY_DELAYS", (0, 0))
    store = Store(tmp_path / "t.sqlite")
    store.upsert_boards([{"id": "b1", "feed_url": "https://example.cz/opendata"}])
    store.sync_board("b1", parse_board(feed(*(notice(n) for n in range(1, 31)))))
    waiting = len(store.pending_documents())
    assert waiting >= 20
    with respx.mock:
        route = respx.route().mock(side_effect=httpx.ConnectTimeout(""))
        totals = await process_documents(store)
    assert totals == {"pending": waiting}
    assert route.call_count <= documents.GIVE_UP_AFTER + documents.PER_SERVER
    # the next run tries them again, a later batch of the same run does not
    assert len(store.pending_documents()) == waiting
    assert store.pending_documents(not_tried_since="2026-01-01T00:00:00+00:00") == []
