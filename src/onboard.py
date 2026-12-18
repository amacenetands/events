"""Venue onboarding decisions: pure functions, no network (tests/test_onboard.py).

`scripts/probe_discovery.py --onboard` does the network part (fetch-mode ladder, discovery probes,
detail-page samples, a test extraction through the real pipeline) and asks this module:

  page_signals(html, url, today)   what one fetched listing offers (wall, text, JSON-LD, platform,
                                   dated cards, data islands, per-event links)
  content_ok(sig)                  does it carry real event content?
  pick_mode(trials)                cheapest mode (MODE_LADDER order) whose page has content
  find_data_islands(html, today)   verified js_array / json adapter proposals from inline data
  pick_extract(sig, ...)           extract list + adapter (spektrix > island > jsonld > follow_links > llm)
  spread_sample / score_detail_parsers / pick_detail_parser
                                   follow.detail from detail pages spread across the listing, every
                                   parser scored by sane dated pages; follow_max from the link count
  listing_candidates / page_event_keys / select_extra_pages
                                   discover.pages: more listing pages (filters, series, family) kept
                                   only when they add events
  type_hint / type_notes           what the venue `type` implies (hint text, unknown-type warning)
  link_stats / checks / verdict    the test extraction judged: events, dates, crawl-date mass,
                                   generic-link rate
  proposal_yaml(...)               ready-to-paste sites/<city>.yaml entry
  compare(proposed, committed)     mismatches against an existing venue config (probe validation)

Automatic for every venue (no config, nothing to propose): consent stripping (src/consent.py),
plain-UA retry on 401/403/5xx (src/fetch/http.py), page link recovery (src/sources/link_recover.py),
best-URL selection in every merge (src/normalize/event_url.py), health/validation flags
(src/validate.py), type-derived audience and must_determine_venue (src/classify.py, src/config.py).
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from typing import Any, Iterable
from urllib.parse import urljoin, urlsplit

from .config import MULTI_VENUE_TYPES

__all__ = ["MODE_LADDER", "page_signals", "content_ok", "pick_mode", "find_data_islands", "pick_extract",
           "event_link_pattern", "pick_detail_parser", "score_detail_parsers", "spread_sample", "follow_max",
           "listing_candidates", "page_event_keys", "dated_capacity", "select_extra_pages", "needs_detail", "pagination_start", "type_hint", "type_notes",
           "link_stats", "checks", "remedies", "verdict", "enrich_proposal", "proposal", "proposal_yaml", "compare", "KNOWN_TYPES"]

# Escalation order. browser_stealth is never tried automatically (it is fingerprint evasion);
# chrome only when every cheaper mode failed; a wall that does not clear in chrome is a fail.
MODE_LADDER = ("http", "browser", "chrome")
THIN_TEXT = 1500                # visible chars below which a listing is a JS shell / thin page
MIN_ROWS = 3                    # dated records / JSON-LD events / links that count as "content"

# Venue `type` vocabulary (free text in YAML; these are the values code reads). Anything else works
# but gets no type-derived behaviour.
PERFORM_TYPES = ("theatre", "concert-hall", "cinema", "arts-centre", "music-venue", "music-school", "festival")
COLLECT_TYPES = ("museum", "gallery", "heritage", "attraction", "library")
OUTDOOR_TYPES = ("park", "garden", "farm", "nature")
MIXED_TYPES = ("pub", "bar", "food-hall", "pier", "marina", "venue")          # + outdoor, library, attraction
TOURING_TYPES = ("orchestra", "ballet", "circus", "choir", "opera", "dance", "company", "promoter")
KNOWN_TYPES = tuple(dict.fromkeys(PERFORM_TYPES + COLLECT_TYPES + OUTDOOR_TYPES + MIXED_TYPES + TOURING_TYPES
                                  + MULTI_VENUE_TYPES + ("church", "area", "club", "university",
                                                         "conservatoire", "palace", "cultural-venue")))

_EVENT_SEG = re.compile(r"event|whats|going-on|on-now|happening|exhibition|performance|show|programme|calendar|listing|course|talk|"
                        r"production|concert|film|stage|activit|ticket|visit|learn|famil|kids|workshop", re.I)
_ASSET = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|avif|css|js|pdf|mp4|mp3|ico|woff2?)(?:$|\?)", re.I)
_PAGER = re.compile(r"/page/\d+/?$|[?&](?:page|paged|pg|p)=\d+", re.I)
_CHROME_BLOCKS = re.compile(r"<(nav|header|footer)\b.*?</\1\s*>", re.I | re.S)     # site chrome, not cards
_HREF = re.compile(r"""<a\b[^>]*?\bhref\s*=\s*["']([^"'#][^"']*)["']""", re.I)


# ── one fetched listing ─────────────────────────────────────────────────────

def _same_site(u: str, host: str) -> bool:
    h = (urlsplit(u).hostname or "").lower().removeprefix("www.")
    return h == host or h.endswith("." + host) or host.endswith("." + h)


def event_hrefs(html: str, base: str) -> list[str]:
    """Same-site links that look like one event's page (src/normalize/event_url levels: not the site
    root, a listing word, a search, a pager or an asset), de-duplicated, page order."""
    from .normalize.event_url import canon, is_listing_path, is_root, is_search_url
    host = (urlsplit(base).hostname or "").lower().removeprefix("www.")
    own = canon(base)
    out: dict[str, None] = {}
    for h in _HREF.findall(_CHROME_BLOCKS.sub(" ", html or "")):
        h = h.replace("&amp;", "&").strip()
        if h.startswith(("mailto:", "tel:", "javascript:")):
            continue
        u = urljoin(base, h).split("#")[0]
        if not u.startswith("http") or not _same_site(u, host) or _ASSET.search(u) or _PAGER.search(u):
            continue
        if canon(u) == own or is_root(u) or is_listing_path(u) or is_search_url(u):
            continue
        if len([s for s in urlsplit(u).path.split("/") if s]) < 2 and not urlsplit(u).query:
            continue                                       # /about, /contact: one segment, no id
        out.setdefault(u, None)
    return list(out)


def event_link_pattern(links: Iterable[str], min_links: int = MIN_ROWS, listing: str = "") -> str | None:
    """`follow.link_pattern` for a set of event links: the listing's own path when >= min_links links
    sit right under it, else the path prefix up to the first event-ish segment shared by >= min_links
    links ('/whats-on/[^/?#]+', '/london/whats-going-on/[^/?#]+', '/(events|exhibitions)/[^/?#]+')."""
    links = list(links)
    own = urlsplit(listing).path.rstrip("/") if listing else ""
    if own and sum(1 for u in links if urlsplit(u).path.startswith(own + "/")) >= min_links:
        return "/".join(re.escape(x) for x in own.split("/")) + "/[^/?#]+"
    c: Counter = Counter()
    for u in links:
        segs = [s for s in urlsplit(u).path.split("/") if s]
        i = next((k for k, sg in enumerate(segs[:-1]) if _EVENT_SEG.search(sg)), None)
        if i is not None:
            c[tuple(segs[:i + 1])] += 1
    top = [k for k, n in c.most_common() if n >= min_links]
    if not top:
        return None
    if all(len(k) == 1 for k in top) and len(top) > 1:
        return "/(" + "|".join(re.escape(k[0]) for k in sorted(top)) + ")/[^/?#]+"
    return "/" + "/".join(re.escape(x) for x in top[0]) + "/[^/?#]+"


def _date_hits(text: str, today: date) -> int:
    from .sources.adapters.textutil import future_dates
    try:
        return len(future_dates(text, today))
    except Exception:   # noqa: BLE001
        return 0


def page_signals(html: str, url: str, today: date, lang: str = "en", name: str = "probe") -> dict:
    """What one listing body offers the pipeline (pure; module doc)."""
    from .fetch.types import is_blocked_page, visible_text
    from .sources.platforms import detect_platform
    sig: dict[str, Any] = {"blocked": False, "text_len": 0, "jsonld": 0, "platform": None, "dated_cards": 0,
                           "future_dates": 0, "date_mentions": 0, "event_links": 0, "pattern": None, "islands": []}
    if not html:
        return sig
    sig["blocked"] = is_blocked_page(html)
    text = visible_text(html)
    sig["text_len"] = len(text)
    try:
        from .sources.jsonld import event_nodes
        sig["jsonld"] = len(event_nodes(html))
    except Exception:   # noqa: BLE001 — malformed LD never sinks a probe
        pass
    plat = detect_platform(html, url)
    sig["platform"] = f"{plat[0]}:{plat[1]}" if plat else None
    try:
        from .sources.adapters.auto import AutoAdapter
        recs = AutoAdapter().records(html, {"name": name, "url": url}, today=today)
        sig["dated_cards"] = sum(1 for r in recs if r.title and r.date)
    except Exception:   # noqa: BLE001
        pass
    sig["future_dates"] = _date_hits(text[:200_000], today)
    from .sources.adapters.textutil import DATE_RE
    sig["date_mentions"] = len(DATE_RE.findall(text[:200_000]))
    links = event_hrefs(html, url)
    sig["event_links"] = len(links)
    sig["pattern"] = event_link_pattern(links, listing=url)
    sig["islands"] = find_data_islands(html, today, lang)
    return sig


def content_ok(sig: dict, single: bool = False) -> tuple[bool, str]:
    """(has real event content, why) for page_signals output. A bot wall never passes.
    `single`: a one-event site (festival home page): one upcoming date in real text is enough."""
    if sig.get("error"):
        return False, sig["error"]
    if sig.get("blocked"):
        return False, "bot wall / challenge page"
    p = sig.get("platform") or ""
    if p.startswith("spektrix"):
        return True, f"{p} (API has the events)"
    if sig.get("jsonld", 0) >= 2:
        return True, f"{sig['jsonld']} JSON-LD events"
    best = max((i["rows"] for i in sig.get("islands") or []), default=0)
    if best >= MIN_ROWS:
        return True, f"inline data: {best} dated rows"
    if sig.get("dated_cards", 0) >= MIN_ROWS:
        return True, f"{sig['dated_cards']} dated cards"
    if sig.get("text_len", 0) < THIN_TEXT:
        return False, f"thin page ({sig.get('text_len', 0)} visible chars)"
    if sig.get("future_dates", 0) >= MIN_ROWS and sig.get("event_links", 0) >= MIN_ROWS:
        return True, f"{sig['future_dates']} upcoming dates, {sig['event_links']} event links"
    if sig.get("event_links", 0) >= 5:
        return True, f"{sig['event_links']} event links (dates on detail pages?)"
    if single and sig.get("future_dates", 0) >= 1:
        return True, f"single-event site: {sig['future_dates']} upcoming date(s)"
    return False, "no dated event content"


def pick_mode(trials: list[tuple[str, dict]], single: bool = False) -> tuple[str | None, str]:
    """First mode (in the order tried, i.e. cheapest first) whose page has content; (None, reasons)."""
    why = []
    for mode, sig in trials:
        ok, reason = content_ok(sig, single)
        if ok:
            return mode, reason
        why.append(f"{mode}: {reason}")
    return None, "; ".join(why) or "no mode tried"


# ── inline data islands → js_array / json adapters ──────────────────────────

_TITLE_KEY = re.compile(r"^(title|name|headline|label|event_?name|eventtitle|show|production|heading)$", re.I)
_DATE_KEY = re.compile(r"(^|_)(start|date|datetime|startdate|start_date|begin|from|when|performance|day)s?($|_)|"
                       r"date|start", re.I)
_URL_KEY = re.compile(r"(url|link|href|permalink|path)$", re.I)
_NOT_PAGE = re.compile(r"image|img|thumb|photo|picture|video|audio|icon|logo|media|avatar|banner|poster|ticket|"
                       r"book|buy", re.I)
_DESC_KEY = re.compile(r"desc|intro|summary|excerpt|teaser|strap|subtitle|standfirst|blurb", re.I)
_TIME_KEY = re.compile(r"^(time|start_?time|starttime|doors)$", re.I)
_JS_VAR = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\[\s*\{")
_JS_ASSIGN = re.compile(r"((?:window\.)?[A-Za-z_$][\w$.]*)\s*=\s*(?=[\[{])")


def _keys_for(rows: list[dict], today: date, lang: str) -> dict | None:
    """{title, date, url?, desc?, time?} field names when >= MIN_ROWS rows have a title and a
    parseable date in those fields; None otherwise."""
    from .normalize.dates import parse_date_text
    rows = [r for r in rows if isinstance(r, dict)]
    if len(rows) < MIN_ROWS:
        return None
    keys: Counter = Counter(k for r in rows for k, v in r.items() if isinstance(v, (str, int, float)))

    def best(rx: re.Pattern, extra=None) -> str | None:
        ks = [k for k, _ in keys.most_common() if rx.search(k) and (extra is None or extra(k))]
        return ks[0] if ks else None

    title = best(_TITLE_KEY)
    if not title:
        return None
    dated = None
    for k, _ in keys.most_common():
        if k == title or not _DATE_KEY.search(k):
            continue
        ok = 0
        for r in rows[:40]:
            v = str(r.get(k) or "")
            if re.fullmatch(r"\d{10}(\d{3})?", v):
                ok += 1                                   # epoch (json adapter converts)
            elif v and len(v) < 80:
                try:
                    ok += parse_date_text(v, today, lang=lang) is not None
                except Exception:   # noqa: BLE001
                    pass
        if ok >= MIN_ROWS and ok >= 0.6 * min(len(rows), 40):
            dated = k
            break
    if not dated:
        return None
    out = {"title": title, "date": dated}
    u = best(_URL_KEY, lambda k: not _NOT_PAGE.search(k))
    if u:
        out["url"] = u
    d = best(_DESC_KEY)
    if d:
        out["desc"] = d
    t = best(_TIME_KEY)
    if t and t != dated:
        out["time"] = t
    return out


def _lists_of_dicts(o: Any, path: list[str], out: list, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(o, list):
        if sum(isinstance(x, dict) for x in o) >= MIN_ROWS:
            out.append((".".join(path), o))
        for x in o[:50]:
            _lists_of_dicts(x, path + ["*"], out, depth + 1)
    elif isinstance(o, dict):
        for k, v in o.items():
            if isinstance(v, (dict, list)) and "." not in str(k):
                _lists_of_dicts(v, path + [str(k)], out, depth + 1)


def _verified(adapter: dict, html: str, today: date, lang: str) -> int:
    """Records the adapter gets from `html` with a title and a parseable date (0 on any error)."""
    from .normalize.dates import parse_date_text
    from .sources.adapters import get_adapter
    try:
        recs = get_adapter({"adapter": adapter}).records(html, {"adapter": adapter}, today=today)
    except Exception:   # noqa: BLE001
        return 0
    n = 0
    for r in recs:
        try:
            n += bool(r.title) and parse_date_text(r.date, today, lang=lang) is not None
        except Exception:   # noqa: BLE001
            pass
    return n if recs and n >= 0.8 * len(recs) else 0


def find_data_islands(html: str, today: date, lang: str = "en") -> list[dict]:
    """Adapter proposals for event lists embedded in the page, each verified by running the adapter:
    [{"adapter": {...}, "rows": N}] best first. Covers JS array literals (`var jsonData = [{…}]`
    → js_array), <script type=application/json|id=__NEXT_DATA__> blobs and `X = {…}` JSON
    assignments (→ json with path / js_after). JSON-LD is not an island (the jsonld source reads it)."""
    from bs4 import BeautifulSoup
    if not html or "<script" not in html.lower():
        return []
    try:
        scripts = BeautifulSoup(html, "html.parser").find_all("script")
    except Exception:   # noqa: BLE001
        return []
    out: list[dict] = []
    seen: set[str] = set()

    def add(adapter: dict) -> None:
        key = json.dumps(adapter, sort_keys=True)
        if key in seen:
            return
        seen.add(key)
        n = _verified(adapter, html, today, lang)
        if n >= MIN_ROWS:
            out.append({"adapter": adapter, "rows": n})

    from .sources.adapters.js_array import _array_text, _to_json
    json_scripts = [s for s in scripts if (s.get("type") or "").lower() in ("application/json",)
                    or s.get("id") == "__NEXT_DATA__"]
    for s in scripts:
        typ = (s.get("type") or "").lower()
        if "ld+json" in typ:
            continue
        src = s.string or s.get_text() or ""
        if len(src) < 200:
            continue
        if s in json_scripts:
            try:
                data = json.loads(src)
            except ValueError:
                continue
            sel = f"script#{s['id']}" if s.get("id") else ("script[type='application/json']"
                                                           if len(json_scripts) == 1 else None)
            if not sel:
                continue
            found: list = []
            _lists_of_dicts(data, [], found)
            for path, rows in sorted(found, key=lambda x: -len(x[1]))[:6]:
                ks = _keys_for(rows, today, lang)
                if ks:
                    add({"kind": "json", "script": sel, "path": path, **ks})
            continue
        for m in _JS_VAR.finditer(src):                      # var X = [{...}]
            lit = _array_text(src, m.group(1))
            if not lit:
                continue
            try:
                rows = _to_json(lit)
            except ValueError:
                continue
            ks = _keys_for(rows if isinstance(rows, list) else [], today, lang)
            if ks:
                add({"kind": "js_array", "var": m.group(1), **ks})
        for m in _JS_ASSIGN.finditer(src):                   # window.__STATE__ = {...} (strict JSON only)
            if len(out) >= 6:
                break
            try:
                data, _ = json.JSONDecoder().raw_decode(src[m.end():])
            except ValueError:
                continue
            found = []
            _lists_of_dicts(data, [], found)
            for path, rows in sorted(found, key=lambda x: -len(x[1]))[:4]:
                ks = _keys_for(rows, today, lang)
                if ks:
                    tok = m.group(1).split(".")[-1]
                    add({"kind": "json", "script": f"script:-soup-contains('{tok}')", "js_after": f"{m.group(1)} = ",
                         "path": path, **ks})
    out.sort(key=lambda i: -i["rows"])
    return out


# ── source plan ─────────────────────────────────────────────────────────────

def pick_extract(sig: dict, *, spektrix: dict | None = None, tribe: dict | None = None,
                 detail: dict | None = None) -> dict:
    """{extract, adapter, follow, why, notes} for the chosen page (None = pipeline default).
    Order: Spektrix API > verified inline data (direct adapter, no LLM) > JSON-LD > follow_links
    (listing has event links but no dates; `detail` = pick_detail_parser result) > auto reducer + LLM.
    `spektrix`: {client, domain} from spektrix.detect; `tribe`: {url, total} (WP Events Calendar REST)."""
    notes: list[str] = []
    plan: dict[str, Any] = {"extract": None, "adapter": None, "follow": None}
    if tribe and tribe.get("total", 0) >= MIN_ROWS:
        notes.append(f"The Events Calendar REST has {tribe['total']} events: url: {tribe['url']} + "
                     "adapter: {kind: tribe} is an alternative (structured, no LLM)")
    p = sig.get("platform") or ""
    if p.startswith("ticketsolve:"):
        notes.append(f"Ticketsolve feed: url: https://{p.split(':', 1)[1]}.ticketsolve.com/shows.xml + "
                     "adapter: {kind: ticketsolve} beats HTML")
    elif p and not p.startswith("spektrix"):
        notes.append(f"ticketing platform {p}: check its public listing/API")
    if spektrix and spektrix.get("client"):
        a = {"kind": "spektrix", "client": spektrix["client"]}
        if spektrix.get("domain"):
            a["domain"] = spektrix["domain"]
        plan.update(adapter=a, why=f"Spektrix client {spektrix['client']} (public API)")
        notes.append("Spektrix: links come from webUrl, an event_url template inferred from the site's own links "
                     "(src/sources/spektrix_url.py), page anchors, then the site sitemaps (automatic); if most still "
                     "land on the listing write adapter.event_url by hand (+ event_url_check: true)")
        return {**plan, "notes": notes}
    islands = sig.get("islands") or []
    if islands:
        best = islands[0]
        plan.update(extract=["adapter", "llm"], adapter=best["adapter"],
                    why=f"inline data: {best['adapter']['kind']} adapter, {best['rows']} dated rows (no LLM)")
        if "url" not in best["adapter"]:
            notes.append("adapter has no url field: add `url:` or `url_template: '…/{slug}'` (json) if the rows "
                         "carry a slug")
        return {**plan, "notes": notes}
    if sig.get("jsonld", 0) >= MIN_ROWS:
        plan.update(why=f"{sig['jsonld']} JSON-LD events (default extract: jsonld first)")
        return {**plan, "notes": notes}
    if detail and detail.get("pattern") and detail.get("hits", 0) >= 2 and needs_detail(sig):
        follow = {"link_pattern": detail["pattern"] + "/?$", "max": follow_max(detail.get("links", 20))}
        if detail.get("parser"):
            follow["detail"] = detail["parser"]
        plan.update(extract=["follow_links"], follow=follow,
                    why=f"listing has {detail.get('links')} event links but no dates; detail pages parse "
                        f"({detail['hits']}/{detail['sampled']} with "
                        f"{detail.get('parser') or 'default <time>'})")
        return {**plan, "notes": notes}
    plan.update(why="server/JS-rendered cards: auto reducer + LLM (default extract)")
    if sig.get("event_links", 0) < MIN_ROWS:
        notes.append("few per-event links on the listing: check links after the test extraction")
    return {**plan, "notes": notes}


def needs_detail(sig: dict) -> bool:
    """Dates are (partly) only on detail pages: no dated cards and fewer date mentions on the listing
    than per-event links (Kew: 14 dates / 12 links -> listing; British Museum: 10 / 14 -> detail pages)."""
    return (sig.get("dated_cards", 0) < MIN_ROWS and sig.get("event_links", 0) >= 5
            and sig.get("date_mentions", 0) < sig.get("event_links", 0))


def _parser_rank(v: int | tuple | dict) -> tuple:
    if isinstance(v, dict):
        return (v.get("pages", 0), not v.get("pile"), v.get("timed", 0), v.get("records", 0))
    p, r = v if isinstance(v, tuple) else (v, 0)
    return (p, True, 0, r)


def pick_detail_parser(hits: dict[str | None, int | tuple[int, int] | dict]) -> str | None:
    """Detail parser with the most sample pages parsed to a sane dated event, then not piling every
    page on the crawl date, then the most pages with a start time, then the most records (multi-session
    parsers return one per session). `hits` values are pages, (pages, records) or score_detail_parsers
    dicts. Ties prefer the default (None = og:title + first upcoming <time datetime>), then listed order."""
    if not hits:
        return None
    order = list(hits)
    return max(order, key=lambda k: (*_parser_rank(hits[k]), k is None, -order.index(k)))


DETAIL_SAMPLE = 10              # detail pages fetched to pick follow.detail
DATE_HORIZON = 730              # days ahead a sampled detail date may sit and still be sane


def spread_sample(links: Iterable[str], n: int = DETAIL_SAMPLE) -> list[str]:
    """Up to n links spread across the listing, not its first n: quotas shared round-robin between URL
    groups (parent path: /exhibitions/* vs /events/*), evenly spaced inside each group; page order."""
    links = list(dict.fromkeys(links))
    if len(links) <= n:
        return links
    groups: dict[str, list[str]] = {}
    for u in links:
        groups.setdefault(urlsplit(u).path.rstrip("/").rsplit("/", 1)[0], []).append(u)
    quota = {g: 0 for g in groups}
    while sum(quota.values()) < n:
        for g in sorted(groups, key=lambda g: -len(groups[g])):
            if quota[g] < len(groups[g]) and sum(quota.values()) < n:
                quota[g] += 1
    pick = {g[(2 * i + 1) * len(g) // (2 * quota[k])] for k, g in groups.items() for i in range(quota[k])}
    return [u for u in links if u in pick]


def _sane_start(r: Any, today: date, lang: str = "en") -> date | None:
    """Start date of a detail-parser record when it parses and is current (not over, not > DATE_HORIZON)."""
    from datetime import timedelta
    from .normalize.dates import parse_date_text
    if not getattr(r, "title", None) or not getattr(r, "date_text", None):
        return None
    spec = parse_date_text(r.date_text, today, lang=lang, end_text=r.end_text or "",
                           recurrence_text=getattr(r, "recurrence_text", None) or "")
    if spec is None:
        return None
    start, end = spec.start or spec.end, spec.end or spec.start
    if start is None or (end and end < today) or start > today + timedelta(days=DATE_HORIZON):
        return None
    return start


def score_detail_parsers(samples: list[dict], today: date, lang: str = "en") -> dict:
    """Per parser over sampled detail pages (`samples`: one {parser: [RawEvent]} per page):
    {pages, records, timed, pile}. A page counts when the parser gives it >= 1 sane dated record
    whose title is not shared with another sampled page (site name / section title); `timed` = such
    pages with a time; `pile` = >= 3 pages all starting on the crawl date (a page-chrome date)."""
    out: dict = {}
    keys = list(dict.fromkeys(k for s in samples for k in s))
    for k in keys:
        per = []
        for s in samples:
            rs = [(r, _sane_start(r, today, lang)) for r in s.get(k) or []]
            per.append([(r, d) for r, d in rs if d])
        titles = Counter(t for rs in per for t in {(r.title or "").strip().lower() for r, _ in rs})
        pages = records = timed = 0
        starts = []
        for rs in per:
            rs = [(r, d) for r, d in rs if titles[(r.title or "").strip().lower()] < 2]
            if not rs:
                continue
            pages += 1
            records += len(rs)
            timed += any(getattr(r, "time_text", None) for r, _ in rs)
            starts.append(min(d for _, d in rs))
        out[k] = {"pages": pages, "records": records, "timed": timed,
                  "pile": len(starts) >= 3 and all(d == today for d in starts)}
    return out


def follow_max(n_links: int) -> int:
    """follow.max for a listing (+ discover pages) with n event links: rounded up to 10, 20..80."""
    return min(80, max(20, -(-n_links // 10) * 10))


# ── extra listing pages (discover.pages) ────────────────────────────────────

EXTRA_FETCH = 8                 # candidate listing pages fetched per probe
EXTRA_PAGES = 3                 # discover.pages proposed at most
_LIST_SEG = re.compile(r"^(?:what-?s-?on|whatson|events?|calendar|diary|listings?|list|programmes?|programs?|shows|"
                       r"productions|performances|concerts|exhibitions?|activities|tickets|series|categor(?:y|ies)|"
                       r"seasons?|genres?|daytime|famil(?:y|ies)|kids|children|all|everything|browse|upcoming(?:-events)?|"
                       r"all-events|things-to-do|tickets-and-events|exhibitions-events|events-exhibitions)"
                       r"(?:\.(?:html?|aspx|php))?$", re.I)
_LIST_TEXT = re.compile(r"what'?s\s+on|\bbrowse\b|\bview all\b|\bsee all\b|\beverything\b|\ball (?:events|shows|exhibitions)|"
                        r"full programme|\bcalendar\b|\bfamil(?:y|ies)\b|\bkids\b|\bchildren\b", re.I)
_ALL_TEXT = re.compile(r"\ball\b|everything|browse|full programme", re.I)
_FAMILY = re.compile(r"famil|\bkids?\b|child|toddler|bab(?:y|ies)|under[- ]?5s?\b|little ones", re.I)
_NOT_LIST = frozenset("past archive archives previous press news blog shop donate donation support member members "
                      "membership login signin account basket checkout privacy cookie cookies terms contact jobs careers "
                      "hire about policy faq faqs accessibility gift vouchers podcast research corporate schools "
                      "volunteer legacy newsletter subscribe search".split())
_A_FULL = re.compile(r"<a\b([^>]*?)\bhref\s*=\s*[\"']([^\"'#][^\"']*)[\"']([^>]*)>(.*?)</a>", re.I | re.S)
_TRACK_KEY = re.compile(r"^(?:utm_|_gl$|gclid$|fbclid$|mc_)|^(?:page|paged|pg|p)$", re.I)


def listing_candidates(html: str, base: str, event_links: Iterable[str] = (), limit: int = EXTRA_FETCH) -> list[dict]:
    """Same-site links (content and site nav) that look like more listing pages of this venue: filter
    variants of the listing (?type=, ?who=), listing-word paths (/tickets, /series/x, /whats-on/family),
    listing anchor text ('Browse all', "What's on", 'Families'), the listing's ancestors / siblings.
    Never past/archive/shop/membership/... pages or event detail pages (a parent path with >= 5 event
    links). [{url, score, family, why}] best first, family pages scored highest."""
    from html import unescape
    from urllib.parse import parse_qsl, unquote
    from .normalize.event_url import canon, is_root, is_search_url
    host = (urlsplit(base).hostname or "").lower().removeprefix("www.")
    own_c, own_path = canon(base), urlsplit(base).path.rstrip("/")
    own_parent = own_path.rsplit("/", 1)[0]
    ev = set(event_links)
    par = Counter(urlsplit(u).path.rstrip("/").rsplit("/", 1)[0] for u in ev)
    groups = {p for p, n in par.items() if n >= 5}
    out: dict[str, dict] = {}
    for m in _A_FULL.finditer(html or ""):
        href = unescape(m[2]).strip()
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        u = urljoin(base, href).split("#")[0]
        if (not u.startswith("http") or not _same_site(u, host) or _ASSET.search(u) or _PAGER.search(u)
                or is_root(u) or is_search_url(u) or canon(u) in ("", own_c)):
            continue
        sp = urlsplit(u)
        path, segs = sp.path.rstrip("/"), [s for s in sp.path.split("/") if s]
        words = set(re.split(r"[^a-z0-9]+", unquote(f"{path} {sp.query}").lower()))
        if words & _NOT_LIST:
            continue
        text = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", m[4] + " " + " ".join(
            re.findall(r"(?:aria-label|title)\s*=\s*[\"']([^\"']*)", m[1] + m[3]))))).strip()
        qkeys = [k for k, _ in parse_qsl(sp.query) if not _TRACK_KEY.search(k)]
        filt = bool(qkeys) and path == own_path
        last = bool(segs) and bool(_LIST_SEG.match(segs[-1]))
        ltext = bool(_LIST_TEXT.search(text))
        rel = own_path.startswith(path + "/") or (len(segs) >= 2 and path.rsplit("/", 1)[0] == own_parent)
        if not (filt or last or ltext or rel):
            continue
        if (u in ev or path.rsplit("/", 1)[0] in groups) and not (filt or last):
            continue                                       # an event's own page
        fam = bool(_FAMILY.search(unquote(f"{path} {sp.query}")) or _FAMILY.search(text))
        score = 4 * fam + 3 * filt + 2 * last + 2 * ltext + rel + bool(_ALL_TEXT.search(text))
        why = ",".join(w for w, on in (("family", fam), ("filter", filt), ("listing-path", last),
                                       ("listing-text", ltext), ("related", rel)) if on)
        if u not in out or score > out[u]["score"]:
            out[u] = {"url": u, "score": score, "family": fam, "why": why}
    return sorted(out.values(), key=lambda c: -c["score"])[:limit]


def page_event_keys(html: str, url: str, today: date, pattern: str | None = None, name: str = "probe") -> set[str]:
    """Distinct events one listing page shows: its event links (matching `pattern`, the venue's event
    link pattern, when given) + dated cards and JSON-LD events (own URL, else 't:<title>')."""
    from .normalize.event_url import canon
    if not html:
        return set()
    own = canon(url)
    links = event_hrefs(html, url)
    if pattern:
        links = [u for u in links if re.search(pattern, u)]
    keys = {canon(u) for u in links}

    def key(u: str | None, title: str | None) -> str | None:
        c = canon(urljoin(url, u)) if u else ""
        if c and c != own:
            return c
        t = re.sub(r"\W+", " ", (title or "").lower()).strip()
        return f"t:{t}" if t else None
    try:
        from .sources.adapters.auto import AutoAdapter
        keys |= {key(r.url, r.title) for r in AutoAdapter().records(html, {"name": name, "url": url}, today=today)
                 if r.title and r.date}
    except Exception:   # noqa: BLE001
        pass
    try:
        from .sources.jsonld import event_nodes
        keys |= {key(n.get("url") if isinstance(n.get("url"), str) else None, n.get("name"))
                 for n in event_nodes(html) if isinstance(n, dict)}
    except Exception:   # noqa: BLE001
        pass
    keys.discard(None)
    return keys


def dated_capacity(sig: dict, detail_dates: bool = False) -> int | None:
    """How many dated events a listing page can yield by itself (page_signals): dated cards, JSON-LD
    events, inline rows or ~2 per distinct upcoming date in its text. None (no cap) when the venue's
    dates come from detail pages (follow_links): there its links alone are the events. A calendar grid
    (250 links, 5 parseable dates) caps low: its cards have no date of their own."""
    if detail_dates:
        return None
    isl = max((i["rows"] for i in sig.get("islands") or []), default=0)
    return max(sig.get("dated_cards", 0), sig.get("jsonld", 0), isl, 2 * sig.get("future_dates", 0))


def select_extra_pages(base_keys: set[str], pages: list[dict], *, min_new: int | None = None,
                       max_pages: int = EXTRA_PAGES) -> tuple[list[dict], int]:
    """(chosen pages, threshold) for discover.pages: greedily, family pages first, then the page adding
    the most events not already on the listing (+ its pager pages and pages chosen so far); a page is
    kept only when it adds >= min_new (default max(MIN_ROWS, 20% of the listing's events)).
    `pages`: [{url, family, keys, cap?}] (cap = dated_capacity: new events counted at most cap);
    chosen ones gain `new`."""
    need = min_new if min_new is not None else max(MIN_ROWS, -(-len(base_keys) // 5))
    have, rest, chosen = set(base_keys), list(pages), []

    def gain(p: dict) -> int:
        n = len(p["keys"] - have)
        return n if p.get("cap") is None else min(n, p["cap"])
    while rest and len(chosen) < max_pages:
        rest.sort(key=lambda p: (not (p.get("family") and gain(p) >= need), -gain(p)))
        p = rest.pop(0)
        new = gain(p)
        if new < need:
            break
        chosen.append({**p, "new": new})
        have |= p["keys"]
    return chosen, need


def pagination_start(next_href: str | None, numbers: Iterable[int]) -> int:
    """First page number to request: the number in the page's own next link (rel=next / 'Load more'
    href), else 1 when a page 0 link exists (Drupal pagers are 0-based), else 2."""
    if next_href:
        m = re.search(r"[?&](?:page|paged|pg|p|pageNum|page_no)=(\d+)", next_href) or re.search(r"/page/(\d+)", next_href)
        if m:
            return int(m.group(1))
    return 1 if 0 in set(numbers) else 2


# ── what the venue type implies ─────────────────────────────────────────────

def type_hint(vtype: str | None, city_display: str = "London") -> str | None:
    """LLM hint a venue of this type needs (touring companies / multi-venue listings)."""
    if vtype in TOURING_TYPES:
        return (f"Only performances in {city_display} venues; skip tour dates elsewhere in the country and abroad. "
                "Venue = the hall/theatre name.")
    if vtype in MULTI_VENUE_TYPES:
        return "Name the actual venue/site of each event."
    return None


def type_notes(vtype: str | None, category_hint: str | None) -> list[str]:
    notes = []
    if not vtype:
        notes.append("no --type: set `type:` (drives audience defaults, registry kind, must_determine_venue)")
    elif vtype not in KNOWN_TYPES:
        notes.append(f"type {vtype!r} has no type-derived behaviour; known: {', '.join(KNOWN_TYPES)}")
    if category_hint == "kids" and vtype in OUTDOOR_TYPES + MIXED_TYPES + ("library", "attraction"):
        notes.append(f"type {vtype}: category_hint kids is a crawl focus, events default to family (automatic)")
    if vtype in MULTI_VENUE_TYPES:
        notes.append(f"type {vtype}: must_determine_venue is automatic (true)")
    elif vtype in TOURING_TYPES:
        notes.append(f"type {vtype}: tours elsewhere -> must_determine_venue: true + the hint")
    return notes


# ── the test extraction, judged ─────────────────────────────────────────────

def link_stats(events: list, listing: str) -> dict:
    """{n, specific, search, generic, conflict, none, generic_rate} of the events' links
    (src/normalize/event_url.py levels; a URL one source gives >= 2 titles is generic)."""
    from .normalize.event_url import CONFLICT, GENERIC, NONE, SEARCH, SPECIFIC, generic_keys, url_level
    gen = generic_keys(events, listing=[listing])
    c = Counter(url_level(e.url, e.title, e.venue or "", gen, use_config=False) for e in events)
    n = len(events)
    st = {"n": n, "specific": c[SPECIFIC], "search": c[SEARCH], "generic": c[GENERIC], "conflict": c[CONFLICT],
          "none": c[NONE]}
    st["generic_rate"] = round((n - c[SPECIFIC] - c[SEARCH]) / n, 2) if n else 0.0
    return st


def checks(events: list, today: date, listing: str, min_events: int = MIN_ROWS) -> list[tuple[str, str, str]]:
    """[(check, PASS|WARN|FAIL, detail)] over a test extraction's events (`min_events` 1 for a
    single-event site)."""
    from .validate import crawl_date_mass
    out: list[tuple[str, str, str]] = []
    n = len(events)
    out.append(("events", "PASS" if n >= min_events else "WARN" if n else "FAIL", f"{n} events"))
    if not n:
        return out
    und = sum(1 for e in events if e.date_undetermined)
    out.append(("dates", "PASS" if und <= 0.2 * n else "FAIL", f"{n - und}/{n} with a real date"))
    mass = crawl_date_mass(events, today)
    out.append(("crawl_date_mass", "FAIL" if mass else "PASS",
                mass[0]["detail"] if mass else "one-offs not piled on the crawl date"))
    ls = link_stats(events, listing)
    rate = ls["generic_rate"]
    out.append(("links", "PASS" if rate <= 0.2 else "WARN" if rate <= 0.5 else "FAIL",
                f"{ls['specific']} own page, {ls['search']} search, {ls['generic']} listing/generic, "
                f"{ls['conflict']} wrong-event, {ls['none']} none (generic rate {rate:.0%})"))
    timed = sum(1 for e in events if e.time)
    out.append(("times", "PASS" if timed >= 0.5 * n or all(e.kind != "one_off" for e in events) else "WARN",
                f"{timed}/{n} with a start time"))
    return out


_REMEDY = {
    "events": "few / 0 events: try --modes browser,chrome, a cards adapter (validate_venues.py --adapter-check), "
              "follow_links, or another listing URL",
    "dates": "dates missing: `hint:` saying where dates are; dates only on detail pages -> follow_links "
             "(+ follow.detail) or enrich",
    "crawl_date_mass": "undated items (daily tours, ongoing activities) dated today: `hint:` to skip them or give "
                       "the range, else fix.drop_title_re for them",
    "links": "events point at the listing: adapter.url_sitemap (sitemap lists event pages), follow_links, "
             "json url_template, or spektrix event_url + event_url_check",
    "times": "no start times: enrich: {fields: [time]} when detail pages show them; fix.time_default only for "
             "a verified fixed start time",
}


def remedies(rows: list[tuple[str, str, str]]) -> list[str]:
    """One fix-it line per non-PASS check."""
    return [f"{k}: {_REMEDY[k]}" for k, lv, _ in rows if lv != "PASS" and k in _REMEDY]


def verdict(mode: str | None, rows: list[tuple[str, str, str]]) -> str:
    if mode is None:
        return "FAIL"
    lv = {r[1] for r in rows}
    return "FAIL" if "FAIL" in lv else "WARN" if "WARN" in lv else "PASS"


def enrich_proposal(events: list, listing: str) -> dict | None:
    """`enrich: {fields: [time]}` when most events have their own page but no start time."""
    n = len(events)
    if n < MIN_ROWS:
        return None
    ls = link_stats(events, listing)
    untimed = sum(1 for e in events if not e.time and e.kind == "one_off")
    if ls["specific"] >= 0.6 * n and untimed >= 0.5 * n:
        return {"fields": ["time"], "max": 20}
    return None


# ── output ──────────────────────────────────────────────────────────────────

def proposal(name: str, url: str, *, vtype: str | None, category_hint: str | None, tags: list[str] | None,
             mode: str | None, plan: dict, discover: dict | None = None, enrich: dict | None = None,
             url_sitemap: str | None = None, hint: str | None = None, must_determine_venue: bool = False) -> dict:
    """The venue entry as a dict (defaults omitted), in sites/<city>.yaml key order."""
    d: dict[str, Any] = {"name": name, "url": url}
    if tags:
        d["tags"] = list(tags)
    if vtype:
        d["type"] = vtype
    d["category_hint"] = category_hint or "other"
    if mode and mode != "http":
        d["fetch"] = {"mode": mode}
    if plan.get("extract"):
        d["extract"] = list(plan["extract"])
    adapter = dict(plan["adapter"]) if plan.get("adapter") else None
    if url_sitemap:
        adapter = {**(adapter or {}), "url_sitemap": url_sitemap}
    if adapter:
        d["adapter"] = adapter
    if plan.get("follow"):
        d["follow"] = dict(plan["follow"])
    if discover:
        d["discover"] = discover
    if enrich:
        d["enrich"] = enrich
    if must_determine_venue:
        d["must_determine_venue"] = True
    if hint:
        d["hint"] = hint
    return d


def proposal_yaml(entry: dict) -> str:
    """The entry as a YAML list item, validated against VenueConfig (raises on an invalid block)."""
    import yaml
    from .config import from_legacy
    from_legacy(dict(entry))
    return yaml.safe_dump([entry], sort_keys=False, allow_unicode=True, width=140,
                          default_flow_style=None).rstrip()


def _shape(d: dict | None) -> dict:
    """Comparable summary of a venue dict: fetch mode, extract, adapter kind, follow, discover keys."""
    d = d or {}
    fetch = d.get("fetch") or {}
    a = d.get("adapter") or {}
    disc = d.get("discover") or {}
    pg = disc.get("paginate") or {}
    return {
        "fetch.mode": fetch.get("mode") or "http",
        "extract": list(d.get("extract") or ["jsonld", "adapter", "llm"]),
        "adapter.kind": a.get("kind"),
        "follow.detail": (d.get("follow") or {}).get("detail"),
        "discover.paginate": (pg.get("param", "page"), pg.get("start", 2)) if pg else None,
        "discover.next": bool(disc.get("next")),
        "discover.load_more": bool(disc.get("load_more")),
        "discover.pages": len(disc.get("pages") or []),
        "discover.sitemap": bool(disc.get("sitemap")),
    }


def compare(proposed: dict, committed: dict) -> list[str]:
    """'key: proposed X, committed Y' for every differing _shape field."""
    p, c = _shape(proposed), _shape(committed)
    return [f"{k}: probe {p[k]!r} vs committed {c[k]!r}" for k in p if p[k] != c[k]]
