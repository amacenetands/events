"""Deterministic post-pass over ALL events (LLM, JSON-LD, adapter-direct).

Single choke point: main.run_pipeline calls classify(scraped) right after the
sources are gathered (and run_query re-applies it to stored rows). Never drops events.

category / audience / min_age / time are resolved by **precedence** over candidate values,
each tagged with its origin (models.ORIGINS; Event.prov keeps the winner's origin):

    stated > structured > title_kw > llm > (no recorded origin) > venue_default

- stored facts: the row's own value when its prov says stated/structured/llm/venue_default
  (build.py); a non-default value without prov (pre-v4 rows, API/media sources) ranks just
  above venue_default;
- stated: explicit wording in the title/description ("18+", "ages 5-11", "12 and under", "7.30pm");
- title_kw: phrase rules on title/description, read in the context of the venue (kind / category
  hint / children's venue): "Family Fun Day" = family but a play called "Family" is not;
  "play" at a museum or park is a play session (activity), at a theatre a show;
- venue_default: category_hint, children's venues (FAMILY_VENUES, hint kids).

title_kw values are re-derived on every run (stored title_kw origins are dropped first), so
the pass is idempotent and rule changes need no recrawl. Earlier versions overwrote values
with per-venue-type exceptions ("a museum's exhibition default is weak"); precedence replaces them.
"""
from __future__ import annotations
import re
from collections import defaultdict
from dataclasses import dataclass
from .models import Event, norm_category, parse_time

# --- provenance ----------------------------------------------------------------
_UNKNOWN = "?"          # non-default value without a recorded origin (pre-v4 rows, API sources)
RANK = {"stated": 0, "structured": 1, "title_kw": 2, "llm": 3, _UNKNOWN: 3.5, "venue_default": 4}
_DERIVED = frozenset({"title_kw"})      # re-derived each run: a stored one is dropped
_DEFAULTS = {"category": "other", "audience": "all", "min_age": None, "time": None}


def _stored(e: Event, f: str) -> list[tuple]:
    """The row's own value as a candidate: [(value, origin)] or []."""
    v, o = getattr(e, f), e.prov.get(f)
    if o in _DERIVED:
        return []
    if o:
        return [(v, o)]
    return [] if v == _DEFAULTS[f] else [(v, _UNKNOWN)]


def resolve(cands: list[tuple]) -> tuple:
    """(value, origin) of the strongest candidate (earliest on a tie); (None, None) when empty."""
    if not cands:
        return None, None
    return min(enumerate(cands), key=lambda ic: (RANK[ic[1][1]], ic[0]))[1]


# --- audience ---------------------------------------------------------------
_ADULT_STRONG = re.compile(r"(?<![\d])(?:18|21)\s?\+|\b(?:over[- ]18s?|adults?[- ]only|strictly adults)\b", re.I)
_ADULT_WEAK = re.compile(r"\b(lates?|wine|cocktails?|martinis?|prosecco|after[- ]hours|bottomless)\b|(?<!young )\badults?\b", re.I)
_KIDS_T = re.compile(
    r"\b(?:toddlers?|babies|tots|storytimes?|story[- ]time|nursery|pre-?school|little ones|rhyme[- ]?time|"
    r"under[- ]?\d+'?s|children['’]s|kids['’]|kid['’]s|kids club|for kids|for children|"
    r"(?:baby|babies|toddlers?)\s+(?:and\s+toddler\s+)?(?:class(?:es)?|sensory|rhymes?|music|sessions?|club|time|group|yoga|disco|signing)|"
    r"(?:class(?:es)?|sensory|rhymes?|music|sessions?|club)\s+for\s+(?:babies|toddlers)|"
    r"ages?\s*\d+|age\s*\d+\s*\+|\d+\s*\+\s*yrs?|for \d+\s?(?:-|–|to)\s?\d+s?)(?!\w)", re.I)
_PRIVATE = re.compile(
    r"\b(?:gcse|a[- ]levels?|ks[1-5]|key stage [1-5]|cpd|educators?|members['’]? only|private hire|private (?:guided )?tours?|corporate|"
    r"members['’]? (?:(?:closing|opening|early|exclusive|private|morning|evening|late)\s+)*(?:weekend\s+)?(?:views?|viewings?|previews?|events?|evenings?|mornings?|hours?|tours?)|"
    r"disabled students['’]? allowance|student finance|prospective students|(?:for|to) (?:current )?students only|applicants?['’]? (?:day|event|session)|"
    r"school (?:groups?|parties|trips?|visits?|bookings?)|schools?\s*(?:&|and)\s*colleges?|(?:for|to) schools?|schools? only|"
    r"colleges? groups?|(?:for|to) teachers?|teachers['’]? (?:preview|session|workshop|event|evening|training|resources?|pack|only)|"
    r"teachers only|trade (?:only|event|show|visit|visitors?|day|professionals?)|(?:for|to) the trade)\b", re.I)
# B2B trade shows (ExCeL: Data Centre World, DevOps Live, Cloud & Cyber Security Expo): an industry
# subject + a trade-fair format anywhere; at an exhibition/conference centre either one is enough
_B2B_SUBJ = re.compile(
    r"\b(?:data cent(?:re|er)s?|devops|cyber ?security|big data|fintech|martech|procurement|saas|confex|"
    r"event production|facilities management|cleaning show|tech show|pharma|logistics|supply chain|"
    r"childcare & education)\b", re.I)
_EXPO_T = re.compile(r"\b(?:expo|summit|congress|conference|convention|symposium|world|live|show|forum)\b", re.I)
_TRADE_T = re.compile(r"\b(?:trade (?:fair|expo)|industry (?:day|event|expo|conference)|"
                      r"for (?:industry )?professionals|professionals only)\b", re.I)


def _b2b(title: str, expo_venue: bool) -> bool:
    s, f = bool(_B2B_SUBJ.search(title)), bool(_EXPO_T.search(title))
    if _TRADE_T.search(title) or (s and f):
        return True
    return expo_venue and bool(re.search(r"\b(?:expo|summit|congress|conference|convention|symposium)\b|"
                                         r"\bconfex\b", title, re.I))
_EXPO_VENUE = re.compile(r"\b(?:excel|olympia|exhibition cent(?:re|er)|conference cent(?:re|er)|"
                         r"business design centre|qeii)\b", re.I)
_ONLINE = re.compile(r"\b(?:webinar|online[- ]only|online event|lecture recordings?|recorded (?:taster )?lectures?|recording available|on[- ]demand|live[- ]?stream(?:ed)? only|virtual(?!\s+reality)|zoom)\b|^\s*online\b|\(online\)", re.I)
_ONLINE_T = re.compile(r"\b(?:live-?stream(?:ed)?|online|virtual(?!\s+reality)|webinar|zoom)\b", re.I)
# venue that is a list of towns (touring show / exhibition elsewhere), e.g. "Cheltenham, Petworth, Rugby"
_TOWN_LIST = re.compile(r"^[A-Z][a-z]+(?: [A-Z][a-z]+)?(?:, [A-Z][a-z]+(?: [A-Z][a-z]+)?){2,}$")


def _city_re(city: str | None) -> re.Pattern:
    from .config import get_city
    c = get_city(city)
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w) for w in {c.name, c.display_name}) + r")(?!\w)", re.I)


def is_elsewhere(e, city: str | None = None) -> bool:
    """Event listed at touring venues (a list of towns) not naming `city` (default city),
    rather than at the source venue."""
    v = (e.venue or "").strip()
    return (bool(_TOWN_LIST.match(v)) and not _city_re(city).search(v)
            and v.lower() != (e.source or "").lower())


_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}\b", re.I)
_IN_PERSON = re.compile(r"\b(?:hybrid|in[- ]person|on[- ]?site|in the (?:gallery|museum|theatre|hall))\b", re.I)

# "family" as an audience marker: next to an event-format noun ("Family Fun Day", "family rave",
# "Family Christmas Concerts" — up to two modifiers between), "Family: …", "(family)", "for families".
# Not: a name or theme ("The Addams Family", "Family Recipe", "Death in the Family", "Lighthouse Family").
_FAM_NOUN = (
    r"(?:fun|days?|festivals?|concerts?|shows?|workshops?|tours?|trails?|activ\w*|crafts?|crafting|"
    r"story\s?times?|story[- ]?telling|stories|cinema|films?|screenings?|movies?|discos?|raves?|ceilidhs?|"
    r"sing[- ]?(?:alongs?|songs?)|carols?|classics|matin[eé]es?|sessions?|clubs?|sundays?|saturdays?|weekends?|"
    r"mornings?|afternoons?|events?|games|gaming|dances?|tickets?|friendly|explorers?|backpacks?|guides?|"
    r"galler(?:y|ies)|rooms?|spaces?|areas?|zones?|corners?|stations?|hubs?|yoga|discovery|picnics?|"
    r"performances?|panto(?:mime)?s?|opera|ballet|proms?|theatre|shakespeare|jukebox|celebrations?|"
    r"part(?:y|ies)|portraits?|swims?|walks?|science|lates?|open days?|takeovers?|quiz(?:zes)?|bingo|"
    r"music|songs?|recitals?|orchestra|services?|communion|eucharist|art|arts|learning|programmes?|"
    r"experiences?|adventures?|trips?|courses?|classes|exhibitions?|displays?|labs?|studios?|fairs?|"
    r"fetes?|safaris?|hunts?|information|freestyle|knees?[- ]ups?|\w{3,}ing)")
_GAP = r"(?:(?!(?:in|of|the|and|at|for|a|an|to|on|with|by|from|is|was|her|his|their|my|our)\b)[\w'’]+[- ]){0,2}"
_FAMILY_POS = re.compile(
    r"\bfamil(?:y|ies)[- ]" + _GAP + _FAM_NOUN + r"\b"
    r"|^\s*famil(?:y|ies)\s*[:\-–—|]|\(famil(?:y|ies)\)|\bfor\s+(?:all\s+the\s+|the\s+(?:whole\s+)?)?famil(?:y|ies)\b"
    r"|\bhalf[- ]term\b|\bkids?\s+(?:and|&)\s+(?:families|parents|grown[- ]?ups|carers)\b"
    r"|\b(?:families|parents)\s+(?:and|&)\s+(?:kids|children|carers)\b|\bfamilies\s+welcome\b"
    r"|\b(?:adults?|parents?|grown[- ]ups?|carers?)\s+(?:and|&|\+)\s+(?:child|children|kids?|toddlers?|bab(?:y|ies)|little ones)\b"
    r"|\b(?:child|children|kids?|toddlers?|bab(?:y|ies))\s+(?:and|&|\+)\s+(?:adults?|parents?|grown[- ]ups?|carers?)\b", re.I)
# "family" as a name or theme, not the audience: the head noun of a title segment ("Lighthouse
# Family", "Spiritual Family", "Death in the Family"), after the/her/in ("The McKenna Family in
# Concert"), or the whole title ("Family"). Other non-format uses ("Family Recipe") count only at
# performance venues and bars, where a show title is the usual reading.
_FAMILY_WORD = re.compile(r"\bfamil(?:y|ies)\b", re.I)
_FAMILY_NAME = re.compile(
    r"\bfamil(?:y|ies)\s*(?:$|[:\-–—|(),!?.])|\b(?:the|her|his|my|our|their|your|in|a)\s+famil(?:y|ies)\b"
    r"|\bthe\s+(?-i:[A-Z])[\w'’]+\s+famil(?:y|ies)\b"
    r"|^\s*(?:the\s+)?famil(?:y|ies)\s+\w+\s*$", re.I)
_KIDS_D = re.compile(
    r"\b(for (?:kids|children|toddlers|babies|ages?\s*\d)|ages?\s*\d+|aged \d+|under[- ]?\d+'?s|toddlers?|storytime)\b", re.I)
_FAMILY_D = re.compile(r"\b(family[- ](?:friendly|workshop|activity|activities|event|show|fun|day|session)|for (?:the )?(?:whole )?famil(?:y|ies))\b", re.I)
# general-audience formats: a pub quiz or an adult course at a park is not a children's event even
# when the venue's default audience is kids (not applied at children's venues)
_GENERAL_T = re.compile(
    r"\b(?:(?:pub )?quiz(?:zes)?|karaoke|bingo|happy hour|six nations|6 nations|world cup|premier league|"
    r"football|rugby|darts|live sport|sports? screenings?|courses?|photography|bird ?(?:walks?|watching|ing)|"
    r"birdsong|birder|networking|book club|life drawing|speed dating|supper club|beer|gin|whisky)\b", re.I)
# admission / pricing wording about children is not the audience ("Under 16s must be accompanied")
_ADMISSION = re.compile(
    r"\b(?:under[- ]?\d{1,2}['’]?s?|children|kids|child(?:ren)?\s+under\s+\d{1,2})\s+"
    r"(?:(?:must|should|need to|needs to|have to|to)\s+be\s+)?accompanied\b[^.;/]*"
    r"|\b(?:under[- ]?\d{1,2}['’]?s?|children|kids)\s+(?:go|enter|are|get in)\s+free\b"
    r"|\bfree\s+(?:for|entry for|admission for)\s+(?:under[- ]?\d{1,2}['’]?s?|children(?:\s+under\s+\d{1,2})?|kids)\b"
    r"|\bnot suitable for\b[^.;]*", re.I)
_NOT_UNDER = re.compile(r"\bnot suitable for (?:children )?(?:under[- ]?|aged under )(\d{1,2})['’]?s?\b", re.I)
_AGE_PLUS = re.compile(r"\b(\d{1,2})\s?\+(?!\d)")

# Venues whose whole programme is for children (matched on lower-case source/venue)
FAMILY_VENUES = ("polka", "unicorn", "little angel", "discover story", "primary times", "puppet", "horniman kids")
# venue types whose `category_hint: kids` is a crawl focus, not a fact about every event
_MIXED_TYPES = frozenset({"park", "garden", "farm", "nature", "pub", "bar", "food-hall", "pier", "library",
                          "attraction", "marina", "venue"})
_NIGHTLIFE_TYPES = frozenset({"pub", "bar", "food-hall", "club"})

# --- kind -------------------------------------------------------------------
_DAYS = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?s?"
_RECUR_D = re.compile(rf"\bevery\s+{_DAYS}\b", re.I)   # description: strong pattern only
_OPEN_BEFORE = re.compile(r"\b(?:open|opens|opening|closed)\b[^.;]{0,25}$", re.I)
_RECUR = re.compile(rf"\b(every\s+(?:{_DAYS}|day|week|weekend|morning|afternoon|evening|month)|daily|weekly|each\s+{_DAYS}|{_DAYS}\s+(?:and|&)\s+{_DAYS}\s+(?:weekly|each week)|select\s+{_DAYS})\b", re.I)

# --- time -------------------------------------------------------------------
_TIME_COLON = re.compile(r"(?<![\d£$€.,:])(\d{1,2}:[0-5]\d)(?:\s?(am|pm))?(?![\d:])", re.I)
_TIME_AMPM = re.compile(r"(?<![\d£$€.,:])(\d{1,2}(?:[.:][0-5]\d)?)\s?(am|pm)\b", re.I)
_TIME_CUE = re.compile(r"\b(?:at|from|doors|starts?|begins?|@)\s+(\d{1,2}\.[0-5]\d)(?![\d.])", re.I)

# --- category -----------------------------------------------------------------
_DAYS_RE = r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
# kids play session, not a stage play: "Play Saturdays", "SEND Play", "Early Years Sensory Play",
# "play space", "Festive Soft Play", "Play After School", "Play Tuesdays (under 5s)"
_KIDS_PLAY = re.compile(
    r"\b(?:soft|messy|sensory|send|baby|babies|toddlers?|tots|early years|imaginative|free|outdoor)\s+play\b"
    r"|\bstay\s+(?:and|&|n['’]?)\s+play\b|\bplay\s+(?:sessions?|spaces?|time|area|club|group|after school|days?|"
    r"zone|corner|room|" + _DAYS_RE + r")\b|\bplay\s?groups?\b", re.I)
# activity: play sessions, clubs, drop-ins, trails, fun days, story/rhyme times
_ACTIVITY_T = re.compile(
    _KIDS_PLAY.pattern +
    r"|\bdrop[- ]?ins?\b|\btrails?\b|\bfun\s+days?\b|\bactivit(?:y|ies)\b"
    r"|\bfamily\s+(?:fun|days?|sundays?|saturdays?|weekends?|crafts?|crafting|stations?|corners?)\b"
    r"|\b(?:kids|children['’]?s?|family|toddlers?|baby|homework|lego|craft|coding|code|chess|science|nature|"
    r"forest|wildlife|holiday|after[- ]school|breakfast|explorers?)\s+clubs?\b"
    r"|\bstory\s?times?\b|\brhyme\s?times?\b|\bcraft\s+(?:club|corner|table|sessions?|" + _DAYS_RE + r")\b", re.I)
_PLAY_T = re.compile(r"\bplay\b", re.I)
_THEATRE_T = re.compile(r"\b(theatre|play|musical|puppet(?:s|ry)?|panto(?:mime)?|(?:family|puppet|magic) show)\b", re.I)
# at a museum/gallery/park "theatre"/"play" in a title is a topic or a play session, not a show
_SHOW_T = re.compile(r"\b(musical|puppet(?:s|ry)?|panto(?:mime)?|(?:family|puppet|magic) show)\b", re.I)
_CAT_KW = [
    # a class to take ("Acting Class", "class for ages 50+"), not "Third Class" / "Class Ceiling" / "Class Act"
    ("workshop", re.compile(r"\bworkshops?|master ?class|\b(?:\w+ing|dance|art|arts|yoga|music|drama|fitness|fit|"
                            r"movement|craft|pottery|language|cookery|life|baby|toddler|exercise|ballet|salsa|swing|"
                            r"tap|pilates|zumba|flamenco|sensory|stretch|barre)\s+class(?:es)?\b"
                            r"|\bclass(?:es)?\s+for\b|^\s*class(?:es)?\s*:", re.I)),
    ("activity", _ACTIVITY_T),
    ("tour", re.compile(r"\btours?\b", re.I)),
    ("talk", re.compile(r"\b(talks?|lectures?|in conversation|panel|q&a)\b", re.I)),
    ("film", re.compile(r"\b(screening|film|cinema)\b", re.I)),
    ("comedy", re.compile(r"\b(comedy|stand-?up)\b", re.I)),
    ("concert", re.compile(r"\b(concert|recital|orchestra|quartet|live music|gig|raves?|disco)\b", re.I)),
    ("exhibition", re.compile(r"\bexhibition\b", re.I)),
    ("festival", re.compile(r"\bfestival\b", re.I)),
    ("theatre", _THEATRE_T),
]
_PERF = frozenset({"concert", "theatre", "comedy", "film", "festival"})
_FORMAT = frozenset({"workshop", "talk", "tour", "activity"})     # what you do, not what it is about
_EXHIBIT_T = re.compile(r"\b(exhibitions?|display|gallery|installation|collection)\b", re.I)
# a museum event led by a named role is a talk: "Join Librarian Anna McAlaney to explore …"
_TALK_D = re.compile(r"\bjoin\s+(?:our\s+|the\s+)?(?:curators?|librarians?|archivists?|historians?|authors?|"
                     r"conservators?|lecturers?|researchers?|dr\.?|professors?|prof\.?)\b", re.I)


# --- venue context -------------------------------------------------------------

@dataclass(frozen=True)
class VenueCtx:
    hint: str = "other"           # category_hint
    group: str | None = None      # perform | collect | outdoor | church | nightlife | area | None
    kids_only: bool = False       # the whole programme is for children
    expo: bool = False            # exhibition / conference centre


_hints: dict[str, str] | None = None
_venues: dict[str, VenueCtx] | None = None


def _site_hints() -> dict[str, str]:
    """{venue name (lower): category_hint} from the sites files."""
    global _hints
    if _hints is None:
        _hints = {}
        try:
            from . import config
            for v in config.all_venues():
                if v.category_hint:
                    _hints[v.name.lower()] = v.category_hint
        except Exception:
            pass
    return _hints


def _group(vtype: str | None, name: str) -> str | None:
    from .registry import kind_group, word_kind
    if vtype in _NIGHTLIFE_TYPES:
        return "nightlife"
    return kind_group(vtype) or word_kind(name)


def venue_info_for(v) -> VenueCtx | None:
    """VenueCtx of a VenueConfig (built the same way as _venue_info's entries)."""
    try:
        kids_only = any(f in v.name.lower() for f in FAMILY_VENUES) or (
            v.category_hint == "kids" and v.type not in _MIXED_TYPES
            and _group(v.type, v.name) not in ("outdoor", "nightlife"))
        return VenueCtx(v.category_hint, _group(v.type, v.name), kids_only, bool(_EXPO_VENUE.search(v.name)))
    except Exception:
        return None


def _venue_info() -> dict[str, VenueCtx]:
    """{venue name (lower): VenueCtx} from the sites files (type, category_hint)."""
    global _venues
    if _venues is None:
        _venues = {}
        try:
            from . import config
            for v in config.all_venues():
                c = venue_info_for(v)
                if c is not None:
                    _venues[v.name.lower()] = c
        except Exception:
            pass
    return _venues


def venue_ctx(e: Event, info: dict[str, VenueCtx] | None = None) -> VenueCtx:
    """The event's venue context: its source's config, else its venue's, else from the names."""
    info = _venue_info() if info is None else info
    for k in ((e.source or "").lower(), (e.venue or "").lower()):
        if k in info:
            c = info[k]
            if not c.expo and _EXPO_VENUE.search(e.venue or ""):
                c = VenueCtx(c.hint, c.group, c.kids_only, True)
            return c
    low = f"{e.source} {e.venue}".lower()
    try:
        grp = _group(None, e.venue or "")
    except Exception:       # noqa: BLE001
        grp = None
    return VenueCtx("other", grp, any(f in low for f in FAMILY_VENUES), bool(_EXPO_VENUE.search(low)))


# --- ages ---------------------------------------------------------------------
_RANGE_AGE = re.compile(r"\b(?:ages?|aged|years?|yrs?|under|over)?\s*(\d{1,2})\s?(?:-|–|to)\s?(\d{1,2})\s?(?:s\b|\+|years?|yrs?|year[- ]olds?)", re.I)
_AGE_CTX = re.compile(r"\b(?:ages?|aged|from age)\s*(\d{1,2})\s?(?:(?:-|–|to)\s?(\d{1,2}))?\s?(\+)?", re.I)
_UNDER = re.compile(r"\b(\d{1,2})\s*(?:and|&)\s*under\b|\bunder[- ]?(\d{1,2})['’]?s\b", re.I)
_YOUNG_ADULT = re.compile(r"\b(?:1[6-9]|2\d)\s?(?:-|–|to)\s?(?:2\d|3\d)\s?s?\b(?!\s*(?:nov|dec|jan|feb|mar|apr|may|jun|jul|aug|sep|oct)\w*)", re.I)


def _age_span(text: str) -> tuple[int, int | None] | None:
    """(min_age, max_age|None) over every age statement in `text`: the lowest lower bound wins
    ("Children 12 and under, Young people 13+" → (0, 12): no minimum). Real values, no 18 cutoff."""
    spans: list[tuple[int, int | None]] = []
    for m in _AGE_CTX.finditer(text):
        spans.append((int(m.group(1)), int(m.group(2)) if m.group(2) else None))
    for m in _RANGE_AGE.finditer(text):
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo < hi:
            spans.append((lo, hi))
    for m in _AGE_PLUS.finditer(text):
        if int(m.group(1)) < 16:
            spans.append((int(m.group(1)), None))
    for m in _NOT_UNDER.finditer(text):
        spans.append((int(m.group(1)), None))
    # "12 and under" opens the event to every age below; an "under-10s" label only when nothing
    # more specific is said ("WOW Under-10s: Ages 6 & 7" is 6+). lo -1 = no minimum.
    for m in _UNDER.finditer(text):
        if m.group(1) or not spans:
            spans.append((-1, int(m.group(1) or m.group(2))))
    if not spans:
        return None
    lo, hi = min(enumerate(spans), key=lambda i_s: (i_s[1][0], i_s[0]))[1]
    return lo, hi


def _min_age(text: str) -> int | None:
    sp = _age_span(text)
    return sp[0] if sp and sp[0] >= 0 else None


def _norm_title(t: str) -> str:
    """Letters/digits in any script, casefolded ("Круглый стол «А»" keeps its Cyrillic)."""
    return re.sub(r"[\W_]+", " ", t.casefold()).strip()


_T_EXPR = r"(\d{1,2}(?:[.:][0-5]\d)?\s?(?:am|pm)|\d{1,2}[:.][0-5]\d)(?![\d.]*\d)"
_TIME_CUED = re.compile(r"\b(?:at|from|doors(?:\s+open)?|starts?|begins?|@)\s*" + _T_EXPR, re.I)


def _time_from(title: str, desc: str) -> str | None:
    """Explicit time in the title, else a cued time (at/from/doors/starts) in the description."""
    for rx in (_TIME_AMPM, _TIME_COLON):
        m = rx.search(title)
        if m:
            return parse_time(m.group(1) + (m.group(2) or ""))
    m = _TIME_CUE.search(title)
    if m:
        return parse_time(m.group(1))
    m = _TIME_CUED.search(desc)
    if m:
        return parse_time(m.group(1))
    return None


# --- field rules ----------------------------------------------------------------

def _audience(e: Event, title: str, desc: str, span, vc: VenueCtx, stored: list[tuple]) -> tuple[list, list]:
    """(audience candidates, min_age candidates) from the text; stored facts are passed in so a
    family wording does not contradict a stated "kids"."""
    text = f"{title} {desc}"
    lo, hi = span if span else (None, None)
    no_min = lo == -1
    if no_min:
        lo = 0
    adult_age = lo is not None and 16 <= lo <= 99
    teen_age = lo is not None and 12 <= lo < 16 and (hi is None or hi >= 16)
    fam_title = bool(_FAMILY_POS.search(title))
    fam_desc = bool(_FAMILY_D.search(desc))
    explicit_family = fam_title or fam_desc
    kt = _KIDS_T.search(title) or _KIDS_D.search(desc)
    if kt and re.match(r"(?:ages?|aged|\d)", kt.group(0), re.I) and (adult_age or teen_age):
        kt = None      # age wording that isn't for children
    aud: list[tuple] = []
    if _ADULT_STRONG.search(text):
        aud.append(("adult", "stated"))
    elif adult_age and not explicit_family:
        aud.append(("adult", "stated"))
    elif kt:
        aged = bool(re.match(r"(?:ages?|aged|age|\d|under)", kt.group(0), re.I))
        aud.append(("all", "stated") if teen_age and not explicit_family else ("kids", "stated" if aged else "title_kw"))
    elif explicit_family:
        if not any(v == "kids" for v, _ in stored):     # kids ⊂ family: no contradiction
            aud.append(("family", "title_kw"))
    elif not vc.kids_only and _ADULT_WEAK.search(title):
        aud.append(("adult", "title_kw"))
    elif not vc.kids_only and (_GENERAL_T.search(title) or _b2b(title, vc.expo)):
        aud.append(("all", "title_kw"))
    elif not vc.kids_only and _FAMILY_WORD.search(title) and (
            _FAMILY_NAME.search(title) or vc.group in ("perform", "nightlife")):
        aud.append(("all", "title_kw"))       # "Family" as a name/theme, not the audience
    ages: list[tuple] = []
    best = resolve(aud + stored)[0] or "all"
    if no_min:
        ages.append((None, "stated"))
    elif lo is not None and best in ("kids", "family", "adult") and (best != "adult" or adult_age):
        ages.append((lo, "stated"))
    elif best == "adult" and re.search(r"\b18\s?\+|over[- ]18", text, re.I):
        ages.append((18, "stated"))
    return aud, ages


def _category(e: Event, title: str, desc: str, kind: str, vc: VenueCtx, stored: list[tuple],
              aud: str = "all") -> list[tuple]:
    """title_kw category candidates, read in the venue's context."""
    base, base_o = resolve(stored)
    weak = base_o in (_UNKNOWN, "venue_default", None)
    grp = vc.group or ("collect" if weak and base == "exhibition" else None)
    play_is_activity = grp in ("collect", "outdoor") or vc.kids_only and grp != "perform"
    new = None
    for c, rx in _CAT_KW:
        if c == "theatre" and grp in ("collect", "outdoor"):
            rx = _SHOW_T               # "Elizabethan Theatre", "Creative Creatures Play" at a museum
        if rx.search(title):
            new = c
            break
    if new is None and play_is_activity and _PLAY_T.search(title):
        new = "activity"
    if new is None and kind != "run" and base in (None, "other", "exhibition") and _TALK_D.search(desc):
        new = "talk"
    if new is None or new == base:
        return [(new, "title_kw")] if new else []
    if base == "comedy" and base_o in ("llm", _UNKNOWN) and new != "activity":
        return []                      # "What I Talk About When I Run About": a comedian's show title
    if base in _PERF and base_o in ("llm", _UNKNOWN, "venue_default"):
        if new in _PERF | {"tour", "exhibition"}:
            return []                  # "Theatre of Voices" at a concert hall, a band's "tour", "Exhibition On Screen"
        if new == "activity" and not (_KIDS_PLAY.search(title) or aud in ("kids", "family")):
            return []                  # "Paranormal Activity", "Heritage Trail Documentary"
    if base == "exhibition" and new in _PERF and _EXHIBIT_T.search(title):
        return []                      # "Display: concert posters"
    if base in _FORMAT and new in _PERF | {"exhibition"} and base_o in ("llm", _UNKNOWN):
        return []                      # "School of Comedy" class, "Exhibition design" course: the topic
    if base == "film" and new == "talk" and base_o in ("llm", _UNKNOWN):
        return []                      # "Souls Adrift + Q&A": a screening with a Q&A
    return [(new, "title_kw")]


def _venue_defaults(vc: VenueCtx) -> list[tuple]:
    if vc.kids_only or vc.hint == "kids":
        return [("family", "venue_default")]
    return []


def _set(upd: dict, prov: dict, e: Event, f: str, val, origin) -> None:
    """Record a resolved field: value (when changed) + origin (None origin: no prov entry)."""
    if val != getattr(e, f):
        upd[f] = val
    if origin in (None, _UNKNOWN):
        prov.pop(f, None)
    else:
        prov[f] = origin


def _classify_one(e: Event, info: dict[str, VenueCtx] | None = None) -> dict:
    upd: dict = {}
    prov = dict(e.prov)
    title, desc = e.title or "", e.description or ""
    desc_c = _ADMISSION.sub(" ", desc)
    vc = venue_ctx(e, info)
    span = _age_span(f"{title} {_ADMISSION.sub(' ', desc)} {' '.join(m.group(0) for m in _NOT_UNDER.finditer(desc))}")

    # audience + min_age
    st_aud = _stored(e, "audience")
    aud_c, age_c = _audience(e, title, desc_c, span, vc, st_aud)
    aud, aud_o = resolve(aud_c + st_aud + _venue_defaults(vc))
    _set(upd, prov, e, "audience", aud or "all", aud_o)
    st_age = _stored(e, "min_age")
    age, age_o = resolve(age_c + st_age)
    _set(upd, prov, e, "min_age", age, age_o)

    # kind
    kind = e.kind
    if kind == "run" and e.end_date and e.end_date <= e.date:
        kind = "one_off"
        upd["end_date"] = None
    if kind == "one_off":
        m = _RECUR.search(title)
        if not m:
            m = _RECUR_D.search(desc)
            if m and _OPEN_BEFORE.search(desc[:m.start()]):
                m = None
        if m:
            kind = "recurring"
            upd["recurrence"] = e.recurrence or m.group(0).lower()
    if kind != e.kind:
        upd["kind"] = kind

    # time: fill only (a stated time in the title / a cued one in the description)
    if e.time is None and kind != "run":
        t = _time_from(title, desc)
        if t:
            _set(upd, prov, e, "time", t, "stated")

    # visibility
    if e.public and (_PRIVATE.search(f"{title} {desc}") or _b2b(title, vc.expo)):
        upd["public"] = False
    text = f"{title} {desc}"
    if not e.online and (_ONLINE.search(text) or _ONLINE_T.search(title)) and not _IN_PERSON.search(text):
        upd["online"] = True
    if _POSTCODE.search(e.venue or "") or len(e.venue or "") > 60:
        upd["venue"] = e.source or e.venue[:60]

    # category
    st_cat = _stored(e, "category")
    cat, cat_o = resolve(_category(e, title, desc, kind, vc, st_cat, aud or "all") + st_cat)
    _set(upd, prov, e, "category", norm_category(cat), cat_o)

    if prov != e.prov:
        upd["prov"] = prov
    return upd


def classify(events: list[Event]) -> list[Event]:
    info = _venue_info()
    out: list[Event] = []
    for e in events:
        try:
            upd = _classify_one(e, info)
            out.append(e.model_copy(update=upd) if upd else e)
        except Exception:
            out.append(e)
    # same title+venue on >=3 distinct dates in this run -> recurring series
    groups: dict[tuple, set] = defaultdict(set)
    for e in out:
        if e.kind == "one_off":
            groups[(_norm_title(e.title), (e.venue or "").lower())].add(e.date)
    multi = {k for k, ds in groups.items() if k[0] and len(ds) >= 3}   # "" title never groups
    if multi:
        out = [
            e.model_copy(update={"kind": "recurring", "recurrence": e.recurrence or "multiple dates"})
            if e.kind == "one_off" and (_norm_title(e.title), (e.venue or "").lower()) in multi else e
            for e in out
        ]
    return out
