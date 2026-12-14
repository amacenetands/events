"""Venue registry (src/registry.py): resolve guards, same_place, and the F5 bug cases
(docs/PLAN-pipeline-v4.md): Pirate Snow Ball merge, Zippos 'Hampstead Heath', Gingerbread City vs
Garden Museum, page names as fake venues."""
from datetime import date

import pytest

from src import registry as R
from src.models import Event


def _reg() -> R.Registry:
    venues = [
        {"id": "hampstead-theatre", "name": "Hampstead Theatre", "kind": "theatre", "domains": ["hampsteadtheatre.com"]},
        {"id": "garden-museum", "name": "Garden Museum", "kind": "museum", "domains": ["gardenmuseum.org.uk"]},
        {"id": "design-museum", "name": "Design Museum", "kind": "museum",
         "aliases": ["Design Museum Talks"], "domains": ["designmuseum.org"]},
        {"id": "london-museum", "name": "London Museum", "kind": "museum", "aliases": ["Museum of London"]},
        {"id": "london-museum-docklands", "name": "London Museum Docklands", "kind": "museum",
         "aliases": ["Museum of London Docklands"]},
        {"id": "rose-theatre-kingston", "name": "Rose Theatre Kingston", "kind": "theatre"},
        {"id": "ham-house", "name": "Ham House", "kind": "museum"},
        {"id": "palace-theatre", "name": "Palace Theatre", "kind": "theatre"},
        {"id": "victoria-palace-theatre", "name": "Victoria Palace Theatre", "kind": "theatre"},
        {"id": "tate-modern", "name": "Tate Modern", "kind": "gallery"},
        {"id": "tate-britain", "name": "Tate Britain", "kind": "gallery"},
        {"id": "st-peters", "name": "St Peter's Church", "kind": "church", "aliases": ["St Peter's"]},
        {"id": "hampstead-heath", "name": "Hampstead Heath", "kind": "park", "status": "candidate"},
        {"id": "area-covent-garden", "name": "Covent Garden", "kind": "area", "status": "area"},
        {"id": "area-kingston", "name": "Kingston", "kind": "area", "status": "area"},
        {"id": "area-docklands", "name": "Docklands", "kind": "area", "status": "area"},
    ]
    sources = [
        {"source": "Design Museum", "venue_id": "design-museum"},
        {"source": "Design Museum Talks", "venue_id": "design-museum"},
        {"source": "London Museum Docklands", "venue_id": "london-museum-docklands"},
        {"source": "Big Fish Little Fish", "kind": "organiser", "binding": "per_record"},
        {"source": "Primary Times London", "kind": "aggregator", "binding": "per_record"},
    ]
    return R.build({"london": (venues, sources)})


@pytest.fixture
def reg():
    return _reg()


# ── normalisation ────────────────────────────────────────────────────────────

def test_key_is_order_and_punctuation_insensitive():
    assert R.key("Museum of London Docklands") == R.key("London Museum, Docklands") == R.key("LONDON MUSEUM DOCKLANDS")
    assert R.key("St. James's Church") == R.key("Saint James Church")
    assert R.key("Ciné Lumière") == R.key("Cine Lumiere")


def test_russian_stem():
    assert R.key("Третьяковской галереи") == R.key("Третьяковская галерея")


def test_base_name_strips_page_suffixes():
    assert R.base_name("Design Museum Future Exhibitions") == "Design Museum"
    assert R.base_name("Southwark Cathedral What's On") == "Southwark Cathedral"
    assert R.base_name("Design Museum ‹p2›") == "Design Museum"
    assert R.base_name("Музей архитектуры им. Щусева — Выставки") == "Музей архитектуры им. Щусева"


# ── resolve ──────────────────────────────────────────────────────────────────

def test_exact_alias(reg):
    r = reg.resolve("Museum of London Docklands", city="london")
    assert (r.venue_id, r.method) == ("london-museum-docklands", "alias")


def test_source_binding_for_own_rows_and_pages(reg):
    assert reg.resolve("Design Museum ‹p2›", None, "Design Museum ‹p2›").venue_id == "design-museum"
    assert reg.resolve("", "https://designmuseum.org/x", "Design Museum").method == "source"
    assert reg.resolve("Primary Times London", None, "Primary Times London").method == "per_record"
    assert reg.resolve("Big Fish Little Fish", None, "Big Fish Little Fish").venue_id is None


def test_page_name_is_not_a_venue(reg):
    for s in ("Design Museum Future Exhibitions", "Design Museum Talks", "Design Museum ‹future›"):
        assert reg.resolve(s, city="london").venue_id == "design-museum", s


def test_token_match_generic_words_and_locality(reg):
    assert reg.resolve("The Design Museum London", city="london").venue_id == "design-museum"
    r = reg.resolve("Rose Theatre", city="london")        # 'Kingston' is a known area: a locality qualifier
    assert (r.venue_id, r.method) == ("rose-theatre-kingston", "token")


def test_token_match_more_specific_spot(reg):
    assert reg.resolve("Ham House and Garden", city="london").venue_id == "ham-house"


def test_weak_words_do_not_make_a_spot(reg):
    assert reg.resolve("St Peter's Parkstone", city="london").venue_id is None


def test_area_never_matches_by_tokens(reg):
    r = reg.resolve("Covent Garden", city="london")
    assert r.venue_id is None and r.area_id == "area-covent-garden"
    assert reg.resolve("Docklands", city="london").venue_id is None


def test_kind_clash_blocks(reg):
    r = reg.resolve("Richmond Park", city="london")
    assert r.venue_id is None
    r = reg.resolve("Hampstead Common", city="london")    # park words vs a theatre
    assert r.venue_id is None and "hampstead-theatre" in r.blocked


def test_distinct_words_keep_venues_apart(reg):
    assert reg.resolve("Palace Theatre", city="london").venue_id == "palace-theatre"
    assert reg.same_place(reg.resolve("Palace Theatre"), reg.resolve("Victoria Palace Theatre")) is False
    assert reg.resolve("Tate", city="london").venue_id is None          # ambiguous: no guess


def test_domain_only_without_own_venue(reg):
    assert reg.resolve("", "https://www.gardenmuseum.org.uk/event/1", "londonist (media)").venue_id == "garden-museum"
    r = reg.resolve("St Bartholomew the Great", "https://www.gardenmuseum.org.uk/e", "londonist (media)")
    assert r.venue_id is None and r.method == "candidate" and r.candidate == "St Bartholomew the Great"


def test_nonplace(reg):
    for v in ("Online", "near Covent Garden", "various locations", "London"):
        assert reg.resolve(v, city="london").method == "nonplace", v


def test_candidate_cleaning(reg):
    r = reg.resolve("Space House (Covent Garden/Holborn), 1 Kemble St, WC2B 4AN", city="london")
    assert r.method == "candidate" and r.candidate == "Space House"


def test_deterministic(reg):
    a = [reg.resolve(v, city="london") for v in ("Hampstead Heath", "Rose Theatre", "Covent Garden")]
    b = [_reg().resolve(v, city="london") for v in ("Hampstead Heath", "Rose Theatre", "Covent Garden")]
    assert a == b


# ── the four F5 cases ────────────────────────────────────────────────────────

def test_case_zippos_hampstead_heath(reg):
    heath = reg.resolve("Hampstead Heath", "https://zippos.co.uk/tickets", "londonist (media)")
    theatre = reg.resolve("Hampstead Theatre")
    assert heath.venue_id == "hampstead-heath" and theatre.venue_id == "hampstead-theatre"
    assert reg.same_place(heath, theatre) is False


def test_case_zippos_heath_blocked_even_without_its_own_entry():
    reg = R.build({"london": ([{"id": "hampstead-theatre", "name": "Hampstead Theatre", "kind": "theatre"}], [])})
    heath = reg.resolve("Hampstead Heath")
    assert heath.venue_id is None and "hampstead-theatre" in heath.blocked
    assert reg.same_place(heath, reg.resolve("Hampstead Theatre")) is False


def test_case_gingerbread_city_not_garden_museum(reg):
    gm = reg.resolve("Garden Museum")
    for v in ("Covent Garden", "Museum of Architecture", "Space House (Covent Garden/Holborn)"):
        assert reg.same_place(reg.resolve(v), gm) is not True, v
    assert reg.same_place(reg.resolve("Covent Garden"), gm) is False


def test_case_fake_page_venues(reg):
    ids = {reg.resolve(s, "https://designmuseum.org/x", s).venue_id
           for s in ("Design Museum", "Design Museum ‹p2›", "Design Museum Future Exhibitions", "Design Museum Talks")}
    assert ids == {"design-museum"}


def test_case_pirate_snow_ball_same_place(reg):
    museum = reg.resolve("London Museum Docklands", None, "London Museum Docklands")
    for v in ("Museum of London Docklands", "LONDON MUSEUM DOCKLANDS", "London Museum Docklands, Canary Wharf"):
        assert reg.same_place(reg.resolve(v, None, "Big Fish Little Fish"), museum) is True, v
    assert reg.same_place(reg.resolve("London Museum", None, "Big Fish Little Fish"), museum) is False


# ── wiring (real registry files) ─────────────────────────────────────────────

def _ev(**kw) -> Event:
    base = dict(date=date(2026, 12, 12), time="14:00", url="https://example.org/x")
    return Event(**{**base, **kw})


def test_tidy_merges_pirate_snow_ball_via_registry():
    from src.tidy import dedupe_cross_source
    museum = _ev(title="Big Fish Little Fish pirate snowball family rave", venue="London Museum Docklands",
                 source="London Museum Docklands", url="https://www.londonmuseum.org.uk/whats-on/snowball-family-rave/")
    bflf = _ev(title="Pirate Snow Ball", venue="Museum of London Docklands", source="Big Fish Little Fish",
               url="https://bigfishlittlefish.co.uk/event/pirate-snow-ball")
    with R.disabled():
        assert len(dedupe_cross_source([museum, bflf])) == 2          # old substring logic misses it
    out = dedupe_cross_source([museum, bflf])
    assert len(out) == 1 and out[0].source == "London Museum Docklands"
    assert any(a["source"] == "Big Fish Little Fish" for a in out[0].also_in)


def test_tidy_keeps_smithfield_and_docklands_apart():
    from src.tidy import dedupe_cross_source
    museum = _ev(title="Big Fish Little Fish pirate snowball family rave", venue="London Museum Docklands",
                 source="London Museum Docklands")
    other = _ev(title="Pirate Snow Ball", venue="London Museum", source="Big Fish Little Fish")
    with R.disabled():
        assert len(dedupe_cross_source([museum, other])) == 1         # old: substring = same venue
    assert len(dedupe_cross_source([museum, other])) == 2


def test_media_venue_eq_uses_registry():
    from src.media.match import venue_eq, venue_map_eq
    assert venue_eq("Hampstead Heath", "Hampstead Theatre") is False
    with R.disabled():
        assert venue_eq("Hampstead Heath", "Hampstead Theatre") is True    # the old bug
    assert venue_eq("Museum of London Docklands", "London Museum Docklands") is True
    assert venue_map_eq("Palace Theatre", "Victoria Palace Theatre") is False
    assert not venue_eq("Covent Garden", "Garden Museum")


def test_real_registry_design_museum_pages():
    for s in ("Design Museum ‹p2›", "Design Museum Talks", "Design Museum Future Exhibitions"):
        assert R.resolve(s, "https://designmuseum.org/x", s, "london").venue_id == "design-museum", s


def test_venue_config_shim():
    from src.config import VenueConfig
    v = VenueConfig(name="Design Museum Talks", url="https://designmuseum.org/whats-on/talks")
    assert v.registry_venue_id() == "design-museum"
    assert VenueConfig(name="X", url="https://x.org", venue_id="x-place").registry_venue_id() == "x-place"
    with pytest.raises(ValueError):
        VenueConfig(name="X", url="https://x.org", venue_id="Not A Slug")


def test_registry_files_load_with_unique_ids():
    reg = R.load_dir()
    cities = {v.city for v in reg.venues.values()}
    assert {"london", "moscow", "cambridge", "oxford", "bournemouth"} <= cities
    assert all(s.venue_id is None or s.venue_id in reg.venues for s in reg.sources.values())


def test_performer_nonplace_never_resolves_to_a_place():
    reg = R.build({"x": ([
        {"id": "playhouse", "name": "Oxford Playhouse", "kind": "theatre"},
        {"id": "bach-choir", "name": "Oxford Bach Choir", "status": "nonplace", "domains": ["bachchoir.test"]},
    ], [{"source": "Oxford Bach Choir", "venue_id": "bach-choir"}])})
    own = reg.resolve("Oxford Bach Choir", "https://bachchoir.test/e", "Oxford Bach Choir")
    assert own.method == "nonplace" and own.venue_id is None
    assert reg.resolve("", "https://bachchoir.test/e", "Oxford Bach Choir").venue_id is None
    named = reg.resolve("Oxford Playhouse", None, "Oxford Bach Choir")
    assert named.venue_id == "playhouse"                       # stated venue still resolves
    assert reg.same_place(own, named) is None                 # never "different place"
