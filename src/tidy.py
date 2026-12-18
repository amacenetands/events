"""Query-load cleanup of cached events: noise rows, stale rows, series collapse, cross-source dupes.

Pure functions; main.run_query calls tidy() after classify(). Never mutates inputs.
"""
from __future__ import annotations
import os
import re
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import urlparse
from . import registry
from .classify import _norm_title
from .models import Event
from .venues.collapse import merge_run

_GENERIC = {"performance", "performances", "event", "events", "matinee", "evening performance",
            "matinee performance", "show", "evening show", "matinee show", "evening", "tickets", "ticket"}
_NON_EVENT = re.compile(
    r"^(?:general |museum |gallery |free )?admission\b|\badmission$|\b(?:space |gift |museum )?shop$|^shop\b|"
    r"interactive guide|^(?:buy )?tickets?\b.{0,15}$|^gifts?(?: cards?| vouchers?| shop)?$|^(?:gift )?(?:cards?|vouchers?)$|"
    r"^(?:become a )?(?:members?|membership)(?:\b.{0,15})?$|plan your visit|^(?:the )?(?:caf[eé]|restaurant)(?: (?:&|and) bar)?$",
    re.I)


_CANCEL_TITLE = re.compile(
    r"\b(?:cancell?ed|postponed|called\s+off|rescheduled\s+tbc)\b|отмен[её]н(?:[аоы]|ы)?\b|отменено|перенесен[оаы]?\b|перенес[её]н[аоы]?\b", re.I)
_CANCEL_DESC = re.compile(
    r"^\W*(?:cancell?ed|postponed)\b"
    r"|\b(?:this\s+|the\s+)?(?:event|show|performance|concert|class|session|workshop|talk|tour|screening|gig)"
    r"\s+(?:has\s+been\s+|is\s+|was\s+|will\s+be\s+)?(?:cancell?ed|postponed)\b"
    r"|\b(?:has\s+been|is\s+now|was)\s+(?:cancell?ed|postponed)\b"
    r"|(?:мероприятие|событие|концерт|спектакль|показ|лекция|экскурсия)\s+(?:было\s+|будет\s+)?(?:отменен[оаы]?|отмен[её]н[оаы]?|перенесен[оаы]?|перенес[её]н[оаы]?)\b"
    r"|^\W*(?:отменено|отмен[её]н[оаы]?|перенесено)\b", re.I)


def is_cancelled(e: Event) -> bool:
    """Title says cancelled/postponed, or the description announces it (en + ru)."""
    return bool(_CANCEL_TITLE.search(e.title or "") or _CANCEL_DESC.search(e.description or ""))


def norm_title(t: str) -> str:
    """classify's title key: letters/digits of any script, casefolded."""
    return _norm_title(t or "")


# Box-office notices listed as events: "CLOSED FOR PRIVATE FUNCTION FROM 5PM", "Venue closed",
# "Gallery closed today", "Private hire". Not "Closed Circuit" / "Closer".
_CLOSED = re.compile(
    r"^\W*(?:(?:the\s+)?(?:venue|building|gallery|museum|bar|theatre|church|hall|caf[eé])\s+)?closed"
    r"(?:\s+(?:for|to|today|tonight|from|until|till|on|all|due)\b|\s*[-–—:!(]|\s*$)"
    r"|^\W*private\s+(?:hire|function|event|party|booking)s?\W*$", re.I)


def is_noise(e: Event) -> bool:
    n = norm_title(e.title)
    t = (e.title or "").strip()
    return not n or n in _GENERIC or bool(_NON_EVENT.search(t) or _CLOSED.search(t))


def _span_end(e: Event) -> date | None:
    return e.end_date if e.kind in ("run", "recurring") else None


def _weekly(ds: list[date]) -> bool:
    return len({d.weekday() for d in ds}) == 1 and all((b - a).days == 7 for a, b in zip(ds, ds[1:]))


def collapse_series(events: list[Event]) -> list[Event]:
    """>=3 distinct dates of same (source, title) -> one run (min..max), unless strictly weekly.
    The run keeps the earliest session time; times_vary when the sessions start at several."""
    groups: dict[tuple, list[Event]] = defaultdict(list)
    for e in events:
        if e.kind in ("one_off", "recurring") and e.end_date is None and not e.date_undetermined:
            groups[(e.source, norm_title(e.title))].append(e)
    drop: set[int] = set()
    add: list[Event] = []
    for g in groups.values():
        ds = sorted({e.date for e in g})
        if len(ds) < 3 or _weekly(ds) or (ds[-1] - ds[0]).days > 150:
            continue
        g.sort(key=lambda e: (e.date, e.time or ""))
        drop.update(id(e) for e in g)
        add.append(merge_run(g, rich=False))
    return [e for e in events if id(e) not in drop] + add


def _listing_urls(events: list[Event]) -> set[str]:
    cnt: dict[str, int] = defaultdict(int)
    for e in events:
        cnt[(e.url or "").rstrip("/")] += 1
    return {u for u, n in cnt.items() if n >= 4}


def _url_rank(e: Event, listing: set[str]) -> tuple:
    u = (e.url or "").rstrip("/")
    path = urlparse(u).path
    low = f"{e.source}".lower()
    own = (e.venue or "").lower() in (low,) or low in (e.venue or "").lower()
    return (not e.unconfirmed, own, u not in listing and bool(path), len(path))   # venue's own row first


def _is_own(e: Event) -> bool:
    """The row comes from the venue's own site, not an aggregator: the venue registry when both the
    source's venue and the row's venue resolve (src/registry.py), else source name ~ venue name."""
    own = registry.is_own(e.venue, e.url, e.source)
    if own is not None:
        return own
    src, ven = norm_title(e.source or ""), norm_title(e.venue or "")
    return bool(src and ven and (src in ven or ven in src))


def _same_venue(a: Event, b: Event) -> bool:
    """Same place: registry venue_id equality when it can tell (London Museum ≠ London Museum
    Docklands; 'Museum of London Docklands' = 'London Museum Docklands'), else name substring."""
    same = registry.same_place(a.venue, b.venue, a_url=a.url, a_source=a.source, b_url=b.url, b_source=b.source)
    if same is not None:
        return same
    x, y = norm_title(a.venue or ""), norm_title(b.venue or "")
    return bool(x and y and (x in y or y in x))


def _merge_into(keep: Event, others: list[Event]) -> Event:
    """keep + fields it lacks (time, price, description, min_age) from the dropped duplicates,
    preferring confirmed rows; the dropped rows' (source, url) go to `also_in` (provenance).
    A confirmed duplicate confirms the kept row."""
    upd: dict = {}
    ranked = sorted(others, key=lambda o: o.unconfirmed)
    for f in ("time", "price", "description", "min_age"):
        if getattr(keep, f) in (None, ""):
            v = next((getattr(o, f) for o in ranked if getattr(o, f) not in (None, "")), None)
            if v is not None:
                upd[f] = v
    from .cluster import family_audience
    fam = family_audience(keep, ranked)
    if fam:
        upd["audience"] = fam
    seen = {(keep.source, keep.url)} | {(a.get("source"), a.get("url")) for a in keep.also_in}
    extra = []
    for o in ranked:
        for a in [{"source": o.source, "url": o.url}, *o.also_in]:
            k = (a.get("source"), a.get("url"))
            if k not in seen and a.get("source") != keep.source:
                seen.add(k)
                extra.append(a)
    if extra:
        upd["also_in"] = [*keep.also_in, *extra]
    from .normalize.event_url import pick_url        # a dropped row's event page beats a listing link
    u = pick_url([(keep.url, 0), *((o.url, 1 + o.unconfirmed) for o in ranked)], keep.title, keep.venue)
    if u and u != keep.url:
        upd["url"] = u
    if keep.unconfirmed and any(not o.unconfirmed for o in others):
        upd["unconfirmed"] = False
    return keep.model_copy(update=upd) if upd else keep


def _span(e: Event) -> tuple[date, date]:
    return e.date, e.end_date or e.date


# Words that say what kind of event it is, not who/what it is: two rows sharing only these
# ("Lunchtime Concert" at two churches at 13:00) are different events.
_SLOT_FILLER = frozenset(
    "a an the and of at in on with by for from to presents present live concert concerts recital recitals "
    "lunchtime lunch evening morning afternoon matinee family families music musical series season "
    "performance performances show event events tour talk screening film festival special night day "
    "st saint church hall london".split())


def _title_words(t: str) -> frozenset[str]:
    return frozenset(norm_title((t or "").replace("&", " and ")).split())


def _merge_same_slot(events: list[Event], drop: set[int], repl: dict[int, Event], listing: set[str],
                     pairs: list | None = None) -> None:
    """Same one-off under different titles from two sources ('Noa Wildschut & Elisabeth Brauss'
    from Barbican's box office, 'Dutch Masters: Noa Wildschut and Elisabeth Brauss' from LSO St
    Luke's): same date and start time, and one title's distinctive words (>= 2) all appear in
    the other's. Best source wins (as in step 1), fields merged."""
    slots: dict[tuple, list[Event]] = defaultdict(list)
    for e in events:
        if e.kind == "one_off" and e.time and not e.date_undetermined and id(e) not in drop:
            slots[(e.date, e.time)].append(e)
    for rows in slots.values():
        if len({e.source for e in rows}) < 2:
            continue
        words = {id(e): _title_words(e.title) - _SLOT_FILLER for e in rows}
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if a.source == b.source or id(a) in drop or id(b) in drop:
                    continue
                wa, wb = words[id(a)], words[id(b)]
                small, big = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
                if len(small) < 2 or not small <= big:
                    continue
                best, lost = (a, b) if _url_rank(a, listing) >= _url_rank(b, listing) else (b, a)
                drop.add(id(lost))
                repl[id(best)] = _merge_into(repl.get(id(best), best), [lost])
                _note(pairs, best, lost, "same_slot")


_SQUASH_MIN = 8   # chars of the shorter title's distinctive core; below that ("Tour", "Play") never merge


def _core(t: str) -> str:
    """Distinctive words in order, spaces removed: 'Pirate Snow Ball' -> 'piratesnowball'."""
    return "".join(w for w in norm_title((t or "").replace("&", " and ")).split() if w not in _SLOT_FILLER)


def _merge_same_venue_day(events: list[Event], drop: set[int], repl: dict[int, Event], listing: set[str],
                          pairs: list | None = None) -> None:
    """Same one-off at the same venue and date from two sources whose titles differ in wording or
    compounding: organiser 'Pirate Snow Ball' vs the museum's 'Big Fish Little Fish pirate snowball
    family rave'. Matches when the shorter title's squashed distinctive core (>= _SQUASH_MIN chars)
    is a substring of the other's, and start times agree (or one is missing). Best source wins."""
    by_day: dict[date, list[Event]] = defaultdict(list)
    for e in events:
        if e.kind == "one_off" and not e.date_undetermined and id(e) not in drop and e.venue:
            by_day[e.date].append(e)
    for rows in by_day.values():
        if len({e.source for e in rows}) < 2:
            continue
        core = {id(e): _core(e.title) for e in rows}
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if a.source == b.source or id(a) in drop or id(b) in drop or not _same_venue(a, b):
                    continue
                if a.time and b.time and a.time != b.time:
                    continue
                ca, cb = core[id(a)], core[id(b)]
                small, big = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
                if len(small) < _SQUASH_MIN or small not in big:
                    continue
                best, lost = (a, b) if _url_rank(a, listing) >= _url_rank(b, listing) else (b, a)
                drop.add(id(lost))
                repl[id(best)] = _merge_into(repl.get(id(best), best), [lost])
                _note(pairs, best, lost, "venue_day")


def cluster_enabled() -> bool:
    """CLUSTER_DEDUPE=1: dedupe via src/cluster.py (observations → clusters, one matcher)."""
    return os.environ.get("CLUSTER_DEDUPE", "1") == "1"


def dedupe_cross_source(events: list[Event]) -> list[Event]:
    """Same event listed by several sources -> one row. CLUSTER_DEDUPE=1 switches to the
    observation/cluster matcher (src/cluster.py); default is the legacy passes below."""
    if cluster_enabled():
        from .cluster import dedupe
        return dedupe(events)
    return dedupe_legacy(events)


def _note(pairs: list | None, keep: Event, lost: Event, rule: str) -> None:
    if pairs is not None:
        pairs.append((id(keep), id(lost), rule))


def dedupe_legacy(events: list[Event], pairs: list | None = None) -> list[Event]:
    """Legacy passes (pairs: optional log of (id(kept), id(dropped), rule) for the gold-pair eval).
    Same event listed by several sources -> one row, the venue's own source preferred
    (richer time/price/url), missing fields merged in from the dropped rows.
    1. one-offs with the same (title, date): same time -> best source wins; an untimed row loses
       to a timed row of another source; then the same slot under differently worded titles
       (`_merge_same_slot`), then the same venue+day under reworded/compounded titles
       (`_merge_same_venue_day`).
    2. an aggregator run/series row whose dates are covered by the venue's own rows of the same
       title (or the reverse: its one-off falls inside the venue's own run) is dropped."""
    listing = _listing_urls(events)
    groups: dict[tuple, list[Event]] = defaultdict(list)
    for e in events:
        if e.kind == "one_off":
            groups[(norm_title(e.title), e.date)].append(e)
    drop: set[int] = set()
    repl: dict[int, Event] = {}
    for g in groups.values():
        if len({e.source for e in g}) < 2:
            continue
        by_time: dict = defaultdict(list)
        for e in g:
            by_time[e.time].append(e)
        keepers: dict = {}
        for t, rows in by_time.items():
            if len({e.source for e in rows}) < 2:
                keepers[t] = rows
                continue
            best = max(rows, key=lambda e: _url_rank(e, listing))
            lost = [e for e in rows if e.source != best.source]
            drop.update(id(e) for e in lost)
            repl[id(best)] = _merge_into(best, lost)
            for e in lost:
                _note(pairs, best, e, "title_date")
            keepers[t] = [e for e in rows if e.source == best.source]
        timed = [e for t, rows in keepers.items() if t for e in rows]
        for e in keepers.get(None, []):
            others = [o for o in timed if o.source != e.source]
            if others:
                drop.add(id(e))
                o = max(others, key=lambda o: _url_rank(o, listing))
                repl[id(o)] = _merge_into(repl.get(id(o), o), [e])
                _note(pairs, o, e, "untimed")
    _merge_same_slot(events, drop, repl, listing, pairs)
    _merge_same_venue_day(events, drop, repl, listing, pairs)
    live = [e for e in events if id(e) not in drop]
    own: dict[str, list[Event]] = defaultdict(list)
    for e in live:
        if _is_own(e):
            own[norm_title(e.title)].append(e)
    for e in live:
        if _is_own(e):
            continue
        for s in own.get(norm_title(e.title), ()):
            if s.source == e.source or not _same_venue(e, s) or e.date_undetermined or s.date_undetermined:
                continue
            (a0, a1), (b0, b1) = _span(e), _span(s)
            if a0 <= b1 and b0 <= a1 and (e.kind != "one_off" or s.kind != "one_off"):
                drop.add(id(e))
                repl[id(s)] = _merge_into(repl.get(id(s), s), [e])
                _note(pairs, s, e, "own_run")
                break
    # media/newsletter leads covering a confirmed row of any kind (run or one-off) at the same venue
    # on overlapping dates -> attach as provenance (also_in); the confirmed row is kept untouched
    conf: dict[str, list[Event]] = defaultdict(list)
    for e in live:
        if not e.unconfirmed and id(e) not in drop and not e.date_undetermined:
            conf[norm_title(e.title)].append(e)
    for e in live:
        if not e.unconfirmed or id(e) in drop or e.date_undetermined:
            continue
        for s in conf.get(norm_title(e.title), ()):
            if s.source == e.source or not _same_venue(e, s):
                continue
            (a0, a1), (b0, b1) = _span(e), _span(s)
            if a0 <= b1 and b0 <= a1:
                drop.add(id(e))
                repl[id(s)] = _merge_into(repl.get(id(s), s), [e])
                _note(pairs, s, e, "media")
                break
    return [repl.get(id(e), e) for e in events if id(e) not in drop]


def tidy(events: list[Event], today: date, site_names: set[str] | None = None) -> list[Event]:
    """site_names: lower-case configured source names; rows from other sources are dropped."""
    return dedupe_cross_source(prepare(events, today, site_names))


def prepare(events: list[Event], today: date, site_names: set[str] | None = None) -> list[Event]:
    """tidy() before cross-source dedupe: noise/cancelled/stale rows off, series collapsed
    (the observations the dedupe/cluster step sees)."""
    horizon = today + timedelta(days=426)      # ~14 months
    out: list[Event] = []
    for e in events:
        if site_names is not None and (e.source or "").lower() not in site_names and not e.unconfirmed:
            continue        # media leads (unconfirmed) come from feeds, not configured venues
        if is_noise(e) or is_cancelled(e):
            continue
        if e.kind in ("one_off",) and e.date < today:
            continue
        if e.kind in ("run", "recurring") and e.end_date and e.end_date < today:
            continue
        if e.kind == "recurring" and e.end_date is None and e.date < today:
            continue
        upd: dict = {}
        if "wonderlab" in e.title.lower() and (e.source or "").lower() == "science museum":
            upd["date_undetermined"] = True
            upd["kind"] = "run"
        if e.end_date and e.end_date > horizon:
            upd["end_date"] = None             # absurd end: show as open-ended
        out.append(e.model_copy(update=upd) if upd else e)
    # undetermined: one row per (source, title)
    seen: set = set()
    res: list[Event] = []
    for e in out:
        if e.date_undetermined:
            k = (e.source, norm_title(e.title))
            if k in seen:
                continue
            seen.add(k)
        res.append(e)
    return collapse_series(res)
