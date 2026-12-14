"""Royal Museums Greenwich (NMM, Queen's House, Cutty Sark, PPMCC): the fetched body is
https://www.rmg.co.uk/whats-on-api, a JSON list of every listing item
{title, type[], description, times, dates[ISO], price, location, url, audience[]}.
/whats-on HTML shows ~4 cards per section ("See all" filters this feed client-side), so the
LLM saw a fraction (Character Encounters, LEGO brick club, Safe Harbour, sea shanties missed).
One Rec per item. Date text: `times` when it names a dated start ("Thursdays 14 January, 18
February …", "Saturdays from 10 October 2026 – 20 March 2027") — the feed's `dates` can be
generated daily or past the stated end; else `dates` -> one date / daily run / session list;
else (empty or 1970-01-01) the `times` text as is ("Term time Sundays").
  url: https://www.rmg.co.uk/whats-on-api
  adapter: {kind: rmg}"""
from __future__ import annotations
import datetime as dt
import json
import re
from ....normalize import parse_date_specs
from ..base import Adapter, Rec, register

_CATS = {"exhibitions": "exhibition", "free displays": "exhibition", "workshops": "workshop",
         "courses": "workshop", "family fun": "", "events and festivals": "", "experiences": ""}
_NOT_VENUE = {"online", "in greenwich", ""}
MAX_DATES = 16          # session dates listed per item (the feed lists ~13 ahead)


def _fmt(d: dt.date) -> str:
    return d.strftime("%-d %B %Y")


def _dates(item: dict, today: dt.date) -> str:
    times = re.sub(r"\s+", " ", str(item.get("times") or "")).strip()
    specs = parse_date_specs(times, today) if times else []
    if specs and specs[0].start_known:
        return times
    ds: set[dt.date] = set()
    for s in item.get("dates") or []:
        try:
            d = dt.date.fromisoformat(str(s)[:10])
        except ValueError:
            continue
        if d >= today and d.year > 1970:
            ds.add(d)
    fut = sorted(ds)
    if not fut:
        return times
    if len(fut) == 1:
        return _fmt(fut[0])
    gaps = [(b - a).days for a, b in zip(fut, fut[1:])]
    if len(fut) >= 7 and sum(g == 1 for g in gaps) >= 0.8 * len(gaps):     # open daily: a run
        return f"{_fmt(fut[0])} - {_fmt(fut[-1])}"
    return ", ".join(_fmt(d) for d in fut[:MAX_DATES])


def _category(item: dict) -> str:
    types = [str(t).lower() for t in item.get("type") or []]
    for t in types:
        if t == "talks and tours":
            return "tour" if re.search(r"\btours?\b", item.get("title") or "", re.I) else "talk"
        if _CATS.get(t):
            return _CATS[t]
    return ""


def _audience(item: dict) -> str:
    aud = [str(a).lower() for a in item.get("audience") or []]
    return "family" if "families" in aud else "adults" if aud == ["adults"] else ""


@register("rmg")
class RmgAdapter(Adapter):
    direct = True

    def records(self, html: str, site_cfg: dict, today: dt.date | None = None) -> list[Rec]:
        try:
            data = json.loads(html)
        except ValueError:
            return []
        today = today or dt.date.today()
        out: list[Rec] = []
        for it in data if isinstance(data, list) else []:
            if not isinstance(it, dict) or not it.get("title"):
                continue
            loc = str(it.get("location") or "").strip()
            out.append(Rec(title=re.sub(r"\s+", " ", it["title"]).strip(), date=_dates(it, today),
                           time=str(it.get("times") or ""), url=str(it.get("url") or ""),
                           desc=str(it.get("description") or "")[:160], price=str(it.get("price") or ""),
                           venue="" if loc.lower() in _NOT_VENUE else loc,
                           category=_category(it), audience=_audience(it)))
        return out
