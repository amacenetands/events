"""Match media leads against our crawled events (cache/memory.db `events`). Read-only."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .. import registry

DB = Path(__file__).resolve().parents[2] / "cache" / "memory.db"
_TRACK = re.compile(r"^(?:utm_.*|fbclid|gclid|mc_.*|ref)$", re.I)


def norm_url(u: str | None) -> str:
    """host(no www)+path(no trailing /)+non-tracking query; '' for empty or bare-homepage URLs."""
    if not u:
        return ""
    try:
        p = urlsplit(u.strip())
    except ValueError:
        return ""
    host = p.netloc.lower().removeprefix("www.")
    path = p.path.rstrip("/")
    if not host or not path:
        return ""
    q = "&".join(f"{k}={v}" for k, v in sorted(parse_qsl(p.query)) if not _TRACK.match(k))
    return f"{host}{path.lower()}" + (f"?{q}" if q else "")


_VEN_DROP = {"the", "theatre", "theater", "museum", "centre", "center", "london", "and"}


_GENERIC = {"garden", "gardens", "house", "park", "hall", "museum", "theatre", "centre", "london", "the", "and", "street",
            "road", "square", "market", "gallery", "club", "royal", "national", "city", "st", "great"}


def norm_venue(v: str | None) -> str:
    if not v:
        return ""
    v = re.sub(r"\(.*?\)", " ", v.lower().replace("&", " and "))
    toks = [t for t in re.findall(r"[a-z0-9]+", v) if t not in _VEN_DROP]
    return " ".join(toks)


def venue_eq(a: str | None, b: str | None) -> bool:
    """Same venue: the registry's venue_id verdict when it has one (Hampstead Heath ≠ Hampstead
    Theatre), else the token heuristic below."""
    same = registry.same_place(a, b) if a and b else None
    if same is not None:
        return same
    na, nb = norm_venue(a), norm_venue(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = set(na.split()), set(nb.split())
    if is_area_venue(a) or is_area_venue(b):
        return False
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    distinct = small - _GENERIC
    return small <= big and (len(distinct) >= 2 or (distinct == small and len(" ".join(small)) >= 6))


_SUFFIX = {"the", "theatre", "theater", "museum", "gallery", "centre", "center", "hall", "house", "park", "gardens", "london", "uk"}


def _vtoks(v: str) -> list[str]:
    v = re.sub(r"\(.*?\)", " ", v.lower().replace("&", " and "))
    return [t for t in re.findall(r"[a-z0-9]+", v) if t not in ("the", "and")]


def venue_map_eq(a: str | None, b: str | None) -> bool:
    """Strict, for canonical renaming: same registry venue_id when both resolve; else equal names, or
    one contains the other and the extra words are generic suffixes."""
    same = registry.same_place(a, b) if a and b else None
    if same is not None:
        return same
    if not a or not b or is_area_venue(a) or is_area_venue(b):
        return False
    for ca in {a, a.split(",")[0]}:
        for cb in {b, b.split(",")[0]}:
            ta, tb = _vtoks(ca), _vtoks(cb)
            if not ta or not tb:
                continue
            if ta == tb:
                return True
            small, big = (set(ta), set(tb)) if len(ta) <= len(tb) else (set(tb), set(ta))
            if small <= big and (big - small) <= _SUFFIX:
                return True
    return False


_TITLE_DROP = {"the", "a", "an", "tickets", "ticket", "family", "kids", "and", "at", "in", "of", "with", "for", "on", "to"}


def norm_title(t: str | None, venue: str | None = None) -> str:
    t = (t or "").lower()
    t = re.sub(r"\((?:family|kids|children'?s?)[^)]*\)", " ", t)
    t = re.sub(r"\b20\d\d(?:/\d\d)?\b", " ", t)
    for v in (venue,):
        if v:
            t = t.replace(v.lower(), " ")
    toks = [x for x in re.findall(r"[a-z0-9]+", t) if x not in _TITLE_DROP]
    return " ".join(toks)


def title_score(a: str, b: str) -> float:
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return 0.0
    ratio = SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(na.split()), set(nb.split())
    overlap = len(ta & tb) / min(len(ta), len(tb))
    return round(0.5 * ratio + 0.5 * overlap, 3)


# --- venue cleanup / London check ---------------------------------------------------
_PC_FULL = re.compile(r"\b([A-Z]{1,2})\d[A-Z\d]?\s*\d[A-Z]{2}\b")
_PC_OUT = re.compile(r"^([A-Z]{1,2})\d[A-Z\d]?$")
_STREET = re.compile(r"\b(?:street|st|road|rd|lane|avenue|ave|drive|close|terrace|row)$", re.I)
LONDON_PC = {"E", "EC", "N", "NW", "SE", "SW", "W", "WC", "BR", "CR", "DA", "EN", "HA", "IG", "KT", "RM", "SM", "TW", "UB"}
_NOT_LONDON = re.compile(
    r"\b(?:horsham|brighton|hove|surrey(?! (?:quays|docks))|kent(?!ish)|essex(?! (?:road|street|rd))|hertfordshire|sussex|"
    r"guildford|woking|epsom|reading|windsor|slough|watford|st\.? albans|luton|crawley|gatwick|maidstone|canterbury|"
    r"stratford-upon-avon|alfriston|drusillas?|southend|chelmsford|colchester|basildon|dartford|berkshire|buckinghamshire|oxfordshire|cambridge|"
    r"manchester|birmingham|bristol|liverpool|leeds|bath|cardiff|edinburgh|glasgow)\b", re.I)
_AREA = re.compile(r"\barea\b|^(?:near|around|across|various|multiple|citywide|city-wide|nationwide)\b|"
                   r"^(?:(?:central|east|west|north|south|greater|inner|outer)\s+)*london$|^various locations?$", re.I)


def clean_venue(v: str | None) -> str | None:
    """Strip street addresses, postcodes and ', London'; keep the place name (+ locality)."""
    if not v:
        return None
    segs = []
    for i, seg in enumerate(re.split(r"\s*,\s*", v.strip())):
        seg = _PC_FULL.sub(" ", seg)
        if i > 0 and _PC_OUT.match(seg.strip()):   # bare outward code ('E8'); never the first segment ('JW3')
            continue
        seg = " ".join(seg.split())
        if not seg or seg.lower() in ("london", "greater london", "uk", "england", "united kingdom"):
            continue
        if i > 0 and (re.match(r"^\d+[a-z]?\b", seg, re.I) or _STREET.search(seg)):
            continue
        if segs and segs[-1].lower() == seg.lower():
            continue
        segs.append(seg)
    return ", ".join(segs) or None


def _alias(s: str) -> str:
    s = s.lower().replace("&", " and ")
    return " ".join(t for t in re.findall(r"[a-z0-9]+", s) if t != "the")


def canonical_venue(venue: str | None, link_venue: str | None, names: list[str]) -> str | None:
    """venue_link domain match wins; else alias-equal to a known venue name; else the cleaned string."""
    if link_venue:
        return link_venue
    if not venue:
        return None
    for n in names:
        if venue_map_eq(venue, n):
            return n
    return venue


def is_area_venue(v: str | None) -> bool:
    return bool(v) and bool(_AREA.search(v.strip()))


def london_check(venue: str | None) -> bool | None:
    """True = London, False = clearly not, None = unknown."""
    if not venue:
        return None
    m = _PC_FULL.search(venue)
    if m:
        return m.group(1) in LONDON_PC
    if _NOT_LONDON.search(venue):
        return False
    return None


@dataclass
class Ev:
    title: str
    venue: str
    start: date
    end: date
    url: str
    source: str
    category: str = ""
    audience: str = ""
    kind: str = ""
    time: str = ""


def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def load_events(city: str = "london", db: Path | str = DB, since: date | None = None) -> list[Ev]:
    """All current rows of `city` (the store keeps only the latest crawl per event_key) ending on/after `since`."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT source, event_json FROM events WHERE city=?", (city,)).fetchall()
    finally:
        con.close()
    out = []
    for src, js in rows:
        if src.endswith("(media)"):   # leads ingested from media must not match themselves
            continue
        try:
            d = json.loads(js)
        except ValueError:
            continue
        s = _d(d.get("date"))
        if not s:
            continue
        e = _d(d.get("end_date")) or s
        if since and e < since:
            continue
        out.append(Ev(d.get("title") or "", d.get("venue") or src, s, e, d.get("url") or "", src,
                      d.get("category") or "", d.get("audience") or "", d.get("kind") or "", d.get("time") or ""))
    return out


@dataclass
class Match:
    status: str                 # matched:url matched:fuzzy ambiguous new:known_venue new:unknown_venue new:no_venue undated
    ev: Ev | None = None
    score: float = 0.0
    conflict: str = ""          # '' or reason


def _ranges_overlap(a0, a1, b0, b1, slack: int) -> bool:
    return a0 <= b1 + timedelta(days=slack) and b0 <= a1 + timedelta(days=slack)


def _conflict(lead: dict, ev: Ev, l0: date | None, l1: date | None) -> str:
    if l0 and not _ranges_overlap(l0, l1 or l0, ev.start, ev.end, 0):
        return f"date: lead {l0} vs ours {ev.start}" + (f"..{ev.end}" if ev.end != ev.start else "")
    if lead.get("family") and ev.audience == "adult":
        return f"audience: lead family vs ours adult ({ev.category})"
    return ""


def match_lead(lead: dict, events: list[Ev], known_venues: list[str]) -> Match:
    """lead keys used: title, venue, venue_link_venue, link, dates=(start,end)|None, family."""
    l0, l1 = lead.get("dates") or (None, None)
    l1 = l1 or l0
    venues = [v for v in (lead.get("venue"), lead.get("venue_link_venue")) if v]
    # tier 1: URL equality
    nu = norm_url(lead.get("link_final") or lead.get("link"))
    if nu:
        for ev in events:
            if norm_url(ev.url) == nu:
                return Match("matched:url", ev, 1.0, _conflict(lead, ev, l0, l1))
    # tier 2: venue + date + title
    best: tuple[float, Ev | None] = (0.0, None)
    if l0:
        for ev in events:
            if not _ranges_overlap(l0, l1, ev.start, ev.end, 1):
                continue
            same_v = any(venue_eq(v, ev.venue) or venue_eq(v, ev.source) for v in venues)
            if venues and not same_v:
                continue
            sc = title_score(norm_title(lead.get("title"), lead.get("venue")), norm_title(ev.title, ev.venue))
            if not venues:
                sc = sc if sc >= 0.85 else 0.0     # no venue: demand a near-identical title
            if sc > best[0]:
                best = (sc, ev)
    sc, ev = best
    if ev and sc >= 0.75:
        return Match("matched:fuzzy", ev, sc, _conflict(lead, ev, l0, l1))
    if ev and sc >= 0.5:
        return Match("ambiguous", ev, sc)
    # tier 3: new
    if not l0:
        return Match("undated")
    if not lead.get("venue_link_venue") and all(is_area_venue(v) for v in venues):
        return Match("new:no_venue")   # no venue, or only an area ('Fleet Street area')
    if any(venue_map_eq(v, k) for v in venues for k in known_venues):
        return Match("new:known_venue")
    return Match("new:unknown_venue")
