from datetime import date

from src.sources.detail_parsers import multi_session
from src.sources.base import SourceCtx

HTML = """<html><head><meta property="og:title" content="Dune: Part Three"></head><body><h1>Dune: Part Three</h1>
<p>ALL TICKETS £6.99</p><div>Book Tickets</div>
<p>Monday 14th December 2026</p><p>15:20</p><p>18:00</p>
<p>Tuesday 15th December 2026</p><p>19:00</p><p>Sunday 3rd January 2027</p><p>12:00</p><p>Footer text</p><p>09:00</p>
</body></html>"""


def _ctx(today):
    return SourceCtx(http=None, today=today, window_days=90, city=None, offline=True)


def test_one_event_per_day_time():
    got = multi_session(HTML, "https://x/film/dune", _ctx(date(2026, 12, 14)))
    assert [(r.date_text, r.time_text) for r in got] == [
        ("2026-12-14", "15:20"), ("2026-12-14", "18:00"), ("2026-12-15", "19:00"), ("2027-01-03", "12:00")]
    assert got[0].title == "Dune: Part Three" and got[0].url == "https://x/film/dune"


def test_past_days_dropped():
    got = multi_session(HTML, "https://x/film/dune", _ctx(date(2026, 12, 15)))
    assert [r.date_text for r in got] == ["2026-12-15", "2027-01-03"]


def test_text_date_next_line_time_and_free():
    from src.sources.detail_parsers import text_date
    html = """<html><head><meta property="og:title" content="Festive Family Drop-in | QB"></head><body>
    <h1>Festive Family Drop-in</h1><p>19 December 2026</p><p>Come along and get creative.</p>
    <h2>Upcoming dates</h2><p>19 December 2026</p><p>11:00 - 14:00</p><p>Creative Studio</p>
    <p>This session is free and drop-in – there is no need to book.</p></body></html>"""
    ev = text_date(html, "https://x/e", _ctx(date(2026, 12, 14)))
    assert (ev.date_text, ev.time_text, ev.price_text) == ("2026-12-19", "11:00 - 14:00", "Free")


def test_green_space_venue_and_dates():
    from src.sources.detail_parsers import green_space
    html = """<html><head><meta property="og:title" content="Queen of Slimes - City of London"></head><body>
    <p>Menu</p><p>Events</p><h1>Queen of Slimes</h1><p>x</p><p>y</p><p>z</p>
    <p>Queen of Slimes</p><p>Hidden in Epping Forest lives ...</p><p>When: 4 March to 31 August 2027</p></body></html>"""
    ev = green_space(html, "https://c/events/q", _ctx(date(2026, 12, 14)))
    assert (ev.title, ev.venue, ev.date_text) == ("Queen of Slimes", "Epping Forest", "2027-03-04 – 2027-08-31")
