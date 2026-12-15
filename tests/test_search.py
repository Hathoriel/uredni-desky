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
