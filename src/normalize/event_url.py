"""How specific an event link is, and which of several links to show.

Levels (higher = better), see `url_level`:
  3  specific   the event's own page (detail page, ticket page, an article about it)
  2  search     a site search for the title — one click from the event
  1  generic    a site root, a listing / discover URL, or a URL one source gives ≥ 2
                different titles (a listing page, a round-up article)
  0  conflict   a URL whose slug names a different event (≥ 2 meaningful slug tokens,
                none shared with the title) — a media lead's link to the wrong card
 -1  none       empty / not http(s)

`pick_url` chooses among candidates by level, then by the candidate's trust rank (the venue's
own row first), then input order. Every merge (build, crawl-time event_key dedupe, cluster
and legacy cross-source dedupe, the planner) goes through it, so a generic link never wins
while a better one exists.
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from functools import lru_cache
from typing import Iterable
from urllib.parse import parse_qsl, unquote, urlsplit

__all__ = ["canon", "is_root", "is_listing_path", "is_search_url", "slug_conflict", "generic_keys",
           "url_level", "pick_url", "config_listing_keys", "GENERIC", "SPECIFIC"]

SPECIFIC, SEARCH, GENERIC, CONFLICT, NONE = 3, 2, 1, 0, -1

_TRACK = re.compile(r"^(?:utm_\w+|fbclid|gclid|mc_\w+|ref|_ga|igshid)$", re.I)
# path words that name no event: listing / section / site words
_STOP = frozenset((
    "the a an and of for in on at to with by from www html htm php aspx asp shtml index "
    "whats what s on event events tickets ticket book booking show shows production productions "
    "performance performances page pages detail details listing listings view id search category "
    "categories things do see visit calendar diary programme program season seasons series news blog "
    "london uk co org com kids kid family families children childrens child baby babies "
    "live online en gb client default item items post posts article articles "
    "january february march april may june july august september october november december "
    "jan feb mar apr jun jul aug sep sept oct nov dec monday tuesday wednesday thursday friday "
    "saturday sunday weekend weekends"
).split())
_LISTING_SEG = re.compile(
    r"^(?:what-?s-?on|whatson|events?|calendar|diary|listings?|programmes?|shows|productions|"
    r"tickets-and-events|things-to-(?:see-and-)?do|things-to-see-and-do|all-events|upcoming(?:-events)?|"
    r"family|families|kids|children|exhibitions?|whats-on\.aspx|whatson\.aspx|events\.aspx)"
    r"(?:\.(?:html?|aspx|php|shtml))?$", re.I)
_SEARCH_KEYS = frozenset(("q", "s", "query", "search", "keyword", "keywords", "term"))


def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _tokens(s: str) -> set[str]:
    s = re.sub(r"['’`]", "", _ascii(unquote(s or "")))
    return {t for t in re.findall(r"[a-z0-9]+", s)
            if len(t) > 1 and t not in _STOP and not any(c.isdigit() for c in t)}


def canon(u: str | None) -> str:
    """host (no www) + lower path (no trailing /) + sorted non-tracking query; '' when unusable."""
    try:
        p = urlsplit((u or "").strip())
    except ValueError:
        return ""
    host = p.netloc.lower().removeprefix("www.").split(":")[0]
    if p.scheme not in ("http", "https") or not host:
        return ""
    q = "&".join(f"{k}={v}" for k, v in sorted(parse_qsl(p.query)) if not _TRACK.match(k))
    return host + p.path.rstrip("/").lower() + (f"?{q}" if q else "")


def is_root(u: str | None) -> bool:
    """A site's home page (no path, no query): never one event's page."""
    try:
        p = urlsplit((u or "").strip())
    except ValueError:
        return False
    return bool(p.netloc) and p.path.strip("/").lower() in ("", "index.html", "index.php", "home") and not p.query


def is_listing_path(u: str | None) -> bool:
    """The URL's last path segment is a listing word (/whats-on, /events/, /visit/whats-on) and it has
    no event-identifying query (?id=, ?event=)."""
    try:
        p = urlsplit((u or "").strip())
    except ValueError:
        return False
    segs = [s for s in p.path.split("/") if s]
    if not segs or not _LISTING_SEG.match(segs[-1]):
        return False
    keys = {k.lower() for k, _ in parse_qsl(p.query)}
    return not (keys & {"id", "event", "eventid", "event_id", "e", "p", "production", "show"})


def is_search_url(u: str | None) -> bool:
    try:
        p = urlsplit((u or "").strip())
    except ValueError:
        return False
    keys = {k.lower() for k, _ in parse_qsl(p.query)}
    return "search" in p.path.lower() or bool(keys & _SEARCH_KEYS)


def _slug_tokens(u: str) -> set[str]:
    try:
        p = urlsplit(u)
    except ValueError:
        return set()
    vals = " ".join(v for _k, v in parse_qsl(p.query) if not re.fullmatch(r"[\d\W]*", v))
    return _tokens(p.path.replace("/", " ") + " " + vals)


def _overlap(a: set[str], b: set[str]) -> bool:
    for x in a:
        for y in b:
            if x == y or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x))):
                return True
    return False


def slug_conflict(u: str | None, title: str, venue: str = "") -> bool:
    """The link's slug names something else: ≥ 2 meaningful slug tokens (venue words aside),
    none shared with the title (/events/six-outdoor-westonbirt-2027 for 'Dick Whittington')."""
    if not u or is_search_url(u):
        return False
    st = _slug_tokens(u) - _tokens(venue)
    return len(st) >= 2 and not _overlap(st, _tokens(title))


@lru_cache(maxsize=1)
def config_listing_keys() -> frozenset[str]:
    """Canonical listing / discover-page URLs of every configured venue (all cities)."""
    out: set[str] = set()
    try:
        from datetime import date
        from .. import config as _config
        year = date.today().year
        for v in _config.all_venues():
            out.add(canon(v.resolved_url(year)))
            d = getattr(v, "discover", None)
            for pg in (getattr(d, "pages", None) or []) if d else []:
                out.add(canon(getattr(pg, "url", "") or ""))
    except Exception:
        pass
    out.discard("")
    return frozenset(out)


def generic_keys(events: Iterable, *, listing: Iterable[str] = ()) -> set[str]:
    """Canonical URLs that are no one event's page in this batch: `listing` URLs plus each URL a
    single source gives ≥ 2 distinct titles, unless the URL's slug matches every one of those titles
    (a show page shared by 'Cinderella' and 'Cinderella – Relaxed')."""
    titles: dict[tuple[str, str], set[str]] = defaultdict(set)
    urls: dict[str, str] = {}
    for e in events:
        k = canon(getattr(e, "url", None))
        if k:
            titles[(getattr(e, "source", "") or "", k)].add(re.sub(r"\W+", " ", (e.title or "").casefold()).strip())
            urls.setdefault(k, e.url)
    out = {canon(u) for u in listing} - {""}
    for (_src, k), ts in titles.items():
        if len(ts) < 2 or k in out:
            continue
        st = _slug_tokens(urls[k])
        if not st or not all(_overlap(st, _tokens(t)) for t in ts):
            out.add(k)
    return out


def url_level(u: str | None, title: str = "", venue: str = "", generic: Iterable[str] | None = None,
              *, use_config: bool = True) -> int:
    """SPECIFIC 3 | SEARCH 2 | GENERIC 1 | CONFLICT 0 | NONE -1 (module doc)."""
    k = canon(u)
    if not k:
        return NONE
    if slug_conflict(u, title, venue):
        return CONFLICT
    gen = (is_root(u) or is_listing_path(u) or (generic is not None and k in generic)
           or (use_config and k in config_listing_keys()))
    if gen:
        return GENERIC
    return SEARCH if is_search_url(u) else SPECIFIC


def pick_url(cands: Iterable[tuple[str | None, object]], title: str, venue: str = "",
             generic: Iterable[str] | None = None, *, use_config: bool = True) -> str | None:
    """Best link among (url, rank) candidates (lower rank = more trusted source; candidate order
    breaks ties): highest `url_level`, then rank. None when no candidate is a usable URL."""
    gen = set(generic) if generic is not None and not isinstance(generic, (set, frozenset)) else generic
    best, best_key = None, None
    for i, (u, rank) in enumerate(cands):
        lv = url_level(u, title, venue, gen, use_config=use_config)
        if lv == NONE:
            continue
        key = (-lv, rank, i)
        if best_key is None or key < best_key:
            best, best_key = u, key
    return best
