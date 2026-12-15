"""Parse notice board feeds published under the Czech open formal norm (OFN) "Úřední desky".

Spec: https://ofn.gov.cz/úřední-desky/2021-07-20/. Publishers follow it loosely: a field can be
a string or a {"cs": ...} map, a single object or a list, a date or a date-time. The parser
accepts all of those and never fails on one bad record.
"""

from __future__ import annotations

import hashlib
import html
from dataclasses import dataclass, field
from datetime import date
from typing import Any


@dataclass(frozen=True)
class Document:
    url: str
    name: str | None


@dataclass(frozen=True)
class Notice:
    key: str  # stable within one board: the notice IRI, else its URL, else a hash of its content
    iri: str | None
    url: str | None
    title: str
    posted: date | None
    relevant_until: date | None
    ref_number: str | None
    agendas: tuple[str, ...] = ()
    documents: tuple[Document, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Board:
    page_url: str | None
    operator_ico: str | None
    notices: list[Notice]


class NotABoard(ValueError):
    """The response is not an OFN notice board (HTML page, other JSON, error document)."""


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _clean(value: str) -> str:
    """Some vendors HTML-escape JSON strings ("&amp;" in URLs, "&quot;" in titles)."""
    return html.unescape(value).strip() if "&" in value else value.strip()


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return _clean(value) or None
    if isinstance(value, dict):
        for key in ("cs", "@value", "en"):
            if isinstance(value.get(key), str) and value[key].strip():
                return _clean(value[key])
        for v in value.values():
            if isinstance(v, str) and v.strip():
                return _clean(v)
    if isinstance(value, list):
        for item in value:
            if text := _text(item):
                return text
    return None


def _date(value: Any) -> date | None:
    """'Časový okamžik' carries `datum` or `datum_a_čas`; some feeds put a bare string."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        if value.get("nespecifikovaný") is True:
            return None
        value = value.get("datum") or value.get("datum_a_čas")
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _documents(value: Any) -> tuple[Document, ...]:
    docs = []
    for item in _as_list(value):
        if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].strip():
            docs.append(Document(url=_clean(item["url"]), name=_text(item.get("název"))))
    return tuple(docs)


def parse_notice(raw: dict) -> Notice | None:
    title = _text(raw.get("název"))
    iri = raw.get("iri") if isinstance(raw.get("iri"), str) else None
    url = _clean(raw["url"]) if isinstance(raw.get("url"), str) else None
    documents = _documents(raw.get("dokument"))
    if not (title or documents):
        return None
    posted = _date(raw.get("vyvěšení"))
    if iri or url:
        key = iri or url
    else:
        basis = "|".join([title or "", str(posted), *(d.url for d in documents)])
        key = "sha1:" + hashlib.sha1(basis.encode()).hexdigest()
    return Notice(
        key=key,
        iri=iri,
        url=url or (iri if iri and iri.startswith("http") else None),
        title=title or (documents[0].name or documents[0].url),
        posted=posted,
        relevant_until=_date(raw.get("relevantní_do")),
        ref_number=_text(raw.get("číslo_jednací")) or _text(raw.get("spisová_značka")),
        agendas=tuple(a for a in (_text(x.get("název")) for x in _as_list(raw.get("agenda"))
                                  if isinstance(x, dict)) if a),
        documents=documents,
    )


# One vendor exports the OFN structure with English keys; map them onto the norm's names.
_ENGLISH = {"Information": "informace", "Name": "název", "Url": "url", "Iri": "iri",
            "PublishedFrom": "vyvěšení", "PublishedTo": "relevantní_do", "Documents": "dokument",
            "Operator": "provozovatel", "IC": "ičo", "Page": "stránka", "Date": "datum",
            "DateTime": "datum_a_čas", "Type": "typ", "Context": "@context",
            "ReferenceNumber": "číslo_jednací"}


def _czech_keys(value: Any) -> Any:
    if isinstance(value, dict):
        out = {_ENGLISH.get(k, k): _czech_keys(v) for k, v in value.items()}
        if "Category" in value and "agenda" not in out:
            out["agenda"] = [{"název": _czech_keys(value["Category"])}]
        return out
    if isinstance(value, list):
        return [_czech_keys(v) for v in value]
    return value


def parse_board(payload: Any) -> Board:
    if isinstance(payload, dict) and "Information" in payload:
        payload = _czech_keys(payload)
    if isinstance(payload, list):  # a few feeds wrap the board in a JSON-LD @graph-like list
        payload = next((p for p in payload if isinstance(p, dict) and "informace" in p), None)
    if isinstance(payload, dict) and "@graph" in payload and "informace" not in payload:
        payload = next((p for p in _as_list(payload["@graph"])
                        if isinstance(p, dict) and "informace" in p), payload)
    if not isinstance(payload, dict):
        raise NotABoard("not a JSON object")
    if "informace" not in payload and payload.get("typ") != "Úřední deska":
        raise NotABoard("no 'informace' list")
    notices: dict[str, Notice] = {}
    for raw in _as_list(payload.get("informace")):
        if isinstance(raw, dict) and (notice := parse_notice(raw)):
            notices.setdefault(notice.key, notice)  # duplicates happen; keep the first
    operator = payload.get("provozovatel") if isinstance(payload.get("provozovatel"), dict) else {}
    return Board(
        page_url=payload.get("stránka") if isinstance(payload.get("stránka"), str) else None,
        operator_ico=_text(operator.get("ičo")),
        notices=list(notices.values()),
    )
