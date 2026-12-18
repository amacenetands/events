"""Per-event links for raws that came out without one (or with the listing / home page).

Run by html_sites.parse_venue before build_events, over every source's raws:
  1. page links  the fetched pages' anchors ('<text> -> <href>') plus title/link pairs from JSON
                 embedded in the page (`<script type=application/json>` card data, Next/React state:
                 '"title": "X", ... "link": "https://…/x/"'), matched by `match_title_url` (a label
                 equal to the title, else starting with it, else containing it — one distinct URL),
                 else the one same-site link whose last segment is the title's slug ('Find out more'
                 cards); per title variant, the full title first. Never a pagination (/page/N) URL.
  2. sitemap     `adapter.url_sitemap` (a sitemap / sitemap-index URL, or a list) — and, for Spektrix
                 venues, the site's standard sitemaps (robots.txt `Sitemap:`, /sitemap_index.xml,
                 /sitemap.xml, /wp-sitemap.xml) unless `url_sitemap: false`: the same-site <loc> whose
                 last path segment is the title's slug, else the unique best token match
Sitemap bodies go through the scrapes cache (7-day TTL), fetched with honest probe headers.
Stats: links.page, links.sitemap, links.sitemap_fetch_failed.
"""
from __future__ import annotations

import html as _html
import json
import re
from urllib.parse import urljoin, urlsplit

from ..normalize.event_url import canon, is_listing_path, is_root
from ..normalize.urls import _absolute, anchor_lines, match_title_url
from ..models import RawEvent

__all__ = ["json_link_lines", "page_link_lines", "needs_link", "recover_from_pages", "sitemap_match",
           "recover_from_sitemaps"]

_TITLE_KEY = re.compile(r'"(?:title|name|eventName|event_name|heading|productionTitle)"\s*:\s*"((?:[^"\\]|\\.){3,300})"')
_LINK_KEY = re.compile(r'"(?:link|url|permalink|href|eventUrl|event_url|pageUrl|productionPageUrl|detailUrl|'
                       r'webUrl|canonicalUrl|slugUrl)"\s*:\s*"((?:https?:)?(?:\\?/)(?:[^"\\]|\\.){1,400})"')
_ASSET = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|avif|css|js|pdf|mp4)(?:$|\?)", re.I)
_SMALL = frozenset("the a an and of for in on at to with by".split())
SITEMAP_INDEX_RX = re.compile(r"event|show|production|perform|whats|what-s|class|course|programme|film|concert|"
                              r"listing|project|festival|workshop|exhibition", re.I)
SITEMAP_SKIP_RX = re.compile(r"past|archive|post-sitemap|page-sitemap|news|blog|job|person|people|artist|category|tag", re.I)
MAX_CHILD_SITEMAPS = 10
_PAGINATION = re.compile(r"/page/\d+(?:/|$)", re.I)


def _unjson(s: str) -> str:
    try:
        return json.loads(f'"{s}"')
    except ValueError:
        return s.replace("\\/", "/")


def json_link_lines(html: str) -> list[str]:
    """'<title> -> <link>' for each title key in embedded JSON paired with the nearest link key of the
    same record (no other title key in between; the following one preferred)."""
    if not html or '"' not in html:
        return []
    text = html if '"title"' in html or '"name"' in html else _html.unescape(html)
    titles = [(m.start(), _unjson(m.group(1))) for m in _TITLE_KEY.finditer(text)]
    if not titles:
        return []
    links = [(m.start(), _unjson(m.group(1))) for m in _LINK_KEY.finditer(text)]
    links = [(p, u) for p, u in links if not _ASSET.search(u)]
    out = []
    tpos = [p for p, _ in titles]
    for i, (p, t) in enumerate(titles):
        nxt = tpos[i + 1] if i + 1 < len(tpos) else len(text)
        prv = tpos[i - 1] if i else -1
        after = [u for q, u in links if p < q < nxt and q - p < 4000]
        before = [u for q, u in links if prv < q < p and p - q < 4000]
        u = after[0] if after else (before[-1] if before else None)
        t = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", t))).strip()
        if u and t:
            out.append(f"{_bar(t)} -> {u}")
    return out


def _bar(t: str) -> str:
    """' | ' separates fields in a reduced line; inside a title it becomes ' - '."""
    return t.replace(" | ", " - ")


def page_link_lines(html: str) -> list[str]:
    return anchor_lines(html) + json_link_lines(html)


def needs_link(raw: RawEvent, base: str, listing: str) -> bool:
    """No link, or one that is the listing / entry page, a site root or a bare listing path."""
    u = (raw.url or "").strip()
    if not u or u == "null":
        return True
    a = _absolute(u, base or listing)
    if a is None:                       # an image / asset / mailto: no event page
        return True
    return canon(a) in {canon(listing), canon(base)} or is_root(a) or is_listing_path(a)


def recover_from_pages(raws: list[RawEvent], bodies: list[tuple[str, str]], listing: str,
                       stats: dict | None = None) -> list[RawEvent]:
    """Fill missing/listing links from the pages' anchors and embedded JSON (module doc, step 1)."""
    todo = {id(r) for r in raws if needs_link(r, bodies[0][1] if bodies else listing, listing)}
    if not todo or not bodies:
        return raws
    from .spektrix import _slug_index, slugify
    pages = []
    for h, b in bodies:
        if h:
            lines = page_link_lines(h)
            pages.append((lines, b, _slug_index(lines, b)))
    own = {canon(listing)} | {canon(b) for _, b in bodies}

    def usable(u: str | None) -> bool:
        return bool(u) and canon(u) not in own and not is_root(u) and not is_listing_path(u) \
            and not _PAGINATION.search(urlsplit(u).path)

    memo: dict[str, str | None] = {}
    out = []
    for r in raws:
        if id(r) in todo:
            if r.title not in memo:
                memo[r.title] = None
                for v in _variants(r.title):         # the title first, then 'A: B' sides / no '(…)'
                    for lines, base, slugs in pages:
                        u = match_title_url(_bar(v), lines, base)
                        u = u if usable(u) else slugs.get(slugify(v)) if len(slugify(v)) >= 4 else None
                        if usable(u):
                            memo[r.title] = u
                            break
                    if memo[r.title]:
                        break
            if memo[r.title]:
                r = r.model_copy(update={"url": memo[r.title]})
                if stats is not None:
                    stats["links.page"] = stats.get("links.page", 0) + 1
        out.append(r)
    return out


# ── sitemaps ────────────────────────────────────────────────────────────────

def _slug(text: str) -> str:
    from .spektrix import slugify
    return slugify(text)


def _toks(s: str) -> set[str]:
    from ..normalize.event_url import _ascii
    s = re.sub(r"['’`]", "", _ascii(s))
    return {t for t in re.findall(r"[a-z0-9]+", s) if t not in _SMALL and not t.isdigit()}


def _variants(title: str) -> list[str]:
    from .spektrix import _title_variants
    return _title_variants(title)


def _seg(u: str) -> str:
    seg = urlsplit(u).path.rstrip("/").rsplit("/", 1)[-1].lower()
    seg = re.sub(r"\.(?:html?|php|aspx)$", "", seg)
    return re.sub(r"-\d{1,3}$", "", seg)


def sitemap_match(title: str, locs: list[tuple[str, str]]) -> str | None:
    """Same-site <loc> for `title`: last segment == slug of the title (or a variant: no '(…)' tags,
    each side of 'A: B'), newest lastmod first; else the unique best token match (Jaccard ≥ 0.6, or
    every title word plus at most as many extra words; ≥ 2 shared words — a one-word title must equal
    the slug). Equal fits of different pages: None, unless each contains the whole title (editions of
    one series: newest lastmod)."""
    by_seg: dict[str, list[tuple[str, str]]] = {}
    for u, lm in locs:
        by_seg.setdefault(_seg(u), []).append((u, lm))
    for v in _variants(title):
        s = _slug(v)
        if len(s) >= 4 and s in by_seg:
            return sorted(by_seg[s], key=lambda x: x[1], reverse=True)[0][0]
    tt = _toks(re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", title))
    if len(tt) < 2:
        return None
    best: list[tuple[float, bool, str, str]] = []
    for seg, items in by_seg.items():
        st = _toks(seg.replace("-", " "))
        st = {t for t in st if not re.search(r"\d", t) or t in tt}
        inter = tt & st
        if len(inter) < 2:
            continue
        j = len(inter) / len(tt | st)
        within = tt <= st and len(st - tt) <= len(tt)   # every title word, a few extra (date/edition) words
        if j >= 0.6 or within:
            u, lm = sorted(items, key=lambda x: x[1], reverse=True)[0]
            best.append((j, within, lm, u))
    if not best:
        return None
    best.sort(key=lambda x: (x[0], x[2]), reverse=True)
    top = [b for b in best if b[0] == best[0][0]]
    if len(top) > 1 and not all(b[1] for b in top):
        return None                                     # two different pages fit equally well
    return top[0][3]                                    # (editions of one series: the newest)


async def _get_text(ctx, url: str, site: str) -> str:
    from ..dedup import get_cached_html, save_html_cache
    from ..fetch.headers import PROBE_HEADERS
    hit = get_cached_html(url, force=getattr(ctx, "force", False))
    if hit is not None:
        return hit
    if getattr(ctx, "offline", False):
        return ""
    try:
        r = await ctx.http.get(url, headers=PROBE_HEADERS, timeout=20, follow_redirects=True)
        body = r.text if r.status_code == 200 else ""
    except Exception:
        body = ""
    if body and "<loc" not in body[:20000].lower() and "sitemap:" not in body.lower():
        body = ""                                        # a challenge / HTML page, not a sitemap
    save_html_cache(url, body, f"{site}#sitemap")        # '' cached too: no refetch for a week
    return body


async def _sitemap_locs(ctx, roots: list[str], host: str, site: str, stats: dict) -> list[tuple[str, str]]:
    from ..discover import parse_sitemap
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    queue = list(roots)
    n_children = 0
    while queue:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        body = await _get_text(ctx, sm, site)
        if not body:
            continue
        if sm.endswith("/robots.txt"):
            queue += [m.strip() for m in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", body)]
            continue
        kind, entries = parse_sitemap(body)
        if kind == "index":
            kids = [loc for loc, _ in entries if SITEMAP_INDEX_RX.search(loc.rsplit("/", 1)[-1])
                    and not SITEMAP_SKIP_RX.search(loc.rsplit("/", 1)[-1])]
            for k in kids[:max(0, MAX_CHILD_SITEMAPS - n_children)]:
                n_children += 1
                queue.append(k)
        else:
            out += [(u, lm) for u, lm in entries
                    if urlsplit(u).netloc.lower().removeprefix("www.") == host and urlsplit(u).path.strip("/")]
        if out and not queue:
            break
    if not out:
        stats["links.sitemap_fetch_failed"] = stats.get("links.sitemap_fetch_failed", 0) + 1
    return out


def sitemap_roots(cfg, listing: str) -> list[str]:
    """Configured `adapter.url_sitemap` (str | list), else for Spektrix venues the standard sitemap
    locations of the listing's site; [] when disabled (`url_sitemap: false`)."""
    a = cfg.adapter or {}
    v = a.get("url_sitemap")
    if v is False:
        return []
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [x for x in v if isinstance(x, str)]
    if a.get("kind") != "spektrix":
        return []
    p = urlsplit(listing)
    origin = f"{p.scheme}://{p.netloc}"
    return [f"{origin}/robots.txt", f"{origin}/sitemap_index.xml", f"{origin}/sitemap.xml", f"{origin}/wp-sitemap.xml"]


async def recover_from_sitemaps(raws: list[RawEvent], cfg, ctx, listing: str, base: str) -> list[RawEvent]:
    """Fill links still missing from the venue's sitemaps (module doc, step 2)."""
    todo = {id(r) for r in raws if needs_link(r, base, listing)}
    roots = sitemap_roots(cfg, listing) if todo else []
    if not roots:
        return raws
    host = urlsplit(listing).netloc.lower().removeprefix("www.")
    locs = await _sitemap_locs(ctx, roots, host, cfg.name, ctx.stats)
    own = {canon(listing), canon(base)}
    locs = [(u, lm) for u, lm in locs if canon(u) not in own and not is_listing_path(u)]
    if not locs:
        return raws
    memo: dict[str, str | None] = {}
    out = []
    for r in raws:
        if id(r) in todo:
            if r.title not in memo:
                memo[r.title] = sitemap_match(r.title, locs)
            if memo[r.title]:
                r = r.model_copy(update={"url": memo[r.title]})
                ctx.stats["links.sitemap"] = ctx.stats.get("links.sitemap", 0) + 1
        out.append(r)
    return out
