"""SQLite store: boards, the notices seen on them, and their documents with extracted text.

A notice that disappears from its board's feed is not deleted but gets `removed_at`: search
shows current notices by default, and history stays for questions like "what did the town
post last spring".
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from .ofn import Board
from .personal import is_personal

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,            -- dataset IRI in the National Open Data Catalog
    title TEXT,
    publisher TEXT,
    publisher_ico TEXT,
    feed_url TEXT NOT NULL,
    page_url TEXT,
    operator_ico TEXT,              -- IČO from the feed itself (more precise than the publisher)
    obec TEXT,                      -- seat of the operator, from ARES
    okres TEXT,
    kraj TEXT,
    lat REAL,
    lon REAL,
    last_fetch_at TEXT,
    last_ok_at TEXT,
    last_status TEXT,               -- ok | http_<code> | not_a_board | error
    last_error TEXT,
    notice_count INTEGER
);
CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id),
    key TEXT NOT NULL,
    iri TEXT,
    url TEXT,
    title TEXT NOT NULL,
    posted TEXT,
    relevant_until TEXT,
    ref_number TEXT,
    agendas TEXT,                   -- JSON list
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    removed_at TEXT,
    personal INTEGER NOT NULL DEFAULT 0,  -- addressed to a named person (see personal.py)
    UNIQUE (board_id, key)
);
CREATE INDEX IF NOT EXISTS notices_board ON notices(board_id, removed_at);
CREATE INDEX IF NOT EXISTS notices_posted ON notices(posted);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    notice_id INTEGER NOT NULL REFERENCES notices(id),
    url TEXT NOT NULL,
    name TEXT,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | text | ocr | scan | empty | skipped | failed
    content_type TEXT,
    bytes INTEGER,
    pages INTEGER,
    text TEXT,
    fetched_at TEXT,
    error TEXT,
    UNIQUE (notice_id, url)
);
CREATE INDEX IF NOT EXISTS documents_status ON documents(status);
CREATE TABLE IF NOT EXISTS lookups (
    kind TEXT NOT NULL,             -- ares | place
    key TEXT NOT NULL,
    value TEXT,                     -- JSON
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);
"""


# Courts and prosecutors (all published under the Ministry of Justice) post mostly service of
# documents to named people: insolvency, probate, judgments. Indexing them would make a people
# search engine out of public notices, so their documents are not fetched and their notices
# are left out of search unless asked for.
PERSONAL_DATA_PUBLISHERS = ("Ministerstvo spravedlnosti",)
EXCLUDE_SQL = " AND COALESCE(b.publisher, '') NOT IN ({}) AND n.personal = 0".format(
    ",".join(f"'{p}'" for p in PERSONAL_DATA_PUBLISHERS))


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        self.readonly = readonly
        self.memo: dict[tuple[str, str], object] = {}  # lookups a read-only store cannot save
        if readonly:  # a snapshot nothing writes to (the hosted server): no locks, no migrations
            self.db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True,
                                      check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        board_cols = {r[1] for r in self.db.execute("PRAGMA table_info(boards)")}
        with self.db:
            for col in ("etag", "last_modified"):  # HTTP validators of the last full fetch
                if col not in board_cols:
                    self.db.execute(f"ALTER TABLE boards ADD COLUMN {col} TEXT")
            if "format" not in board_cols:  # ofn, or a web board format (webboards.py)
                self.db.execute("ALTER TABLE boards ADD COLUMN format TEXT NOT NULL DEFAULT 'ofn'")
        doc_cols = {r[1] for r in self.db.execute("PRAGMA table_info(documents)")}
        if "text_z" not in doc_cols:  # zlib text of documents whose notice came down
            with self.db:
                self.db.execute("ALTER TABLE documents ADD COLUMN text_z BLOB")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(notices)")}
        if "personal" not in cols:
            with self.db:
                self.db.execute("ALTER TABLE notices ADD COLUMN personal INTEGER NOT NULL DEFAULT 0")
            self.reclassify()

    def reclassify(self) -> int:
        rows = self.db.execute("SELECT id, title FROM notices").fetchall()
        flags = [(int(is_personal(r["title"])), r["id"]) for r in rows]
        with self.db:
            self.db.executemany("UPDATE notices SET personal=? WHERE id=?", flags)
            # documents of personal notices fetched before they were recognised: drop the text
            self.db.execute(
                "UPDATE documents SET text=NULL, status='skipped', error='personal notice'"
                " WHERE text IS NOT NULL AND notice_id IN (SELECT id FROM notices WHERE personal=1)")
        return sum(f for f, _ in flags)

    def close(self) -> None:
        self.db.close()

    # --- boards -----------------------------------------------------------------------------

    def upsert_boards(self, boards: Iterable[dict]) -> int:
        rows = [
            (b["id"], b.get("title"), b.get("publisher"), b.get("publisher_ico"), b["feed_url"],
             b.get("format", "ofn"), b.get("page_url"))
            for b in boards
        ]
        with self.db:
            self.db.executemany(
                "INSERT INTO boards (id, title, publisher, publisher_ico, feed_url, format,"
                " page_url) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET"
                " title=excluded.title, publisher=excluded.publisher,"
                " publisher_ico=excluded.publisher_ico, feed_url=excluded.feed_url,"
                " format=excluded.format, page_url=COALESCE(excluded.page_url, page_url)",
                rows,
            )
        return len(rows)

    def detailed_keys(self, board_id: str, retry_days: int = 15) -> set[str]:
        """Notices of a web board whose detail page needs no (more) visits: they have
        attachments, or two weeks of tries found none (some notices are plain text)."""
        return {r[0] for r in self.db.execute(
            "SELECT key FROM notices n WHERE board_id=? AND (EXISTS (SELECT 1 FROM documents d"
            " WHERE d.notice_id=n.id) OR first_seen < strftime('%Y-%m-%dT%H:%M:%S', 'now', ?))",
            (board_id, f"-{retry_days} days"))}

    def boards(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM boards ORDER BY id").fetchall()

    def record_validators(self, board_id: str, etag: str | None,
                          last_modified: str | None) -> None:
        with self.db:
            self.db.execute("UPDATE boards SET etag=?, last_modified=? WHERE id=?",
                            (etag, last_modified, board_id))

    def record_unchanged(self, board_id: str) -> None:
        """The feed answered 304 Not Modified: nothing to sync, the board is fine."""
        at = now()
        with self.db:
            self.db.execute("UPDATE boards SET last_fetch_at=?, last_ok_at=?, last_status='ok',"
                            " last_error=NULL WHERE id=?", (at, at, board_id))

    def record_failure(self, board_id: str, status: str, error: str | None) -> None:
        with self.db:
            self.db.execute(
                "UPDATE boards SET last_fetch_at=?, last_status=?, last_error=? WHERE id=?",
                (now(), status, (error or "")[:500], board_id),
            )

    # --- notices ----------------------------------------------------------------------------

    def sync_board(self, board_id: str, board: Board, seen_at: str | None = None) -> dict:
        """Upsert the feed's notices and mark the ones no longer on it as removed."""
        seen_at = seen_at or now()
        counts = {"new": 0, "updated": 0, "removed": 0, "returned": 0}
        with self.db:
            existing = {
                r["key"]: r
                for r in self.db.execute(
                    "SELECT id, key, removed_at FROM notices WHERE board_id=?", (board_id,)
                )
            }
            for n in board.notices:
                row = existing.get(n.key)
                values = (
                    n.iri, n.url, n.title, _iso(n.posted), _iso(n.relevant_until), n.ref_number,
                    json.dumps(list(n.agendas), ensure_ascii=False), int(is_personal(n.title)),
                )
                if row is None:
                    cur = self.db.execute(
                        "INSERT INTO notices (board_id, key, iri, url, title, posted,"
                        " relevant_until, ref_number, agendas, personal, first_seen, last_seen)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (board_id, n.key, *values, seen_at, seen_at),
                    )
                    notice_id = cur.lastrowid
                    counts["new"] += 1
                else:
                    notice_id = row["id"]
                    self.db.execute(
                        "UPDATE notices SET iri=?, url=?, title=?, posted=?, relevant_until=?,"
                        " ref_number=?, agendas=?, personal=?, last_seen=?, removed_at=NULL"
                        " WHERE id=?",
                        (*values, seen_at, notice_id),
                    )
                    counts["returned" if row["removed_at"] else "updated"] += 1
                self.db.executemany(
                    "INSERT OR IGNORE INTO documents (notice_id, url, name) VALUES (?, ?, ?)",
                    [(notice_id, d.url, d.name) for d in n.documents],
                )
            current = {n.key for n in board.notices}
            gone = [r["id"] for k, r in existing.items() if k not in current and not r["removed_at"]]
            self.db.executemany(
                "UPDATE notices SET removed_at=? WHERE id=?", [(seen_at, i) for i in gone]
            )
            counts["removed"] = len(gone)
            self.db.execute(
                "UPDATE boards SET last_fetch_at=?, last_ok_at=?, last_status='ok', last_error=NULL,"
                 " page_url=COALESCE(?, page_url), operator_ico=COALESCE(?, operator_ico),"
                " notice_count=? WHERE id=?",
                (seen_at, seen_at, board.page_url, board.operator_ico, len(board.notices),
                 board_id),
            )
        return counts

    # --- documents --------------------------------------------------------------------------

    def pending_documents(self, limit: int | None = None, include_personal: bool = False,
                          status: str = "pending", not_tried_since: str | None = None
                          ) -> list[sqlite3.Row]:
        sql = (
            "SELECT d.id, d.url, d.name, n.board_id FROM documents d JOIN notices n"
            " ON n.id = d.notice_id JOIN boards b ON b.id = n.board_id"
            " WHERE d.status=?"
            + (" AND COALESCE(d.fetched_at, '') < ?" if not_tried_since else "")
            + ("" if include_personal else EXCLUDE_SQL)
            # newest first; a mistyped date far in the future (5201-05-16) does not jump the queue
            # notices already taken down come last: their files often stay online for a while
            + " ORDER BY n.removed_at IS NOT NULL,"
            " CASE WHEN n.posted > date('now', '+1 day') THEN '' ELSE n.posted END"
            " DESC, d.id"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.db.execute(
            sql, (status, not_tried_since) if not_tried_since else (status,)).fetchall()

    def save_document(self, doc_id: int, **fields) -> None:
        fields["fetched_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.db:
            self.db.execute(f"UPDATE documents SET {cols} WHERE id=?", (*fields.values(), doc_id))

    # --- stats ------------------------------------------------------------------------------

    def stats(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchall()  # noqa: E731
        return {
            "boards": dict(q("SELECT COALESCE(last_status, 'never'), COUNT(*) FROM boards"
                             " GROUP BY 1")),
            "notices_current": q("SELECT COUNT(*) FROM notices WHERE removed_at IS NULL")[0][0],
            "notices_removed": q("SELECT COUNT(*) FROM notices WHERE removed_at IS NOT NULL")[0][0],
            "documents": dict(q("SELECT status, COUNT(*) FROM documents GROUP BY 1")),
        }


def _iso(d) -> str | None:
    return d.isoformat() if d else None
