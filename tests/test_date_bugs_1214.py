"""Bugs found onboarding venues, 2026-12-14."""
from datetime import date as D

import pytest

from src.normalize import parse_date_text

TODAY = D(2026, 12, 14)   # Monday


@pytest.mark.parametrize("text,start,byday", [
    ("Third Sunday of the month, 11am-4pm", D(2026, 12, 20), {6}),
    ("First Sundays", D(2027, 1, 3), {6}),
    ("every first Saturday", D(2027, 1, 2), {5}),
    ("Last Friday of each month", D(2026, 12, 25), {4}),
    ("1st & 3rd Tuesday of the month", D(2026, 12, 15), {1}),
])
def test_ordinal_weekday_of_month(text, start, byday):
    s = parse_date_text(text, TODAY)
    assert s.kind == "recurring" and not s.sessions_known and not s.start_known
    assert s.start == start and set(s.byday) == byday


def test_ordinal_with_explicit_date_untouched():
    s = parse_date_text("1st Tue 5 Jan", TODAY)
    assert s.kind == "one_off" and s.start == D(2027, 1, 5)


def test_range_weekday_typo_stays_this_year():
    s = parse_date_text("Monday 30th November - Friday 3rd December", TODAY)
    assert (s.start, s.end) == (D(2026, 11, 30), D(2026, 12, 3))


@pytest.mark.parametrize("text,time", [
    ("2027-06-20T18:00:00Z", "19:00"),
    ("2027-06-20T18:00:00+00:00", "19:00"),
    ("2027-06-20T19:00:00+01:00", "19:00"),
    ("2027-01-20T18:00:00Z", "18:00"),
    ("2027-06-20T18:00:00", "18:00"),
])
def test_jsonld_offset_to_city_tz(text, time):
    assert parse_date_text(text, TODAY, tz="Europe/London").times == (time,)


def test_jsonld_utc_crosses_midnight():
    s = parse_date_text("2027-06-20T23:30:00Z", TODAY, tz="Europe/London")
    assert s.start == D(2027, 6, 21) and s.times == ("00:30",)


def _node(url, local=False):
    from types import SimpleNamespace
    from src.sources.jsonld import node_to_raw
    n = {"@type": "Event", "name": "X", "startDate": "2027-06-25T18:00:00.000Z",
         "endDate": "2027-06-25T23:00:00.000Z"}
    return node_to_raw(n, SimpleNamespace(url=url, venue_id="v", name="v", type=None,
                                                 fix=SimpleNamespace(jsonld_local_time=local)))


def test_boxpark_z_is_local_wall_clock():
    # fix.jsonld_local_time (was a hard-coded boxpark.co.uk host list in jsonld.py)
    r = _node("https://www.boxpark.co.uk/venues/camden/events", local=True)
    assert (r.date_text, r.end_text) == ("2027-06-25T18:00:00.000", "2027-06-25T23:00:00.000")
    s = parse_date_text(r.date_text, TODAY, tz="Europe/London")
    assert s.times == ("18:00",)


def test_other_hosts_keep_zone():
    assert _node("https://example.org/events").date_text.endswith("Z")
    assert _node("https://www.boxpark.co.uk/events").date_text.endswith("Z")     # no host special case
    from types import SimpleNamespace
    from src.sources.jsonld import node_to_raw
    n = {"@type": "Event", "name": "X", "startDate": "2027-06-25T18:00:00Z"}
    assert node_to_raw(n, SimpleNamespace(url="u", venue_id="v", name="v", type=None, fix=None)).date_text.endswith("Z")
