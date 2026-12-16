"""Find the notice board feeds listed in the National Open Data Catalog (data.gov.cz).

Boards are the datasets whose distribution conforms to the OFN "Úřední desky", plus datasets
titled or tagged "úřední deska" that forgot to declare it. The list comes from the catalog's
full dump (the public SPARQL endpoint is often down), loaded into an in-memory RDF store.
"""

from __future__ import annotations

import html
import json
import time
from pathlib import Path

import httpx

DUMP_URL = "https://data.gov.cz/soubor/nkod.trig"
OFN_MARK = "ofn.gov.cz/úřední-desky"
OFN_MARK_ENCODED = "ofn.gov.cz/%C3%BA%C5%99edn%C3%AD-desky"
USER_AGENT = ("Mozilla/5.0 (compatible; uredni-desky-harvester/0.2;"
              " +https://github.com/Hathoriel/uredni-desky)")

PREFIXES = """
PREFIX dcat: <http://www.w3.org/ns/dcat#>
PREFIX dct:  <http://purl.org/dc/terms/>
PREFIX foaf: <http://xmlns.com/foaf/0.1/>
"""


def download_dump(dest: Path, attempts: int = 20) -> None:
    """Stream the ~200 MB dump; data.gov.cz drops connections, so resume with HTTP Range."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.unlink(missing_ok=True)
    with httpx.Client(follow_redirects=True, timeout=120, headers={"user-agent": USER_AGENT}) as http:
        for attempt in range(1, attempts + 1):
            have = tmp.stat().st_size if tmp.exists() else 0
            headers = {"range": f"bytes={have}-"} if have else {}
            try:
                with http.stream("GET", DUMP_URL, headers=headers) as r:
                    r.raise_for_status()
                    with tmp.open("ab" if r.status_code == 206 else "wb") as f:
                        for chunk in r.iter_bytes():
                            f.write(chunk)
                tmp.replace(dest)
                return
            except httpx.TransportError:
                if attempt == attempts:
                    raise
                time.sleep(5)


def _is_board(title: str, keywords: set[str], conforms: set[str]) -> bool:
    if any(OFN_MARK in c or OFN_MARK_ENCODED in c for c in conforms):
        return True
    text = " ".join([title, *keywords]).casefold()
    return "úřední desk" in text or "uredni desk" in text


def _pairs(store, where: str) -> dict[str, list]:
    """subject -> objects; one small query per property (a single query joining them all
    multiplies titles x keywords x distributions and takes minutes)."""
    out: dict[str, list] = {}
    query = f"{PREFIXES} SELECT ?s ?o WHERE {{ {where} }}"
    for s, o in store.query(query, use_default_graph_as_union=True):
        out.setdefault(s.value, []).append(o)
    return out


def _czech(literals: list) -> str | None:
    for want in ("cs", None):
        for lit in literals:
            if getattr(lit, "language", None) == want:
                return html.unescape(lit.value).strip()
    return html.unescape(literals[0].value).strip() if literals else None


def boards_from_dump(dump: Path) -> list[dict]:
    import pyoxigraph as ox

    store = ox.Store()
    store.bulk_load(path=str(dump), format=ox.RdfFormat.TRIG)
    ds = "?s a dcat:Dataset ."
    titles = _pairs(store, f"{ds} ?s dct:title ?o")
    keywords = _pairs(store, f"{ds} ?s dcat:keyword ?o")
    conforms = _pairs(store, f"{ds} ?s dcat:distribution ?d . ?d dct:conformsTo ?o")
    downloads = _pairs(store, f"{ds} ?s dcat:distribution ?d . ?d dcat:downloadURL ?o")
    access = _pairs(store, f"{ds} ?s dcat:distribution ?d . ?d dcat:accessURL ?o")
    publishers = _pairs(store, f"{ds} ?s dct:publisher ?o")
    names = _pairs(store, "?s foaf:name ?o")
    boards = []
    for iri, title_lits in titles.items():
        title = _czech(title_lits) or ""
        kws = {k.value for k in keywords.get(iri, [])}
        conf = {c.value for c in conforms.get(iri, [])}
        if not _is_board(title, kws, conf):
            continue
        urls = sorted({u.value for u in downloads.get(iri, []) or access.get(iri, [])},
                      key=lambda u: (not u.endswith((".jsonld", ".json")), u))
        if not urls:
            continue
        pub = publishers.get(iri, [None])[0]
        pub_iri = pub.value if pub is not None else ""
        ico = pub_iri.rstrip("/").rsplit("/", 1)[-1]
        boards.append({
            "id": iri,
            "title": title,
            "publisher": _czech(names.get(pub_iri, [])),
            "publisher_ico": ico if ico.isdigit() else None,
            "feed_url": urls[0],
        })
    return sorted(boards, key=lambda b: b["id"])


def save_boards(boards: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(boards, ensure_ascii=False, indent=1))
