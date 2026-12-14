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
        disc["paginate"] = {"param": pg["param"], "start": 2, "max_pages": min(10, max(5, pg["max"] - 1))}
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


async def probe(url: str, client: httpx.AsyncClient, today: date | None = None) -> dict:
    today = today or date.today()
    f: dict = {"url": url}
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
    f["load_more"], f["xhr"] = find_load_more(html), find_xhr(html, base)
    f["sitemaps"] = await _sitemaps(client, root, f["pattern"], today)
    f["tribe"], f["wp_types"] = await _wp(client, root)
    return f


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
    a = p.parse_args(argv)
    if not (a.venue or a.all or a.url):
        p.error("give a venue name, --all or --url")
    return asyncio.run(_main(a))


if __name__ == "__main__":
    raise SystemExit(main())
