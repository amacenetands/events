"""`detail: text_range` parser: plain-text dates on event detail pages."""
from datetime import date

from src.config import get_city
from src.sources.base import SourceCtx
from src.sources.detail_parsers import text_range

TODAY = date(2026, 11, 18)


def _ctx():
    return SourceCtx(http=None, today=TODAY, window_days=365, city=get_city("london"))


def _page(body: str) -> str:
    return f'<html><head><meta property="og:title" content="Show | Venue"></head><body>{body}</body></html>'


def test_range_split_over_lines():
    ev = text_range(_page("<p>24 February 2026</p><p>– 23 August 2026</p>"), "u", _ctx())
    assert ev is None                                   # ended in the past
    ev = text_range(_page("<p>24 February 2026</p><p>– 23 August 2027</p>"), "u", _ctx())
    assert ev.date_text == "2026-11-18 – 2027-08-23" and ev.title == "Show"


def test_weekday_date_time():
    ev = text_range(_page("<p>Sunday 20 June 2027, 5:00 pm</p>"), "u", _ctx())
    assert ev.date_text == "2027-06-20" and ev.time_text.lower().startswith("5:00")


def test_short_range():
    ev = text_range(_page("<p>Selected dates from 5 to 21 December 2026</p>"), "u", _ctx())
    assert ev.date_text == "2026-12-05 – 2026-12-21"


def test_no_date():
    assert text_range(_page("<p>Hello</p>"), "u", _ctx()) is None
