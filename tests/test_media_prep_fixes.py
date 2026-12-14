"""cards sessions, sitemap event_links, info_labels parser, classify exhibition-default override."""
from datetime import date

from src.classify import classify
from src.config import get_city
from src.models import Event
from src.sources.adapters.cards import CardListAdapter
from src.sources.base import SourceCtx
from src.sources.detail_parsers import info_labels
from src.sources.follow_links import event_links

TODAY = date(2026, 11, 18)


def _ctx():
    return SourceCtx(http=None, today=TODAY, window_days=365, city=get_city("london"))


# ---- cards sessions
_CFG = {"adapter": {
    "card": ".event_listing_item", "title": "h2", "link": "a.event_thumbnail",
    "date": ".event_header_date span",
    "session": "ul.tickets_holder li", "session_date": ".ticket_date",
    "session_time": ".ticket_time", "session_price": ".ticket_price"}}

_HALF_MOON = """
<div class="event_listing_item">
  <a class="event_thumbnail" href="https://www.halfmoon.org.uk/event/snow/"></a>
  <h2>The Snow Queen</h2>
  <div class="event_header_date"><span>12 Dec 2026</span></div>
  <ul class="tickets_holder">
    <li><span class="ticket_date">Sat 12 Dec</span><span class="ticket_time">11:00</span><span class="ticket_price">£9</span></li>
    <li><span class="ticket_date">Sun 13 Dec</span><span class="ticket_time">14:30</span><span class="ticket_price">£12</span></li>
  </ul>
</div>"""


def test_cards_session_rows():
    recs = CardListAdapter().records(_HALF_MOON, _CFG)
    assert len(recs) == 2
    assert all(r.title == "The Snow Queen" and "/event/snow/" in r.url for r in recs)
    assert [(r.date, r.time, r.price) for r in recs] == [
        ("Sat 12 Dec", "11:00", "£9"), ("Sun 13 Dec", "14:30", "£12")]


def test_cards_without_sessions_one_rec():
    html = _HALF_MOON.replace('class="tickets_holder"', 'class="other"').replace("<li>", "<p>").replace("</li>", "</p>")
    recs = CardListAdapter().records(html, _CFG)
    assert len(recs) == 1 and recs[0].date == "12 Dec 2026" and recs[0].title == "The Snow Queen"


# ---- sitemap event_links
_SITEMAP = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://ri.ac.uk/events/old/</loc><lastmod>2026-01-01</lastmod></url>
<url><loc>https://ri.ac.uk/about/</loc><lastmod>2026-12-01</lastmod></url>
<url><loc>https://ri.ac.uk/events/new/</loc><lastmod>2026-11-01</lastmod></url>
<url><loc>https://ri.ac.uk/events/mid/</loc><lastmod>2026-06-01</lastmod></url>
</urlset>"""


def test_event_links_sitemap_sorted_by_lastmod():
    assert event_links(_SITEMAP, "https://ri.ac.uk/sitemap.xml", r"/events/") == [
        "https://ri.ac.uk/events/new/", "https://ri.ac.uk/events/mid/", "https://ri.ac.uk/events/old/"]


def test_event_links_html_unchanged():
    html = '<a href="/events/a/">A</a><a href="/x">X</a><a href="/events/b/#f">B</a><a href="/events/a/">A2</a>'
    assert event_links(html, "https://ri.ac.uk/", r"/events/") == [
        "https://ri.ac.uk/events/a/", "https://ri.ac.uk/events/b/"]


# ---- info_labels
def _page(*lines: str) -> str:
    body = "".join(f"<p>{ln}</p>" for ln in lines)
    return f'<html><head><meta property="og:title" content="Family Day | RI"></head><body>{body}</body></html>'


def test_info_labels_family_day():
    ev = info_labels(_page(
        "Event Information", "Date:", "Sat 13 Feb 2027", "Times:", "11.00am–4.00pm",
        "Price:", "£16 (Standard) / £10 (Concessions)", "Audience:", "Children 12 and under",
        "Families", "Young people 13+", "Type:", "Family Fun Day"), "u", _ctx())
    assert ev.title == "Family Day"
    assert ev.date_text == "Sat 13 Feb 2027"
    assert ev.time_text == "11.00am–4.00pm"
    assert ev.price_text.startswith("£16")
    assert ev.audience_text == "kids" and ev.age_text == ""
    assert ev.category_text == "Family Fun Day"


def test_info_labels_past_date():
    assert info_labels(_page("Date:", "Sat 13 Feb 2026", "Times:", "11am"), "u", _ctx()) is None


def test_info_labels_adult_age():
    ev = info_labels(_page("Date:", "Sat 13 Feb 2027", "Audience:", "Adults", "Young people 16+"), "u", _ctx())
    assert ev.audience_text == "" and ev.age_text == "16+"


# ---- classify category
def _cat(title, category="exhibition"):
    e = Event(title=title, venue="V", date="2026-12-01", url="http://x", source="V", category=category)
    return classify([e])[0].category


def test_classify_exhibition_default_overridden():
    assert _cat("Big Fish Little Fish pirate snowball family rave") == "concert"
    assert _cat("Audio Described Tour of X") == "tour"


def test_classify_exhibition_kept():
    # kids play session: not theatre, not exhibition (v4 step 6: the new `activity` category, was workshop)
    assert _cat("Creative Creatures Play") == "activity"
    assert _cat("Monet: Light") == "exhibition"
    assert _cat("Rave exhibition") == "exhibition"


# ---- tidy: same venue + day, compounded/reworded titles
def _ev(title, source, venue="London Museum Docklands", time=None, d=date(2026, 12, 20), **kw):
    return Event(title=title, date=d, time=time, venue=venue, source=source, url=f"https://x.test/{source}/{title}", **kw)


def test_venue_day_merge_bflf():
    from src.tidy import dedupe_cross_source
    org = _ev("Pirate Snow Ball", "Big Fish Little Fish", time="14:00")
    ven = _ev("Big Fish Little Fish pirate snowball family rave", "London Museum Docklands")
    out = dedupe_cross_source([org, ven])
    assert len(out) == 1
    assert out[0].source == "London Museum Docklands"
    assert out[0].time == "14:00"


def test_venue_day_no_merge_different_venue():
    from src.tidy import dedupe_cross_source
    a = _ev("Pirate Snow Ball", "Big Fish Little Fish", venue="Somewhere Else", time="14:00")
    b = _ev("Big Fish Little Fish pirate snowball family rave", "London Museum Docklands")
    assert len(dedupe_cross_source([a, b])) == 2


def test_venue_day_no_merge_different_time():
    from src.tidy import dedupe_cross_source
    a = _ev("Pirate Snow Ball", "Big Fish Little Fish", time="14:00")
    b = _ev("Big Fish Little Fish pirate snowball family rave", "London Museum Docklands", time="18:00")
    assert len(dedupe_cross_source([a, b])) == 2


def test_venue_day_no_merge_short_core():
    from src.tidy import dedupe_cross_source
    a = _ev("Tour", "Src A")
    b = _ev("Tour of Whale Gallery", "Src B")
    assert len(dedupe_cross_source([a, b])) == 2


def test_venue_day_no_merge_same_source():
    from src.tidy import dedupe_cross_source
    a = _ev("Pirate Snow Ball", "Src A", time="14:00")
    b = _ev("Big Fish Little Fish pirate snowball family rave", "Src A")
    assert len(dedupe_cross_source([a, b])) == 2
