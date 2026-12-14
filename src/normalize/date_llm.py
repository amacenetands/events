"""LLM fallback for date phrases the grammar (dates.py) cannot parse (pipeline v4 §2.7).

Input: phrase + today + city tz + language. Output (validated): start/end ISO dates, times,
kind, weekdays and the substring of the phrase the dates came from. A result is accepted only
when that substring really is in the phrase and the dates are plausible around today.
Results (misses too) are cached in cache/memory.db `date_llm` per (phrase, today's month, lang);
a phrase with a relative day word ('tomorrow') is cached per day.

Off by default: build.py calls fallback_specs() for every unparsed phrase, which always records
it (unparsed_phrases(): "unparsed phrases this crawl") and asks the LLM only when
DATE_LLM_FALLBACK=1. The backend is llm.run_llm's (LLM_BACKEND / DATE_LLM_BACKEND).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import date, timedelta

from .dates import DateSpec, weekday_of

__all__ = ["LLMDate", "enabled", "validate", "to_spec", "normalise_many", "fallback_specs",
           "note_unparsed", "unparsed_phrases", "reset_unparsed", "cache_get", "cache_put"]

PAST_DAYS = 400          # a resolved date may be at most this far before today (stale listings)
AHEAD_DAYS = 548         # ... and start at most ~18 months ahead
MAX_RUN_DAYS = 548
BATCH = 25               # phrases per LLM call
PROMPT_VERSION = 1
_KINDS = ("one_off", "run", "recurring")
_HHMM = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_WS = re.compile(r"\s+")
_RELATIVE = re.compile(r"(?<![\w])(?:today|tonight|tomorrow|yesterday|сегодня|завтра|послезавтра|вчера)(?![\w])", re.I)
_DATEISH = re.compile(r"\d|(?<![^\W\d_])(?i:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|mon|tue|wed|thu|fri|sat|sun"
                      r"|янв|фев|мар|апр|ма[яй]|июн|июл|авг|сен|окт|ноя|дек|пн|вт|ср|чт|пт|сб|вс"
                      r"|daily|weekend|today|tonight|tomorrow|сегодня|завтра|ежедневно|выходн|понедельн|вторн"
                      r"|сред|четверг|пятниц|суббот|воскрес)")
_BARE_DAY = re.compile(r"\d{1,2}(?:st|nd|rd|th)?\.?", re.I)
_WD_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def enabled() -> bool:
    return os.environ.get("DATE_LLM_FALLBACK", "").strip().lower() in ("1", "true", "yes", "on")


def _clean(s: str) -> str:
    return _WS.sub(" ", s or "").strip()


@dataclass(frozen=True)
class LLMDate:
    start: date | None
    end: date | None
    times: tuple[str, ...]
    kind: str
    matched: str
    byday: frozenset[int] | None = None


# ── unparsed registry ("unparsed phrases this crawl") ───────────────────────────

_LOCK = threading.Lock()
_UNPARSED: dict[tuple[str, str], dict] = {}


def note_unparsed(phrase: str, venue: str = "", city: str = "", resolved: bool = False) -> None:
    """Record one phrase the grammar could not parse (date-ish ones only)."""
    p = _clean(phrase)
    if not p or not _DATEISH.search(p):
        return
    with _LOCK:
        r = _UNPARSED.setdefault((city, p), dict(phrase=p, city=city, venue=venue, count=0, llm_resolved=False))
        r["count"] += 1
        r["llm_resolved"] = r["llm_resolved"] or resolved


def unparsed_phrases(reset: bool = False) -> list[dict]:
    """Phrases the grammar failed on since the last reset, most frequent first:
    [{phrase, city, venue (first seen), count, llm_resolved}]. For the crawl report /
    cache/validation.jsonl."""
    with _LOCK:
        out = sorted((dict(r) for r in _UNPARSED.values()), key=lambda r: (-r["count"], r["phrase"]))
        if reset:
            _UNPARSED.clear()
    return out


def reset_unparsed() -> None:
    with _LOCK:
        _UNPARSED.clear()


# ── validation ─────────────────────────────────────────────────────────────────

def _iso(v) -> date | None:
    if not v or not isinstance(v, str):
        return None
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        return None


def validate(obj, phrase: str, today: date) -> LLMDate | None:
    """The model's answer for one phrase -> LLMDate, or None when absent or implausible."""
    if not isinstance(obj, dict):
        return None
    matched = _clean(str(obj.get("matched_substring") or ""))
    if not matched or matched.casefold() not in _clean(phrase).casefold():
        return None
    kind = obj.get("kind")
    if kind not in _KINDS:
        return None
    if _BARE_DAY.fullmatch(matched) or (kind != "recurring" and not re.search(r"\d", matched)
                                       and weekday_of(matched) and not _RELATIVE.search(matched)):
        return None             # '21', 'Sunday': the month/week is not in the phrase (a page header has it)
    start, end = _iso(obj.get("start")), _iso(obj.get("end"))
    if obj.get("start") and start is None or obj.get("end") and end is None:
        return None
    if start is None and end is None and kind != "recurring":
        return None
    lo, hi = today - timedelta(days=PAST_DAYS), today + timedelta(days=AHEAD_DAYS)
    if start is not None and not lo <= start <= hi:
        return None
    if end is not None:
        if start is not None and (end < start or (end - start).days > MAX_RUN_DAYS):
            return None
        if end < lo or end > hi + timedelta(days=MAX_RUN_DAYS):
            return None
    if kind == "one_off" and (start is None or (end is not None and end != start)):
        return None
    times = obj.get("times") or []
    if not isinstance(times, list) or not all(isinstance(t, str) and _HHMM.match(t) for t in times):
        return None
    wds = obj.get("weekdays") or []
    byday = None
    if isinstance(wds, list) and wds:
        idx = {n.lower(): i for i, n in enumerate(_WD_NAMES)}
        days = {idx.get(str(w)[:3].lower()) for w in wds}
        if None in days:
            return None
        byday = frozenset(days)
    if kind == "recurring" and byday is None and start is None:
        return None
    named = weekday_of(phrase)
    if kind == "one_off" and named and start.weekday() not in named:
        return None             # 'Sunday 27th October' -> a Tuesday: the model ignored the weekday
    return LLMDate(start, end if kind != "one_off" else None, tuple(dict.fromkeys(times)), kind, matched, byday)


def to_spec(r: LLMDate, raw: str) -> DateSpec:
    """LLMDate -> DateSpec (sessions unknown unless a single dated day)."""
    i = raw.casefold().find(r.matched.casefold())
    span = (i, i + len(r.matched)) if i >= 0 else None
    one = r.kind == "one_off"
    return DateSpec(kind=r.kind, start=r.start, end=r.end, byday=r.byday, instances=(), times=r.times,
                    sessions_known=one or r.byday is not None, start_known=r.start is not None,
                    inconsistent=False, raw=raw, span=span)


# ── cache ──────────────────────────────────────────────────────────────────────

_DDL = """CREATE TABLE IF NOT EXISTS date_llm (
    phrase TEXT NOT NULL, period TEXT NOT NULL, lang TEXT NOT NULL,
    result_json TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (phrase, period, lang))"""
_ready = False


def _conn():
    global _ready
    from ..store import _conn as conn
    if not _ready:
        with conn:
            conn.execute(_DDL)
        _ready = True
    return conn


def _period(phrase: str, today: date) -> str:
    return today.isoformat() if _RELATIVE.search(phrase) else today.strftime("%Y-%m")


def _key(phrase: str, today: date, lang: str) -> tuple[str, str, str]:
    p = _clean(phrase)
    return p, f"v{PROMPT_VERSION}:{_period(p, today)}", lang


_MISS = object()


def cache_get(phrase: str, today: date, lang: str):
    """Cached raw answer (dict or None for a cached miss), or _MISS when not cached."""
    row = _conn().execute("SELECT result_json FROM date_llm WHERE phrase=? AND period=? AND lang=?",
                          _key(phrase, today, lang)).fetchone()
    if row is None:
        return _MISS
    try:
        return json.loads(row[0])
    except ValueError:
        return _MISS


def cache_put(phrase: str, today: date, lang: str, obj, model: str) -> None:
    from ..store import _now
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO date_llm(phrase, period, lang, result_json, model, created_at) "
                  "VALUES(?,?,?,?,?,?)", (*_key(phrase, today, lang), json.dumps(obj, ensure_ascii=False), model, _now()))


# ── LLM ────────────────────────────────────────────────────────────────────────

def _prompt(items: list[tuple[str, date, str, str]]) -> str:
    today, tz, lang = items[0][1], items[0][2], items[0][3]
    lines = "\n".join(f"{i}. {json.dumps(p, ensure_ascii=False)}" for i, (p, *_rest) in enumerate(items))
    return f"""You normalise event date phrases from {'Russian' if lang == 'ru' else 'English'}-language venue websites.
Today is {today.isoformat()} ({today.strftime('%A')}), timezone {tz}. A date without a year is the next one on/after
about two months before today (a listing may show last season's dates; a weekday written next to the
date decides the year).

For each numbered phrase return one JSON object, or null when it holds no usable date:
{{"i": <number>, "start": "YYYY-MM-DD" or null, "end": "YYYY-MM-DD" or null, "times": ["HH:MM", ...],
 "kind": "one_off" | "run" | "recurring", "weekdays": ["Mon", ...], "matched_substring": "<exact text copied from the phrase that gave the dates>"}}
- one_off: a single day (end null). run: every day (or the listed weekdays) from start to end.
  recurring: a weekly/monthly programme (weekdays required; start/end when stated).
- times: start times only, 24h. matched_substring must be copied verbatim from the phrase.
- Never invent dates that are not implied by the phrase.

Phrases:
{lines}

Answer with only a JSON array of {len(items)} elements in order, no prose."""


def _parse_answer(text: str, n: int) -> list:
    s = text[text.find("["): text.rfind("]") + 1] if "[" in text else ""
    try:
        arr = json.loads(s)
    except ValueError:
        return [None] * n
    out: list = [None] * n
    if not isinstance(arr, list):
        return out
    for k, o in enumerate(arr):
        if isinstance(o, dict):
            i = o.get("i", k)
            if isinstance(i, int) and 0 <= i < n:
                out[i] = o
    return out


def _backend() -> str:
    return (os.environ.get("DATE_LLM_BACKEND") or os.environ.get("LLM_BACKEND")
            or os.environ.get("EXTRACTION_BACKEND", "deepseek")).lower()


async def normalise_many(items: list[tuple[str, date, str, str]], *, concurrency: int = 3,
                         use_cache: bool = True) -> list[LLMDate | None]:
    """[(phrase, today, tz, lang)] -> validated LLMDate per item (None = unresolved). Cached
    answers are reused; the rest go to the LLM in batches of BATCH (grouped by today/tz/lang)."""
    from ..llm import current_model_label, run_llm
    raw: list = [_MISS] * len(items)
    if use_cache:
        for k, (p, today, _tz, lang) in enumerate(items):
            raw[k] = cache_get(p, today, lang)
    todo = [k for k, v in enumerate(raw) if v is _MISS]
    groups: dict[tuple, list[int]] = {}
    for k in todo:
        groups.setdefault(items[k][1:], []).append(k)
    batches = [ks[i:i + BATCH] for ks in groups.values() for i in range(0, len(ks), BATCH)]
    sem = asyncio.Semaphore(concurrency)
    backend = _backend()

    async def one(ks: list[int]) -> None:
        sub = [items[k] for k in ks]
        async with sem:
            try:
                ans = await run_llm(_prompt(sub), backend=backend, max_output_tokens=4096, timeout=180, retries=2)
            except Exception:
                return                                  # not cached: retried next time
        for k, o in zip(ks, _parse_answer(ans, len(ks))):
            raw[k] = o
            cache_put(items[k][0], items[k][1], items[k][3], o, current_model_label(backend))

    await asyncio.gather(*(one(b) for b in batches))
    return [validate(o, it[0], it[1]) if o is not _MISS else None for o, it in zip(raw, items)]


def _run_sync(coro, timeout: float):
    """Run a coroutine to completion from sync code, even inside a running event loop."""
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, coro).result(timeout=timeout)


def fallback_specs(text: str, today: date, *, end_text: str = "", recurrence_text: str = "",
                   tz: str = "UTC", lang: str = "en", venue: str = "", city: str = "") -> list[DateSpec]:
    """build.py's hook for a phrase the grammar returned nothing for: records it as unparsed
    and, with DATE_LLM_FALLBACK=1, asks the LLM (cache first). [] when unresolved; never raises."""
    phrase = " – ".join(p for p in (_clean(text), _clean(end_text), _clean(recurrence_text)) if p)
    if not phrase:
        return []
    res = None
    if enabled():
        try:
            hit = cache_get(phrase, today, lang)
            if hit is not _MISS:
                res = validate(hit, phrase, today)
            else:
                res = _run_sync(normalise_many([(phrase, today, tz, lang)], use_cache=False), timeout=240)[0]
        except Exception:
            res = None
    note_unparsed(phrase, venue, city, resolved=res is not None)
    return [to_spec(res, text or phrase)] if res is not None else []
