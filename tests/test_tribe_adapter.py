import datetime as dt
import json
from src.sources.adapters import get_adapter
from src.sources.adapters.venues.tribe import TribeAdapter

FEED = json.dumps({"events": [
    {"title": "Old &#038; gone", "start_date": "2026-11-01 19:00:00", "url": "u0"},
    {"title": "Jazz &#8211; Night", "start_date": "2026-11-20 19:30:00", "url": "https://x/e", "cost": "£5", "description": "<p>Hi</p>"},
    {"title": "Exhibition", "start_date": "2026-11-21 00:00:00", "all_day": True, "url": "https://x/f"},
]})


def test_tribe_records():
    recs = TribeAdapter().records(FEED, {}, today=dt.date(2026, 11, 15))
    assert [r.title for r in recs] == ["Jazz – Night", "Exhibition"]
    assert (recs[0].date, recs[0].time, recs[0].price, recs[0].desc) == ("20 November 2026", "19:30", "£5", "Hi")
    assert recs[1].time == ""


def test_tribe_bad_body():
    assert TribeAdapter().records("<html>", {}) == []
