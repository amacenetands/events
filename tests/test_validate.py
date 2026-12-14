"""src/validate.py: plausibility flags, crawl-date alarm, LLM grounding, coverage monitor, report/persist.
Synthetic events only; the integration test runs audit_city over an in-memory events DB."""
import json
import sqlite3
from datetime import date, timedelta

import pytest

from src import events_db, validate as V
from src.config import VenueConfig
from src.models import Event

TODAY = date(2026, 12, 2)


def ev(title="Show", d=TODAY, source="Venue A", **kw):
    base = dict(title=title, venue=kw.pop("venue", source), date=d, url="https://x.test/" + title.replace(" ", "-"),
                source=source)
    base.update(kw)
    return Event(**base)


def rules(issues):
    return sorted(i["rule"] for i in issues)


# ── plausibility ─────────────────────────────────────────────────────────────

def test_kids_late_time_flagged_with_swap_hint_not_fixed():
    e = ev("Unboxing the Universe", audience="family", time="23:30")
    out, iss = V.plausibility([e])
    assert out[0].flags == ["time_implausible"] and out[0].time == "23:30"     # flagged, never fixed
    assert rules(iss) == ["time_implausible"] and "am/pm swap reads 11:30" in iss[0]["detail"]


def test_kids_time_bounds_and_adult_ignored():
    ok = [ev("a", audience="kids", time="08:00"), ev("b", audience="kids", time="20:00"),
          ev("c", audience="adult", time="23:30"), ev("d", audience="all", time="02:00"),
          ev("e", audience="kids", time=None)]
    _, iss = V.plausibility(ok)
    assert iss == []
    _, iss = V.plausibility([ev("f", audience="kids", time="07:30"), ev("g", audience="family", time="20:30")])
    assert rules(iss) == ["time_implausible", "time_implausible"]
    assert "swap reads 19:30" in iss[0]["detail"] and "swap reads 08:30" in iss[1]["detail"]
    _, iss = V.plausibility([ev("h", audience="kids", time="06:30")])
    assert "swap reads 18:30" in iss[0]["detail"]
    _, iss = V.plausibility([ev("i", audience="kids", time="00:30")])    # 12:30 reading exists
    assert "swap reads 12:30" in iss[0]["detail"]


def test_range_inverted_one_off_and_run():
    _, iss = V.plausibility([ev("a", end_date=TODAY - timedelta(days=1)),
                             ev("b", kind="run", end_date=TODAY - timedelta(days=3))])
    assert rules(iss) == ["range_inverted", "range_inverted"]


def test_run_too_long():
    long_ = ev("a", kind="run", end_date=TODAY + timedelta(days=V.RUN_MAX_DAYS + 1))
    fine = ev("b", kind="run", end_date=TODAY + timedelta(days=V.RUN_MAX_DAYS))
    out, iss = V.plausibility([long_, fine])
    assert rules(iss) == ["run_too_long"] and out[0].flags == ["run_too_long"] and out[1].flags == []


def test_date_inconsistent_surfaced():
    out, iss = V.plausibility([ev("a", date_inconsistent=True, raw_date="Friday 2nd October")])
    assert rules(iss) == ["date_inconsistent"] and out[0].flags == ["date_inconsistent"]


def test_flags_round_trip_and_default():
    assert ev("x").flags == []
    e = V.plausibility([ev("a", audience="kids", time="22:00")])[0][0]
    assert Event(**json.loads(e.model_dump_json())).flags == ["time_implausible"]


# ── crawl-date mass ──────────────────────────────────────────────────────────

def test_crawl_date_mass_fires_on_majority_today_or_tbc():
    evs = [ev(f"t{i}", source="Vortex") for i in range(3)] + \
          [ev("u", source="Vortex", date_undetermined=True)] + \
          [ev("later", TODAY + timedelta(days=5), source="Vortex")]
    iss = V.crawl_date_mass(evs, TODAY)
    assert rules(iss) == ["crawl_date_mass"] and iss[0]["source"] == "Vortex" and iss[0]["n"] == 4


def test_crawl_date_mass_needs_min_and_majority_and_one_offs():
    few = [ev(f"t{i}", source="S") for i in range(3)]                      # 3 < MASS_MIN_ONE_OFFS
    half = [ev(f"h{i}", source="H") for i in range(2)] + \
           [ev(f"l{i}", TODAY + timedelta(days=i + 1), source="H") for i in range(2)]   # 50% is not > 50%
    runs = [ev(f"r{i}", source="R", kind="run", end_date=TODAY + timedelta(days=9)) for i in range(6)]
    media = [ev(f"m{i}", source="x (media)") for i in range(6)]
    assert V.crawl_date_mass(few + half + runs + media, TODAY) == []


def test_crawl_date_mass_per_row_crawl_day():
    old = TODAY - timedelta(days=3)
    evs = [ev(f"t{i}", old, source="S") for i in range(4)]
    assert V.crawl_date_mass(evs, [old] * 4)                   # each row's own crawl day
    assert V.crawl_date_mass(evs, [TODAY] * 4) == []
    assert V.crawl_date_mass(evs, [None] * 4) == []            # unknown crawl -> not judged


# ── grounding ────────────────────────────────────────────────────────────────

PAGE = """[C] The Little Match Girl | Thu 3 Dec - Sat 2 Jan 2027, Various Times -> /whats-on/match-girl/
[C] Carradine's Cockney Sing-a-Long | Mon 11 Jan 2027, 7pm -> /whats-on/sing/
[C] Paradise Lost | Tue 19 Jan 2027, 7pm -> /whats-on/paradise-lost/
""" + "filler line about the venue bar and cloakroom\n" * 30 + "[C] Wolf Country | Various Times -> /w/\n"


def test_title_grounding_scores():
    toks = set(V._toks(PAGE))
    assert V.title_grounding("The Little Match Girl", toks) == 1.0
    assert V.title_grounding("Carradine’s Cockney Sing-a-Long", toks) == 1.0     # curly quote, case
    assert V.title_grounding("Hamlet in Space", toks) == 0.0
    assert V.title_grounding("The", toks) is None                                 # nothing to judge


def test_date_near_title():
    assert V.date_near_title("Paradise Lost", "Tue 19 Jan 2027", PAGE) is True
    assert V.date_near_title("The Little Match Girl", "3rd December", PAGE) is True       # ordinal, month prefix
    assert V.date_near_title("Wolf Country", "Tue 19 Jan", PAGE) is False                # 1.4k chars away
    assert V.date_near_title("Wolf Country", "Various", PAGE) is None                    # no day/month atoms
    assert V.date_near_title("Nowhere Show", "19 Jan", PAGE) is None                      # title not on page


def test_date_near_title_any_of_repeated_title_lines():
    page = "".join(f"[C] Sunday Cabaret | Sun {d} Feb\n" for d in range(1, 29)) + "x\n" * 10 + \
           "".join(f"[C] Sunday Cabaret | Sun {d} Oct\n" for d in range(1, 29))
    assert V.date_near_title("Sunday Cabaret", "Sun 10 Oct", page) is True


def test_ground_drops_hallucinated_title_and_flags_far_date():
    evs = [ev("Paradise Lost", raw_date="Tue 19 Jan 2027", source="W"),
           ev("Hamlet in Space", raw_date="Tue 19 Jan 2027", source="W"),
           ev("Hamlet in Space", TODAY + timedelta(days=1), raw_date="Tue 19 Jan 2027", source="W"),
           ev("Wolf Country", raw_date="Tue 19 Jan", source="W")]
    kept, iss = V.ground(evs, PAGE)
    assert [e.title for e in kept] == ["Paradise Lost", "Wolf Country"]
    assert kept[1].flags == ["date_far_from_title"] and kept[0].flags == []
    assert rules(iss) == ["date_far_from_title", "ungrounded_title"]          # one issue per distinct title
    assert next(i for i in iss if i["rule"] == "ungrounded_title")["action"] == "drop"
    kept, iss = V.ground(evs, PAGE, drop=False)                                 # audit mode: report only
    assert len(kept) == 4 and kept[1].flags == ["ungrounded_title"]


def test_validate_events_grounds_only_llm_sources():
    evs = [ev("Hamlet in Space", source="LLM venue"), ev("Hamlet in Space", source="JSON-LD venue"),
           ev("late kids", source="JSON-LD venue", audience="kids", time="22:00")]
    out, iss = V.validate_events(evs, crawl_day=TODAY, texts={"LLM venue": PAGE})
    assert [(e.source, e.title) for e in out] == [("JSON-LD venue", "Hamlet in Space"), ("JSON-LD venue", "late kids")]
    assert rules(iss) == ["time_implausible", "ungrounded_title"]


def test_validate_crawl_uses_summary_llm_sources(monkeypatch):
    seen = {}
    monkeypatch.setattr(V, "llm_texts", lambda city, names, today, frs=None, **k: seen.update(names=sorted(names)) or {})
    V.validate_crawl("london", [ev("a")], {"A": {"source": "jsonld+llm", "events": 3},
                                           "B": {"source": "jsonld", "events": 2},
                                           "C": {"source": "llm", "events": 0}}, {}, TODAY)
    assert seen["names"] == ["A"]


# ── coverage: aggregator-only ────────────────────────────────────────────────

def cfg(name, **kw):
    return VenueConfig(name=name, url="https://x.test/" + name.replace(" ", ""), **kw)


CFGS = [cfg("Southbank Centre", disabled=True), cfg("Woolwich Works"), cfg("Barbican"),
        cfg("Barbican Family"), cfg("Lighthouse Poole"),
        cfg("Primary Times London", must_determine_venue=True)]


def test_aggregator_only_venues():
    evs = [ev("Elf Factory", source="Primary Times London", venue="Woolwich Works"),
           ev("Messiah", source="Primary Times London", venue="Southbank Centre: Royal Festival Hall"),
           ev("Messiah", source="silverspoon (media)", venue="The Southbank Centre", unconfirmed=True),
           ev("Panto", source="Primary Times London", venue="Barbican Centre"),
           ev("Kids Club", source="Barbican Family", venue="Barbican"),                 # own row -> covered
           ev("Gig", source="Primary Times London", venue="Lighthouse, Poole's Centre for the Arts")]
    iss = {i["venue"]: i for i in V.aggregator_only(evs, CFGS) if i["rule"] == "aggregator_only"}
    assert set(iss) == {"Woolwich Works", "Southbank Centre", "Lighthouse Poole"}
    assert iss["Southbank Centre"]["n"] == 2 and iss["Southbank Centre"]["detail"].startswith("disabled")
    assert iss["Woolwich Works"]["detail"].startswith("active")


def test_unconfigured_venue_listed_but_not_aggregator_or_city():
    evs = [ev(f"c{i}", source="Primary Times London", venue="The Conservatoire") for i in range(V.UNCONFIGURED_MIN)] + \
          [ev(f"p{i}", source="Primary Times London", venue="Primary Times London") for i in range(9)] + \
          [ev(f"l{i}", source="Primary Times London", venue="London") for i in range(9)] + \
          [ev(f"o{i}", source="Primary Times London", venue="Online") for i in range(9)] + \
          [ev(f"r{i}", source="Primary Times London", venue="Rare Hall") for i in range(2)]
    iss = [i for i in V.aggregator_only(evs, CFGS, "London") if i["rule"] == "unconfigured_venue"]
    assert [i["venue"] for i in iss] == ["The Conservatoire"]


# ── coverage: count drift ────────────────────────────────────────────────────

def erow(ts, venue, events, fetch="ok", time_fill=1.0):
    return {"ts": ts, "city": "london", "venue": venue, "tag": None, "fetch": fetch, "events": events,
            "fill": {"time": time_fill}}


def test_count_drift_regression_vs_daily_median():
    rows = [erow("2026-11-16T10:00", "V", 20), erow("2026-11-16T11:00", "V", 20), erow("2026-11-16T12:00", "V", 20),
            erow("2026-11-29T07:00", "V", 2), erow("2026-12-02T15:00", "V", 6)]
    assert V.count_drift("london", rows) == []         # one point per day: median(20, 2)=11, 6 >= 5.5
    rows[-2] = erow("2026-11-29T07:00", "V", 14)
    rows[-1] = erow("2026-12-02T15:00", "V", 5)
    iss = V.count_drift("london", rows)
    assert rules(iss) == ["regression"] and iss[0]["source"] == "V" and "median 17" in iss[0]["detail"]


def test_count_drift_needs_history_median_and_fresh_page():
    base = [erow("2026-11-16T10:00", "V", 10), erow("2026-11-29T07:00", "V", 12)]
    assert V.count_drift("london", base + [erow("2026-12-02T15:00", "V", 6)]) == []         # not < 50%
    assert V.count_drift("london", base[:1] + [erow("2026-12-02T15:00", "V", 0)]) == []     # one crawl day only
    small = [erow("2026-11-16T10:00", "V", 4), erow("2026-11-29T07:00", "V", 5), erow("2026-12-02T15:00", "V", 0)]
    assert V.count_drift("london", small) == []                                             # median < 6
    stale = base + [erow("2026-12-02T15:00", "V", 3, fetch="not_modified")]
    assert V.count_drift("london", stale) == []            # unchanged page: events expire naturally
    zero = base + [erow("2026-12-02T15:00", "V", 0, fetch="not_modified")]
    assert rules(V.count_drift("london", zero)) == ["regression"]
    failed = base + [erow("2026-12-02T15:00", "V", 0, fetch="error")]
    assert V.count_drift("london", failed) == []           # fetch failures are triage's job


def test_time_fill_drop():
    rows = [erow("2026-11-16T10:00", "V", 10), erow("2026-11-29T07:00", "V", 10, time_fill=0.9),
            erow("2026-12-02T15:00", "V", 10, time_fill=0.2)]
    assert rules(V.count_drift("london", rows)) == ["time_fill_drop"]


# ── reporting ────────────────────────────────────────────────────────────────

def test_rollup_and_summary_lines_priority():
    iss = V.plausibility([ev(f"k{i}", audience="kids", time="23:00", source="NMM") for i in range(3)])[1]
    iss += [V._issue("regression", "source", "Phoenix", n=0, detail="0 vs 16")]
    r = V.rollup(iss)
    assert [x["rule"] for x in r] == ["regression", "time_implausible"] and r[1]["n"] == 3
    lines = V.summary_lines(iss)
    assert lines[0].startswith("regression\tPhoenix\tn=0") and len(lines) == 2


def test_persist_keeps_last_crawls(tmp_path):
    p = tmp_path / "validation.jsonl"
    for k in range(4):
        V.persist("london", [V._issue("regression", "source", "V")] if k % 2 else [], path=p,
                  ts=f"2026-12-0{k + 1}T00:00:00+00:00", keep=2)
    V.persist("moscow", [], path=p, ts="2026-11-01T00:00:00+00:00", keep=2)
    rows = [json.loads(ln) for ln in p.read_text().splitlines()]
    assert sorted({(r["city"], r["ts"][:10]) for r in rows}) == [
        ("london", "2026-12-03"), ("london", "2026-12-04"), ("moscow", "2026-11-01")]
    assert any(r["rule"] == "regression" for r in rows) and any(r["rule"] is None for r in rows)


# ── integration: audit over a tiny events DB ─────────────────────────────────

@pytest.fixture
def db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.row_factory = sqlite3.Row
    monkeypatch.setattr(events_db, "_conn", c)
    monkeypatch.setattr(events_db, "_ready", False)
    monkeypatch.setattr(events_db, "_today", lambda city: TODAY)
    monkeypatch.setattr(events_db, "_switched_off_venues", lambda: set())
    return c


def test_audit_city_over_fake_db(db, tmp_path):
    later = TODAY + timedelta(days=10)
    crawl = [ev(f"Gig {i}", source="Vortex Test", date_undetermined=True) for i in range(5)] + \
            [ev("Paradise Lost", later, source="Wiltons Test", raw_date="Tue 19 Jan 2027"),
             ev("Hamlet in Space", later, source="Wiltons Test", raw_date="Tue 19 Jan 2027"),
             ev("Star Lab", later, source="NMM Test", audience="family", time="23:30"),
             ev("Elf Factory", later, source="Aggregator Test", venue="Woolwich Test Works")]
    events_db.save_crawl("london", crawl, {}, today=TODAY)
    db.execute("UPDATE crawls SET crawled_at=?", (f"{TODAY}T12:00:00+00:00",))
    ep = tmp_path / "eval.jsonl"
    ep.write_text("".join(json.dumps(r) + "\n" for r in [
        erow("2026-11-16T10:00", "Wiltons Test", 30), erow("2026-11-29T10:00", "Wiltons Test", 28),
        erow("2026-12-02T12:00", "Wiltons Test", 2)]))
    cfgs = [cfg("Vortex Test"), cfg("Wiltons Test"), cfg("NMM Test"), cfg("Woolwich Test Works"),
            cfg("Aggregator Test", must_determine_venue=True)]
    iss = V.audit_city("london", cfgs=cfgs, eval_path=ep, texts={"Wiltons Test": PAGE})
    got = {(i["rule"], i["source"] if i["level"] != "venue" else i["venue"]) for i in iss}
    assert got == {("crawl_date_mass", "Vortex Test"), ("ungrounded_title", "Wiltons Test"),
                   ("time_implausible", "NMM Test"), ("aggregator_only", "Woolwich Test Works"),
                   ("regression", "Wiltons Test")}
    assert all(i["action"] == "flag" for i in iss)                      # the audit never drops
    assert len(events_db.load_events("london").events) == len(crawl)    # and never writes


# ── triage sections (scripts/validate_venues.py) ─────────────────────────────

def test_triage_prints_coverage_and_validation_sections(monkeypatch, capsys):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import validate_venues as vv
    monkeypatch.setattr(vv, "triage_rows", lambda cn, probes=None, probe_only=False:
                        {"rows": [], "known": 0, "unfetched": 0, "invalid": [], "today": TODAY})
    iss = [V._issue("regression", "source", "Phoenix", n=0, detail="0 events vs median 16"),
           V._issue("aggregator_only", "venue", "Woolwich Works", venue="Woolwich Works", n=9, detail="active"),
           V._issue("crawl_date_mass", "source", "Vortex", n=11, detail="11/20")]
    monkeypatch.setattr(V, "audit_city", lambda cn, **k: iss)
    assert vv.run_triage("london", False, False) == 0          # exit code unchanged by these sections
    out = capsys.readouterr().out
    assert "## COVERAGE (2)" in out and "COVERAGE\tregression\tlondon\tPhoenix\tn=0" in out
    assert "COVERAGE\taggregator_only\tlondon\tWoolwich Works\tn=9" in out
    assert "## VALIDATION (1)" in out and "VALIDATION\tcrawl_date_mass\tlondon\tVortex" in out
    vv.run_triage("london", False, True)
    assert "rule: crawl_date_mass" in capsys.readouterr().out
    vv.run_triage("london", False, False, validate=False)
    assert "## COVERAGE" not in capsys.readouterr().out
