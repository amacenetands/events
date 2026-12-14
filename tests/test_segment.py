"""DOM segmenter (src/sources/segment.py): card grids, session rows, date headings, fallback."""
from datetime import date

from src.sources.segment import MIN_SEGMENTS, render_card, seg_id, segment_page

TODAY = date(2026, 11, 15)


def _card(title, when, href, extra=""):
    return (f'<li class="event-item"><article class="card"><header class="card__head"><h3>{title}</h3></header>'
            f'<p class="card__date">{when}</p><p class="card__blurb">A lovely afternoon of things.</p>{extra}'
            f'<a class="card__link" href="{href}">Book now</a></article></li>')


PAGE = ("<html><body><header><nav><a href='/'>Home</a></nav><h1>Venue</h1></header><main>"
        "<h2>What's on</h2><ul class='events'>"
        + _card("Winter Jazz Night", "Fri 21 Nov 2026", "/e/jazz")
        + _card("Pottery Workshop", "Sat 22 Nov 2026", "/e/pottery")
        + _card("Toddler Tales", "Sun 23 Nov 2026", "/e/tales")
        + _card("Carol Concert", "Mon 24 Nov 2026", "https://maps.google.com/x")
        + "</ul><p>Opening hours: daily 10am - 5pm</p></main><footer>© 2026 Venue, 1 Jan</footer></body></html>")


def test_card_grid_one_segment_per_card():
    s = segment_page(PAGE, {}, today=TODAY)
    assert s.usable and len(s.segments) == 4
    texts = [x.text for x in s.segments]
    assert texts[0].startswith("Winter Jazz Night")              # card <header> kept (page header dropped)
    assert all("Book now" not in t for t in texts)
    assert "Pottery" not in texts[0] and "22 Nov" not in texts[0]   # no bleed between cards
    assert [x.link for x in s.segments[:3]] == ["/e/jazz", "/e/pottery", "/e/tales"]
    assert s.segments[3].link == ""                               # maps link is not an event link
    assert s.coverage == 1.0


def test_ids_stable_and_text_based():
    a = segment_page(PAGE, {}, today=TODAY).segments
    b = segment_page(PAGE.replace("<h2>What's on</h2>", "<h2>Coming up</h2>"), {}, today=TODAY).segments
    assert [x.id for x in a] == [x.id for x in b]
    assert a[0].id == seg_id(a[0].text, a[0].link)


def test_past_cards_dropped_but_count_for_coverage():
    s = segment_page(PAGE, {}, today=date(2026, 11, 23))
    assert [x.text.split(" |")[0] for x in s.segments] == ["Toddler Tales", "Carol Concert"]
    assert s.coverage == 1.0


def test_session_rows_become_lines():
    rows = ("<ul class='tickets'><li class='t'><span>Sat 22 Nov</span> <span>11:00</span> <span>£9</span></li>"
            "<li class='t'><span>Sat 22 Nov</span> <span>14:00</span> <span>£9</span></li></ul>")
    page = PAGE.replace(_card("Pottery Workshop", "Sat 22 Nov 2026", "/e/pottery"),
                        _card("Pottery Workshop", "Sat 22 Nov 2026", "/e/pottery", rows))
    seg = [x for x in segment_page(page, {}, today=TODAY).segments if x.link == "/e/pottery"][0]
    assert seg.sessions == 2
    assert seg.text.splitlines()[1:] == ["• Sat 22 Nov | 11:00 | £9", "• Sat 22 Nov | 14:00 | £9"]


def test_date_range_ends_are_not_sessions():
    rng = "<div class='d'><time datetime='2026-11-20'>Fri 20 Nov 2026</time> - <time>Wed 23 Dec 2026</time></div>"
    page = PAGE.replace(_card("Toddler Tales", "Sun 23 Nov 2026", "/e/tales"),
                        _card("Toddler Tales", "", "/e/tales", rng))
    seg = [x for x in segment_page(page, {}, today=TODAY).segments if x.link == "/e/tales"][0]
    assert seg.sessions == 0 and "Fri 20 Nov 2026 - Wed 23 Dec 2026" in seg.text


def test_date_headings_prefix_cards():
    items = "".join(f"<h2 class='day'>{d}</h2><article class='post'><a href='/e/{i}'>Act {n}</a>"
                    f"<p>Doors 7.30pm, a band you will like</p></article>"
                    for i, (d, n) in enumerate([("Sat 21 November 2026", "Alpha"), ("Sun 22 November 2026", "Beta"),
                                                ("Mon 23 November 2026", "Gamma"), ("Tue 24 November 2026", "Delta")]))
    page = f"<html><body><main><div class='list'>{items}</div></main></body></html>"
    s = segment_page(page, {}, today=TODAY)
    assert s.usable and len(s.segments) == 4
    assert s.segments[1].text.startswith("(listed under: Sun 22 November 2026)\nAct Beta")


def test_no_grid_falls_back():
    page = ("<html><body><main><h1>About us</h1><p>We are open from 1 Dec 2026.</p>"
            "<p>Our next show is on 5 Dec 2026, and another on 9 Dec 2026.</p></main></body></html>")
    s = segment_page(page, {}, today=TODAY)
    assert not s.usable and len(s.segments) < MIN_SEGMENTS


def test_low_coverage_not_usable():
    flat = "<div>" + "<br>".join(f"Event number {i} on {i} Dec 2026 somewhere" for i in range(1, 12)) + "</div>"
    page = PAGE.replace("</ul>", "</ul>" + flat)
    s = segment_page(page, {}, today=TODAY)
    assert len(s.segments) == 4 and not s.usable


def test_nested_grid_prefers_cards_over_sections_and_rows():
    """Month sections (3) each hold cards; each card holds session rows: the cards win."""
    def sec(month, n0, y=2027):
        cards = "".join(
            f"<div class='card'><h3>Show {n0 + i}</h3><p>{10 + i} {month} {y}</p>"
            f"<ul><li class='row'>{10 + i} {month} {y} 2pm</li><li class='row'>{10 + i} {month} {y} 5pm</li>"
            f"<li class='row'>{10 + i} {month} {y} 7pm</li></ul><a href='/s/{n0 + i}'>Info</a></div>"
            for i in range(3))
        return f"<section class='month'><h2>{month} {y}</h2>{cards}</section>"
    page = "<html><body><main>" + sec("Dec", 1, 2026) + sec("Jan", 4) + sec("Feb", 7) + "</main></body></html>"
    s = segment_page(page, {}, today=TODAY)
    assert len(s.segments) == 9 and s.usable
    assert all(x.sessions == 3 for x in s.segments)
    assert s.segments[0].text.startswith("Show 1 | 10 Dec 2026")


def test_embedded_json_records_are_segments():
    js = ('<script>window.data = {"items": [{"title": "Night Tour", "startDate": "2026-12-01T19:00", '
          '"url": "/e/night"}]}; var pad = "' + "x" * 80 + '";</script>')
    s = segment_page(PAGE.replace("</main>", "</main>" + js), {}, today=TODAY)
    j = [x for x in s.segments if x.html_path == "json"]
    assert len(j) == 1 and j[0].text == "Night Tour | 2026-12-01 19:00" and j[0].link == "/e/night"


def test_render_card_for_adapters():
    from bs4 import BeautifulSoup
    el = BeautifulSoup(_card("Carol Concert", "Mon 24 Nov 2026", "/e/c"), "html.parser").select_one("article")
    assert render_card(el) == "Carol Concert | Mon 24 Nov 2026 | A lovely afternoon of things."
