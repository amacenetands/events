from pydantic import BaseModel, field_validator, model_validator
from datetime import date
from typing import NamedTuple, Optional, Literal
import hashlib
import re

Category = Literal["concert", "theatre", "exhibition", "talk", "workshop", "tour", "film", "comedy", "festival",
                   "activity", "other"]
Kind = Literal["one_off", "run", "recurring"]
Audience = Literal["kids", "family", "adult", "all"]

# activity: play sessions, soft play, clubs, drop-ins, trails, fun days (not a show, not a class)
CATEGORIES = ("concert", "theatre", "exhibition", "talk", "workshop", "tour", "film", "comedy", "festival",
              "activity", "other")

# Field provenance (pipeline v4 §2.4): where a resolved category/audience/min_age/time came from.
# Precedence (classify): stated > structured > title_kw > llm > venue_default.
#   stated        the source states it for this event (card/detail label, "Ages 5-11", "18+", "7.30pm")
#   structured    machine-readable source data (JSON-LD, Spektrix, JSON APIs, ICS)
#   title_kw      our phrase rules on title/description ("Family Fun Day", "soft play", "workshop")
#   llm           the extraction model's label
#   venue_default the venue config (category_hint, children's venue, fix.time_default)
Origin = Literal["stated", "structured", "title_kw", "llm", "venue_default"]
ORIGINS = ("stated", "structured", "title_kw", "llm", "venue_default")
ORIGIN_CONFIDENCE = {"stated": 0.95, "structured": 0.85, "title_kw": 0.7, "llm": 0.6, "venue_default": 0.3}
PROV_FIELDS = ("category", "audience", "min_age", "time")
_CAT_ALIASES = {
    "lecture": "talk", "talks": "talk", "gallery": "exhibition", "exhibitions": "exhibition",
    "music": "concert", "gig": "concert", "concerts": "concert", "performance": "theatre",
    "play": "theatre", "dance": "theatre", "cinema": "film", "screening": "film",
    "workshops": "workshop", "class": "workshop", "tours": "tour", "festivals": "festival",
    "stand-up": "comedy", "standup": "comedy", "activities": "activity",
}


def norm_category(v) -> str:
    c = str(v or "other").strip().lower()
    c = _CAT_ALIASES.get(c, c)
    return c if c in CATEGORIES else "other"


# Box-office genre/art-form labels ("Classical Music", "Screening - Film", "Theatre & Dance").
# First hit wins, so film beats talk ("Talk + Screening") and concert beats theatre ("Opera in concert").
_CAT_WORDS = [
    ("film", r"films?|cinema|screenings?|movies?"),
    ("comedy", r"comedy|stand-?up"),
    ("talk", r"talks?|lectures?|in conversation|debate|panel"),
    ("workshop", r"workshops?|masterclass(?:es)?|classes"),
    ("activity", r"activit(?:y|ies)|play sessions?|soft play|drop-?ins?|trails?"),
    ("tour", r"tours?"),
    ("exhibition", r"exhibitions?|visual arts?|installation"),
    ("concert", r"concerts?|classical|orchestral|orchestra|choral|choir|chamber|recital|jazz|"
                r"contemporary music|music|gig|opera in concert"),
    ("festival", r"festival"),
    ("theatre", r"theatre|theater|dance|ballet|opera|musical|circus|puppetry|immersive|cabaret|panto(?:mime)?"),
]
_CAT_WORD_RX = [(c, re.compile(r"\b(?:" + p + r")\b", re.I)) for c, p in _CAT_WORDS]


def category_from_text(v) -> str:
    """Category of a free-text genre label: exact alias first, then the first keyword hit; 'other'."""
    c = norm_category(v)
    if c != "other" or not isinstance(v, str):
        return c
    for cat, rx in _CAT_WORD_RX:
        if rx.search(v):
            return cat
    return "other"


def clean_text(v):
    """html.unescape (repeatedly: &amp;#038;) + strip tags; <br> -> ' / '."""
    import re, html
    if not isinstance(v, str):
        return v
    if "&" not in v and "<" not in v:
        return v
    for _ in range(3):
        u = html.unescape(v)
        if u == v:
            break
        v = u
    v = re.sub(r"\s*<\s*br\s*/?\s*>\s*", " / ", v, flags=re.I)
    v = re.sub(r"</?[a-zA-Z][^<>]*>", "", v)
    return re.sub(r"[ \t]+", " ", v).strip()


def parse_time(v):
    import re
    if not v:
        return None
    v = str(v).strip().lower()

    # named times
    if v in ("noon", "midday"):
        return "12:00"
    if v == "midnight":
        return "00:00"

    # extract HH[:.]MM and optional am/pm
    # handles: "7pm", "7:30pm", "7.30pm", "7 pm", "7:30 pm", "19:30", "19.30"
    m = re.match(r"(\d{1,2})(?:[:\.](\d{2}))?\s*(am|pm)?", v)
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2)) if m.group(2) else 0
    period = m.group(3) or ""

    if period == "pm" and h != 12:
        h += 12
    elif period == "am" and h == 12:
        h = 0
    elif not period and h > 23:
        return None

    if h > 23 or mi > 59:
        return None
    return f"{h:02d}:{mi:02d}"


class FieldProv(NamedTuple):
    value: object
    origin: Optional[str]       # None: default value, or set before provenance was recorded
    confidence: Optional[float]


def is_series(e: "Event") -> bool:
    """A weekly programme: kind recurring with weekdays, bounded or open (normalize.series_kind).
    Query/rank treat series like runs (no seen-history filter, untimed kept, no one-off seat)."""
    return e.kind == "recurring" and bool(e.byday)


def is_ongoing(e: "Event") -> bool:
    """A run or a weekly series (not a one-off or a dated instance)."""
    return e.kind == "run" or is_series(e)


class Event(BaseModel):
    title: str
    venue: str
    date: date
    end_date: Optional[date] = None
    time: Optional[str] = None  # "19:30"
    category: Category = "other"
    kind: Kind = "one_off"          # one_off | run (start+end) | recurring (repeating series)
    audience: Audience = "all"      # kids | family | adult | all
    min_age: Optional[int] = None
    recurrence: Optional[str] = None  # "Saturdays", "daily 11:00"
    date_undetermined: bool = False  # date/range couldn't be pinned — show in TBC section
    url: str
    description: Optional[str] = None
    price: Optional[str] = None
    source: str = ""
    public: bool = True    # False: schools/members/trade/private-hire only (set by classify)
    online: bool = False   # True: webinar / livestream only (set by classify)
    # v3 fields — defaulted so stored event_json rows without them still load
    byday: Optional[list[int]] = None   # run/recurring: session weekdays, 0=Mon..6=Sun
    sessions_known: bool = True         # False: multi-day range with no weekday/session info
    start_known: bool = True            # False: "on now until X"; `date` = earliest known/assumed day
    sold_out: bool = False              # every listed session sold out
    times_vary: bool = False            # sessions start at several times; `time` = the earliest
    raw_date: Optional[str] = None      # date text as found on the page (debug/eval)
    date_inconsistent: bool = False     # written weekday disagrees with the date (eval only; not shown)
    exdates: Optional[list[date]] = None   # run/series days excluded ("closed 25 Dec"); never sessions
    # media/newsletter leads (src/media): a lead not matched to a venue/organiser row is shown
    # flagged; any row merged by tidy keeps the other sources' links as "also covered by"
    unconfirmed: bool = False
    also_in: list[dict] = []            # [{source, url}] from merged duplicates, best first
    flags: list[str] = []               # src/validate.py: time_implausible, range_inverted, run_too_long, ...
    # {field: origin} for category/audience/min_age/time (ORIGINS); a field without an entry has its
    # default value or predates provenance. The field itself stays the resolved value.
    prov: dict[str, str] = {}

    def field_prov(self, name: str) -> FieldProv:
        """(value, origin, confidence) of a provenance-tracked field."""
        o = self.prov.get(name)
        return FieldProv(getattr(self, name), o, ORIGIN_CONFIDENCE.get(o) if o else None)

    # Derived, read-only compat views (old code/cached JSON used these as fields)
    @property
    def is_one_off(self) -> bool:
        # a recurring series expanded to dated instances (no end_date) acts as one-off downstream
        return self.kind == "one_off" or (self.kind == "recurring" and self.end_date is None and not self.byday)

    @property
    def is_kids(self) -> bool:
        return self.audience == "kids"

    @property
    def is_family(self) -> bool:
        return self.audience in ("kids", "family")

    @model_validator(mode="before")
    @classmethod
    def _compat(cls, d):
        if not isinstance(d, dict):
            return d
        d = dict(d)
        legacy_cat = str(d.get("category") or "").lower()
        is_one_off = d.pop("is_one_off", None)
        is_kids = d.pop("is_kids", None)
        is_family = d.pop("is_family", None)
        if not d.get("kind"):
            if is_one_off is False:
                d["kind"] = "run"
            else:
                d["kind"] = "one_off"
        elif d["kind"] not in ("one_off", "run", "recurring"):
            d["kind"] = "run" if is_one_off is False else "one_off"
        if d.get("audience") not in ("kids", "family", "adult", "all"):
            if is_kids or legacy_cat == "kids":
                d["audience"] = "kids"
            elif is_family:
                d["audience"] = "family"
            else:
                d["audience"] = "all"
        if legacy_cat == "kids":
            d["category"] = "other"
        else:
            d["category"] = norm_category(d.get("category"))
        pv = d.get("prov")
        if pv is not None:
            d["prov"] = ({k: v for k, v in pv.items() if k in PROV_FIELDS and v in ORIGINS}
                         if isinstance(pv, dict) else {})
        ma = d.get("min_age")
        if ma is not None:
            try:
                d["min_age"] = int(ma)
            except (TypeError, ValueError):
                d["min_age"] = None
        return d

    @field_validator("byday", mode="before")
    @classmethod
    def _byday(cls, v):
        if v is None:
            return None
        days = sorted({int(x) for x in v})
        if any(d < 0 or d > 6 for d in days):
            raise ValueError(f"byday out of range 0..6: {v!r}")
        return days or None

    @field_validator("title", "venue", "description", mode="before")
    @classmethod
    def _clean(cls, v):
        return clean_text(v)

    @field_validator("date", mode="before")
    @classmethod
    def parse_date(cls, v):
        if isinstance(v, str):
            from datetime import datetime
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d %B %Y", "%d %b %Y"):
                try:
                    return datetime.strptime(v, fmt).date()
                except ValueError:
                    continue
        return v

    @field_validator("time", mode="before")
    @classmethod
    def normalise_time(cls, v):
        return parse_time(v)

    def fingerprint(self) -> str:
        raw = f"{self.title.lower().strip()}|{self.venue.lower().strip()}|{self.date.isoformat()}"
        return hashlib.sha1(raw.encode()).hexdigest()[:16]

    def event_key(self) -> str:
        """Within-run dedup + events-table PK. Unlike fingerprint(), distinguishes
        matinee/evening on the same day. fingerprint() stays time-free for seen-history."""
        raw = (f"{self.title.lower().strip()}|{self.venue.lower().strip()}|"
               f"{self.date.isoformat()}|{self.time or ''}")
        return hashlib.sha1(raw.encode()).hexdigest()[:16]


class RawEvent(BaseModel):
    """One event as found on the page — strings only, no parsing (normalize/ does that)."""
    title: str
    date_text: Optional[str] = None        # date or start of range, verbatim ("Sat 22 Nov", "Until 4 Jan")
    end_text: Optional[str] = None         # end of range, verbatim, when given separately
    time_text: Optional[str] = None        # time(s), verbatim ("7.30pm", "Tue-Sat 7pm, Sat 2.30pm")
    price_text: Optional[str] = None       # price, verbatim ("£15 / £10 conc", "Free")
    recurrence_text: Optional[str] = None  # repeat rule, verbatim ("Every Saturday", "Weekdays")
    url: Optional[str] = None              # event/detail link (may be relative)
    desc: Optional[str] = None             # short description / subtitle
    venue: Optional[str] = None            # venue when the page lists several (aggregators)
    source_kind: Optional[str] = None      # producer: "jsonld", "adapter:cards", "llm", "spektrix", ...
    sold_out: Optional[bool] = None        # True when the source says so (Spektrix status); None = unknown
    category_text: str = ""                # source's own type word, verbatim-ish ("theatre", "music", "kids")
    audience_text: str = ""                # audience as stated ("kids", "family", "adults only")
    age_text: str = ""                     # age guidance as stated ("18+", "5-11", "3+")
