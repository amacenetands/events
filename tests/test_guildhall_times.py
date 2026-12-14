from datetime import date
from types import SimpleNamespace

from src.sources.detail_parsers import time_text

CTX = SimpleNamespace(today=date(2026, 12, 13), city=SimpleNamespace(tz="Europe/London"))
PAGE = """<html><head><meta property="og:title" content="Chamber at Six"></head><body><h1>Chamber at Six</h1>
<nav>x</nav><time datetime="{dt}">Tue 16 February 2027</time><p>{t}</p><p>About</p></body></html>"""


def test_placeholder_replaced_by_page_time():
    ev = time_text(PAGE.format(dt="2027-02-16T12:00:00Z", t="6pm"), "https://x/whats-on/a", CTX)
    assert ev.date_text == "2027-02-16" and ev.time_text == "6pm"


def test_placeholder_without_time_is_dateonly():
    ev = time_text(PAGE.format(dt="2027-02-16T12:00:00Z", t="Free"), "https://x/whats-on/a", CTX)
    assert ev.time_text is None


def test_real_datetime_untouched():
    ev = time_text(PAGE.format(dt="2027-02-16T19:30:00Z", t="6pm"), "https://x/whats-on/a", CTX)
    assert ev.time_text == "19:30"
