"""LLM lead extraction from articles + link resolution/classification."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime
from urllib.parse import urljoin, urlsplit

from src.normalize import parse_date_specs

from . import match as M
from .feeds import CACHE, Item, ckey, cache_get, cache_put, strip_tracking, UA

MAX_CHARS = 12000
TICKETING = ("eventbrite", "ticketsolve", "spektrix", "seetickets", "ticketmaster", "skiddle", "dice.fm",
             "fever", "billetto", "tickettailor", "ticketsource", "ticketweb", "gigantic", "lwtheatres", "atgtickets")

PROMPT_VERSION = "v2-strict-family"   # part of the prompt text -> bumps the LLM cache key
KINDS = ("event", "exhibition", "attraction", "offer", "sport", "service", "food_drink", "religious_service", "other")

PROMPT = """[prompt {version}] You extract concrete London events ("leads") from a news/blog article for a family-events database.
Today is {today}. The article was published {pub} by {outlet}. Resolve relative dates ("this Saturday", "next week") against the publish date; output explicit dates in date_text (e.g. "Sat 19 Dec 2026").
Rules:
- Only concrete events with a date or date range, happening in London (or Greater London). Skip evergreen attractions, restaurants, general advice, products, and events outside London.
- Include any dated London event, but set family=true ONLY if the event is designed for or explicitly welcomes children (kids show, family day, ages stated, under-5s, panto, family rave...). "Anyone can go" / general-public events are family=false.
- Football/rugby fixtures, pub/restaurant meals, deals ("kids eat free"), parkruns, protests, religious services and coach tours are NOT family events: family=false.
- kind_of_thing: one of event|exhibition|attraction|offer|sport|service|food_drink|religious_service|other.
- family_reason: <=12 words saying why it is for children (e.g. "ages 3-8 stated", "panto"), or null if family=false.
- Use null instead of guessing. Never invent dates, prices or venues.
- link: the single best href for that event, copied EXACTLY from the LINKS list, else null.
- evidence: a verbatim quote (max 20 words) from the article supporting the event/date.
Return ONLY a JSON array (no prose, no code fence). Each element:
{{"title":str,"venue":str|null,"date_text":str|null,"time_text":str|null,"price_text":str|null,"age_text":str|null,"link":str|null,"evidence":str,"family":bool,"kind_of_thing":str,"family_reason":str|null}}
Return [] if there are none.

ARTICLE TITLE: {title}
LINKS:
{links}

ARTICLE TEXT:
{text}
"""


def chunk_text(text: str, cap: int = MAX_CHARS) -> list[str]:
    if len(text) <= cap:
        return [text]
    parts = re.split(r"(?m)^(?=## )", text)
    chunks, cur = [], ""
    for p in parts:
        while len(p) > cap:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(p[:cap])
            p = p[cap:]
        if len(cur) + len(p) > cap:
            chunks.append(cur)
            cur = ""
        cur += p
    if cur.strip():
        chunks.append(cur)
    return chunks


def parse_llm_json(raw: str) -> list[dict]:
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    i, j = raw.find("["), raw.rfind("]")
    if i < 0 or j < i:
        return []
    try:
        arr = json.loads(raw[i:j + 1])
    except ValueError:
        return []
    return [x for x in arr if isinstance(x, dict)] if isinstance(arr, list) else []


def _s(v):
    return v.strip() if isinstance(v, str) and v.strip() and v.strip().lower() not in ("null", "none", "n/a") else None


def validate_leads(arr: list[dict], hrefs: set[str], today: date) -> list[dict]:
    """Coerce fields, check link ∈ hrefs, parse dates; drop no-date-no-link and fully past leads."""
    out = []
    for x in arr:
        title = _s(x.get("title"))
        if not title:
            continue
        link = _s(x.get("link"))
        if link and link not in hrefs:
            link = None
        lead = {"title": title, "venue": _s(x.get("venue")), "date_text": _s(x.get("date_text")),
                "time_text": _s(x.get("time_text")), "price_text": _s(x.get("price_text")),
                "age_text": _s(x.get("age_text")), "link": link,
                "evidence": " ".join((_s(x.get("evidence")) or "").split()[:30]),
                "family": bool(x.get("family")), "dates": None,
                "kind_of_thing": (_s(x.get("kind_of_thing")) or "other").lower().replace(" ", "_"),
                "family_reason": " ".join((_s(x.get("family_reason")) or "").split()[:12]) or None}
        if lead["kind_of_thing"] not in KINDS:
            lead["kind_of_thing"] = "other"
        if lead["date_text"]:
            specs = parse_date_specs(lead["date_text"], today, tz="Europe/London")
            starts = [s.start for s in specs if s.start]
            ends = [s.end or s.start for s in specs if s.start]
            if starts:
                lead["dates"] = (min(starts), max(ends))
            else:   # "until 31 Jan 2027": open-start run, runs from today
                e_only = [x.end for x in specs if x.end]
                if e_only and re.search(r"\b(?:until|till|to)\b", lead["date_text"], re.I):
                    lead["dates"] = (today, max(e_only))
        if not lead["dates"] and not link:
            continue
        if lead["dates"] and lead["dates"][1] < today:
            continue
        out.append(lead)
    return out


async def extract_leads(item: Item, text: str, links: list[tuple[str, str]], today: date, llm, stats: dict | None = None) -> list[dict]:
    """One LLM call per <=12k chunk; cached by prompt sha. `llm` = async callable(prompt)->str."""
    hrefs = {h for _, h in links}
    link_block = "\n".join(f"- {t} -> {h}" for t, h in links[:80]) or "(none)"
    pub = item.published.date().isoformat() if item.published else "unknown"
    leads: list[dict] = []
    for ch in chunk_text(text):
        prompt = PROMPT.format(version=PROMPT_VERSION, today=today.isoformat(), pub=pub, outlet=item.outlet, title=item.title,
                               links=link_block, text=ch)
        k = ckey(prompt)
        raw = cache_get("llm", k, "json")
        if raw is None:
            raw = await llm(prompt)
            if stats is not None:
                stats["llm_calls"] = stats.get("llm_calls", 0) + 1
            cache_put("llm", k, raw, "json")
        leads += validate_leads(parse_llm_json(raw), hrefs, today)
    seen, uniq = set(), []
    for l in leads:
        key = (l["title"].lower(), str(l["dates"]))
        if key not in seen:
            seen.add(key)
            uniq.append(l)
    for l in uniq:
        l.update(outlet=item.outlet, article_title=item.title, article_url=item.link)
    return uniq


# --- link resolution / classification -----------------------------------------------
def host_of(u: str) -> str:
    return urlsplit(u).netloc.lower().removeprefix("www.")


def classify_link(url: str | None, venue_hosts: dict[str, str]) -> tuple[str, str | None]:
    """-> (kind, venue_name): venue_link | ticket_link | other | none. venue_hosts maps host -> venue name."""
    if not url:
        return "none", None
    h = host_of(url)
    for vh, name in venue_hosts.items():
        if h == vh or h.endswith("." + vh):
            return "venue_link", name
    if any(t in h for t in TICKETING):
        return "ticket_link", None
    return "other", None


async def resolve_url(client, url: str, max_hops: int = 2) -> str:
    """Follow up to max_hops redirects manually (HEAD, GET fallback), 10s timeout, strip tracking. Disk cached."""
    k = ckey(url)
    hit = cache_get("links", k)
    if hit:
        return hit
    cur = url
    try:
        for _ in range(max_hops + 1):
            r = await client.request("HEAD", cur, follow_redirects=False, timeout=10)
            if r.status_code in (403, 405, 400, 501):
                r = await client.request("GET", cur, follow_redirects=False, timeout=10)
            if 300 <= r.status_code < 400 and r.headers.get("location"):
                cur = urljoin(cur, r.headers["location"])
                continue
            break
    except Exception:
        pass
    final = strip_tracking(cur)
    cache_put("links", k, final)
    return final


# --- second-stage filter, venue cleanup, cross-article dedupe -------------------------
BAD_KINDS = {"offer", "sport", "food_drink", "service", "religious_service"}
SPORT_RE = re.compile(r"\bvs?\.?\s+[A-Za-z]|\b(?:fc|afc)\b|\bunited\b|\bparkrun\b|\bmatch day\b|\b(?:premier league|rugby|football fixture)\b", re.I)
FOOD_RE = re.compile(r"\b(?:dinner|lunch|brunch|eat[s]? free|pubs?|pub quiz|meals?|roast|set menu)\b", re.I)
CRUISE_RE = re.compile(r"\bcruise\b", re.I)
VENUE_DENY_RE = re.compile(r"\b(?:pubs?|restaurant|stadium|brasserie|taproom)\b", re.I)
KIDS_RE = re.compile(r"\b(?:kids?|child(?:ren)?(?:'?s)?|famil(?:y|ies)|toddlers?|babies|baby|under[- ]?\d+s?|aged?\s*\d|ages?\s*\d|\d+\s*\+|"
                     r"panto(?:mime)?|santa|grotto|gruffalo|puppets?|nativity|story\s?time|junior|little ones|tots)\b", re.I)
OUTLET_PRIORITY = ["londonist", "parentsnews", "londonxlondon", "londonmums", "minitravellers", "secretldn",
                   "ianvisits", "hackneycitizen", "mylondon", "standard"]


def has_kids_cue(l: dict) -> bool:
    blob = " ".join(str(l.get(k) or "") for k in ("title", "evidence", "age_text", "family_reason"))
    return bool(KIDS_RE.search(blob))


def filter_reason(l: dict) -> str | None:
    """Deterministic post-filter. None = keep as a family lead."""
    title, venue = l.get("title") or "", l.get("venue") or ""
    if M.london_check(l.get("venue_raw") or venue) is False:
        return "not_london"
    if l.get("kind_of_thing") in BAD_KINDS:
        return f"kind:{l['kind_of_thing']}"
    if SPORT_RE.search(title):
        return "sport_regex"
    title_kids = bool(KIDS_RE.search(title))
    if FOOD_RE.search(title) and not (title_kids and not re.search(r"eat[s]? free|kids? eat", title, re.I)):
        return "food_regex"
    if VENUE_DENY_RE.search(venue) and not title_kids:
        return "venue_regex"
    if CRUISE_RE.search(title) and not title_kids:
        return "cruise"
    if not l.get("family"):
        return "not_family"
    if not (l.get("family_reason") or has_kids_cue(l)):
        return "no_kids_cue"
    return None


def prepare_venue(l: dict, names: list[str]) -> None:
    raw = l.get("venue")
    l.setdefault("venue_raw", raw)
    cleaned = M.clean_venue(raw)
    l["venue"] = M.canonical_venue(cleaned, l.get("venue_link_venue"), names)


def _span(l):
    d = l.get("dates")
    if not d:
        return None
    a, b = (date.fromisoformat(str(x)) for x in d)
    return a, b


def _same_title(a: dict, b: dict) -> bool:
    na, nb = M.norm_title(a["title"], a.get("venue")), M.norm_title(b["title"], b.get("venue"))
    if not na or not nb:
        return False
    if M.title_score(a["title"], b["title"]) >= 0.8:
        return True
    return min(len(na), len(nb)) >= 6 and (na in nb or nb in na)


def _venue_subset(a: str, b: str) -> bool:
    ta, tb = set(M.norm_venue(a).split()), set(M.norm_venue(b).split())
    return bool(ta and tb) and (ta <= tb or tb <= ta)


def _same_event(a: dict, b: dict) -> bool:
    sa, sb = _span(a), _span(b)
    if bool(sa) != bool(sb):
        return False
    if sa and not (sa[0] <= sb[1] and sb[0] <= sa[1]):
        return False
    ua, ub = M.norm_url(a.get("link_final") or a.get("link")), M.norm_url(b.get("link_final") or b.get("link"))
    if ua and ua == ub:
        return True
    if not sa:
        return False
    va, vb = a.get("venue"), b.get("venue")
    if va and vb and not (M.venue_eq(va, vb) or _venue_subset(va, vb)):
        return False
    if not (va and vb) and M.title_score(a["title"], b["title"]) < 0.9:
        return False
    return _same_title(a, b)


def _rank(l: dict):
    link = {"venue_link": 0, "ticket_link": 1, "other": 2}.get(l.get("link_kind"), 3)
    filled = sum(1 for k in ("venue", "date_text", "time_text", "price_text", "age_text", "link", "family_reason") if l.get(k))
    o = l.get("outlet")
    pri = OUTLET_PRIORITY.index(o) if o in OUTLET_PRIORITY else len(OUTLET_PRIORITY)
    return (link, -filled, pri)


def dedupe_leads(leads: list[dict]) -> list[dict]:
    """Cluster same-event leads across articles; keep best representative with `outlets` listing all mentions."""
    parent = list(range(len(leads)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(leads)):
        for j in range(i + 1, len(leads)):
            if find(i) != find(j) and _same_event(leads[i], leads[j]):
                parent[find(j)] = find(i)
    groups: dict[int, list[dict]] = {}
    for i, l in enumerate(leads):
        groups.setdefault(find(i), []).append(l)
    out = []
    for g in groups.values():
        rep = min(g, key=_rank)
        seen, outlets = set(), []
        for m in [rep] + [x for x in g if x is not rep]:
            k = (m.get("outlet"), m.get("article_url"))
            if k not in seen:
                seen.add(k)
                outlets.append({"outlet": m.get("outlet"), "article_url": m.get("article_url")})
        rep["outlets"] = outlets
        out.append(rep)
    return out


def process_leads(leads: list[dict], venue_names: list[str]) -> tuple[list[dict], list[dict]]:
    """clean venues -> filter -> dedupe survivors. Returns (kept, filtered); filtered leads carry `filtered: reason`."""
    kept, dropped = [], []
    for l in leads:
        prepare_venue(l, venue_names)
        r = filter_reason(l)
        l["filtered"] = r
        if r:
            l.setdefault("outlets", [{"outlet": l.get("outlet"), "article_url": l.get("article_url")}])
            dropped.append(l)
        else:
            kept.append(l)
    return dedupe_leads(kept), dropped
