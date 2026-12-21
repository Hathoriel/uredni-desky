"""Queries over the store and index, shared by the MCP server, the CLI and the evaluation."""

from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from functools import cached_property
from pathlib import Path

from pydantic import BaseModel, Field

from .embeddings import CachedEmbedder, SentenceTransformerEmbedder
from .index import Index, Passage, document_text
from .lexical import strip_diacritics
from .places import distance_km, find_place, split_place
from .store import EXCLUDE_SQL, PERSONAL_DATA_PUBLISHERS, Store

SNIPPET_CHARS = 400
TITLE_CHARS = 500  # a feed can put a whole document into a title
FIELD_CHARS = 200  # a reference number, an agenda, a document name
MAX_AGENDAS = 10
MAX_DOCUMENTS = 20  # listed per notice in results; get_notice lists them all


def read_now_enabled() -> bool:
    return os.environ.get("UREDNI_DESKY_READ_NOW", "1") != "0"


class DocumentRef(BaseModel):
    name: str | None
    url: str
    text_status: str = Field(description="text, ocr (scanned, read by OCR), scan (waiting for OCR), empty, skipped, "
                                         "failed or pending")
    hint: str | None = Field(None, exclude_if=lambda v: v is None,
                             description="How to get the text of a document not read yet")


class NoticeHit(BaseModel):
    notice_id: int
    title: str
    office: str = Field(description="Who posted it (the board's operator)")
    place: str | None = Field(description="Municipality, district and region of the office")
    posted: str | None
    relevant_until: str | None
    ref_number: str | None
    agendas: list[str]
    url: str | None = Field(description="The notice on the office's own board")
    documents: list[DocumentRef]
    snippet: str | None = Field(None, description="The passage that matched the query")
    distance_km: float | None = None
    removed: bool = False
    documents_total: int | None = Field(None, exclude_if=lambda v: v is None,
                                        description="All documents of the notice, when only "
                                                    "the first are listed: get_notice lists all")
    truncated: bool = Field(False, exclude_if=lambda v: not v,
                            description="Some fields were shortened (…); get_notice has more")


class NoticeDetail(NoticeHit):
    document_texts: list[dict] = Field(description="Extracted text of each document, trimmed")


class BoardInfo(BaseModel):
    office: str
    place: str | None
    notices: int | None
    status: str | None
    last_ok_at: str | None
    page_url: str | None
    feed_url: str


class PlaceFilter(BaseModel):
    name: str = Field(description="The place as understood, e.g. 'Rudice, okres Blansko'")
    matched_boards: int
    centre: dict | None = None
    radius_km: float | None = None
    other_candidates: list[dict] = Field(
        [], description="Other places of that name (or the district of that name): pass a "
                        "candidate's query as place to search there instead")


RECENCY_FLOOR = 0.6
NEAR_FLOOR = 0.7  # weight of a notice at the edge of the radius
PER_OFFICE = 3  # notices from one office before other offices get a turn
READ_NOW_DOCS = 3  # unread documents get_notice fetches itself, per call
READ_NOW_OCR_PAGES = 3  # of a scan, while an agent waits
UNREAD = ("pending", "scan")  # statuses get_notice reads on demand
UNREAD_HINT = "not read yet: get_notice with this notice_id downloads and reads it now"
READ_CACHE_SIZE = 500
_READ_CACHE: dict = {}  # document id -> Extracted, for a snapshot that cannot be written


def _norm(text: str | None) -> str:
    return strip_diacritics((text or "").casefold())


def _cut(text: str | None, limit: int) -> tuple[str | None, bool]:
    """The text shortened to `limit` characters (and an ellipsis), and whether it was."""
    if text is None or len(text) <= limit:
        return text, False
    return text[:limit] + "…", True


def share_budget(lengths: list[int], budget: int) -> list[int]:
    """Split `budget` characters across documents: each gets an equal share, and what a
    short document does not use goes to the longer ones (so the first long PDF cannot eat
    the whole budget and leave the others empty)."""
    shares = [0] * len(lengths)
    left = sorted(range(len(lengths)), key=lambda i: lengths[i])
    while left:
        fair = budget // len(left)
        i = left.pop(0)
        shares[i] = min(lengths[i], fair)
        budget -= shares[i]
    return shares


_WORD = re.compile(r"[^\W\d_]{3,}")


def graphic_hint(status: str | None, text: str, pages: int | None) -> str | None:
    """A document whose content is mostly a picture (a drawing, map, plan, photo): little
    or no readable text for its pages. The agent should look at the file itself."""
    if status == "empty":
        return ("No text could be read: the document is probably an image (a drawing, map, "
                "plan or photo). Open the url to see it.")
    if status not in ("text", "ocr") or not pages:
        return None
    words = _WORD.findall(text)
    readable = sum(len(w) for w in words)
    if readable < 120 * pages:  # a typed page holds 1 500+ letters; a drawing a few labels
        return (f"Little readable text for its {pages} page(s): the content is probably "
                "graphical (a drawing, map or plan, e.g. the traffic signs of a road change). "
                "Open the url to see it; the text here is OCR noise or labels only.")
    return None


class NoticeService:
    def __init__(self, data: Path, readonly: bool | None = None) -> None:
        """readonly (UREDNI_DESKY_READONLY=1): serve a snapshot without writing to it."""
        if readonly is None:
            readonly = os.environ.get("UREDNI_DESKY_READONLY") == "1"
        self.data = data
        self.readonly = readonly
        self.store = Store(data / "desky.sqlite", readonly=readonly)

    @cached_property
    def embedder(self):
        """None with UREDNI_DESKY_DENSE=0: BM25 only, no 1+ GB model in memory."""
        if os.environ.get("UREDNI_DESKY_DENSE", "1") == "0":
            return None
        if self.readonly:
            return SentenceTransformerEmbedder()
        return CachedEmbedder(SentenceTransformerEmbedder(), self.data / "embeddings.sqlite")

    @property
    def index(self) -> Index:
        """The index, reloaded when a scheduled update has swapped in a new one."""
        if "_index" in self.__dict__ and "_index_stamp" not in self.__dict__:
            return self.__dict__["_index"]  # set directly (tests)
        meta = self.data / "index" / "meta.json"
        stamp = meta.stat().st_mtime_ns
        if self.__dict__.get("_index_stamp") != stamp:
            self.__dict__["_index"] = Index.load(self.data / "index", self.embedder)
            self.__dict__["_index_stamp"] = stamp
        return self.__dict__["_index"]

    # --- filters ----------------------------------------------------------------------------

    def boards_for_place(self, place: str, radius_km: float | None = None
                         ) -> tuple[set[str], PlaceFilter]:
        """Boards of the offices in `place`.

        A bare name is a municipality first ("Blansko" is the town, "okres Blansko" the
        district). Several municipalities share a name (three Adamovs): the one whose boards
        carry the most notices is taken, the others are listed in other_candidates as
        "Adamov, okres Kutná Hora", a form this accepts too.
        """
        rows = self.store.db.execute(
            "SELECT id, title, publisher, obec, okres, kraj, lat, lon, notice_count FROM boards"
        ).fetchall()
        name, okres = split_place(place)
        if radius_km:
            return self._boards_near(rows, place, name, okres, radius_km)
        kind = None
        if m := re.match(r"^(okres|kraj|obec|město|mesto)\s+(.+)$", name.strip(), flags=re.I):
            kind, name = m.group(1).casefold(), m.group(2)
            kind = {"mesto": "obec", "město": "obec"}.get(kind, kind)
        want = _norm(name.strip())
        if okres:
            want_okres = _norm(re.sub(r"^okres\s+", "", okres, flags=re.I))
            ids = {r["id"] for r in rows
                   if _norm(r["obec"]) == want and _norm(r["okres"]) == want_okres}
            return ids, PlaceFilter(name=place, matched_boards=len(ids))
        towns: dict[tuple, list] = {}
        if kind in (None, "obec"):
            for r in rows:
                if _norm(r["obec"]) == want:
                    towns.setdefault((r["obec"], r["okres"]), []).append(r)
        districts = [r for r in rows if _norm(r["okres"]) == want] if kind in (None, "okres") \
            else []
        if towns:
            ranked = sorted(towns.items(), key=lambda kv: -sum(r["notice_count"] or 0
                                                               for r in kv[1]))
            (town, town_okres), chosen = ranked[0]
            others = [{"query": f"{t}, okres {o}", "okres": o, "boards": len(bs)}
                      for (t, o), bs in ranked[1:]]
            if districts and kind is None:
                others.append({"query": f"okres {districts[0]['okres']}",
                               "boards": len(districts)})
            return ({r["id"] for r in chosen},
                    PlaceFilter(name=f"{town}, okres {town_okres}" if town_okres else town,
                                matched_boards=len(chosen), other_candidates=others))
        if districts:
            return ({r["id"] for r in districts},
                    PlaceFilter(name=f"okres {districts[0]['okres']}",
                                matched_boards=len(districts)))
        # a region ("Jihomoravský kraj") or an office by name ("Ministerstvo vnitra"):
        # whole words only, so "Plzeň" is not "Plzeňský kraj" or "Plzeň-jih"
        pattern = re.compile(rf"(?<![\w-]){re.escape(want)}(?![\w-])") if want else None
        ids = set()
        for r in rows:
            fields = [r["kraj"]] if kind == "kraj" else [r["obec"], r["okres"], r["kraj"],
                                                          r["title"], r["publisher"]]
            if pattern and any(pattern.search(_norm(f)) for f in fields):
                ids.add(r["id"])
        return ids, PlaceFilter(name=place, matched_boards=len(ids))

    def _boards_near(self, rows, place: str, name: str, okres: str | None,
                     radius_km: float) -> tuple[set[str], PlaceFilter]:
        candidates = find_place(self.store, name)
        if okres:
            want = _norm(re.sub(r"^okres\s+", "", okres, flags=re.I))
            candidates = [c for c in candidates if _norm(c.get("okres")) == want]
        if not candidates:
            return set(), PlaceFilter(name=place, matched_boards=0, radius_km=radius_km)
        notices: dict[tuple, int] = {}
        for r in rows:
            key = (_norm(r["obec"]), _norm(r["okres"]))
            notices[key] = notices.get(key, 0) + (r["notice_count"] or 0)
        # the namesake with a covered board (and the most notices) first; RÚIAN order otherwise
        candidates = sorted(candidates, key=lambda c: -notices.get(
            (_norm(c["name"]), _norm(c.get("okres"))), 0))
        centre = candidates[0]
        ids = {r["id"] for r in rows if r["lat"] is not None
               and distance_km(centre["lat"], centre["lon"], r["lat"], r["lon"]) <= radius_km}
        others = [{"query": f"{c['name']}, okres {c['okres']}", **c} for c in candidates[1:6]]
        return ids, PlaceFilter(name=f"{centre['name']}, okres {centre['okres']}"
                                if centre.get("okres") else place,
                                matched_boards=len(ids), radius_km=radius_km, centre=centre,
                                other_candidates=others)

    def _notice_ids(self, board_ids: set[str] | None, posted_after: str | None,
                    include_removed: bool) -> set[int] | None:
        if board_ids is None and not posted_after and include_removed:
            return None
        sql = "SELECT n.id FROM notices n JOIN boards b ON b.id = n.board_id WHERE 1=1"
        sql, args = sql + EXCLUDE_SQL, []
        if not include_removed:
            sql += " AND n.removed_at IS NULL"
        if posted_after:
            sql += " AND n.posted >= ?"
            args.append(posted_after)
        if board_ids is not None:
            if not board_ids:
                return set()
            sql += f" AND n.board_id IN ({','.join('?' * len(board_ids))})"
            args.extend(board_ids)
        return {r[0] for r in self.store.db.execute(sql, args)}

    # --- results ----------------------------------------------------------------------------

    def _hits(self, ids: list[int], centre: dict | None = None,
              passages: dict[int, Passage] | None = None,
              all_documents: bool = False) -> list[NoticeHit]:
        """Fields are shortened so that one feed's oversized notice cannot bloat a list of
        results; all_documents (get_notice) lists every document instead of the first ones."""
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = {r["id"]: r for r in self.store.db.execute(
            "SELECT n.*, b.publisher, b.title AS board_title, b.obec, b.okres, b.kraj, b.lat,"
            f" b.lon FROM notices n JOIN boards b ON b.id = n.board_id WHERE n.id IN ({marks})",
            ids)}
        docs: dict[int, list[DocumentRef]] = {}
        cut_names: set[int] = set()
        for d in self.store.db.execute(
                f"SELECT notice_id, name, url, status FROM documents WHERE notice_id IN ({marks})"
                " ORDER BY id", ids):
            name, cut = _cut(d["name"], FIELD_CHARS)
            if cut:
                cut_names.add(d["notice_id"])
            docs.setdefault(d["notice_id"], []).append(
                DocumentRef(name=name, url=d["url"], text_status=d["status"]))
        hits = []
        for nid in ids:
            r = rows.get(nid)
            if r is None:
                continue
            place = ", ".join(dict.fromkeys(p for p in (r["obec"], f"okres {r['okres']}"
                                                         if r["okres"] else None, r["kraj"]) if p))
            snippet = None
            if passages and nid in passages:
                text = passages[nid].text
                snippet = text[:SNIPPET_CHARS] + ("…" if len(text) > SNIPPET_CHARS else "")
            dist = None
            if centre and r["lat"] is not None:
                dist = round(distance_km(centre["lat"], centre["lon"], r["lat"], r["lon"]), 1)
            title, cut_title = _cut(r["title"], TITLE_CHARS)
            ref_number, cut_ref = _cut(r["ref_number"], FIELD_CHARS)
            agendas_all = json.loads(r["agendas"] or "[]")
            agendas = [_cut(a, FIELD_CHARS) for a in agendas_all[:MAX_AGENDAS]]
            documents = docs.get(nid, [])
            total = None
            if not all_documents and len(documents) > MAX_DOCUMENTS:
                documents, total = documents[:MAX_DOCUMENTS], len(documents)
            truncated = (cut_title or cut_ref or len(agendas_all) > MAX_AGENDAS
                         or any(c for _, c in agendas) or nid in cut_names or total is not None)
            hits.append(NoticeHit(
                notice_id=nid, title=title,
                office=r["board_title"] if (r["publisher"] or "").startswith("Ministerstvo sprav")
                else (r["publisher"] or r["board_title"] or "?"),
                place=place or None, posted=r["posted"], relevant_until=r["relevant_until"],
                ref_number=ref_number, agendas=[a for a, _ in agendas],
                url=r["url"], documents=documents, snippet=snippet, distance_km=dist,
                removed=r["removed_at"] is not None, documents_total=total, truncated=truncated,
            ))
            # never promised for what get_notice does not read: personal notices and courts
            if (read_now_enabled() and not r["personal"]
                    and r["publisher"] not in PERSONAL_DATA_PUBLISHERS):
                for ref in hits[-1].documents:
                    if ref.text_status in UNREAD:
                        ref.hint = UNREAD_HINT
        return hits

    # --- operations -------------------------------------------------------------------------

    def search(self, query: str, *, place: str | None = None, radius_km: float | None = None,
               posted_after: str | None = None, include_removed: bool = False, limit: int = 10,
               max_per_office: int | None = None, offset: int = 0
               ) -> tuple[list[NoticeHit], PlaceFilter | None]:
        """max_per_office: a hard cap per office (1 = one notice from each office, for a
        question over a whole district). Without it, one office gets at most PER_OFFICE
        places before the others and only then the rest. offset pages through the ranking."""
        board_ids, pf = (self.boards_for_place(place, radius_km) if place else (None, None))
        allowed = self._notice_ids(board_ids, posted_after, include_removed=include_removed)
        want = offset + limit
        pool = max(want * 6, 60) if not max_per_office else max(want * 20 // max_per_office, 300)
        ranked = self._prefer_recent(self.index.search(query, limit=pool, allowed=allowed))
        if pf and pf.centre and pf.radius_km:
            ranked = self._prefer_near(ranked, pf.centre, pf.radius_km)
        ranked = self._diversify(ranked, want, cap=max_per_office)[offset:]
        passages = {nid: p for nid, _, p in ranked}
        return self._hits([nid for nid, _, _ in ranked], pf.centre if pf else None,
                          passages), pf

    def _offices(self, ids: list[int]) -> dict[int, tuple]:
        marks = ",".join("?" * len(ids))
        return {r[0]: (r[1], r[2], r[3]) for r in self.store.db.execute(
            "SELECT n.id, coalesce(b.publisher, b.title), b.lat, b.lon FROM notices n"
            f" JOIN boards b ON b.id = n.board_id WHERE n.id IN ({marks})", ids)}

    def _prefer_near(self, ranked: list, centre: dict, radius_km: float) -> list:
        """Within a radius, nearer offices first among similar matches: the weight falls
        from 1 at the centre to NEAR_FLOOR at the edge of the radius."""
        if not ranked:
            return ranked
        offices = self._offices([r[0] for r in ranked])

        def weight(nid: int) -> float:
            _, lat, lon = offices.get(nid, (None, None, None))
            if lat is None:
                return NEAR_FLOOR
            d = distance_km(centre["lat"], centre["lon"], lat, lon)
            return 1 - (1 - NEAR_FLOOR) * min(d / radius_km, 1)

        return sorted(((nid, score * weight(nid), p) for nid, score, p in ranked),
                      key=lambda r: -r[1])

    def _diversify(self, ranked: list, limit: int, cap: int | None = None) -> list:
        """At most PER_OFFICE notices from one office before others get a turn, so a big
        city with several boards (Brno) does not fill every place. If there are not enough
        other offices, the rest is filled in rank order."""
        if not ranked:
            return ranked
        offices = self._offices([r[0] for r in ranked])
        taken, rest, count = [], [], {}
        for r in ranked:
            office = offices.get(r[0], (None,))[0]
            if count.get(office, 0) < (cap or PER_OFFICE):
                count[office] = count.get(office, 0) + 1
                taken.append(r)
            else:
                rest.append(r)
        return (taken if cap else taken + rest)[:limit]

    def _prefer_recent(self, ranked: list) -> list:
        """Re-rank so that, among similar matches, current notices come first.

        Some boards keep items "permanently" (valid until 2222), so a 2016 notice can match as
        well as last week's. Relevance still dominates: a notice's score is multiplied by a
        weight that falls from 1 (posted today) to 0.6 (a year old) and stays there. The
        weighted scores are returned, so _prefer_near multiplies its weight into them.
        """
        if not ranked:
            return ranked
        marks = ",".join("?" * len(ranked))
        posted = dict(self.store.db.execute(
            f"SELECT id, posted FROM notices WHERE id IN ({marks})", [r[0] for r in ranked]))
        today = date.today()

        def weight(nid: int) -> float:
            try:
                age = (today - date.fromisoformat((posted.get(nid) or "")[:10])).days
            except ValueError:
                return RECENCY_FLOOR
            return 1 - (1 - RECENCY_FLOOR) * min(max(age, 0), 365) / 365

        # the weighted score is kept, so later weights (distance) multiply it
        return sorted(((nid, score * weight(nid), p) for nid, score, p in ranked),
                      key=lambda r: -r[1])

    def latest(self, *, place: str | None = None, radius_km: float | None = None,
               days: int = 14, limit: int = 30) -> tuple[list[NoticeHit], PlaceFilter | None]:
        board_ids, pf = (self.boards_for_place(place, radius_km) if place else (None, None))
        since = (date.today() - timedelta(days=days)).isoformat()
        allowed = self._notice_ids(board_ids, since, include_removed=False)
        if not allowed:
            return [], pf
        marks = ",".join("?" * len(allowed))
        ids = [r[0] for r in self.store.db.execute(
            f"SELECT id FROM notices WHERE id IN ({marks}) ORDER BY posted DESC, id DESC"
            f" LIMIT {int(limit)}", list(allowed))]
        return self._hits(ids, pf.centre if pf else None), pf

    def notice(self, notice_id: int, max_chars: int = 20_000, document: int | None = None,
               offset: int = 0) -> NoticeDetail | None:
        """The notice and the text of its documents, or of one of them (document, from 1)
        starting at a character offset: how a text longer than max_chars is read to its end."""
        hits = self._hits([notice_id], all_documents=True)
        if not hits:
            return None
        rows = self.store.db.execute(
            "SELECT id, name, url, status, pages, text, text_z, error FROM documents WHERE notice_id=?"
            " ORDER BY id", (notice_id,)).fetchall()
        numbered = list(enumerate(rows, 1))
        if document is not None:
            if not 1 <= document <= len(rows):
                raise ValueError(f"Notice {notice_id} has {len(rows)} document(s), "
                                 f"there is no document {document}.")
            numbered = [numbered[document - 1]]
        elif offset and len(rows) > 1:
            raise ValueError("offset needs document: the number of the document to continue.")
        rows = [d for _, d in numbered]
        fresh = self._read_now(notice_id, rows)
        texts, bodies = [], []
        for number, d in numbered:
            entry = {"document": number, "name": d["name"], "url": d["url"], "status": d["status"],
                     "pages": d["pages"]}
            if d["error"] and d["status"] not in ("text", "ocr"):
                entry["error"] = d["error"]  # why the scheduled run could not read it
            text = document_text(d) or ""
            if d["id"] in fresh:
                got = fresh[d["id"]]
                text = got.text or ""
                entry.update(status=got.status, pages=got.pages, read_now=True)
                entry.pop("error", None)
                if got.error:  # e.g. the office's server did not answer: say so, not just "failed"
                    entry["error"] = got.error
                if got.status == "ocr" and got.pages and got.pages > READ_NOW_OCR_PAGES:
                    entry["note"] = (f"scan: only the first {READ_NOW_OCR_PAGES} of {got.pages}"
                                     " pages read now; the full text comes with the weekly run")
            if hint := graphic_hint(entry["status"], text, entry["pages"]):
                entry["hint"] = hint
            texts.append(entry)
            bodies.append(text)
        shares = share_budget([max(len(t) - offset, 0) for t in bodies], max_chars)
        for entry, text, share in zip(texts, bodies, shares, strict=True):
            end = offset + share
            entry.update(chars=len(text), text=text[offset:end], truncated=end < len(text))
            if end < len(text):
                entry["next_offset"] = end
        hit = hits[0]
        for ref in hit.documents:  # keep the summary in step with what was just read
            for d in rows:
                if d["id"] in fresh and d["url"] == ref.url and fresh[d["id"]].text:
                    ref.text_status = fresh[d["id"]].status
            ref.hint = None  # this is the call the hint asks for
        return NoticeDetail(**hit.model_dump(), document_texts=texts)

    def _read_now(self, notice_id: int, rows) -> dict:
        """Documents the scheduled run has not read yet, fetched and read now (a few, in
        parallel). Never for notices addressed to a person or from courts: those are not
        read at all. Kept in the store when it is writable, else in memory."""
        if not read_now_enabled():
            return {}
        from .documents import permanent_failure

        # a failed document is tried again unless the failure was for good (e.g. HTTP 404)
        waiting = [d for d in rows if d["status"] in UNREAD or (
            d["status"] == "failed" and not permanent_failure(d["error"]))][:READ_NOW_DOCS]
        if not waiting:
            return {}
        allowed = self.store.db.execute(
            "SELECT 1 FROM notices n JOIN boards b ON b.id = n.board_id WHERE n.id=?"
            + EXCLUDE_SQL, (notice_id,)).fetchone()
        if not allowed:
            return {}
        out = {d["id"]: _READ_CACHE[d["id"]] for d in waiting if d["id"] in _READ_CACHE}
        todo = [d for d in waiting if d["id"] not in out]
        if todo:
            from concurrent.futures import ThreadPoolExecutor

            from .documents import read_now

            with ThreadPoolExecutor(len(todo)) as pool:
                results = pool.map(lambda d: read_now(d["url"], d["name"], READ_NOW_OCR_PAGES),
                                   todo)
                for d, got in zip(todo, results, strict=True):
                    out[d["id"]] = got
                    if got.status not in ("text", "ocr", "empty"):
                        continue  # a timeout now is no reason to skip it in the next run
                    partial = got.status == "ocr" and (got.pages or 0) > READ_NOW_OCR_PAGES
                    if self.readonly or partial:
                        _READ_CACHE[d["id"]] = got
                        while len(_READ_CACHE) > READ_CACHE_SIZE:
                            _READ_CACHE.pop(next(iter(_READ_CACHE)))
                    else:
                        self.store.save_document(d["id"], status=got.status, text=got.text,
                                                 pages=got.pages)
        return out

    def boards_summary(self, place: str | None = None, radius_km: float | None = None
                       ) -> tuple[list[BoardInfo], dict, PlaceFilter | None]:
        """The boards, a count by feed status (ok / broken) and how the place was understood."""
        ids, pf = self.boards_for_place(place, radius_km) if place else (None, None)
        boards = self.boards(ids=ids)
        by_status: dict[str, int] = {}
        for b in boards:
            by_status[b.status or "never fetched"] = by_status.get(b.status or "never fetched",
                                                                     0) + 1
        ok = by_status.get("ok", 0)
        summary = {"boards": len(boards), "ok": ok, "broken": len(boards) - ok,
                   "by_status": by_status}
        return boards, summary, pf

    def boards(self, place: str | None = None, radius_km: float | None = None,
               ids: set[str] | None = None) -> list[BoardInfo]:
        if ids is None and place:
            ids = self.boards_for_place(place, radius_km)[0]
        out = []
        for r in self.store.db.execute("SELECT * FROM boards ORDER BY publisher, title"):
            if ids is not None and r["id"] not in ids:
                continue
            place_txt = ", ".join(p for p in (r["obec"], r["kraj"]) if p) or None
            office = r["title"] if (r["publisher"] or "").startswith("Ministerstvo sprav") \
                else (r["publisher"] or r["title"])
            out.append(BoardInfo(office=office or "?", place=place_txt,
                                 notices=r["notice_count"], status=r["last_status"],
                                 last_ok_at=r["last_ok_at"], page_url=r["page_url"],
                                 feed_url=r["feed_url"]))
        return out
