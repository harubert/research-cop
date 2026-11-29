"""Heuristic reference-list extraction without a model (fallback for the source check).

Works for author-year styles (APA, Harvard, DIN-like): finds the reference heading, splits entries at
lines that start with an author name, and reads year, title and DOI. Less precise than the model, but
enough to resolve DOIs and search Crossref.
"""
from __future__ import annotations

import re

from .sources import DOI_RE, clean_doi

HEADING = re.compile(r"^\s*(literatur(verzeichnis)?|quellen(verzeichnis)?|references|bibliography|literature|works cited)\s*:?\s*$", re.I)
STOP = re.compile(r"^\s*(anhang|appendix|anlage|autor(inn)?en|about the authors?)\b", re.I)
ENTRY_START = re.compile(r"^[A-ZÄÖÜÁÉÍÓÚŠŽ][\w'’\-]+(?:\s(?:von|van|de|der|del|da|la)?\s?[\w'’\-]+)?,\s+(?:[A-ZÄÖÜÁÉÍÓÚ]\.|[A-ZÄÖÜÁÉÍÓÚ][a-zäöüß]+)"
                         r"|^[A-ZÄÖÜ][^,()]{1,80}\(\d{4}[a-z]?[),]")
YEAR = re.compile(r"\((\d{4})[a-z]?(?:,[^)]*)?\)")


def _lines(pages: list[str]) -> list[str]:
    text = "\n".join(pages).replace("\r", "")
    lines = [l.strip() for l in text.split("\n")]
    start = None
    for i, l in enumerate(lines):
        if HEADING.match(l):
            start = i + 1          # last heading wins (the reference list is usually at the end)
    if start is None:
        return []
    out = []
    for l in lines[start:]:
        if STOP.match(l):
            break
        out.append(l)
    return out


def _entries(lines: list[str]) -> list[str]:
    entries, cur = [], ""
    for l in lines:
        if not l:
            continue
        if ENTRY_START.match(l) and cur and YEAR.search(cur):
            entries.append(cur); cur = l
        elif cur.endswith("-") and l[:1].islower():
            cur = cur[:-1] + l      # hyphenation at line end
        else:
            cur = (cur + " " + l).strip()
    if cur:
        entries.append(cur)
    return [e for e in entries if YEAR.search(e) and len(e) > 25]


def parse_entry(e: str) -> dict:
    m = YEAR.search(e)
    authors = e[:m.start()].strip(" .,") if m else ""
    rest = e[m.end():].lstrip(" .:") if m else e
    t = re.match(r"(.+?[.?!])(?:\s|$)", rest)
    title = (t.group(1) if t else rest)[:300].rstrip(".")
    d = DOI_RE.search(e.replace(" ", "")) if "10." in e else None
    after = rest[len(title):]
    typ = ("web" if ("http" in e and not d) else
           "journal" if re.search(r"\d+\s*\(\d+\)|,\s*\d+\s*,\s*\d+\s*[-–]\s*\d+", after) else
           "chapter" if re.search(r"\b(In|in):?\s", after) else "book")
    return {"title": title, "authors": authors, "year": m.group(1) if m else "", "doi": clean_doi(d.group(0)) if d else "", "type": typ}


def extract(pages: list[str]) -> list[dict]:
    return [parse_entry(e) for e in _entries(_lines(pages))][:500]
