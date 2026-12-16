"""Download notice attachments and turn them into text.

PDF text comes from poppler's `pdftotext`. A PDF with almost no text per page is a scan and
goes through Tesseract OCR (Czech model), up to OCR_MAX_PAGES pages. Word, RTF and ODT use
macOS `textutil` when it is there; images go straight to Tesseract. Files are kept only for
the time of extraction: the store holds the text, the original stays at its URL.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .http import client
from .store import Store

MAX_BYTES = 40_000_000
OCR_MAX_PAGES = 15
OCR_DPI = 200
SCAN_CHARS_PER_PAGE = 80  # fewer extracted characters per page than this means a scan
MAX_TEXT_CHARS = 400_000  # a 500-page budget annex is not worth storing whole

# Homebrew's Tesseract ships only English; the Czech model lives in data/tessdata if present.
TESSDATA = Path(os.environ.get("UREDNI_DESKY_DATA", "data")) / "tessdata"


def _tesseract(image: Path) -> list[str]:
    args = ["tesseract", str(image), "-", "-l", "ces+eng"]
    if (TESSDATA / "ces.traineddata").exists():
        args += ["--tessdata-dir", str(TESSDATA)]
    return args


WORD_TYPES = {".doc", ".docx", ".rtf", ".odt"}
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}


@dataclass
class Extracted:
    status: str  # text | ocr | scan (needs OCR) | empty | skipped | failed
    text: str | None = None
    pages: int | None = None
    error: str | None = None


def _run(args: list[str], timeout: int = 180) -> str:
    # Tesseract would start a thread per core for every page; parallelism comes from workers.
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    out = subprocess.run(args, capture_output=True, timeout=timeout, check=True, env=env)
    return out.stdout.decode("utf-8", errors="replace")


def _clean(text: str) -> str:
    text = text.replace("\x0c", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()[:MAX_TEXT_CHARS]


def _pdf_pages(path: Path) -> int | None:
    try:
        info = _run(["pdfinfo", str(path)], timeout=30)
    except (subprocess.SubprocessError, OSError):
        return None
    m = re.search(r"^Pages:\s+(\d+)", info, re.M)
    return int(m.group(1)) if m else None


OSD_MIN_CONFIDENCE = 2.0  # below this Tesseract is guessing (few characters on the page)


def _rotation(image: Path) -> int:
    """Clockwise degrees that turn a page upright, from Tesseract's orientation detection.

    Scanned annexes are often landscape tables fed in sideways; read as they are, they come
    out as garbage. Uses the osd model from Tesseract's own data folder.
    """
    try:
        out = _run(["tesseract", str(image), "-", "--psm", "0"], timeout=60)
    except (subprocess.SubprocessError, OSError):  # no osd model, or too little text to tell
        return 0
    rotate = re.search(r"^Rotate:\s+(\d+)", out, re.M)
    confidence = re.search(r"^Orientation confidence:\s+([\d.]+)", out, re.M)
    if not rotate or not confidence or float(confidence.group(1)) < OSD_MIN_CONFIDENCE:
        return 0
    return int(rotate.group(1)) % 360


def _rotate_pgm(image: Path, degrees: int) -> None:
    """Turn a binary greyscale PGM (what pdftoppm -gray writes) clockwise, in place."""
    import numpy as np

    data = image.read_bytes()
    m = re.match(rb"P5\s+(\d+)\s+(\d+)\s+(\d+)\s", data)
    if not m or int(m.group(3)) > 255:
        return
    width, height = int(m.group(1)), int(m.group(2))
    pixels = np.frombuffer(data, np.uint8, width * height, m.end()).reshape(height, width)
    turned = np.ascontiguousarray(np.rot90(pixels, -degrees // 90))
    image.write_bytes(b"P5\n%d %d\n255\n" % (turned.shape[1], turned.shape[0])
                      + turned.tobytes())


def _ocr_pdf(path: Path, pages: int, max_pages: int = OCR_MAX_PAGES) -> str:
    last = min(pages, max_pages)
    with tempfile.TemporaryDirectory() as tmp:
        _run(["pdftoppm", "-r", str(OCR_DPI), "-gray", "-l", str(last), str(path),
              f"{tmp}/p"], timeout=300)
        texts = []
        for img in sorted(Path(tmp).glob("p*.pgm")):
            if degrees := _rotation(img):
                _rotate_pgm(img, degrees)
            texts.append(_run(_tesseract(img), timeout=180))
    return "\n\n".join(texts)


def extract(path: Path, suffix: str, ocr: bool = True,
            ocr_max_pages: int = OCR_MAX_PAGES) -> Extracted:
    try:
        if suffix == ".pdf":
            pages = _pdf_pages(path)
            text = _clean(_run(["pdftotext", "-enc", "UTF-8", str(path), "-"]))
            if pages and len(text) >= SCAN_CHARS_PER_PAGE * pages:
                return Extracted("text", text, pages)
            if pages and (not ocr or not shutil.which("tesseract")):
                # a scan: keep what text there is, OCR in a later pass (also when Tesseract is
                # missing, so a broken install never marks scans as empty for good)
                return Extracted("scan", text or None, pages)
            if pages:
                ocr_text = _clean(_ocr_pdf(path, pages, ocr_max_pages))
                if len(ocr_text) > len(text):
                    return Extracted("ocr", ocr_text, pages)
            return Extracted("text" if text else "empty", text or None, pages)
        if suffix in WORD_TYPES and shutil.which("textutil"):
            text = _clean(_run(["textutil", "-convert", "txt", "-stdout", str(path)]))
            return Extracted("text" if text else "empty", text or None)
        if suffix in IMAGE_TYPES and (not ocr or not shutil.which("tesseract")):
            return Extracted("scan", pages=1)
        if suffix in IMAGE_TYPES and shutil.which("tesseract"):
            text = _clean(_run(_tesseract(path)))
            return Extracted("ocr" if text else "empty", text or None, 1)
        if suffix in {".txt", ".html", ".htm"}:
            raw = path.read_text(errors="replace")
            text = _clean(re.sub(r"<[^>]+>", " ", raw))
            return Extracted("text" if text else "empty", text or None)
        return Extracted("skipped", error=f"unsupported type {suffix or '?'}")
    except subprocess.TimeoutExpired:
        return Extracted("failed", error="extraction timed out")
    except (subprocess.SubprocessError, OSError) as e:
        return Extracted("failed", error=f"{type(e).__name__}: {e}"[:300])


_MAGIC = [(b"%PDF", ".pdf"), (b"PK\x03\x04", ".docx"), (b"{\\rtf", ".rtf"),
          (b"\xd0\xcf\x11\xe0", ".doc"), (b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"),
          (b"II*\x00", ".tif"), (b"MM\x00*", ".tif")]
_CT = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png",
       "image/tiff": ".tif", "application/msword": ".doc", "application/rtf": ".rtf",
       "text/plain": ".txt", "text/html": ".html",
       "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
       "application/vnd.oasis.opendocument.text": ".odt"}


def guess_suffix(head: bytes, content_type: str | None, name: str | None, url: str) -> str:
    """Download URLs are often opaque (download.jsp?id=1): trust bytes, then headers, then names."""
    for magic, suffix in _MAGIC:
        if head.startswith(magic):
            if suffix == ".docx" and name and name.lower().endswith(".odt"):
                return ".odt"
            return suffix
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _CT:
        return _CT[ct]
    for candidate in (name or "", urlsplit(url).path):
        ext = os.path.splitext(candidate.lower())[1]
        if ext:
            return ext
    return ""


READ_NOW_TIMEOUT = httpx.Timeout(15, connect=8)
READ_NOW_MAX_BYTES = 15_000_000


def read_now(url: str, name: str | None, ocr_max_pages: int = 3) -> Extracted:
    """One document fetched and read while an agent waits (get_notice on a pending document).

    Short timeouts, a smaller size cap and OCR of the first pages only, so one call stays
    within seconds; the nightly run still reads everything in full.
    """
    import ssl

    import truststore

    from .sources import USER_AGENT

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "doc"
        try:
            with httpx.Client(follow_redirects=True, timeout=READ_NOW_TIMEOUT,
                              headers={"user-agent": USER_AGENT},
                              verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)) as http, \
                    http.stream("GET", url) as r:
                if r.status_code >= 400:
                    return Extracted("failed", error=f"HTTP {r.status_code}")
                size = 0
                with path.open("wb") as f:
                    for chunk in r.iter_bytes():
                        size += len(chunk)
                        if size > READ_NOW_MAX_BYTES:
                            return Extracted("skipped", error="too large to read now")
                        f.write(chunk)
                content_type = r.headers.get("content-type")
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
            return Extracted("failed", error=f"{type(e).__name__}: {e}"[:300])
        with path.open("rb") as f:
            head = f.read(8)
        return extract(path, guess_suffix(head, content_type, name, url),
                       ocr_max_pages=ocr_max_pages)


async def process_documents(
    store: Store,
    *,
    limit: int | None = None,
    concurrency: int = 8,
    per_host: int = 2,
    workers: int | None = None,
    ocr: bool = True,
    include_personal: bool = False,
    ocr_pass: bool = False,
    progress: Callable[[int, str], None] | None = None,
) -> dict:
    """First pass (ocr=False): every pending document, scans only marked. OCR pass
    (ocr_pass=True): fetch the marked scans again and read them with Tesseract."""
    docs = store.pending_documents(limit, include_personal,
                                   status="scan" if ocr_pass else "pending")
    ocr = ocr or ocr_pass
    totals: dict[str, int] = defaultdict(int)
    hosts: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(per_host))
    overall = asyncio.Semaphore(concurrency)
    cpu = asyncio.Semaphore(workers or max(2, (os.cpu_count() or 4) - 1))
    async with client(concurrency * 2) as http:

        async def one(doc) -> None:
            host = urlsplit(doc["url"]).netloc
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "doc"
                try:
                    async with hosts[host], overall, http.stream("GET", doc["url"]) as r:
                        if r.status_code >= 400:
                            raise _Fail(f"HTTP {r.status_code}")
                        size = 0
                        with path.open("wb") as f:
                            async for chunk in r.aiter_bytes():
                                size += len(chunk)
                                if size > MAX_BYTES:
                                    raise _Skip(f"larger than {MAX_BYTES // 1_000_000} MB")
                                f.write(chunk)
                        content_type = r.headers.get("content-type")
                except _Skip as e:
                    return _save(doc["id"], "skipped", error=str(e))
                except (_Fail, httpx.HTTPError, httpx.InvalidURL, OSError) as e:
                    return _save(doc["id"], "failed", error=f"{type(e).__name__}: {e}"[:300])
                with path.open("rb") as f:
                    head = f.read(8)
                suffix = guess_suffix(head, content_type, doc["name"], doc["url"])
                async with cpu:
                    result = await asyncio.to_thread(extract, path, suffix, ocr)
                _save(doc["id"], result.status, text=result.text, pages=result.pages,
                      error=result.error, content_type=content_type, bytes=size)

        def _save(doc_id: int, status: str, **fields) -> None:
            store.save_document(doc_id, status=status, **fields)
            totals[status] += 1
            if progress:
                progress(doc_id, status)

        async def guarded(doc) -> None:
            try:
                await one(doc)
            except Exception as e:  # one bad attachment must not stop the run
                _save(doc["id"], "failed", error=f"{type(e).__name__}: {e}"[:300])

        await asyncio.gather(*(guarded(d) for d in docs))
    return dict(totals)


class _Skip(Exception):
    pass


class _Fail(Exception):
    pass
