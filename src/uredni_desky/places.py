"""Where each board's office sits, and where a place named in a question is.

The office: the feed's (or the catalog publisher's) IČO goes to ARES, the business register,
for its seat: municipality, district, region and RÚIAN address point. RÚIAN (ČÚZK's public
map service) turns the address point into coordinates. A place in a question: RÚIAN's
municipality layer, by name. Both are free, keyless public services; answers are cached.
"""

from __future__ import annotations

import json
import math
import time

import httpx

from .lexical import strip_diacritics
from .sources import USER_AGENT
from .store import Store, now

ARES = "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/{ico}"
RUIAN = "https://ags.cuzk.cz/arcgis/rest/services/RUIAN/Prohlizeci_sluzba_nad_daty_RUIAN/MapServer"
ADDRESS_LAYER, MUNICIPALITY_LAYER, DISTRICT_LAYER = 1, 12, 15


def _cached(store: Store, kind: str, key: str):
    row = store.db.execute("SELECT value FROM lookups WHERE kind=? AND key=?", (kind, key)).fetchone()
    return json.loads(row["value"]) if row else None


def _cache(store: Store, kind: str, key: str, value) -> None:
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


def locate_boards(store: Store, pause: float = 0.2) -> dict:
    """Fill obec/okres/kraj/lat/lon for boards that have an IČO and no location yet."""
    rows = store.db.execute(
        "SELECT id, COALESCE(operator_ico, publisher_ico) AS ico FROM boards"
        " WHERE lat IS NULL AND COALESCE(operator_ico, publisher_ico) IS NOT NULL"
    ).fetchall()
    counts = {"located": 0, "no_seat": 0, "error": 0}
    with httpx.Client(timeout=30, headers={"user-agent": USER_AGENT}) as http:
        for row in rows:
            ico = row["ico"].strip().zfill(8)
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
                     seat.get("nazevKraje"), seat.get("lat"), seat.get("lon"), row["id"]),
                )
            counts["located"] += 1
    return counts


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
