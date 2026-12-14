"""scripts/probe_discovery.py pure finders + suggestion (inline fixtures, no network)."""
import importlib.util
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("probe_discovery", ROOT / "scripts" / "probe_discovery.py")
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

BASE = "https://ex.org/whats-on"
PAGE = """<html><head>
<link rel="alternate" type="application/rss+xml" href="/feed/">
<link rel="alternate" type="application/rss+xml" href="/comments/feed/">
<link rel="next" href="https://ex.org/whats-on?page=2">
</head><body>
<a href="/whats-on/a-show">A</a><a href="/whats-on/b-talk">B</a><a href="/about/us">About</a>
<a href="?page=2">2</a><a href="?page=3">3</a><a href="/other?page=9">x</a>
<a href="/events/x.ics">Add to calendar</a><a href="webcal://ex.org/cal">sub</a>
<div class="paginate"><a class="btn btn-load" href="" data-container="list" data-next-page="2"><span>Load more</span></a></div>
<script>var HNM = {"ajaxurl":"https:\\/\\/ex.org\\/wp-admin\\/admin-ajax.php","x":"/static/app.js"};
fetch('/api/events?from=today'); var g = "https://www.googletagmanager.com/gtm.js";</script>
</body></html>"""


def test_find_feeds_skips_comment_feeds():
    assert P.find_feeds(PAGE, BASE) == ["https://ex.org/feed/"]


def test_find_ics():
    assert P.find_ics(PAGE, BASE) == ["https://ex.org/events/x.ics", "webcal://ex.org/cal"]


def test_find_pagination_own_path_only():
    assert P.find_pagination(PAGE, BASE) == {"param": "page", "max": 3}
    wp = '<a href="https://ex.org/events/page/2/">2</a><a href="/events/page/4/">4</a>'
    assert P.find_pagination(wp, "https://ex.org/events/") == {"path_style": True, "max": 4}
    assert P.find_pagination("<a href='/x'>x</a>", BASE) is None


def test_find_rel_next_and_load_more():
    assert P.find_rel_next(PAGE, BASE) == "https://ex.org/whats-on?page=2"
    lm = P.find_load_more(PAGE)
    assert lm["data-next-page"] == "2" and "btn-load" in lm["class"]
    assert P.find_load_more("<button class='x'><span>Show more</span></button>") == {"text": "Show more"}
    assert P.find_load_more("<p>nothing</p>") is None


def test_find_xhr_filters_static():
    got = P.find_xhr(PAGE, BASE)
    assert "https://ex.org/wp-admin/admin-ajax.php" in got and "https://ex.org/api/events?from=today" in got
    assert not any("googletagmanager" in u or u.endswith(".js") for u in got)


def test_event_prefix_from_links():
    links = ["https://ex.org/whats-on/a", "https://ex.org/whats-on/b", "https://ex.org/about/us"]
    assert P.event_prefix(BASE, links) == "/whats\\-on/[^/?#]+"
    assert P.event_prefix("https://ex.org/programme", []) == "/programme/[^/?#]+"


def test_sitemap_summary_and_suggest():
    entries = [(f"https://ex.org/whats-on/e{i}", "2026-12-01") for i in range(5)] + \
              [("https://ex.org/about", "2026-12-01"), ("https://ex.org/whats-on/old", "2020-01-01")]
    s = P.sitemap_summary(entries, "/whats-on/[^/?#]+", date(2026, 12, 12))
    assert (s["locs"], s["match"], s["recent"]) == (7, 6, 5)
    f = {"pattern": "/whats-on/[^/?#]+", "sitemaps": [{"url": "https://ex.org/sitemap.xml", **s}],
         "paginate": {"param": "page", "max": 3}, "rel_next": "https://ex.org/whats-on?page=2",
         "load_more": {"data-next-page": "2"}, "xhr": ["https://ex.org/wp-admin/admin-ajax.php"],
         "feeds": ["https://ex.org/feed/"], "ics": [], "tribe": {"url": "u", "total": 12}, "wp_types": []}
    disc, notes = P.suggest(f)
    assert disc["sitemap"]["pattern"] == "/whats-on/[^/?#]+$"
    assert disc["paginate"] == {"param": "page", "start": 2, "max_pages": 5}
    assert disc["load_more"]["url_template"] == "https://ex.org/wp-admin/admin-ajax.php?page={n}"
    assert "next" not in disc                       # paginate wins over rel=next
    assert any("Tribe" in n for n in notes) and any("feed:" in n for n in notes)
    # the suggestion is a valid discover block
    from src.config import from_legacy
    from_legacy({"name": "V", "url": BASE, "discover": disc})


def test_suggest_nothing():
    disc, notes = P.suggest({"pattern": "/x/", "sitemaps": [], "feeds": [], "ics": []})
    assert disc == {} and notes == []
