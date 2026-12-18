"""Named detail-page parsers for the `follow_links` source (`follow: {detail: <name>}`).
A parser turns one event page into a RawEvent when the generic `<time datetime>` reader cannot
(no machine-readable dates on the page)."""
from __future__ import annotations

import re
from datetime import date
from typing import Callable

from ..models import RawEvent
from ..normalize import parse_date_specs
from .base import SourceCtx

__all__ = ["DETAIL_PARSERS", "delfont"]

_MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
_DAY = rf"\d{{1,2}}(?:\s+{_MONTH})?(?:\s+\d{{4}})?"
_UNTIL = re.compile(rf"^Booking until\s+(?P<end>\d{{1,2}}\s+{_MONTH}\s+\d{{4}})$", re.I)
_RANGE = re.compile(rf"^(?P<start>{_DAY})\s+[-–—]\s+(?P<end>\d{{1,2}}\s+{_MONTH}\s+\d{{4}})$", re.I)
_SCHED_END = re.compile(r"^(Show Running Time|Christmas|Extra|First |Latecomers)", re.I)


def _end_of(text: str, today: date) -> tuple[date | None, date | None]:
    specs = parse_date_specs(text, today, tz="Europe/London")
    return (specs[0].start, specs[0].end or specs[0].start) if specs else (None, None)


_TIME = r"\d{1,2}(?:[.:]\d\d)?\s?[ap]m"
_ROW = re.compile(rf"((?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day(?:\s*(?:[-–—&,]|and)\s*(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day)*)"
                  rf"\s*:?\s*({_TIME}(?:\s*(?:&|and)\s*{_TIME})*)", re.I)


def _schedule(lines: list[str]) -> str | None:
    """'Monday - Saturday 7.30pm; Thursday & Saturday 2.30pm' from the 'Performance Schedule' block
    (the label/time halves of a row may sit on separate lines); stops before dated exceptions."""
    try:
        i = lines.index("Performance Schedule")
    except ValueError:
        return None
    block = []
    for ln in lines[i + 1:i + 16]:
        if _SCHED_END.match(ln):
            break
        block.append(ln)
    rows = [f"{d} {t}" for d, t in _ROW.findall(" ".join(block))]
    return "; ".join(rows) or None


def delfont(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Delfont Mackintosh show page: header 'Booking until D Month YYYY' | 'D Month - D Month YYYY',
    'Performance Schedule' weekday/time rows. One run per show (open runs start today)."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    start = end = None
    for ln in lines[:120]:
        m = _UNTIL.match(ln) or _RANGE.match(ln)
        if m:
            end = _end_of(m["end"], ctx.today)[1]
            if m.groupdict().get("start"):
                s_txt = m["start"]
                if not re.search(r"\d{4}$", s_txt):
                    s_txt += " " + str(end.year if end else ctx.today.year)
                if not re.search(rf"{_MONTH}", s_txt):
                    s_txt = re.sub(r"^(\d{1,2})", rf"\1 {m['end'].split()[1]}", s_txt)
                start = _end_of(s_txt, ctx.today)[0]
                if start and end and start > end:       # '19 December - 23 January 2027'
                    start = start.replace(year=start.year - 1)
            break
    if not title or end is None or end < ctx.today:
        return None
    start = max(start or ctx.today, ctx.today)
    return RawEvent(title=title, date_text=f"{start.isoformat()} – {end.isoformat()}",
                    time_text=_schedule(lines), url=url, category_text="theatre", source_kind="follow_links")


_FULL = rf"\d{{1,2}}\s+{_MONTH}\s+\d{{4}}"
_WDAY = r"(?:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\s+)?"
_TEXT_RANGE = re.compile(rf"{_WDAY}(?P<start>{_FULL})(?:\s*[-–—]\s*{_WDAY}(?P<end>{_FULL}))?(?:\s*,?\s*(?:at\s+)?(?P<time>{_TIME}))?", re.I)
_SHORT_RANGE = re.compile(rf"(?:selected dates\s+)?(?:from\s+)?(?P<d1>\d{{1,2}})\s*(?:to|[-–—])\s*(?P<end>\d{{1,2}}\s+(?P<mon>{_MONTH})\s+(?P<yr>\d{{4}}))", re.I)


def text_range(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Detail page whose date is plain text, not <time>: the first '[Weekday] D Month YYYY
    [– D Month YYYY][, 5:00 pm]' line within the first 150 text lines (a dash alone on the next line
    is joined). Past dates are dropped; a run already open starts today."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    for i, ln in enumerate(lines[:150]):
        sm = _SHORT_RANGE.fullmatch(ln)             # 'from 5 to 21 December 2026'
        m = _TEXT_RANGE.fullmatch(" ".join(lines[i:i + 2])) or _TEXT_RANGE.fullmatch(ln)
        if not (sm or m):
            continue
        if sm:
            start = _end_of(f"{sm['d1']} {sm['mon']} {sm['yr']}", ctx.today)[0]
            end = _end_of(sm["end"], ctx.today)[1]
            m = {"time": None}
        else:
            start = _end_of(m["start"], ctx.today)[0]
            end = _end_of(m["end"], ctx.today)[1] if m["end"] else start
        if not title or start is None or end is None or end < ctx.today:
            return None
        if start == end:
            txt = start.isoformat()
        else:
            txt = f"{max(start, ctx.today).isoformat()} – {end.isoformat()}"
        return RawEvent(title=title, date_text=txt, time_text=m["time"], url=url, source_kind="follow_links")
    return None


def text_date(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Detail page whose date is a short plain-text line without a year ('19 November, 6pm',
    'Thursday 17 December, 5.15pm to 8pm', '10 Nov 2026–09 Jan 2027'): the first such line in the first
    70 text lines whose date (or run end) is on/after today. 'last updated' / long prose lines are ignored."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    fallback = None
    for i, ln in enumerate(lines[:70]):
        if len(ln) > 70 or re.search(r"updated|until|\bfrom\b", ln, re.I) or ln == title:
            continue
        specs = parse_date_specs(ln, ctx.today, tz="Europe/London")
        if not specs or specs[0].start is None or specs[0].kind not in ("one_off", "run"):
            continue
        sp = specs[0]
        end = sp.end or sp.start
        if end < ctx.today or (sp.kind == "one_off" and sp.start < ctx.today):
            continue
        txt = sp.start.isoformat() if end == sp.start else f"{max(sp.start, ctx.today).isoformat()} – {end.isoformat()}"
        time = sp.times[0] if sp.times else None
        if time is None and i + 1 < len(lines) and _NEXT_TIME.match(lines[i + 1]):
            time = lines[i + 1]         # '19 December 2026' / '11:00 - 14:00' on the next line
        ev = RawEvent(title=title, date_text=txt, time_text=time, price_text=_free_price(lines[:70]),
                      url=url, source_kind="follow_links")
        if fallback is not None and (time is None or ev.date_text != fallback.date_text):
            continue
        if time is not None:
            return ev
        fallback = fallback or ev       # a header date without a time: look for the same date with one
    return fallback


_CLOCK = r"\d{1,2}(?:[.:]\d\d(?:\s?[ap]m)?|\s?[ap]m)"
_NEXT_TIME = re.compile(rf"^{_CLOCK}(?:\s*(?:[-–—]|to)\s*{_CLOCK})?$", re.I)
_FREE = re.compile(r"\bfree\b", re.I)
_NOT_FREE = re.compile(r"£|free (?:cancel|wi-?fi|park|from)|\bfree[- ](?:range|from)|gluten|dairy|duty|sugar|\bnot free\b", re.I)


def _free_price(lines: list[str]) -> str | None:
    """'Free' when a short line states the event is free ('This session is free and drop-in')."""
    return "Free" if any(_FREE.search(ln) and len(ln) < 160 and not _NOT_FREE.search(ln) for ln in lines) else None


_NUM_RANGE = re.compile(r"\bFrom\s+(\d{1,2})-(\d{1,2})-(\d{4})\s+to\s+(\d{1,2})-(\d{1,2})-(\d{4})\b", re.I)


def num_range(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Detail page with a numeric 'From DD-MM-YYYY to DD-MM-YYYY' line (day-first); past runs are
    dropped, a run already open starts today."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    m = _NUM_RANGE.search(soup.get_text("\n", strip=True))
    if not title or not m:
        return None
    try:
        a, b = date(int(m[3]), int(m[2]), int(m[1])), date(int(m[6]), int(m[5]), int(m[4]))
    except ValueError:
        return None
    if b < ctx.today:
        return None
    txt = b.isoformat() if a == b else f"{max(a, ctx.today).isoformat()} – {b.isoformat()}"
    return RawEvent(title=title, date_text=txt, time_text=None, url=url, source_kind="follow_links")


def labeled_dates(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Detail page with a 'Performance Dates:' label line followed by the dates (year-less,
    '~' as range dash: 'Tuesday 10th ~ Saturday 21st November') and optionally a
    'Performance Time:' label followed by the time. Finished runs are dropped."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    def after(label: str) -> str | None:
        for i, ln in enumerate(lines):
            if ln.lower().rstrip(": ") == label and i + 1 < len(lines):
                return lines[i + 1]
        return None
    dates = after("performance dates")
    if not title or not dates:
        return None
    dates = dates.replace("~", "–")
    specs = parse_date_specs(dates, ctx.today, tz="Europe/London")
    if not specs or specs[0].start is None or (specs[0].end or specs[0].start) < ctx.today:
        return None
    return RawEvent(title=title, date_text=dates, time_text=after("performance time"), url=url,
                    source_kind="follow_links")


_INFO_LABELS = ("date", "dates", "times", "time", "price", "location", "topic", "audience", "type")


def info_labels(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Detail page with an 'Event Information' block of label lines, each label followed by its
    value line(s) up to the next label: 'Date:' 'Sat 13 Feb 2027', 'Times:' '11.00am–4.00pm',
    'Price:' '£16 …', 'Audience:' 'Children 12 and under' 'Families', 'Type:' 'Family Fun Day'
    (Royal Institution). Past dates are dropped."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    fields: dict[str, list[str]] = {}
    cur = None
    for ln in lines:
        key = ln.lower().rstrip(": ")
        if ln.endswith(":") and key in _INFO_LABELS:
            if key in fields:          # a second block (related events) — stop
                break
            cur = key
            fields[cur] = []
        elif cur is not None:
            if len(fields[cur]) >= 4 or ln.lower() in ("back to top",):
                cur = None
                continue
            fields[cur].append(ln)
    date_text = " ".join(fields.get("date") or fields.get("dates") or [])
    if not title or not date_text:
        return None
    specs = parse_date_specs(date_text, ctx.today, tz="Europe/London")
    if not specs or specs[0].start is None or (specs[0].end or specs[0].start) < ctx.today:
        return None
    audience = " ".join(fields.get("audience", []))
    aud = "kids" if re.search(r"children|\bkids?\b", audience, re.I) else \
          "family" if re.search(r"famil", audience, re.I) else ""
    return RawEvent(title=title, date_text=date_text,
                    time_text=" ".join(fields.get("times") or fields.get("time") or []) or None,
                    price_text=" ".join(fields.get("price", [])) or None, url=url,
                    category_text=" ".join(fields.get("type", []))[:40],
                    audience_text=aud, age_text="" if aud else (m[0] if (m := re.search(r"\d{1,2}\s*(?:\+|[-–]\s*\d{1,2})", audience)) else ""),
                    desc=audience[:160] or None, source_kind="follow_links")


_PLACEHOLDER_Z = re.compile(r'<time[^>]*datetime="\d{4}-\d\d-\d\dT(?:12|00):00(?::00)?Z"', re.I)
_LONE_TIME = re.compile(rf"^{_TIME}(?:\s*(?:[-–—]|to)\s*{_TIME})?$", re.I)


def time_text(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Generic `<time datetime>` reader for pages whose datetime is a midnight/noon-UTC placeholder
    ('...T12:00Z', Guildhall): the date is kept, the placeholder clock time is dropped, and the real
    time is the first line that is only a clock time ('6pm', '7.30pm - 9pm') anywhere in the page text
    (it sits right after the date line, far below text_date's window)."""
    from bs4 import BeautifulSoup
    from .follow_links import raw_from_detail
    ev = raw_from_detail(html, url, ctx, link_pattern or r"/event/")
    if ev is None or not _PLACEHOLDER_Z.search(html):
        return ev
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    ev.time_text = next((ln for ln in lines if _LONE_TIME.match(ln)), None)
    return ev


_SESSION_DAY = re.compile(rf"^(?:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH})\s+(\d{{4}})$", re.I)
_SESSION_TIME = re.compile(r"^(\d{1,2}[:.]\d\d)(?:\s?[ap]m)?$", re.I)
MAX_SESSIONS = 120


def multi_session(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> list[RawEvent]:
    """Detail page listing every screening as a day line followed by clock-time lines ('Monday 14th
    December 2026' '15:20' '18:00' 'Tuesday 15th ...', Peckhamplex): one RawEvent per day x time, from
    today to the crawl window end (past days dropped)."""
    from bs4 import BeautifulSoup
    from datetime import timedelta
    from .follow_links import _price, _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    if not title:
        return []
    horizon = ctx.today + timedelta(days=getattr(ctx, "window_days", 90) or 90)
    price = _price(soup, title)
    out: list[RawEvent] = []
    day: date | None = None
    for ln in lines:
        if m := _SESSION_DAY.match(ln):
            day = _end_of(f"{m[1]} {m[2]} {m[3]}", ctx.today)[0]
        elif day is not None and (m := _SESSION_TIME.match(ln)):
            if ctx.today <= day <= horizon:
                out.append(RawEvent(title=title, date_text=day.isoformat(), time_text=m[1].replace(".", ":"),
                                    url=url, price_text=price, source_kind="follow_links"))
        elif day is not None and out and not _SESSION_TIME.match(ln):
            day = None          # prose after the session block ends it
    return out[:MAX_SESSIONS]


_GREEN_SPACES = ("Hampstead Heath", "Highgate Wood", "Queen's Park", "Queens Park", "Epping Forest", "West Ham Park",
                 "Burnham Beeches", "Ashtead Common", "West Wickham Common", "Coulsdon Common", "Kenley Common",
                 "Spring Park", "Farthing Downs", "Riddlesdown", "Stoke Common", "Blackheath", "Wanstead Flats")
_GREEN_RX = re.compile("|".join(re.escape(g) for g in _GREEN_SPACES), re.I)


def green_space(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """City of London green-spaces event page: the space it takes place at (first named in the body:
    Hampstead Heath, Epping Forest, ...) becomes the event's venue; date from a 'When: 11 December 2026 to
    3 January 2027' / 'From D Month to D Month' line, time from the line after it ('Shows at 3pm and 6pm')."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = re.sub(r"\s+-\s+City of London$", "", _title(soup))
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    start = next((i for i, ln in enumerate(lines) if ln.lower() == title.lower() and i > 3), 0)
    body = lines[start + 1:start + 60]
    venue = None
    for ln in body:
        if m := _GREEN_RX.search(ln):
            venue = next(g for g in _GREEN_SPACES if g.lower() == m[0].lower())
            break
    for i, ln in enumerate(body):
        m = re.match(rf"^(?:When:?|Dates?:?|From)\s+(.+{_MONTH}.*\d{{4}}.*)$", ln, re.I)
        if not m or len(ln) > 120:
            continue
        specs = parse_date_specs(m[1], ctx.today, tz="Europe/London")
        if not specs or specs[0].start is None or (specs[0].end or specs[0].start) < ctx.today:
            continue
        sp = specs[0]
        end = sp.end or sp.start
        txt = sp.start.isoformat() if end == sp.start else f"{max(sp.start, ctx.today).isoformat()} – {end.isoformat()}"
        nxt = body[i + 1] if i + 1 < len(body) else ""
        tm = re.search(rf"\bat\s+({_TIME}(?:\s*(?:&|and|,)\s*{_TIME})*)", nxt, re.I)
        return RawEvent(title=title, date_text=txt, time_text=tm[1] if tm else (sp.times[0] if sp.times else None),
                        venue=venue, url=url, source_kind="follow_links")
    return None


_MONTH_YEAR = re.compile(rf"^({_MONTH})\s+(\d{{4}})$", re.I)
_SCHED_DAY = re.compile(rf"^(?:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\s+)?(\d{{1,2}})\s+({_MONTH})(?:\s+(\d{{4}}))?$", re.I)
_CLOCK_RANGE = re.compile(r"^\d{1,2}[.:]\d\d(?:\s*[-–—]\s*\d{1,2}[.:]\d\d)?$")


def scheduled_dates(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> list[RawEvent]:
    """British Museum event/exhibition page. Three shapes: (1) 'Scheduled dates' block - 'December 2026' /
    'Friday 18 December' / 'Times:' / '11.30–13.00' (one RawEvent per day x time up to the crawl horizon);
    (2) 'Event information' block with one 'D Month YYYY' line + a clock range; (3) an exhibition's
    'D Month YYYY – D Month YYYY' run (text_range)."""
    from bs4 import BeautifulSoup
    from datetime import timedelta
    from .follow_links import _price, _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
    if not title:
        return []
    horizon = ctx.today + timedelta(days=getattr(ctx, "window_days", 90) or 90)
    price = _price(soup, title)
    out: list[RawEvent] = []
    start = next((i for i, ln in enumerate(lines)
                  if ln == "Scheduled dates" and i + 1 < len(lines) and _MONTH_YEAR.match(lines[i + 1])), None)
    if start is not None:
        year = day = None
        for ln in lines[start + 1:]:
            if m := _MONTH_YEAR.match(ln):
                year, day = int(m[2]), None
            elif year and (m := _SCHED_DAY.match(ln)):
                day = _end_of(f"{m[1]} {m[2]} {m[3] or year}", ctx.today)[0]
            elif day and _CLOCK_RANGE.match(ln):
                if ctx.today <= day <= horizon:
                    out.append(RawEvent(title=title, date_text=day.isoformat(), time_text=ln.replace(".", ":"),
                                        url=url, price_text=price, source_kind="follow_links"))
            elif ln in ("Times:", "Status:") or ln.lower() in ("sold out", "available", "limited availability", "waitlist"):
                continue
            elif year is not None and day is not None and len(ln) > 40:
                break           # prose after the block
        return out[:MAX_SESSIONS]
    info = next((i for i, ln in enumerate(lines) if ln == "Event information"), None)
    if info is not None and info + 1 < len(lines) and (m := _SCHED_DAY.match(lines[info + 1])) and m[3]:
        day = _end_of(f"{m[1]} {m[2]} {m[3]}", ctx.today)[0]
        if day and day >= ctx.today:
            tm = lines[info + 2] if info + 2 < len(lines) and _CLOCK_RANGE.match(lines[info + 2]) else None
            return [RawEvent(title=title, date_text=day.isoformat(), time_text=tm.replace(".", ":") if tm else None,
                             url=url, price_text=price, source_kind="follow_links")]
        return []
    ev = text_range(html, url, ctx, link_pattern)
    return [ev] if ev else []


_MON3 = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
_ABBR_RANGE = re.compile(rf"^(?P<d1>\d{{1,2}})(?:\s+(?P<m1>{_MON3}))?(?:\s+(?P<y1>\d{{4}}))?\s*[-–—]\s*(?P<d2>\d{{1,2}})\s+(?P<m2>{_MON3})\s+(?P<y2>\d{{4}})$", re.I)


def abbr_range(html: str, url: str, ctx: SourceCtx, link_pattern: str = "") -> RawEvent | None:
    """Detail page whose run is one short line '10 Nov 2026–09 Jan 2027' / '15 Jun–21 Aug 2027' (abbreviated
    months, start year/month optional; Old Vic). Past runs are dropped; a run already open starts today."""
    from bs4 import BeautifulSoup
    from .follow_links import _title
    soup = BeautifulSoup(html, "html.parser")
    title = _title(soup)
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    for ln in (x.strip() for x in soup.get_text("\n", strip=True).splitlines()[:200]):
        m = _ABBR_RANGE.match(ln)
        if not m:
            continue
        end = _end_of(f"{m['d2']} {m['m2'][:3]} {m['y2']}", ctx.today)[0]
        order = "jan feb mar apr may jun jul aug sep oct nov dec".split()
        m1 = (m["m1"] or m["m2"])[:3].lower()
        y1 = m["y1"] or (m["y2"] if order.index(m1) <= order.index(m["m2"][:3].lower()) else str(int(m["y2"]) - 1))
        start = _end_of(f"{m['d1']} {(m['m1'] or m['m2'])[:3]} {y1}", ctx.today)[0]
        if not title or start is None or end is None or end < ctx.today:
            return None
        return RawEvent(title=title, date_text=f"{max(start, ctx.today).isoformat()} – {end.isoformat()}",
                        url=url, source_kind="follow_links")
    return None


DETAIL_PARSERS: dict[str, Callable[..., RawEvent | list[RawEvent] | None]] = {
    "delfont": delfont, "text_range": text_range, "text_date": text_date, "num_range": num_range,
    "labeled_dates": labeled_dates, "info_labels": info_labels, "time_text": time_text,
    "multi_session": multi_session, "scheduled_dates": scheduled_dates, "abbr_range": abbr_range, "green_space": green_space}
