"""Post-build validation (pipeline v4 §2.4: grounding + plausibility) and the coverage
monitor (§2.6: aggregator/media-only venues, count drift).

  events, issues = validate_crawl(city, events, summary, frs, today)   # main.crawl, before save
  issues += coverage(city)                                             # main.crawl, after save + live eval
  persist(city, issues); summary_lines(issues)                         # cache/validation.jsonl, crawl footer
  audit_city(city)                                                     # validate_venues --triage (offline, DB set)

Policy: real events are never dropped silently. Plausibility rules only add `Event.flags`;
the one drop is an LLM row whose title does not occur in the page text the model saw
(`ungrounded_title`, a hallucination). Every flag/drop is an issue dict:
  {rule, level: event|source|venue, source, venue, title, date, n, detail, action: flag|drop}
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import statistics
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .models import Event

VALIDATION_LOG = Path(__file__).resolve().parents[1] / "cache" / "validation.jsonl"
KEEP_CRAWLS = 10                 # validation.jsonl keeps this many crawl timestamps per city

# plausibility
KIDS_EARLIEST, KIDS_LATEST = "08:00", "20:00"     # kids/family start outside this -> time_implausible
RUN_MAX_DAYS = 548                                # ~18 months
MASS_MIN_ONE_OFFS = 4                             # crawl_date_mass: at least this many one-offs ...
MASS_SHARE = 0.5                                  # ... and more than this share on the crawl date / TBC
# grounding (LLM rows vs the reduced page text the model saw)
GROUND_MIN = 0.5                 # share of significant title tokens that must occur in the text
DATE_WINDOW = 600                # chars around the title line where the raw date must occur
# coverage
DRIFT_MIN_MEDIAN = 6             # count_drift: trailing median at least this ...
DRIFT_DROP = 0.5                 # ... and this crawl below DRIFT_DROP * median -> regression
DRIFT_MIN_HISTORY = 2            # previous crawls needed for a median
TIME_FILL_DROP, TIME_FILL_WAS = 0.5, 0.8          # time fill now < 0.5 while median was >= 0.8
UNCONFIGURED_MIN = 5             # aggregator rows at an unconfigured venue to list it

PRIORITY = {"regression": 0, "crawl_date_mass": 1, "ungrounded_title": 2, "aggregator_only": 3,
            "range_inverted": 4, "time_fill_drop": 5, "time_implausible": 6, "run_too_long": 7,
            "date_far_from_title": 8, "date_inconsistent": 9, "unconfigured_venue": 10}
EVENT_FLAGS = ("time_implausible", "range_inverted", "run_too_long", "date_inconsistent", "ungrounded_title",
               "date_far_from_title")

MEDIA_SUFFIX = " (media)"


def _issue(rule: str, level: str, source: str = "", *, venue: str = "", title: str = "",
           day: Optional[date] = None, n: int = 1, detail: str = "", action: str = "flag") -> dict:
    return {"rule": rule, "level": level, "source": source, "venue": venue, "title": title,
            "date": day.isoformat() if day else None, "n": n, "detail": detail, "action": action}


# ── plausibility ─────────────────────────────────────────────────────────────

def _swap(t: str) -> str:
    h, m = t.split(":")
    return f"{(int(h) + 12) % 24:02d}:{m}"


def event_flags(e: Event) -> list[tuple[str, str]]:
    """[(flag, detail)] for one event; never changes the event."""
    out = []
    if e.audience in ("kids", "family") and e.time and not (KIDS_EARLIEST <= e.time <= KIDS_LATEST):
        alt = _swap(e.time)
        hint = f"; am/pm swap reads {alt}" if KIDS_EARLIEST <= alt <= KIDS_LATEST else ""
        out.append(("time_implausible", f"{e.audience} at {e.time}{hint}"))
    if e.end_date and e.end_date < e.date:
        out.append(("range_inverted", f"{e.kind} {e.date}..{e.end_date}"))
    if e.end_date and (e.end_date - e.date).days > RUN_MAX_DAYS:
        out.append(("run_too_long", f"{e.date}..{e.end_date} ({(e.end_date - e.date).days}d)"))
    if e.date_inconsistent:
        out.append(("date_inconsistent", f"weekday vs date: {e.raw_date or e.date}"))
    return out


def _with_flags(e: Event, flags: Iterable[str]) -> Event:
    new = sorted(set(getattr(e, "flags", None) or []) | set(flags))
    return e if new == sorted(getattr(e, "flags", None) or []) else e.model_copy(update={"flags": new})


def plausibility(events: list[Event]) -> tuple[list[Event], list[dict]]:
    """Events with plausibility flags added (none dropped) + one issue per flagged event."""
    out, issues = [], []
    for e in events:
        fl = event_flags(e)
        for f, d in fl:
            issues.append(_issue(f, "event", e.source, venue=e.venue, title=e.title, day=e.date, detail=d))
        out.append(_with_flags(e, [f for f, _ in fl]) if fl else e)
    return out, issues


def crawl_date_mass(events: list[Event], crawl_day: date | list[date]) -> list[dict]:
    """Source alarm: >= MASS_MIN_ONE_OFFS one-offs and > MASS_SHARE of them dated exactly the crawl
    day or date_undetermined (an LLM that could not read dates falls back to 'today').
    `crawl_day`: one day for all events, or one per event (DB rows from several crawls)."""
    days = crawl_day if isinstance(crawl_day, list) else [crawl_day] * len(events)
    tot: dict[str, int] = {}
    hit: dict[str, int] = {}
    for e, d in zip(events, days):
        if e.kind != "one_off" or d is None or e.source.endswith(MEDIA_SUFFIX):
            continue
        tot[e.source] = tot.get(e.source, 0) + 1
        if e.date_undetermined or e.date == d:
            hit[e.source] = hit.get(e.source, 0) + 1
    out = []
    for s, n in tot.items():
        h = hit.get(s, 0)
        if n >= MASS_MIN_ONE_OFFS and h > MASS_SHARE * n:
            out.append(_issue("crawl_date_mass", "source", s, n=h,
                              detail=f"{h}/{n} one-offs on the crawl date or TBC"))
    return out


# ── grounding ────────────────────────────────────────────────────────────────

_STOP = {"the", "and", "with", "for", "from", "at", "in", "of", "on", "to", "a", "an", "by", "or", "&",
         "ft", "feat", "featuring", "presents", "live", "tickets", "ticket", "event", "events",
         "и", "в", "на", "с", "по", "для"}
_TOK = re.compile(r"[^\W_]+")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
           "янв", "фев", "мар", "апр", "мая", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()


def _toks(s: str) -> list[str]:
    return _TOK.findall(_fold(s))


def title_tokens(title: str) -> list[str]:
    """Significant title tokens: >= 3 chars or digits, not stop words."""
    return [t for t in _toks(title) if t not in _STOP and (len(t) >= 3 or t.isdigit())]


def title_grounding(title: str, text_tokens: set[str]) -> Optional[float]:
    """Share of the title's significant tokens found in the page tokens (None: nothing to judge)."""
    tt = title_tokens(title)
    if not tt:
        return None
    return sum(t in text_tokens for t in tt) / len(tt)


def _date_atoms(raw: str) -> list[str]:
    """Day numbers (1..31, ordinals stripped) and month prefixes of a raw date string."""
    out = []
    for t in _toks(raw):
        m = re.fullmatch(r"0*(\d{1,2})(?:st|nd|rd|th|го|е|я)?", t)
        if m and 1 <= int(m.group(1)) <= 31:
            out.append(m.group(1))
        elif not t[0].isdigit() and len(t) >= 3 and t[:3] in _MONTHS:
            out.append(t[:3])
    return list(dict.fromkeys(out))


def _atom_positions(text: str) -> dict[str, list[int]]:
    """{date atom: sorted char offsets} of a text (day numbers, 3-letter word prefixes)."""
    out: dict[str, list[int]] = {}
    folded = _fold(text)        # NFKD + combining marks stripped: offsets shift slightly, fine for a 600-char window
    for m in _TOK.finditer(folded):
        t = m.group(0)
        d = re.match(r"0*(\d{1,2})(?!\d)", t)
        k = d.group(1) if d else t[:3] if len(t) >= 3 else None
        if k:
            out.setdefault(k, []).append(m.start())
    return out


def date_near_title(title: str, raw_date: Optional[str], text: str, window: int = DATE_WINDOW,
                    _pos: dict | None = None) -> Optional[bool]:
    """True when every day number and month of the raw date occurs within `window` chars of a line
    that best matches the title (any of the equally best lines); None when there is nothing to judge."""
    import bisect
    atoms = _date_atoms(raw_date or "")
    tt = set(title_tokens(title))
    if not atoms or not tt or not text:
        return None
    best, spots, pos = 0.0, [], 0
    for ln in text.splitlines(keepends=True):
        s = len(tt & set(_toks(ln))) / len(tt)
        if s > best:
            best, spots = s, [(pos, pos + len(ln))]
        elif s == best and s > 0:
            spots.append((pos, pos + len(ln)))
        pos += len(ln)
    if best == 0:
        return None
    ap = _pos if _pos is not None else _atom_positions(text)
    for a, b in spots:
        lo, hi = a - window, b + window
        if all((lst := ap.get(x)) and bisect.bisect_left(lst, lo) < len(lst) and lst[bisect.bisect_left(lst, lo)] <= hi
               for x in atoms):
            return True
    return False


def ground(events: list[Event], text: str, drop: bool = True) -> tuple[list[Event], list[dict]]:
    """Grounding of one LLM venue's events against the reduced page text the model saw.
    Title below GROUND_MIN -> dropped (`ungrounded_title`, one issue per distinct title; with
    drop=False kept and flagged); raw date not near the title -> kept, flag `date_far_from_title`."""
    page = set(_toks(text))
    ap = _atom_positions(text)
    keep, issues, judged = [], [], {}
    for e in events:
        k = (e.title, e.raw_date)
        if k not in judged:
            g = title_grounding(e.title, page)
            bad = g is not None and g < GROUND_MIN
            near = None if bad else date_near_title(e.title, e.raw_date, text, _pos=ap)
            judged[k] = (bad, near)
            if bad:
                issues.append(_issue("ungrounded_title", "event", e.source, venue=e.venue, title=e.title,
                                     day=e.date, detail=f"{g:.0%} of title tokens on page",
                                     action="drop" if drop else "flag"))
            elif near is False:
                issues.append(_issue("date_far_from_title", "event", e.source, venue=e.venue, title=e.title,
                                     day=e.date, detail=f"raw date {e.raw_date!r} not within {DATE_WINDOW} chars"))
        bad, near = judged[k]
        if bad and drop:
            continue
        keep.append(_with_flags(e, ["ungrounded_title"]) if bad else
                    _with_flags(e, ["date_far_from_title"]) if near is False else e)
    return keep, issues


def llm_texts(city: str, names: Iterable[str], today: date | dict[str, date], frs: dict | None = None,
              fetched_by: dict[str, datetime] | None = None, discovered: dict | None = None) -> dict[str, str]:
    """{venue: text the LLM sees} for `names`, over ALL of the venue's pages (entry page + the
    pages src/discover.py added, extracted as "Venue ‹key›"): this process's record per page
    (llm_source.PAGE_TEXTS: the card texts on the per-segment path), else recomputed from `frs` /
    the stored pages (offline) and discover.page_texts (`discovered`: SitesResult.discovered).
    `fetched_by` {venue: crawl time}: skip a stored page fetched after the crawl that extracted the
    rows (the page changed since; its past events are gone and would read as ungrounded).
    `today` may be per venue: the reducer drops past-dated cards, so an offline audit reduces
    with the crawl's day, not today's."""
    from . import config
    from .discover import page_texts
    from .sources.llm_source import PAGE_TEXTS
    want = set(names)
    if not want:
        return {}
    c = config.get_city(city)
    out = {}
    for v in config.load_venues(city, include_disabled=True, tags=list(c.parked_tags)):
        if v.name not in want or v.name in out:
            continue
        day = today.get(v.name) if isinstance(today, dict) else today
        if day is None:
            continue
        parts = []
        entry = _entry_text(v, day, c, frs, fetched_by)
        if entry:
            parts.append(entry)
        prefix = f"{v.name} ‹"
        pages = [t for n, (d, t) in list(PAGE_TEXTS.items()) if n.startswith(prefix) and d == day and t]
        if not pages and v.discover is not None and v.discover.active:
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    pages = page_texts(v, day, (discovered or {}).get(v.name))
            except Exception:   # noqa: BLE001 — an odd page must not sink validation
                pages = []
        parts += pages
        if parts:
            out[v.name] = "\n".join(parts)
    return out


def _entry_text(v, day: date, c, frs: dict | None, fetched_by: dict | None) -> Optional[str]:
    """The text the LLM saw for the venue's entry page (see llm_texts)."""
    from .fetch import cached_result
    from .sources.base import SourceCtx
    from .sources.llm_source import PAGE_TEXTS, seen_text
    hit = PAGE_TEXTS.get(v.name)          # this process's crawl: exactly what the LLM saw
    if hit is not None and hit[0] == day:
        return hit[1]
    fr = (frs or {}).get(v.name) or cached_result(v, day)
    if not fr.body:
        return None
    bound = (fetched_by or {}).get(v.name)
    if bound is not None and fr.fetched_at is not None and _utc(fr.fetched_at) > _utc(bound):
        return None
    try:
        with contextlib.redirect_stdout(io.StringIO()):     # the reducer's [reduce] notes were printed at parse
            return seen_text(v, fr, SourceCtx(http=None, today=day, window_days=90, city=c, offline=True))
    except Exception:   # noqa: BLE001 — an odd page must not sink validation
        return None


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _is_llm(src: Optional[str]) -> bool:
    return "llm" in (src or "").split("+")


def validate_events(events: list[Event], *, crawl_day, texts: dict[str, str] | None = None,
                    drop_ungrounded: bool = True) -> tuple[list[Event], list[dict]]:
    """Plausibility flags + crawl-date alarm + grounding for the venues in `texts` (LLM venues)."""
    issues = crawl_date_mass(events, crawl_day)
    events, iss = plausibility(events)
    issues += iss
    if texts:
        by: dict[str, list[Event]] = {}
        for e in events:
            if e.source in texts:
                by.setdefault(e.source, []).append(e)
        out, done = [], set()
        for e in events:
            if e.source not in by:
                out.append(e)
            elif e.source not in done:
                done.add(e.source)
                kept, iss = ground(by[e.source], texts[e.source], drop=drop_ungrounded)
                out += kept
                issues += iss
        events = out
    return events, issues


def validate_crawl(city: str, events: list[Event], summary: dict, frs: dict | None, today: date,
                   drop_ungrounded: bool = True, discovered: dict | None = None) -> tuple[list[Event], list[dict]]:
    """main.crawl hook (before save): LLM venues are the ones whose winning source includes `llm`;
    grounding reads every page of the venue (`discovered`: SitesResult.discovered)."""
    llm = [n for n, st in (summary or {}).items() if _is_llm(st.get("source")) and st.get("events")]
    texts = llm_texts(city, llm, today, frs, discovered=discovered)
    return validate_events(events, crawl_day=today, texts=texts, drop_ungrounded=drop_ungrounded)


# ── coverage monitor ─────────────────────────────────────────────────────────

_VSUFFIX = {"the", "and", "theatre", "theater", "museum", "gallery", "centre", "center", "hall", "house",
            "london", "uk", "family", "families", "kids", "events", "what", "whats", "on"}


def venue_key(name: Optional[str]) -> frozenset:
    """Normalised venue identity: tokens minus parentheticals and generic suffix words."""
    v = re.sub(r"\(.*?\)", " ", _fold(name or "").replace("&", " and "))
    return frozenset(t for t in _TOK.findall(v) if t not in _VSUFFIX and (len(t) > 1 or t.isdigit()))


def _keys(name: Optional[str]) -> list[frozenset]:
    """Keys of the full name and of its first part before , : – (sub-venue / room)."""
    out = []
    for part in (name or "", re.split(r"[,:–—|]| - ", name or "")[0]):
        k = venue_key(part)
        if k and k not in out:
            out.append(k)
    return out


def _city_cfgs(city: str) -> list:
    from . import config
    c = config.get_city(city)
    cfgs, _ = config.venues_lenient(c.sites_path)
    return [v for v in cfgs if v.city is None or v.city.lower() == c.name]


def aggregator_only(events: list[Event], cfgs: list, city_name: str = "") -> list[dict]:
    """Configured venues whose rows in the current set come only from aggregators / media / API
    feeds (the venue's own crawl is missing, failing or empty), plus unconfigured venues that
    aggregators list often (`unconfigured_venue`; not the aggregator's own name or the city)."""
    aggs = {v.name for v in cfgs if v.must_determine_venue}
    target: dict[frozenset, object] = {}
    for v in cfgs:
        if v.name in aggs:
            continue
        for k in _keys(v.name):
            target.setdefault(k, v)
    own_src = {v.name: v for v in cfgs if v.name not in aggs}

    multi = sorted((k for k in target if len(k) >= 2), key=len, reverse=True)
    memo: dict[str, object] = {}

    def match(name):
        """Configured venue for a row's venue string: equal key, else the longest configured key
        of >= 2 tokens contained in it ('Lighthouse Poole' in "Lighthouse, Poole's Centre for the Arts")."""
        if name in memo:
            return memo[name]
        ks = _keys(name)
        hit = next((target[k] for k in ks if k in target), None)
        if hit is None and ks:
            hit = next((target[k] for k in multi if k <= ks[0]), None)
        memo[name] = hit
        return hit

    covered: set[str] = set()
    foreign: dict[str, list[Event]] = {}
    unconf: dict[str, list[Event]] = {}
    for e in events:
        if e.source in own_src:
            covered.add(e.source)
            m = match(e.venue)
            if m is not None:
                covered.add(m.name)
            m = match(e.source)
            if m is not None:
                covered.add(m.name)
            continue
        m = match(e.venue)
        if m is None:
            vk = venue_key(e.venue)
            if vk and e.source in aggs and not vk <= venue_key(e.source) and not vk <= venue_key(city_name):
                unconf.setdefault(e.venue.strip(), []).append(e)
            continue
        foreign.setdefault(m.name, []).append(e)
    out = []
    for name, evs in foreign.items():
        if name in covered:
            continue
        v = own_src[name]
        state = "skip" if v.skip else "disabled" if v.disabled else "active"
        h = f"; health {v.health.issue}/{v.health.verdict}" if v.health else ""
        srcs: dict[str, int] = {}
        for e in evs:
            srcs[e.source] = srcs.get(e.source, 0) + 1
        top = ", ".join(f"{s}={n}" for s, n in sorted(srcs.items(), key=lambda x: -x[1])[:3])
        out.append(_issue("aggregator_only", "venue", name, venue=name, n=len(evs),
                          detail=f"{state}{h}; rows only via {top}"))
    for name, evs in sorted(unconf.items(), key=lambda kv: -len(kv[1])):
        if len(evs) >= UNCONFIGURED_MIN and not re.search(r"\b(?:online|various|tbc|tba|multiple)\b", name, re.I):
            srcs = sorted({e.source for e in evs})
            out.append(_issue("unconfigured_venue", "venue", ", ".join(srcs)[:60], venue=name, n=len(evs),
                              detail=f"not in sites; rows via {', '.join(srcs)[:80]}"))
    return out


def _eval_rows(city: str, path: Path | None = None) -> list[dict]:
    from .eval import live
    return [r for r in live._read(path) if r.get("city") == city and not r.get("tag")]


def count_drift(city: str, rows: list[dict] | None = None, path: Path | None = None) -> list[dict]:
    """This crawl's per-venue event count (latest cache/eval.jsonl crawl) vs the trailing median of
    the previous good crawls: below DRIFT_DROP x median (median >= DRIFT_MIN_MEDIAN) -> `regression`;
    time fill < TIME_FILL_DROP while its median was >= TIME_FILL_WAS -> `time_fill_drop`."""
    from .eval.live import GOOD_FETCH
    rows = _eval_rows(city, path) if rows is None else rows
    if not rows:
        return []
    last = max(r["ts"] for r in rows)
    hist: dict[str, dict[str, dict]] = {}          # venue -> day -> that day's last good row
    for r in rows:
        if r["ts"] < last and r.get("fetch") in GOOD_FETCH and (r.get("events") or 0) > 0:
            d = hist.setdefault(r["venue"], {})
            if r["ts"][:10] not in d or r["ts"] > d[r["ts"][:10]]["ts"]:
                d[r["ts"][:10]] = r
    out = []
    for r in rows:
        if r["ts"] != last or r.get("fetch") not in GOOD_FETCH:
            continue          # a failed fetch is triage's business, not a count drift
        h = list(hist.get(r["venue"], {}).values())
        if len(h) < DRIFT_MIN_HISTORY:
            continue
        med = statistics.median(x["events"] for x in h)
        n = r.get("events") or 0
        # an unchanged page (not_modified) loses events as their dates pass: only a fresh page
        # with far fewer events, or no events at all, is a regression
        if med >= DRIFT_MIN_MEDIAN and n < DRIFT_DROP * med and (r.get("fetch") != "not_modified" or n == 0):
            out.append(_issue("regression", "source", r["venue"], n=n,
                              detail=f"{n} events vs median {med:g} of {len(h)} crawl days (fetch {r.get('fetch')})"))
            continue
        tf = (r.get("fill") or {}).get("time")
        prev = [(x.get("fill") or {}).get("time") for x in h if (x.get("fill") or {}).get("time") is not None]
        if tf is not None and n >= DRIFT_MIN_MEDIAN and prev and tf < TIME_FILL_DROP \
                and statistics.median(prev) >= TIME_FILL_WAS:
            out.append(_issue("time_fill_drop", "source", r["venue"], n=n,
                              detail=f"time fill {tf:.0%} vs median {statistics.median(prev):.0%}"))
    return out


def coverage(city: str, events: list[Event] | None = None, eval_path: Path | None = None,
             cfgs: list | None = None) -> list[dict]:
    """Coverage monitor over the city's current DB set + live-eval history."""
    from . import config, events_db
    evs = events_db.load_events(city).events if events is None else events
    cfgs = _city_cfgs(city) if cfgs is None else cfgs
    return aggregator_only(evs, cfgs, config.get_city(city).display_name) + count_drift(city, path=eval_path)


# ── offline audit (triage) ───────────────────────────────────────────────────

def _crawl_times(city: str) -> dict[str, datetime]:
    from . import events_db
    events_db.init_db()
    return {r[0]: _utc(datetime.fromisoformat(r[1]))
            for r in events_db._conn.execute("SELECT crawl_id, crawled_at FROM crawls WHERE city=?", (city,))}


def audit_city(city: str, grounding: bool = True, *, cfgs: list | None = None, eval_path: Path | None = None,
               llm_venues: set[str] | None = None, texts: dict[str, str] | None = None) -> list[dict]:
    """Validation + coverage over the city's current DB set (no network, no LLM, no writes).
    Crawl day per row = its crawl's date (city tz). LLM venues = those whose latest live-eval source
    includes `llm`; their text is re-reduced from the stored page with the crawl's day (skipped when
    the page was refetched after that crawl). Ungrounded rows are reported, not removed.
    `cfgs` / `eval_path` / `llm_venues` / `texts`: test injection."""
    from zoneinfo import ZoneInfo
    from . import config, events_db
    from .eval import live
    tz = ZoneInfo(config.get_city(city).tz)
    ld = events_db.load_events(city)
    at = _crawl_times(city)
    cids = ld.crawl_ids or [None] * len(ld.events)
    days = [at[c].astimezone(tz).date() if c in at else None for c in cids]
    if grounding and texts is None:
        llm = llm_venues if llm_venues is not None else \
            {r["venue"] for r in live.latest(city, eval_path) if _is_llm(r.get("source"))}
        by: dict[str, datetime] = {}
        for e, cid in zip(ld.events, cids):
            if cid in at and (e.source not in by or at[cid] > by[e.source]):
                by[e.source] = at[cid]
        texts = llm_texts(city, llm & set(by), {s: d.astimezone(tz).date() for s, d in by.items()},
                          fetched_by=by)
    _, issues = validate_events(ld.events, crawl_day=days, texts=texts if grounding else None,
                                drop_ungrounded=False)
    return issues + coverage(city, ld.events, eval_path, cfgs)


# ── reporting ────────────────────────────────────────────────────────────────

def rollup(issues: list[dict]) -> list[dict]:
    """Event-level issues folded per (rule, source); source/venue issues as is; priority order."""
    agg: dict[tuple, dict] = {}
    out = []
    for i in issues:
        if i["level"] != "event":
            out.append(dict(i))
            continue
        k = (i["rule"], i["source"])
        a = agg.get(k)
        if a is None:
            a = agg[k] = {**i, "n": 0, "examples": []}
            out.append(a)
        a["n"] += i["n"]
        if len(a["examples"]) < 2:
            a["examples"].append(f"{i['title'][:40]} {i['date'] or ''} ({i['detail'][:50]})")
    for a in agg.values():
        a["detail"] = "; ".join(a.pop("examples"))
    return sorted(out, key=lambda i: (PRIORITY.get(i["rule"], 99), -i["n"], i["source"]))


def summary_lines(issues: list[dict], top: int = 10) -> list[str]:
    return [f"{i['rule']}\t{(i['venue'] if i['level'] == 'venue' else i['source']) or i['venue']}\tn={i['n']}"
            f"\t{i['action']}\t{i['detail'][:110]}"
            for i in rollup(issues)[:top]]


def persist(city: str, issues: list[dict], mode: str = "crawl", path: Path | None = None,
            ts: str | None = None, keep: int = KEEP_CRAWLS) -> Path:
    """Append this crawl's issues (one line each, plus a marker line when there are none) and keep
    each city's last `keep` crawls."""
    path = path or VALIDATION_LOG
    ts = ts or datetime.now(timezone.utc).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    old = []
    if path.exists():
        for ln in path.read_text().splitlines():
            try:
                old.append(json.loads(ln))
            except ValueError:
                continue
    new = [{"ts": ts, "city": city, "mode": mode, **i} for i in issues] or \
          [{"ts": ts, "city": city, "mode": mode, "rule": None}]
    rows = old + new
    last: dict[str, set] = {}
    for r in rows:
        last.setdefault(r.get("city"), set()).add(r.get("ts"))
    last = {c: set(sorted(t)[-keep:]) for c, t in last.items()}
    rows = [r for r in rows if r.get("ts") in last.get(r.get("city"), ())]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    tmp.replace(path)
    return path
