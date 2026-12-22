import hashlib
import shutil

import numpy as np
import pytest

from uredni_desky.documents import extract, guess_suffix
from uredni_desky.index import Index, chunk_text
from uredni_desky.ofn import parse_board
from uredni_desky.service import NoticeService
from uredni_desky.store import Store

from .test_ofn_store import feed, notice


class HashEmbedder:
    """Deterministic bag-of-words vectors: enough to test the plumbing without a model."""

    name = "hash-test"

    def _vec(self, text):
        v = np.zeros(64, dtype=np.float32)
        for word in text.lower().split():
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1
        n = np.linalg.norm(v)
        return (v / n if n else v).tolist()

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def test_guess_suffix_prefers_bytes_over_names():
    assert guess_suffix(b"%PDF-1.7", None, "x.doc", "https://a/download.jsp?id=1") == ".pdf"
    assert guess_suffix(b"\x00\x00", "application/pdf; charset=binary", None, "u") == ".pdf"
    assert guess_suffix(b"\x00\x00", None, "Vyhlaska.DOCX", "u") == ".docx"
    assert guess_suffix(b"\x00\x00", None, None, "https://a/f/plan.odt") == ".odt"


def test_chunks_overlap_and_cut_on_sentences():
    text = "Věta jedna je tady. " * 200
    chunks = chunk_text(text, size=300, overlap=50)
    assert len(chunks) > 5
    assert all(len(c) <= 300 for c in chunks)
    assert all(c.endswith(".") for c in chunks[:-1])


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="poppler not installed")
def test_extracts_text_pdf(tmp_path):
    pdf = tmp_path / "t.pdf"
    # minimal one-page PDF with the text "Prodej pozemku"
    content = b"BT /F1 24 Tf 72 720 Td (Prodej pozemku parc. c. 123) Tj ET"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>stream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    pdf.write_bytes(out)
    result = extract(pdf, ".pdf", ocr=False)
    assert "Prodej pozemku" in (result.text or "")
    assert result.pages == 1


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / "desky.sqlite")
    store.upsert_boards([
        {"id": "chrudim", "title": "Úřední deska", "publisher": "Město Chrudim",
         "feed_url": "https://a/1"},
        {"id": "blansko", "title": "Úřední deska", "publisher": "Město Blansko",
         "feed_url": "https://b/1"},
    ])
    with store.db:
        store.db.execute("UPDATE boards SET obec='Chrudim', okres='Chrudim',"
                         " kraj='Pardubický kraj' WHERE id='chrudim'")
        store.db.execute("UPDATE boards SET obec='Blansko', okres='Blansko',"
                         " kraj='Jihomoravský kraj' WHERE id='blansko'")
    store.sync_board("chrudim", parse_board(feed(
        notice(1, **{"název": {"cs": "Záměr prodeje pozemku"}}),
        notice(2, **{"název": {"cs": "Uzavírka silnice II/358"}}),
    )))
    store.sync_board("blansko", parse_board(feed(
        notice(3, **{"název": {"cs": "Záměr prodeje pozemku u školy"}}),
    )))
    doc = store.db.execute("SELECT d.id FROM documents d JOIN notices n ON n.id=d.notice_id"
                           " WHERE n.title LIKE 'Uzavírka%'").fetchone()[0]
    store.save_document(doc, status="text", text="Objízdná trasa vede přes obec Hrochův Týnec.")
    Index.build(store, HashEmbedder(), tmp_path / "index")
    svc = NoticeService(tmp_path)
    svc.__dict__["_index"] = Index.load(tmp_path / "index", HashEmbedder())
    return svc


def test_search_matches_document_text_and_filters_by_place(service):
    hits, _ = service.search("objízdná trasa Hrochův Týnec")
    assert hits[0].title == "Uzavírka silnice II/358"
    assert "Hrochův Týnec" in hits[0].snippet

    hits, pf = service.search("prodej pozemku", place="Pardubický kraj")
    assert pf.matched_boards == 1
    assert hits[0].title == "Záměr prodeje pozemku"
    assert {h.office for h in hits} == {"Město Chrudim"}

    hits, _ = service.search("prodej pozemku", place="okres Blansko")
    assert [h.title for h in hits] == ["Záměr prodeje pozemku u školy"]


def test_notice_detail_includes_document_text(service):
    hit = service.search("uzavírka")[0][0]
    detail = service.notice(hit.notice_id)
    assert detail.document_texts[0]["text"].startswith("Objízdná trasa")


def test_only_headers_are_embedded_and_modes_differ(service):
    index = service.index
    kinds = {index.passage(int(i)).kind for i in index.dense_rows}
    assert kinds == {"header"}
    assert len(index.vectors) == len(index.dense_rows) == 3
    assert index.vectors.dtype.name == "float16"
    # a phrase found only past the header's lead text is reachable through BM25
    lexical = index.search("Hrochův Týnec", mode="lexical")
    assert lexical and lexical[0][2].kind in {"header", "chunk"}
    assert all(p.kind == "header" for _, _, p in index.search("pozemek", mode="dense"))


def test_abbreviations_are_spelled_out():
    from uredni_desky.abbreviations import expand

    assert "čistírna odpadních vod" in expand("JES „ČOV Štětkovice, čp. 10“")
    assert "číslo popisné" in expand("ČOV Štětkovice, čp. 10")
    assert "vysoké napětí" in expand("stavba kabelového vedení VN v p.p.č. 518")
    assert expand("Konvent a kavárna") == "Konvent a kavárna"  # no "VN"/"NN" inside words


def test_update_lock_is_exclusive(tmp_path):
    from uredni_desky.update import Busy, lock

    with lock(tmp_path), pytest.raises(Busy), lock(tmp_path):
        pass
    with lock(tmp_path):  # released after the first run
        pass


def test_old_removed_notices_are_archived_and_stay_searchable(service, tmp_path):
    from datetime import timedelta

    from uredni_desky.update import archive_removed, build_index

    store = service.store
    with store.db:
        store.db.execute("UPDATE notices SET removed_at='2020-01-01T00:00:00+00:00'"
                         " WHERE title LIKE 'Uzavírka%'")
    assert archive_removed(store, timedelta(days=30)) == 1
    row = store.db.execute("SELECT text, text_z FROM documents WHERE text_z IS NOT NULL").fetchone()
    assert row["text"] is None and row["text_z"]

    build_index(store, tmp_path, HashEmbedder())
    svc = NoticeService(tmp_path)
    svc.__dict__["embedder"] = HashEmbedder()
    assert all(not h.title.startswith("Uzavírka") for h in svc.search("uzavírka silnice")[0])
    hits, _ = svc.search("uzavírka silnice", include_removed=True)
    assert hits[0].title == "Uzavírka silnice II/358" and hits[0].removed
    detail = svc.notice(hits[0].notice_id)
    assert detail.document_texts[0]["text"].startswith("Objízdná trasa")  # from the archive


def test_update_reads_documents_in_batches_and_saves_after_each(service, tmp_path, monkeypatch):
    from uredni_desky import documents, harvest, places, update

    for name in ("nkod.trig", "discovered.json"):  # fresh: no download, no discovery
        (tmp_path / name).write_text("{}")

    async def nothing(store, **_):
        return {}

    pending = [5]
    sizes = []

    async def read(store, *, limit, workers, ocr_pass=False, **_):
        assert workers == 2
        done = 0 if ocr_pass else min(limit, pending[0])
        pending[0] -= done
        sizes.append(done)
        return {"text": done}

    monkeypatch.setattr(places, "locate_boards", lambda store: {})
    monkeypatch.setattr(harvest, "harvest", nothing)
    monkeypatch.setattr(documents, "process_documents", read)
    saved = []
    data = tmp_path / "data"
    data.mkdir()
    for name in ("nkod.trig", "discovered.json"):
        (tmp_path / name).rename(data / name)
    report = update.run_update(data, lambda line: None, documents_limit=100, ocr_limit=1,
                               embedder=HashEmbedder(), workers=2, documents_batch=2,
                               checkpoint=lambda: saved.append(1))
    assert sizes == [2, 2, 1, 0] and report["documents"] == {"text": 5}
    assert len(saved) == 4  # after the harvest and after each batch
    assert report["failed"] == []


def test_restarted_update_does_not_harvest_again(service, tmp_path, monkeypatch):
    from datetime import timedelta

    from uredni_desky import harvest, places, update

    for name in ("nkod.trig", "discovered.json"):
        (tmp_path / name).write_text("{}")
    runs = []

    async def read_boards(store, **_):
        runs.append(1)
        if len(runs) == 1:
            raise OSError("no network")
        return {"ok": 3, "error": 2}  # two boards failed, the harvest did not

    monkeypatch.setattr(places, "locate_boards", lambda store: {})
    monkeypatch.setattr(harvest, "harvest", read_boards)

    def run():
        return update.run_update(tmp_path, lambda line: None, documents_limit=0, ocr_limit=0,
                                 embedder=HashEmbedder(), harvest_every=timedelta(hours=12))

    assert run()["failed"] == ["harvest"]
    assert run()["failed"] == []
    assert "skipped" in run()["harvest"]
    assert len(runs) == 2


def test_lexical_only_mode_needs_no_model(service, tmp_path, monkeypatch):
    from uredni_desky.update import build_index

    build_index(service.store, tmp_path, HashEmbedder())
    monkeypatch.setenv("UREDNI_DESKY_DENSE", "0")
    svc = NoticeService(tmp_path)
    assert svc.index.embedder is None
    assert svc.search("Hrochův Týnec")[0][0].title == "Uzavírka silnice II/358"


def test_swapped_index_is_picked_up_by_a_running_service(tmp_path, service):
    from uredni_desky.update import build_index

    svc = NoticeService(tmp_path)
    svc.__dict__["embedder"] = HashEmbedder()
    build_index(svc.store, tmp_path, HashEmbedder())
    first = svc.index
    assert svc.index is first  # not reloaded while unchanged
    svc.store.sync_board("blansko", parse_board(feed(
        notice(3, **{"název": {"cs": "Záměr prodeje pozemku u školy"}}),
        notice(4, **{"název": {"cs": "Výběrové řízení na ředitele školy"}}),
    )))
    import os
    import time
    build_index(svc.store, tmp_path, HashEmbedder())
    meta = tmp_path / "index" / "meta.json"
    os.utime(meta, ns=(time.time_ns(), time.time_ns() + 10**9))  # coarse clocks
    assert svc.index is not first
    assert svc.search("výběrové řízení ředitel")[0][0].title.startswith("Výběrové")
    assert not (tmp_path / "index.new").exists() and not (tmp_path / "index.old").exists()


def test_snapshot_serves_read_only(service, tmp_path, monkeypatch):
    from uredni_desky.update import build_index, snapshot

    build_index(service.store, tmp_path, HashEmbedder())
    out = tmp_path / "snapshot"
    assert snapshot(tmp_path, out) > 0
    monkeypatch.setenv("UREDNI_DESKY_DENSE", "0")
    svc = NoticeService(out, readonly=True)
    assert svc.search("Hrochův Týnec")[0][0].title == "Uzavírka silnice II/358"
    hit = svc.search("Hrochův Týnec")[0][0]
    assert "Hrochův Týnec" in svc.notice(hit.notice_id, 2000).document_texts[0]["text"]
    assert sorted(p.name for p in out.iterdir()) == ["desky.sqlite", "index"]  # nothing written


def test_place_lookup_on_readonly_snapshot_does_not_write(tmp_path, monkeypatch):
    """The hosted server opens an immutable snapshot: a place missing from the cache must still resolve."""
    from uredni_desky import places
    from uredni_desky.store import Store

    Store(tmp_path / "d.sqlite").db.close()  # create schema
    ro = Store(tmp_path / "d.sqlite", readonly=True)
    calls = []

    def fake_ruian(http, layer, where, fields, geometry):
        calls.append(layer)
        if layer == places.MUNICIPALITY_LAYER:
            return [{"attributes": {"kod": 581283, "nazev": "Blansko", "okres": 3701},
                     "geometry": {"x": 16.65, "y": 49.36}}]
        return [{"attributes": {"kod": 3701, "nazev": "Blansko"}}]

    monkeypatch.setattr(places, "_ruian", fake_ruian)
    monkeypatch.setattr(places, "_centre", lambda g: (g["y"], g["x"]))
    first = places.find_place(ro, "Blansko")
    assert first[0]["name"] == "Blansko"
    assert places.find_place(ro, "Blansko") == first
    assert len(calls) == 2  # second call served from memory


def test_one_office_does_not_fill_every_place():
    svc = object.__new__(NoticeService)
    offices = {1: ("Brno", 0, 0), 2: ("Brno", 0, 0), 3: ("Brno", 0, 0), 4: ("Brno", 0, 0),
               5: ("Kanice", 0, 0)}
    svc._offices = lambda ids: offices
    ranked = [(i, 1 / i, None) for i in range(1, 6)]
    assert [r[0] for r in svc._diversify(ranked, 4)] == [1, 2, 3, 5]
    assert [r[0] for r in svc._diversify(ranked, 10)] == [1, 2, 3, 5, 4]  # rest fills in


def test_nearer_offices_win_among_similar_matches():
    svc = object.__new__(NoticeService)
    centre = {"lat": 49.36, "lon": 16.66}
    svc._offices = lambda ids: {1: ("far", 49.19, 16.61), 2: ("near", 49.36, 16.66)}
    ranked = [(1, 1.0, None), (2, 0.9, None)]
    assert [r[0] for r in svc._prefer_near(ranked, centre, 20)] == [2, 1]
    ranked = [(1, 1.0, None), (2, 0.5, None)]  # relevance still dominates
    assert [r[0] for r in svc._prefer_near(ranked, centre, 20)] == [1, 2]


def test_radius_search_keeps_the_preference_for_recent_notices():
    import sqlite3
    from datetime import date, timedelta
    from types import SimpleNamespace

    from uredni_desky.service import PlaceFilter

    svc = object.__new__(NoticeService)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE notices (id INTEGER PRIMARY KEY, posted TEXT)")
    db.executemany("INSERT INTO notices VALUES (?, ?)", [
        (1, (date.today() - timedelta(days=800)).isoformat()),  # old, slightly better match
        (2, date.today().isoformat())])
    svc.store = SimpleNamespace(db=db)
    svc.__dict__["_index"] = SimpleNamespace(
        search=lambda query, limit, allowed: [(1, 1.0, None), (2, 0.9, None)])
    centre = {"lat": 49.95, "lon": 15.8}
    svc.boards_for_place = lambda place, radius_km: (
        {"a", "b"}, PlaceFilter(name=place, matched_boards=2, centre=centre, radius_km=radius_km))
    svc._notice_ids = lambda board_ids, posted_after, include_removed: {1, 2}
    svc._offices = lambda ids: {1: ("a", 49.9, 15.8), 2: ("b", 49.9, 15.8)}
    svc._hits = lambda ids, centre, passages=None: ids
    assert svc.search("stavební povolení", place="Obec", radius_km=20)[0] == [2, 1]


def test_agent_feedback_appends_a_line(tmp_path, monkeypatch):
    from uredni_desky import feedback, server

    monkeypatch.setenv("UREDNI_DESKY_FEEDBACK_DIR", str(tmp_path / "fb"))
    receipt = server.agent_feedback(task="Pozemky na prodej u Blanska", outcome="partial",
                                    rating=3, notices_used=[1, 2], problems="radius failed")
    assert receipt.recorded
    [entry] = feedback.read(tmp_path)
    assert entry["outcome"] == "partial" and entry["notices_used"] == [1, 2]
    assert entry["problems"] == "radius failed"


def test_agent_feedback_over_http_names_the_client_and_the_commit(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from uredni_desky import feedback, server

    monkeypatch.setenv("UREDNI_DESKY_FEEDBACK_DIR", str(tmp_path / "fb"))
    monkeypatch.setenv("UREDNI_DESKY_CODE_REF", "0123456789abcdef")
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "agent_feedback", "arguments": {"task": "t", "outcome": "answered", "rating": 5}}}
    with TestClient(server.http_app()) as client:
        response = client.post("/mcp", json=call, headers={
            "Accept": "application/json, text/event-stream", "User-Agent": "openai-mcp/1.0.0",
            "mcp-protocol-version": "2025-06-18"})
    assert response.json()["result"]["structuredContent"] == {"recorded": True}
    [entry] = feedback.read(tmp_path)
    assert entry["client"] == "openai-mcp/1.0.0"
    assert entry["code"] == "0123456789ab"


async def test_the_context_is_not_an_argument_agents_see():
    from uredni_desky import server

    [tool] = [t for t in await server.mcp.list_tools() if t.name == "agent_feedback"]
    assert "ctx" not in tool.input_schema["properties"]


def test_instructions_say_courts_and_prosecutors_are_not_searched():
    from uredni_desky import server

    text = server.INSTRUCTIONS
    assert "courts and prosecutors" in text
    assert "are not searched" in text
    assert "personal data" in text


def _pending_notice(svc, title):
    return svc.store.db.execute("SELECT n.id, d.id FROM notices n JOIN documents d"
                                " ON d.notice_id = n.id WHERE n.title=?", (title,)).fetchone()


def test_get_notice_reads_a_pending_document_now(service, monkeypatch):
    from uredni_desky import documents
    from uredni_desky import service as service_mod
    from uredni_desky.documents import Extracted

    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    calls = []
    monkeypatch.setattr(documents, "read_now",
                        lambda url, name, pages: calls.append(url) or Extracted("text", "Kupní cena 500 Kč", 1))
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")
    detail = service.notice(nid)
    assert detail.document_texts[0]["text"] == "Kupní cena 500 Kč"
    assert detail.document_texts[0]["read_now"] is True
    assert detail.documents[0].text_status == "text"
    # writable store: kept, so the nightly run and the next call do not fetch it again
    assert service.store.db.execute("SELECT status FROM documents WHERE id=?", (doc,)).fetchone()[0] == "text"
    service.notice(nid)
    assert len(calls) == 1 and not service_mod._READ_CACHE


def test_get_notice_on_a_snapshot_keeps_what_it_read_in_memory(service, monkeypatch):
    from uredni_desky import documents
    from uredni_desky import service as service_mod
    from uredni_desky.documents import Extracted

    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    monkeypatch.setattr(service_mod, "_READ_CACHE", {})
    calls = []
    monkeypatch.setattr(documents, "read_now",
                        lambda url, name, pages: calls.append(url) or Extracted("ocr", "sken", 9))
    service.readonly = True
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")
    first = service.notice(nid).document_texts[0]
    assert first["status"] == "ocr" and "first 3 of 9 pages" in first["note"]
    service.notice(nid)
    assert len(calls) == 1
    assert service.store.db.execute("SELECT status FROM documents WHERE id=?", (doc,)).fetchone()[0] == "pending"


def test_get_notice_never_fetches_documents_addressed_to_a_person(service, monkeypatch):
    from uredni_desky import documents

    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    monkeypatch.setattr(documents, "read_now", lambda *a: pytest.fail("fetched"))
    nid, _ = _pending_notice(service, "Záměr prodeje pozemku")
    with service.store.db:
        service.store.db.execute("UPDATE notices SET personal=1 WHERE id=?", (nid,))
    assert service.notice(nid).document_texts[0]["status"] == "pending"


def test_scan_stays_a_scan_without_tesseract(tmp_path, monkeypatch):
    from uredni_desky import documents

    pdf = tmp_path / "scan.pdf"  # one page, no text at all
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 4\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % xref
    pdf.write_bytes(out)
    real = documents.shutil.which
    monkeypatch.setattr(documents.shutil, "which",
                        lambda cmd: None if cmd == "tesseract" else real(cmd))
    assert extract(pdf, ".pdf", ocr=True).status == "scan"


def test_pending_queue_is_newest_first_ignoring_impossible_dates(service):
    rows = service.store.db.execute("SELECT id FROM notices ORDER BY id").fetchall()
    with service.store.db:
        for (nid,), posted in zip(rows, ["5201-05-16", "2026-12-01", "2026-12-10"], strict=True):
            service.store.db.execute("UPDATE notices SET posted=? WHERE id=?", (posted, nid))
    order = [service.store.db.execute("SELECT n.posted FROM documents d JOIN notices n"
                                      " ON n.id=d.notice_id WHERE d.id=?", (r["id"],)).fetchone()[0]
             for r in service.store.pending_documents()]
    assert order == ["2026-12-10", "5201-05-16"]  # a mistyped year does not jump the queue


def test_sideways_page_is_turned_upright(tmp_path):
    import numpy as np

    from uredni_desky.documents import _rotate_pgm

    page = np.arange(6, dtype=np.uint8).reshape(2, 3)  # 2 rows, 3 columns
    img = tmp_path / "p-1.pgm"
    img.write_bytes(b"P5\n3 2\n255\n" + page.tobytes())
    _rotate_pgm(img, 90)
    data = img.read_bytes()
    assert data.startswith(b"P5\n2 3\n255\n")
    turned = np.frombuffer(data[len(b"P5\n2 3\n255\n"):], np.uint8).reshape(3, 2)
    assert turned.tolist() == np.rot90(page, -1).tolist()  # clockwise


def test_get_notice_says_why_reading_now_failed(service, monkeypatch):
    from uredni_desky import documents
    from uredni_desky.documents import Extracted

    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    monkeypatch.setattr(documents, "read_now",
                        lambda *a: Extracted("failed", error="ConnectTimeout: handshake"))
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")
    entry = service.notice(nid).document_texts[0]
    assert entry["status"] == "failed" and entry["error"].startswith("ConnectTimeout")
    # a server that is down now is tried again tonight
    assert service.store.db.execute("SELECT status FROM documents WHERE id=?",
                                    (doc,)).fetchone()[0] == "pending"


def test_get_notice_tries_a_failed_document_again_unless_it_is_gone(service, monkeypatch):
    from uredni_desky import documents
    from uredni_desky.documents import Extracted

    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    calls = []
    monkeypatch.setattr(documents, "read_now",
                        lambda url, name, pages: calls.append(url) or Extracted("text", "Kupní cena 500 Kč", 1))
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")
    with service.store.db:
        service.store.db.execute("UPDATE documents SET status='failed', error='HTTP 404' WHERE id=?",
                                 (doc,))
    assert service.notice(nid).document_texts[0]["status"] == "failed"
    assert not calls  # a missing file stays missing
    with service.store.db:
        service.store.db.execute("UPDATE documents SET error='ReadTimeout: timed out' WHERE id=?",
                                 (doc,))
    entry = service.notice(nid).document_texts[0]
    assert entry["text"] == "Kupní cena 500 Kč" and entry["status"] == "text"
    assert len(calls) == 1
    assert service.store.db.execute("SELECT status FROM documents WHERE id=?",
                                    (doc,)).fetchone()[0] == "text"


def test_get_notice_reads_old_style_failure_errors(service, monkeypatch):
    from uredni_desky import documents
    from uredni_desky.documents import Extracted

    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    calls = []
    monkeypatch.setattr(documents, "read_now",
                        lambda url, name, pages: calls.append(url) or Extracted("failed", error="HTTP 503"))
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")

    def fail(error):
        with service.store.db:
            service.store.db.execute("UPDATE documents SET status='failed', error=? WHERE id=?",
                                     (error, doc))

    fail("_Fail: HTTP 404")
    assert service.notice(nid).document_texts[0]["status"] == "failed"
    assert not calls  # an old row for a missing file is not fetched again
    for transient in ("_Fail: HTTP 503", "_Fail: HTTP 408"):
        fail(transient)
        service.notice(nid)
    assert len(calls) == 2


def test_unread_document_points_to_get_notice(service, monkeypatch):
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")

    def ref():
        return service._hits([nid])[0].documents[0].model_dump()

    assert "hint" not in ref()  # reading on demand is off
    monkeypatch.setenv("UREDNI_DESKY_READ_NOW", "1")
    assert "get_notice" in ref()["hint"]
    with service.store.db:
        service.store.db.execute("UPDATE notices SET personal=1 WHERE id=?", (nid,))
    assert "hint" not in ref()  # never read, so not promised
    with service.store.db:
        service.store.db.execute("UPDATE notices SET personal=0 WHERE id=?", (nid,))
        service.store.db.execute("UPDATE documents SET status='text' WHERE id=?", (doc,))
    assert "hint" not in ref()


def test_oversized_notice_is_shortened_in_results(service, tmp_path, monkeypatch):
    from uredni_desky import server

    long = "Rozpočtové opatření " * 5_000  # 100 000 characters
    docs = [{"název": {"cs": long if i == 0 else f"Příloha {i}.pdf"},
             "url": f"https://example.cz/files/rozpocet-{i}.pdf"} for i in range(300)]
    store = service.store
    store.upsert_boards([{"id": "velka", "title": "Úřední deska", "publisher": "Obec Velká",
                          "feed_url": "https://c/1"}])
    store.sync_board("velka", parse_board(feed(notice(9, **{
        "název": {"cs": long}, "číslo_jednací": "OV " * 1_000, "dokument": docs}))))
    Index.build(store, HashEmbedder(), tmp_path / "index")
    service.__dict__["_index"] = Index.load(tmp_path / "index", HashEmbedder())
    monkeypatch.setattr(server, "service", lambda: service)

    result = server.search_notices("rozpočtové opatření", limit=1)
    assert len(result.model_dump_json()) < 20_000
    [hit] = result.notices
    assert hit.truncated and hit.documents_total == 300
    assert len(hit.title) <= 501 and len(hit.documents) < 300
    assert len(server.get_notice(hit.notice_id, max_chars=1000).documents) == 300


def test_get_notice_returns_the_stored_error(service):
    nid, doc = _pending_notice(service, "Záměr prodeje pozemku")
    service.store.save_document(doc, status="failed", error="HTTP 404")
    entry = service.notice(nid).document_texts[0]
    assert entry["status"] == "failed" and entry["error"] == "HTTP 404"


def test_taken_down_notices_are_read_last(service):
    before = [r["id"] for r in service.store.pending_documents()]
    nid = service.store.db.execute("SELECT notice_id FROM documents WHERE id=?",
                                   (before[0],)).fetchone()[0]
    with service.store.db:
        service.store.db.execute("UPDATE notices SET removed_at='2026-12-16' WHERE id=?", (nid,))
    after = [r["id"] for r in service.store.pending_documents()]
    assert len(after) == len(before) > 1 and after[-1] == before[0]


@pytest.fixture
def namesakes(tmp_path):
    """Two Rudices, a town and a district both called Blansko, an SZPI branch."""
    store = Store(tmp_path / "desky.sqlite")
    rows = [("rud-bk", "Rudice", "Blansko", "Jihomoravský kraj", 388),
            ("rud-uh", "Rudice", "Uherské Hradiště", "Zlínský kraj", 70),
            ("blansko", "Blansko", "Blansko", "Jihomoravský kraj", 92),
            ("adamov", "Adamov", "Blansko", "Jihomoravský kraj", 76)]
    store.upsert_boards([{"id": i, "title": "Úřední deska", "publisher": o,
                          "feed_url": f"https://x/{i}"} for i, o, *_ in rows])
    with store.db:
        for i, obec, okres, kraj, n in rows:
            store.db.execute("UPDATE boards SET obec=?, okres=?, kraj=?, notice_count=?"
                             " WHERE id=?", (obec, okres, kraj, n, i))
    return NoticeService(tmp_path)


def test_bare_name_is_the_municipality_not_the_district(namesakes):
    ids, pf = namesakes.boards_for_place("Blansko")
    assert ids == {"blansko"}
    assert pf.name == "Blansko, okres Blansko"
    assert {"query": "okres Blansko", "boards": 3} in pf.other_candidates
    ids, _ = namesakes.boards_for_place("okres Blansko")
    assert ids == {"blansko", "rud-bk", "adamov"}


def test_namesake_municipalities_are_not_merged(namesakes):
    ids, pf = namesakes.boards_for_place("Rudice")
    assert ids == {"rud-bk"}  # the one with more notices
    assert [c["query"] for c in pf.other_candidates] == ["Rudice, okres Uherské Hradiště"]
    for form in ("Rudice, okres Uherské Hradiště", "Rudice (okres Uherské Hradiště)",
                 "rudice, uherske hradiste"):
        assert namesakes.boards_for_place(form)[0] == {"rud-uh"}
    assert namesakes.boards_for_place("Jihomoravský kraj")[0] == {"rud-bk", "blansko", "adamov"}


def test_radius_centre_is_the_covered_namesake(namesakes, monkeypatch):
    from uredni_desky import service as service_mod

    monkeypatch.setattr(service_mod, "find_place", lambda store, name: [
        {"name": "Rudice", "code": 1, "okres": "Uherské Hradiště", "lat": 49.06, "lon": 17.6},
        {"name": "Rudice", "code": 2, "okres": "Blansko", "lat": 49.33, "lon": 16.73}])
    _, pf = namesakes.boards_for_place("Rudice", 10)
    assert pf.centre["okres"] == "Blansko"
    assert pf.other_candidates[0]["query"] == "Rudice, okres Uherské Hradiště"
    _, pf = namesakes.boards_for_place("Rudice, okres Uherské Hradiště", 10)
    assert pf.centre["okres"] == "Uherské Hradiště"


def test_list_boards_counts_ok_and_broken(namesakes):
    with namesakes.store.db:
        namesakes.store.db.execute("UPDATE boards SET last_status='ok' WHERE id!='blansko'")
        namesakes.store.db.execute("UPDATE boards SET last_status='http_404' WHERE id='blansko'")
    _, summary, _ = namesakes.boards_summary("okres Blansko")
    assert summary == {"boards": 3, "ok": 2, "broken": 1, "by_status": {"ok": 2, "http_404": 1}}


def test_max_per_office_caps_and_offset_pages():
    svc = object.__new__(NoticeService)
    offices = {1: ("Brno", 0, 0), 2: ("Brno", 0, 0), 3: ("Kanice", 0, 0), 4: ("Brno", 0, 0),
               5: ("Bílovice", 0, 0)}
    svc._offices = lambda ids: offices
    ranked = [(i, 1 / i, None) for i in range(1, 6)]
    assert [r[0] for r in svc._diversify(ranked, 10, cap=1)] == [1, 3, 5]
    assert [r[0] for r in svc._diversify(ranked, 10)][2:4] == [3, 4]


def test_char_budget_is_shared_across_documents():
    from uredni_desky.service import share_budget

    assert share_budget([50_000, 300, 8_000], 10_000) == [4_850, 300, 4_850]
    assert share_budget([100, 200], 10_000) == [100, 200]
    assert sum(share_budget([9_000] * 4, 10_000)) == 10_000


def test_drawing_gets_a_hint_to_look_at_it():
    from uredni_desky.service import graphic_hint

    noise = "1‘\n/\n-.‚\n(ti\n1 04j4a\nruš\nrušená B28\n+\ngar.\nE13\nfl\nrušená IR 4b\n"
    assert "graphical" in graphic_hint("text", noise, 1)
    prose = "Městský úřad Blansko oznamuje návrh stanovení místní úpravy provozu. " * 40
    assert graphic_hint("text", prose, 1) is None
    assert graphic_hint("empty", "", None) is not None
    assert graphic_hint("pending", "", None) is None


def test_get_notice_gives_every_document_its_share(service):
    nid = service.search("uzavírka")[0][0].notice_id
    with service.store.db:
        service.store.db.execute(
            "INSERT INTO documents (notice_id, name, url, status, text, pages)"
            " VALUES (?, 'b.pdf', 'https://example.cz/files/b.pdf', 'text', ?, 1)",
            (nid, "Druhý dokument. " * 18))
        service.store.db.execute(
            "UPDATE documents SET text=?, pages=2 WHERE notice_id=? AND name!='b.pdf'",
            ("Objízdná trasa vede přes obec Hrochův Týnec. " * 200, nid))
    texts = service.notice(nid, 1000).document_texts
    assert [len(t["text"]) for t in texts] == [1000 - 288, 288]
    assert [t["truncated"] for t in texts] == [True, False]
    assert texts[1]["text"].startswith("Druhý dokument")


def test_get_notice_reads_a_long_document_to_its_end(service):
    nid = service.search("uzavírka")[0][0].notice_id
    full = "".join(f"{i}. podmínka. " for i in range(300)) + "Lze se odvolat do 15 dnů."
    with service.store.db:
        service.store.db.execute("UPDATE documents SET text=? WHERE notice_id=?", (full, nid))
        service.store.db.execute(
            "INSERT INTO documents (notice_id, name, url, status, text, pages)"
            " VALUES (?, 'b.pdf', 'https://example.cz/files/b.pdf', 'text', 'Mapa', 1)", (nid,))
    part = service.notice(nid, 1000).document_texts[0]
    read = part["text"]
    while part["truncated"]:
        [part] = service.notice(nid, 1000, part["document"], part["next_offset"]).document_texts
        read += part["text"]
    assert read == full and "next_offset" not in part
    [second] = service.notice(nid, document=2).document_texts
    assert (second["document"], second["text"]) == (2, "Mapa")
    [past] = service.notice(nid, document=2, offset=99).document_texts
    assert past["text"] == "" and not past["truncated"]
    with pytest.raises(ValueError, match="no document 3"):
        service.notice(nid, document=3)
    with pytest.raises(ValueError, match="offset needs document"):
        service.notice(nid, offset=10)


def test_branch_boards_are_placed_where_the_branch_is(tmp_path, monkeypatch):
    from uredni_desky import places

    store = Store(tmp_path / "d.sqlite")
    store.upsert_boards([{"id": "szpi-pl", "title": "Úřední deska SZPI - inspektorát Plzeň",
                          "publisher": "SZPI", "feed_url": "https://x/1"},
                         {"id": "szpi", "title": "Úřední deska SZPI", "publisher": "SZPI",
                          "feed_url": "https://x/2"},
                         {"id": "plzen", "title": "Úřední deska", "publisher": "Plzeň",
                          "feed_url": "https://x/3"}])
    with store.db:
        store.db.execute("UPDATE boards SET obec='Brno', okres='Brno-město',"
                         " kraj='Jihomoravský kraj' WHERE id LIKE 'szpi%'")
        store.db.execute("UPDATE boards SET obec='Plzeň', okres='Plzeň-město',"
                         " kraj='Plzeňský kraj' WHERE id='plzen'")
    monkeypatch.setattr(places, "find_place", lambda s, name: [
        {"name": "Plzeň", "code": 1, "okres": "Plzeň-město", "lat": 49.74, "lon": 13.37}])
    assert places.relocate_branches(store) == 1
    row = store.db.execute("SELECT obec, kraj FROM boards WHERE id='szpi-pl'").fetchone()
    assert tuple(row) == ("Plzeň", "Plzeňský kraj")
    assert store.db.execute("SELECT obec FROM boards WHERE id='szpi'").fetchone()[0] == "Brno"
