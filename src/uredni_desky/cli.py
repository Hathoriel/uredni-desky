from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import typer

app = typer.Typer(no_args_is_help=True, add_completion=False)

DATA = Path(os.environ.get("UREDNI_DESKY_DATA", "data"))


def _store():
    from .store import Store

    return Store(DATA / "desky.sqlite")


@app.command()
def boards(refresh_dump: bool = typer.Option(False, help="Download the catalog dump again.")):
    """List notice boards from the National Open Data Catalog and save them to the store."""
    from .sources import boards_from_dump, download_dump, save_boards

    dump = DATA / "nkod.trig"
    if refresh_dump or not dump.exists():
        typer.echo("Downloading the catalog dump (~200 MB)...")
        download_dump(dump)
    found = boards_from_dump(dump)
    save_boards(found, DATA / "boards.json")
    store = _store()
    store.upsert_boards(found)
    publishers = {b["publisher"] for b in found}
    typer.echo(f"{len(found)} boards from {len(publishers)} publishers")


@app.command()
def harvest(
    concurrency: int = 16,
    board: list[str] = typer.Option(None, help="Only these board IDs."),
    courts: bool = typer.Option(
        False, help="Also courts' and prosecutors' boards (mostly personal data)."
    ),
    verbose: bool = False,
):
    """Fetch every board's feed and sync notices (new, updated, removed)."""
    from .harvest import harvest as run

    store = _store()
    done = 0

    def progress(board_id, status, counts):
        nonlocal done
        done += 1
        if verbose or status != "ok":
            typer.echo(f"[{done}] {status:12} {board_id} {counts or ''}")

    totals = asyncio.run(
        run(
            store,
            concurrency=concurrency,
            only=set(board) if board else None,
            include_personal=courts,
            progress=progress,
        )
    )
    typer.echo(json.dumps(totals, ensure_ascii=False))
    typer.echo(json.dumps(store.stats(), ensure_ascii=False))


@app.command()
def documents(
    limit: int = typer.Option(None, help="Process at most this many pending documents."),
    concurrency: int = 48,
    per_host: int = typer.Option(3, help="Simultaneous downloads from one server."),
    ocr: bool = typer.Option(
        False,
        help="OCR scans right away (slow). By default scans are only marked for the --ocr-pass.",
    ),
    ocr_pass: bool = typer.Option(False, help="OCR the documents marked as scans."),
    courts: bool = typer.Option(
        False, help="Also courts' and prosecutors' documents (mostly personal data)."
    ),
):
    """Download pending attachments of current notices and extract their text."""
    from .update import Busy, lock

    store = _store()
    done = 0

    def progress(doc_id, status):
        nonlocal done
        done += 1
        if done % 200 == 0:
            typer.echo(f"{done} documents...")

    try:
        with lock(DATA):
            totals = _process(store, limit, concurrency, per_host, ocr, courts, ocr_pass, progress)
    except Busy as e:
        typer.echo(str(e))
        raise typer.Exit(1) from None
    typer.echo(json.dumps(totals, ensure_ascii=False))


def _process(store, limit, concurrency, per_host, ocr, courts, ocr_pass, progress):
    from .documents import process_documents

    return asyncio.run(
        process_documents(
            store,
            limit=limit,
            concurrency=concurrency,
            per_host=per_host,
            ocr=ocr,
            include_personal=courts,
            ocr_pass=ocr_pass,
            progress=progress,
        )
    )


@app.command()
def locate():
    """Find each office's seat (ARES) and coordinates (RÚIAN) for place filters."""
    from .places import locate_boards

    typer.echo(json.dumps(locate_boards(_store()), ensure_ascii=False))


@app.command()
def discover(
    limit: int = typer.Option(None, help="Probe only this many municipalities (a sample)."),
    concurrency: int = 32,
    probe: bool = typer.Option(True, help="Probe the websites; --no-probe only registers the"
                               " boards from the last data/discovered.json."),
    missing: bool = typer.Option(False, help="Probe again only municipalities without a"
                                 " working board and merge them into discovered.json."),
):
    """Find municipal boards outside the catalog: websites from Wikidata, board link, software."""
    import random
    from collections import Counter

    from .discover import discover as run
    from .discover import load_municipalities, run_discovery, web_boards

    store = _store()
    if not probe:
        from .discover import covered_icos

        results = json.loads((DATA / "discovered.json").read_text())
        covered = covered_icos(store)
        for r in results:
            r["covered"] = r.get("ico") in covered
        boards = web_boards(results)
        store.upsert_boards(boards)
        typer.echo(f"{len(boards)} web boards registered: "
                   + json.dumps(Counter(b["format"] for b in boards)))
        return
    if missing:
        from .discover import rediscover_missing

        typer.echo(json.dumps(rediscover_missing(store, DATA, concurrency), ensure_ascii=False))
        return
    if limit:  # a sample: report only, register nothing (it would look like full coverage)
        municipalities = random.Random(7).sample(load_municipalities(), limit)
        results = asyncio.run(run(municipalities, concurrency=concurrency))
        found = [r for r in results if r.get("board_url")]
        typer.echo(f"board found: {len(found)}/{len(results)}")
        typer.echo(json.dumps(Counter(r["platform"] for r in found).most_common(20)))
        return
    typer.echo(json.dumps(run_discovery(store, DATA, concurrency), ensure_ascii=False))


@app.command()
def index():
    """Build the hybrid search index over current notices and their documents' text."""
    from .embeddings import CachedEmbedder, SentenceTransformerEmbedder

    embedder = CachedEmbedder(SentenceTransformerEmbedder(), DATA / "embeddings.sqlite")

    def progress(done, total):
        typer.echo(f"embedded {done}/{total}")

    from .update import build_index

    result = build_index(_store(), DATA, embedder, progress=progress)
    typer.echo(f"{result['passages']} passages indexed, {result['embedded']} embedded")


@app.command()
def update(
    documents_limit: int = typer.Option(50_000, help="Attachments to fetch in this run."),
    ocr_limit: int = typer.Option(300, help="Scans to OCR in this run."),
    publish_after: bool = typer.Option(False, "--publish",
                                       help="Then upload a snapshot to the hosted server."),
):
    """Scheduled update: boards (weekly), notices, new attachments, OCR, purge, index."""
    from datetime import datetime

    from .update import Busy, lock, run_update

    def log(line: str) -> None:
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}", flush=True)  # launchd: a file

    try:
        with lock(DATA):
            run_update(DATA, log, documents_limit=documents_limit, ocr_limit=ocr_limit)
    except Busy as e:
        log(f"skipped: {e}")
        return
    if publish_after:
        publish()


@app.command()
def publish():
    """Upload a snapshot of the store and index to the hosted server (deploy/push_index.py)."""
    import subprocess

    from .update import Busy, lock, snapshot

    out = DATA / "snapshot"
    try:
        with lock(DATA):
            size = snapshot(DATA, out)
    except Busy as e:
        raise typer.Exit(f"skipped: {e}") from None
    typer.echo(f"snapshot: {size / 1e6:.0f} MB")
    push = Path(__file__).resolve().parents[2] / "deploy" / "push_index.py"
    subprocess.run(["uvx", "--with", "modal", "python", str(push), str(out)], check=True)


@app.command()
def search(
    query: str,
    place: str = typer.Option(None),
    radius_km: float = typer.Option(None),
    limit: int = 10,
):
    """Try a search from the command line."""
    from .service import NoticeService

    hits, pf = NoticeService(DATA).search(query, place=place, radius_km=radius_km, limit=limit)
    if pf:
        typer.echo(f"place: {pf.model_dump_json()}")
    for h in hits:
        typer.echo(f"#{h.notice_id} {h.posted} | {h.office} | {h.title}")
        if h.snippet:
            typer.echo(f"    {h.snippet[:200]}")


@app.command()
def evaluate(
    queries: Path = typer.Option(Path("eval/queries.json")),
    out: Path = typer.Option(None, help="Write the full report (with misses) here."),
):
    """Measure retrieval (recall@k, MRR) for hybrid, dense-only and lexical-only search."""
    from .evaluation import evaluate as run
    from .service import NoticeService

    report = run(NoticeService(DATA), queries)
    if out:
        out.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    for mode, r in report["modes"].items():
        typer.echo(
            f"{mode:8} R@1 {r['recall@1']:.2f}  R@5 {r['recall@5']:.2f}  "
            f"R@10 {r['recall@10']:.2f}  MRR {r['mrr']}  {r['ms_per_query']} ms/q"
        )
    if report["missing_targets"]:
        typer.echo(f"targets no longer on their board: {len(report['missing_targets'])}")


@app.command()
def serve(http: bool = False, port: int = 8000):
    """Run the MCP server (stdio by default)."""
    from .server import run

    run(http=http, port=port)


@app.command()
def stats():
    """Counts of boards by status, notices and documents."""
    typer.echo(json.dumps(_store().stats(), ensure_ascii=False, indent=1))


@app.command("feedback")
def show_feedback(last: int = typer.Option(20, help="How many of the newest entries.")):
    """What agents reported with agent_feedback (UREDNI_DESKY_FEEDBACK_DIR)."""
    from . import feedback

    for e in feedback.read(DATA)[-last:]:
        typer.echo(f"{e['ts']} {e['outcome']} {e['rating']}/5  {e['task']}")
        for key in ("problems", "suggestion"):
            if e.get(key):
                typer.echo(f"    {key}: {e[key]}")


def main() -> None:
    app()
