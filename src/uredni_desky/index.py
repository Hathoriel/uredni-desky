"""Hybrid search index over notices: Czech BM25 + dense embeddings, fused with RRF.

Every notice becomes passages: a header passage (title, publisher, agendas, reference number,
the start of its first document) and chunks of its documents' text. BM25 covers all of them;
only header passages get embeddings, because a 0.6B embedding model reads ~10 passages a
second on a laptop and the full text of every attachment would take days. The header says
what a notice is about, which is what meaning-based matching needs; exact words deep in a
PDF (a parcel number, a street) are what BM25 is good at. Search ranks passages, then folds
them into notices, so a match deep inside a PDF still surfaces its notice with its snippet.

Storage keeps the server small: passages and their BM25 index live in SQLite FTS5 on disk
(index.sqlite), vectors are float16 and memory-mapped, so a running server holds next to
nothing in RAM apart from the embedding model, which is optional (lexical-only mode).
Notices already taken down keep a header passage, so history stays searchable.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import zlib
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .abbreviations import expand
from .embeddings import Embedder
from .lexical import tokenize
from .store import EXCLUDE_SQL, Store

CHUNK_CHARS = 1200
CHUNK_OVERLAP = 200
MAX_CHUNKS_PER_DOC = 40  # the start of a long annex says what it is; the rest is mostly tables
HEADER_DOC_CHARS = 600
RRF_K = 60


@dataclass(frozen=True)
class Passage:
    notice_id: int
    kind: str  # header | chunk
    document_id: int | None
    text: str


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    chunks, start = [], 0
    while start < len(text) and len(chunks) < MAX_CHUNKS_PER_DOC:
        end = min(len(text), start + size)
        if end < len(text):  # prefer to cut after a sentence
            cut = text.rfind(". ", start + size // 2, end)
            end = cut + 1 if cut != -1 else end
        chunks.append(text[start:end].strip())
        if end == len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks


def document_text(row) -> str | None:
    """Text of a document row, also when archived (zlib) after its notice came down."""
    if row["text"] is not None:
        return row["text"]
    blob = row["text_z"] if "text_z" in row.keys() else None  # noqa: SIM118 (sqlite3.Row)
    return zlib.decompress(blob).decode() if blob else None


def build_passages(store: Store, include_personal: bool = False) -> Iterator[Passage]:
    """Header + chunks for current notices; a header only for notices taken down."""
    notices = store.db.execute(
        "SELECT n.id, n.title, n.ref_number, n.agendas, n.removed_at, b.publisher,"
        " b.title AS board FROM notices n JOIN boards b ON b.id = n.board_id WHERE 1=1"
        + ("" if include_personal else EXCLUDE_SQL) + " ORDER BY n.id"
    )
    for n in notices.fetchall():
        own_docs = [d for d in store.db.execute(
            "SELECT id, text, text_z FROM documents WHERE notice_id=? ORDER BY id", (n["id"],))
            if d["text"] is not None or d["text_z"] is not None]
        first = document_text(own_docs[0]) if own_docs else None
        lead = re.sub(r"\s+", " ", first)[:HEADER_DOC_CHARS] if first else ""
        agendas = ", ".join(json.loads(n["agendas"] or "[]"))
        header = " | ".join(p for p in [expand(n["title"]), n["publisher"] or n["board"], agendas,
                                        n["ref_number"], lead] if p)
        yield Passage(n["id"], "header", None, header)
        if n["removed_at"] is None:
            for d in own_docs:
                for chunk in chunk_text(document_text(d) or ""):
                    yield Passage(n["id"], "chunk", d["id"], chunk)


SCHEMA = """
CREATE TABLE passages (id INTEGER PRIMARY KEY, notice_id INTEGER NOT NULL, kind TEXT NOT NULL,
                       document_id INTEGER, text TEXT NOT NULL);
CREATE VIRTUAL TABLE terms USING fts5(body, notice_id UNINDEXED, content='', contentless_unindexed=1,
                                      tokenize='unicode61');
"""


class Index:
    """Search over index.sqlite (passages + FTS5) and vectors.npy (headers only)."""

    def __init__(self, path: Path, embedder: Embedder | None) -> None:
        self.path = path
        self.db = sqlite3.connect(f"file:{path / 'index.sqlite'}?mode=ro&immutable=1", uri=True,
                                  check_same_thread=False)
        self.lock = threading.Lock()
        self.embedder = embedder
        self.vectors = np.load(path / "vectors.npy", mmap_mode="r")  # float16, one per header
        dense = np.load(path / "dense.npy")  # (passage id, notice id) per vector row
        self.dense_rows, self.dense_notices = dense[:, 0], dense[:, 1]
        self.meta = json.loads((path / "meta.json").read_text())

    @classmethod
    def build(cls, store: Store, embedder: Embedder, path: Path, progress=None) -> Index:
        path.mkdir(parents=True, exist_ok=True)
        (path / "index.sqlite").unlink(missing_ok=True)
        db = sqlite3.connect(path / "index.sqlite")
        db.executescript(SCHEMA)
        headers: list[tuple[int, int, str]] = []
        count = 0
        with db:
            for pid, p in enumerate(build_passages(store), 1):
                db.execute("INSERT INTO passages VALUES (?, ?, ?, ?, ?)",
                           (pid, p.notice_id, p.kind, p.document_id, p.text))
                db.execute("INSERT INTO terms (rowid, body, notice_id) VALUES (?, ?, ?)",
                           (pid, " ".join(tokenize(p.text)), p.notice_id))
                if p.kind == "header":
                    headers.append((pid, p.notice_id, p.text))
                count = pid
        db.execute("INSERT INTO terms(terms) VALUES ('optimize')")
        db.commit()
        db.execute("VACUUM")
        db.close()
        texts = [t for _, _, t in headers]
        # float16 from the start: 400 000 vectors kept as Python lists take over 12 GB.
        parts: list[np.ndarray] = []
        step = 512
        for start in range(0, len(texts), step):
            parts.append(np.asarray(embedder.embed_documents(texts[start : start + step]),
                                    dtype=np.float16))
            if progress:
                progress(min(start + step, len(texts)), len(texts))
        matrix = np.concatenate(parts) if parts else np.empty((0, 0), dtype=np.float16)
        np.save(path / "vectors.npy", matrix)
        np.save(path / "dense.npy", np.asarray([(pid, nid) for pid, nid, _ in headers],
                                               dtype=np.int64).reshape(-1, 2))
        (path / "meta.json").write_text(json.dumps({"model": embedder.name, "passages": count,
                                                    "embedded": len(headers)}))
        return cls(path, embedder)

    @classmethod
    def load(cls, path: Path, embedder: Embedder | None) -> Index:
        """embedder=None: lexical search only, without loading the embedding model."""
        meta = json.loads((path / "meta.json").read_text())
        if embedder is not None and meta["model"] != embedder.name:
            raise ValueError(f"index built with {meta['model']}, not {embedder.name}")
        return cls(path, embedder)

    def __len__(self) -> int:
        return int(self.meta["passages"])

    def passage(self, pid: int) -> Passage:
        with self.lock:
            row = self.db.execute("SELECT notice_id, kind, document_id, text FROM passages"
                                  " WHERE id=?", (pid,)).fetchone()
        return Passage(*row)

    def _lexical(self, query: str, depth: int, allowed: set[int] | None) -> list[int]:
        terms = sorted(set(tokenize(query)))
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        with self.lock:
            if allowed is None:
                rows = self.db.execute("SELECT rowid FROM terms WHERE terms MATCH ?"
                                       " ORDER BY bm25(terms) LIMIT ?", (match, depth))
                return [r[0] for r in rows]
            self.db.execute("CREATE TEMP TABLE IF NOT EXISTS allowed (id INTEGER PRIMARY KEY)")
            self.db.execute("DELETE FROM allowed")
            self.db.executemany("INSERT INTO allowed VALUES (?)", ((i,) for i in allowed))
            rows = self.db.execute(
                "SELECT rowid FROM terms WHERE terms MATCH ? AND notice_id IN"
                " (SELECT id FROM allowed) ORDER BY bm25(terms) LIMIT ?", (match, depth))
            return [r[0] for r in rows]

    def _dense(self, query: str, depth: int, allowed: set[int] | None) -> list[int]:
        if self.embedder is None or not len(self.dense_rows):
            return []
        q = np.asarray(self.embedder.embed_query(query), dtype=np.float32)
        sims = np.asarray(self.vectors @ q.astype(np.float16), dtype=np.float32)
        if allowed is not None:
            mask = np.isin(self.dense_notices, np.fromiter(allowed, dtype=np.int64))
            sims = np.where(mask, sims, -np.inf)
        top = min(depth, len(sims))
        rows = np.argpartition(-sims, top - 1)[:top]
        rows = rows[np.argsort(-sims[rows])]
        return [int(self.dense_rows[r]) for r in rows if np.isfinite(sims[r])]

    def search(self, query: str, limit: int = 10, allowed: set[int] | None = None,
               depth: int = 200, mode: str = "hybrid") -> list[tuple[int, float, Passage]]:
        """Ranked notices as (notice_id, score, best passage).

        mode: hybrid (default), dense or lexical; the last two are for evaluation. Without an
        embedder every mode is lexical."""
        query = expand(query)
        if allowed is not None and not allowed:
            return []
        dense = self._dense(query, depth, allowed) if mode in ("hybrid", "dense") else []
        lexical = self._lexical(query, depth, allowed) if mode in ("hybrid", "lexical") else []
        fused: dict[int, float] = defaultdict(float)
        for ranking in (dense, lexical):
            for rank, pid in enumerate(ranking):
                fused[pid] += 1 / (RRF_K + rank)
        best: dict[int, tuple[float, Passage]] = {}
        for pid, score in sorted(fused.items(), key=lambda kv: -kv[1]):
            if len(best) >= limit and pid not in best:
                continue
            p = self.passage(pid)
            if p.notice_id not in best:
                best[p.notice_id] = (score, p)
            if len(best) >= limit:
                break
        ranked = sorted(best.items(), key=lambda kv: -kv[1][0])[:limit]
        return [(nid, score, p) for nid, (score, p) in ranked]
