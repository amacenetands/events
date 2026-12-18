"""src/onboard.py decision logic + scripts/probe_discovery.py onboarding finders (inline fixtures, no network)."""
import importlib.util
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from src import onboard as O
from src.config import from_legacy
from src.models import Event

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("probe_discovery_ob", ROOT / "scripts" / "probe_discovery.py")
P = importlib.util.module_from_spec(_spec)
sys.modules["probe_discovery_ob"] = P
_spec.loader.exec_module(P)

TODAY = date(2026, 12, 18)
BASE = "https://ex.org/whats-on"


def _ev(title, d=TODAY + timedelta(days=5), url="https://ex.org/whats-on/x", time="19:30", **kw):
    return Event(title=title, venue="Ex", date=d, url=url, time=time, source="Ex", **kw)


# ── links ────────────────────────────────────────────────────────────────────

def test_event_hrefs_skip_site_chrome_listing_pager_assets():
    html = """<nav><a href="/visit/plan">Plan</a><a href="/visit/shop">Shop</a></nav>
    <a href="/whats-on/henry-moore">Henry Moore</a><a href="/whats-on/orchids">Orchids</a>
    <a href="/whats-on">All</a><a href="/whats-on?page=2">2</a><a href="/">Home</a>
    <a href="/img/x.jpg">img</a><a href="https://other.org/whats-on/y">ext</a><a href="/about">About</a>
    <a href="mailto:a@b.c">m</a><a href="/search?q=x">s</a>"""
    assert O.event_hrefs(html, BASE) == ["https://ex.org/whats-on/henry-moore", "https://ex.org/whats-on/orchids"]


def test_event_link_pattern():
    own = [f"https://ex.org/visit/ham/events/e{i}" for i in range(3)] + ["https://ex.org/visit/a", "https://ex.org/visit/b"]
    assert O.event_link_pattern(own, listing="https://ex.org/visit/ham/events") == r"/visit/ham/events/[^/?#]+"
    raf = [f"https://ex.org/london/whats-going-on/e{i}/" for i in range(4)]
    assert O.event_link_pattern(raf) == r"/london/whats\-going\-on/[^/?#]+"
    bm = [f"https://ex.org/events/e{i}" for i in range(3)] + [f"https://ex.org/exhibitions/x{i}" for i in range(3)]
    assert O.event_link_pattern(bm) == "/(events|exhibitions)/[^/?#]+"
    assert O.event_link_pattern(["https://ex.org/events/a"]) is None


# ── fetch mode ───────────────────────────────────────────────────────────────

def test_content_ok_rules():
    assert O.content_ok({"blocked": True, "jsonld": 9})[0] is False
    assert O.content_ok({"error": "error: HTTP 404"}) == (False, "error: HTTP 404")
    assert O.content_ok({"platform": "spektrix:x"})[0]
    assert O.content_ok({"jsonld": 2})[0]
    assert O.content_ok({"islands": [{"rows": 3}]})[0]
    assert O.content_ok({"dated_cards": 4, "text_len": 100})[0]
    ok, why = O.content_ok({"text_len": 900, "future_dates": 9, "event_links": 9})
    assert not ok and "thin" in why
    assert O.content_ok({"text_len": 3000, "future_dates": 3, "event_links": 3})[0]
    assert O.content_ok({"text_len": 3000, "event_links": 6})[0]
    one = {"text_len": 3000, "future_dates": 1, "event_links": 0}
    assert not O.content_ok(one)[0] and O.content_ok(one, single=True)[0]


def test_pick_mode_cheapest_with_content():
    thin = {"text_len": 100}
    good = {"text_len": 4000, "dated_cards": 10}
    assert O.pick_mode([("http", thin), ("browser", good), ("chrome", good)])[0] == "browser"
    mode, why = O.pick_mode([("http", {"blocked": True}), ("chrome", {"blocked": True})])
    assert mode is None and "http: bot wall" in why and "chrome: bot wall" in why
    assert O.MODE_LADDER == ("http", "browser", "chrome")       # never browser_stealth automatically


def test_page_signals_blocked_and_empty():
    assert O.page_signals("", BASE, TODAY)["text_len"] == 0
    wall = "<html><title>Just a moment...</title><body>Checking your browser cf-chl</body></html>"
    assert O.page_signals(wall, BASE, TODAY)["blocked"]


# ── adapters from inline data ────────────────────────────────────────────────

def _rows(n=4, start=TODAY):
    return [{"Name": f"Event {i}", "StartDate": (start + timedelta(days=i)).isoformat(),
             "Url": f"/events/e{i}", "Introduction": "x", "ImageUrl": f"/i{i}.jpg"} for i in range(n)]


def test_find_data_islands_js_array():
    import json
    html = f"<html><script>var jsonData = {json.dumps(_rows())};{' ' * 200}</script></html>"
    got = O.find_data_islands(html, TODAY)
    assert got and got[0]["adapter"] == {"kind": "js_array", "var": "jsonData", "title": "Name", "date": "StartDate",
                                         "url": "Url", "desc": "Introduction"}
    assert got[0]["rows"] == 4


def test_find_data_islands_json_script_and_assignment():
    import json
    blob = {"props": {"pageProps": {"events": [{"title": f"T{i}", "startDate": (TODAY + timedelta(days=i)).isoformat(),
                                                "link": f"/e/{i}"} for i in range(5)]}}}
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(blob)}</script>'
    a = O.find_data_islands(html, TODAY)[0]["adapter"]
    assert a == {"kind": "json", "script": "script#__NEXT_DATA__", "path": "props.pageProps.events",
                 "title": "title", "date": "startDate", "url": "link"}
    html2 = f"<script>window.__STATE__ = {json.dumps(blob)};</script>"
    a2 = O.find_data_islands(html2, TODAY)[0]["adapter"]
    assert a2["kind"] == "json" and a2["js_after"] == "window.__STATE__ = " and a2["path"] == "props.pageProps.events"
    # undated lists are not islands
    html3 = '<script id="d" type="application/json">' + json.dumps({"x": [{"title": f"t{i}"} for i in range(5)]}) + "</script>"
    assert O.find_data_islands(html3, TODAY) == []


# ── source plan ──────────────────────────────────────────────────────────────

def test_pick_extract_order():
    isl = [{"adapter": {"kind": "js_array", "var": "v", "title": "t", "date": "d"}, "rows": 8}]
    p = O.pick_extract({"islands": isl, "jsonld": 5}, spektrix={"client": "ex", "domain": None})
    assert p["adapter"] == {"kind": "spektrix", "client": "ex"} and p["extract"] is None
    p = O.pick_extract({"islands": isl, "jsonld": 5})
    assert p["extract"] == ["adapter", "llm"] and p["adapter"]["kind"] == "js_array"
    assert any("url_template" in n for n in p["notes"])                         # no url field
    assert O.pick_extract({"jsonld": 5})["extract"] is None                     # default jsonld-first
    det = {"pattern": "/events/[^/?#]+", "links": 40, "sampled": 3, "hits": 3, "parser": "scheduled_dates"}
    p = O.pick_extract({"event_links": 40, "date_mentions": 5}, detail=det)
    assert p["extract"] == ["follow_links"]
    assert p["follow"] == {"link_pattern": "/events/[^/?#]+/?$", "max": 40, "detail": "scheduled_dates"}
    p = O.pick_extract({"event_links": 1})
    assert p["extract"] is None and any("per-event links" in n for n in p["notes"])
    p = O.pick_extract({"platform": "ticketsolve:abc"})
    assert any("abc.ticketsolve.com/shows.xml" in n for n in p["notes"])


    # the listing carries a date per link (Kew): listing + LLM, not detail pages
    assert O.pick_extract({"event_links": 12, "date_mentions": 14}, detail=det)["extract"] is None


def test_needs_detail():
    assert O.needs_detail({"event_links": 14, "date_mentions": 10})            # British Museum
    assert not O.needs_detail({"event_links": 12, "date_mentions": 14})        # Kew
    assert not O.needs_detail({"event_links": 4, "date_mentions": 0})          # too few links
    assert not O.needs_detail({"event_links": 30, "date_mentions": 0, "dated_cards": 5})


def test_pick_detail_parser_prefers_default_on_tie():
    assert O.pick_detail_parser({None: 2, "text_date": 2, "scheduled_dates": 1}) is None
    assert O.pick_detail_parser({None: 0, "text_date": 1, "scheduled_dates": 3}) == "scheduled_dates"
    # same pages parsed: the multi-session parser (more records) wins
    assert O.pick_detail_parser({None: (0, 0), "delfont": (3, 3), "scheduled_dates": (3, 40)}) == "scheduled_dates"
    assert O.pick_detail_parser({}) is None


def test_spread_sample_covers_groups_not_first_n():
    ex = [f"https://ex.org/exhibitions/x{i}" for i in range(3)]
    ev = [f"https://ex.org/events/e{i}" for i in range(20)]
    s = O.spread_sample(ex + ev, 10)
    assert len(s) == 10 and s == [u for u in ex + ev if u in s]                  # page order
    assert sum("/exhibitions/" in u for u in s) == 3                            # every group sampled
    assert [u.rsplit("/", 1)[1] for u in s[3:]] == ["e1", "e4", "e7", "e10", "e12", "e15", "e18"]  # spread
    assert O.spread_sample(ev[:4], 10) == ev[:4]


def _raw(title, d, end=None, time=None):
    from src.models import RawEvent
    return RawEvent(title=title, date_text=d, end_text=end, time_text=time)


def test_score_detail_parsers_british_museum_shape():
    # first 3 links are exhibitions (every range parser ties); events further down only parse with
    # the multi-session parser -> a spread sample picks scheduled_dates, not the first listed tie
    exh = [{"delfont": [_raw(f"Exh {i}", "18 Dec 2026", "11 Jul 2027")],
            "scheduled_dates": [_raw(f"Exh {i}", "18 Dec 2026", "11 Jul 2027")]} for i in range(3)]
    evs = [{"delfont": [], "scheduled_dates": [_raw(f"Talk {i}", f"{8 + i} Jan 2027", time="17:30"),
                                               _raw(f"Talk {i}", f"{15 + i} Jan 2027", time="17:30")]}
           for i in range(4)]
    sc = O.score_detail_parsers(exh + evs, TODAY)
    assert sc["scheduled_dates"] == {"pages": 7, "records": 11, "timed": 4, "pile": False}
    assert sc["delfont"]["pages"] == 3 and sc["delfont"]["pile"]               # all start on the crawl date
    assert O.pick_detail_parser(sc) == "scheduled_dates"
    assert O.pick_detail_parser(O.score_detail_parsers(exh, TODAY)) == "delfont"  # tie: listed order


def test_score_detail_parsers_sanity():
    pages = [{None: [_raw("Site Name", "20 Dec 2026")], "text_date": [_raw(f"E{i}", "20 Dec 2026")]}
             for i in range(3)]
    pages.append({None: [_raw("Old", "1 Jan 2020")], "text_date": [_raw("Far", "1 Jan 2031")]})
    sc = O.score_detail_parsers(pages, TODAY)
    assert sc[None]["pages"] == 0                       # one title on every page = site chrome; past date
    assert sc["text_date"]["pages"] == 3                # > DATE_HORIZON ahead is not sane
    assert O.pick_detail_parser(sc) == "text_date"


def test_follow_max():
    assert [O.follow_max(n) for n in (0, 24, 40, 55, 500)] == [20, 30, 40, 60, 80]


def test_listing_candidates():
    base = "https://ex.org/tickets/series/children-and-families"
    ev = [f"https://ex.org/tickets/events/2027/show-{i}" for i in range(6)]
    html = """<nav><a href="/tickets">What's on</a><a href="/tickets/list">Everything</a>
      <a href="/visit/daytime/families">Families</a><a href="/about-the-hall/news">News</a>
      <a href="/shop">Shop</a><a href="/exhibitions/past-exhibitions">Past exhibitions</a></nav>
      <a href="?type=family%20workshops">Family workshops</a><a href="/whats-on?page=2">2</a>
      <a href="/account/login">Log in</a><a href="/">Home</a><a href="https://other.org/whats-on">x</a>
      <a href="/tickets/series/proms">Proms</a><a href="/visit/plan">Plan</a>""" + \
        "".join(f'<a href="{u}">Family show {i}</a>' for i, u in enumerate(ev))
    c = O.listing_candidates(html, base, ev)
    urls = [x["url"] for x in c]
    assert urls[0] == base + "?type=family%20workshops" and c[0]["family"]      # family filter first
    assert set(urls) == {base + "?type=family%20workshops", "https://ex.org/visit/daytime/families",
                         "https://ex.org/tickets", "https://ex.org/tickets/list", "https://ex.org/tickets/series/proms"}
    assert len(O.listing_candidates(html, base, ev, limit=2)) == 2


def test_page_event_keys_and_capacity():
    html = """<a href="/whats-on/a">A</a><a href="/whats-on/b">B</a><a href="/visit/x/y">V</a>"""
    assert O.page_event_keys(html, BASE, TODAY, r"/whats-on/[^/?#]+") == {"ex.org/whats-on/a", "ex.org/whats-on/b"}
    assert O.page_event_keys("", BASE, TODAY) == set()
    assert O.dated_capacity({"future_dates": 5, "event_links": 250}) == 10       # calendar grid
    assert O.dated_capacity({"dated_cards": 40, "future_dates": 3}) == 40
    assert O.dated_capacity({"future_dates": 0}, detail_dates=True) is None      # follow_links venue


def test_select_extra_pages():
    base = {f"e{i}" for i in range(20)}
    pages = [{"url": "cal", "family": False, "keys": {f"c{i}" for i in range(120)}, "cap": 10},
             {"url": "all", "family": False, "keys": base | {f"n{i}" for i in range(50)}, "cap": 200},
             {"url": "whats-on", "family": False, "keys": {f"n{i}" for i in range(40)}, "cap": None},
             {"url": "fam", "family": True, "keys": {f"f{i}" for i in range(6)}, "cap": None},
             {"url": "info", "family": True, "keys": {"e1", "x"}, "cap": None}]
    chosen, need = O.select_extra_pages(base, pages)
    assert need == 4                                     # max(MIN_ROWS, 20% of 20)
    assert [(p["url"], p["new"]) for p in chosen] == [("fam", 6), ("all", 50), ("cal", 10)]
    chosen, _ = O.select_extra_pages(base, pages, min_new=15)
    assert [p["url"] for p in chosen] == ["all"]          # whats-on adds nothing after 'all'; cal capped
    assert O.select_extra_pages(base, [], min_new=3) == ([], 3)


def test_pagination_start():
    assert O.pagination_start("https://ex.org/whats-on?page=1", {1, 2, 3}) == 1     # Drupal 'Load More'
    assert O.pagination_start(None, {0, 1, 2}) == 1
    assert O.pagination_start(None, {2, 3}) == 2
    assert O.pagination_start("https://ex.org/events/page/2/", ()) == 2


def test_probe_finders_next_page_and_start():
    html = """<a href="?page=0">1</a><a href="?page=1">2</a>
    <a class="button" href="?page=1" rel="next">Load More</a>"""
    assert P.page_numbers(html, BASE, "page") == {0, 1}
    assert P.find_next_page(html, BASE, "page") == "https://ex.org/whats-on?page=1"
    disc, _ = P.suggest({"pattern": "/x/", "paginate": {"param": "page", "max": 1, "start": 1}})
    assert disc["paginate"]["start"] == 1
    from_legacy({"name": "V", "url": BASE, "discover": disc})


# ── type ─────────────────────────────────────────────────────────────────────

def test_type_hint_and_notes():
    assert "London venues" in O.type_hint("orchestra", "London")
    assert O.type_hint("aggregator") == "Name the actual venue/site of each event."
    assert O.type_hint("museum") is None
    assert any("no --type" in n for n in O.type_notes(None, "other"))
    assert any("no type-derived" in n for n in O.type_notes("spaceship", "other"))
    assert any("default to family" in n for n in O.type_notes("garden", "kids"))
    assert any("automatic" in n for n in O.type_notes("quarter", "other"))


def test_config_multi_venue_type_defaults_must_determine_venue():
    assert from_legacy({"name": "A", "url": "https://a", "type": "aggregator"}).must_determine_venue
    assert from_legacy({"name": "Q", "url": "https://q", "type": "quarter"}).must_determine_venue
    assert not from_legacy({"name": "A", "url": "https://a", "type": "aggregator",
                            "must_determine_venue": False}).must_determine_venue
    assert not from_legacy({"name": "M", "url": "https://m", "type": "museum"}).must_determine_venue


# ── judging a test extraction ────────────────────────────────────────────────

def test_link_stats_and_checks():
    good = [_ev(f"Show {i}", url=f"https://ex.org/whats-on/show-{i}") for i in range(4)]
    assert O.link_stats(good, BASE)["generic_rate"] == 0
    rows = O.checks(good, TODAY, BASE)
    assert O.verdict("http", rows) == "PASS" and O.remedies(rows) == []
    listing = [_ev(f"Show {i}", url=BASE) for i in range(4)]
    st = O.link_stats(listing, BASE)
    assert st["generic"] == 4 and st["generic_rate"] == 1.0
    rows = dict((k, lv) for k, lv, _ in O.checks(listing, TODAY, BASE))
    assert rows["links"] == "FAIL"
    assert any(r.startswith("links:") for r in O.remedies(O.checks(listing, TODAY, BASE)))


def test_checks_crawl_date_mass_and_empty():
    today_pile = [_ev(f"Tour {i}", d=TODAY, url=f"https://ex.org/whats-on/tour-{i}", time=None) for i in range(6)]
    rows = dict((k, lv) for k, lv, _ in O.checks(today_pile, TODAY, BASE))
    assert rows["crawl_date_mass"] == "FAIL" and rows["times"] == "WARN"
    assert O.verdict("http", O.checks([], TODAY, BASE)) == "FAIL"
    assert O.verdict(None, []) == "FAIL"


def test_enrich_proposal():
    untimed = [_ev(f"Talk {i}", url=f"https://ex.org/whats-on/talk-{i}", time=None) for i in range(4)]
    assert O.enrich_proposal(untimed, BASE) == {"fields": ["time"], "max": 20}
    assert O.enrich_proposal([_ev("A", time=None)], BASE) is None
    assert O.enrich_proposal([_ev(f"T{i}", url=BASE, time=None) for i in range(4)], BASE) is None


# ── output ───────────────────────────────────────────────────────────────────

def test_proposal_yaml_is_valid_and_compare():
    plan = {"extract": ["adapter", "llm"], "adapter": {"kind": "js_array", "var": "v", "title": "t", "date": "d"}}
    e = O.proposal("Ex", BASE, vtype="museum", category_hint="exhibition", tags=["family"], mode="chrome", plan=plan,
                   discover={"paginate": {"param": "page", "start": 1, "max_pages": 6}},
                   url_sitemap="https://ex.org/sitemap.xml", hint=None)
    txt = O.proposal_yaml(e)
    d = yaml.safe_load(txt)[0]
    assert d["fetch"] == {"mode": "chrome"} and d["adapter"]["url_sitemap"] == "https://ex.org/sitemap.xml"
    cfg = from_legacy(d)
    assert cfg.discover.paginate.start == 1
    committed = {"fetch": {"mode": "chrome"}, "extract": ["adapter", "llm"], "adapter": {"kind": "js_array"},
                 "discover": {"paginate": {"start": 1}}}
    assert O.compare(e, committed) == []
    diff = O.compare({"name": "Ex"}, committed)
    assert any(x.startswith("fetch.mode") for x in diff) and any(x.startswith("discover.paginate") for x in diff)
    with pytest.raises(ValueError):
        O.proposal_yaml({"name": "Ex", "url": BASE, "fetch": {"mode": "warp"}})
