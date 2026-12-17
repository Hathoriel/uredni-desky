"""Where each board's office sits, and where a place named in a question is.

The office: the feed's (or the catalog publisher's) IČO goes to ARES, the business register,
for its seat: municipality, district, region and RÚIAN address point. RÚIAN (ČÚZK's public
map service) turns the address point into coordinates. A place in a question: RÚIAN's
municipality layer, by name. Both are free, keyless public services; answers are cached.
"""

from __future__ import annotations

import json
import math
import re
import time

import httpx

from .lexical import strip_diacritics
from .sources import USER_AGENT
from .store import Store, now

ARES = "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}"
RUIAN = "https://ags.cuzk.cz/arcgis/rest/services/RUIAN/Prohlizeci_sluzba_nad_daty_RUIAN/MapServer"
ADDRESS_LAYER, MUNICIPALITY_LAYER, DISTRICT_LAYER = 1, 12, 15


def _cached(store: Store, kind: str, key: str):
    if (kind, key) in store.memo:
        return store.memo[(kind, key)]
    row = store.db.execute("SELECT value FROM lookups WHERE kind=? AND key=?", (kind, key)).fetchone()
    return json.loads(row["value"]) if row else None


def _cache(store: Store, kind: str, key: str, value) -> None:
    if store.readonly:  # the hosted snapshot is immutable: keep the answer for this process only
        store.memo[(kind, key)] = value
        return
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO lookups VALUES (?, ?, ?, ?)",
                         (kind, key, json.dumps(value, ensure_ascii=False), now()))


def _ruian(http: httpx.Client, layer: int, where: str, fields: str, geometry: bool) -> list[dict]:
    r = http.get(f"{RUIAN}/{layer}/query", params={
        "where": where, "outFields": fields, "returnGeometry": str(geometry).lower(),
        "outSR": 4326, "maxAllowableOffset": 0.005, "f": "json"})
    r.raise_for_status()
    return r.json().get("features", [])


def _centre(geometry: dict) -> tuple[float, float] | None:
    if "x" in geometry:
        return geometry["y"], geometry["x"]
    points = [pt for ring in geometry.get("rings", []) for pt in ring]
    if not points:
        return None
    return (sum(p[1] for p in points) / len(points), sum(p[0] for p in points) / len(points))


def valid_ico(ico: str | None) -> str | None:
    """An IČO with a correct check digit, zero-padded; feeds also carry '12345678' or 'XXXXX'."""
    digits = (ico or "").strip().zfill(8)
    if not (digits.isdigit() and len(digits) == 8) or digits == "00000000":
        return None
    total = sum(int(d) * w for d, w in zip(digits[:7], range(8, 1, -1), strict=True))
    check = (11 - total % 11) % 10
    return digits if check == int(digits[7]) and digits != "12345678" else None


def locate_boards(store: Store, pause: float = 0.2) -> dict:
    """Fill obec/okres/kraj/lat/lon for boards that have an IČO and no location yet."""
    rows = [
        (r["id"], valid_ico(r["operator_ico"]) or valid_ico(r["publisher_ico"]))
        for r in store.db.execute(
            "SELECT id, operator_ico, publisher_ico FROM boards WHERE lat IS NULL")
    ]
    counts = {"located": 0, "no_seat": 0, "no_ico": 0, "error": 0}
    with httpx.Client(timeout=30, headers={"user-agent": USER_AGENT}) as http:
        for board_id, ico in rows:
            if ico is None:
                counts["no_ico"] += 1
                continue
            seat = _cached(store, "ares", ico)
            if seat is None:
                try:
                    r = http.get(ARES.format(ico=ico))
                    seat = r.json().get("sidlo", {}) if r.status_code == 200 else {}
                    if seat.get("kodAdresnihoMista"):
                        feats = _ruian(http, ADDRESS_LAYER, f"kod={seat['kodAdresnihoMista']}",
                                       "kod", True)
                        if feats and (c := _centre(feats[0]["geometry"])):
                            seat["lat"], seat["lon"] = c
                    _cache(store, "ares", ico, seat)
                    time.sleep(pause)
                except (httpx.HTTPError, ValueError):
                    counts["error"] += 1
                    continue
            if not seat.get("nazevObce"):
                counts["no_seat"] += 1
                continue
            with store.db:
                store.db.execute(
                    "UPDATE boards SET obec=?, okres=?, kraj=?, lat=?, lon=? WHERE id=?",
                    (seat.get("nazevObce"), seat.get("nazevOkresu") or seat.get("nazevObce"),
                     seat.get("nazevKraje"), seat.get("lat"), seat.get("lon"), board_id),
                )
            counts["located"] += 1
    counts["branches"] = relocate_branches(store)
    return counts


_BRANCH = re.compile(
    r"\b(?:inspektorát|pracoviště|pobočka|expozitura|územní odbor|krajské ředitelství)"
    r"\s+(?:pro\s+)?(?P<place>[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^,;()]+?)\s*$")


def branch_place(title: str | None) -> str | None:
    """'Úřední deska SZPI - inspektorát Plzeň' -> 'Plzeň': a branch board whose office
    (one IČO for the whole country) would otherwise be placed at the headquarters."""
    m = _BRANCH.search(title or "")
    return m.group("place").strip() if m else None


def split_place(place: str) -> tuple[str, str | None]:
    """'Rudice, okres Blansko' / 'Rudice (okres Blansko)' -> ('Rudice', 'Blansko')."""
    m = re.match(r"^\s*(?P<name>[^,(]+?)\s*(?:,|\()\s*(?:okres\s+)?(?P<okres>[^,)]+?)\s*\)?\s*$",
                 place, flags=re.I)
    if m:
        return m.group("name"), m.group("okres")
    return place.strip(), None


def relocate_branches(store: Store) -> int:
    """Boards of one office's regional branches (same IČO, so ARES gives the headquarters)
    placed where the branch is, when its title names the place."""
    moved = 0
    for r in store.db.execute("SELECT id, title, obec FROM boards").fetchall():
        name = branch_place(r["title"])
        if not name or strip_diacritics(name.casefold()) == strip_diacritics((r["obec"] or "").casefold()):
            continue
        try:
            found = [p for p in find_place(store, name)
                     if strip_diacritics(p["name"].casefold()) == strip_diacritics(name.casefold())]
        except httpx.HTTPError:
            continue
        if not found:
            continue
        p = found[0]
        kraj = store.db.execute(
            "SELECT kraj, count(*) c FROM boards WHERE obec=? AND okres=? AND kraj IS NOT NULL"
            " GROUP BY kraj ORDER BY c DESC LIMIT 1", (p["name"], p["okres"])).fetchone()
        with store.db:
            store.db.execute("UPDATE boards SET obec=?, okres=?, kraj=?, lat=?, lon=? WHERE id=?",
                             (p["name"], p["okres"] or p["name"], kraj["kraj"] if kraj else None,
                              p["lat"], p["lon"], r["id"]))
        moved += 1
    return moved


def find_place(store: Store, name: str) -> list[dict]:
    """Municipalities called `name` (several share names: there are dozens of Lhotas)."""
    key = strip_diacritics(name.strip().casefold())
    if (hit := _cached(store, "place", key)) is not None:
        return hit
    safe = name.strip().replace("'", "''")
    with httpx.Client(timeout=30, headers={"user-agent": USER_AGENT}) as http:
        feats = _ruian(http, MUNICIPALITY_LAYER, f"nazev='{safe}'", "kod,nazev,okres", True)
        districts = {}
        if feats:
            codes = ",".join(str(f["attributes"]["okres"]) for f in feats if f["attributes"].get("okres"))
            if codes:
                for d in _ruian(http, DISTRICT_LAYER, f"kod in ({codes})", "kod,nazev", False):
                    districts[d["attributes"]["kod"]] = d["attributes"]["nazev"]
    places = []
    for f in feats:
        centre = _centre(f.get("geometry") or {})
        if centre:
            places.append({"name": f["attributes"]["nazev"], "code": f["attributes"]["kod"],
                           "okres": districts.get(f["attributes"].get("okres")),
                           "lat": centre[0], "lon": centre[1]})
    _cache(store, "place", key, places)
    return places


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))
