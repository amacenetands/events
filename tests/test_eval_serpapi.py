import importlib.util
import json
import sqlite3
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("eval_serpapi", ROOT / "scripts" / "eval_serpapi.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
TODAY = date(2026, 12, 12)


def test_parse_start_year_inference():
    assert m.parse_start("Dec 13", TODAY) == "2026-12-13"
    assert m.parse_start("Jan 3", TODAY) == "2027-01-03"
    assert m.parse_start("Nov 30", TODAY) == "2026-11-30"
    assert m.parse_start("garbage", TODAY) is None


def test_normalize_and_dedupe():
    raw = json.loads((ROOT / "tests/fixtures/serpapi_google_events_sample.json").read_text())["events_results"]
    ev = [m.normalize(e, TODAY) for e in raw]
    assert ev[0]["venue"] == "St Martin's Theatre"
    assert ev[0]["start_date"] == "2026-12-13"
    assert ev[0]["ticket_links"] == ["https://themousetrap.com/"]
    assert len(m.dedupe(ev + ev)) == len(ev)


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("create table events (city text, event_key text, event_json text)")
    rows = [
        {"title": "The Mousetrap", "venue": "St Martin's Theatre", "date": "2026-11-08",
         "end_date": "2027-03-01", "url": "https://themousetrap.com/"},
        {"title": "Wreath Making Family Workshop", "venue": "Hackney City Farm",
         "date": "2026-12-19", "end_date": None, "url": "https://x.org/a"},
    ]
    for i, r in enumerate(rows):
        c.execute("insert into events values ('london',?,?)", (str(i), json.dumps(r)))
    return c


def test_match():
    ours = m.load_ours(_db())
    mk = lambda t, d, v="", links=(): {"title": t, "start_date": d, "venue": v,
                                       "ticket_links": list(links), "link": ""}
    assert m.match(mk("The Mousetrap", "2026-12-13", "St Martin's Theatre"), ours)  # in run range
    assert m.match(mk("Family Christmas Workshop: Wreath Making", "2026-12-19", "Hackney City Farm"), ours)
    assert not m.match(mk("Wreath Making Family Workshop", "2026-12-20"), ours)  # wrong date
    assert not m.match(mk("Baby Rave", "2026-12-19", "Village Underground"), ours)
