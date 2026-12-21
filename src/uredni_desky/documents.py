"""Download notice attachments and turn them into text.

PDF text comes from poppler's `pdftotext`. A PDF with almost no text per page is a scan and
goes through Tesseract OCR (Czech model), up to OCR_MAX_PAGES pages. Word, RTF and ODT use
macOS `textutil` when it is there; spreadsheets use xlrd / openpyxl / the ODF XML; images go
straight to Tesseract. Office files are told apart by their contents (an .xls and a .doc share
one magic number, an .xlsx and a .docx another), and text that still looks like binary is never
stored as text. Files are kept only for the time of extraction: the store holds the text, the
original stays at its URL.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .http import client, no_answer, servers_of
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
SHEET_TYPES = {".xls", ".xlsx", ".xlsm", ".ods"}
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


def looks_like_text(text: str) -> bool:
    """False for binary read as text: control or replacement characters, or hardly any
    letters and digits (textutil turns an .xls into a line like "–œ‡°±·"). Private-use
    characters are allowed: symbol fonts (pictograms in timetables) give them in real text."""
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return True
    bad = sum(1 for c in chars if c == "\ufffd" or unicodedata.category(c) in {"Cc", "Cs"})
    if bad > 0.02 * len(chars):
        return False
    return sum(1 for c in chars if c.isalnum()) >= 0.2 * len(chars)


def _decode(raw: bytes) -> str:
    """Plain text and HTML: UTF-8, else Windows-1250 (older Czech servers)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


_ODF_TYPES = {"application/vnd.oasis.opendocument.text": ".odt",
              "application/vnd.oasis.opendocument.spreadsheet": ".ods",
              "application/vnd.oasis.opendocument.presentation": ".odp"}


def sniff_suffix(path: Path, suffix: str) -> str:
    """Refine a suffix guessed from the first bytes by looking inside the container:
    a ZIP may be .docx, .xlsx, .pptx or ODF, an OLE file .doc or .xls."""
    try:
        if suffix in {".docx", ".xlsx", ".xlsm", ".pptx", ".odt", ".ods", ".odp", ".zip"}:
            if not zipfile.is_zipfile(path):
                return suffix
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                if "mimetype" in names:
                    mime = z.read("mimetype").decode("ascii", "replace").strip()
                    return _ODF_TYPES.get(mime, ".zip")
            if any(n.startswith("word/") for n in names):
                return ".docx"
            if any(n.startswith("xl/") for n in names):
                return ".xlsx"
            if any(n.startswith("ppt/") for n in names):
                return ".pptx"
            return ".zip"
        if suffix in {".doc", ".xls"}:
            data = path.read_bytes()[:2_000_000]
            word = "WordDocument".encode("utf-16-le") in data
            if not word and any(n.encode("utf-16-le") in data for n in ("Workbook", "Book")):
                return ".xls"
            if word:
                return ".doc"
    except (OSError, zipfile.BadZipFile, KeyError):
        pass
    return suffix


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _rows_text(sheets: list[tuple[str, list[list]]]) -> str:
    parts = []
    for title, rows in sheets:
        lines = []
        for row in rows:
            cells = [_cell(v) for v in row]
            if any(cells):
                lines.append(" | ".join(cells).rstrip(" |"))
        if lines:
            parts.append(f"{title}\n" + "\n".join(lines))
    return "\n\n".join(parts)


def _sheet_text(path: Path, suffix: str) -> str:
    if suffix == ".xls":
        import xlrd

        book = xlrd.open_workbook(str(path), on_demand=True)
        try:
            return _rows_text([(sh.name, [sh.row_values(i) for i in range(sh.nrows)])
                               for sh in book.sheets()])
        finally:
            book.release_resources()
    if suffix in {".xlsx", ".xlsm"}:
        import openpyxl

        with path.open("rb") as f:  # a file object: openpyxl rejects names without .xlsx
            book = openpyxl.load_workbook(f, read_only=True, data_only=True)
            try:
                return _rows_text([(ws.title, [list(r) for r in ws.iter_rows(values_only=True)])
                                   for ws in book.worksheets])
            finally:
                book.close()
    # .ods: cell text from content.xml, one row per line
    with zipfile.ZipFile(path) as z:
        xml = z.read("content.xml").decode("utf-8", "replace")
    rows = []
    for row in re.findall(r"<table:table-row\b.*?</table:table-row>", xml, re.S):
        cells = [re.sub(r"<[^>]+>", " ", c).strip()
                 for c in re.findall(r"<text:p\b[^>]*>(.*?)</text:p>", row, re.S)]
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _checked(status: str, text: str, pages: int | None = None) -> Extracted:
    if text and not looks_like_text(text):
        return Extracted("skipped", pages=pages, error="extracted text looks like binary data")
    return Extracted(status if text else "empty", text or None, pages)


def extract(path: Path, suffix: str, ocr: bool = True,
            ocr_max_pages: int = OCR_MAX_PAGES) -> Extracted:
    suffix = sniff_suffix(path, suffix)
    try:
        if suffix == ".pdf":
            pages = _pdf_pages(path)
            text = _clean(_run(["pdftotext", "-enc", "UTF-8", str(path), "-"]))
            # fonts without a Unicode map give garbage: read such a PDF like a scan, but keep
            # its text unless OCR does better
            garbled = bool(text) and not looks_like_text(text)
            if pages and not garbled and len(text) >= SCAN_CHARS_PER_PAGE * pages:
                return Extracted("text", text, pages)
            if pages and (not ocr or not shutil.which("tesseract")):
                # a scan: keep what text there is, OCR in a later pass (also when Tesseract is
                # missing, so a broken install never marks scans as empty for good)
                return Extracted("scan", text or None, pages)
            if pages:
                ocr_text = _clean(_ocr_pdf(path, pages, ocr_max_pages))
                if garbled and ocr_text and looks_like_text(ocr_text) or (
                        len(ocr_text) > len(text)):
                    return Extracted("ocr", ocr_text, pages)
            return Extracted("text" if text else "empty", text or None, pages)
        if suffix in SHEET_TYPES:
            return _checked("text", _clean(_sheet_text(path, suffix)))
        if suffix in WORD_TYPES and shutil.which("textutil"):
            return _checked("text", _clean(_run(["textutil", "-convert", "txt", "-stdout",
                                                 str(path)])))
        if suffix in IMAGE_TYPES and (not ocr or not shutil.which("tesseract")):
            return Extracted("scan", pages=1)
        if suffix in IMAGE_TYPES and shutil.which("tesseract"):
            text = _clean(_run(_tesseract(path)))
            return Extracted("ocr" if text else "empty", text or None, 1)
        if suffix in {".txt", ".html", ".htm"}:
            raw = _decode(path.read_bytes())
            return _checked("text", _clean(re.sub(r"<[^>]+>", " ", raw)))
        return Extracted("skipped", error=f"unsupported type {suffix or '?'}")
    except subprocess.TimeoutExpired:
        return Extracted("failed", error="extraction timed out")
    except (subprocess.SubprocessError, OSError) as e:
        return Extracted("failed", error=f"{type(e).__name__}: {e}"[:300])
    except Exception as e:  # a broken spreadsheet (xlrd/openpyxl raise their own errors)
        return Extracted("failed", error=f"{type(e).__name__}: {e}"[:300])


_MAGIC = [(b"%PDF", ".pdf"), (b"PK\x03\x04", ".docx"), (b"{\\rtf", ".rtf"),
          (b"\xd0\xcf\x11\xe0", ".doc"), (b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"),
          (b"II*\x00", ".tif"), (b"MM\x00*", ".tif")]
_CT = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png",
       "image/tiff": ".tif", "application/msword": ".doc", "application/rtf": ".rtf",
       "text/plain": ".txt", "text/html": ".html",
       "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
       "application/vnd.oasis.opendocument.text": ".odt",
       "application/vnd.ms-excel": ".xls",
       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
       "application/vnd.oasis.opendocument.spreadsheet": ".ods"}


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


def http_error(r: httpx.Response, url: str) -> str:
    """'HTTP 404', plus where a redirect led, so a dead link after http->https is clear."""
    final = str(r.url)
    return f"HTTP {r.status_code}" + (f" after redirect to {final}" if final != url else "")


# Errors worth another try: the server was busy or the connection broke, not a missing file.
TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504, 521, 522, 523, 524}
TRANSIENT_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
RETRY_DELAYS = (2.0, 10.0)  # within one run
PER_SERVER = 3  # downloads at once from one server address (servers_of)
GIVE_UP_AFTER = 4  # failed connections in a row: the server's other documents wait for the next run
RETRY_DAYS = 15  # a document failing transiently stays pending this long (two weekly runs)
TRANSIENT_PREFIX = "transient since "


def carry_transient(previous_error: str | None, error: str, today: date | None = None
                    ) -> tuple[str, str]:
    """(status, error) for a transient failure: pending again (the next run retries it) until
    the first such failure is RETRY_DAYS old, then failed for good."""
    today = today or date.today()
    since = today
    m = re.match(rf"{TRANSIENT_PREFIX}(\d{{4}}-\d{{2}}-\d{{2}}): ", previous_error or "")
    if m:
        since = date.fromisoformat(m.group(1))
    if today - since >= timedelta(days=RETRY_DAYS):
        return "failed", error
    return "pending", f"{TRANSIENT_PREFIX}{since.isoformat()}: {error}"[:300]


def permanent_failure(error: str | None) -> bool:
    """Whether a failed document's error means another try cannot help: the server answered
    that the file is missing or refused (HTTP 404, 403...), not that it was busy or down."""
    m = re.match(r"HTTP (\d{3})\b", error or "")
    return bool(m) and int(m.group(1)) not in TRANSIENT_HTTP


class _Transient(Exception):
    pass


READ_NOW_TIMEOUT = httpx.Timeout(15, connect=8)
READ_NOW_MAX_BYTES = 15_000_000


def read_now(url: str, name: str | None, ocr_max_pages: int = 3) -> Extracted:
    """One document fetched and read while an agent waits (get_notice on a pending document).

    Short timeouts, a smaller size cap and OCR of the first pages only, so one call stays
    within seconds; the scheduled run still reads everything in full.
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
                    return Extracted("failed", error=http_error(r, url))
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
    not_tried_since: str | None = None,
    progress: Callable[[int, str], None] | None = None,
) -> dict:
    """First pass (ocr=False): every pending document, scans only marked. OCR pass
    (ocr_pass=True): fetch the marked scans again and read them with Tesseract.
    not_tried_since leaves out documents tried after that time (an earlier batch of the run)."""
    docs = store.pending_documents(limit, include_personal,
                                   status="scan" if ocr_pass else "pending",
                                   not_tried_since=not_tried_since)
    previous: dict[int, str] = {}
    ids = [d["id"] for d in docs]
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        previous.update(store.db.execute(
            f"SELECT id, error FROM documents WHERE error IS NOT NULL AND id IN"
            f" ({','.join('?' * len(chunk))})", chunk).fetchall())
    ocr = ocr or ocr_pass
    totals: dict[str, int] = defaultdict(int)
    hosts: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(per_host))
    servers = await servers_of(d["url"] for d in docs)
    per_server: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PER_SERVER))
    failures: Counter[str] = Counter()  # in a row, per server
    overall = asyncio.Semaphore(concurrency)
    cpu = asyncio.Semaphore(workers or max(2, (os.cpu_count() or 4) - 1))
    async with client(concurrency * 2, servers) as http:

        async def fetch(url: str, path: Path) -> tuple[int, str | None]:
            async with http.stream("GET", url) as r:
                if r.status_code >= 400:
                    error = http_error(r, url)
                    raise (_Transient if r.status_code in TRANSIENT_HTTP else _Fail)(error)
                size = 0
                with path.open("wb") as f:
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise _Skip(f"larger than {MAX_BYTES // 1_000_000} MB")
                        f.write(chunk)
                return size, r.headers.get("content-type")

        async def one(doc) -> None:
            url = urlsplit(doc["url"])
            host, server = url.netloc, servers.get(url.hostname or "", url.netloc)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "doc"
                try:
                    for delay in (*RETRY_DELAYS, None):
                        try:
                            async with hosts[host], per_server[server], overall:
                                if failures[server] >= GIVE_UP_AFTER:
                                    return _save(doc["id"], "scan" if ocr_pass else "pending")
                                size, content_type = await fetch(doc["url"], path)
                            failures[server] = 0
                            break
                        except (_Transient, *TRANSIENT_ERRORS) as e:
                            if no_answer(e):
                                failures[server] += 1
                            if delay is None:
                                raise
                            await asyncio.sleep(delay)
                except _Skip as e:
                    return _save(doc["id"], "skipped", error=str(e))
                except (_Transient, *TRANSIENT_ERRORS) as e:
                    error = str(e) if isinstance(e, _Transient) else f"{type(e).__name__}: {e}"
                    status, error = carry_transient(previous.get(doc["id"]), error)
                    return _save(doc["id"], status, error=error)
                except _Fail as e:
                    return _save(doc["id"], "failed", error=str(e)[:300])
                except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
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
