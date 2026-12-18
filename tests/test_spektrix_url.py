"""Spektrix event_url inference (src/sources/spektrix_url.py): pure parts, no network."""
import asyncio

import httpx

from src.sources import spektrix as S
from src.sources import spektrix_url as U


def _ev(eid, name, first="2027-01-17T12:00:00", **kw):
    return {"id": eid, "name": name, "firstInstanceDateTime": first, "lastInstanceDateTime": first, "webUrl": "", **kw}


EVENTS = [_ev("464483AMQH", "Family Concert: Carnival of the Animals"),
          _ev("467685AVXX", "Family Concert: Harp Heroes", "2027-02-19T12:00:00"),
          _ev("465483AGKM", "Ariodante", "2027-03-08T19:00:00"),
          _ev("470883ADZZ", "Bassoon Masterclass", "2027-02-16T18:00:00")]
INSTS = {"464483AMQH": [{"id": "683610AN", "webInstanceId": "3915616", "start": "2027-01-17T12:00:00"}],
         "467685AVXX": [{"id": "683611AN", "webInstanceId": "3915621", "start": "2027-02-19T12:00:00"}],
         "465483AGKM": [{"id": "683612AN", "webInstanceId": "3800001", "start": "2027-03-08T19:00:00"},
                        {"id": "683613AN", "webInstanceId": "3800002", "start": "2027-03-09T19:00:00"}],
         "470883ADZZ": [{"id": "683614AN", "webInstanceId": "3800003", "start": "2027-02-16T18:00:00"}]}


def test_query_web_instance_id_template():
    urls = ["https://www.rcm.ac.uk/events/details/?id=3915616", "https://www.rcm.ac.uk/events/details/?id=3915621",
            "https://www.rcm.ac.uk/events/details/?id=1", "https://www.rcm.ac.uk/about/"]
    got = U.infer_templates(EVENTS, INSTS, urls)
    assert got[0][0] == "https://www.rcm.ac.uk/events/details/?id={web_instance_id}"
    assert got[0][1] == {"464483AMQH", "467685AVXX"}


def test_slug_and_date_segments():
    urls = ["https://v.org/event/2027/01/family-concert-carnival-of-the-animals",
            "https://v.org/event/2027/03/ariodante", "https://v.org/event/2027/02/bassoon-masterclass/",
            "https://v.org/event/2027/02/something-else"]
    got = U.infer_templates(EVENTS, INSTS, urls)
    assert [(t, len(ids)) for t, ids in got] == [("https://v.org/event/{year}/{month}/{slug}", 2)]
    # the trailing-'/' form is its own template, one event < MIN_SUPPORT
    assert ("https://v.org/event/{year}/{month}/{slug}/", {"470883ADZZ"}) in U.infer_templates(EVENTS, INSTS, urls, 1)


def test_category_segment():
    evs = [_ev("E1", "Alpha Show", attribute_Category="Live Music"), _ev("E2", "Beta Show", attribute_Genre="Film")]
    got = U.infer_templates(evs, {}, ["https://www.ica.art/live-music/alpha-show", "https://www.ica.art/film/beta-show"])
    assert got[0] == ("https://www.ica.art/{category}/{slug}", {"E1", "E2"})


def test_min_support_and_assets():
    assert U.infer_templates(EVENTS, INSTS, ["https://v.org/whats-on/ariodante"]) == []
    assert U.infer_templates(EVENTS, INSTS, ["https://v.org/img/ariodante.jpg", "https://v.org/img/harp.png"]) == []
    # a short / numeric-only slug never matches
    assert U.infer_templates([_ev("E1", "Ode"), _ev("E2", "Ode")], {}, ["https://v.org/x/ode"]) == []


def test_ids_beat_slugs_on_a_tie():
    evs = [_ev("111111AB", "Alpha Show", webEventId=5551), _ev("222222CD", "Beta Show", webEventId=5552)]
    urls = ["https://v.org/show/5551", "https://v.org/show/5552", "https://v.org/p/alpha-show", "https://v.org/p/beta-show"]
    got = U.infer_templates(evs, {}, urls)
    assert [t for t, _ in got[:2]] == ["https://v.org/show/{web_event_id}", "https://v.org/p/{slug}"]


def test_extension_kept_and_id_num():
    evs = [_ev("123456ABC", "Alpha Show"), _ev("654321DEF", "Beta Show")]
    got = U.infer_templates(evs, {}, ["https://v.org/e/123456.aspx", "https://v.org/e/654321.aspx"])
    assert got[0][0] == "https://v.org/e/{id_num}.aspx"


def test_render_and_empty_identifier():
    tpl = "https://www.rcm.ac.uk/events/details/?id={web_instance_id}"
    assert U.render(tpl, EVENTS[2], INSTS["465483AGKM"]) == "https://www.rcm.ac.uk/events/details/?id=3800001"
    assert U.render(tpl, EVENTS[2]) == ""                                  # no session: no link, not '?id='
    assert S._url(EVENTS[0], tpl, INSTS["464483AMQH"][0]).endswith("=3915616")
    assert S.instance_to_raw(EVENTS[0], INSTS["464483AMQH"][0], url_tpl=tpl).url.endswith("=3915616")
    assert S._url(EVENTS[0], "https://v/{year}/{month}/{day}/{slug}") == \
        "https://v/2027/01/17/family-concert-carnival-of-the-animals"


def test_names_event():
    ok = "<html><head><title>Family Concert: Carnival of the Animals | Royal College of Music</title></head>"
    assert U.names_event(ok, "Family Concert: Carnival of the Animals")
    assert not U.names_event("<title>Event Not Found | Royal College of Music</title>", "Family Concert: Carnival of the Animals")
    assert U.names_event('<meta property="og:title" content="Music &amp; Instrument Inventors">',
                         "Music and Instrument Inventors ")
    assert U.names_event("<h1>Side-by-Side <em>Chamber</em> Orchestra</h1>", "Side by Side Chamber Orchestra")


def test_accept():
    assert U.accept([True, True, True, False]) and U.accept([True, True])
    assert not U.accept([True, False, True, False]) and not U.accept([True]) and not U.accept([True, False])


def test_sample_prefers_unseen_events():
    tpl = "https://v/e?id={web_instance_id}"
    got = U._sample(tpl, EVENTS, INSTS, seen={"464483AMQH", "467685AVXX"}, n=2)
    assert [u for u, _ in got] == ["https://v/e?id=3800001", "https://v/e?id=3800003"]


def test_link_urls_same_site_not_box_office():
    html = ('<a href="/events/details/?id=1">A</a><a href="https://tickets.rcm.ac.uk/x/website/e?id=2">B</a>'
            '<a href="https://other.org/e/3">C</a><a href="https://system.spektrix.com/rcm/website/4">D</a>')
    got = U.link_urls([(html, "https://www.rcm.ac.uk/events/")], "https://www.rcm.ac.uk/events/", ["tickets.rcm.ac.uk"])
    assert got == ["https://www.rcm.ac.uk/events/details/?id=1"]


def test_verify_with_mock_transport():
    pages = {"3800001": "<title>Ariodante | RCM</title>", "3800003": "<title>Bassoon Masterclass | RCM</title>",
             "3915616": "<title>Event Not Found</title>"}

    def handler(req):
        return httpx.Response(200, text=pages.get(req.url.params.get("id"), "<title>x</title>"))

    async def go(seen):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await U.verify(http, "https://v/e?id={web_instance_id}", EVENTS, INSTS, seen, n=2, delay=0)
    assert asyncio.run(go({"464483AMQH", "467685AVXX"}))[0] is True
    assert asyncio.run(go({"465483AGKM", "470883ADZZ"}))[0] is False       # soft 404s


def test_junior_department_is_not_a_kids_audience():
    ev = _ev("E1", "Junior Department 100: Spring Concert", attribute_Category="Junior Department")
    assert S.classify_event(ev)[1] == ""
    assert S.classify_event({**ev, "attribute_Category": "Juniors"})[1] == "kids"


def test_name_based_and_fill_gaps_keeps_site_links():
    from datetime import date
    from src.config import VenueConfig, get_city
    from src.models import RawEvent
    from src.sources.base import SourceCtx
    assert U.name_based("https://v/event/{slug}/") and U.name_based("https://v/{category}/{slug}")
    assert not U.name_based("https://v/e?id={web_instance_id}") and not U.name_based("https://v/{id_num}/{slug}")
    cfg = VenueConfig(name="V", url="https://v.org/whats-on",
                      adapter={"kind": "spektrix", "client": "v", "url_sitemap": False})   # no sitemap fetch
    raws = [RawEvent(title="Matilda Jr", url="https://v.org/event/matilda-jr-2027/"),
            RawEvent(title="Touch Tour", url=""), RawEvent(title="Other", url="")]
    inferred = {"tpl": "https://v.org/event/{slug}/",
                "by_title": {"Matilda Jr": "https://v.org/event/matilda-jr/", "Touch Tour": "https://v.org/event/touch-tour/"}}

    async def go():
        async with httpx.AsyncClient() as http:
            ctx = SourceCtx(http=http, today=date(2027, 1, 1), window_days=30, city=get_city("london"),
                            offline=True)           # url check: no network, keeps the link
            return await U.fill_gaps(raws, cfg, ctx, "https://v.org/whats-on", inferred), ctx
    out, ctx = asyncio.run(go())
    assert [r.url for r in out] == ["https://v.org/event/matilda-jr-2027/", "https://v.org/event/touch-tour/", ""]
    assert ctx.stats["links.spektrix_template"] == 1
