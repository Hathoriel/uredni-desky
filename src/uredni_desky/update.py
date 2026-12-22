"""One scheduled update: new boards, new notices, their documents, a fresh index.

Every step only does what changed since the last run, so a run takes minutes once the first
fill is done. Runs hold a lock, so a slow run is never overlapped by the next one; the index
is built next to the live one and swapped in, so a running server never reads half of it.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import shutil
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .store import Store

BOARDS_EVERY = timedelta(days=7)  # the catalog dump is ~200 MB; new boards appear rarely
DISCOVER_EVERY = timedelta(days=30)  # municipal websites (6 000 sites, ~10 minutes)
DOCUMENTS_PER_RUN = 50_000  # ~5 hours; newest first, so a backlog never delays fresh notices
OCR_PER_RUN = 300
ARCHIVE_AFTER = timedelta(days=30)  # text of notices taken down this long ago is compressed


class Busy(Exception):
    pass


@contextmanager
def lock(data: Path) -> Iterator[None]:
    data.mkdir(parents=True, exist_ok=True)
    with (data / "update.lock").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another update or document run is in progress") from None
        yield


def archive_removed(store: Store, older_than: timedelta = ARCHIVE_AFTER) -> int:
    """Keep the history: compress the document text of notices taken down long ago.

    Their header stays searchable (include_removed) and get_notice still returns the text;
    zlib takes Czech text to about a third.
    """
    cutoff = (datetime.now(UTC) - older_than).isoformat(timespec="seconds")
    rows = store.db.execute(
        "SELECT id, text FROM documents WHERE text IS NOT NULL AND notice_id IN"
        " (SELECT id FROM notices WHERE removed_at IS NOT NULL AND removed_at < ?)",
        (cutoff,)).fetchall()
    with store.db:
        store.db.executemany("UPDATE documents SET text_z=?, text=NULL WHERE id=?",
                             [(zlib.compress(r["text"].encode(), 9), r["id"]) for r in rows])
    return len(rows)


def build_index(store: Store, data: Path, embedder, progress=None) -> dict:
    """Build into index.new, then swap it in place of index."""
    from .index import Index

    live, new, old = data / "index", data / "index.new", data / "index.old"
    shutil.rmtree(new, ignore_errors=True)
    idx = Index.build(store, embedder, new, progress=progress)
    shutil.rmtree(old, ignore_errors=True)
    if live.exists():
        live.rename(old)
    new.rename(live)
    shutil.rmtree(old, ignore_errors=True)
    return {"passages": len(idx), "embedded": len(idx.dense_rows)}


SNAPSHOT_FILES = ("desky.sqlite", "index")  # what the server reads


def snapshot(data: Path, out: Path) -> int:
    """A consistent copy of what the server needs, for hosting (call it under lock).

    The store is copied with VACUUM INTO (one transaction, no WAL files, no free pages); the
    index folder is only ever replaced whole, so a plain copy is consistent. Returns bytes.
    """
    from .store import Store

    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    store = Store(data / "desky.sqlite")
    store.db.execute("VACUUM INTO ?", (str(out / "desky.sqlite"),))
    store.close()
    shutil.copytree(data / "index", out / "index")
    return sum(p.stat().st_size for p in out.rglob("*") if p.is_file())


def run_update(data: Path, log: Callable[[str], None] = print,
               documents_limit: int = DOCUMENTS_PER_RUN, ocr_limit: int = OCR_PER_RUN,
               *, embedder=None, workers: int | None = None, harvest_processes: int = 1,
               documents_batch: int = 0,
               documents_seconds: float | None = None,
               harvest_every: timedelta | None = None,
               checkpoint: Callable[[], None] | None = None) -> dict:
    """The last arguments are for a hosted run (czech-data-agent's deploy/weekly_app.py):
    embedder replaces the local model, workers is how many documents are read at once (default:
    by CPU count), harvest_processes read boards, documents go in batches until
    documents_seconds have passed, harvest_every skips a harvest
    finished more recently (the run was restarted), and checkpoint is called after the harvest and after each batch, to save the store so far."""
    from .documents import process_documents
    from .harvest import harvest
    from .places import locate_boards

    report: dict = {"started": datetime.now(UTC).isoformat(timespec="seconds"), "failed": []}
    store = Store(data / "desky.sqlite")

    def step(name: str, fn):
        started = time.perf_counter()
        try:
            result = fn()
        except Exception as e:  # one failing step must not block the others
            result = {"error": f"{type(e).__name__}: {e}"[:300]}
            report["failed"].append(name)  # a harvest also counts boards under "error"
        report[name] = result
        report.setdefault("seconds", {})[name] = round(time.perf_counter() - started)
        log(f"{name}: {json.dumps(result, ensure_ascii=False)}")

    dump = data / "nkod.trig"
    stale = (not dump.exists() or datetime.now() - datetime.fromtimestamp(dump.stat().st_mtime)
             > BOARDS_EVERY)
    if stale:
        def boards():
            from .sources import boards_from_dump, download_dump, save_boards

            download_dump(dump)
            found = boards_from_dump(dump)
            save_boards(found, data / "boards.json")
            store.upsert_boards(found)
            return {"boards": len(found)}

        step("boards", boards)
    found = data / "discovered.json"
    if (not found.exists() or datetime.now() - datetime.fromtimestamp(found.stat().st_mtime)
            > DISCOVER_EVERY):
        from .discover import run_discovery

        step("discover", lambda: run_discovery(store, data))
    step("locate", lambda: locate_boards(store))
    harvested = data / "harvested.txt"
    if (harvest_every and harvested.exists()
            and datetime.now(UTC) - datetime.fromisoformat(harvested.read_text()) < harvest_every):
        step("harvest", lambda: {"skipped": f"finished at {harvested.read_text()}"})
    else:
        step("harvest", lambda: asyncio.run(harvest(
            store, concurrency=max(16, 8 * harvest_processes), processes=harvest_processes)))
        if "harvest" not in report["failed"]:
            harvested.write_text(datetime.now(UTC).isoformat(timespec="seconds"))
        if checkpoint:
            checkpoint()

    def read_documents():
        totals: Counter[str] = Counter()
        started, left = time.monotonic(), documents_limit
        run_started = datetime.now(UTC).isoformat(timespec="seconds")
        while left > 0:
            size = min(left, documents_batch or left)
            done = asyncio.run(process_documents(store, limit=size, concurrency=48, per_host=3,
                                                 workers=workers,
                                                 not_tried_since=run_started))
            totals.update(done)
            left -= size
            if checkpoint:
                checkpoint()
            if sum(done.values()) < size:
                break
            if documents_seconds and time.monotonic() - started > documents_seconds:
                totals["out_of_time"] = 1
                break
        return dict(totals)

    step("documents", read_documents)
    step("ocr", lambda: asyncio.run(process_documents(store, limit=ocr_limit, ocr_pass=True,
                                                      workers=workers)) if ocr_limit else {})
    step("archive", lambda: {"documents": archive_removed(store)})

    def index():
        from .embeddings import CachedEmbedder, SentenceTransformerEmbedder

        cached = CachedEmbedder(embedder or SentenceTransformerEmbedder(),
                                data / "embeddings.sqlite")
        return build_index(store, data, cached)

    step("index", index)
    report["stats"] = store.stats()
    report["finished"] = datetime.now(UTC).isoformat(timespec="seconds")
    with (data / "update.log.jsonl").open("a") as f:
        f.write(json.dumps(report, ensure_ascii=False) + "\n")
    store.close()
    return report
