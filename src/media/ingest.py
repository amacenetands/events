"""Media leads -> unconfirmed Events (+ missed-coverage report). No network/LLM.

Matched leads (`matched:url|fuzzy`) become a COPY of the canonical row's identity fields
(title, venue, date, end_date, time, kind) from another source `<outlet> (media)`; tidy's
dedupe_cross_source then folds it into the canonical row and records the outlet in `also_in`.
New leads become standalone `unconfirmed=True` events.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from src.models import Event, category_from_text, parse_time
from src.normalize.prices import parse_price_text

from .match import Ev, is_area_venue, venue_eq, venue_map_eq

SUFFIX = " (media)"
ROOT = Path(__file__).resolve().parents[2]
LEADS = ROOT / "cache" / "media" / "leads.jsonl"
_KIDS = re.compile(r"toddler|baby|babies|under[- ]?[1-6]\b|aged? [0-6]\b|\b[0-6]\s?\+|pre-?school|nursery|tots", re.I)
_AGE = re.compile(r"(?:aged?|ages|from)\s*(\d{1,2})|\b(\d{1,2})\s?\+", re.I)


def load_leads(path: Path = LEADS) -> list[dict]:
    if not Path(path).exists():
        return []
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


def _d(v) -> date | None:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def lead_dates(lead: dict) -> tuple[date, date] | None:
    ds = lead.get("dates")
    if not ds:
        return None
    a = _d(ds[0])
    b = _d(ds[1]) if len(ds) > 1 else a
    return (a, b or a) if a else None


def outlets_of(lead: dict) -> list[dict]:
    """[{outlet, article_url}], primary first; handles leads with or without the `outlets` field."""
    out = [{"outlet": lead.get("outlet"), "article_url": lead.get("article_url")}] if lead.get("outlet") else []
    for o in lead.get("outlets") or []:
        if o.get("outlet") and all(o["outlet"] != x["outlet"] for x in out):
            out.append({"outlet": o["outlet"], "article_url": o.get("article_url")})
    return out


def skip_reason(lead: dict) -> str | None:
    if lead.get("filtered"):
        return "filtered"
    if not lead.get("family"):
        return "not_family"
    if not lead.get("title"):
        return "no_title"
    st = lead.get("base_status") or lead.get("status") or ""
    if st == "ambiguous":
        return "ambiguous"
    if st == "undated" or not lead_dates(lead):
        return "undated"
    if lead.get("conflict"):
        return "conflict"
    if not outlets_of(lead):
        return "no_outlet"
    if st.startswith("matched"):
        return None if lead.get("our") else "no_canonical"
    if not lead.get("venue") and not lead.get("venue_link_venue"):
        return "no_venue"
    if st == "new:no_venue":
        return "no_venue"
    if not st.startswith("matched") and not lead.get("venue_link_venue") \
            and is_area_venue(lead.get("venue")):
        return "no_venue"
    return None


def clean_venue(lead: dict, known: list[str] | None = None) -> str:
    v = (lead.get("venue_link_venue") or lead.get("venue") or "").strip()
    v = re.split(r"\s[–—-]\s|,", v)[0].strip() or v
    for k in known or []:
        if venue_map_eq(v, k):
            return k
    return v


def _audience_age(lead: dict) -> tuple[str, int | None]:
    age = lead.get("age_text") or ""
    m = _AGE.search(age)
    min_age = int(m.group(1) or m.group(2)) if m else None
    return ("kids" if _KIDS.search(age) else "family"), min_age


def _category(lead: dict) -> str:
    for t in (lead.get("kind_of_thing"), lead.get("title")):
        c = category_from_text(t)
        if c != "other":
            return c
    return "other"


def _canon_event(lead: dict, canon: list[Ev] | None):
    """The canonical row: full Ev from the crawl set when given, else rebuilt from lead['our']."""
    our = lead["our"]
    for ev in canon or []:
        if ev.url == our.get("url") and ev.source == our.get("source") and ev.title == our.get("title") \
                and str(ev.start) == str(our.get("date")):
            return ev
    return None


def _matched(lead: dict, o: dict, canon: list[Ev] | None) -> Event | None:
    our = lead["our"]
    ev = _canon_event(lead, canon)
    start = _d(our.get("date"))
    if not start:
        return None
    if ev:
        end = ev.end if ev.end != ev.start else None
        kind, time = (ev.kind or ("run" if end else "one_off")), (ev.time or None)
        title, venue, url_ = ev.title, ev.venue, ev.url
    else:
        end, kind, time, title, venue, url_ = None, "one_off", None, our["title"], our.get("venue") or our["source"], our.get("url")
    if kind not in ("one_off", "run", "recurring"):
        kind = "one_off"
    return Event(title=title, venue=venue, date=start, end_date=end, time=time, kind=kind,
                 audience="family", url=o["article_url"] or url_ or "", source=o["outlet"] + SUFFIX,
                 unconfirmed=True)


def _new(lead: dict, os_: list[dict], known: list[str] | None) -> Event:
    d0, d1 = lead_dates(lead)
    run = d1 > d0
    link = lead.get("link_final")
    url = link if link and lead.get("link_kind") in ("venue_link", "ticket_link") else os_[0]["article_url"]
    aud, min_age = _audience_age(lead)
    ptxt = lead.get("price_text") or ""
    prim = os_[0]["outlet"] + SUFFIX
    also = [{"source": o["outlet"] + SUFFIX, "url": o["article_url"]} for o in os_[1:]]
    return Event(
        title=lead["title"].strip(), venue=clean_venue(lead, known), date=d0, end_date=d1 if run else None,
        time=parse_time(lead.get("time_text")), category=_category(lead), kind="run" if run else "one_off",
        audience=aud, min_age=min_age, url=url or "", description=(lead.get("evidence") or None),
        price=parse_price_text(ptxt) if ptxt else None, source=prim, unconfirmed=True, also_in=also,
        sessions_known=not run, start_known=not re.search(r"\b(?:until|till)\b", lead.get("date_text") or "", re.I),
        raw_date=lead.get("date_text"))


def leads_to_events(leads: list[dict], today: date, canon: list[Ev] | None = None,
                    known_venues: list[str] | None = None, skipped: Counter | None = None,
                    counts: Counter | None = None) -> list[Event]:
    """Ingestible leads -> unconfirmed Events. `canon`: current crawl rows (match.load_events) so
    matched leads copy the canonical time/end/kind exactly. skipped/counts: optional tallies."""
    skipped = skipped if skipped is not None else Counter()
    counts = counts if counts is not None else Counter()
    out: list[Event] = []
    for lead in leads:
        why = skip_reason(lead)
        d = lead_dates(lead)
        if not why and d and d[1] < today:
            why = "past"
        if why:
            skipped[why] += 1
            continue
        os_ = outlets_of(lead)
        st = lead.get("base_status") or lead.get("status") or ""
        try:
            if st.startswith("matched"):
                evs = [_matched(lead, o, canon) for o in os_]     # one row per outlet -> all land in also_in
                evs = [e for e in evs if e]
                if not evs:
                    skipped["no_canonical"] += 1
                    continue
                counts["matched"] += 1
            else:
                evs = [_new(lead, os_, known_venues)]
                if is_area_venue(evs[0].venue) or not evs[0].venue:
                    skipped["no_venue"] += 1
                    continue
                counts["new"] += 1
        except Exception as ex:      # one bad lead must not sink the run
            skipped[f"error:{type(ex).__name__}"] += 1
            continue
        out += evs
    return out


# --- missed-coverage report ---------------------------------------------------------
def missed_by_venue(leads: list[dict], canon: list[Ev], today: date) -> dict[str, dict]:
    """new:known_venue leads (venue we crawl, no matching row) grouped by venue."""
    g: dict[str, dict] = defaultdict(lambda: {"ours": 0, "items": []})
    for lead in leads:
        st = lead.get("base_status") or lead.get("status")
        if st != "new:known_venue" or skip_reason(lead):
            continue
        d = lead_dates(lead)
        if d[1] < today:
            continue
        v = clean_venue(lead)
        g[v]["items"].append({"title": lead["title"], "dates": f"{d[0]}..{d[1]}" if d[1] > d[0] else str(d[0]),
                              "links": [(o["outlet"], o["article_url"]) for o in outlets_of(lead)]})
    for v, rec in g.items():
        rec["ours"] = sum(1 for e in canon if venue_eq(v, e.venue) or venue_eq(v, e.source))
    return dict(g)


def write_missed_report(missed: dict[str, dict], today: date, out_dir: Path | None = None) -> Path:
    out_dir = out_dir or ROOT / "output"
    out_dir.mkdir(exist_ok=True)
    n = sum(len(r["items"]) for r in missed.values())
    lines = [f"# Media-reported events missing from our crawl, {today}", "",
             f"_{n} events at {len(missed)} venues we crawl; media mention them but the crawl has no matching row._", ""]
    for v, r in sorted(missed.items(), key=lambda kv: (-len(kv[1]["items"]), kv[0].lower())):
        lines += [f"## {v} ({len(r['items'])} missed, {r['ours']} rows in our current set)", ""]
        for it in sorted(r["items"], key=lambda i: i["dates"]):
            via = ", ".join(f"[{o}]({u})" if u else o for o, u in it["links"])
            lines.append(f"- {it['title']} ({it['dates']}) via {via}")
        lines.append("")
    p = out_dir / f"media_missed_{today}.md"
    p.write_text("\n".join(lines))
    cache = ROOT / "cache" / "media"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "missed.json").write_text(json.dumps(
        {"date": str(today), "venues": {v: {"missed": len(r["items"]), "ours": r["ours"]} for v, r in missed.items()}}))
    return p
