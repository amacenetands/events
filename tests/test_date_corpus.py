"""Date-phrase corpus (pipeline v4 §2.7): golden regression, grammar-fix families, LLM fallback."""
import datetime as dt
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import date_corpus as dc  # noqa: E402
from src.normalize import date_llm  # noqa: E402
from src.normalize.dates import parse_date_text  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "date_phrases"
D = dt.date


# ── golden: every harvested phrase parses exactly as snapshotted ─────────────

@pytest.mark.skipif(not (FIX / "golden.jsonl").exists(), reason="no golden snapshot")
def test_corpus_matches_golden():
    rows = dc.load_corpus()
    assert len(rows) > 5000
    changed = dc.diff(rows)
    msg = "\n".join(f"{r['phrase']!r} @{r['today']}: {old} -> {new}" for r, old, new in changed[:20])
    assert not changed, f"{len(changed)} corpus phrases parse differently (review, then " \
                        f"`scripts/date_corpus.py snapshot`):\n{msg}"


def test_corpus_parse_rate():
    rows = [r for r in dc.load_corpus() if r["field"] == "date"]
    cats = [dc.categorise(r)[0] for r in rows]
    assert cats.count("unparsed") / len(rows) < 0.005


# ── fix families ──────────────────────────────────────────────────────────────

def _cases():
    data = yaml.safe_load((FIX / "fixes.yaml").read_text())
    return [pytest.param(fam, c, id=f"{fam}:{c['phrase']}") for fam, cs in data.items() for c in cs]


@pytest.mark.parametrize("fam,c", _cases())
def test_fix_family(fam, c):
    s = parse_date_text(c["phrase"], c["today"], lang=c.get("lang", "en"), end_text=c.get("end_text", ""))
    if c.get("none"):
        assert s is None
        return
    assert s is not None
    assert s.kind == c["kind"]
    for k in ("start", "end"):
        if k in c:
            assert getattr(s, k) == c[k], k
    if "byday" in c:
        assert sorted(s.byday or ()) == c["byday"]
    if "times" in c:
        assert list(s.times) == c["times"]
    assert s.inconsistent == c.get("inconsistent", False)


def test_shape_clusters():
    assert dc.shape("Thursday 20th Nov") == "WD Dth MON"
    assert dc.shape("07 сентября, Суббота") == "D MON, WD"
    assert dc.shape("1 Aug – 31 Aug, 2018") == "D MON – D MON, YYYY"


def test_categorise_explicit_past_is_not_suspicious():
    r = dict(field="date", phrase="1 Aug – 31 Aug, 2018", end="", recur="", city="london", lang="en",
             tz="Europe/London", order="dmy", today="2026-11-29")
    assert dc.categorise(r)[0] == "ok_explicit_past"
    r.update(phrase="Live in Conversation across the UK")
    assert dc.categorise(r)[0] == "nodate"
    r.update(phrase="Sunday 22")
    assert dc.categorise(r)[0] == "unparsed"


# ── LLM fallback ─────────────────────────────────────────────────────────────

T = D(2026, 12, 13)


def test_validate_accepts_grounded_answer():
    r = date_llm.validate({"start": "2027-08-22", "end": None, "times": ["19:30"], "kind": "one_off",
                           "matched_substring": "Sunday 22"}, "Sunday 22, 7.30pm", D(2026, 11, 18))
    assert r and r.start == D(2027, 8, 22) and r.times == ("19:30",) and r.end is None
    s = date_llm.to_spec(r, "Sunday 22, 7.30pm")
    assert s.kind == "one_off" and s.span == (0, 9) and s.sessions_known


@pytest.mark.parametrize("obj", [
    None,
    {"start": "2027-08-22", "kind": "one_off", "matched_substring": "Monday 22"},          # not in phrase
    {"start": "2029-12-22", "kind": "one_off", "matched_substring": "Sunday 22"},          # > 18 months ahead
    {"start": "2024-12-22", "kind": "one_off", "matched_substring": "Sunday 22"},          # long past
    {"start": "2027-08-22", "end": "2026-12-01", "kind": "run", "matched_substring": "Sunday 22"},
    {"start": "2027-08-22", "kind": "weekly", "matched_substring": "Sunday 22"},
    {"start": "22/12/2026", "kind": "one_off", "matched_substring": "Sunday 22"},
    {"start": "2027-08-22", "kind": "one_off", "times": ["7.30pm"], "matched_substring": "Sunday 22"},
    {"kind": "recurring", "matched_substring": "Sunday 22"},                                # no days, no start
    {"start": "2026-12-23", "kind": "one_off", "matched_substring": "Sunday 22"},          # a Wednesday
    {"start": "2026-12-22", "kind": "one_off", "matched_substring": "22"},                 # bare day number
    {"start": "2026-12-20", "kind": "one_off", "matched_substring": "Sunday"},             # bare weekday
])
def test_validate_rejects(obj):
    assert date_llm.validate(obj, "Sunday 22, 7.30pm", T) is None


def test_validate_recurring_weekdays():
    r = date_llm.validate({"kind": "recurring", "weekdays": ["Tue", "Thursday"], "start": None, "end": None,
                           "matched_substring": "вторникам и четвергам"}, "по вторникам и четвергам", T)
    assert r and r.byday == frozenset({1, 3})
    s = date_llm.to_spec(r, "по вторникам и четвергам")
    assert s.kind == "recurring" and not s.start_known


def test_parse_answer_tolerates_prose_and_order():
    ans = 'Here: [{"i": 1, "kind": "one_off"}, null, {"i": 0, "kind": "run"}] done'
    out = date_llm._parse_answer(ans, 2)
    assert out[0]["kind"] == "run" and out[1]["kind"] == "one_off"
    assert date_llm._parse_answer("no json", 2) == [None, None]


def test_cache_period_relative_per_day():
    assert date_llm._key("Sunday 22", T, "en")[1].endswith("2026-12")
    assert date_llm._key("Начнется завтра", T, "ru")[1].endswith("2026-12-13")


def test_fallback_off_records_unparsed(monkeypatch):
    monkeypatch.delenv("DATE_LLM_FALLBACK", raising=False)
    called = []
    monkeypatch.setattr(date_llm, "cache_get", lambda *a: called.append(a))
    date_llm.reset_unparsed()
    assert date_llm.fallback_specs("Sunday 22", T, venue="Дом Наркомфина", city="moscow") == []
    date_llm.fallback_specs("Sunday 22", T, venue="X", city="moscow")
    date_llm.fallback_specs("Live in Conversation", T, venue="X", city="london")    # not date-ish
    assert not called
    assert date_llm.unparsed_phrases(reset=True) == [
        dict(phrase="Sunday 22", city="moscow", venue="Дом Наркомфина", count=2, llm_resolved=False)]
    assert date_llm.unparsed_phrases() == []


def test_fallback_on_uses_cache(monkeypatch):
    monkeypatch.setenv("DATE_LLM_FALLBACK", "1")
    ans = {"start": "2027-08-22", "end": None, "times": [], "kind": "one_off", "matched_substring": "Sunday 22"}
    monkeypatch.setattr(date_llm, "cache_get", lambda *a: ans)
    date_llm.reset_unparsed()
    specs = date_llm.fallback_specs("Sunday 22", T, tz="Europe/Moscow", lang="en", city="moscow")
    assert [(s.kind, s.start) for s in specs] == [("one_off", D(2027, 8, 22))]
    assert date_llm.unparsed_phrases(reset=True)[0]["llm_resolved"] is True


def test_fallback_on_calls_llm_and_caches(monkeypatch):
    monkeypatch.setenv("DATE_LLM_FALLBACK", "1")
    store: dict = {}
    monkeypatch.setattr(date_llm, "cache_get", lambda p, t, l: store.get(p, date_llm._MISS))
    monkeypatch.setattr(date_llm, "cache_put", lambda p, t, l, o, m: store.__setitem__(p, o))

    async def fake(prompt, **kw):
        assert "Sunday 22" in prompt and "2026-12-13" in prompt
        return json.dumps([{"i": 0, "start": "2027-08-22", "end": None, "times": ["19:00"], "kind": "one_off",
                            "matched_substring": "Sunday 22"}])
    import src.llm
    monkeypatch.setattr(src.llm, "run_llm", fake)
    specs = date_llm.fallback_specs("Sunday 22", T, lang="en")
    assert specs and specs[0].times == ("19:00",)
    assert store["Sunday 22"]["start"] == "2027-08-22"
    date_llm.reset_unparsed()


def test_build_hook(monkeypatch):
    """build._specs: grammar first; an unparsed phrase goes through fallback_specs."""
    from types import SimpleNamespace
    from src.models import RawEvent
    from src.sources import build
    seen = []

    def fake(text, today, **kw):
        seen.append((text, kw["venue"], kw["city"]))
        return []
    monkeypatch.setattr(date_llm, "fallback_specs", fake)
    cfg = SimpleNamespace(name="V", fix=SimpleNamespace(date_order="dmy"))
    ctx = SimpleNamespace(today=T, city=SimpleNamespace(lang="en", tz="Europe/London", name="london"))
    assert build._specs(RawEvent(title="a", date_text="Sat 19 Dec"), cfg, ctx)
    assert build._specs(RawEvent(title="a", date_text="Sunday 22"), cfg, ctx) == []
    assert build._specs(RawEvent(title="a"), cfg, ctx) == []
    assert seen == [("Sunday 22", "V", "london")]
