"""BM25 keyword search with light Czech normalisation.

Czech inflects heavily ("nehoda", "nehody", "nehodách"), so tokens are lower-cased, stripped
of diacritics and cut to a fixed-length prefix: a crude stemmer, but robust and dependency-free.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable

STEM_LENGTH = 4  # tuned on eval/search_queries.json: 4 beat 5 and 6 at every fusion weight
STOPWORDS = {
    "a", "aby", "ale", "ani", "az", "by", "co", "do", "i", "jak", "je", "jsou", "k", "kde",
    "kdo", "kolik", "ktery", "ktera", "ktere", "na", "nad", "o", "od", "po", "pod", "pro",
    "pri", "s", "se", "si", "ta", "to", "u", "v", "ve", "z", "za", "ze",
}  # fmt: skip
_TOKEN = re.compile(r"[a-z0-9]+")


def strip_diacritics(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def tokenize(text: str) -> list[str]:
    words = _TOKEN.findall(strip_diacritics(text.casefold()))
    return [w[:STEM_LENGTH] for w in words if w not in STOPWORDS]


class BM25:
    def __init__(self, docs: Iterable[tuple[str, str]], k1: float = 1.2, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.ids: list[str] = []
        self.lengths: list[int] = []
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for doc_id, text in docs:
            counts = Counter(tokenize(text))
            idx = len(self.ids)
            self.ids.append(doc_id)
            self.lengths.append(sum(counts.values()))
            for term, tf in counts.items():
                self.postings[term].append((idx, tf))
        n = len(self.ids) or 1
        self.avg_length = (sum(self.lengths) / n) or 1.0
        self.idf = {
            t: math.log(1 + (n - len(p) + 0.5) / (len(p) + 0.5)) for t, p in self.postings.items()
        }

    def search(
        self, query: str, limit: int = 10, allowed: set[str] | None = None
    ) -> list[tuple[str, float]]:
        scores: dict[int, float] = defaultdict(float)
        for term in set(tokenize(query)):
            for idx, tf in self.postings.get(term, ()):
                norm = self.k1 * (1 - self.b + self.b * self.lengths[idx] / self.avg_length)
                scores[idx] += self.idf[term] * tf * (self.k1 + 1) / (tf + norm)
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        out = []
        for idx, score in ranked:
            if allowed is None or self.ids[idx] in allowed:
                out.append((self.ids[idx], score))
                if len(out) == limit:
                    break
        return out
