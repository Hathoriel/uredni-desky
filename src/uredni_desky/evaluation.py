"""Retrieval evaluation: does search put the notice a question is about near the top?

eval/queries.json holds questions written from real notices, phrased as people ask: some
reuse the notice's words (lexical), some describe it in other words (semantic), some ask
about something only the attached document says (document). The target is the notice's
stable key ("also" lists copies of the same notice on other boards, which count as hits);
a question with a place is searched with that place filter.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from pathlib import Path

from .service import NoticeService

MODES = ("hybrid", "dense", "lexical")


def evaluate(service: NoticeService, queries_path: Path, modes=MODES, k: int = 10) -> dict:
    queries = json.loads(queries_path.read_text())
    keys = {k for q in queries for k in [q["target"], *q.get("also", [])]}
    marks = ",".join("?" * len(keys))
    ids = {r["key"]: r["id"] for r in service.store.db.execute(
        f"SELECT id, key FROM notices WHERE key IN ({marks}) AND removed_at IS NULL", list(keys))}
    report: dict = {"queries": len(queries), "missing_targets": sorted({q["target"] for q in queries} - ids.keys()),
                    "modes": {}}
    for mode in modes:
        per_kind: dict[str, list[float]] = defaultdict(list)
        hits_at = {1: 0, 5: 0, 10: 0}
        misses, started, n = [], time.perf_counter(), 0
        for q in queries:
            target = ids.get(q["target"])
            if target is None:
                continue
            accepted = {target} | {ids[k] for k in q.get("also", []) if k in ids}
            n += 1
            allowed = None
            if q.get("place"):
                boards, _ = service.boards_for_place(q["place"])
                allowed = service._notice_ids(boards, None, include_removed=False)
            ranked = [nid for nid, _, _ in service.index.search(q["q"], limit=k, allowed=allowed,
                                                                mode=mode)]
            rank = next((i + 1 for i, nid in enumerate(ranked) if nid in accepted), None)
            for cut in hits_at:
                hits_at[cut] += bool(rank and rank <= cut)
            rr = 1 / rank if rank else 0.0
            per_kind[q.get("kind", "?")].append(rr)
            per_kind["all"].append(rr)
            if not rank or rank > 5:
                misses.append({"q": q["q"], "rank": rank})
        report["modes"][mode] = {
            **{f"recall@{c}": round(v / n, 3) for c, v in hits_at.items()},
            "mrr": {kind: round(sum(v) / len(v), 3) for kind, v in sorted(per_kind.items())},
            "ms_per_query": round((time.perf_counter() - started) * 1000 / max(n, 1)),
            "misses": misses,
        }
    return report
