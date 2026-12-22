"""Embedding models behind one small interface, so they can be swapped and compared."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from functools import cached_property
from pathlib import Path
from typing import Protocol

import numpy as np

DEFAULT_MODEL = "Qwen/Qwen3-Embedding-0.6B"


class Embedder(Protocol):
    name: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class SentenceTransformerEmbedder:
    """Local Hugging Face model via sentence-transformers (MPS on Apple Silicon)."""

    def __init__(self, name: str = DEFAULT_MODEL, batch_size: int = 32) -> None:
        self.name = name
        self.batch_size = batch_size

    @cached_property
    def _model(self):
        import torch
        from sentence_transformers import SentenceTransformer

        kwargs = {}
        if not (torch.cuda.is_available() or torch.backends.mps.is_available()):
            # The model ships in bfloat16, which most server CPUs run many times slower.
            kwargs["model_kwargs"] = {"dtype": torch.float32}
        model = SentenceTransformer(self.name, **kwargs)
        model.max_seq_length = 512  # Passages are ~1200 chars; this caps the rare outlier.
        return model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model.encode(
            texts, batch_size=self.batch_size, normalize_embeddings=True, show_progress_bar=False
        )
        return vectors.tolist()

    def embed_query(self, text: str) -> list[float]:
        # Instruction-tuned models (Qwen3, E5) give queries a "query" prompt; documents go as-is.
        prompt_name = "query" if "query" in (self._model.prompts or {}) else None
        vector = self._model.encode(text, prompt_name=prompt_name, normalize_embeddings=True)
        return vector.tolist()


class CachedEmbedder:
    """Wraps an embedder with a persistent cache keyed by (model, text).

    Re-indexing after a change to a few Search Texts then only embeds those texts, and
    evaluation runs can compare index variants without paying for embeddings again.
    """

    def __init__(self, inner: Embedder, path: Path) -> None:
        self.inner = inner
        self.name = inner.name
        path.parent.mkdir(parents=True, exist_ok=True)
        # The HTTP server calls tools from worker threads: share one connection, one at a time.
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        # It is only a cache: a lost last write costs a repeated embedding, an fsync per batch
        # costs more than embedding on a GPU.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=OFF")
        self._db.execute("PRAGMA cache_size=-500000")  # 500 MB: hashes land all over the table
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS vectors (model TEXT, kind TEXT, hash TEXT, vector BLOB,"
            " PRIMARY KEY (model, kind, hash))"
        )

    @staticmethod
    def _hash(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def _lookup(self, kind: str, hashes: list[str]) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        with self._lock:
            found.update(self._lookup_locked(kind, hashes))
        return found

    def _lookup_locked(self, kind: str, hashes: list[str]) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        for start in range(0, len(hashes), 500):
            chunk = hashes[start : start + 500]
            rows = self._db.execute(
                f"SELECT hash, vector FROM vectors WHERE model=? AND kind=? AND hash IN"
                f" ({','.join('?' * len(chunk))})",
                [self.name, kind, *chunk],
            )
            found.update((h, np.frombuffer(v, dtype=np.float32).tolist()) for h, v in rows)
        return found

    def _store(self, kind: str, items: list[tuple[str, list[float]]]) -> None:
        rows = [(self.name, kind, h, np.asarray(v, dtype=np.float32).tobytes()) for h, v in items]
        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?)", rows)
            self._db.commit()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        hashes = [self._hash(t) for t in texts]
        found = self._lookup("doc", hashes)
        missing = [(h, t) for h, t in zip(hashes, texts, strict=True) if h not in found]
        if missing:
            vectors = self.inner.embed_documents([t for _, t in missing])
            new = [(h, v) for (h, _), v in zip(missing, vectors, strict=True)]
            self._store("doc", new)
            found.update(new)
        return [found[h] for h in hashes]

    def embed_query(self, text: str) -> list[float]:
        h = self._hash(text)
        if (hit := self._lookup("query", [h]).get(h)) is not None:
            return hit
        vector = self.inner.embed_query(text)
        self._store("query", [(h, vector)])
        return vector
