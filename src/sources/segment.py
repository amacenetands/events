"""DOM segmenter (pipeline v4 §2.3): listing page -> one text segment per event card.

The `llm` source used to send the whole reduced page to the model, which then had to find
card boundaries itself (dates/titles bled between neighbouring cards). This module finds the
repeated card structures in the cleaned DOM so the model sees one card per tagged block:

  1. clean: scripts/styles/svg, `remove_selectors`, page nav/footer/aside and page-level
     <header> (a <header> inside an <article>/<li>/card keeps its title);
  2. candidates: sibling groups under one parent with the same tag+class signature, and
     page-wide groups sharing a (tag, class token); >= MIN_ITEMS items, nested items dropped;
  3. per item: own date token (or a preceding sibling date heading: "Sun 29 November" lists),
     card text beyond dates/times/UI words, an event-ish link, text length;
  4. score = dated items x title distinctness x link share x length regularity (session rows
     and month sections lose to the cards); pick the best non-overlapping grids;
  5. per card: repeated short dated sub-rows (performances / tickets) become session lines
     inside the card text; text compacted to SEG_MAX chars; link = first event-ish href.

`segment_page()` returns a Segmentation; `usable` says whether the llm source should take the
per-segment path (>= MIN_SEGMENTS segments covering >= MIN_COVERAGE of the page's distinct
date tokens); otherwise the whole-page path runs unchanged.
"""
from __future__ import annotations

import dataclasses as dc
import hashlib
import re
import statistics
from collections import defaultdict
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Comment

from ..consent import strip_consent
from .adapters.auto import GENERIC_UI, STRIP_TAGS, _ATOM, json_records, _compact_date
from .adapters.textutil import DATE_RE, TIME, explicit_dates, future_dates, past_only, squash, strip_host

__all__ = ["Segment", "Segmentation", "segment_page", "seg_id", "render_card", "MIN_SEGMENTS", "MIN_COVERAGE"]

MIN_ITEMS = 3            # a grid has at least this many cards
MIN_SEGMENTS = 3         # per-segment path needs at least this many segments ...
MIN_COVERAGE = 0.6       # ... covering this share of the page's distinct date tokens
SEG_MAX = 1200           # chars of one segment's text
ITEM_MAX = 4000          # an item longer than this is a section, not a card
SESSION_MAX = 200        # chars of one session row
PART_MAX = 300           # chars of one text part (a long blurb is cut)
MIN_DATED_SHARE = 0.5    # of a grid's items with a date (own or heading)

_ONGOING = re.compile(r"\b(?:on now|now open|now on|ongoing|until|closes|open daily|every (?:mon|tue|wed|thu|fri|sat|sun)\w*"
                      r"|(?:mon|tue|wed|thu|fri|sat|sun)\w*days)\b", re.I)
_WEEKDAY = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\b", re.I)
_PRICE = re.compile(r"[£$€]\s?\d+(?:[.,]\d\d)?|\bfree\b", re.I)
_STATE_CLASS = re.compile(r"^(?:is-|has-|js-|(?:active|odd|even|first|last|hidden|visible|selected|current|clearfix)$)|\d",
                          re.I)
_BAD_HREF = re.compile(r"^(?:#|javascript:|mailto:|tel:|data:)|maps\.app\.goo\.gl|goo\.gl/maps|google\.[a-z.]+/maps|maps\.google\.|maps\.apple\."
                       r"|facebook\.com|twitter\.com|//x\.com|instagram\.com|linkedin\.com|youtube\.com|tiktok\.com"
                       r"|whatsapp|pinterest|\.(?:jpe?g|png|gif|webp|svg|pdf)(?:\?|$)", re.I)
_INLINE = frozenset({"time", "span", "a", "strong", "em", "b", "i", "small", "abbr", "sup", "sub", "br", "button", "label"})
_UI_EXTRA = re.compile(r"^(?:previous|next|prev|close|menu|share|add to calendar|google calendar|ics|view event\W*|"
                       r"view all|show more|load more|plan your visit|book (?:your )?tickets?|book online|buy now|more details|details)$", re.I)
_CARDISH_CLASS = re.compile(r"item|card|event|teaser|tile|listing|post|entry|result|production|show", re.I)


@dc.dataclass
class Segment:
    id: str                  # stable hash of the normalised text + link (cache key part)
    text: str                # compact card text (session rows as "• " lines), <= SEG_MAX chars
    link: str = ""           # first event-ish href (host stripped for same-site links)
    html_path: str = ""      # css-ish path of the card element ("json" for embedded-JSON records)
    sessions: int = 0        # session rows kept as lines
    anchors: list = dc.field(default_factory=list)   # [(anchor text, href)] when the card holds links to >= 2 distinct pages
                                                      # (a day block of several films): `link` is then only the first


@dc.dataclass
class Segmentation:
    segments: list[Segment]
    page_dates: int = 0      # distinct date tokens in the cleaned page text
    covered_dates: int = 0   # of those, found inside a segment
    grids: list[str] = dc.field(default_factory=list)     # html paths of the chosen grids

    @property
    def coverage(self) -> float:
        return self.covered_dates / self.page_dates if self.page_dates else 0.0

    @property
    def usable(self) -> bool:
        cards = [s for s in self.segments if s.html_path != "json"]
        return len(cards) >= MIN_SEGMENTS and self.coverage >= MIN_COVERAGE


def seg_id(text: str, link: str = "") -> str:
    norm = re.sub(r"\s+", " ", (text or "").casefold()).strip()
    return hashlib.sha256(f"{norm}\x00{link or ''}".encode()).hexdigest()[:12]


# ── cleaning ─────────────────────────────────────────────────────────────────

def _clean(html, remove_selectors: list[str] | None, keep_consent: bool = False) -> BeautifulSoup:
    """Cleaned soup (`html` may be an already parsed soup: cleaned in place)."""
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, "html.parser")
    for t in soup.find_all(STRIP_TAGS + ["template"]):
        t.decompose()
    for c in soup.find_all(string=lambda x: isinstance(x, Comment)):
        c.extract()
    if not keep_consent:
        strip_consent(soup)
    for sel in remove_selectors or []:
        try:
            for t in soup.select(sel):
                t.decompose()
        except Exception:      # noqa: BLE001 — a malformed site selector must not abort the page
            continue
    for t in soup.find_all(["nav", "footer", "aside"]):
        t.decompose()
    for t in [h for h in soup.find_all("header") if not _in_card(h)]:
        if not getattr(t, "decomposed", False):
            t.decompose()
    return soup


def _in_card(el) -> bool:
    """A <header> that belongs to a card (keeps the card title), not the page masthead."""
    if el.find("nav") is not None or el.get("role") == "banner":
        return False
    for p in el.parents:
        if p.name in ("article", "li"):
            return True
        if p.name in ("body", "main", "html", "[document]"):
            return False
        if any(_CARDISH_CLASS.search(c) for c in (p.get("class") or [])):
            return True
    return False


def _root(soup):
    body = soup.body or soup
    main = soup.find("main")
    if main is not None:
        total = len(body.get_text(strip=True)) or 1
        if len(main.get_text(strip=True)) >= 0.5 * total:
            return main
    return body


# ── item features ────────────────────────────────────────────────────────────

_TXT_MEMO: dict[int, tuple[object, str]] = {}


def _txt(el) -> str:
    hit = _TXT_MEMO.get(id(el))
    if hit is not None and hit[0] is el:
        return hit[1]
    t = squash(el.get_text(" ", strip=True))
    _TXT_MEMO[id(el)] = (el, t)
    return t


def _residual(t: str, digits: bool = False) -> str:
    """Card text left after dates, times, weekdays, prices and UI words: the title-ish part
    (`digits`: keep numbers, for telling "Show 1" from "Show 2")."""
    r = TIME.sub(" ", DATE_RE.sub(" ", t))
    r = _PRICE.sub(" ", GENERIC_UI.sub(" ", _WEEKDAY.sub(" ", r)))
    return re.sub(r"[\W_]+" if digits else r"[\W\d_]+", " ", r).strip().casefold()


def _dated(t: str) -> bool:
    return bool(DATE_RE.search(t) or _ONGOING.search(t))


def _sig(el) -> tuple:
    cls = [c for c in (el.get("class") or []) if not _STATE_CLASS.search(c)]
    return (el.name, cls[0] if cls else "")


def _good_href(href: str) -> bool:
    return bool(href) and not _BAD_HREF.search(href.strip())


def _link(el) -> str:
    """First event-ish href: the card's own <a>, an enclosing <a>, else the first good inner one
    (same-site preferred)."""
    cands = []
    if el.name == "a" and el.get("href"):
        cands.append(el["href"])
    for p in el.parents:
        if p.name == "a" and p.get("href"):
            cands.append(p["href"])
            break
        if p.name in ("li", "article", "ul", "main", "body"):
            break
    cands += [a["href"] for a in el.find_all("a", href=True)]
    good = [strip_host(h.strip()) for h in cands if _good_href(h)]
    same = [h for h in good if not re.match(r"^https?://", h)]
    return (same or good or [""])[0]


def _anchors(el) -> list[tuple[str, str]]:
    """(text, href) of the card's inner links when they point to >= 2 distinct pages (a day block
    listing several films), else []. Lets the caller pick the link that belongs to an event's title."""
    out, paths = [], set()
    for a in el.find_all("a", href=True):
        h = a["href"].strip()
        t = squash(a.get_text(" "))
        if not _good_href(h) or len(t) < 3:
            continue
        h = strip_host(h)
        paths.add(re.sub(r"[?#].*$", "", h).rstrip("/"))
        out.append((t, h))
    return out if len(paths) >= 2 else []


def _heading_date(el, members: set[int]) -> str:
    """Nearest preceding sibling (not itself a card) that is a bare date heading."""
    for sib in el.previous_siblings:
        if not getattr(sib, "name", None):
            continue
        if id(sib) in members:
            continue
        t = _txt(sib)
        if not t:
            continue
        if len(t) <= 60 and DATE_RE.search(t) and len(_residual(t)) <= 3:
            return t
        return ""
    return ""


@dc.dataclass
class _Grid:
    items: list
    headings: list[str]
    score: float
    path: str


def _path(el) -> str:
    parts = []
    for p in [el] + list(el.parents):
        if p.name in (None, "[document]", "html"):
            break
        cls = [c for c in (p.get("class") or []) if not _STATE_CLASS.search(c)]
        parts.append(p.name + (f".{cls[0]}" if cls else ""))
    return " > ".join(reversed(parts[:6]))


def _score(items: list, sibling: bool) -> _Grid | None:
    members = {id(k) for k in items}
    texts = [_txt(k) for k in items]
    keep = [(k, t) for k, t in zip(items, texts) if t]
    if len(keep) < MIN_ITEMS:
        return None
    lens = [len(t) for _, t in keep]
    med = statistics.median(lens)
    if not (15 <= med <= ITEM_MAX):
        return None
    heads = [_heading_date(k, members) if sibling else "" for k, _ in keep]
    resid = [_residual(t) for _, t in keep]
    dated = [(_dated(t) or bool(h)) and len(r) >= 4 for (_, t), h, r in zip(keep, heads, resid)]
    nd = sum(dated)
    if nd < MIN_ITEMS or nd / len(keep) < MIN_DATED_SHARE:
        return None
    titled = [_residual(t, digits=True) for (_, t), d in zip(keep, dated) if d]
    distinct = len(set(r[:60] for r in titled)) / len(titled)
    links = sum(bool(_link(k)) for k, _ in keep) / len(keep)
    cv = statistics.pstdev(lens) / (statistics.mean(lens) or 1)
    regular = 1.0 / (1.0 + max(0.0, cv - 0.8))
    big = sum(l > SEG_MAX * 2 for l in lens) / len(lens)      # section-sized items: probably not cards
    score = nd * distinct * (0.6 + 0.4 * links) * regular * (1.0 - 0.7 * big)
    if distinct < 0.5:
        score *= 0.3       # session rows / repeated widgets
    kept = [(k, h) for (k, _), h, d in zip(keep, heads, dated) if d]
    return _Grid([k for k, _ in kept], [h for _, h in kept], score, _path(keep[0][0].parent))


def _drop_nested(items: list) -> list:
    ids = {id(k) for k in items}
    return [k for k in items if not any(id(p) in ids for p in k.parents)]


def _candidates(root) -> list[_Grid]:
    out: list[_Grid] = []
    seen: set[tuple] = set()

    def consider(g, sibling):
        g = _drop_nested(g)
        if len(g) < MIN_ITEMS:
            return
        key = tuple(id(k) for k in g)
        if key in seen:
            return
        seen.add(key)
        s = _score(g, sibling)
        if s is not None:
            out.append(s)

    for parent in [root] + root.find_all(True):
        by = defaultdict(list)
        for k in parent.find_all(True, recursive=False):
            by[_sig(k)].append(k)
        for g in by.values():
            consider(g, True)
    bytok = defaultdict(list)
    for el in root.find_all(True):
        for c in (el.get("class") or []):
            if not _STATE_CLASS.search(c):
                bytok[(el.name, c)].append(el)
    for g in bytok.values():
        consider(g, False)
    return out


def _pick(cands: list[_Grid]) -> list[_Grid]:
    cands = sorted(cands, key=lambda g: -g.score)
    if not cands:
        return []
    best = cands[0].score
    chosen: list[_Grid] = []
    taken: set[int] = set()
    for g in cands:
        if g.score < 0.25 * best:
            break
        pairs = [(k, h) for k, h in zip(g.items, g.headings)
                 if id(k) not in taken and not any(id(p) in taken for p in k.parents)
                 and not any(id(d) in taken for d in k.find_all(True))]
        if len(pairs) < MIN_ITEMS:
            # the "upcoming" card(s) beside a chosen "past" grid of the same card type
            same = next((c for c in chosen if _sig(c.items[0]) == _sig(pairs[0][0])), None) if pairs else None
            if same is None:
                continue
            same.items += [k for k, _ in pairs]
            same.headings += [h for _, h in pairs]
        else:
            chosen.append(_Grid([k for k, _ in pairs], [h for _, h in pairs], g.score, g.path))
        for k, _ in pairs:
            taken.add(id(k))
            taken.update(id(d) for d in k.find_all(True))
    return chosen


# ── card rendering ───────────────────────────────────────────────────────────

def _parts(el, skip: set[int] | None = None) -> list[str]:
    """Visible strings of `el` (strings inside `skip` elements left out), split date atoms
    ('Sat', '7', 'Nov') re-joined, consecutive repeats and bare UI words dropped."""
    parts: list[str] = []
    last_date = False
    for s in el.find_all(string=True):
        if isinstance(s, Comment):
            continue
        if skip and any(id(p) in skip for p in s.parents):
            continue
        s = squash(str(s))
        if not s or s in ("|", "-", "–", "•", "/") and not parts:
            continue
        if (parts and parts[-1] == s) or GENERIC_UI.fullmatch(s) or _UI_EXTRA.match(s):
            continue
        if s in ("|", "•", "/"):
            continue
        if parts and parts[-1].endswith((" -", " –")):        # "Fri 20 Nov -" + "Wed 23 Dec": one range
            parts[-1] += " " + s
            last_date = bool(_ATOM.match(s))
        elif _ATOM.match(s) or s in ("-", "–"):
            if last_date or (s in ("-", "–") and parts):
                parts[-1] += " " + s
            else:
                parts.append(s)
            last_date = True
        else:
            parts.append(s)
            last_date = False
    return parts


def _sessions(card) -> list:
    """The card's session rows: the largest group (>= 2) of same-signature siblings below the
    card whose every row is short and carries a date or a time token."""
    best: list = []
    for parent in [card] + card.find_all(True):
        by = defaultdict(list)
        for k in parent.find_all(True, recursive=False):
            by[_sig(k)].append(k)
        for g in by.values():
            if len(g) < 2 or len(g) <= len(best):
                continue
            if g[0].name in _INLINE:
                continue
            texts = [_PRICE.sub(" ", _txt(k)) for k in g]      # "£6.25" is not a time
            if any(not t or len(t) > SESSION_MAX for t in texts):
                continue
            has_d = [bool(DATE_RE.search(t)) for t in texts]
            has_t = [bool(TIME.search(t)) for t in texts]
            if not (all(has_d) or all(has_t)):
                continue
            if len(g) == 2 and not all(has_t):
                continue        # "Fri 20 Nov – Wed 23 Dec": a range's two ends, not two sessions
            if sum(len(t) for t in texts) < 0.9 * len(_txt(card)) or len(g) >= 3:
                best = g
    return best


def _render(card, heading: str) -> tuple[str, int]:
    rows = _sessions(card)
    skip = {id(r) for r in rows}
    parts = [p if len(p) <= PART_MAX else p[: PART_MAX - 1].rstrip() + "…" for p in _parts(card, skip)]
    head = " | ".join(parts)
    pre = f"(listed under: {heading})\n" if heading and heading.casefold() not in head.casefold() else ""
    tail = [f"• {t}" for r in rows if (t := " | ".join(_parts(r)))]
    room = SEG_MAX - len(pre) - sum(len(x) + 1 for x in tail)
    if len(head) > max(room, 200):          # cut the blurb, never the session lines
        head = head[: max(room, 200) - 1].rstrip() + "…"
    text = pre + "\n".join([head] + tail)
    if len(text) > SEG_MAX * 2:
        text = text[: SEG_MAX * 2 - 1].rstrip() + "…"
    return text, len(tail)


def render_card(el) -> str:
    """One card element as segment text (session rows as "• " lines; the link is not included)."""
    return _render(el, "")[0]


def _past(text: str, today) -> bool:
    """past_only, but a year-less token repeating an explicit past date ("Aug 27 | … Thursday
    27 August 2026") does not roll forward into next year and keep the card alive."""
    if past_only(text, today):
        return True
    import datetime as _dt
    today = today or _dt.date.today()
    ex = explicit_dates(text)
    if not ex or max(ex) >= today:
        return False
    seen = {(d.month, d.day) for d in ex}
    return all((d.month, d.day) in seen for d in future_dates(text, today))


def _date_keys(t: str) -> set[str]:
    return {re.sub(r"[\W_]+", "", m.group(0).casefold()) for m in DATE_RE.finditer(t or "")}


def segment_page(html: str, site: dict | None = None, today=None, with_json: bool = True) -> Segmentation:
    """Segments of one listing page (see module doc). `site`: legacy site dict (remove_selectors)."""
    site = site or {}
    if not html:
        return Segmentation([])
    soup = BeautifulSoup(html, "html.parser")
    json_segs: list[Segment] = []
    if with_json:
        grp: dict = {}
        for r in json_records(soup.find_all("script")):
            if past_only(r["date"], today):
                continue
            url = re.sub(r"#.*$", "", strip_host(r["url"].replace("\\/", "/")))
            title = re.sub(r"\s+\d{1,2}[:.]\d\d$", "", r["title"])
            grp.setdefault((title, url), []).extend(_compact_date(x) for x in r["date"].split("; "))
        for (title, url), ds in grp.items():
            text = f"{title} | {', '.join(dict.fromkeys(ds))}"
            json_segs.append(Segment(seg_id(text, url), text, url, "json"))
    soup = _clean(soup, site.get("remove_selectors"), keep_consent=bool(site.get("keep_consent")))
    _TXT_MEMO.clear()
    try:
        return _segment(soup, json_segs, today)
    finally:
        _TXT_MEMO.clear()


def _segment(soup, json_segs: list[Segment], today) -> Segmentation:
    root = _root(soup)
    grids = _pick(_candidates(root))
    segs: list[Segment] = []
    seen: set[str] = set()
    seg_keys: set[str] = set()          # date tokens of every card, past ones included (coverage)
    for g in grids:
        for card, heading in zip(g.items, g.headings):
            text, n = _render(card, heading)
            seg_keys |= _date_keys(text)
            if not text or _past(text, today):
                continue
            link = _link(card)
            sid = seg_id(text, link)
            if sid in seen:
                continue
            seen.add(sid)
            segs.append(Segment(sid, text, link, _path(card), n, _anchors(card)))
    page_keys = _date_keys(_txt(root))
    for s in json_segs:
        if s.id not in seen:
            seen.add(s.id)
            segs.append(s)
    return Segmentation(segs, len(page_keys), len(page_keys & seg_keys), [g.path for g in grids])
