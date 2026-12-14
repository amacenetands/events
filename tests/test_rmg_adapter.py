import datetime as dt
import json
from src.sources.adapter_source import rec_to_raw
from src.sources.adapters.venues.rmg import RmgAdapter

T = dt.date(2026, 12, 12)
FEED = json.dumps([
    {"title": "Character Encounters", "type": ["Family fun"], "times": "Every Saturday",
     "dates": ["2026-12-05", "2026-12-12", "2026-12-19", "2026-12-26"], "location": "National Maritime Museum",
     "url": "/whats-on/nmm/ce", "audience": ["Families"], "price": "Free", "description": "d"},
    {"title": "ZWO exhibition", "type": ["Exhibitions"], "times": "Open daily | 10am-5pm",
     "dates": [(T + dt.timedelta(days=i)).isoformat() for i in range(30)], "location": "National Maritime Museum"},
    {"title": "Unboxing the Universe", "type": ["Family fun", "Experiences"], "location": "National Maritime Museum",
     "times": "Sat 12 & Sun 13 Dec | Sat 16 & Sun 17 Jan | 11.30pm and 1.30pm", "dates": ["1970-01-01"] * 4},
    {"title": "Peglar papers", "type": ["Workshops"], "location": "Online", "dates": ["2026-12-12", "2026-12-13"],
     "times": "Thursdays 14 January, 18 February, 18 March and 15 April | 6-8pm"},
    {"title": "Treasures Tour", "type": ["Talks and tours"], "times": "Daily at 12pm and 2pm", "dates": [],
     "location": "Cutty Sark"},
    {"title": "Discover Sundays", "type": ["Family fun"], "times": "Term time Sundays | 11am-1pm", "dates": []},
])


def test_rmg_records():
    recs = {r.title: r for r in RmgAdapter().records(FEED, {}, today=T)}
    ce = recs["Character Encounters"]
    assert ce.date == "12 December 2026, 19 December 2026, 26 December 2026"      # past dropped
    assert (ce.venue, ce.audience, ce.category, ce.price) == ("National Maritime Museum", "family", "", "Free")
    assert recs["ZWO exhibition"].date == "12 December 2026 - 10 January 2027"     # daily -> run
    assert recs["ZWO exhibition"].category == "exhibition"
    assert recs["Unboxing the Universe"].date.startswith("Sat 12 & Sun 13 Dec")   # 1970 dates -> times text
    assert recs["Peglar papers"].date.startswith("Thursdays 14 January")          # stated dates beat feed
    assert recs["Peglar papers"].venue == ""                                     # Online -> the venue's own
    assert (recs["Treasures Tour"].category, recs["Treasures Tour"].venue) == ("tour", "Cutty Sark")
    assert recs["Discover Sundays"].date == "Term time Sundays | 11am-1pm"
    raw = rec_to_raw(ce, "rmg", "https://www.rmg.co.uk/whats-on-api")
    assert (raw.venue, raw.audience_text, raw.url) == ("National Maritime Museum", "family",
                                                     "https://www.rmg.co.uk/whats-on/nmm/ce")


def test_rmg_bad_body():
    assert RmgAdapter().records("<html>", {}) == []
