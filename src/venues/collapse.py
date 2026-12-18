"""Per-venue session collapse: many dated instances of one programme -> one event.

A venue lists "Bubble Explorers" once per day; `fix: collapse:` rules (config.CollapseRule)
group those instances and a registered strategy merges each group into one event.

    fix:
      collapse:
        - title_re: ^Bubble          # optional scope (re.search, case-insensitive)
          key_re: ^(.*?)\\s*[-–]\\s*\\d  # optional: capture group 1 / (?P<key>) = grouping key
          into: auto                 # strategy name (COLLAPSERS)
          min_dates: 2
          max_span_days: 120

Instances (what a rule may merge): a dated one-off, or a recurring row with neither end_date nor
byday (a series already expanded to one date), never an undetermined date. Runs and real series
are never touched. A rule *claims* every instance whose title matches it, so a later rule never
sees them, even when the group is too small / too long to merge and stays as it was.

Adding a strategy = one decorated function in any imported module, no other edit:

    @collapser("name")
    def _name(group: list[Event], rule: CollapseRule) -> Event: ...

`group` is sorted by (date, time) with >= rule.min_dates distinct dates. Strategies here:
`run`, `weekly`, `auto`. `merge_run` is the one run implementation (tidy.collapse_series reuses it).
Counters: ctx.stats["fix.collapsed"] (instances merged away); merged rows carry flag "collapsed:N".
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import TYPE_CHECKING, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..classify import _norm_title
from ..models import Event
from ..normalize import series_kind

if TYPE_CHECKING:
    from ..config import CollapseRule

__all__ = ["COLLAPSERS", "collapser", "merge_run", "merge_weekly", "collapse_events", "is_instance"]

Collapser = Callable[[list[Event], "CollapseRule"], Event]
COLLAPSERS: dict[str, Collapser] = {}

_WD_PLURAL = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")


def collapser(name: str) -> Callable[[Collapser], Collapser]:
    """Register a strategy under `name` (usable as `into: <name>`)."""
    def deco(fn: Collapser) -> Collapser:
        COLLAPSERS[name] = fn
        return fn
    return deco


def is_instance(e: Event) -> bool:
    """One dated session: a one-off, or a recurring row already expanded to a single date."""
    return e.kind in ("one_off", "recurring") and e.end_date is None and not e.date_undetermined and not (
        e.kind == "recurring" and e.byday)


# ── shared merge helpers ─────────────────────────────────────────────────────

_SESSION_Q = re.compile(r"date|day|session|slot|time|when|start|perf|occurrence|instance|calendar", re.I)
_DATE_VAL = re.compile(r"^\d{4}-\d{2}-\d{2}|^\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}$")


def _strip_session_query(url: str) -> str:
    p = urlsplit(url or "")
    if not p.query:
        return url or ""
    keep = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
            if not (_SESSION_Q.search(k) or _DATE_VAL.match(v))]
    return urlunsplit(p._replace(query=urlencode(keep), fragment=""))


def _pick_url(group: list[Event]) -> str:
    """Earliest instance's URL; when the instance URLs differ only by a date/session query or
    fragment, the common URL without it."""
    first = group[0].url
    if len({e.url for e in group}) > 1:
        bare = {_strip_session_query(e.url) for e in group}
        if len(bare) == 1:
            return bare.pop()
    return first


def _times(group: list[Event]) -> tuple[str | None, bool]:
    ts = sorted({e.time for e in group if e.time})
    return (ts[0] if ts else None), len(ts) > 1


def _base_update(group: list[Event], *, rich: bool) -> dict:
    """Fields common to every strategy; `rich` adds the merge of description/price/sold_out/prov/flags."""
    time, vary = _times(group)
    upd: dict = {"time": time, "times_vary": vary, "recurrence": None}
    if not rich:
        return upd
    desc = max((e.description or "" for e in group), key=len) or None
    upd.update(
        url=_pick_url(group),
        description=desc,
        price=next((e.price for e in group if e.price), None),
        min_age=next((e.min_age for e in group if e.min_age is not None), None),
        sold_out=all(e.sold_out for e in group),
        sessions_known=True,
        flags=sorted({f for e in group for f in e.flags} | {f"collapsed:{len(group)}"}),
        prov={**{k: v for e in reversed(group) for k, v in e.prov.items()}, **group[0].prov},
    )
    return upd


def merge_run(group: list[Event], rule: "CollapseRule | None" = None, rich: bool = True) -> Event:
    """One run min..max date; time = earliest (times_vary when several); byday = the observed
    weekdays when they are a strict subset of the week and the span is >= 7 days. `rich=False`
    is the legacy tidy behaviour (base row + kind/dates/time only)."""
    g = sorted(group, key=lambda e: (e.date, e.time or ""))
    ds = sorted({e.date for e in g})
    upd = _base_update(g, rich=rich) | {"kind": "run", "date": ds[0], "end_date": ds[-1]}
    if rich:
        days = sorted({d.weekday() for d in ds})
        upd["byday"] = days if len(days) < 7 and (ds[-1] - ds[0]).days >= 7 else None
        if rule is not None:
            upd["title"] = _title(g, rule)
    return g[0].model_copy(update=upd)


def merge_weekly(group: list[Event], rule: "CollapseRule | None" = None) -> Event:
    """Recurring series on the observed weekdays (1-4 of them), ending on the last date."""
    g = sorted(group, key=lambda e: (e.date, e.time or ""))
    ds = sorted({e.date for e in g})
    days = sorted({d.weekday() for d in ds})
    upd = _base_update(g, rich=True) | {
        "kind": series_kind(days), "date": ds[0], "end_date": ds[-1], "byday": days,
        "recurrence": _WD_PLURAL[days[0]] if len(days) == 1 else "multiple dates"}
    if rule is not None:
        upd["title"] = _title(g, rule)
    return g[0].model_copy(update=upd)


def _title(g: list[Event], rule: "CollapseRule") -> str:
    """rule.title ({title}, {key} placeholders); else the key as written when key_re matched; else as is."""
    t = g[0].title
    if rule.title:
        return rule.title.format(title=t, key=_display_key(t, rule)).strip()
    return _display_key(t, rule) if _match_key(t, rule) else t


def _is_weekly(ds: list[date]) -> bool:
    """<= 2 weekdays, and on each the sessions are exactly a week apart."""
    by: dict[int, list[date]] = defaultdict(list)
    for d in ds:
        by[d.weekday()].append(d)
    return len(by) <= 2 and all((b - a).days == 7 for v in by.values() for a, b in zip(v, v[1:]))


@collapser("run")
def _run(group: list[Event], rule: "CollapseRule") -> Event:
    return merge_run(group, rule)


@collapser("weekly")
def _weekly(group: list[Event], rule: "CollapseRule") -> Event:
    return merge_weekly(group, rule)


@collapser("auto")
def _auto(group: list[Event], rule: "CollapseRule") -> Event:
    ds = sorted({e.date for e in group})
    return merge_weekly(group, rule) if _is_weekly(ds) else merge_run(group, rule)


# ── grouping ─────────────────────────────────────────────────────────────────

def _match_key(title: str, rule: "CollapseRule") -> str | None:
    if not rule.key_re:
        return None
    m = re.search(rule.key_re, title, re.I)
    if not m:
        return None
    gd = m.groupdict()
    return (gd.get("key") if gd.get("key") is not None else m.group(1) if m.re.groups else m.group(0)) or None


def _display_key(title: str, rule: "CollapseRule") -> str:
    k = _match_key(title, rule)
    return (k or title).strip(" -–—:,.|")


def _group_key(e: Event, rule: "CollapseRule") -> str:
    return _norm_title(_match_key(e.title, rule) or e.title)


def collapse_events(events: list[Event], rules: "list[CollapseRule]", ctx) -> list[Event]:
    """The venue's rules over `events`, in order (an instance goes to the first rule whose title_re
    matches it). A merged event takes the place of its first member; the rest keep their order."""
    if not rules:
        return events
    groups: dict[tuple[int, str], list[int]] = defaultdict(list)
    for i, e in enumerate(events):
        if not is_instance(e):
            continue
        for ri, r in enumerate(rules):
            if r.title_re is None or re.search(r.title_re, e.title, re.I):
                groups[(ri, _group_key(e, r))].append(i)
                break
    drop: set[int] = set()
    put: dict[int, Event] = {}
    for (ri, _k), idx in groups.items():
        r = rules[ri]
        members = sorted((events[i] for i in idx), key=lambda e: (e.date, e.time or ""))
        ds = sorted({e.date for e in members})
        if len(ds) < r.min_dates or (r.max_span_days is not None and (ds[-1] - ds[0]).days > r.max_span_days):
            continue
        merged = COLLAPSERS[r.into](members, r)
        drop.update(idx)
        put[min(idx)] = merged
        ctx.stats["fix.collapsed"] = ctx.stats.get("fix.collapsed", 0) + len(idx)
    return [put.get(i, e) for i, e in enumerate(events) if i not in drop or i in put]
