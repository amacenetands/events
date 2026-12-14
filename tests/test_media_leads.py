import asyncio
import json
from datetime import date, datetime, timezone

from src.media import feeds as F
from src.media import leads as L
from src.media import match as M

RSS = """<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<item><title>Half term fun &amp; games</title><link>https://x.test/a</link><pubDate>Mon, 07 Dec 2026 10:00:00 +0000</pubDate>
<description>&lt;p&gt;Kids stuff&lt;/p&gt;</description><content:encoded><![CDATA[<p>Go <a href="https://x.test/o?utm_source=a&id=2">here</a></p>]]></content:encoded><category>Kids</category></item>
<item><title>Old</title><link>https://x.test/b</link><pubDate>Mon, 01 Jan 2026 10:00:00 +0000</pubDate></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link rel="alternate" href="https://y.test/1"/>
<published>2026-12-10T09:00:00Z</published><summary>s</summary></entry></feed>"""


def test_parse_rss_atom():
    its = F.parse_feed(RSS, "o")
    assert [i.title for i in its] == ["Half term fun & games", "Old"]
    assert its[0].summary == "Kids stuff" and "utm_source" in its[0].body_html and its[0].categories == ["Kids"]
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    assert len(F.recent(its, now, 21)) == 1
    a = F.parse_feed(ATOM, "o")
    assert a[0].link == "https://y.test/1" and a[0].published.year == 2026


def test_bad_xml():
    try:
        F.parse_feed("<html>no", "o")
    except ValueError:
        return
    raise AssertionError


def test_prefilter():
    it = F.Item("o", "Best things to do", "u", None, summary="")
    assert not F.prefilter(it, "Pubs and bars in Soho.", ["horniman museum"])[0]
    assert F.prefilter(F.Item("o", "Panto season", "u", None), "", [])[0]
    assert F.prefilter(it, "kids love it. a family day", [])[0]
    assert F.prefilter(it, "visit the Horniman Museum. Then Horniman Museum again", ["horniman museum"])[0]
    assert not F.prefilter(it, "one mention of horniman museum, nothing more", ["horniman museum"])[0]


def test_links_text():
    t, links = F.html_to_text_links('<article><h2>Show</h2><p>x <a href="/o?utm_source=a&id=2">Book</a></p></article>', "https://x.test/a")
    assert "## Show" in t
    assert links == [("Book", "https://x.test/o?id=2")] or links == []  # same-host links are skipped
    _, l2 = F.html_to_text_links('<p><a href="https://v.test/e?utm_medium=z">Go</a></p>', "https://x.test/a")
    assert l2 == [("Go", "https://v.test/e")]


def test_classify():
    hosts = {"horniman.ac.uk": "Horniman Museum"}
    assert L.classify_link("https://www.horniman.ac.uk/event/x", hosts) == ("venue_link", "Horniman Museum")
    assert L.classify_link("https://www.eventbrite.co.uk/e/1", hosts) == ("ticket_link", None)
    assert L.classify_link("https://random.com/x", hosts) == ("other", None)
    assert L.classify_link(None, hosts) == ("none", None)


def test_validate_leads():
    today = date(2026, 12, 12)
    arr = [{"title": "A", "date_text": "19 December 2026", "link": "https://v/1", "family": True},
           {"title": "B", "date_text": None, "link": "https://notprovided"},       # link not offered -> dropped (no date)
           {"title": "C", "date_text": None, "link": "https://v/1"},               # kept: link only
           {"title": "D", "date_text": "1 December 2026"}]                          # past
    out = L.validate_leads(arr, {"https://v/1"}, today)
    assert [x["title"] for x in out] == ["A", "C"]
    assert out[0]["dates"][0] == date(2026, 12, 19)


def test_extract_mock_llm(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "CACHE", tmp_path)
    monkeypatch.setattr(L, "CACHE", tmp_path, raising=False)
    calls = []

    async def llm(p):
        calls.append(p)
        return '```json\n[{"title":"Snow Queen","venue":"Half Moon","date_text":"20 Dec 2026","link":"https://v/1","evidence":"q","family":true}]\n```'
    it = F.Item("o", "t", "https://x/a", datetime(2026, 12, 10, tzinfo=timezone.utc))
    out = asyncio.run(L.extract_leads(it, "text", [("a", "https://v/1")], date(2026, 12, 12), llm))
    assert len(out) == 1 and out[0]["outlet"] == "o" and "2026-12-12" in calls[0]
    asyncio.run(L.extract_leads(it, "text", [("a", "https://v/1")], date(2026, 12, 12), llm))
    assert len(calls) == 1   # disk cache


def test_chunk():
    t = "## a\n" + "x" * 8000 + "\n## b\n" + "y" * 8000
    ch = L.chunk_text(t, 12000)
    assert len(ch) == 2 and all(len(c) <= 12000 for c in ch)


def test_norm():
    assert M.norm_url("https://www.V.com/e/1/?utm_source=a") == "v.com/e/1"
    assert M.norm_url("https://v.com/") == ""
    assert M.venue_eq("The Horniman Museum", "Horniman")
    assert M.venue_eq("Half Moon Theatre", "Half Moon Young People's Theatre")
    assert not M.venue_eq("Tate Modern", "Tate Britain")
    assert M.norm_title("The Snow Queen (Family) 2026 tickets") == "snow queen"


def ev(**k):
    d = dict(title="The Snow Queen", venue="Half Moon Theatre", start=date(2026, 12, 20), end=date(2026, 12, 22),
             url="https://halfmoon.org.uk/snow", source="Half Moon", audience="family")
    d.update(k)
    return M.Ev(**d)


def test_match_tiers():
    evs = [ev(), ev(title="Adult Cabaret", venue="Other", url="https://o/c", source="Other", start=date(2026, 12, 20), end=date(2026, 12, 20), audience="adult")]
    known = ["Half Moon Theatre"]
    base = {"title": "Snow Queen", "venue": "Half Moon", "dates": (date(2026, 12, 21), date(2026, 12, 21)), "family": True}
    m = M.match_lead(base, evs, known)
    assert m.status == "matched:fuzzy" and not m.conflict
    m = M.match_lead({**base, "link": "https://www.halfmoon.org.uk/snow/?utm_x=1", "dates": (date(2026, 12, 28),) * 2}, evs, known)
    assert m.status == "matched:url" and m.conflict.startswith("date")
    m = M.match_lead({**base, "title": "Snow Queen Workshop Extra Things"}, evs, known)
    assert m.status in ("ambiguous", "matched:fuzzy")
    m = M.match_lead({**base, "title": "Zebra Parade"}, evs, known)
    assert m.status == "new:known_venue"
    m = M.match_lead({**base, "title": "Zebra Parade", "venue": "Mystery Hall"}, evs, known)
    assert m.status == "new:unknown_venue"
    m = M.match_lead({**base, "dates": None}, evs, known)
    assert m.status == "undated"
    m = M.match_lead({**base, "title": "Adult Cabaret", "venue": "Other", "dates": (date(2026, 12, 20),) * 2}, evs, known)
    assert m.status == "matched:fuzzy" and m.conflict.startswith("audience")


def test_load_events_sqlite(tmp_path):
    import sqlite3
    db = tmp_path / "m.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE events (city TEXT, event_key TEXT, fingerprint TEXT, source TEXT, event_json TEXT, tags TEXT, first_seen TEXT, extracted_at TEXT, crawl_id TEXT)")
    c.execute("INSERT INTO events VALUES ('london','k','f','S',?, '[]','x','x','c')",
              (json.dumps({"title": "T", "venue": "V", "date": "2026-12-20", "end_date": None, "url": "https://v/1"}),))
    c.execute("INSERT INTO events VALUES ('london','k2','f','S',?, '[]','x','x','c')",
              (json.dumps({"title": "Old", "venue": "V", "date": "2026-01-20"}),))
    c.commit()
    c.close()
    evs = M.load_events("london", db, since=date(2026, 12, 12))
    assert [e.title for e in evs] == ["T"]


# --- strict family filter / dedupe / venue cleanup -------------------------------------
def _lead(**kw):
    base = {"title": "Panto Show", "venue": "JW3", "date_text": "x", "evidence": "", "family": True, "family_reason": "panto",
            "kind_of_thing": "event", "dates": (date(2026, 12, 20), date(2026, 12, 27)), "outlet": "londonist",
            "article_url": "https://a/1", "link": None, "link_final": None, "link_kind": "none"}
    base.update(kw)
    return base


def test_validate_new_fields_and_cache_key():
    arr = [{"title": "T", "date_text": "Sat 19 Dec 2026", "evidence": "e", "family": True, "kind_of_thing": "Food Drink",
            "family_reason": "one two three four five six seven eight nine ten eleven twelve thirteen"},
           {"title": "U", "date_text": "Sat 19 Dec 2026", "kind_of_thing": "weird"}]
    out = L.validate_leads(arr, set(), date(2026, 12, 12))
    assert out[0]["kind_of_thing"] == "food_drink" and len(out[0]["family_reason"].split()) == 12
    assert out[1]["kind_of_thing"] == "other" and out[1]["family_reason"] is None
    assert L.PROMPT_VERSION in L.PROMPT.format(version=L.PROMPT_VERSION, today="", pub="", outlet="", title="", links="", text="")


def test_filter_reasons():
    f = L.filter_reason
    assert f(_lead()) is None
    assert f(_lead(kind_of_thing="offer")) == "kind:offer"
    assert f(_lead(title="QPR vs Bristol City")) == "sport_regex"
    assert f(_lead(title="Leyton Orient v Leicester")) == "sport_regex"
    assert f(_lead(title="Christmas Day turkey dinner")) == "food_regex"
    assert f(_lead(title="Kids Eat Free at Prezzo")) == "food_regex"
    assert f(_lead(title="Kids brunch with Santa")) is None
    assert f(_lead(title="Quiz night", venue="The Flask pub")) == "venue_regex"
    assert f(_lead(title="Thames cruise")) == "cruise"
    assert f(_lead(title="Thames family cruise")) is None
    assert f(_lead(family=False)) == "not_family"
    assert f(_lead(title="Winter Wonderland", family_reason=None, evidence="big rides")) == "no_kids_cue"
    assert f(_lead(title="Winter Wonderland", family_reason=None, evidence="great for children")) is None
    assert f(_lead(venue="Horsham Park")) == "not_london"
    assert f(_lead(venue="Surrey Quays Mall")) is None


def test_clean_venue_and_london():
    assert M.clean_venue("Rose House, 70 Barnes High Street, Barnes, SW13 9LD") == "Rose House, Barnes"
    assert M.clean_venue("Hackney Empire, 291 Mare Street, E8 1EJ") == "Hackney Empire"
    assert M.clean_venue("Plaza Camden, 14 Parkway, London NW1 7AA") == "Plaza Camden"
    assert M.clean_venue("Tate Modern, London") == "Tate Modern"
    assert M.clean_venue(None) is None
    assert M.london_check("Pavilion, Brighton BN1 1UG") is False
    assert M.london_check("Somewhere, GU1 3AA") is False
    assert M.london_check("Hackney Empire, E8 1EJ") is True
    assert M.london_check("Essex Road Library") is None
    assert M.london_check("Chessington World of Adventures") is None
    assert M.london_check("Hall, Kent") is False
    assert M.is_area_venue("Fleet Street area") and M.is_area_venue("Central London") and not M.is_area_venue("Hyde Park")


def test_canonical_venue():
    names = ["The Design Museum", "Hackney Empire"]
    assert M.canonical_venue("Design Museum", None, names) == "The Design Museum"
    assert M.canonical_venue("Hackney Empire", None, names) == "Hackney Empire"
    assert M.canonical_venue("Elsewhere", "Horniman Museum", names) == "Horniman Museum"
    assert M.canonical_venue("Elsewhere", None, names) == "Elsewhere"


def test_no_venue_status():
    for v in (None, "Fleet Street area"):
        assert M.match_lead({"title": "Beano Trail", "venue": v, "dates": (date(2026, 12, 20), date(2026, 12, 21))}, [], ["X"]).status == "new:no_venue"
    assert M.match_lead({"title": "t", "venue": "Hyde Park", "dates": (date(2026, 12, 20), date(2026, 12, 21))}, [], ["X"]).status == "new:unknown_venue"


def test_dedupe_cross_article():
    a = _lead(title="Hyde Park Winter Wonderland", venue="Hyde Park", outlet="mylondon", article_url="https://a/1")
    b = _lead(title="Winter Wonderland", venue="Hyde Park", outlet="londonist", article_url="https://a/2", price_text="Free")
    c = _lead(title="Hyde Park Winter Wonderland", venue="Hyde Park", outlet="parentsnews", article_url="https://a/3",
              link_final="https://hydeparkwinterwonderland.com/x", link_kind="venue_link")
    d = _lead(title="Hyde Park Winter Wonderland", venue="Hyde Park", dates=(date(2027, 3, 1), date(2027, 3, 2)), article_url="https://a/4")
    e = _lead(title="Other Show", venue="JW3", article_url="https://a/5")
    out = L.dedupe_leads([a, b, c, d, e])
    assert len(out) == 3
    rep = [x for x in out if len(x["outlets"]) == 3][0]
    assert rep is c and {o["outlet"] for o in rep["outlets"]} == {"mylondon", "londonist", "parentsnews"}


def test_dedupe_panto_jw3():
    a = _lead(title="Dick Whittingberg Gets Into A Pickle", outlet="mylondon", article_url="u1")
    b = _lead(title="Dick Whittingberg Gets Into A Pickle (Jewish panto)", outlet="londonist", article_url="u2")
    out = L.dedupe_leads([a, b])
    assert len(out) == 1 and out[0] is b and len(out[0]["outlets"]) == 2


def test_process_leads():
    ls = [_lead(title="QPR vs Bristol", venue="Loftus Road, W12 7PA"),
          _lead(title="Panto", venue="JW3, 341 Finchley Road, NW3 6ET"),
          _lead(title="Panto", venue="JW3 Jewish Centre", outlet="mylondon", article_url="u9")]
    kept, dropped = L.process_leads(ls, ["JW3"])
    assert len(kept) == 1 and kept[0]["venue"] == "JW3" and len(kept[0]["outlets"]) == 2
    assert dropped[0]["filtered"] == "sport_regex" and dropped[0]["venue_raw"] == "Loftus Road, W12 7PA"


def test_not_london_extra():
    assert M.london_check("The Other Place, Stratford-upon-Avon") is False
    assert M.london_check("Drusillas Park") is False
    assert M.london_check("Stratford Circus") is None


def test_venue_eq_strict_generic_words():
    assert not M.venue_eq("Near Covent Garden", "Garden Museum")
    assert not M.venue_eq("Space House (Covent Garden/Holborn)", "Garden Museum")
    assert not M.venue_eq("Hyde Park", "Greenwich Park")
    assert not M.venue_eq("Central London", "London Museum")
    assert M.venue_eq("Horniman Museum", "The Horniman Museum and Gardens")
    assert M.venue_eq("Design Museum", "The Design Museum")
    assert M.venue_eq("Hackney Empire Theatre", "Hackney Empire")
    assert M.canonical_venue("Near Covent Garden", None, ["Garden Museum"]) == "Near Covent Garden"


def test_canonical_venue_strict():
    names = ["Hampstead Theatre", "Garden Museum", "Southbank Centre", "The Albany"]
    assert M.canonical_venue("Hampstead Heath", None, names) == "Hampstead Heath"
    assert M.canonical_venue("Greenwich Park", None, ["Greenwich Museum"]) == "Greenwich Park"
    assert M.canonical_venue("Hampstead Heath", "Hampstead Theatre", names) == "Hampstead Theatre"
    assert M.canonical_venue("Southbank Centre, Royal Festival Hall", None, names) == "Southbank Centre"
    assert M.canonical_venue("Albany", None, names) == "The Albany"
    assert M.canonical_venue("Albany Theatre", None, names) == "The Albany"
    assert M.canonical_venue("Hampstead", None, names) == "Hampstead Theatre"
    assert not M.venue_map_eq("Park", "Museum")


def test_is_area_venue_phrases():
    for v in ("near Covent Garden", "Soho area", "around Soho", "central London", "various locations", "across London"):
        assert M.is_area_venue(v), v


def _it(o, link, cats=()):
    return F.Item(outlet=o, title="t", link=link, published=None, categories=list(cats))


def test_tolerant_parse():
    bad = "<rss><channel><item><title>A</title><link>http://x/1</link><bad<</item></channel></rss>\n<html>junk"
    assert F.parse_feed(bad, "o")[0].title == "A"
    ok = "<rss><channel><item><title>B</title><link>http://x/2</link></item></channel></rss>trailing"
    assert F.parse_feed(ok, "o")[0].link == "http://x/2"


def test_national_and_syndication_filter():
    u = lambda h, i, p="news": f"https://www.{h}.co.uk/{p}/{i}.slug/?ref=rss"
    assert F.newsquest_id(u("ealingtimes", 26810450)) == "26810450"
    feeds = {
        "ealingtimes": [_it("ealingtimes", u("ealingtimes", 1111111)), _it("ealingtimes", u("ealingtimes", 2222222, "news/national/uk-today")),
                        _it("ealingtimes", u("ealingtimes", 3333333, "leisure/national")), _it("ealingtimes", u("ealingtimes", 4444444), ["UK News"]),
                        _it("ealingtimes", u("ealingtimes", 5555555))],
        "harrowtimes": [_it("harrowtimes", u("harrowtimes", 5555555)), _it("harrowtimes", u("harrowtimes", 6666666))],
        "kilburntimes": [_it("kilburntimes", u("kilburntimes", 5555555)), _it("kilburntimes", u("kilburntimes", 6666666))],
        "londonist": [_it("londonist", "https://londonist.com/news/national/x")],
    }
    out, st = F.filter_syndicated(feeds)
    assert st["ealingtimes"]["national"] == 3 and st["londonist"]["national"] == 1
    assert [i.link for i in out["ealingtimes"]] == [u("ealingtimes", 1111111)]
    assert len(out[F.NQ_SYND]) == 1 and out[F.NQ_SYND][0].outlet == F.NQ_SYND   # 5555555 in 3 titles
    assert len(out["harrowtimes"]) == 1 and out["harrowtimes"][0].link.endswith("6666666.slug/?ref=rss")   # 6666666 in 2 titles: dedupe only
    assert out["kilburntimes"] == []
