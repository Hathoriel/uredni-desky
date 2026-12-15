"""Abbreviations Czech offices write in notice titles, spelled out for search.

People ask about "čistírna odpadních vod" or "vysoké napětí"; the title says "ČOV" or "VN".
Expanding them in passages and queries lets both BM25 and the embedding model match.
"""

from __future__ import annotations

import re

# Upper-case abbreviations match case-sensitively, so "VN" does not hit "vn" in a word.
ABBREVIATIONS = {
    "ČOV": "čistírna odpadních vod",
    "VVN": "velmi vysoké napětí elektřina",
    "VN": "vysoké napětí elektřina",
    "NN": "nízké napětí elektřina",
    "RD": "rodinný dům",
    "MK": "místní komunikace silnice",
    "OOP": "opatření obecné povahy",
    "JES": "jednotné environmentální stanovisko",
    "EIA": "posouzení vlivů na životní prostředí",
    "ZTV": "technická infrastruktura inženýrské sítě",
    "DIO": "dopravně inženýrské opatření",
    "MÚP": "místní úprava provozu",
    "PÚP": "přechodná úprava provozu",
    "ÚP": "územní plán",
    "ŘSD": "Ředitelství silnic a dálnic",
    "SÚS": "správa a údržba silnic",
    "NP": "nebytový prostor",
    "FVE": "fotovoltaická elektrárna",
    "BESS": "bateriové úložiště elektřiny",
    "TČ": "tepelné čerpadlo",
    "VŘ": "výběrové řízení",
    "VZ": "veřejná zakázka",
    "OZV": "obecně závazná vyhláška",
    "ZM": "zastupitelstvo města",
    "RM": "rada města",
    "VaK": "vodovod a kanalizace",
}
# Lower-case ones are matched regardless of case.
ABBREVIATIONS_ANY_CASE = {
    "k.ú.": "katastrální území",
    "p.p.č.": "pozemková parcela pozemek",
    "p.č.": "parcela pozemek",
    "parc.č.": "parcela pozemek",
    "parc. č.": "parcela pozemek",
    "nbp": "nebytový prostor",
    "č.p.": "číslo popisné",
    "čp.": "číslo popisné",
}


def _pattern(abbr: str) -> str:
    return rf"(?<!\w){re.escape(abbr)}(?!\w)" if abbr[-1].isalnum() else \
        rf"(?<!\w){re.escape(abbr)}"


_CASED = [(re.compile(_pattern(a)), full) for a, full in ABBREVIATIONS.items()]
_ANY = [(re.compile(_pattern(a), re.I), full) for a, full in ABBREVIATIONS_ANY_CASE.items()]


def expand(text: str) -> str:
    """The text with the spelled-out form of each abbreviation it contains appended."""
    extra = []
    for pattern, full in _CASED + _ANY:
        if full not in extra and pattern.search(text):
            extra.append(full)
    return f"{text} ({'; '.join(extra)})" if extra else text
