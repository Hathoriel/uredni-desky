"""Hybrid search index over current notices: Czech BM25 + dense embeddings, fused with RRF.

Every notice becomes passages: a header passage (title, publisher, agendas, reference number,
the start of its first document) and chunks of its documents' text. Search ranks passages,
then folds them into notices, so a match deep inside a PDF still surfaces its notice with
the matching snippet.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .embeddings import Embedder
from .lexical import BM25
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


def build_passages(store: Store, include_personal: bool = False) -> list[Passage]:
    passages: list[Passage] = []
    notices = store.db.execute(
        "SELECT n.id, n.title, n.ref_number, n.agendas, b.publisher, b.title AS board"
        " FROM notices n JOIN boards b ON b.id = n.board_id WHERE n.removed_at IS NULL"
        + ("" if include_personal else EXCLUDE_SQL) + " ORDER BY n.id"
    ).fetchall()
    docs = defaultdict(list)
    for d in store.db.execute(
        "SELECT d.id, d.notice_id, d.name, d.text FROM documents d JOIN notices n"
        " ON n.id = d.notice_id WHERE n.removed_at IS NULL AND d.text IS NOT NULL ORDER BY d.id"
    ):
        docs[d["notice_id"]].append(d)
    for n in notices:
        agendas = ", ".join(json.loads(n["agendas"] or "[]"))
        own_docs = docs.get(n["id"], [])
        lead = re.sub(r"\s+", " ", own_docs[0]["text"])[:HEADER_DOC_CHARS] if own_docs else ""
        header = " | ".join(p for p in [n["title"], n["publisher"] or n["board"], agendas,
                                        n["ref_number"], lead] if p)
        passages.append(Passage(n["id"], "header", None, header))
        for d in own_docs:
            for chunk in chunk_text(d["text"]):
                passages.append(Passage(n["id"], "chunk", d["id"], chunk))
    return passages


class Index:
    def __init__(self, passages: list[Passage], vectors: np.ndarray, embedder: Embedder) -> None:
        self.passages = passages
        self.vectors = vectors
        self.embedder = embedder
        self.bm25 = BM25((str(i), p.text) for i, p in enumerate(passages))

    @classmethod
    def build(cls, store: Store, embedder: Embedder, path: Path, progress=None) -> Index:
        passages = build_passages(store)
        texts = [p.text for p in passages]
        vectors = []
        step = 512
        for start in range(0, len(texts), step):
            vectors.extend(embedder.embed_documents(texts[start : start + step]))
            if progress:
                progress(min(start + step, len(texts)), len(texts))
        matrix = np.asarray(vectors, dtype=np.float32).reshape(len(texts), -1)
        path.mkdir(parents=True, exist_ok=True)
        np.save(path / "vectors.npy", matrix)
        (path / "passages.jsonl").write_text(
            "\n".join(json.dumps(p.__dict__, ensure_ascii=False) for p in passages)
        )
        (path / "meta.json").write_text(json.dumps({"model": embedder.name,
                                                    "passages": len(passages)}))
        return cls(passages, matrix, embedder)

    @classmethod
    def load(cls, path: Path, embedder: Embedder) -> Index:
        meta = json.loads((path / "meta.json").read_text())
        if meta["model"] != embedder.name:
            raise ValueError(f"index built with {meta['model']}, not {embedder.name}")
        lines = (path / "passages.jsonl").read_text().splitlines()
        passages = [Passage(**json.loads(line)) for line in lines if line]
        vectors = np.load(path / "vectors.npy", mmap_mode="r")
        return cls(passages, vectors, embedder)

    def search(self, query: str, limit: int = 10, allowed: set[int] | None = None,
               depth: int = 200, mode: str = "hybrid") -> list[tuple[int, float, Passage]]:
        """Ranked notices as (notice_id, score, best passage).

        mode: hybrid (default), dense or lexical; the last two are for evaluation."""
        mask = None
        if allowed is not None:
            mask = np.fromiter((p.notice_id in allowed for p in self.passages), dtype=bool,
                               count=len(self.passages))
            if not mask.any():
                return []
        q = np.asarray(self.embedder.embed_query(query), dtype=np.float32)
        sims = self.vectors @ q
        if mask is not None:
            sims = np.where(mask, sims, -np.inf)
        top = min(depth, len(sims))
        dense = np.argpartition(-sims, top - 1)[:top]
        dense = dense[np.argsort(-sims[dense])]
        allowed_ids = (None if mask is None
                       else {str(i) for i in np.flatnonzero(mask)})
        lexical = [int(i) for i, _ in self.bm25.search(query, depth, allowed_ids)]
        fused: dict[int, float] = defaultdict(float)
        if mode in ("hybrid", "dense"):
            for rank, idx in enumerate(int(i) for i in dense if np.isfinite(sims[i])):
                fused[idx] += 1 / (RRF_K + rank)
        if mode in ("hybrid", "lexical"):
            for rank, idx in enumerate(lexical):
                fused[idx] += 1 / (RRF_K + rank)
        best: dict[int, tuple[float, Passage]] = {}
        for idx, score in sorted(fused.items(), key=lambda kv: -kv[1]):
            p = self.passages[idx]
            if p.notice_id not in best:
                best[p.notice_id] = (score, p)
        ranked = sorted(best.items(), key=lambda kv: -kv[1][0])[:limit]
        return [(nid, score, p) for nid, (score, p) in ranked]
