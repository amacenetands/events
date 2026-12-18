"""Discovery stage (pipeline v4 §2.2): more entry pages for one venue's source.

A venue's optional `discover:` block (config.DiscoverCfg) turns its single listing URL into
a set of pages plus a URL frontier:

    pages      explicit extra entry pages (per-page venue / hint / adapter / extract overrides)
    paginate   ?page=N for N = start.. (stop on an empty, failed or duplicate page)
    next       follow a CSS-selected next link (rel=next) page by page
    load_more  'Load more' button: data-next-page=N + url_template (admin-ajax etc.)
    sitemap    sitemap.xml <loc>s filtered by pattern / lastmod → `use: links` (follow_links
               frontier) or `use: pages` (each detail page through the page sources)

Every page goes through the fetch layer (scrape cache, browser modes, retries, status rows in
`scrapes` keyed by URL) via a `Getter`; --parse-only reads stored pages only. The LLM extraction
cache is keyed by site name + content hash, so each page gets its own name
(`page_name`) and an unchanged page is a cache hit (no LLM call).

Duplicate rule for a discovered listing page: its visible-text hash was seen before, or it adds
no link the earlier pages did not have (an out-of-range ?page=N that serves page 1 again, an
empty 'load more' template). Pure helpers (`with_param`, `page_links`, `parse_sitemap`,
`sitemap_frontier`, `stop_reason`) are unit-tested without network.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as _html
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Awaitable, Callable
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit, urlunsplit

from .fetch.types import FetchResult, FetchStatus, visible_text

__all__ = ["Page", "Discovery", "discover", "discover_all", "with_param", "page_links", "parse_sitemap",
           "sitemap_frontier", "stop_reason", "page_name", "MAX_SITEMAPS"]

MAX_SITEMAPS = 10            # child sitemaps read from one sitemap index
CONCURRENCY = 6              # venues discovered at once (per-host throttle still applies)

# (url, mode) -> FetchResult
Getter = Callable[[str, str], Awaitable[FetchResult]]


@dataclass
class Page:
    """One discovered page of a venue's source."""
    key: str                  # stable per page: "x1" (pages[0]), "p2" (?page=2), "n1", "m2", "s1:<slug>"
    url: str
    fr: FetchResult
    via: str                  # pages | paginate | next | load_more | sitemap
    venue: str | None = None  # events of this page belong to this venue (pages[].venue)
    overrides: dict = field(default_factory=dict)   # VenueConfig updates: hint, adapter, extract, category_hint
    required: bool = False    # explicit page: failing to get it is a venue error (rows merged, not replaced)


@dataclass
class Discovery:
    pages: list[Page] = field(default_factory=list)
    frontier: list[str] = field(default_factory=list)   # detail URLs for follow_links
    stats: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        stops = [k.split(".", 2)[2] for k in self.stats if k.startswith("discover.stop.")]
        return (f"+{len(self.pages)} pages, frontier {len(self.frontier)}"
                + (f", stop: {','.join(stops)}" if stops else ""))


def page_name(venue: str, key: str) -> str:
    """Site name a discovered page is extracted (and LLM-cached) under."""
    return f"{venue} ‹{key}›"


# ── pure helpers ──────────────────────────────────────────────────────────────

def _norm(url: str) -> str:
    return urldefrag(url or "")[0].rstrip("/")


def with_param(url: str, param: str, value: int | str) -> str:
    """`url` with query `param` set to `value` (other parameters kept, in order)."""
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    q.append((param, str(value)))
    return urlunsplit(parts._replace(query=urlencode(q)))


def with_path(url: str, template: str, n: int | str) -> str:
    """Path-style page URL: `template` with {url} = `url` minus query/fragment/trailing slash, {n} = page."""
    parts = urlsplit(url)
    head = urlunsplit(parts._replace(path=parts.path.rstrip("/"), query="", fragment=""))
    return template.replace("{url}", head).replace("{n}", str(n))


def page_canonical(html: str, url: str) -> str:
    """The page's own URL: <link rel=canonical> / og:url (made absolute), else `url`."""
    m = (re.search(r"""<link[^>]+rel=["']canonical["'][^>]*>""", html or "", re.I)
         or re.search(r"""<meta[^>]+property=["']og:url["'][^>]*>""", html or "", re.I))
    h = re.search(r"""(?:href|content)=["']([^"']+)["']""", m.group(0), re.I) if m else None
    return urljoin(url, h.group(1)) if h else url


_HREF = re.compile(r"""href\s*=\s*["']([^"'#][^"']*)["']""", re.I)
_JSON_URL = re.compile(r'"(?:url|link|href|permalink)"\s*:\s*"([^"]+)"', re.I)
_SKIP_HREF = re.compile(r"^(?:mailto:|tel:|javascript:|data:)", re.I)


def page_links(body: str, base: str = "") -> set[str]:
    """Absolute link targets of a page (href attributes + JSON url/link fields)."""
    out = set()
    for raw in _HREF.findall(body or "") + _JSON_URL.findall(body or ""):
        href = _html.unescape(raw.replace("\\/", "/")).strip()
        if href and not _SKIP_HREF.match(href):
            out.add(_norm(urljoin(base, href)))
    return out


def body_sig(body: str) -> str:
    text = visible_text(body) if "<" in (body or "")[:2000] else (body or "")
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def stop_reason(fr: FetchResult, seen_sigs: set[str], seen_links: set[str]) -> str | None:
    """Why a discovered listing page ends the pagination (None: keep it and go on).
    A failed fetch stops even when the cache served an older body for it."""
    if fr.status is FetchStatus.BLOCKED:
        return "blocked"
    if not fr.ok and fr.status is not FetchStatus.EMPTY:
        return "error"
    if not (fr.body or "").strip():
        return "empty"
    if body_sig(fr.body) in seen_sigs:
        return "duplicate"
    if not (page_links(fr.body, fr.url) - seen_links):
        return "no_new_links"
    return None


_URL_BLOCK = re.compile(r"<(url|sitemap)\b[^>]*>(.*?)</\1\s*>", re.I | re.S)
_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)", re.I)
_LASTMOD = re.compile(r"<lastmod>\s*([^<\s]+)", re.I)


def parse_sitemap(xml: str) -> tuple[str, list[tuple[str, str]]]:
    """('urlset' | 'index' | '', [(loc, lastmod or '')]) of a sitemap body; any child order."""
    head = (xml or "")[:3000].lower()
    kind = "index" if "<sitemapindex" in head else "urlset" if "<urlset" in head else ""
    out = []
    for _, block in _URL_BLOCK.findall(xml or ""):
        m = _LOC.search(block)
        if m:
            lm = _LASTMOD.search(block)
            out.append((_html.unescape(m[1]), lm[1] if lm else ""))
    return kind, out


def _lastmod_date(s: str) -> date | None:
    try:
        return datetime.fromisoformat(s.strip().replace("Z", "+00:00")[:25]).date()
    except ValueError:
        try:
            return date.fromisoformat(s.strip()[:10])
        except ValueError:
            return None


def sitemap_frontier(entries: list[tuple[str, str]], pattern: str, *, today: date,
                     since_days: int | None = None, max_urls: int = 100) -> list[str]:
    """Locs matching `pattern` (re.search), lastmod within `since_days` of `today` (no lastmod:
    kept), de-duplicated, newest lastmod first (undated last, sitemap order), at most `max_urls`."""
    rx = re.compile(pattern)
    cut = today - timedelta(days=since_days) if since_days else None
    best: dict[str, str] = {}
    for loc, lm in entries:
        if not rx.search(loc):
            continue
        d = _lastmod_date(lm) if lm else None
        if cut and d and d < cut:
            continue
        key = _norm(loc)
        if key not in best or (lm or "") > best[key][1]:
            best[key] = (loc, lm or "")
    ranked = sorted(best.values(), key=lambda x: x[1], reverse=True)    # stable: sitemap order kept on ties
    return [loc for loc, _ in ranked[:max_urls]]


def next_href(body: str, base: str, selector: str) -> str | None:
    """href of the first element matching the CSS `selector` (absolute), else None."""
    from bs4 import BeautifulSoup
    try:
        el = BeautifulSoup(body or "", "html.parser").select_one(selector)
    except Exception:      # noqa: BLE001 — a bad selector is a config error, reported as a stop
        return None
    href = el.get("href") if el is not None else None
    return urljoin(base, href) if href and not _SKIP_HREF.match(href) else None


def attr_number(body: str, attr: str) -> int | None:
    m = re.search(re.escape(attr) + r"""\s*=\s*["']?(\d+)""", body or "")
    return int(m[1]) if m else None


_OG_TITLE = re.compile(r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)""", re.I)
_TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def page_title(body: str) -> str:
    """og:title, else <title>, minus a ' | Site name' tail."""
    m = _OG_TITLE.search(body or "") or _TITLE_TAG.search(body or "")
    t = _html.unescape(re.sub(r"\s+", " ", m[1])).strip() if m else ""
    return re.split(r"\s+[|–—]\s+", t)[0].strip()


def detail_hint(hint: str | None, body: str) -> str:
    """Hint for one detail page parsed as a page: the reducer drops the page's own heading,
    so name the event (else the model lists the related-event cards instead)."""
    t = page_title(body)
    own = (f"This is the detail page of ONE event titled {t!r}: return only that event (title {t!r}); "
           "the other cards on the page are related events — skip them.") if t else \
          "This is the detail page of ONE event: return only that event; skip related-event cards."
    return f"{hint} {own}" if hint else own


def _slug(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    return (path.rsplit("/", 1)[-1] or urlsplit(url).netloc)[:40]


# ── discovery of one venue ────────────────────────────────────────────────────

def _bump(stats: dict, key: str, n: int = 1) -> None:
    stats[key] = stats.get(key, 0) + n


def _overrides(p) -> dict:
    """VenueConfig updates of a PageCfg: fields set in YAML (an explicit `adapter: null` counts)."""
    return {k: getattr(p, k) for k in ("hint", "category_hint", "adapter", "extract")
            if k in p.model_fields_set and (k == "adapter" or getattr(p, k) is not None)}


async def _walk(get: Getter, mode: str, urls, d: Discovery, sigs: set, links: set, seen: set,
                via: str, prefix: str) -> list[Page]:
    """Fetch listing pages while `urls` (an async-free generator fed the last FetchResult) yields;
    stop on the first empty / failed / duplicate one."""
    out: list[Page] = []
    gen = urls()
    try:
        url, label = next(gen)
        while url:
            if _norm(url) in seen:
                _bump(d.stats, f"discover.stop.{via}.seen")
                break
            seen.add(_norm(url))
            fr = await get(url, mode)
            reason = stop_reason(fr, sigs, links)
            if reason:
                _bump(d.stats, f"discover.stop.{via}.{reason}")
                break
            sigs.add(body_sig(fr.body))
            links |= page_links(fr.body, fr.url or url)
            out.append(Page(f"{prefix}{label}", url, fr, via))
            url, label = gen.send(fr)
    except StopIteration:
        pass
    return out


async def _sitemap_entries(sm, get: Getter, d: Discovery) -> list[tuple[str, str]]:
    fr = await get(sm.url, "http")
    if not fr.body:
        _bump(d.stats, "discover.sitemap.failed")
        d.errors.append(f"sitemap {sm.url} unavailable ({fr.note or fr.status.value})")
        return []
    kind, entries = parse_sitemap(fr.body)
    if kind == "index":
        rx = re.compile(sm.index_pattern) if sm.index_pattern else None
        kids = [loc for loc, _ in entries if rx is None or rx.search(loc)][:MAX_SITEMAPS]
        entries = []
        for k in kids:
            kfr = await get(k, "http")
            if kfr.body:
                entries += parse_sitemap(kfr.body)[1]
            else:
                _bump(d.stats, "discover.sitemap.child_failed")
    elif kind != "urlset":
        _bump(d.stats, "discover.sitemap.not_sitemap")
    _bump(d.stats, "discover.sitemap.locs", len(entries))
    return entries


async def discover(cfg, entry: FetchResult, get: Getter, *, today: date) -> Discovery:
    """Pages + frontier of `cfg.discover` beyond the entry page `entry`. Never raises on a
    page failure (stats / errors instead)."""
    d = Discovery()
    dc = cfg.discover
    if dc is None or not dc.active:
        return d
    mode = dc.mode or (cfg.fetch.mode if cfg.fetch.mode != "api" else "http")
    year = str(today.year)
    base = cfg.url.replace("{YEAR}", year)
    seen = {_norm(base), _norm(entry.url or base)}
    sigs: set[str] = set()
    links: set[str] = set()
    if entry.body:
        sigs.add(body_sig(entry.body))
        links |= page_links(entry.body, entry.url or base)

    for i, p in enumerate(dc.pages, 1):
        url = p.url.replace("{YEAR}", year)
        seen.add(_norm(url))
        fr = await get(url, mode)
        if not fr.body:
            _bump(d.stats, "discover.page_failed")
            d.errors.append(f"page {url} unavailable ({fr.note or fr.status.value})")
        d.pages.append(Page(f"x{i}", url, fr, "pages", p.venue, _overrides(p), required=True))

    if dc.paginate:
        pg = dc.paginate

        def gen():
            for k in range(pg.max_pages):
                n = pg.start + k * pg.step
                yield (with_path(base, pg.template, n) if pg.template else with_param(base, pg.param, n)), str(n)
        d.pages += await _walk(get, mode, gen, d, sigs, links, seen, "paginate", "p")

    if dc.next:
        def gen_next():
            cur = entry
            for k in range(dc.max_pages):
                href = next_href(cur.body, cur.url or base, dc.next)
                if not href:
                    return
                cur = yield href, str(k + 2)
        d.pages += await _walk(get, mode, gen_next, d, sigs, links, seen, "next", "n")

    if dc.load_more:
        lm = dc.load_more

        def gen_more():
            n = attr_number(entry.body, lm.attr)
            for _ in range(lm.max_pages):
                if n is None:
                    return
                fr = yield lm.url_template.replace("{n}", str(n)).replace("{url}", base), str(n)
                nxt = attr_number(fr.body, lm.attr)
                n = nxt if nxt is not None and nxt > n else n + 1
        d.pages += await _walk(get, mode, gen_more, d, sigs, links, seen, "load_more", "m")

    for si, sm in enumerate(dc.sitemap, 1):
        entries = await _sitemap_entries(sm, get, d)
        urls = [u for u in sitemap_frontier(entries, sm.pattern, today=today, since_days=sm.since_days,
                                            max_urls=sm.max) if _norm(u) not in seen]
        _bump(d.stats, f"discover.sitemap{si}.urls", len(urls))
        if sm.use == "links":
            d.frontier += [u for u in urls if u not in d.frontier]
            continue
        frs = await asyncio.gather(*(get(u, mode) for u in urls))
        for u, fr in zip(urls, frs):
            seen.add(_norm(u))
            if not fr.body:
                _bump(d.stats, "discover.sitemap.page_failed")
                continue
            ov = {"extract": sm.extract or (["adapter"] if sm.adapter else ["llm"]),
                  "hint": detail_hint(sm.hint, fr.body)}
            if sm.adapter is not None:
                ov["adapter"] = dict(sm.adapter)
            d.pages.append(Page(f"s{si}:{_slug(u)}", u, fr, "sitemap", sm.venue, ov))
    _bump(d.stats, "discover.pages", len(d.pages))
    if d.frontier:
        _bump(d.stats, "discover.frontier", len(d.frontier))
    return d


async def discover_all(venues: list, entries: dict[str, FetchResult], *, client, force: bool = False,
                       today: date, offline: bool = False, verbose: bool = True) -> dict[str, Discovery]:
    """discover() for every venue with an active `discover:` block: network pages through
    fetch_venue (cache, throttle, browser), or the stored pages only when `offline`."""
    from .fetch import HostThrottle, cached_result, fetch_venue
    th = HostThrottle()
    slot = asyncio.Semaphore(8)
    vsem = asyncio.Semaphore(CONCURRENCY)
    todo = [v for v in venues if v.discover is not None and v.discover.active and v.name in entries]
    out: dict[str, Discovery] = {}
    browser = chrome = False

    async def one(cfg) -> None:
        nonlocal browser, chrome

        async def get(url: str, mode: str) -> FetchResult:
            nonlocal browser, chrome
            if offline:
                return cached_result(cfg, today, url=url)
            browser = browser or mode in ("browser", "browser_stealth")
            chrome = chrome or mode == "chrome"
            try:
                return await fetch_venue(cfg, client=client, force=force, throttle=th, today=today,
                                         _slot=slot, url=url, mode=mode)
            except Exception as e:     # noqa: BLE001 — one page never sinks the venue
                return FetchResult(FetchStatus.ERROR, url=url, note=f"{type(e).__name__}: {e}"[:200])

        async with vsem:
            try:
                d = await discover(cfg, entries[cfg.name], get, today=today)
            except Exception as e:     # noqa: BLE001
                d = Discovery(errors=[f"discover raised {type(e).__name__}: {str(e)[:80]}"],
                              stats={"discover.raised": 1})
        out[cfg.name] = d
        if verbose:
            print(f"  [discover] {cfg.name}: {d.summary()}", flush=True)

    try:
        await asyncio.gather(*(one(v) for v in todo))
    finally:
        if browser:
            from .fetch.browser import close_browser
            await close_browser()
        if chrome:
            from .fetch.chrome import close_chrome
            await close_chrome()
    return out


# ── for consumers that need what the LLM saw (validate.llm_texts grounding) ───

def page_texts(cfg, today: date, discovered: Discovery | None = None) -> list[str]:
    """LLM-seen texts (llm_source.seen_text) of `cfg`'s discovered pages: from `discovered` (a crawl's
    SitesResult.discovered[name]) or, without it, re-discovered from the stored pages only
    (no network). Grounding must use the entry text + these, or rows from page 2+ read as
    ungrounded. [] for a venue without `discover:`."""
    if cfg.discover is None or not cfg.discover.active:
        return []
    from .config import get_city
    from .fetch import cached_result
    from .sources.base import SourceCtx
    from .sources.html_sites import _page_cfg
    from .sources.llm_source import seen_text
    if discovered is None:
        async def get(url: str, mode: str) -> FetchResult:
            return cached_result(cfg, today, url=url)

        def run():
            return asyncio.run(discover(cfg, cached_result(cfg, today), get, today=today))
        try:
            asyncio.get_running_loop()
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(1) as ex:
                discovered = ex.submit(run).result()
        except RuntimeError:
            discovered = run()
    city = get_city(cfg.city) if cfg.city else get_city(None)
    ctx = SourceCtx(http=None, today=today, window_days=90, city=city, offline=True)
    out = []
    for p in discovered.pages:
        if p.fr.body:
            try:      # what the LLM sees: card texts on the per-segment path, else the reduced page
                text = seen_text(_page_cfg(cfg, p), p.fr, ctx)
            except Exception:      # noqa: BLE001
                text = None
            if text:
                out.append(text)
    return out
