"""Resolve (pipeline v4 §2.5, failure class F6): observations → clusters → one row per real event.

Replaces tidy's six ad-hoc dedupe passes with one matcher (behind CLUSTER_DEDUPE=1, see
tidy.dedupe_cross_source):

1. Observation: every row before dedupe, with its registry venue (venue_id + resolution method, or a
   fallback name key) and its source's trust tier: venue > organiser > ticketing > council >
   aggregator > media (registry sources.yaml kind, the row's venue vs the source's own venue,
   the "(media)" suffix).
2. Candidate pairs from blocks: (venue_id | fallback venue key, date ±1), exact title + date ±1,
   (date, start time) slot, and deterministic keys (canonical event URL, ticket ids: Eventbrite,
   Spektrix, Ticketsolve, Dice). Never two rows of the same source.
3. One score per pair: 0.6·title + 0.25·venue + 0.15·time (+ key bonus, − date-shift penalty).
   title = exact / squashed distinctive core / distinctive-word subset / token-set + sequence ratio.
   venue: same / none (one row names no place) / unknown / weak (registry says different, but neither
   row names its place itself: source defaults, media guesses) / diff. Vetoes: diff (unless one slot +
   ≥ 2 shared rare title words), both timed at different times (matinee ≠ evening: different
   occurrences), a film vs a live show, kinds or tiers that cannot relate. Rare = not in ≥ 4 places
   or on ≥ 10 dates of the batch; side-event words (workshop, touch tour, …) cap the title score.
4. Edges ≥ HIGH: "merge" edges (same occurrence: same date and start, or two overlapping runs) are
   unioned greedily, best first, never joining two clusters that share a source (cannot-link).
   "attach" edges (a vaguer row: untimed vs timed, a run vs an instance of it, a media lead) join the
   vaguer cluster to its single best target, so one untimed row never glues a matinee to an evening.
   The band [LOW, HIGH) goes to an optional LLM judge (CLUSTER_LLM_JUDGE=1; cached in memory.db
   `cluster_judge`, decisions appended to CLUSTER_JUDGE_LOG in the gold-pair JSONL format).
5. Representative per cluster: the best member (trust tier, confirmed, has its own event page, then
   completeness) gives identity fields; time/price/description/min_age are filled per field in that
   order; also_in = the other members; unconfirmed only if every member is media.
Output keeps the Event shape (query/digest unchanged). Gold pairs + eval: scripts/gold_pairs.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import parse_qsl, urlsplit

from . import registry
from .models import Event

# ── tunables ─────────────────────────────────────────────────────────────────

W_TITLE, W_VENUE, W_TIME = 0.6, 0.25, 0.15
VENUE_SCORE = {"same": 1.0, "none": 0.6, "unknown": 0.3, "weak": -0.1, "diff": 0.0}
HIGH = 0.75              # auto-merge
LOW = 0.60               # [LOW, HIGH): ambiguous → LLM judge when enabled, else no merge
KEY_BONUS = 0.2          # shared canonical event URL / ticket id
SHIFT_PENALTY = 0.12     # one-offs one day apart
SQUASH_MIN = 8           # chars of the shorter squashed core for a containment match
LISTING_TITLES = 3       # a URL shared by rows of ≥ this many distinct titles is a listing page
COMMON_VENUES = 4        # a title word at ≥ this many places …
COMMON_DATES = 10        # … or on ≥ this many start dates is common (not a name)
NAME_BONUS = 0.2         # same slot, ≥ 2 shared rare title words (performers/show names)

TIERS = ("venue", "organiser", "ticketing", "council", "aggregator", "media")
TIER = {t: i for i, t in enumerate(TIERS)}

_TICKETING = re.compile(r"eventbrite|ticketmaster|see ?tickets|dice\b|skiddle|ticketsolve|fatsoma|designmynight|"
                        r"ticket ?tailor|universe|billetto|kassir|афиша|яндекс афиша|ticketland", re.I)
_COUNCIL = re.compile(r"council|borough|\bbcp\b|city of london|городск|мэри|правительств", re.I)
_COUNCIL_HOST = re.compile(r"\.gov\.uk$|\.mos\.ru$|^mos\.ru$")

# words that say what kind of event it is, not which one (tidy._SLOT_FILLER)
_FILLER = frozenset(
    "a an the and of at in on with by for from to presents present live concert concerts recital recitals "
    "lunchtime lunch evening morning afternoon matinee family families music musical series season "
    "performance performances show event events tour talk screening film festival special night day "
    "st saint church hall london kids children childrens child".split())


def enabled() -> bool:
    return os.environ.get("CLUSTER_DEDUPE", "1") == "1"


def judge_enabled() -> bool:
    return os.environ.get("CLUSTER_LLM_JUDGE", "0") == "1"


# ── text keys ────────────────────────────────────────────────────────────────

_POSS = re.compile(r"(?<=\w)['\u2019`]s\b")
# 'BSO: Handel's Messiah', 'ROH : Giselle' (an ensemble/house acronym), not 'LIVE: …' / 'NEW: …'
_PREFIX = re.compile(r"^\s*([A-Z][A-Z0-9&]{1,5})\s*[:\-\u2013]\s+(?=\S)")
_NOT_ORG = frozenset("LIVE NEW FREE SOLD SALE TBC TBA UK UPDATE NOTE FAQ RE ON AT IN OF AN".split())


def strip_prefix(t: str | None, source: str | None = None) -> str:
    """Title without a performer prefix: an all-caps acronym ('BSO: Handel's Messiah' → 'Handel's Messiah'),
    or the row's own source name ('Oxford Bach Choir: Carols'). Only when something is left (>= 1 word)."""
    t = t or ""
    m = _PREFIX.match(t)
    if m and m.group(1) not in _NOT_ORG:
        return t[m.end():]
    if source and ":" in t:
        head, rest = t.split(":", 1)
        sk = registry.key(registry.strip_page(source))
        if sk and rest.strip() and registry.key(head) == sk:
            return rest
    return t


def norm_title(t: str | None) -> str:
    """Casefolded words; possessives off ("Mozart's" = "Mozarts" = "mozart")."""
    return _COMPOSER_BARE.sub(r"\1", re.sub(r"[\W_]+", " ", _POSS.sub("", (t or "").casefold()))).strip()


def title_key(t: str | None, source: str | None = None) -> str:
    return norm_title(strip_prefix(t, source))


def _words(t: str | None) -> tuple[str, ...]:
    return tuple(norm_title(strip_prefix(t).replace("&", " and ")).split())


_COMPOSERS = ("bach handel mozart beethoven brahms haydn schubert schumann chopin liszt mahler bruckner verdi "
              "puccini rossini vivaldi tchaikovsky dvorak sibelius elgar britten holst vaughan williams purcell "
              "debussy ravel mendelssohn wagner strauss rachmaninov rachmaninoff prokofiev shostakovich grieg "
              "faure saint-saens bizet stravinsky copland gershwin bernstein").split()
_COMPOSER_RE = "(" + "|".join(_COMPOSERS) + ")"
_COMPOSER_BARE = re.compile(r"\b" + _COMPOSER_RE + r"s\b")                      # 'mozarts' (apostrophe lost)
_COMPOSER_POSSESSIVE = re.compile(r"\b" + _COMPOSER_RE + r"(?:['\u2019`]?s)\b")  # raw "Mozart's" / "Mozarts"


def _composers(raw: str) -> set[str]:
    return {m.group(1) for m in _COMPOSER_POSSESSIVE.finditer(raw.casefold())}


def distinctive(t: str | None) -> frozenset[str]:
    return frozenset(w for w in _words(t) if w not in _FILLER)


def core(t: str | None) -> str:
    """Distinctive words in order, spaces removed: 'Pirate Snow Ball' → 'piratesnowball'."""
    return "".join(w for w in _words(t) if w not in _FILLER)


# a word only one title has that makes it a different event around the same show
# ('Family Workshops - Baboo the Unusual Bee', 'The Wind in the Willows - Touch Tour')
_SIDE_EVENT = frozenset("workshop workshops tour tours talk talks class classes trail challenge screening "
                        "signing party quiz course masterclass q a".split())


def title_sim(a: str, b: str, a_source: str | None = None, b_source: str | None = None) -> tuple[float, str]:
    """(similarity 0..1, rule). Performer prefixes ('BSO: …', the row's source name) and possessive
    composers ('Handel's Messiah' = 'Messiah') are normalised away first."""
    a, b = strip_prefix(a, a_source), strip_prefix(b, b_source)
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return 0.0, "empty"
    if na == nb:
        return 1.0, "exact"
    ca_, cb_ = _composers(a), _composers(b)
    if len(ca_) + len(cb_) and not (ca_ and cb_):       # one side names the composer, the other does not
        pat = re.compile(r"\b" + _COMPOSER_RE + r"\b")
        xa, xb = pat.sub(" ", na).split(), pat.sub(" ", nb).split()
        xa, xb = [w for w in xa if w not in _FILLER], [w for w in xb if w not in _FILLER]
        if xa and xa == xb and len("".join(xa)) >= 5 and not ((set(na.split()) ^ set(nb.split())) & _SIDE_EVENT):
            return 0.95, "composer"
    if (set(na.split()) ^ set(nb.split())) & _SIDE_EVENT:
        s, rule = _title_sim(a, b)
        return min(s, 0.6), rule + "+side"
    return _title_sim(a, b)


def _title_sim(a: str, b: str) -> tuple[float, str]:
    ca, cb = core(a), core(b)
    if ca and ca == cb and len(ca) >= 4:
        return 0.97, "core_eq"
    small, big = (ca, cb) if len(ca) <= len(cb) else (cb, ca)
    if len(small) >= SQUASH_MIN and small in big:
        return 0.9, "squash"
    wa, wb = distinctive(a), distinctive(b)
    ws, wl = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    if len(ws) >= 2 and ws <= wl:
        return 0.85, "subset"
    if not wa or not wb:
        return 0.0, "filler"
    jac = len(wa & wb) / len(wa | wb)
    cont = len(wa & wb) / len(ws)
    seq = SequenceMatcher(None, ca, cb).ratio() if ca and cb else 0.0
    return round(min(0.84, max(jac, 0.8 * cont * (len(ws) >= 2), 0.9 * seq)), 3), "fuzzy"


# ── canonical URL + ticket ids ───────────────────────────────────────────────

_TRACK = re.compile(r"^(?:utm_|fbclid|gclid|mc_|ref$|source$|aff)", re.I)
_TICKET_RX = [
    ("eventbrite", re.compile(r"eventbrite\.[a-z.]+/e/(?:[^/?#]*?-)?(\d{8,})", re.I)),
    ("spektrix", re.compile(r"[?&/](?:eventinstanceid|eventid|instanceid)[=/](\d+)", re.I)),
    ("ticketsolve", re.compile(r"([a-z0-9-]+)\.ticketsolve\.com/(?:ticketbooth/)?(?:shows|events)/(\d+)", re.I)),
    ("dice", re.compile(r"dice\.fm/event/([a-z0-9]+)-", re.I)),
]


def canon_url(u: str | None) -> str:
    """host (no www) + lower path (no trailing /) + non-tracking query; '' for bare homepages."""
    if not u:
        return ""
    try:
        p = urlsplit(u.strip())
    except ValueError:
        return ""
    host = p.netloc.lower().removeprefix("www.").split(":")[0]
    path = p.path.rstrip("/").lower()
    if not host or not path or path in ("/index.html", "/index.php"):
        return ""
    q = "&".join(f"{k}={v}" for k, v in sorted(parse_qsl(p.query)) if not _TRACK.match(k))
    return f"{host}{path}" + (f"?{q}" if q else "")


def ticket_ids(u: str | None) -> frozenset[str]:
    out = set()
    for name, rx in _TICKET_RX:
        m = rx.search(u or "")
        if m:
            out.add(name + ":" + ":".join(g.lower() for g in m.groups()))
    return frozenset(out)


def common_words(events: Iterable[Event]) -> set[str]:
    """Distinctive title words that are no names: seen at ≥ COMMON_VENUES places or on ≥ COMMON_DATES
    start dates ('christmas', 'carols', 'cinderella'). Places and dates, not titles: the duplicates
    being matched share a date and at most a few venue strings, so they do not inflate the count."""
    venues: dict[str, set] = defaultdict(set)
    days: dict[str, set] = defaultdict(set)
    reg_on = registry.enabled() and bool(registry.get_registry().venues)
    for e in events:
        v = registry.resolve(e.venue, e.url, e.source).venue_id if reg_on else registry.key(e.venue)
        for w in distinctive(e.title):
            if v:                        # places only: an aggregator's own row names none
                venues[w].add(v)
            days[w].add(e.date)
    return {w for w in venues if len(venues[w]) >= COMMON_VENUES or len(days[w]) >= COMMON_DATES}


def listing_urls(events: Iterable[Event]) -> set[str]:
    """Canonical URLs shared by rows of ≥ LISTING_TITLES distinct titles (a listing page, not an event)."""
    titles: dict[str, set[str]] = defaultdict(set)
    for e in events:
        k = canon_url(e.url)
        if k:
            titles[k].add(title_key(e.title))
    return {k for k, ts in titles.items() if len(ts) >= LISTING_TITLES}


# ── observations ─────────────────────────────────────────────────────────────

def _is_media(e: Event) -> bool:
    return e.unconfirmed or (e.source or "").endswith(" (media)")


def _host(u: str | None) -> str:
    try:
        return urlsplit(u or "").netloc.lower().removeprefix("www.")
    except ValueError:
        return ""


def _name_own(source: str | None, venue: str | None) -> bool:
    s, v = norm_title(registry.strip_page(source or "")), norm_title(venue or "")
    return bool(s and v and (s in v or v in s))


def source_kind(e: Event, res: Optional[registry.Resolution] = None) -> str:
    """Trust tier name of the row: media | venue | organiser | ticketing | council | aggregator."""
    if _is_media(e):
        return "media"
    src = registry.get_registry().source(e.source) if registry.enabled() else None
    name = e.source or ""
    if src is None or src.kind == "venue_site":
        if _TICKETING.search(name) and not (src and src.venue_id):
            return "ticketing"
        if src and src.venue_id and res is not None:
            if res.venue_id:
                return "venue" if res.venue_id == src.venue_id else "organiser"
            if res.method in ("source", "empty", "domain"):
                return "venue"
            if res.area_id or src.venue_id in res.blocked:
                return "organiser"
        if src is None and not _name_own(name, e.venue) and (e.venue or "").strip():
            return "aggregator"          # unregistered source naming another place
        return "venue" if (src is not None or _name_own(name, e.venue) or not (e.venue or "").strip()) else "organiser"
    if src.kind == "organiser":
        return "organiser"
    if src.kind in ("ticketing", "council", "media"):
        return src.kind
    if _TICKETING.search(name):
        return "ticketing"
    if _COUNCIL.search(name) or _COUNCIL_HOST.search(_host(e.url)):
        return "council"
    return "aggregator"


@dataclass
class Observation:
    i: int
    event: Event
    source_key: str
    venue_id: Optional[str]
    venue_key: str                      # venue_id, or '~' + fallback name key ('' when no venue)
    method: str                         # registry resolution method ('off' when the registry is disabled)
    kind: str                           # trust tier name
    tier: int
    res: Optional[registry.Resolution] = field(default=None, repr=False)
    url_key: str = ""
    tickets: frozenset[str] = frozenset()

    @property
    def one(self) -> bool:
        """One dated occurrence (one-off, or a recurring instance without range/weekdays)."""
        return self.event.is_one_off

    @property
    def d0(self) -> date:
        return self.event.date

    @property
    def d1(self) -> date:
        return self.event.date if self.one else (self.event.end_date or self.event.date)


def observe(events: list[Event], listing: set[str] | None = None) -> list[Observation]:
    if listing is None:
        listing = listing_urls(events)
    reg_on = registry.enabled() and bool(registry.get_registry().venues)
    out = []
    for i, e in enumerate(events):
        res = registry.resolve(e.venue, e.url, e.source) if reg_on else None
        vid = res.venue_id if res else None
        if vid:
            vkey = vid
        elif res is not None and res.area_id:
            vkey = "@" + res.area_id
        else:
            nk = registry.key(e.venue) if (e.venue or "").strip() else ""
            vkey = "~" + nk if nk else ""
        kind = source_kind(e, res)
        uk = canon_url(e.url)
        out.append(Observation(
            i=i, event=e, source_key=registry.key(registry.strip_page(e.source or "")) or (e.source or "").lower(),
            venue_id=vid, venue_key=vkey, method=res.method if res else "off", kind=kind, tier=TIER[kind], res=res,
            url_key="" if uk in listing else uk, tickets=ticket_ids(e.url)))
    return out


# ── pair scoring ─────────────────────────────────────────────────────────────

_NO_VENUE = ("per_record", "empty", "nonplace")


def _names_venue(title: str, venue: str | None) -> bool:
    """The title names the other row's place ('Christmas Concert at Westminster Abbey')."""
    vt = set(registry.tokens(venue)) - registry.DROP
    return len(vt) >= 1 and len(set(registry.tokens(venue))) >= 2 and vt <= set(registry.tokens(title))


def _default_place(o: Observation) -> bool:
    """The row's place is no claim of its own: its source's default venue, or a media lead's guess."""
    return o.method == "source" or o.kind == "media"


def venue_rel(a: Observation, b: Observation) -> str:
    """same | diff | weak | none | unknown.
    same/diff: registry verdict (then name substring, as tidy._same_venue). weak: the registry says
    different, but neither side names its place itself (each is its source's default — an orchestra's,
    choir's or box office's own name on a concert it plays elsewhere — or a media lead's guess). none: one side names no place (an
    aggregator's own row). unknown: two names the registry cannot place."""
    if a.res is not None and b.res is not None:
        v = registry.get_registry().same_place(a.res, b.res)
        if v is True:
            return "same"
        if v is False:
            if _names_venue(a.event.title, b.event.venue) or _names_venue(b.event.title, a.event.venue):
                return "same"
            return "weak" if _default_place(a) and _default_place(b) else "diff"
        if a.method in _NO_VENUE or b.method in _NO_VENUE:
            return "none"
    x, y = norm_title(a.event.venue), norm_title(b.event.venue)
    if x and y and (x in y or y in x):
        return "same"
    if not x or not y:
        return "none"
    return "unknown"


@dataclass
class Pair:
    a: int
    b: int
    score: float
    edge: str                           # merge | attach
    vague: int = -1                     # attach: index of the vaguer observation
    why: str = ""
    feats: dict = field(default_factory=dict)


def _overlap(a: Observation, b: Observation, slack: int = 0) -> bool:
    return a.d0.toordinal() - slack <= b.d1.toordinal() and b.d0.toordinal() - slack <= a.d1.toordinal()


def score_pair(a: Observation, b: Observation, common: set[str] | frozenset[str] = frozenset()) -> Optional[Pair]:
    """Score one candidate pair; None when vetoed or unrelated. common: title words that are no names."""
    ea, eb = a.event, b.event
    if a.source_key == b.source_key or ea.date_undetermined or eb.date_undetermined:
        return None
    key = bool((a.url_key and a.url_key == b.url_key) or (a.tickets & b.tickets))
    # one start, one day, ≥ 2 shared rare words: a box office listing a partner hall's concert under
    # its own name ('Noa Wildschut & Elisabeth Brauss' @ Barbican = LSO St Luke's row) — one act cannot
    # play two places at once
    rare = (distinctive(ea.title) & distinctive(eb.title)) - common
    cat_ok = (ea.category == "film") == (eb.category == "film")        # an NT Live screening ≠ the play
    named = bool(a.one and b.one and ea.date == eb.date and ea.time and ea.time == eb.time and len(rare) >= 2 and cat_ok)
    vr = venue_rel(a, b)
    if vr == "weak" and rare and cat_ok and (
            (a.one and b.one and ea.date == eb.date and not (ea.time and eb.time and ea.time != eb.time))
            or (not a.one and not b.one and abs((ea.date - eb.date).days) <= 1 and abs((a.d1 - b.d1).days) <= 1)):
        vr = "unknown"     # a shared name on the same day / same run dates, not 'Baby Rhyme Time' at two libraries
    if vr == "diff" and not named:
        return None                      # a shared URL is no venue key: an organiser's page lists every tour stop
    t, trule = title_sim(ea.title, eb.title, ea.source, eb.source)
    media = a.kind == "media" or b.kind == "media"
    shift = 0
    if a.one and b.one:
        shift = abs((ea.date - eb.date).days)
        if shift > 1:
            return None
        if ea.time and eb.time and ea.time != eb.time:
            if not media:
                return None              # matinee ≠ evening: different occurrences
            tm, edge = 0.5, "attach"
        elif ea.time and eb.time:
            tm, edge = 1.0, "merge"
        elif ea.time or eb.time:
            tm, edge = 0.5, "attach"
        else:
            tm, edge = 0.7, "merge"
        vague = (a if not ea.time else b) if edge == "attach" and (ea.time is None) != (eb.time is None) else None
        if edge == "attach" and vague is None:          # media at another time: the lead is the vague one
            vague = a if a.tier > b.tier else b
    elif not a.one and not b.one:
        if not _overlap(a, b):
            return None
        tm, edge, vague = 0.7, "merge", None
        if ea.time and eb.time:
            tm = 1.0 if ea.time == eb.time else 0.5
    else:
        if not _overlap(a, b):
            return None
        if a.tier == b.tier:
            return None                  # run vs instance needs a more trusted side to absorb into
        tm, edge = 0.6, "attach"
        vague = a if a.tier > b.tier else b
    if shift and (t < 0.97 or vr != "same" or edge != "merge"):
        return None
    vs = VENUE_SCORE[vr]
    # a shared URL is no proof across two registry venues (an organiser's page lists every stop)
    bonus = KEY_BONUS if key and vr != "weak" else NAME_BONUS if (named and t >= 0.85) else 0.0
    s = W_TITLE * t + W_VENUE * vs + W_TIME * tm + bonus - (SHIFT_PENALTY if shift else 0.0)
    s = round(min(1.0, s), 4)
    p = Pair(a.i, b.i, s, edge, vague.i if vague is not None else -1,
             f"{trule}/{vr}/{'key' if key else 'named' if named else '-'}{'/shift' if shift else ''}",
             {"title": t, "title_rule": trule, "venue": vr, "time": tm, "key": key, "named": named, "shift": shift})
    return p


def candidate_pairs(obs: list[Observation]) -> set[tuple[int, int]]:
    """Blocking: (venue key, date ±1), (exact title, date ±1), (date, start time) slot sharing ≥ 2
    distinctive words, shared canonical URL / ticket id. Runs block on every overlapping row."""
    out: set[tuple[int, int]] = set()

    def add(xs: list[Observation], test: Callable[[Observation, Observation], bool] | None = None) -> None:
        xs = sorted(xs, key=lambda o: (o.d0, o.i))
        for k, a in enumerate(xs):
            for b in xs[k + 1:]:
                if b.d0.toordinal() > a.d1.toordinal() + 1:
                    break
                if a.source_key != b.source_key and _overlap(a, b, 1) and (test is None or test(a, b)):
                    out.add((min(a.i, b.i), max(a.i, b.i)))

    by_venue: dict[str, list[Observation]] = defaultdict(list)
    by_title: dict[str, list[Observation]] = defaultdict(list)
    by_slot: dict[tuple, list[Observation]] = defaultdict(list)
    by_key: dict[str, list[Observation]] = defaultdict(list)
    for o in obs:
        if o.event.date_undetermined:
            continue
        if o.venue_key:
            by_venue[o.venue_key].append(o)
        by_title[title_key(o.event.title, o.event.source)].append(o)
        if o.one and o.event.time:
            by_slot[(o.event.date, o.event.time)].append(o)
        for k in ({o.url_key} if o.url_key else set()) | o.tickets:
            by_key[k].append(o)
    for g in (*by_venue.values(), *by_title.values(), *by_key.values()):
        if len(g) > 1:
            add(g)
    dw = {o.i: distinctive(o.event.title) for o in obs}
    for g in by_slot.values():
        if len(g) > 1:
            add(g, lambda a, b: len(dw[a.i] & dw[b.i]) >= 2)
    return out


# ── clustering ───────────────────────────────────────────────────────────────

class _UF:
    def __init__(self, obs: list[Observation]):
        self.p = list(range(len(obs)))
        self.src = [{o.source_key} for o in obs]

    def find(self, x: int) -> int:
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        if self.src[ra] & self.src[rb]:
            return False                 # cannot-link: one source never lists an event twice
        self.p[rb] = ra
        self.src[ra] |= self.src[rb]
        return True


Judge = Callable[[list[tuple[Observation, Observation, Pair]]], list[Optional[bool]]]


def cluster(obs: list[Observation], *, judge: Judge | None = None, common: set[str] | None = None,
            pairs_out: list[Pair] | None = None) -> list[list[int]]:
    """Observation indices grouped into clusters (each sorted). pairs_out collects scored pairs."""
    by_i = {o.i: o for o in obs}
    if common is None:
        common = common_words(o.event for o in obs)
    scored = [p for a, b in candidate_pairs(obs) if (p := score_pair(by_i[a], by_i[b], common))]
    if pairs_out is not None:
        pairs_out.extend(scored)
    accept = {id(p) for p in scored if p.score >= HIGH}
    band = [p for p in scored if LOW <= p.score < HIGH]
    if band and judge is not None:
        verdicts = judge([(by_i[p.a], by_i[p.b], p) for p in band])
        accept |= {id(p) for p, v in zip(band, verdicts) if v}
    uf = _UF(obs)
    pos = {o.i: k for k, o in enumerate(obs)}
    order = sorted((p for p in scored if id(p) in accept), key=lambda p: (-p.score, p.a, p.b))
    for p in order:
        if p.edge == "merge":
            uf.union(pos[p.a], pos[p.b])
    # attach: each vaguer cluster joins its single best target cluster
    best: dict[int, tuple] = {}
    for p in order:
        if p.edge != "attach":
            continue
        v = pos[p.vague]
        t = pos[p.b] if p.vague == p.a else pos[p.a]
        rv, rt = uf.find(v), uf.find(t)
        if rv == rt:
            continue
        cand = (p.score, -obs[t].tier, -obs[t].i)
        if rv not in best or cand > best[rv][0]:
            best[rv] = (cand, t)
    for rv, (_c, t) in sorted(best.items(), key=lambda kv: (-kv[1][0][0], kv[0])):
        uf.union(t, rv)
    groups: dict[int, list[int]] = defaultdict(list)
    for k, o in enumerate(obs):
        groups[uf.find(k)].append(o.i)
    return [sorted(g) for g in groups.values()]


# ── representative ───────────────────────────────────────────────────────────

_FILL = ("time", "price", "description", "min_age")


def _complete(o: Observation, listing: set[str]) -> int:
    e = o.event
    return sum(getattr(e, f) not in (None, "") for f in _FILL) + bool(o.url_key) + bool(e.end_date)


def rank_key(o: Observation, listing: set[str]) -> tuple:
    e = o.event
    # trust tier first: the venue's own row always represents the cluster over aggregators/media
    return (o.tier, e.unconfirmed, not o.url_key, -_complete(o, listing), -len(urlsplit(e.url or "").path), o.i)


def family_audience(keep: Event, others: list[Event]) -> str | None:
    """A venue row usually leaves audience at the default "all" (= not stated); a family listing
    (Primary Times, kids media) that names the same event says kids/family. Adopt that signal so the
    merged row is not lost by an audience=family filter. Never overrides a stated audience."""
    if keep.audience != "all":
        return None
    return next((o.audience for o in others if o.audience in ("kids", "family")), None)


def best_url(ms: list[Observation], generic: set[str] | None = None) -> str:
    """The cluster's link: the most specific URL among its members and their `also_in` provenance —
    the venue's own event page > another source's event page > a search > a listing / home page >
    a page about another event (src/normalize/event_url.py); trust tier, then rank order, breaks ties.
    `ms` is in rank order, so ms[0]'s URL stays unless another is strictly more specific."""
    from .normalize.event_url import pick_url
    e = ms[0].event
    cands = [(o.event.url, (o.tier, k)) for k, o in enumerate(ms)]
    cands += [(a.get("url"), (TIER["media"] + 1, k)) for k, o in enumerate(ms) for a in o.event.also_in]
    return pick_url(cands, e.title, e.venue, generic) or e.url


def representative(members: list[Observation], listing: set[str], generic: set[str] | None = None) -> Event:
    ms = sorted(members, key=lambda o: rank_key(o, listing))
    base = ms[0]
    e = base.event
    if len(ms) == 1:
        return e
    upd: dict = {}
    u = best_url(ms, generic if generic is not None else listing)
    if u != e.url:
        upd["url"] = u
    for f in _FILL:
        if getattr(e, f) in (None, ""):
            v = next((getattr(o.event, f) for o in ms[1:] if getattr(o.event, f) not in (None, "")), None)
            if v is not None:
                upd[f] = v
    fam = family_audience(e, [o.event for o in ms[1:]])
    if fam:
        upd["audience"] = fam
    seen = {(e.source, e.url)} | {(a.get("source"), a.get("url")) for a in e.also_in}
    extra = []
    for o in ms[1:]:
        for a in [{"source": o.event.source, "url": o.event.url}, *o.event.also_in]:
            k = (a.get("source"), a.get("url"))
            if k not in seen and a.get("source") != e.source:
                seen.add(k)
                extra.append(a)
    if extra:
        upd["also_in"] = [*e.also_in, *extra]
    unconf = all(o.event.unconfirmed for o in ms)
    if e.unconfirmed != unconf:
        upd["unconfirmed"] = unconf
    return e.model_copy(update=upd) if upd else e


# ── entry points ─────────────────────────────────────────────────────────────

def resolve_events(events: list[Event], *, listing: set[str] | None = None, judge: Judge | None = None,
                   common: set[str] | None = None, pairs_out: list[Pair] | None = None) -> tuple[list[Event], list[list[int]]]:
    """(one row per cluster, in input order of each cluster's representative; clusters as index lists)."""
    if listing is None:
        listing = listing_urls(events)
    obs = observe(events, listing)
    if judge is None and judge_enabled():
        judge = llm_judge
    groups = cluster(obs, judge=judge, common=common, pairs_out=pairs_out)
    from .normalize.event_url import generic_keys
    generic = generic_keys(events) | listing
    reps: list[tuple[int, Event]] = []
    for g in groups:
        ms = [obs[i] for i in g]
        base = min(ms, key=lambda o: rank_key(o, listing))
        reps.append((base.i, representative(ms, listing, generic)))
    reps.sort(key=lambda x: x[0])
    return [e for _i, e in reps], groups


def dedupe(events: list[Event]) -> list[Event]:
    """tidy.dedupe_cross_source under CLUSTER_DEDUPE=1. The matcher is built on registry venue ids, so with
    the registry switched off (VENUE_REGISTRY=0, the before/after switch) the legacy passes run instead."""
    if not registry.enabled():
        from .tidy import dedupe_legacy
        return dedupe_legacy(events)
    return resolve_events(events)[0]


# ── LLM judge (ambiguous band) ───────────────────────────────────────────────

ROOT = Path(__file__).resolve().parent.parent
JUDGE_LOG = Path(os.environ.get("CLUSTER_JUDGE_LOG") or ROOT / "cache" / "gold_pairs_judged.jsonl")
_DDL = """CREATE TABLE IF NOT EXISTS cluster_judge (
    pair_key TEXT PRIMARY KEY, verdict INTEGER, model TEXT NOT NULL, created_at TEXT NOT NULL)"""
_ready = False


def obs_dict(e: Event) -> dict:
    """The identity fields of a row, as stored in gold-pair files."""
    return {"title": e.title, "venue": e.venue, "date": e.date.isoformat(),
            "end_date": e.end_date.isoformat() if e.end_date else None, "time": e.time, "kind": e.kind,
            "byday": e.byday, "category": e.category, "source": e.source, "url": e.url, "unconfirmed": e.unconfirmed}


def pair_key(a: Event, b: Event) -> str:
    x, y = sorted(json.dumps(obs_dict(e), sort_keys=True, ensure_ascii=False) for e in (a, b))
    return hashlib.sha1(f"{x}|{y}".encode()).hexdigest()[:20]


def _db():
    global _ready
    from .store import _conn
    if not _ready:
        with _conn:
            _conn.execute(_DDL)
        _ready = True
    return _conn


def _prompt(items: list[tuple[Observation, Observation, Pair]]) -> str:
    def row(e: Event) -> str:
        span = e.date.isoformat() + (f"..{e.end_date.isoformat()}" if e.end_date and not e.is_one_off else "")
        return f"{e.title!r} @ {e.venue!r} {span} {e.time or 'untimed'} [{e.source}] {e.url}"
    lines = "\n".join(f"{k}. A: {row(a.event)}\n   B: {row(b.event)}" for k, (a, b, _p) in enumerate(items))
    return f"""Decide for each numbered pair whether rows A and B, from two different listing sites, describe the SAME
event occurrence (same show at the same place on the same day; an untimed row and a timed row of one show on
one day are the same; the same show at two different start times is NOT the same; two different shows at one
venue on one day are NOT the same; a run and one of its performances ARE the same).

{lines}

Answer with only a JSON array of {len(items)} booleans in order."""


def llm_judge(items: list[tuple[Observation, Observation, Pair]]) -> list[Optional[bool]]:
    """Cached verdicts; uncached pairs go to the LLM in batches of 20. Never raises (None = no merge)."""
    from .store import _now
    out: list[Optional[bool]] = [None] * len(items)
    keys = [pair_key(a.event, b.event) for a, b, _p in items]
    todo = []
    try:
        conn = _db()
        for k, pk in enumerate(keys):
            r = conn.execute("SELECT verdict FROM cluster_judge WHERE pair_key=?", (pk,)).fetchone()
            if r is None:
                todo.append(k)
            else:
                out[k] = None if r[0] is None else bool(r[0])
    except Exception:
        return out
    if not todo:
        return out
    try:
        import asyncio
        import concurrent.futures
        from .llm import current_model_label, run_llm
        backend = (os.environ.get("CLUSTER_JUDGE_BACKEND") or os.environ.get("LLM_BACKEND")
                   or os.environ.get("EXTRACTION_BACKEND", "deepseek")).lower()
        for s in range(0, len(todo), 20):
            ks = todo[s:s + 20]
            sub = [items[k] for k in ks]
            with concurrent.futures.ThreadPoolExecutor(1) as ex:
                ans = ex.submit(asyncio.run, run_llm(_prompt(sub), backend=backend, max_output_tokens=512,
                                                     timeout=120, retries=2)).result(timeout=300)
            txt = ans[ans.find("["): ans.rfind("]") + 1] if "[" in ans else "[]"
            try:
                arr = json.loads(txt)
            except ValueError:
                arr = []
            model = current_model_label(backend)
            with conn:
                for j, k in enumerate(ks):
                    v = arr[j] if j < len(arr) and isinstance(arr[j], bool) else None
                    out[k] = v
                    conn.execute("INSERT OR REPLACE INTO cluster_judge(pair_key, verdict, model, created_at) "
                                 "VALUES(?,?,?,?)", (keys[k], None if v is None else int(v), model, _now()))
                    if v is not None:
                        _log_judged(items[k], v, model)
    except Exception:
        pass
    return out


def _log_judged(item: tuple[Observation, Observation, Pair], same: bool, model: str) -> None:
    a, b, p = item
    rec = {"id": pair_key(a.event, b.event), "a": obs_dict(a.event), "b": obs_dict(b.event),
           "label": "same" if same else "diff", "labeled_by": f"llm:{model}", "origin": "judge",
           "score": p.score, "why": p.why}
    try:
        JUDGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(JUDGE_LOG, "a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
