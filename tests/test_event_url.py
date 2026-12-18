"""Event links: specificity levels, merge preference, link recovery (src/normalize/event_url.py,
src/sources/link_recover.py, merges in cluster / tidy / events_db / main, reducer + adapters)."""
import asyncio
import importlib.util
from datetime import date
from pathlib import Path

import pytest

from src import cluster as C
from src import tidy as T
from src.models import Event, RawEvent
from src.normalize import event_url as U
from src.sources import link_recover as L

D = date(2026, 12, 20)


def ev(title, source, url, venue=None, **kw):
    return Event(title=title, venue=venue or source, date=D, source=source, url=url, **kw)


# ── levels ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url,title,venue,level", [
    ("https://www.southbankcentre.co.uk", "Yoto Daily Live", "Southbank Centre", U.GENERIC),
    ("https://www.artsdepot.co.uk/whats-on/", "Bach to Baby", "Arts Depot", U.GENERIC),
    ("https://www.rbo.org.uk/tickets-and-events", "Tea Dance", "RBO", U.GENERIC),
    ("https://www.citykidsmagazine.co.uk/events/six-outdoor-westonbirt-2027/",
     "Dick Whittington Gets Into a Pickle", "Southbank Centre", U.CONFLICT),
    ("https://www.citykidsmagazine.co.uk/events/cirque-alice-southbank-centre/",
     "There's a Bear on My Chair", "Southbank Centre", U.CONFLICT),
    ("https://www.citykidsmagazine.co.uk/events/cirque-alice-southbank-centre/", "Cirque Alice",
     "Southbank Centre", U.SPECIFIC),
    ("https://www.barbican.org.uk/search?search=FFC%3A+Ponyo", "FFC: Ponyo (U)", "Barbican", U.SEARCH),
    ("https://www.rcm.ac.uk/events/details/?id=3915616", "Family Concert", "RCM", U.SPECIFIC),
    ("https://www.atgtickets.com/shows/the-lion-king/lyceum-theatre/", "Disney's The Lion King", "Lyceum", U.SPECIFIC),
    ("https://www.rosetheatre.org/whats-on/zog-and-the-flying-doctors-x4f6", "Zog and the Flying Doctors", "Rose",
     U.SPECIFIC),
    ("https://www.kingsplace.co.uk/whats-on/folk/ranagri/", "Ranagri", "Kings Place", U.SPECIFIC),
    ("https://www.questors.org.uk/event.aspx?id=1655", "Dick Whittington", "Questors", U.SPECIFIC),
    ("", "X", "", U.NONE),
])
def test_url_level(url, title, venue, level):
    assert U.url_level(url, title, venue, set(), use_config=False) == level


def test_round_up_article_is_no_conflict_but_shared_is_generic():
    u = "https://silverspoonlondon.co.uk/2026/11/things-to-do-in-london-with-kids-january-february.html"
    assert not U.slug_conflict(u, "Pokémon Space Trail")          # month words are no event name
    rows = [ev("Pokémon Space Trail", "silverspoon (media)", u), ev("Family Sundays", "silverspoon (media)", u)]
    gen = U.generic_keys(rows)
    assert U.url_level(u, "Pokémon Space Trail", "", gen, use_config=False) == U.GENERIC


def test_generic_keys_shared_by_titles_of_one_source():
    lst = "https://v.test/whats-on/"
    show = "https://v.test/shows/cinderella/"
    rows = [ev("Bach to Baby", "V", lst), ev("Owl Babies", "V", lst),
            ev("Cinderella", "V", show), ev("Cinderella – Relaxed", "V", show),       # one show page
            ev("Solo", "W", "https://w.test/e/1"), ev("Other", "Z", "https://w.test/e/1")]  # two sources
    gen = U.generic_keys(rows)
    assert U.canon(lst) in gen
    assert U.canon(show) not in gen
    assert U.canon("https://w.test/e/1") not in gen


def test_pick_url_prefers_specific_then_rank():
    lst, own, agg = "https://v.test/whats-on/", "https://v.test/event/zog/", "https://agg.test/zog-at-v"
    assert U.pick_url([(lst, 0), (agg, 1)], "Zog", "V", set(), use_config=False) == agg
    assert U.pick_url([(own, 0), (agg, 1)], "Zog", "V", set(), use_config=False) == own
    assert U.pick_url([(agg, 1), (own, 0)], "Zog", "V", set(), use_config=False) == own
    wrong = "https://agg.test/events/six-outdoor-westonbirt-2027/"
    assert U.pick_url([(wrong, 0), (lst, 1)], "Zog", "V", set(), use_config=False) == lst   # listing > wrong event
    assert U.pick_url([(wrong, 0)], "Zog", "V", set(), use_config=False) == wrong           # nothing better


# ── merges ───────────────────────────────────────────────────────────────────

def test_event_key_collision_takes_losers_event_page():
    from src.events_db import merged_key_url
    own = ev("Tea Dance", "Royal Ballet and Opera", "https://www.rbo.org.uk/tickets-and-events")
    agg = ev("Tea Dance", "Primary Times London", "https://primarytimes.test/tea-dance-roh",
             venue="Royal Ballet and Opera")
    assert merged_key_url(own, agg, set()) == agg.url
    good = own.model_copy(update={"url": "https://www.rbo.org.uk/tickets-and-events/tea-dance-details"})
    assert merged_key_url(good, agg, set()) == good.url


def test_main_dedup_by_fingerprint_keeps_specific_url():
    import main as M
    own = ev("Tea Dance", "Royal Ballet and Opera", "https://www.rbo.org.uk/tickets-and-events")
    agg = ev("Tea Dance", "Primary Times London", "https://primarytimes.test/tea-dance-roh",
             venue="Royal Ballet and Opera")
    out = M._dedup_by_fingerprint([own, agg])
    assert len(out) == 1 and out[0].source == "Royal Ballet and Opera" and out[0].url == agg.url


def test_cluster_representative_takes_most_specific_member_url():
    own = ev("Yoto Daily Live", "Southbank Centre", "https://www.southbankcentre.co.uk/whats-on/", time="15:00")
    media = ev("Yoto Daily Live", "silverspoon (media)", "https://www.southbankcentre.co.uk/whats-on/yoto-daily-live/",
               venue="Southbank Centre", time="15:00", unconfirmed=True)
    out = C.resolve_events([media, own])[0]
    assert len(out) == 1 and out[0].source == "Southbank Centre"
    assert out[0].url == "https://www.southbankcentre.co.uk/whats-on/yoto-daily-live/"


def test_cluster_keeps_venue_url_over_wrong_media_slug():
    own = ev("Dick Whittington Gets Into a Pickle", "Southbank Centre",
             "https://www.southbankcentre.co.uk/whats-on/dick-whittington/", time="14:00")
    media = ev("Dick Whittington Gets Into a Pickle", "citykids (media)",
               "https://www.citykidsmagazine.co.uk/events/six-outdoor-westonbirt-2027/", venue="Southbank Centre",
               time="14:00", unconfirmed=True)
    assert C.resolve_events([media, own])[0][0].url == own.url


def test_legacy_merge_into_takes_dropped_event_page():
    keep = ev("Stick Man", "Bloomsbury Theatre", "https://www.bloomsburytheatre.com/events")
    other = ev("Stick Man", "Primary Times London", "https://www.bloomsburytheatre.com/event/2026/12/stick-man",
               venue="Bloomsbury Theatre")
    assert T._merge_into(keep, [other]).url == other.url


# ── link recovery ────────────────────────────────────────────────────────────

GM = """<html><body><a href="/whats-on/">What's on</a>
<script id="json-data" type="application/json">[
 {"ID": 1, "image_url": "https:\\/\\/g.test\\/wp-content\\/uploads\\/yoga.jpg", "title": "Family Yoga January",
  "link": "https:\\/\\/g.test\\/whats-on\\/family-yoga-january\\/", "dates": ["2027-01-17"]},
 {"ID": 2, "title": "West Sussex 2027 | Greenhouse Tour", "link": "https:\\/\\/g.test\\/whats-on\\/west-sussex\\/"}
]</script>
<div class="card"><h3>Owl Babies</h3><a href="/whats-on/owl-babies/">Find out more</a></div>
<a href="/whats-on/page/3/">3</a></body></html>"""


def test_json_link_lines_pair_title_with_its_link():
    lines = L.json_link_lines(GM)
    assert "Family Yoga January -> https://g.test/whats-on/family-yoga-january/" in lines
    assert "West Sussex 2027 - Greenhouse Tour -> https://g.test/whats-on/west-sussex/" in lines
    assert not any(".jpg" in x for x in lines)


def test_recover_from_pages_fills_missing_asset_and_listing_links():
    listing = "https://g.test/whats-on/"
    raws = [RawEvent(title="Family Yoga January", url="https://g.test/wp-content/uploads/yoga.jpg"),
            RawEvent(title="West Sussex 2027 | Greenhouse Tour", url=None),
            RawEvent(title="Owl Babies", url=listing),                       # 'Find out more' slug card
            RawEvent(title="Kept", url="https://g.test/whats-on/kept/"),
            RawEvent(title="Unknown Show", url=None)]
    stats = {}
    out = L.recover_from_pages(raws, [(GM, listing)], listing, stats)
    assert [r.url for r in out] == ["https://g.test/whats-on/family-yoga-january/",
                                    "https://g.test/whats-on/west-sussex/",
                                    "https://g.test/whats-on/owl-babies",
                                    "https://g.test/whats-on/kept/", None]
    assert stats["links.page"] == 3


def test_sitemap_match():
    locs = [("https://a.test/event/aliens-love-panta-claus/", "2026-10-01"),
            ("https://a.test/event/the-nutcracker/", "2025-01-01"),
            ("https://a.test/event/the-nutcracker-3/", "2026-11-01"),
            ("https://a.test/project/bewell-family-dance-festival-afro-zumba-fusion/", ""),
            ("https://a.test/project/camp-innovate-minecraft-coding-october-half-term/", "2026-09-01"),
            ("https://a.test/project/camp-innovate-minecraft-coding-feb-half-term/", "2026-12-01"),
            ("https://a.test/event/bach-to-baby-christmas-family-concert/", "")]
    assert L.sitemap_match("Aliens Love Panta Claus", locs) == "https://a.test/event/aliens-love-panta-claus/"
    assert L.sitemap_match("The Nutcracker", locs) == "https://a.test/event/the-nutcracker-3/"   # newest edition
    assert L.sitemap_match("BeWell Afro Zumba Fusion", locs).endswith("afro-zumba-fusion/")
    assert L.sitemap_match("Camp Innovate: Minecraft Coding", locs).endswith("feb-half-term/")
    assert L.sitemap_match("Bach to Baby", locs) is None          # too many extra words: another event
    assert L.sitemap_match("Noori", locs) is None


class _Resp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text


class _Http:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    async def get(self, url, **kw):
        self.calls.append(url)
        return _Resp(200, self.pages[url]) if url in self.pages else _Resp(404, "")


def test_recover_from_sitemaps_spektrix_auto(monkeypatch):
    from types import SimpleNamespace
    store = {}
    monkeypatch.setattr("src.dedup.get_cached_html", lambda u, force=False: store.get(u))
    monkeypatch.setattr("src.dedup.save_html_cache", lambda u, h, s="": store.__setitem__(u, h))
    http = _Http({
        "https://a.test/sitemap_index.xml": '<?xml version="1.0"?><sitemapindex><sitemap><loc>https://a.test/event-sitemap.xml</loc></sitemap>'
                                            '<sitemap><loc>https://a.test/post-sitemap.xml</loc></sitemap></sitemapindex>',
        "https://a.test/event-sitemap.xml": '<urlset><url><loc>https://a.test/event/rapunzel/</loc></url>'
                                            '<url><loc>https://a.test/whats-on/</loc></url></urlset>'})
    ctx = SimpleNamespace(http=http, stats={}, force=False, offline=False)
    cfg = SimpleNamespace(name="A", adapter={"kind": "spektrix", "client": "a"})
    raws = [RawEvent(title="Rapunzel", url=""), RawEvent(title="Gone", url="")]
    out = asyncio.run(L.recover_from_sitemaps(raws, cfg, ctx, "https://a.test/whats-on/", "https://a.test/whats-on/"))
    assert [r.url for r in out] == ["https://a.test/event/rapunzel/", ""]
    assert "https://a.test/post-sitemap.xml" not in http.calls
    cfg_off = SimpleNamespace(name="A", adapter={"kind": "spektrix", "url_sitemap": False})
    assert L.sitemap_roots(cfg_off, "https://a.test/") == []


# ── reducer / adapters ───────────────────────────────────────────────────────

def test_auto_adapter_json_record_link_is_page_not_image():
    from src.sources.adapters.auto import _event_url
    assert _event_url({"image_url": "/up/x.jpg", "link": "/whats-on/x/"}) == "/whats-on/x/"
    assert _event_url({"thumbnailUrl": "/t.png", "slug": "x", "url": "/e/x"}) == "/e/x"
    assert _event_url({"image_url": "/up/x.jpg"}) == ""


def test_json_adapter_url_template():
    from src.sources.adapters.json_adapter import JsonAdapter
    html = ('<script id="d">{"events": [{"title": "Tea Dance", "slug": "tea-dance", "productionPageUrl": null, "date": "2027-01-03"},'
            '{"title": "Carmen", "slug": "c", "cta": {"link": "/production/carmen?mode=cinema"}, "date": "2027-01-04"},'
            '{"title": "Ring", "productionPageUrl": "/production/ring", "slug": "ring", "date": "2027-01-05"}]}</script>')
    cfg = {"adapter": {"kind": "json", "script": "script#d", "path": "events", "title": "title", "date": "date",
                       "url": "productionPageUrl",
                       "url_template": ["{cta.link}", "https://r.test/tickets-and-events/{slug}-details"]}}
    recs = JsonAdapter().records(html, cfg)
    assert [r.url for r in recs] == ["https://r.test/tickets-and-events/tea-dance-details",
                                     "/production/carmen?mode=cinema", "/production/ring"]


def test_spektrix_event_url_template_first_performance_month():
    from src.sources.spektrix import _url
    ev_ = {"id": "1", "name": "Stick Man", "webUrl": "", "firstInstanceDateTime": "2026-12-03T10:30:00"}
    assert _url(ev_, "https://b.test/event/{year}/{month}/{slug}") == "https://b.test/event/2026/12/stick-man"


# ── planner ──────────────────────────────────────────────────────────────────

WP = Path(__file__).resolve().parent.parent / "scripts" / "weekend_plan.py"


@pytest.mark.skipif(not WP.exists(), reason="planner script not present")
def test_planner_pick_link_and_generic_flag():
    spec = importlib.util.spec_from_file_location("weekend_plan_t", WP)
    wp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wp)
    own = ev("Bach to Baby", "Arts Depot", "https://www.artsdepot.co.uk/whats-on/",
             also_in=[{"source": "x (media)", "url": "https://x.test/bach-to-baby-at-artsdepot"}])
    assert wp.pick_link([own], set()) == ("https://x.test/bach-to-baby-at-artsdepot", False)
    lone = ev("Yoto Daily Live", "silverspoon (media)", "https://www.southbankcentre.co.uk/", venue="Southbank Centre")
    assert wp.pick_link([lone], set()) == ("https://www.southbankcentre.co.uk/", True)
