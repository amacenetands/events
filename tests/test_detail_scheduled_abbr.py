from datetime import date

from src.sources.base import SourceCtx
from src.sources.detail_parsers import abbr_range, scheduled_dates


def _ctx(today=date(2026, 12, 18)):
    return SourceCtx(http=None, today=today, window_days=90, city=None, offline=True)


def _page(title, body):
    return f'<html><head><meta property="og:title" content="{title} | BM"></head><body><h1>{title}</h1>{body}</body></html>'


SCHED = _page("Tour", "<h2>Scheduled dates</h2><p>December 2026</p><p>Friday 18 December</p><p>Times:</p><p>11.30–13.00</p>"
              "<p>Status:</p><p>Times:</p><p>14.00–15.30</p><p>Saturday 19 December</p><p>Times:</p><p>11.30–13.00</p>"
              "<p>January 2027</p><p>Friday 08 January</p><p>Times:</p><p>11.30–13.00</p>")


def test_scheduled_block_one_event_per_day_time():
    got = scheduled_dates(SCHED, "https://x/events/tour", _ctx())
    assert [(r.date_text, r.time_text) for r in got] == [
        ("2026-12-18", "11:30–13:00"), ("2026-12-18", "14:00–15:30"), ("2026-12-19", "11:30–13:00"),
        ("2027-01-08", "11:30–13:00")]


def test_scheduled_past_days_dropped():
    got = scheduled_dates(SCHED, "https://x/events/tour", _ctx(date(2026, 12, 19)))
    assert [r.date_text for r in got] == ["2026-12-19", "2027-01-08"]


def test_single_event_information_block():
    html = _page("Lecture", "<h2>Event information</h2><p>22 January 2027</p><p>18.00–19.00</p><p>Theatre</p>")
    got = scheduled_dates(html, "https://x/events/l", _ctx())
    assert [(r.date_text, r.time_text) for r in got] == [("2027-01-22", "18:00–19:00")]


def test_abbr_range():
    html = _page("A Christmas Carol", "<p>In Person</p><p>10 Nov 2026–09 Jan 2027</p>")
    ev = abbr_range(html, "https://x/stage/c", _ctx())
    assert ev.date_text == "2026-12-18 – 2027-01-09"
    html = _page("Assassins", "<p>15 Jun–21 Aug 2027</p>")
    assert abbr_range(html, "https://x/stage/a", _ctx()).date_text == "2027-06-15 – 2027-08-21"
    assert abbr_range(_page("Old", "<p>1 Sep–5 Oct 2026</p>"), "u", _ctx()) is None
