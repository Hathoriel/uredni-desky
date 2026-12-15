"""Recognise notices that exist to reach one named person.

Offices use the board to deliver documents to people they cannot reach otherwise (service by
public notice), to tell an owner a deed was registered, or to ask someone to pay a fee. Such
notices name the person, sometimes with a birth date and address. They are public for a
legal purpose, not to be searchable: they are kept out of documents, search and listings.
"""

from __future__ import annotations

import re

from .lexical import strip_diacritics

_PATTERNS = [
    r"doruc\w*\s+(\w+\s+){0,2}pisemnost",  # doručení (písemnosti), doručování písemnosti
    r"doruc\w*\s+verejnou\s+vyhlaskou",
    r"(ulozen\w*|prevz\w*|vyzved\w*)\s+(\w+\s+){0,2}pisemnost",
    r"oznameni\s+o\s+ulozeni",
    r"vyrozumeni\s+o\s+provedeni\s+vkladu",
    r"\broz\.\s",  # "NOVÁK JAN, roz. NOVÁK - výzva"
    r"\bnar\.\s*\d",  # "nar. 30.09.1967"
    r"\bdat\.\s*nar",
    r"\bbytem\b",
    r"\bexekuc",
    r"\binsolven",
    r"\bdedick",
    r"pozustalost",
]
_RE = re.compile("|".join(_PATTERNS))


def is_personal(title: str) -> bool:
    return bool(_RE.search(strip_diacritics(title.casefold())))
