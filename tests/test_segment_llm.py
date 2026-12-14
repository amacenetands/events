"""Per-segment LLM path (extract.extract_segments_async / llm_source / adapter_source partial):
citation enforcement, per-segment cache reuse, partial adapter fallthrough, validate texts."""
import asyncio
import json
import re
import sqlite3
from datetime import date

import pytest

import src.extract as ex
from src import store
from src.config import VenueConfig, get_city
from src.fetch.types import FetchResult, FetchStatus
from src.sources import llm_source
from src.sources.adapter_source import AdapterSource
from src.sources.base import SourceCtx
from src.sources.segment import Segment, seg_id

TODAY = date(2026, 11, 15)
CFG = VenueConfig(name="Seg Venue", url="https://seg.example/whats-on/", category_hint="concert")


def _card(title, when, href):
    return (f'<li class="event-item"><h3>{title}</h3><p class="d">{when}</p>'
            f'<p>An evening of music for everyone.</p><a href="{href}">More</a></li>')


PAGE = ("<html><body><main><ul class='events'>"
        + _card("Winter Jazz Night", "Fri 21 Nov 2026", "/e/jazz")
        + _card("Pottery Workshop", "Sat 22 Nov 2026", "/e/pottery")
        + _card("Toddler Tales", "Sun 23 Nov 2026", "/e/tales")
        + "</ul></main></body></html>")


@pytest.fixture
def db(monkeypatch):
    """In-memory extractions table behind store._conn (segment cache)."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(store._SCHEMA)
    monkeypatch.setattr(store, "_conn", conn)
    return conn


@pytest.fixture
def fake(monkeypatch, db):
    """Fake LLM answering each block with an event citing it (title/date copied from the block);
    `state["reply"]` (callable prompt -> str) overrides."""
    state = {"calls": []}

    def default(prompt):
        evs = []
        for tag, body in re.findall(r"\[(S\d+)\]\n([^\n]+)", prompt):
            parts = body.split(" | ")
            evs.append({"seg": tag, "title": parts[0], "date_text": parts[1], "url": None})
        return json.dumps({"events": evs})

    async def run_llm(prompt, backend=None, timeout=0, retries=0):
        state["calls"].append(prompt)
        return (state.get("reply") or default)(prompt)

    monkeypatch.setattr(ex, "run_llm", run_llm)
    monkeypatch.setattr(ex, "current_model_label", lambda: "haiku")
    monkeypatch.setattr(ex.timing, "log_runtime", lambda **k: None)
    monkeypatch.setattr(llm_source, "SEGMENT_MODE", "auto")
    llm_source.PAGE_TEXTS.clear()
    return state


def _ctx(**kw):
    return SourceCtx(http=None, today=TODAY, window_days=90, city=get_city("london"), **kw)


def _fr(body=PAGE, url=CFG.url):
    return FetchResult(FetchStatus.OK, body=body, url=url, content_type="text/html")


def _run(cfg=CFG, body=PAGE, ctx=None):
    ctx = ctx or _ctx()
    return asyncio.run(llm_source.LlmSource().records(cfg, _fr(body, cfg.url), ctx)), ctx


def test_segment_path_one_event_per_card_with_card_links(fake):
    raws, ctx = _run()
    assert [(r.title, r.date_text) for r in raws] == [("Winter Jazz Night", "Fri 21 Nov 2026"),
                                                      ("Pottery Workshop", "Sat 22 Nov 2026"),
                                                      ("Toddler Tales", "Sun 23 Nov 2026")]
    assert [r.url for r in raws] == ["https://seg.example/e/jazz", "https://seg.example/e/pottery",
                                     "https://seg.example/e/tales"]      # null url -> the card's link
    assert len(fake["calls"]) == 1 and "[S1]" in fake["calls"][0] and "[S3]" in fake["calls"][0]
    assert ctx.stats["llm.segment_path"] == 1
    # the text the model saw is exposed for validate.py grounding
    seen = ctx.page_text[CFG.name]
    assert seen == llm_source.PAGE_TEXTS[CFG.name][1] and "Toddler Tales" in seen and "[S1]" not in seen


def test_citations_enforced(fake):
    fake["reply"] = lambda p: json.dumps({"events": [
        {"seg": "S1", "title": "Winter Jazz Night", "date_text": "Fri 21 Nov 2026"},
        {"seg": "S9", "title": "Pottery Workshop", "date_text": "Sat 22 Nov 2026"},      # unknown block
        {"title": "Toddler Tales", "date_text": "Sun 23 Nov 2026"},                        # no citation
        {"seg": "[S2]", "title": "Toddler Tales", "date_text": "Sun 23 Nov 2026"},         # title from S3
        {"seg": 3, "title": "Toddler Tales", "date_text": "Sat 22 Nov 2026"},              # date from S2
        {"seg": "s3", "title": "Toddler Tales", "date_text": "Sun 23 Nov 2026", "url": "/e/jazz"},  # foreign link
    ]})
    raws, ctx = _run()
    assert [(r.title, r.date_text, r.url) for r in raws] == [
        ("Winter Jazz Night", "Fri 21 Nov 2026", "https://seg.example/e/jazz"),
        ("Toddler Tales", "Sun 23 Nov 2026", "https://seg.example/e/tales")]
    assert ctx.stats["llm.seg_unknown"] == 2
    assert ctx.stats["llm.seg_ungrounded_title"] == 1 and ctx.stats["llm.seg_foreign_date"] == 1


def test_segment_cache_reused_and_only_changed_cards_resent(fake):
    _run()
    assert len(fake["calls"]) == 1
    raws, ctx = _run()                                   # unchanged page: all cards cached
    assert len(fake["calls"]) == 1 and len(raws) == 3 and ctx.stats["llm.seg_cache_hits"] == 3
    page2 = PAGE.replace(_card("Toddler Tales", "Sun 23 Nov 2026", "/e/tales"),
                         _card("Toddler Tales", "Sun 30 Nov 2026", "/e/tales"))
    raws, ctx = _run(body=page2)                         # one card changed: only it is sent
    assert len(fake["calls"]) == 2 and fake["calls"][1].count("\n[S") == 1 and "30 Nov" in fake["calls"][1]
    assert sorted(r.date_text for r in raws) == ["Fri 21 Nov 2026", "Sat 22 Nov 2026", "Sun 30 Nov 2026"]
    raws, ctx = _run(ctx=_ctx(force_parse=True))         # force_parse bypasses the cache read
    assert len(fake["calls"]) == 3


def test_prompt_or_header_change_busts_segment_cache(fake):
    seg = Segment(seg_id("x | 1 Dec", ""), "x | 1 Dec")
    site = {"name": "V", "url": "u", "category_hint": "concert", "hint": ""}
    k = ex.seg_cache_key(seg, site)
    assert k != ex.seg_cache_key(seg, {**site, "hint": "new hint"})
    assert k != ex.seg_cache_key(seg, {**site, "cache_version": 2})
    assert k == ex.seg_cache_key(seg, dict(site))


def test_failed_batch_is_error_not_cached(fake):
    fake["reply"] = lambda p: "Sorry, no."
    raws, ctx = _run()
    assert raws == [] and any("segments 1/1 failed" in e for e in ctx.errors)
    assert store.segment_cache_get(CFG.name, ["anything"]) == {}
    fake["reply"] = None
    raws, _ = _run()
    assert len(raws) == 3


def test_mode_off_and_no_grid_use_whole_page(fake, monkeypatch):
    monkeypatch.setattr(ex, "get_cached_parse", lambda *a, **k: None)
    monkeypatch.setattr(ex, "save_extraction", lambda *a, **k: None)
    fake["reply"] = lambda p: json.dumps({"Seg Venue": [{"title": "Winter Jazz Night", "date_text": "Fri 21 Nov 2026"}]})
    off = CFG.model_copy(update={"adapter": {"kind": "auto", "segment": False}})
    raws, ctx = _run(cfg=off)
    assert "llm.segment_path" not in ctx.stats and "[S1]" not in fake["calls"][-1] and len(raws) == 1
    flat = "<html><body><main><p>Winter Jazz Night, Fri 21 Nov 2026 at 8pm. Book now.</p></main></body></html>"
    raws, ctx = _run(body=flat)
    assert "llm.segment_path" not in ctx.stats and ctx.page_text[CFG.name].startswith("Winter Jazz")


def test_split_reply_shapes():
    segs = [Segment("a", "Alpha | 1 Dec"), Segment("b", "Beta | 2 Dec")]
    tagged = [("S1", segs[0]), ("S2", segs[1])]
    for parsed in ([{"seg": "S2", "title": "Beta", "date_text": "2 Dec"}],
                   {"Venue": [{"segment": "2", "title": "Beta", "date_text": "2 Dec"}]},
                   {"events": [{"block": "[S2]", "title": "Beta", "date_text": "2 Dec"}]}):
        got = ex.split_reply(parsed, tagged)
        assert got == {"a": [], "b": [{"title": "Beta", "date_text": "2 Dec"}]}


def test_seg_batches_respect_budget():
    segs = [Segment(str(i), "x" * 1000) for i in range(10)]
    assert [len(b) for b in ex.seg_batches(segs, budget=3500, cap=15)] == [3, 3, 3, 1]
    assert [len(b) for b in ex.seg_batches(segs, budget=10**6, cap=4)] == [4, 4, 2]


# ── partial adapters ─────────────────────────────────────────────────────────

ADAPTER = {"kind": "cards", "card": "li.event-item", "title": "h3", "date": "p.d", "link": "a"}


def _partial_page(n_dated, n_undated):
    cards = [_card(f"Dated Show {i}", f"{20 + i} Nov 2026", f"/e/d{i}") for i in range(n_dated)]
    cards += [f'<li class="event-item"><h3>Open Show {i}</h3><p class="d">Selected dates</p>'
              f'<p>Tuesdays and Thursdays 10:30 from 1 Dec 2026</p><a href="/e/u{i}">More</a></li>'
              for i in range(n_undated)]
    return "<html><body><main><ul>" + "".join(cards) + "</ul></main></body></html>"


def _adapter_run(cfg, body):
    ctx = _ctx()
    return asyncio.run(AdapterSource().records(cfg, _fr(body, cfg.url), ctx)), ctx


def test_partial_adapter_sends_only_undated_cards(fake):
    fake["reply"] = lambda p: json.dumps({"events": [
        {"seg": t, "title": f"Open Show {i}", "date_text": None, "recurrence_text": "Tuesdays and Thursdays"}
        for i, t in enumerate(re.findall(r"\n\[(S\d+)\]\n", p))]})
    cfg = CFG.model_copy(update={"adapter": ADAPTER})
    raws, ctx = _adapter_run(cfg, _partial_page(2, 2))            # 50% dated: was all-or-nothing -> []
    assert sorted(r.title for r in raws) == ["Dated Show 0", "Dated Show 1", "Open Show 0", "Open Show 1"]
    assert len(fake["calls"]) == 1 and "Dated Show" not in fake["calls"][0]
    assert fake["calls"][0].count("\n[S") == 2
    assert {r.source_kind for r in raws} == {"adapter:cards", "llm"}
    assert ctx.stats["adapter.partial_cards"] == 2
    assert {r.url for r in raws if r.title.startswith("Open")} == {"https://seg.example/e/u0",
                                                                    "https://seg.example/e/u1"}


def test_partial_off_restores_all_or_nothing(fake):
    cfg = CFG.model_copy(update={"adapter": {**ADAPTER, "partial": False}})
    raws, ctx = _adapter_run(cfg, _partial_page(2, 2))
    assert raws == [] and ctx.stats["adapter.unparsed_venues"] == 1 and not fake["calls"]


def test_trusted_adapter_drops_undated_unless_partial_all(fake):
    cfg = CFG.model_copy(update={"adapter": ADAPTER})
    raws, ctx = _adapter_run(cfg, _partial_page(9, 1))           # 90% dated: trusted as before
    assert len(raws) == 9 and ctx.stats["adapter.undated"] == 1 and not fake["calls"]
    cfg = CFG.model_copy(update={"adapter": {**ADAPTER, "partial": "all"}})
    raws, ctx = _adapter_run(cfg, _partial_page(9, 1))
    assert len(fake["calls"]) == 1 and fake["calls"][0].count("\n[S") == 1


# ── validate: grounding reads every page the LLM saw ─────────────────────────

def test_llm_texts_unions_entry_and_discovered_pages(monkeypatch):
    from src import validate
    venue = VenueConfig(name="Multi Venue", url="https://m.example/")
    monkeypatch.setattr("src.config.load_venues", lambda *a, **k: [venue])
    monkeypatch.setattr(llm_source, "PAGE_TEXTS", {
        "Multi Venue": (TODAY, "Entry Show | 1 Dec"),
        "Multi Venue ‹p2›": (TODAY, "Second Page Show | 2 Dec"),
        "Multi Venue ‹p3›": (date(2026, 1, 1), "Stale Show | 3 Dec"),
        "Other ‹p2›": (TODAY, "Other Show"),
    })
    texts = validate.llm_texts("london", ["Multi Venue"], TODAY)
    assert texts["Multi Venue"] == "Entry Show | 1 Dec\nSecond Page Show | 2 Dec"


def test_empty_segment_path_falls_back_to_whole_page(fake, monkeypatch):
    monkeypatch.setattr(ex, "get_cached_parse", lambda *a, **k: None)
    monkeypatch.setattr(ex, "save_extraction", lambda *a, **k: None)
    whole = json.dumps({"Seg Venue": [{"title": "Winter Jazz Night", "date_text": "Fri 21 Nov 2026"}]})
    fake["reply"] = lambda p: json.dumps({"events": []}) if "\n[S1]\n" in p else whole
    raws, ctx = _run()
    assert [r.title for r in raws] == ["Winter Jazz Night"] and len(fake["calls"]) == 2
    assert ctx.stats["llm.segment_empty"] == 1 and "llm.segment_path" not in ctx.stats


def test_garbled_reply_splits_the_batch(fake):
    calls = {"n": 0}

    def reply(p):
        calls["n"] += 1
        if p.count("\n[S") > 1:
            return '{"events": [{"seg": "S1", "title": "Winter «Jazz" Night"}'      # broken JSON
        tag, body = re.findall(r"\[(S\d+)\]\n([^\n]+)", p)[0]
        parts = body.split(" | ")
        return json.dumps({"events": [{"seg": tag, "title": parts[0], "date_text": parts[1]}]})
    fake["reply"] = reply
    raws, ctx = _run()
    assert sorted(r.title for r in raws) == ["Pottery Workshop", "Toddler Tales", "Winter Jazz Night"]
    assert ctx.stats["llm.seg_split"] == 2 and not ctx.errors


def test_segment_field_on_venue_config(fake):
    from src.sources.llm_source import segment_mode
    assert segment_mode(CFG.model_copy(update={"segment": False})) == "off"
    assert segment_mode(CFG.model_copy(update={"segment": True})) == "on"
    # the venue field beats the legacy adapter-dict spelling
    both = CFG.model_copy(update={"segment": True, "adapter": {"kind": "auto", "segment": False}})
    assert segment_mode(both) == "on"


def test_day_block_link_follows_the_event_title():
    """A day block listing several films links each event to its own film, not the first one's."""
    from src.sources.llm_source import _seg_url
    from src.sources.segment import _anchors
    from bs4 import BeautifulSoup
    el = BeautifulSoup('<section><a href="/film/rc/">The Railway Children</a> 11:00 '
                       '<a href="/film/hated/">We, The Hated + Q&A 15</a> 14:00 '
                       '<a href="/film/club/">Club Kid Mixer</a> 17:00</section>', "html.parser").section
    seg = Segment("x", "Sunday 10 January | ...", "/film/rc/", anchors=_anchors(el))
    assert len(seg.anchors) == 3
    base = "https://x.test/"
    assert _seg_url(None, seg, base, "We, The Hated + Q&A") == "https://x.test/film/hated/"
    assert _seg_url("/film/rc/", seg, base, "Club Kid Mixer") == "https://x.test/film/club/"
    assert _seg_url(None, seg, base, "Totally Different Name") is None      # no first-film fallback
    one = BeautifulSoup('<div><a href="/e/a">Title</a> <a href="/e/a#x">Book</a></div>', "html.parser").div
    assert _anchors(one) == []      # one page: the card's link stands
