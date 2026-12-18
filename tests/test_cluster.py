"""src/cluster.py: observations → clusters (pipeline v4 §2.5, step 5). Real registry files, no network."""
import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from src import cluster as C
from src import tidy as T
from src.models import Event

D = date(2026, 12, 20)
FIX = Path(__file__).parent / "fixtures"


def ev(title, source, venue=None, d=D, time=None, url=None, **kw):
    return Event(title=title, venue=venue if venue is not None else source, date=d, time=time, source=source,
                 url=url or f"https://x.test/{abs(hash((title, source, time, str(d))))}", **kw)


def merged(*rows, **kw) -> list[Event]:
    return C.resolve_events(list(rows), **kw)[0]


# ── keys + text ──────────────────────────────────────────────────────────────

def test_title_sim_rules():
    assert C.title_sim("Peter Pan", "Peter  pan!")[1] == "exact"
    assert C.title_sim("Pirate Snow Ball", "Big Fish Little Fish pirate snowball family rave")[1] == "squash"
    assert C.title_sim("Noa Wildschut & Elisabeth Brauss",
                       "Dutch Masters: Noa Wildschut and Elisabeth Brauss")[1] == "squash"
    assert C.title_sim("Elisabeth Brauss & Noa Wildschut",
                       "Dutch Masters: Noa Wildschut and Elisabeth Brauss")[1] == "subset"
    s, rule = C.title_sim("Tour", "Tour of Whale Gallery")
    assert s < 0.5


def test_canon_url_and_ticket_ids():
    assert C.canon_url("https://www.lwtheatres.co.uk/whats-on/x/?aw_affid=1&utm_source=y") == \
        "lwtheatres.co.uk/whats-on/x?aw_affid=1"
    assert C.canon_url("https://www.v.org/") == ""
    assert C.ticket_ids("https://www.eventbrite.co.uk/e/carols-tickets-123456789012") == {"eventbrite:123456789012"}
    assert C.ticket_ids("https://ab.ticketsolve.com/ticketbooth/shows/873654") == {"ticketsolve:ab:873654"}
    assert C.ticket_ids("https://dice.fm/event/xk2p9-jazzbois-12th-mar") == {"dice:xk2p9"}


def test_listing_url_is_no_key():
    rows = [ev(f"Show {i}", "V", url="https://v.org/whats-on") for i in range(3)]
    assert C.listing_urls(rows) == {"v.org/whats-on"}
    assert all(o.url_key == "" for o in C.observe(rows))


def test_source_kind_tiers():
    k = lambda e: C.observe([e])[0].kind  # noqa: E731
    assert k(ev("X", "londonist (media)", venue="Little Angel Theatre", unconfirmed=True)) == "media"
    assert k(ev("X", "Primary Times London", venue="Polka Theatre")) == "aggregator"
    assert k(ev("X", "Big Fish Little Fish", venue="London Museum Docklands")) == "organiser"
    assert k(ev("X", "Bournemouth Council What's On")) == "council"
    assert k(ev("X", "Polka Theatre")) == "venue"
    assert k(ev("X", "Barbican", venue="LSO St Luke's")) == "organiser"     # a venue site listing elsewhere


# ── matching ─────────────────────────────────────────────────────────────────

def test_bflf_pirate_snow_ball_merges_and_keeps_museum():
    org = ev("Pirate Snow Ball", "Big Fish Little Fish", venue="Museum of London Docklands", time="14:00")
    ven = ev("Big Fish Little Fish pirate snowball family rave", "London Museum Docklands")
    out = merged(org, ven)
    assert len(out) == 1 and out[0].source == "London Museum Docklands" and out[0].time == "14:00"
    assert [a["source"] for a in out[0].also_in] == ["Big Fish Little Fish"]


def test_smithfield_is_not_docklands():
    a = ev("Pirate Snow Ball", "Big Fish Little Fish", venue="London Museum", time="14:00")
    b = ev("Big Fish Little Fish pirate snowball family rave", "London Museum Docklands", time="14:00")
    assert len(merged(a, b)) == 2


def test_young_va_is_not_va_for_generic_titles():
    a = ev("Sensory Play", "Young V&A", time="10:30")
    b = ev("Sensory Play", "V&A", time="10:30")
    assert len(merged(a, b, common={"sensory", "play"})) == 2


def test_matinee_and_evening_are_different_occurrences():
    a = ev("Nutcracker", "London Coliseum", time="13:00")
    b = ev("Nutcracker", "Primary Times London", venue="London Coliseum", time="19:00")
    assert len(merged(a, b)) == 2


def test_untimed_attaches_to_one_session_only():
    s1 = ev("The Snowman in Concert", "Cadogan Hall", time="13:30")
    s2 = ev("The Snowman in Concert", "Cadogan Hall", time="16:30")
    agg = ev("The Snowman in Concert", "Primary Times London", venue="Cadogan Hall", price="£20")
    out = merged(s1, s2, agg)
    assert sorted(e.time for e in out) == ["13:30", "16:30"]
    assert sum(bool(e.also_in) for e in out) == 1 and any(e.price == "£20" for e in out)


def test_half_moon_sessions_never_collapse():
    rows = [ev("The Snow Queen of Spitsbergen", "Half Moon Theatre", time=t) for t in ("11:00", "15:00")]
    rows.append(ev("The Snow Queen of Spitsbergen", "Primary Times London", venue="Half Moon Theatre"))
    rows.append(ev("The Snow Queen of Spitsbergen", "Kidrated Weekend Roundup", venue="Half Moon Theatre"))
    out = merged(*rows)
    assert sorted(e.time for e in out if e.source == "Half Moon Theatre") == ["11:00", "15:00"]
    assert len(out) == 2


def test_cannot_link_same_source():
    a = ev("Carols", "St Martin-in-the-Fields", time="19:30", url="https://smitf.org/carols")
    b = ev("Carols", "St Martin-in-the-Fields", time="19:30", url="https://smitf.org/carols-2")
    obs = C.observe([a, b])
    assert C.score_pair(obs[0], obs[1]) is None


def test_run_absorbed_into_own_instance_and_instance_into_run():
    run = ev("Festive Family Carols", "Primary Times London", venue="St Martin In The Fields", kind="run",
             end_date=date(2026, 12, 30))
    inst = ev("Festive Family Carols", "St Martin-in-the-Fields", d=date(2026, 12, 23), time="11:00")
    inst2 = ev("Festive Family Carols", "St Martin-in-the-Fields", d=date(2026, 12, 24), time="11:00",
               url="https://smitf.org/ffc-24")
    out = merged(run, inst, inst2)
    assert len(out) == 2 and {e.source for e in out} == {"St Martin-in-the-Fields"}
    own_run = ev("Huddle", "Unicorn Theatre", kind="run", end_date=date(2027, 1, 3))
    agg_one = ev("Huddle", "Primary Times London", venue="Unicorn Theatre", d=date(2026, 12, 27), time="14:00")
    out = merged(own_run, agg_one)
    assert len(out) == 1 and out[0].kind == "run" and out[0].source == "Unicorn Theatre"


def test_box_office_name_on_partner_hall_concert():
    a = ev("Noa Wildschut & Elisabeth Brauss", "Barbican", url="https://www.barbican.org.uk/whats-on",
           time="12:30", price="£15")
    b = ev("Dutch Masters: Noa Wildschut and Elisabeth Brauss", "LSO St Luke's",
           url="https://www.lso.co.uk/whats-on/dutch-masters/", time="12:30")
    out = merged(a, b, listing={"barbican.org.uk/whats-on"})
    assert len(out) == 1 and out[0].source == "LSO St Luke's" and out[0].price == "£15"


def test_nt_live_screening_is_not_the_play():
    a = ev("Hay Fever", "Kiln Theatre", time="19:00", category="theatre")
    b = ev("National Theatre Live: Hay Fever", "Phoenix Cinema", time="19:00", category="film")
    assert len(merged(a, b)) == 2


def test_cross_listed_exhibition_merges_on_shared_url():
    u = "https://www.tate.org.uk/whats-on/tate-modern/frida"
    a = ev("Frida: The Making of an Icon", "Tate Modern", kind="run", end_date=date(2027, 1, 3), url=u)
    b = ev("Frida: The Making of an Icon", "Tate Britain", kind="run", end_date=date(2027, 1, 3), url=u)
    assert len(merged(a, b)) == 1


# ── representative ───────────────────────────────────────────────────────────

def test_representative_fields_and_provenance():
    own = ev("Billy the Kid family concert", "Blackheath Halls", time="16:30",
             url="https://www.blackheathhalls.com/whats-on/billy/")
    agg = ev("Billy The Kid Family Concert", "Primary Times London", venue="Blackheath Halls", price="£10",
             description="A family concert", url="https://www.primarytimes.co.uk/l/billy-1")
    media = ev("Billy the Kid family concert", "londonist (media)", venue="Blackheath Halls", time="16:30",
               unconfirmed=True, url="https://londonist.example/a")
    out = merged(media, agg, own)
    assert len(out) == 1
    e = out[0]
    assert e.source == "Blackheath Halls" and e.time == "16:30" and e.price == "£10"
    assert e.description == "A family concert" and not e.unconfirmed
    assert [a["source"] for a in e.also_in] == ["Primary Times London", "londonist (media)"]


def test_all_media_cluster_stays_unconfirmed():
    a = ev("Snow Show", "londonist (media)", venue="Little Angel Theatre", unconfirmed=True, time="11:00")
    b = ev("Snow Show", "parents (media)", venue="Little Angel Theatre", unconfirmed=True, time="11:00")
    out = merged(a, b)
    assert len(out) == 1 and out[0].unconfirmed


# ── judge band + flag ────────────────────────────────────────────────────────

def test_ambiguous_band_goes_to_judge():
    a = ev("Jazzbois", "EartH Hackney", time="19:30")
    b = ev("Jazzbois", "The Jazz Cafe")
    seen = []

    def judge(items):
        seen.extend(items)
        return [True] * len(items)
    assert len(merged(a, b, common={"jazzbois"})) == 2         # common word: weak venue, no auto-merge
    assert len(merged(a, b, common={"jazzbois"}, judge=judge)) == 1
    assert seen and C.LOW <= seen[0][2].score < C.HIGH


def test_llm_judge_caches_and_logs(monkeypatch, tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.execute(C._DDL)
    monkeypatch.setattr(C, "_db", lambda: conn)
    monkeypatch.setattr(C, "JUDGE_LOG", tmp_path / "judged.jsonl")
    calls = []

    async def fake_llm(prompt, **kw):
        calls.append(prompt)
        return "[true]"
    import src.llm
    monkeypatch.setattr(src.llm, "run_llm", fake_llm)
    obs = C.observe([ev("Jazzbois", "EartH Hackney", time="19:30"), ev("Jazzbois", "The Jazz Cafe")])
    p = C.score_pair(obs[0], obs[1], {"jazzbois"})
    assert C.llm_judge([(obs[0], obs[1], p)]) == [True]
    assert C.llm_judge([(obs[0], obs[1], p)]) == [True] and len(calls) == 1          # cached
    rec = json.loads((tmp_path / "judged.jsonl").read_text().splitlines()[0])
    assert rec["label"] == "same" and rec["labeled_by"].startswith("llm:") and rec["a"]["title"] == "Jazzbois"


def test_flag_switches_tidy(monkeypatch):
    a = ev("Huddle", "Unicorn Theatre", kind="run", end_date=date(2027, 1, 3))
    b = ev("Huddle", "Unicorn Theatre Family", venue="Unicorn Theatre", kind="run", end_date=date(2027, 1, 3))
    monkeypatch.setenv("CLUSTER_DEDUPE", "0")
    assert len(T.dedupe_cross_source([a, b])) == 2      # legacy: both 'own', never merged
    monkeypatch.setenv("CLUSTER_DEDUPE", "1")
    assert len(T.dedupe_cross_source([a, b])) == 1


# ── gold pairs ───────────────────────────────────────────────────────────────

def test_gold_pairs_cluster_not_worse_than_legacy():
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import gold_pairs as G
    recs = G.load(FIX / "gold_pairs_london.jsonl")
    assert len(recs) >= 150
    tags = {t for r in recs for t in r.get("tags", [])}
    assert {"hard:other_time", "hard:other_venue", "hard:same_venue_day", "known:bflf"} <= tags
    res = G.evaluate(FIX / "gold_pairs_london.jsonl", "london", verbose=False)
    assert res["cluster"]["P"] >= res["legacy"]["P"] and res["cluster"]["R"] >= res["legacy"]["R"]
    assert res["cluster"]["P"] >= 0.85 and res["cluster"]["R"] >= 0.9


def test_performer_prefix_and_possessive_composer():
    assert C.title_sim("Messiah", "BSO: Handel’s Messiah")[0] >= 0.9
    assert C.title_sim("Mozarts Masterpiece", "BSO: Mozart's Masterpiece")[1] == "exact"
    assert C.title_key("Oxford Bach Choir: Carols", "Oxford Bach Choir") == "carols"
    assert C.strip_prefix("LIVE: Hamlet") == "LIVE: Hamlet"      # not a performer acronym


def test_prefix_and_composer_do_not_over_merge():
    assert C.title_sim("Mozart's Requiem", "Verdi's Requiem")[0] < 0.75      # two composers, two shows
    assert C.title_sim("Handel's Messiah", "Mozart's Messiah")[0] < 0.75
    assert C.title_sim("Messiah Workshop", "Handel's Messiah")[0] <= 0.6     # side event
    assert C.title_sim("BSO: Mozart", "BSO: Beethoven")[0] < 0.5             # shared prefix is no match


def test_venue_row_beats_aggregator_with_detail_page():
    """Venues always take priority over news/aggregators, even when only the aggregator has a detail URL."""
    own = ev("How to Train Your Dragon 2 in Concert", "Royal Albert Hall", venue="Royal Albert Hall",
             url="https://www.royalalberthall.com/tickets/series/children-and-families")
    agg = ev("How to Train Your Dragon 2 in Concert (PG)", "Primary Times West London", venue="Royal Albert Hall",
             url="https://www.primarytimes.co.uk/west_london/listings/how-to-train-your-dragon-2-613748")
    media = ev("How to Train Your Dragon 2 in Concert", "silverspoon (media)", venue="Royal Albert Hall",
               url="https://silverspoonlondon.co.uk/2026/12/dragon.html")
    for order in ([agg, media, own], [own, agg, media], [media, own, agg]):
        out = C.dedupe(order)
        assert [e.source for e in out] == ["Royal Albert Hall"], order
        assert {a["source"] for a in out[0].also_in} == {"Primary Times West London", "silverspoon (media)"}


def test_merged_venue_row_adopts_family_audience():
    own = ev("My Neighbour Totoro", "Gillian Lynne Theatre", venue="Gillian Lynne Theatre",
             url="https://www.lwtheatres.co.uk/whats-on/totoro")
    agg = ev("My Neighbour Totoro", "Primary Times West London", venue="Gillian Lynne Theatre",
             url="https://www.primarytimes.co.uk/west_london/listings/my-neighbour-totoro-613763", audience="kids")
    (out,) = C.dedupe([own, agg])
    assert out.source == "Gillian Lynne Theatre" and out.audience == "kids"
    adult = own.model_copy(update={"audience": "adult"})
    (out,) = C.dedupe([adult, agg])
    assert out.audience == "adult"          # a stated audience is never overridden
