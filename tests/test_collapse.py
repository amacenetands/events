"""src/venues/collapse: per-venue `fix.collapse` rules and the strategy registry."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.config import CollapseRule, VenueConfig
from src.models import Event
from src.venues import collapse as C
from src.venues.collapse import COLLAPSERS, collapse_events, collapser
from src.venues.fixes import apply_fixes, apply_fixes_stored

D0 = date(2026, 12, 14)   # a Monday


def ev(title, n, time=None, kind="one_off", **kw):
    kw.setdefault("url", f"https://x.org/e/{n}")
    kw.setdefault("source", "V")
    return Event(title=title, venue="V", date=D0 + timedelta(days=n), time=time, kind=kind, **kw)


def ctx():
    return SimpleNamespace(stats={}, errors=[], today=D0)


def run_rules(events, *rules, **kw):
    c = ctx()
    return collapse_events(events, [CollapseRule(**r) for r in rules], c), c


def test_registry_builtins_and_plugin():
    assert {"run", "weekly", "auto"} <= set(COLLAPSERS)

    @collapser("first_only")
    def _first(group, rule):
        return group[0].model_copy(update={"title": "FIRST"})
    try:
        out, c = run_rules([ev("A", 0), ev("A", 1)], {"into": "first_only"})
        assert [e.title for e in out] == ["FIRST"] and c.stats["fix.collapsed"] == 2
        assert CollapseRule(into="first_only").into == "first_only"
    finally:
        COLLAPSERS.pop("first_only")


def test_run_strategy():
    evs = [ev("Bubble", n, time=t, price=p, description=d, url=f"https://x.org/b?date={n}")
           for n, t, p, d in ((0, "11:00", None, "short"), (1, "10:00", "£5", "a longer text"), (2, "11:00", "£9", None))]
    (m,), c = run_rules(evs, {"into": "run"})
    assert (m.kind, m.date, m.end_date) == ("run", D0, D0 + timedelta(days=2))
    assert (m.time, m.times_vary, m.price, m.description) == ("10:00", True, "£5", "a longer text")
    assert m.byday is None and m.sessions_known and not m.sold_out and m.exdates is None
    assert m.url == "https://x.org/b" and "collapsed:3" in m.flags


def test_run_byday_subset_and_sold_out():
    evs = [ev("Show", n, sold_out=True) for n in (0, 2, 4, 7, 9)]     # Mon Wed Fri Mon Wed
    (m,), _ = run_rules(evs, {"into": "run"})
    assert m.byday == [0, 2, 4] and m.sold_out
    evs[0] = ev("Show", 0, sold_out=False)
    (m,), _ = run_rules(evs, {"into": "run"})
    assert not m.sold_out
    (m,), _ = run_rules([ev("S", 0), ev("S", 2)], {"into": "run"})     # span < 7 days
    assert m.byday is None


def test_weekly_strategy_satisfies_series_contract():
    (m,), _ = run_rules([ev("Yoga", n, time="09:00") for n in (3, 10, 17, 24)], {"into": "weekly"})
    assert (m.kind, m.byday, m.date, m.end_date, m.recurrence) == ("recurring", [3], D0 + timedelta(days=3),
                                                                  D0 + timedelta(days=24), "Thursdays")
    assert not m.is_one_off and m.sessions_known


def test_auto_picks_weekly_or_run():
    (w,), _ = run_rules([ev("Y", n) for n in (0, 3, 7, 10)], {})            # Mon+Thu, weekly cadence
    assert w.kind == "recurring" and w.byday == [0, 3]
    (r,), _ = run_rules([ev("Y", n) for n in (0, 1, 2, 3)], {})             # daily
    assert r.kind == "run"
    (r,), _ = run_rules([ev("Y", n) for n in (0, 7, 21)], {})               # gap in cadence
    assert r.kind == "run"
    (r,), _ = run_rules([ev("Y", n) for n in (0, 2, 4)], {})                # three weekdays
    assert r.kind == "run"


def test_key_re_groups_title_variants_and_titles_merged():
    evs = [ev("Bubble Explorers - 10:30", 0), ev("Bubble Explorers (age 3-6)", 1), ev("Bubble Explorers", 2),
           ev("Other Show", 0)]
    out, _ = run_rules(evs, {"key_re": r"^(Bubble Explorers)", "into": "run"})
    assert sorted(e.title for e in out) == ["Bubble Explorers", "Other Show"]
    named = [ev("Talk: Rockets", 0), ev("Talk: Rockets", 1)]
    (m,), _ = run_rules(named, {"key_re": r"^Talk: (?P<key>.+)$", "title": "{key} (daily)", "into": "run"})
    assert m.title == "Rockets (daily)"


def test_title_re_scoping_leaves_others_untouched():
    evs = [ev("Bubble", 0), ev("Bubble", 1), ev("Dune", 0), ev("Dune", 1), ev("Solo", 0)]
    out, c = run_rules(evs, {"title_re": "^bubble", "into": "run"})
    assert [(e.title, e.kind) for e in out] == [("Bubble", "run"), ("Dune", "one_off"), ("Dune", "one_off"),
                                                 ("Solo", "one_off")]
    assert c.stats["fix.collapsed"] == 2


def test_min_dates_and_max_span_days():
    evs = [ev("A", 0), ev("A", 1)]
    assert len(run_rules(evs, {"min_dates": 3})[0]) == 2
    assert len(run_rules(evs, {"min_dates": 2})[0]) == 1
    far = [ev("B", 0), ev("B", 40)]
    assert len(run_rules(far, {"max_span_days": 30})[0]) == 2
    assert len(run_rules(far, {"max_span_days": 40})[0]) == 1
    same_day = [ev("C", 0, time="10:00"), ev("C", 0, time="14:00")]       # one date only
    assert len(run_rules(same_day, {})[0]) == 2


def test_first_rule_wins_and_claims():
    evs = [ev("Bubble", n) for n in (0, 1, 2)] + [ev("Dune", n) for n in (0, 7)]
    out, _ = run_rules(evs, {"title_re": "bubble", "into": "run"}, {"into": "weekly"})
    by = {e.title: e for e in out}
    assert by["Bubble"].kind == "run" and by["Dune"].kind == "recurring"
    # a claimed-but-too-small group is not passed on to a later rule
    out, _ = run_rules([ev("Bubble", 0), ev("Bubble", 1)], {"title_re": "bubble", "min_dates": 3}, {"into": "run"})
    assert len(out) == 2


def test_time_earliest_and_times_vary():
    (m,), _ = run_rules([ev("A", 0, time="15:00"), ev("A", 1, time="11:00"), ev("A", 2, time="15:00")], {"into": "run"})
    assert (m.time, m.times_vary) == ("11:00", True)
    (m,), _ = run_rules([ev("A", 0, time="11:00"), ev("A", 1, time="11:00")], {"into": "run"})
    assert (m.time, m.times_vary) == ("11:00", False)
    (m,), _ = run_rules([ev("A", 0), ev("A", 1)], {"into": "run"})
    assert (m.time, m.times_vary) == (None, False)


def test_only_instances_are_merged():
    runs = [ev("A", 0, kind="run", end_date=D0 + timedelta(days=5)), ev("A", 1, kind="run", end_date=D0 + timedelta(days=6))]
    series = [ev("A", 3, kind="recurring", byday=[3], end_date=D0 + timedelta(days=30))]
    tbc = [ev("A", 0, date_undetermined=True), ev("A", 1, date_undetermined=True)]
    one = ev("Lone", 0)
    evs = runs + series + tbc + [one]
    out, c = run_rules(evs, {"into": "run"})
    assert out == evs and c.stats == {}
    # an expanded recurring instance (no end, no byday) is merged like a one-off
    out, _ = run_rules([ev("A", 0, kind="recurring"), ev("A", 1, kind="recurring")], {})
    assert len(out) == 1


def test_order_and_merged_position():
    evs = [ev("X", 0), ev("A", 0), ev("B", 5), ev("A", 1)]
    out, _ = run_rules(evs, {"into": "run"})
    assert [e.title for e in out] == ["X", "A", "B"]


def test_apply_fixes_and_stored():
    cfg = VenueConfig(name="V", url="https://x.org/", fix={"collapse": [{"into": "run"}]})
    evs = [ev("Bubble", n) for n in range(3)] + [ev("Lone", 0)]
    c = ctx()
    out = apply_fixes(cfg, evs, c)
    assert [(e.title, e.kind) for e in out] == [("Bubble", "run"), ("Lone", "one_off")]
    assert c.stats["fix.collapsed"] == 3
    # stored rows (not from the latest crawl) get it too; fresh rows are left alone
    other = ev("Z", 0, source="Other")
    res = apply_fixes_stored([other, *evs], [cfg], D0)
    assert [(e.title, e.kind) for e in res] == [("Z", "one_off"), ("Bubble", "run"), ("Lone", "one_off")]
    res = apply_fixes_stored(evs, [cfg], D0, crawl_ids=["c1"] * 4, latest_crawl="c1")
    assert len(res) == 4


def test_tidy_collapse_series_unchanged():
    from src.tidy import collapse_series
    evs = [ev("Q", n, time="10:00") for n in (0, 1, 3)]
    (m,) = collapse_series(evs)
    assert (m.kind, m.date, m.end_date, m.byday, m.flags) == ("run", D0, D0 + timedelta(days=3), None, [])


def test_config_validation():
    with pytest.raises(ValidationError, match="unknown collapse strategy"):
        CollapseRule(into="nope")
    with pytest.raises(ValidationError, match="invalid regex"):
        CollapseRule(title_re="(")
    with pytest.raises(ValidationError, match="invalid regex"):
        CollapseRule(key_re="[")
    with pytest.raises(ValidationError, match="capture group"):
        CollapseRule(key_re="abc")
    with pytest.raises(ValidationError):
        CollapseRule(min_dates=1)
    with pytest.raises(ValidationError):
        CollapseRule(bogus=1)
    with pytest.raises(ValidationError, match="title template"):
        CollapseRule(title="{nope}")
    with pytest.raises(ValidationError):
        VenueConfig(name="V", url="https://x.org/", fix={"collapse": [{"into": "nope"}]})
