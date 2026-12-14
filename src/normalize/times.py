"""Deterministic time parsing: venue strings -> 24h "HH:MM"."""
from __future__ import annotations

import re

__all__ = ["parse_time_text", "all_times", "to_24h"]

_LB = r"(?:(?<=T)|(?<![\w£$€₽.,:/+]))"          # not inside a price/number/date; ISO "T19:30" ok
_HM_COLON = r"(?P<h>[01]?\d|2[0-3]):(?P<m>[0-5]\d)(?::[0-5]\d)?"
_HM_DOT = r"(?P<h>[01]?\d|2[0-3])\.(?P<m>[0-5]\d)"
_CUE = "(?:" + "|".join(rf"(?<=\b{w}\s)" for w in ("at", "from", "doors", "open", "start", "starts", "begins")) + r"|(?<=@\s)|(?<=@))"
_MER = r"\s?(?P<ap>[ap])\.?m\b\.?"

def _g(pat: str, n: str) -> str:
    """Rename h/m/ap groups with suffix n."""
    return pat.replace("?P<h>", f"?P<h{n}>").replace("?P<m>", f"?P<m{n}>").replace("?P<ap>", f"?P<ap{n}>")


_TOKEN = re.compile(_LB + "(?:" + "|".join([
    r"(?P<noon>12\s*noon|noon|midday|12\s*midnight|midnight)",
    _g(_HM_COLON, "1") + "(?:" + _g(_MER, "1") + r")?(?!\d)",
    _g(_HM_DOT, "2") + _g(_MER, "2"),
    r"(?P<h3>1[0-2]|0?\d)" + _g(_MER, "3"),
    _CUE + r"(?P<h4>[01]?\d|2[0-3])\.(?P<m4>[0-5]\d)(?![\d.]*\d)",
]) + ")", re.I)   # order matters: earlier alternatives win at the same position
# bare start hour of a range whose end carries the meridiem: "6–8pm", "10–12pm"
_RANGE_START = re.compile(_LB + r"(?P<h>1[0-2]|0?\d)(?:[.:](?P<m>[0-5]\d))?\s*(?:[–—-]|to)\s*$", re.I)
_NUMERIC_DATE = re.compile(r"(?<!\d)\d{4}-\d\d-\d\d(?!\d)|(?<![\d.:])\d{1,2}(?P<s>[/.-])\d{1,2}(?P=s)\d{2,4}(?![.:]?\d)")
# a meridiem-less start that is really the head of a shared-meridiem range: "at 3.30–4.15pm"
_RANGE_TO_MER = re.compile(r"\s*(?:[–—-]|to)\s*(?:1[0-2]|0?\d)(?:[.:][0-5]\d)?\s?[ap]\.?m\b", re.I)
# dedicated time field: bare "19.30", "19:30", "19", "19h", "19 ч"
_FIELD = re.compile(r"^\s*(?P<h>[01]?\d|2[0-3])(?:[.:h](?P<m>[0-5]\d))?\s*(?:h|hrs?|ч\.?)?\s*$", re.I)
# dedicated time field, whole-string grammar: optional lead word ("с", "в", "from", "until", "начало в"),
# time(s) joined by a range dash / "to" / "до" or a list separator, optional tz or "часов" tail.
# A time is "18.30", "18:30", "18 30", "18h", "18", "7pm", or bare "1830" (field only, minutes % 5 == 0).
_FT = (r"(?:(?P<noon>полуночи|полночи|noon|midnight)|(?P<hh>2[0-3]|[01]\d)(?P<mm>[0-5][05])(?!\d)|(?P<h>2[0-3]|[01]?\d)(?:[.:h ](?P<m>[0-5]\d)(?!\d))?"
       r"(?:\s?(?P<ap>[ap])\.?m\b\.?)?)")
_FSEP = r"(?:\s*(?:[–—-]|to|до|,|&|and|и|/)\s*)"
_FLEAD = r"(?:(?:начало\s+в|начало|from|at|until|till|doors|с|в|от|до|c)\s+)?"
_FTAIL = r"(?:\s*(?:GMT|BST|UTC|PST|EST|CET|MSK|мск|часов|часа|час|ч\.?|hrs?|h))?"
_FT_ONE = re.compile(_FT, re.I)
_FT_ANON = re.sub(r"\?P<\w+>", "", _FT)
_FIELD_FULL = re.compile(r"^\s*" + _FLEAD + _FT_ANON + r"(?:" + _FSEP + _FT_ANON + r")*" + _FTAIL + r"\s*$", re.I)


def _field_times(text: str) -> list[str]:
    """All times of a dedicated time field written in the whole-string grammar above; [] if it doesn't fit."""
    text = text.strip()
    fm = _FIELD_FULL.fullmatch(text)
    if not fm:
        return []
    out: list[str] = []
    body = re.sub(_FLEAD, "", text, count=1, flags=re.I)
    for mt in re.finditer(_FT, body, re.I):
        if mt["noon"]:
            out.append("00:00" if mt["noon"].lower() in ("полуночи", "полночи", "midnight") else "12:00")
            continue
        if mt["hh"]:
            h, mi, ap = int(mt["hh"]), int(mt["mm"]), None
        else:
            h, mi, ap = int(mt["h"]), int(mt["m"] or 0), mt["ap"]
            if h > 12:
                ap = None                                  # "13.15pm", "19:30pm": the 24h hour wins
            if ap:
                return []                                  # 12h with meridiem (shared "4.30 - 8.30pm"): _scan's job
        t = to_24h(h, mi, ap)
        if t is None:
            return []
        out.append(t)
    return out


def to_24h(h: int, m: int, ap: str | None) -> str | None:
    """12h/24h parts -> 'HH:MM' (models._parse_time rules); None if invalid."""
    ap = (ap or "").lower()[:1]
    if ap == "p" and h != 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    if ap and not 0 <= h <= 23:
        return None
    if h > 23 or m > 59:
        return None
    return f"{h:02d}:{m:02d}"


def _scan(text: str) -> list[tuple[int, str]]:
    """(position, HH:MM) for every time token in text."""
    if not text:
        return []
    text = _NUMERIC_DATE.sub(lambda mm: " " * len(mm.group(0)), str(text))
    out: list[tuple[int, str]] = []
    pm: list[tuple[int, int, str]] = []                  # explicit-pm tokens: (start, end, HH:MM)
    for mt in _TOKEN.finditer(text):
        g = mt.groupdict()
        if g["noon"]:
            out.append((mt.start(), "00:00" if "night" in g["noon"].lower() else "12:00"))
            continue
        for i in "1234":
            if g.get("h" + i) is not None:
                h, mi, ap = int(g["h" + i]), int(g.get("m" + i) or 0), g.get("ap" + i)
                break
        else:
            continue
        if ap and h > 12:
            continue                                   # "19pm"
        if not ap and h <= 12 and _RANGE_TO_MER.match(text, mt.end()):
            continue                                   # emitted with the range's meridiem below
        t = to_24h(h, mi, ap)
        if not t:
            continue
        if ap:   # shared meridiem: "6–8pm" -> 18:00, "10–12pm" -> 10:00
            rs = _RANGE_START.search(text[max(0, mt.start() - 12):mt.start()])
            if rs:
                sh, sm = int(rs.group("h")), int(rs.group("m") or 0)
                st = to_24h(sh, sm, ap)
                if st and st > t:
                    st = to_24h(sh, sm, "a" if ap.lower().startswith("p") else "p")
                if st and sh == 12:
                    st = f"12:{sm:02d}"
                if st:
                    out.append((mt.start() - 1, st))
        out.append((mt.start(), t))
        if ap and ap.lower().startswith("p"):
            pm.append((mt.start(), mt.end(), t))
    return _fix_pm_typo(text, out, pm)


# sessions listed in order: "11.30pm and 1.30pm" (RMG family show) is 11:30 then 13:30
_LIST_SEP = re.compile(r"\s*(?:,|&|and|/)\s*$", re.I)


def _fix_pm_typo(text: str, out: list[tuple[int, str]], pm: list[tuple[int, int, str]]) -> list[tuple[int, str]]:
    """A listed pm session later than the next listed pm session is an am typo when the am reading
    puts them in order (10–11pm only; a range "10pm–1am" or a pm/am pair is left alone)."""
    fix: dict[int, str] = {}
    for (s1, e1, t1), (s2, _e2, t2) in zip(pm, pm[1:]):
        h = int(t1[:2])
        if t1 > t2 and 22 <= h <= 23 and f"{h - 12:02d}{t1[2:]}" < t2 and _LIST_SEP.fullmatch(text[e1:s2]):
            fix[s1] = f"{h - 12:02d}{t1[2:]}"
    return [(p, fix.get(p, t)) for p, t in out] if fix else out


def all_times(text: str, field: bool = False) -> list[str]:
    """Every start/end time in text as HH:MM, in order, de-duplicated.
    field=True: text is a dedicated time field, so "18.30 - 19.15", "с 14.00 до 17.00", "в 19.00" also parse."""
    if field and isinstance(text, str):
        ft = _field_times(text)
        if ft:
            return list(dict.fromkeys(ft))
    return list(dict.fromkeys(t for _, t in sorted(_scan(text))))


def parse_time_text(text: str, field: bool = False) -> str | None:
    """First time in text as HH:MM, or None ('Various times', 'TBC').
    field=True: text is a dedicated time field, so bare '19.30' / '19:30' / '19' are accepted."""
    if field and isinstance(text, str):
        fm = _FIELD.match(text)
        if fm:
            return to_24h(int(fm["h"]), int(fm["m"] or 0), None)
    ts = all_times(text, field=field)
    return ts[0] if ts else None
