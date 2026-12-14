"""Discovery stage (src/discover.py): config, pagination stop rules, sitemap frontier,
multi-page union/dedupe in parse_venue, follow_links frontier. No network, no DB."""
import asyncio
from datetime import date, timedelta

import pytest

from src import discover as D
from src.config import DiscoverCfg, VenueConfig, from_legacy, get_city
from src.fetch.types import FetchResult, FetchStatus
from src.models import RawEvent
from src.sources import base, html_sites
from src.sources.base import SourceCtx
from src.sources.follow_links import event_links

TODAY = date(2026, 12, 12)


def _page(links: list[str], text: str = "") -> str:
    body = "".join(f'<a href="{u}">{u} card</a>' for u in links)
    return f"<html><body><main>{text}{body}</main></body></html>"


def _ok(body: str, url: str = "https://ex.org/whats-on") -> FetchResult:
    return FetchResult(FetchStatus.OK, body=body, url=url)


class FakeGet:
    """(url, mode) -> FetchResult from a dict; unknown URLs are 404 errors."""
    def __init__(self, pages: dict[str, FetchResult]):
        self.pages, self.calls = pages, []

    async def __call__(self, url, mode):
        self.calls.append((url, mode))
        return self.pages.get(url) or FetchResult(FetchStatus.ERROR, url=url, note="HTTP 404", http_code=404)


def _disc(cfg, entry, get):
    return asyncio.run(D.discover(cfg, entry, get, today=TODAY))


# ── config ───────────────────────────────────────────────────────────────────

def test_config_back_compat_no_discover():
    v = from_legacy({"name": "V", "url": "https://ex.org/"})
    assert v.discover is None
    assert "discover" not in v.to_legacy_dict()


def test_config_parses_all_rules():
    v = from_legacy({"name": "V", "url": "https://ex.org/", "discover": {
        "pages": ["https://ex.org/future", {"url": "https://ex.org/b", "venue": "Annex", "adapter": None}],
        "paginate": {"param": "page", "start": 2, "max_pages": 3},
        "next": "a[rel=next]",
        "load_more": {"url_template": "https://ex.org/ajax?page={n}"},
        "sitemap": {"url": "https://ex.org/sitemap.xml", "pattern": "/event/", "since_days": 30},
    }})
    d = v.discover
    assert d.active and [p.url for p in d.pages] == ["https://ex.org/future", "https://ex.org/b"]
    assert d.pages[1].venue == "Annex" and "adapter" in d.pages[1].model_fields_set
    assert d.load_more.attr == "data-next-page" and len(d.sitemap) == 1 and d.sitemap[0].use == "links"


@pytest.mark.parametrize("bad", [
    {"load_more": {"url_template": "https://ex.org/ajax"}},             # no {n}
    {"sitemap": {"url": "https://ex.org/s.xml", "pattern": "("}},        # bad regex
    {"paginate": {"max_pages": 99}},                                     # over the cap
    {"bogus": 1},
])
def test_config_rejects(bad):
    with pytest.raises(ValueError):
        from_legacy({"name": "V", "url": "https://ex.org/", "discover": bad})


def test_empty_discover_is_inactive():
    assert not DiscoverCfg().active


# ── pure helpers ─────────────────────────────────────────────────────────────

def test_with_param_keeps_other_query():
    assert D.with_param("https://ex.org/w?gallery=tb&page=1", "page", 3) == "https://ex.org/w?gallery=tb&page=3"
    assert D.with_param("https://ex.org/w", "p", 2) == "https://ex.org/w?p=2"


def test_stop_reason_rules():
    seen_links = D.page_links(_page(["/e/a", "/e/b"]), "https://ex.org/")
    first = _page(["/e/a", "/e/b"])
    sigs = {D.body_sig(first)}
    assert D.stop_reason(_ok(first), sigs, seen_links) == "duplicate"
    assert D.stop_reason(_ok(_page(["/e/a"], "other text")), sigs, seen_links) == "no_new_links"
    assert D.stop_reason(FetchResult(FetchStatus.ERROR, body="<p>old</p>", note="HTTP 404"), sigs, seen_links) == "error"
    assert D.stop_reason(FetchResult(FetchStatus.BLOCKED), sigs, seen_links) == "blocked"
    assert D.stop_reason(FetchResult(FetchStatus.EMPTY, body=" "), sigs, seen_links) == "empty"
    # EMPTY (little visible text) but new cards: an ajax fragment is a real page
    assert D.stop_reason(FetchResult(FetchStatus.EMPTY, body=_page(["/e/c"]), url="https://ex.org/"),
                         sigs, seen_links) is None


SITEMAP = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://ex.org/whats-on/old</loc><lastmod>2024-01-01</lastmod></url>
<url><loc>https://ex.org/whats-on/new</loc><changefreq>daily</changefreq><lastmod>2026-12-01T10:00Z</lastmod></url>
<url><loc>https://ex.org/whats-on/mid</loc><lastmod>2026-11-01</lastmod></url>
<url><loc>https://ex.org/whats-on/undated</loc></url>
<url><loc>https://ex.org/about</loc><lastmod>2026-12-10</lastmod></url>
<url><loc>https://ex.org/whats-on/new/</loc><lastmod>2026-12-01</lastmod></url>
</urlset>"""


def test_parse_sitemap_any_child_order():
    kind, entries = D.parse_sitemap(SITEMAP)
    assert kind == "urlset" and ("https://ex.org/whats-on/new", "2026-12-01T10:00Z") in entries
    idx = "<sitemapindex><sitemap><loc>https://ex.org/s1.xml</loc></sitemap></sitemapindex>"
    assert D.parse_sitemap(idx) == ("index", [("https://ex.org/s1.xml", "")])
    assert D.parse_sitemap("<html></html>")[0] == ""


def test_sitemap_frontier_filter_order_cap():
    _, entries = D.parse_sitemap(SITEMAP)
    rx = r"/whats-on/[a-z]+/?$"
    assert D.sitemap_frontier(entries, rx, today=TODAY) == [
        "https://ex.org/whats-on/new", "https://ex.org/whats-on/mid",
        "https://ex.org/whats-on/old", "https://ex.org/whats-on/undated"]
    assert D.sitemap_frontier(entries, rx, today=TODAY, since_days=60) == [
        "https://ex.org/whats-on/new", "https://ex.org/whats-on/mid", "https://ex.org/whats-on/undated"]
    assert D.sitemap_frontier(entries, rx, today=TODAY, max_urls=1) == ["https://ex.org/whats-on/new"]


def test_event_links_sitemap_back_compat():
    """Legacy `url: …/sitemap.xml` + follow_links: newest lastmod first, any child order."""
    got = event_links(SITEMAP, "https://ex.org/", r"/whats-on/[a-z]+$")
    assert got[:2] == ["https://ex.org/whats-on/new", "https://ex.org/whats-on/mid"]
    assert "https://ex.org/about" not in got


# ── discover() ───────────────────────────────────────────────────────────────

BASE = "https://ex.org/whats-on"


def _cfg(**disc) -> VenueConfig:
    return from_legacy({"name": "V", "url": BASE, "discover": disc})


def test_paginate_stops_on_duplicate_page():
    p1 = _page(["/e/1", "/e/2"])
    get = FakeGet({f"{BASE}?page=2": _ok(_page(["/e/3"])), f"{BASE}?page=3": _ok(_page(["/e/4"])),
                   f"{BASE}?page=4": _ok(p1)})          # out of range: page 1 again
    d = _disc(_cfg(paginate={"max_pages": 10}), _ok(p1, BASE), get)
    assert [p.key for p in d.pages] == ["p2", "p3"]
    assert d.stats["discover.stop.paginate.duplicate"] == 1 and len(get.calls) == 3


def test_paginate_stops_on_404_and_cap():
    get = FakeGet({f"{BASE}?page=2": _ok(_page(["/e/3"]))})
    d = _disc(_cfg(paginate={}), _ok(_page(["/e/1"]), BASE), get)
    assert [p.key for p in d.pages] == ["p2"] and d.stats["discover.stop.paginate.error"] == 1
    many = FakeGet({f"{BASE}?page={n}": _ok(_page([f"/e/{n}"])) for n in range(2, 30)})
    d = _disc(_cfg(paginate={"max_pages": 3}), _ok(_page(["/e/1"]), BASE), many)
    assert [p.key for p in d.pages] == ["p2", "p3", "p4"] and len(many.calls) == 3


def test_next_link_follows_until_seen():
    p1 = _page(["/e/1"]) + '<a rel="next" href="/whats-on?pg=b">next</a>'
    p2 = _page(["/e/2"]) + '<a rel="next" href="/whats-on?pg=c">next</a>'
    p3 = _page(["/e/3"]) + '<a rel="next" href="/whats-on?pg=b">next</a>'      # loops back
    get = FakeGet({"https://ex.org/whats-on?pg=b": _ok(p2, "https://ex.org/whats-on?pg=b"),
                   "https://ex.org/whats-on?pg=c": _ok(p3, "https://ex.org/whats-on?pg=c")})
    d = _disc(_cfg(next="a[rel=next]"), _ok(p1, BASE), get)
    assert [p.url for p in d.pages] == ["https://ex.org/whats-on?pg=b", "https://ex.org/whats-on?pg=c"]
    assert d.stats["discover.stop.next.seen"] == 1


def test_load_more_attr_then_increment_then_empty():
    p1 = _page(["/e/1"]) + '<a class="btn-load" data-next-page="2">Load more</a>'
    tpl = "https://ex.org/ajax?action=getEvents&page={n}"
    get = FakeGet({"https://ex.org/ajax?action=getEvents&page=2": _ok(_page(["/e/2"])),     # no attr: n+1
                   "https://ex.org/ajax?action=getEvents&page=3": _ok(_page([]))})          # template, no cards
    d = _disc(_cfg(load_more={"url_template": tpl, "max_pages": 5}), _ok(p1, BASE), get)
    assert [p.key for p in d.pages] == ["m2"]
    assert d.stats["discover.stop.load_more.no_new_links"] == 1


def test_load_more_absent_attr_fetches_nothing():
    get = FakeGet({})
    d = _disc(_cfg(load_more={"url_template": "https://ex.org/a?p={n}"}), _ok(_page(["/e/1"]), BASE), get)
    assert d.pages == [] and get.calls == []


def test_explicit_pages_and_overrides_and_failure():
    get = FakeGet({"https://ex.org/future": _ok(_page(["/e/9"]))})
    d = _disc(_cfg(pages=[{"url": "https://ex.org/future", "hint": "H", "adapter": None},
                          {"url": "https://ex.org/gone", "venue": "Annex"}]), _ok(_page([]), BASE), get)
    assert [(p.key, p.required) for p in d.pages] == [("x1", True), ("x2", True)]
    assert d.pages[0].overrides == {"hint": "H", "adapter": None}
    assert d.pages[1].venue == "Annex" and d.stats["discover.page_failed"] == 1 and d.errors


def test_sitemap_links_frontier_and_pages():
    get = FakeGet({"https://ex.org/sitemap.xml": _ok(SITEMAP, "https://ex.org/sitemap.xml"),
                   "https://ex.org/whats-on/new": _ok("<h1>New</h1>", "https://ex.org/whats-on/new")})
    d = _disc(_cfg(sitemap={"url": "https://ex.org/sitemap.xml", "pattern": r"/whats-on/[a-z]+$",
                            "since_days": 60}), _ok("", BASE), get)
    assert d.frontier == ["https://ex.org/whats-on/new", "https://ex.org/whats-on/mid",
                          "https://ex.org/whats-on/undated"] and d.pages == []
    d = _disc(_cfg(sitemap={"url": "https://ex.org/sitemap.xml", "pattern": r"/whats-on/new$",
                            "use": "pages", "hint": "one event"}), _ok("", BASE), get)
    assert [(p.key, p.overrides["extract"]) for p in d.pages] == [("s1:new", ["llm"])]
    assert d.pages[0].overrides["hint"].startswith("one event This is the detail page of ONE event")
    assert get.calls[0] == ("https://ex.org/sitemap.xml", "http")


def test_detail_hint_names_the_page_event():
    body = "<head><meta property='og:title' content='Play Tuesdays | Royal Museums Greenwich'></head>"
    assert D.page_title(body) == "Play Tuesdays"
    assert "titled 'Play Tuesdays'" in D.detail_hint(None, body)
    assert D.page_title("<title>Ship Mates – RMG</title>") == "Ship Mates"


def test_sitemap_pages_with_adapter_and_venue():
    get = FakeGet({"https://ex.org/sitemap.xml": _ok(SITEMAP, "https://ex.org/sitemap.xml"),
                   "https://ex.org/whats-on/new": _ok("<h1>New</h1>", "https://ex.org/whats-on/new")})
    d = _disc(_cfg(sitemap={"url": "https://ex.org/sitemap.xml", "pattern": r"/whats-on/new$", "use": "pages",
                            "adapter": {"kind": "cards", "card": "body", "title": "h1"}, "venue": "Annex"}),
              _ok("", BASE), get)
    p = d.pages[0]
    assert p.venue == "Annex" and p.overrides["extract"] == ["adapter"] and p.overrides["adapter"]["kind"] == "cards"


def test_sitemap_index_children():
    idx = ("<sitemapindex><sitemap><loc>https://ex.org/events.xml</loc></sitemap>"
           "<sitemap><loc>https://ex.org/posts.xml</loc></sitemap></sitemapindex>")
    get = FakeGet({"https://ex.org/sitemap.xml": _ok(idx), "https://ex.org/events.xml": _ok(SITEMAP)})
    d = _disc(_cfg(sitemap={"url": "https://ex.org/sitemap.xml", "pattern": "/whats-on/mid",
                            "index_pattern": "events"}), _ok("", BASE), get)
    assert d.frontier == ["https://ex.org/whats-on/mid"]
    assert ("https://ex.org/posts.xml", "http") not in get.calls


def test_discover_mode_defaults():
    get = FakeGet({})
    cfg = from_legacy({"name": "V", "url": BASE, "js_required": True, "discover": {"paginate": {}}})
    _disc(cfg, _ok(_page([]), BASE), get)
    assert get.calls[0][1] == "browser"
    cfg = from_legacy({"name": "V", "url": BASE, "js_required": True, "discover": {"paginate": {}, "mode": "http"}})
    get = FakeGet({})
    _disc(cfg, _ok(_page([]), BASE), get)
    assert get.calls[0][1] == "http"


# ── parse_venue over pages ───────────────────────────────────────────────────

class PageFake:
    """Fake source returning per-page records keyed by the page URL (cfg.url)."""
    def __init__(self, kind, by_url):
        self.kind, self.by_url, self.cfgs = kind, by_url, []

    async def records(self, cfg, fr, ctx):
        self.cfgs.append(cfg)
        day = (ctx.today + timedelta(days=7)).isoformat()
        return [RawEvent(title=t, date_text=day, url=u, source_kind=self.kind)
                for t, u in self.by_url.get(cfg.url, [])]


@pytest.fixture
def install(monkeypatch):
    base.load_builtin_sources()

    def put(kind, by_url):
        f = PageFake(kind, by_url)
        monkeypatch.setitem(base.SOURCES, kind, f)
        return f
    return put


def _ctx():
    return SourceCtx(http=None, today=TODAY, window_days=90, city=get_city("london"))


def test_parse_venue_unions_pages_dedupes_and_names(install):
    llm = install("llm", {BASE: [("Show A", None), ("Featured", None)],
                          "https://ex.org/p2": [("Featured", None), ("Show B", None)],
                          "https://ex.org/annex": [("Show C", None)]})
    install("jsonld", {})
    cfg = VenueConfig(name="V", url=BASE, hint="main hint")
    pages = [D.Page("p2", "https://ex.org/p2", _ok("<p>x</p>", "https://ex.org/p2"), "paginate"),
             D.Page("x1", "https://ex.org/annex", _ok("<p>y</p>", "https://ex.org/annex"), "pages",
                    venue="Annex", overrides={"hint": "annex hint"})]
    ctx = _ctx()
    evs, st = asyncio.run(html_sites.parse_venue(cfg, _ok("<p>z</p>", BASE), ctx, pages))
    assert sorted(e.title for e in evs) == ["Featured", "Show A", "Show B", "Show C"]
    assert {e.title: e.venue for e in evs}["Show C"] == "Annex" and all(e.source == "V" for e in evs)
    assert ctx.stats["discover.dup_raws"] == 1
    assert [c.name for c in llm.cfgs] == ["V", "V ‹p2›", "V ‹x1›"]       # per-page LLM cache keys
    assert [c.hint for c in llm.cfgs] == ["main hint", "main hint", "annex hint"]
    assert [(r["key"], r["raws"]) for r in st["pages"]] == [("p2", 1), ("x1", 1)]
    assert not ctx.errors


def test_parse_venue_page_failure_is_error_and_sitemap_covered(install):
    install("adapter", {BASE: [("Play", "https://ex.org/whats-on/play")]})
    install("llm", {"https://ex.org/whats-on/ship": [("Ship Mates", None)],
                    "https://ex.org/whats-on/play": [("Play dup", None)]})
    cfg = VenueConfig(name="V", url=BASE, adapter={"kind": "rmg"}, extract=["adapter"])
    ov = {"extract": ["llm"]}
    pages = [D.Page("x1", "https://ex.org/gone", FetchResult(FetchStatus.ERROR, note="HTTP 500"), "pages", required=True),
             D.Page("s1:play", "https://ex.org/whats-on/play", _ok("<p>p</p>"), "sitemap", overrides=ov),
             D.Page("s1:ship", "https://ex.org/whats-on/ship", _ok("<p>s</p>"), "sitemap", overrides=ov)]
    ctx = _ctx()
    evs, st = asyncio.run(html_sites.parse_venue(cfg, _ok("[]", BASE), ctx, pages))
    assert sorted(e.title for e in evs) == ["Play", "Ship Mates"]
    assert ctx.stats["discover.covered"] == 1
    assert any("page https://ex.org/gone unavailable" in e for e in ctx.errors)


def test_parse_venue_without_pages_unchanged(install):
    install("llm", {BASE: [("Only", None)]})
    evs, st = asyncio.run(html_sites.parse_venue(VenueConfig(name="V", url=BASE), _ok("<p>z</p>", BASE), _ctx()))
    assert [e.title for e in evs] == ["Only"] and "pages" not in st


def test_follow_links_uses_frontier_without_listing_body(monkeypatch):
    from src.sources import follow_links as F
    seen = []

    async def fake_detail(url, cfg, ctx, sem):
        seen.append(url)
        return f"<html><head><meta property='og:title' content='T {url[-1]}'></head><body>" \
               f"<time datetime='2026-12-20T19:00'>x</time></body></html>", url
    monkeypatch.setattr(F, "_detail_html", fake_detail)
    ctx = _ctx()
    ctx.frontier = ["https://ex.org/whats-on/a", "https://ex.org/whats-on/b"]
    cfg = VenueConfig(name="V", url=BASE, extract=["follow_links"], follow={"link_pattern": "/whats-on/"})
    assert "follow_links" in html_sites.source_plan(cfg, FetchResult(FetchStatus.ERROR), ctx)
    raws = asyncio.run(F.FollowLinksSource().records(cfg, FetchResult(FetchStatus.ERROR), ctx))
    assert [r.title for r in raws] == ["T a", "T b"] and seen == ctx.frontier


def test_page_texts_from_discovery_for_grounding():
    cfg = _cfg(paginate={})
    body = "<html><body><main>" + "".join(
        f"<article><h3>Second page show {i}</h3><p>Sat 19 Dec 2026, 7pm</p><a href='/e/{i}'>Book</a></article>"
        for i in range(8)) + "</main></body></html>"
    d = D.Discovery(pages=[D.Page("p2", f"{BASE}?page=2", _ok(body, f"{BASE}?page=2"), "paginate")])
    texts = D.page_texts(cfg, TODAY, d)
    assert len(texts) == 1 and "Second page show 3" in texts[0]
    assert D.page_texts(VenueConfig(name="V", url=BASE), TODAY) == []


def test_paginate_path_style_templates():
    get = FakeGet({f"{BASE}/page:2": _ok(_page(["/e/3"])), f"{BASE}/page:3": _ok(_page(["/e/4"]))})
    d = _disc(_cfg(paginate={"template": "{url}/page:{n}", "max_pages": 2}), _ok(_page(["/e/1"]), BASE + "/"), get)
    assert [p.url for p in d.pages] == [f"{BASE}/page:2", f"{BASE}/page:3"]
    assert D.with_path("https://ex.org/a/?x=1", "{url}/page/{n}/", 4) == "https://ex.org/a/page/4/"
    with pytest.raises(Exception):
        _cfg(paginate={"template": "{url}/page"})


def test_page_canonical():
    h = '<head><link rel="canonical" href="/show/x/"></head>'
    assert D.page_canonical(h, "https://ex.org/show/x?utm=1") == "https://ex.org/show/x/"
    assert D.page_canonical('<meta property="og:url" content="https://a.b/c">', "https://ex.org/") == "https://a.b/c"
    assert D.page_canonical("<p>", "https://ex.org/y") == "https://ex.org/y"
