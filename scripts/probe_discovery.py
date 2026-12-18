#!/usr/bin/env python3
"""Probe a venue site for discovery routes and print a suggested `discover:` block.

    venv/bin/python3 scripts/probe_discovery.py "Horniman Museum"
    venv/bin/python3 scripts/probe_discovery.py --all --limit 30 [--city london]   # lowest DB event counts first
    venv/bin/python3 scripts/probe_discovery.py --url https://example.org/whats-on

Looks for: sitemap.xml (+ robots `Sitemap:` + WP/Yoast index) event URLs, RSS/Atom
autodiscovery, The Events Calendar REST (/wp-json/tribe/events/v1/events), WP REST event
post types (/wp-json/wp/v2/types), .ics / webcal links, ?page=N links and rel=next,
data-next-page / 'load more' buttons, JSON/XHR endpoints named in inline scripts.
Plain honest UA (src/fetch/headers.PROBE_HEADERS), no browser, no LLM; read-only.
Parsers are pure functions (tests/test_discover_probe.py).

Onboarding (ALWAYS run before adding a venue; decisions in src/onboard.py, tests/test_onboard.py):

    venv/bin/python3 scripts/probe_discovery.py --onboard --name "Venue" --url https://x/whats-on \
        --type museum --category-hint exhibition --tags family,museums [--city london]
    venv/bin/python3 scripts/probe_discovery.py --onboard "Existing Venue"   # re-probe; diff vs committed YAML

fetch-mode ladder http -> browser -> chrome (cheapest with real event content; chrome only when the
others fail; a wall chrome cannot pass = FAIL, never solved), discover (paginate / next / load_more,
verified by fetching page 2), adapter (Spektrix > inline js_array/json > JSON-LD > follow_links with a
sampled detail parser > auto reducer + LLM), a test extraction through the real pipeline (discover,
sources, link recovery, build), checks (events, dates, crawl_date_mass, generic-link rate, times),
then a ready-to-paste YAML entry + PASS/WARN/FAIL. The chosen listing body is stored in the scrape
cache so `main.py crawl --test-site` / `validate_venues.py --adapter-check` reuse it.
Flags: --modes http,browser (subset/order), --no-chrome, --no-llm (deterministic sources only),
--no-extract (decide only).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import yaml  # noqa: E402

from src.discover import parse_sitemap, sitemap_frontier  # noqa: E402
from src.fetch.headers import PROBE_HEADERS  # noqa: E402

TIMEOUT = 20
RECENT_DAYS = 60
_A = re.compile(r"<(a|link|button|div|span)\b([^>]*)>", re.I)
_ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_PAGE_Q = re.compile(r"[?&](page|paged|pg|p|pageNum|page_no)=(\d+)", re.I)
_PAGE_PATH = re.compile(r"/page/(\d+)/?$", re.I)
_LOAD_ATTRS = ("data-next-page", "data-page", "data-next", "data-load-more", "data-offset", "data-current-page",
               "data-max-pages", "data-url", "data-endpoint", "data-ajax-url")
_SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script>", re.I | re.S)
_STR = re.compile(r"""["'`]((?:https?:)?//?[^"'`\s<>]{3,200})["'`]""")
_XHR = re.compile(r"/api/|wp-json/|admin-ajax\.php|graphql|\.json\b|/ajax/|/feeds?/|[?&]format=json|whats-on-api", re.I)
_STATIC = re.compile(r"\.(?:js|css|png|jpe?g|gif|svg|webp|woff2?|ico|mp4)(?:[?#]|$)|/oembed/|googletagmanager|"
                     r"google-analytics|facebook|twitter|cookie|recaptcha|gstatic|wp-json/?$|/wp/v2/pages/", re.I)
_EVENT_WORD = re.compile(r"event|whats-?on|exhibition|performance|show|programme|calendar|listing|course|talk", re.I)


def _attrs(tag_body: str) -> dict[str, str]:
    return {m[1].lower(): (m[2] if m[2] is not None else m[3]) for m in _ATTR.finditer(tag_body)}


def _tags(html: str):
    for m in _A.finditer(html or ""):
        yield m[1].lower(), _attrs(m[2])


# ── pure finders ─────────────────────────────────────────────────────────────

def find_feeds(html: str, base: str) -> list[str]:
    """RSS/Atom autodiscovery links (<link rel=alternate type=application/rss+xml|atom+xml>)."""
    out = []
    for tag, a in _tags(html):
        if tag == "link" and "alternate" in a.get("rel", "").lower() and \
                re.search(r"rss|atom", a.get("type", ""), re.I) and a.get("href"):
            href = urljoin(base, a["href"])
            if not re.search(r"/comments/feed|/oembed", href) and href not in out:
                out.append(href)
    return out


def find_ics(html: str, base: str) -> list[str]:
    out = []
    for tag, a in _tags(html):
        h = a.get("href", "")
        if h and re.search(r"\.ics(?:[?#]|$)|^webcal:|[?&]ical=|/ical/?(?:[?#]|$)|outlook-ical", h, re.I):
            u = h if h.startswith("webcal:") else urljoin(base, h)
            if u not in out:
                out.append(u)
    return out[:5]


def find_pagination(html: str, base: str) -> dict | None:
    """{param, max} for ?<param>=N links on the listing's own path, or {path_style: True, max} for
    WordPress /page/N/; None when there are no numbered page links."""
    own = urlsplit(base).path.rstrip("/")
    q: Counter = Counter()
    hi: dict[str, int] = {}
    path_max = 0
    for tag, a in _tags(html):
        h = a.get("href")
        if not h or tag not in ("a", "link"):
            continue
        u = urljoin(base, h.replace("&amp;", "&"))
        sp = urlsplit(u)
        if sp.netloc and sp.netloc != urlsplit(base).netloc:
            continue
        m = _PAGE_Q.search("?" + sp.query) if sp.query else None
        if m and sp.path.rstrip("/") == own:
            q[m[1]] += 1
            hi[m[1]] = max(hi.get(m[1], 0), int(m[2]))
        pm = _PAGE_PATH.search(sp.path)
        if pm and sp.path[:pm.start()].rstrip("/") == own:
            path_max = max(path_max, int(pm[1]))
    if q:
        param = q.most_common(1)[0][0]
        return {"param": param, "max": hi[param]}
    if path_max:
        return {"path_style": True, "max": path_max}
    return None


def find_rel_next(html: str, base: str) -> str | None:
    for tag, a in _tags(html):
        if tag in ("a", "link") and "next" in a.get("rel", "").lower().split() and a.get("href"):
            return urljoin(base, a["href"].replace("&amp;", "&"))
    return None


def page_numbers(html: str, base: str, param: str) -> set[int]:
    """Numbers of ?<param>=N links on the listing's own path."""
    own = urlsplit(base).path.rstrip("/")
    out: set[int] = set()
    rx = re.compile(rf"[?&]{re.escape(param)}=(\d+)")
    for tag, a in _tags(html):
        h = a.get("href")
        if h and tag in ("a", "link"):
            sp = urlsplit(urljoin(base, h.replace("&amp;", "&")))
            m = rx.search("?" + sp.query) if sp.query else None
            if m and sp.path.rstrip("/") == own:
                out.add(int(m[1]))
    return out


_A_TEXT = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.I | re.S)


def find_next_page(html: str, base: str, param: str) -> str | None:
    """href of the 'next' / 'load more' control that carries ?<param>=N (Drupal 'Load More' pager
    links, '›' buttons), else None."""
    for m in _A_TEXT.finditer(html or ""):
        a = _attrs(m[1])
        h = a.get("href", "")
        if not re.search(rf"[?&]{re.escape(param)}=\d+", h):
            continue
        label = " ".join([a.get("rel", ""), a.get("class", ""), a.get("aria-label", ""), a.get("title", ""),
                          re.sub(r"<[^>]+>", " ", m[2])])
        if re.search(r"\bnext\b|load[-_ ]?more|show[-_ ]?more|view[-_ ]?more|›|»|→", label, re.I):
            return urljoin(base, h.replace("&amp;", "&"))
    return None


def find_load_more(html: str) -> dict | None:
    """The 'load more' control: its data-* attributes (data-next-page=2, data-url, …)."""
    for tag, a in _tags(html):
        data = {k: v for k, v in a.items() if k in _LOAD_ATTRS}
        cls = a.get("class", "") + " " + a.get("id", "")
        if data and (re.search(r"load[-_ ]?more|btn-load|paginat|show[-_]more", cls, re.I) or "data-next-page" in data):
            return {"tag": tag, "class": a.get("class", "").strip(), **data}
    m = re.search(r"<(?:a|button)\b[^>]*>\s*(?:<[^>]+>\s*)*(load more|show more|view more|see more)\b", html or "", re.I)
    return {"text": m[1]} if m else None


def find_xhr(html: str, base: str) -> list[str]:
    """JSON/XHR endpoints named in inline <script>s (API paths, wp-json, admin-ajax, .json)."""
    out: list[str] = []
    for body in _SCRIPT.findall(html or ""):
        for s in _STR.findall(body.replace("\\/", "/")):
            if _XHR.search(s) and not _STATIC.search(s):
                u = urljoin(base, s)
                if u not in out:
                    out.append(u)
    return out[:8]


def event_prefix(listing_url: str, links: list[str]) -> str:
    """Regex for event detail URLs: the commonest first path segment among same-site links one
    level below an event-ish segment ('/whats-on/<slug>'), else the listing path."""
    host = urlsplit(listing_url).netloc
    c: Counter = Counter()
    for u in links:
        sp = urlsplit(u)
        segs = [x for x in sp.path.split("/") if x]
        if sp.netloc in ("", host) and len(segs) >= 2 and _EVENT_WORD.search(segs[0]):
            c[segs[0]] += 1
    if c:
        return f"/{re.escape(c.most_common(1)[0][0])}/[^/?#]+"
    path = urlsplit(listing_url).path.rstrip("/")
    return f"{re.escape(path)}/[^/?#]+" if path else r"/events?/[^/?#]+"


def sitemap_summary(entries: list[tuple[str, str]], pattern: str, today: date) -> dict:
    match = sitemap_frontier(entries, pattern, today=today, max_urls=10_000)
    recent = sitemap_frontier(entries, pattern, today=today, since_days=RECENT_DAYS, max_urls=10_000)
    dated = sum(1 for _, lm in entries if lm)
    return {"locs": len(entries), "match": len(match), "recent": len(recent), "dated": dated,
            "sample": match[:3]}


def suggest(f: dict) -> tuple[dict, list[str]]:
    """(suggested `discover:` block, notes) from probe findings."""
    disc: dict = {}
    notes: list[str] = []
    if f.get("tribe"):
        notes.append(f"Tribe REST: {f['tribe']['total']} events → url: {f['tribe']['url']} + adapter: {{kind: tribe}}")
    for t in f.get("wp_types") or []:
        notes.append(f"WP REST event type '{t['type']}': {t.get('total', '?')} posts at {t['url']} (post dates only?)")
    sm = max(f.get("sitemaps") or [], key=lambda s: s["match"], default=None)
    if sm and sm["match"] >= 3:
        block = {"url": sm["url"], "pattern": f["pattern"] + "$", "max": min(150, max(30, sm["recent"] * 2 or 60))}
        if sm["dated"] and sm["match"] > 150:
            block["since_days"] = 365
        disc["sitemap"] = block
        notes.append(f"sitemap {sm['url']}: {sm['match']} event URLs ({sm['recent']} changed ≤{RECENT_DAYS}d); "
                     "needs extract: [follow_links] (+ follow.detail) or use: pages")
    for u in f.get("feeds") or []:
        notes.append(f"feed: {u}")
    for u in f.get("ics") or []:
        notes.append(f"ics: {u}")
    pg = f.get("paginate")
    if pg and pg.get("param"):
        # pagers often show a window (1 2 3 … next): the highest number seen is a floor
        start = pg.get("start", 2)
        disc["paginate"] = {"param": pg["param"], "start": start, "max_pages": min(10, max(5, pg["max"] - start + 1))}
    elif f.get("rel_next"):
        disc["next"] = "link[rel=next], a[rel=next]"
        disc["max_pages"] = 5
    elif pg and pg.get("path_style"):
        disc["next"] = "a.next, a[rel=next], .pagination .next a"
        notes.append(f"WP /page/N/ pagination (max seen {pg['max']}); check the next-link selector")
    lm = f.get("load_more")
    if lm:
        if lm.get("data-next-page"):
            ajax = next((u for u in f.get("xhr") or [] if "admin-ajax" in u or "/api/" in u), None)
            disc["load_more"] = {"attr": "data-next-page",
                                 "url_template": (ajax + ("&" if "?" in ajax else "?") + "page={n}") if ajax
                                 else "<endpoint>?page={n}"}
            notes.append("load more: confirm the XHR the button calls (browser devtools / site JS)")
        else:
            notes.append(f"load-more control without page attr: {lm}")
    for u in (f.get("xhr") or [])[:4]:
        notes.append(f"xhr: {u}")
    return disc, notes


# ── network probes ───────────────────────────────────────────────────────────

async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response | None:
    try:
        return await client.get(url, headers=PROBE_HEADERS, follow_redirects=True, timeout=TIMEOUT)
    except httpx.HTTPError:
        return None


def _json(r: httpx.Response | None):
    if r is None or r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
        return None
    try:
        return r.json()
    except ValueError:
        return None


async def _sitemaps(client, root: str, pattern: str, today: date) -> list[dict]:
    cands: list[str] = []
    r = await _get(client, root + "/robots.txt")
    if r is not None and r.status_code == 200:
        cands += [m.strip() for m in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r.text)]
    cands += [root + p for p in ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml")]
    out, seen = [], set()
    for u in dict.fromkeys(cands):
        if u in seen or len(out) >= 3:
            continue
        r = await _get(client, u)
        if r is None or r.status_code != 200:
            continue
        seen.add(str(r.url))
        kind, entries = parse_sitemap(r.text)
        if kind == "index":
            kids = [loc for loc, _ in entries]
            pref = [k for k in kids if _EVENT_WORD.search(k)] or kids[:3]
            entries = []
            for k in pref[:6]:
                kr = await _get(client, k)
                if kr is not None and kr.status_code == 200:
                    entries += parse_sitemap(kr.text)[1]
        if kind:
            s = sitemap_summary(entries, pattern, today)
            out.append({"url": u, "kind": kind, **s})
    return out


async def _wp(client, root: str) -> tuple[dict | None, list[dict]]:
    tribe = None
    r = await _get(client, root + "/wp-json/tribe/events/v1/events?per_page=1&start_date=now")
    j = _json(r)
    if isinstance(j, dict) and "events" in j:
        tribe = {"url": root + "/wp-json/tribe/events/v1/events?per_page=50&start_date=now",
                 "total": j.get("total", len(j["events"]))}
    types = []
    j = _json(await _get(client, root + "/wp-json/wp/v2/types"))
    if isinstance(j, dict):
        for slug, t in j.items():
            if isinstance(t, dict) and re.search(r"event|exhibition|whats|performance|show", slug, re.I):
                base = t.get("rest_base") or slug
                rr = await _get(client, f"{root}/wp-json/wp/v2/{base}?per_page=1")
                total = rr.headers.get("x-wp-total") if rr is not None and rr.status_code == 200 else None
                types.append({"type": slug, "url": f"{root}/wp-json/wp/v2/{base}", "total": total})
    return tribe, types


async def probe(url: str, client: httpx.AsyncClient, today: date | None = None, *,
                html: str | None = None, final: str | None = None) -> dict:
    """Discovery findings for a listing. `html` (+ `final` URL): an already fetched (e.g. rendered)
    body to read instead of a plain GET; sitemaps / WP REST are always plain GETs."""
    today = today or date.today()
    f: dict = {"url": url}
    if html is not None:
        f["status"], f["final_url"] = 200, final or url
        base = final or url
    else:
        r = await _get(client, url)
        if r is None:
            f["status"] = "error"
            return f
        f["status"], f["final_url"] = r.status_code, str(r.url)
        html = r.text if r.status_code == 200 else ""
        base = str(r.url)
    sp = urlsplit(base)
    root = f"{sp.scheme}://{sp.netloc}"
    links = [urljoin(base, a.get("href")) for t, a in _tags(html) if t == "a" and a.get("href")]
    f["pattern"] = event_prefix(base, links)
    f["listing_links"] = len({u for u in links if re.search(f["pattern"], u)})
    f["feeds"], f["ics"] = find_feeds(html, base), find_ics(html, base)
    f["paginate"], f["rel_next"] = find_pagination(html, base), find_rel_next(html, base)
    if f["paginate"] and f["paginate"].get("param"):
        from src.onboard import pagination_start
        prm = f["paginate"]["param"]
        f["paginate"]["start"] = pagination_start(find_next_page(html, base, prm) or f["rel_next"],
                                                  page_numbers(html, base, prm))
    f["load_more"], f["xhr"] = find_load_more(html), find_xhr(html, base)
    f["sitemaps"] = await _sitemaps(client, root, f["pattern"], today)
    f["tribe"], f["wp_types"] = await _wp(client, root)
    return f


# ── onboarding (src/onboard.py decides; this part does the network) ─────────

def _log(msg: str) -> None:
    print(f"  [onboard] {msg}", file=sys.stderr, flush=True)


_FETCHED: dict[tuple[str, str], object] = {}    # (mode, url) -> FetchResult with a body, one onboard run


async def _fetch(mode: str, url: str, name: str, client: httpx.AsyncClient):
    """One fetch in `mode` (src/fetch FETCHERS; consent stripped like the crawl), memoised for the
    onboard run (candidate / pager / detail pages are fetched once, then reused by the test extraction)."""
    from src.config import VenueConfig
    from src.fetch import FETCHERS
    from src.fetch.types import FetchResult, FetchStatus
    if (mode, url) in _FETCHED:
        return _FETCHED[(mode, url)]
    try:
        fr = await FETCHERS[mode](VenueConfig(name=name, url=url, fetch={"mode": mode}), url, client=client)
    except Exception as e:     # noqa: BLE001 — a probe never raises
        return FetchResult(FetchStatus.ERROR, url=url, note=f"{type(e).__name__}: {e}"[:200])
    if fr.body:
        from src.consent import strip_consent_html
        fr.body = strip_consent_html(fr.body, name)
        _FETCHED[(mode, url)] = fr
    return fr


async def _verify_pages(disc: dict, fr, mode: str, name: str, client, today: date, lang: str,
                        notes: list[str]) -> dict:
    """Keep a discover rule only when its first extra page adds event links / dated cards."""
    from src import onboard as O
    from src.discover import next_href, with_param, with_path
    base = fr.url
    seen = set(O.event_hrefs(fr.body, base))
    out = dict(disc)
    tests = []
    if "paginate" in disc:
        pg = disc["paginate"]
        u = with_path(base, pg["template"], pg["start"]) if pg.get("template") else with_param(base, pg["param"], pg["start"])
        tests.append(("paginate", u))
    if disc.get("next"):
        tests.append(("next", next_href(fr.body, base, disc["next"])))
    lm = disc.get("load_more")
    if lm and "<endpoint>" in lm.get("url_template", ""):
        out.pop("load_more")
        notes.append("load more button without a known endpoint: find the XHR in devtools, then "
                      "discover.load_more {attr, url_template}")
    for key, u in tests:
        if not u:
            out.pop(key, None)
            if key == "next":
                out.pop("max_pages", None)
            continue
        pfr = await _fetch(mode, u, name, client)
        sig = O.page_signals(pfr.body, pfr.url or u, today, lang, name) if pfr.body else {}
        new = set(O.event_hrefs(pfr.body, pfr.url or u)) - seen if pfr.body else set()
        if new or sig.get("dated_cards", 0) >= O.MIN_ROWS and not sig.get("blocked"):
            notes.append(f"discover.{key}: {u} adds {len(new)} event links, {sig.get('dated_cards', 0)} dated cards")
        else:
            out.pop(key, None)
            if key == "next":
                out.pop("max_pages", None)
            notes.append(f"discover.{key} dropped: {u} adds nothing ({pfr.status.value})")
    return out


async def _sample_details(sig: dict, fr, mode: str, name: str, client, ctx, n: int = 0,
                          links: list[str] | None = None, lang: str = "en") -> dict | None:
    """Fetch up to n (O.DETAIL_SAMPLE) event links spread across the listing (+ discover pages:
    `links`), run every detail parser on each and pick follow.detail by O.score_detail_parsers."""
    from src import onboard as O
    from src.fetch.types import is_blocked_page
    from src.sources.detail_parsers import DETAIL_PARSERS
    from src.sources.follow_links import raw_from_detail
    pat = sig.get("pattern")
    if not pat:
        return None
    links = [u for u in (links if links is not None else O.event_hrefs(fr.body, fr.url)) if re.search(pat, u)]
    sem = asyncio.Semaphore(4)

    async def one(u: str) -> dict | None:
        async with sem:
            dfr = await _fetch(mode, u, name, client)
        if not dfr.body or is_blocked_page(dfr.body):
            return None
        s: dict = {}
        for k in (None, *DETAIL_PARSERS):
            try:
                r = raw_from_detail(dfr.body, dfr.url or u, ctx, pat) if k is None else \
                    DETAIL_PARSERS[k](dfr.body, dfr.url or u, ctx, pat)
            except Exception:   # noqa: BLE001
                r = None
            s[k] = r if isinstance(r, list) else [r] if r else []
        return s
    picked = O.spread_sample(links, n or O.DETAIL_SAMPLE)
    samples = [s for s in await asyncio.gather(*(one(u) for u in picked)) if s is not None]
    scores = O.score_detail_parsers(samples, ctx.today, lang)
    best = O.pick_detail_parser(scores) if samples else None
    b = scores.get(best, {})
    return {"pattern": pat, "links": len(links), "sampled": len(samples), "tried": len(picked),
            "hits": b.get("pages", 0), "parser": best, "records": b.get("records", 0),
            "scores": {("default" if k is None else k): v for k, v in scores.items() if v["pages"]}}


async def _extra_pages(sig: dict, fr, mode: str, name: str, disc: dict, client, today: date, lang: str,
                       notes: list[str]) -> tuple[list[str], list[str]]:
    """discover.pages: fetch up to O.EXTRA_FETCH candidate listing pages (O.listing_candidates, family
    first) in the listing's mode and keep those adding >= N events the listing (+ its pager pages)
    lacks. -> (page URLs, event links of listing + pager + chosen pages)."""
    from src import onboard as O
    from src.config import from_legacy
    from src.discover import discover
    pat = sig.get("pattern")
    base_html = [fr.body]
    if disc:                                            # pager pages are part of the listing already
        try:
            cfg = from_legacy({"name": name, "url": fr.url, "fetch": {"mode": mode}, "discover": disc})
            d = await discover(cfg, fr, lambda u, m: _fetch(m, u, name, client), today=today)
            base_html += [p.fr.body for p in d.pages if p.fr is not None and p.fr.body]
        except Exception as e:   # noqa: BLE001
            notes.append(f"extra pages: pager walk failed ({type(e).__name__})")
    base = set().union(*(O.page_event_keys(h, fr.url, today, pat, name) for h in base_html))
    links = list(dict.fromkeys(u for h in base_html for u in O.event_hrefs(h, fr.url)))
    cands = O.listing_candidates(fr.body, fr.url, O.event_hrefs(fr.body, fr.url))
    if not cands:
        return [], links
    _log(f"{name}: {len(cands)} candidate listing pages")
    pages = []
    from src.normalize.event_url import canon
    detail_dates = O.needs_detail(sig)                 # follow_links: links are the events
    for c in cands:
        cfr = await _fetch(mode, c["url"], name, client)
        final = cfr.url or c["url"]
        csig = O.page_signals(cfr.body, final, today, lang, name) if cfr.body else {}
        if not cfr.body or csig.get("blocked"):
            pages.append({**c, "keys": set(), "status": cfr.status.value})
            continue
        if canon(final) == canon(fr.url):
            continue                                       # redirects to the listing
        pages.append({**c, "keys": O.page_event_keys(cfr.body, final, today, pat, name), "html": cfr.body,
                      "final": final, "cap": O.dated_capacity(csig, detail_dates)})
    chosen, need = O.select_extra_pages(base, pages)
    got = {p["url"] for p in chosen}
    notes.append(f"extra listing pages (need >= {need} new dated events over the listing's {len(base)}): " + "; ".join(
        f"{'+' if p['url'] in got else '-'}{p['url']} {len(p['keys'] - base)} new"
        + (f" (dated <= {p['cap']})" if p.get("cap") is not None else "")
        + (f" ({p['status']})" if p.get("status") else "") for p in pages))
    for p in chosen:
        links += [u for u in O.event_hrefs(p["html"], p["final"]) if u not in links]
    return [p["url"] for p in chosen], links


async def _extract(entry: dict, fr, mode: str, client, ctx_city, today: date, llm: bool):
    """Test extraction through the real pipeline: discover -> sources -> link recovery -> build."""
    from src.config import from_legacy
    from src.discover import discover
    from src.sources.base import SourceCtx
    from src.sources.html_sites import WINDOW_DAYS, parse_venue
    cfg = from_legacy(dict(entry))
    if not llm:
        cfg = cfg.model_copy(update={"extract": [k for k in cfg.extract if k != "llm"] or ["jsonld"]})
    ctx = SourceCtx(http=client, today=today, window_days=WINDOW_DAYS, city=ctx_city)

    async def get(u: str, m: str):
        return await _fetch(m, u, cfg.name, client)
    pages = []
    if cfg.discover and cfg.discover.active:
        d = await discover(cfg, fr, get, today=today)
        ctx.frontier = list(d.frontier)
        pages = d.pages
    events, st = await parse_venue(cfg, fr, ctx, pages or None)
    return events, st, ctx


async def onboard(name: str, url: str, *, city: str = "london", vtype: str | None = None,
                  category_hint: str | None = None, tags: list[str] | None = None,
                  modes: tuple[str, ...] | None = None, llm: bool = True, extract: bool = True,
                  committed: dict | None = None) -> dict:
    """Probe one listing end to end (module doc, 'Onboarding'); a report dict (see _onboard_report)."""
    from src import onboard as O
    from src import store
    from src.config import get_city
    from src.fetch.chrome import chrome_enabled
    from src.sources.base import SourceCtx
    from src.sources.html_sites import city_today
    from src.sources.spektrix import detect as spektrix_detect
    c = get_city(city)
    today = city_today(c)
    modes = tuple(modes or O.MODE_LADDER)
    rep: dict = {"name": name, "url": url, "city": c.name, "trials": [], "notes": [], "checks": [],
                 "entry": None, "mismatches": []}
    used: set[str] = set()
    _FETCHED.clear()
    single = vtype == "festival"                 # a festival home page may name just one upcoming date
    async with httpx.AsyncClient() as client:
        try:
            frs, trials = {}, []
            for mode in modes:
                if mode == "chrome" and not chrome_enabled():
                    trials.append((mode, {"error": "chrome disabled (EVENTS_CHROME=0 / --no-chrome)"}))
                    continue
                _log(f"{name}: fetch {mode}")
                used.add(mode)
                fr = await _fetch(mode, url, name, client)
                sig = O.page_signals(fr.body, fr.url or url, today, c.lang, name) if fr.body else \
                    {"error": f"{fr.status.value}: {fr.note}"}
                if fr.status.value == "blocked":
                    sig["blocked"] = True
                sig["status"] = fr.status.value
                trials.append((mode, sig))
                frs[mode] = fr
                if O.content_ok(sig, single)[0]:
                    break
            mode, why = O.pick_mode(trials, single)
            rep["trials"] = [(m, O.content_ok(sg, single)[1]) for m, sg in trials]
            rep["mode"], rep["mode_why"] = mode, why
            rep["notes"] += O.type_notes(vtype, category_hint)
            if mode is None:
                rep["notes"].append("no fetch mode gets event content: look for a feed / ICS / ticketing API / "
                                    "aggregator, else add it disabled with a health: block (never a bypass)")
                rep["verdict"] = "FAIL"
                if committed is not None:
                    rep["mismatches"] = [f"probe: no fetch mode with event content (committed fetch.mode "
                                         f"{(committed.get('fetch') or {}).get('mode', 'http')})"]
                return rep
            fr = frs[mode]
            fr.url = fr.url or url
            sig = dict(trials[[m for m, _ in trials].index(mode)][1])
            rep["signals"] = {k: v for k, v in sig.items() if k != "islands"}
            if fr.status.value == "ok":
                store.save_scrape(url, name, fr.body, status="ok", final_url=fr.url, note=f"onboard {mode}",
                                  http_code=fr.http_code)
            _log(f"{name}: discovery probes")
            f = await probe(url, client, today, html=fr.body, final=fr.url)
            disc, dnotes = suggest(f)
            rep["notes"] += [n for n in dnotes if not n.startswith("sitemap ")]
            sitemap = disc.pop("sitemap", None)
            disc = await _verify_pages(disc, fr, mode, name, client, today, c.lang, rep["notes"])
            sp = spektrix_detect(fr.body, fr.url)
            spk = {"client": sp.client, "domain": sp.domain} if sp else None
            links = None
            if not spk and not sig.get("islands"):         # API / inline data carry the whole programme
                extra, links = await _extra_pages(sig, fr, mode, name, disc, client, today, c.lang, rep["notes"])
                if extra:
                    disc["pages"] = extra
            detail = None
            ctx = SourceCtx(http=client, today=today, window_days=90, city=c)
            if not spk and not sig.get("islands") and sig.get("jsonld", 0) < O.MIN_ROWS and O.needs_detail(sig):
                _log(f"{name}: sampling detail pages")
                detail = await _sample_details(sig, fr, mode, name, client, ctx, links=links, lang=c.lang)
                if detail and detail.get("scores"):
                    rep["detail_scores"] = detail["scores"]
                    rep["detail_sampled"] = f"{detail['sampled']}/{detail['tried']} of {detail['links']} links"
            plan = O.pick_extract(sig, spektrix=spk, tribe=f.get("tribe"), detail=detail)
            rep["notes"] += plan.pop("notes")
            rep["extract_why"] = plan.pop("why", "")
            if plan.get("extract") == ["follow_links"] and sitemap:
                disc["sitemap"] = sitemap
                rep["notes"].append(f"sitemap frontier {sitemap['url']} added for follow_links")
            hint = O.type_hint(vtype, c.display_name)
            entry = O.proposal(name, url, vtype=vtype, category_hint=category_hint, tags=tags, mode=mode, plan=plan,
                               discover=disc or None, hint=hint,
                               must_determine_venue=vtype in O.TOURING_TYPES)
            rep["entry"] = entry
            if extract:
                _log(f"{name}: test extraction ({'with' if llm else 'no'} LLM)")
                events, st, xctx = await _extract(entry, fr, mode, client, c, today, llm)
                ls = O.link_stats(events, url)
                sm_url = (sitemap or {}).get("url") or next((x["url"] for x in f.get("sitemaps") or []
                                                            if x.get("match")), None)
                if events and ls["generic_rate"] > 0.2 and sm_url and not spk:
                    trial = {**entry, "adapter": {**(entry.get("adapter") or {}), "url_sitemap": sm_url}}
                    ev2, st2, x2 = await _extract(trial, fr, mode, client, c, today, llm)
                    if ev2 and O.link_stats(ev2, url)["generic_rate"] < ls["generic_rate"] - 0.1:
                        rep["notes"].append(f"adapter.url_sitemap {sm_url}: generic links "
                                            f"{ls['generic_rate']:.0%} -> {O.link_stats(ev2, url)['generic_rate']:.0%}")
                        entry, events, st, xctx = trial, ev2, st2, x2
                        rep["entry"] = entry
                if spk:                                  # Spektrix event_url the test crawl inferred
                    from src.sources.spektrix_url import proposal_note
                    rep["notes"] += proposal_note(entry, url)
                enr = O.enrich_proposal(events, url)
                if enr:
                    entry["enrich"] = enr
                    rep["notes"].append("enrich: most events have their own page but no time (detail-page gap-fill)")
                rep["events"] = len(events)
                rep["source"] = st.get("source")
                rep["stats"] = {k: v for k, v in xctx.stats.items() if k.startswith(("links.", "discover.", "follow_links.",
                                                                                     "adapter.", "spektrix."))}
                rep["errors"] = list(st.get("errors") or [])[:3]
                rep["checks"] = O.checks(events, today, url, min_events=1 if single else O.MIN_ROWS)
                rep["notes"] += O.remedies(rep["checks"])
                rep["sample"] = [f"{e.date}{' ' + e.time if e.time else ''} | {e.title[:60]} | {e.url}" for e in events[:5]]
                if not llm:
                    rep["notes"].append("LLM not run (--no-llm): LLM-only venues show 0 events here")
            rep["verdict"] = O.verdict(mode, rep["checks"])
            rep["yaml"] = O.proposal_yaml(entry)
            if committed is not None:
                rep["mismatches"] = O.compare(entry, committed)
            return rep
        finally:
            if used & {"browser", "browser_stealth"}:
                from src.fetch.browser import close_browser
                await close_browser()
            if "chrome" in used:
                from src.fetch.chrome import close_chrome
                await close_chrome()


def _onboard_report(r: dict) -> str:
    out = [f"## {r['name']}  [{r.get('verdict', '?')}]  {r['url']}",
           "fetch: " + " | ".join(f"{m}: {w}" for m, w in r["trials"]) + f"  -> {r.get('mode') or 'NONE'}"]
    if r.get("signals"):
        s = r["signals"]
        out.append(f"page: {s.get('text_len')} chars, jsonld {s.get('jsonld')}, dated cards {s.get('dated_cards')}, "
                   f"event links {s.get('event_links')} ({s.get('pattern')}), platform {s.get('platform')}")
    if r.get("extract_why"):
        out.append(f"extract: {r['extract_why']}")
    if r.get("detail_scores"):
        ds = sorted(r["detail_scores"].items(), key=lambda kv: (-kv[1]["pages"], -kv[1]["timed"], -kv[1]["records"]))
        out.append(f"detail parsers ({r.get('detail_sampled')}; sane dated pages/records/timed): " + ", ".join(
            f"{k} {v['pages']}/{v['records']}/{v['timed']}{' pile' if v['pile'] else ''}" for k, v in ds))
    if "events" in r:
        out.append(f"test extraction: {r['events']} events via {r.get('source') or '-'}; "
                   + " ".join(f"{k}={v}" for k, v in sorted(r.get("stats", {}).items())))
        out += [f"  ! {e}" for e in r.get("errors") or []]
        out += [f"  {lv:<4} {k}: {d}" for k, lv, d in r["checks"]]
        out += [f"    {x}" for x in r.get("sample") or []]
    out += [f"  - {n}" for n in r["notes"]]
    if r.get("mismatches") is not None and "committed" in r:
        out.append("vs committed: " + ("matches" if not r["mismatches"] else "; ".join(r["mismatches"])))
    if r.get("yaml"):
        out += ["# --- sites/%s.yaml ---" % r["city"], r["yaml"]]
    return "\n".join(out)


async def _onboard_main(a) -> int:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")                  # LLM backend keys, like main.py
    from src import config
    name, url, vtype, ch, tags, committed = a.name, a.url, a.type, a.category_hint, \
        [t for t in (a.tags or "").split(",") if t], None
    if a.venue:
        v = next((v for v in config.all_venues() if v.name.lower() == a.venue.lower()), None)
        if v is None:
            raise SystemExit(f"no venue named {a.venue!r}")
        name, url = v.name, url or v.resolved_url(date.today().year)
        vtype, ch, tags = vtype or v.type, ch or v.category_hint, tags or list(v.tags)
        committed = v.model_dump(exclude_defaults=True, mode="json")
    if not (name and url):
        raise SystemExit("--onboard needs --name and --url (or an existing venue name)")
    modes = tuple(m for m in (a.modes.split(",") if a.modes else ()) if m) or None
    if a.no_chrome:
        from src.onboard import MODE_LADDER
        modes = tuple(m for m in (modes or MODE_LADDER) if m != "chrome")
    r = await onboard(name, url, city=a.city, vtype=vtype, category_hint=ch, tags=tags, modes=modes,
                      llm=not a.no_llm, extract=not a.no_extract, committed=committed)
    if committed is not None:
        r["committed"] = True
    print(_onboard_report(r))
    if a.json:
        Path(a.json).write_text(json.dumps(r, indent=1, default=str))
    return 1 if r.get("verdict") == "FAIL" else 0


def _db_counts(city: str) -> dict[str, int]:
    db = ROOT / "cache" / "memory.db"
    if not db.exists():
        return {}
    con = sqlite3.connect(db)
    try:
        return dict(con.execute("select source, count(*) from events where city=? group by source", (city,)))
    finally:
        con.close()


def _targets(args) -> list[tuple[str, str, int | None]]:
    from src import config
    if args.url:
        return [(args.url, args.url, None)]
    vs = [v for v in config.load_venues(args.city) if v.fetch.mode != "api"]
    counts = _db_counts(args.city)
    year = date.today().year
    if args.venue:
        vs = [v for v in vs if v.name.lower() == args.venue.lower()] or \
             [v for v in config.all_venues() if v.name.lower() == args.venue.lower()]
        if not vs:
            raise SystemExit(f"no venue named {args.venue!r}")
        return [(v.name, v.resolved_url(year), counts.get(v.name, 0)) for v in vs]
    vs = [v for v in vs if not (v.discover and v.discover.active)
          and not v.url.endswith((".xml", ".json", ".ics")) and "wp-json" not in v.url]
    vs = [v for v in vs if counts.get(v.name, 0) >= args.min_events]
    vs.sort(key=lambda v: (counts.get(v.name, 0), v.name))
    return [(v.name, v.resolved_url(year), counts.get(v.name, 0)) for v in vs[:args.limit]]


def _report(name: str, f: dict, n: int | None) -> str:
    disc, notes = suggest(f)
    head = f"## {name}  (db events: {n if n is not None else '?'}; HTTP {f.get('status')}; " \
           f"listing event links: {f.get('listing_links', 0)}; pattern {f.get('pattern', '')})"
    out = [head]
    out += [f"#  {x}" for x in notes] or ["#  nothing found"]
    if disc:
        out.append(yaml.safe_dump({"discover": disc}, sort_keys=False, allow_unicode=True, width=120).rstrip())
    return "\n".join(out)


async def _main(args) -> int:
    targets = _targets(args)
    sem = asyncio.Semaphore(args.concurrency)
    async with httpx.AsyncClient() as client:
        async def one(t):
            async with sem:
                return t, await probe(t[1], client)
        res = await asyncio.gather(*(one(t) for t in targets))
    for (name, _, n), f in res:
        print(_report(name, f, n) + "\n")
    if args.json:
        Path(args.json).write_text(json.dumps([{"name": t[0], "db": t[2], **f} for t, f in res], indent=1, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("venue", nargs="?")
    p.add_argument("--all", action="store_true", help="active venues, lowest DB event counts first")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--min-events", type=int, default=0, help="--all: skip venues with fewer DB events (1 = skip dead/blocked)")
    p.add_argument("--city", default="london")
    p.add_argument("--url")
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--json", help="also write raw findings to this file")
    o = p.add_argument_group("onboarding (--onboard)")
    o.add_argument("--onboard", action="store_true", help="full onboarding probe -> YAML entry + PASS/WARN/FAIL")
    o.add_argument("--name", help="venue name (new venue)")
    o.add_argument("--type", help="venue type (museum, garden, theatre, orchestra, aggregator, …)")
    o.add_argument("--category-hint", help="theatre|concert|exhibition|lecture|gallery|kids|festival|comedy|other")
    o.add_argument("--tags", help="comma list: family,museums,…")
    o.add_argument("--modes", help="fetch modes to try, in order (default http,browser,chrome)")
    o.add_argument("--no-chrome", action="store_true", help="never escalate to real Chrome")
    o.add_argument("--no-llm", action="store_true", help="test extraction without the LLM source")
    o.add_argument("--no-extract", action="store_true", help="decide the config only, no test extraction")
    a = p.parse_args(argv)
    if a.onboard:
        return asyncio.run(_onboard_main(a))
    if not (a.venue or a.all or a.url):
        p.error("give a venue name, --all or --url")
    return asyncio.run(_main(a))


if __name__ == "__main__":
    raise SystemExit(main())
