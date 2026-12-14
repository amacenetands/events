from collections import Counter
from datetime import date

from src.digest import generate_digest_v2
from src.media.ingest import leads_to_events
from src.media.match import Ev
from src.models import Event
from src.query import Filter
from src.tidy import tidy

TODAY = date(2026, 12, 12)


def lead(**kw):
    d = dict(title="Snow Show", venue="Little Angel Theatre", date_text="Sat 19 Dec 2026", time_text="11am",
             price_text="£12", age_text="Aged 3+", link=None, evidence="q", family=True,
             dates=["2026-12-19", "2026-12-19"], outlet="londonist", article_title="A", article_url="https://l.example/a",
             link_final=None, link_kind="none", venue_link_venue=None, status="new:known_venue",
             base_status="new:known_venue", conflict="", score=0.0, our=None)
    d.update(kw)
    return d


def canon_event(**kw):
    d = dict(title="Snow Show", venue="Little Angel Theatre", date=date(2026, 12, 19), time="11:00", kind="one_off",
             url="https://littleangel.org.uk/snow", source="Little Angel Theatre", audience="family")
    d.update(kw)
    return Event(**d)


def matched(ev: Event, **kw):
    our = dict(source=ev.source, title=ev.title, date=str(ev.date), venue=ev.venue, url=ev.url)
    return lead(status="matched:fuzzy", base_status="matched:fuzzy", our=our, **kw)


def ev_of(e: Event) -> Ev:
    return Ev(e.title, e.venue, e.date, e.end_date or e.date, e.url, e.source, kind=e.kind, time=e.time or "")


def test_filtering():
    sk = Counter()
    ls = [lead(), lead(filtered=True), lead(family=False), lead(dates=None), lead(status="ambiguous", base_status="ambiguous"),
          lead(status="undated", base_status="undated", dates=None), lead(venue=None), lead(title=""),
          lead(dates=["2026-12-01", "2026-12-02"]), lead(conflict="date: x")]
    out = leads_to_events(ls, TODAY, skipped=sk)
    assert len(out) == 1 and out[0].unconfirmed and out[0].source == "londonist (media)"
    assert sk["filtered"] == 1 and sk["not_family"] == 1 and sk["undated"] == 2 and sk["ambiguous"] == 1
    assert sk["no_venue"] == 1 and sk["no_title"] == 1 and sk["past"] == 1 and sk["conflict"] == 1


def test_new_lead_fields_and_outlets():
    out = leads_to_events([lead(link_final="https://x.org/t", link_kind="ticket_link", dates=["2026-12-19", "2026-12-20"],
                                outlets=[{"outlet": "londonist", "article_url": "u1"}, {"outlet": "parents", "article_url": "u2"}])], TODAY)
    e, = out
    assert e.url == "https://x.org/t" and e.kind == "run" and e.end_date == date(2026, 12, 20)
    assert e.audience == "kids" and e.min_age == 3 and e.time == "11:00" and e.price == "£12"
    assert e.also_in == [{"source": "parents (media)", "url": "u2"}]
    e2, = leads_to_events([lead()], TODAY)
    assert e2.url == "https://l.example/a" and e2.category == "theatre" or e2.category == "other"


def test_new_lead_stays_unconfirmed_through_tidy():
    e, = leads_to_events([lead(venue="Brand New Place")], TODAY)
    out = tidy([e], TODAY, {"little angel theatre"})
    assert len(out) == 1 and out[0].unconfirmed


def test_matched_one_off_merges():
    c = canon_event()
    ml = leads_to_events([matched(c, outlets=[{"outlet": "londonist", "article_url": "u1"}, {"outlet": "parents", "article_url": "u2"}])],
                         TODAY, [ev_of(c)])
    assert len(ml) == 2 and all(m.title == c.title and m.time == "11:00" for m in ml)
    out = tidy([c, *ml], TODAY, {"little angel theatre"})
    assert len(out) == 1 and out[0].source == "Little Angel Theatre" and not out[0].unconfirmed
    assert {a["source"] for a in out[0].also_in} == {"londonist (media)", "parents (media)"}


def test_matched_run_merges_even_when_canonical_is_aggregator():
    for src in ("Little Angel Theatre", "Some Aggregator"):
        c = canon_event(title="Winter Lights", kind="run", date=date(2026, 12, 1), end_date=date(2027, 1, 10),
                        time=None, source=src, url="https://v.org/wl")
        ml = leads_to_events([matched(c, dates=["2026-12-19", "2026-12-19"])], TODAY, [ev_of(c)])
        assert ml[0].kind == "run" and ml[0].end_date == date(2027, 1, 10)
        out = tidy([c, *ml], TODAY, {src.lower()})
        assert len(out) == 1 and [a["source"] for a in out[0].also_in] == ["londonist (media)"], src


def test_confirmed_duplicate_clears_unconfirmed():
    lead_e, = leads_to_events([lead()], TODAY)
    conf = canon_event(source="Other Org", venue="Little Angel Theatre", url="https://o.org/e")
    out = tidy([lead_e, conf], TODAY, {"other org"})
    assert len(out) == 1 and not out[0].unconfirmed and out[0].also_in[0]["source"] == "londonist (media)"


def test_digest_marker_and_also_in():
    f = Filter(city="london", when="next:14")
    u, = leads_to_events([lead(venue="Brand New Place")], TODAY)
    c = canon_event(also_in=[{"source": "londonist (media)", "url": "https://l.example/a"}, {"source": "Parents News (media)", "url": ""}])
    md = generate_digest_v2([u, c], f, today=TODAY)
    assert "⚠ _unconfirmed — via londonist_" in md
    assert "also in: [londonist](https://l.example/a), Parents News" in md


def test_area_only_venue_skipped():
    from src.media.ingest import skip_reason
    lead = {"title": "Gingerbread City", "family": True, "venue": "near Covent Garden", "status": "new:no_venue",
            "dates": ("2026-12-20", "2026-12-28"), "outlets": [{"outlet": "X", "article_url": "http://x/y"}]}
    assert skip_reason(lead) == "no_venue"
    assert skip_reason({**lead, "status": "new:unknown_venue"}) == "no_venue"
