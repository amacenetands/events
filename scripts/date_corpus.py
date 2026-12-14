#!/usr/bin/env python3
"""Date phrase corpus (pipeline v4 §2.7): harvest, categorise, snapshot, LLM fallback measure.

  harvest   every distinct raw date phrase in cache/memory.db (events.raw_date + RawEvent
            date_text/end_text/recurrence_text/time_text in `extractions`), all cities
            -> tests/fixtures/date_phrases/corpus.jsonl
  report    run the parser over the corpus: ok / unparsed / suspicious, top phrase families
  snapshot  write the golden parse of every corpus phrase -> tests/fixtures/date_phrases/golden.jsonl
  diff      current parse vs golden (review every change before re-snapshotting)
  llm       LLM fallback (src/normalize/date_llm) over unparsed phrases: hit-rate + samples

Each corpus row keeps the crawl day ("today"): year inference depends on it.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.normalize.dates import DateSpec, parse_date_specs, parse_date_text  # noqa: E402
from src.normalize.times import parse_time_text  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "date_phrases"
CORPUS = FIX / "corpus.jsonl"
GOLDEN = FIX / "golden.jsonl"
DB = ROOT / "cache" / "memory.db"
_WS = re.compile(r"\s+")
FAR_PAST_DAYS = 60
FAR_AHEAD_DAYS = 548            # ~18 months
SEG = "#seg:"


def _clean(s) -> str:
    return _WS.sub(" ", str(s or "")).strip()


def _venue_meta() -> tuple[dict[str, str], dict[str, str], dict[str, tuple[str, str]]]:
    """venue -> city, venue -> date_order, city -> (tz, lang)."""
    from src import config
    cities = config.load_cities()
    v_city: dict[str, str] = {}
    v_order: dict[str, str] = {}
    for c in cities.values():
        if not c.sites_path.exists():
            continue
        for v in config.venues_from_file(c.sites_path):
            v_city.setdefault(v.name, c.name)
            v_order.setdefault(v.name, v.fix.date_order)
    return v_city, v_order, {n: (c.tz, c.lang) for n, c in cities.items()}


def _day(iso: str, tz: str) -> str:
    try:
        return dt.datetime.fromisoformat(iso).astimezone(ZoneInfo(tz)).date().isoformat()
    except Exception:
        return (iso or "")[:10]


def harvest(db: Path = DB) -> list[dict]:
    """Distinct (field, phrase, end, recur, city, order) rows with count, example venue, latest crawl day."""
    v_city, v_order, c_meta = _venue_meta()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    acc: dict[tuple, dict] = {}

    def add(field: str, phrase: str, city: str, venue: str, today: str, src: str,
            end: str = "", recur: str = "") -> None:
        phrase, end, recur = _clean(phrase), _clean(end), _clean(recur)
        if not phrase or city not in c_meta:
            return
        order = "mdy" if v_order.get(venue) == "mdy" else "dmy"
        k = (field, phrase, end, recur, city, order)
        r = acc.get(k)
        if r is None:
            tz, lang = c_meta[city]
            acc[k] = dict(field=field, phrase=phrase, end=end, recur=recur, city=city, lang=lang, tz=tz,
                          order=order, today=today, count=1, venue=venue, src=src)
            return
        r["count"] += 1
        if today > r["today"]:
            r["today"], r["venue"], r["src"] = today, venue, src

    for city, ej, at in conn.execute("SELECT city, event_json, extracted_at FROM events"):
        try:
            e = json.loads(ej)
        except ValueError:
            continue
        if e.get("raw_date"):
            src = e.get("source") or e.get("venue") or ""
            add("date", e["raw_date"], city, src, _day(at, c_meta.get(city, ("UTC",))[0]), "events")
    for name, ej, at in conn.execute("SELECT site_name, events_json, extracted_at FROM extractions "
                                     "WHERE events_json LIKE '%date_text%'"):
        venue = name.split(SEG, 1)[0]
        city = v_city.get(venue)
        if city is None:
            continue
        today = _day(at, c_meta[city][0])
        try:
            evs = json.loads(ej)
        except ValueError:
            continue
        for r in evs if isinstance(evs, list) else []:
            if not isinstance(r, dict):
                continue
            if r.get("date_text"):
                add("date", r["date_text"], city, venue, today, "extractions",
                    end=r.get("end_text") or "", recur=r.get("recurrence_text") or "")
            elif r.get("recurrence_text"):
                add("date", r["recurrence_text"], city, venue, today, "extractions")
            if r.get("time_text"):
                add("time", r["time_text"], city, venue, today, "extractions")
    conn.close()
    return sorted(acc.values(), key=lambda r: (r["field"], r["city"], -r["count"], r["phrase"]))


def load_corpus(path: Path = CORPUS) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


# ── parse + categorise ────────────────────────────────────────────────────────

def parse_row(r: dict) -> list[DateSpec]:
    today = dt.date.fromisoformat(r["today"])
    return parse_date_specs(r["phrase"], today, order=r["order"], lang=r["lang"], end_text=r.get("end", ""),
                            recurrence_text=r.get("recur", ""), tz=r["tz"])


def spec_dict(s: DateSpec) -> dict:
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    out = dict(kind=s.kind, start=iso(s.start), end=iso(s.end))
    if s.byday:
        out["byday"] = sorted(s.byday)
    if s.instances:
        out["inst"] = [d.isoformat() for d in s.instances]
    if s.times:
        out["times"] = list(s.times)
    if s.inconsistent:
        out["incons"] = True
    if not s.start_known:
        out["sk"] = False
    if s.exdates:
        out["ex"] = [d.isoformat() for d in s.exdates]
    return out


def golden_of(r: dict) -> list[dict] | str | None:
    if r["field"] == "time":
        return parse_time_text(r["phrase"], field=True)
    return [spec_dict(s) for s in parse_row(r)]


def row_key(r: dict) -> str:
    return "\x1f".join((r["field"], r["city"], r["order"], r["phrase"], r.get("end", ""), r.get("recur", ""), r["today"]))


_DATEISH = re.compile(r"\d|(?<![^\W\d_])(?i:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|mon|tue|wed|thu|fri|sat|sun"
                      r"|янв|фев|мар|апр|ма[яй]|июн|июл|авг|сен|окт|ноя|дек|пн|вт|ср|чт|пт|сб|вс"
                      r"|daily|weekend|today|tonight|tomorrow|сегодня|завтра|ежедневно|выходн)")


_EXPLICIT_YEAR = re.compile(r"(?<!\d)20\d\d(?!\d)|(?<![\d.])\d{1,2}[./-]\d{1,2}[./-]\d\d(?!\d)")


def suspicious(r: dict, specs: list[DateSpec]) -> list[str]:
    """Parsed but implausible. A far past/ahead date with an explicit year is the source's
    (archive pages, far-future placeholders), not the parser's: tagged *_explicit."""
    today = dt.date.fromisoformat(r["today"])
    explicit = bool(_EXPLICIT_YEAR.search(" ".join((r["phrase"], r.get("end", ""), r.get("recur", "")))))
    why: list[str] = []
    for s in specs:
        last = s.end or (s.instances[-1] if s.instances else s.start)
        first = s.start or (s.instances[0] if s.instances else None)
        if last and (today - last).days > FAR_PAST_DAYS:
            why.append("far_past_explicit" if explicit else "far_past")
        if first and (first - today).days > FAR_AHEAD_DAYS:
            why.append("far_ahead_explicit" if explicit else "far_ahead")
        if s.inconsistent:
            why.append("weekday_mismatch")
        if s.start and s.end and s.end < s.start:
            why.append("end_lt_start")
    return sorted(set(why))


def categorise(r: dict) -> tuple[str, list[str]]:
    """('ok'|'unparsed'|'nodate'|'suspicious', reasons). nodate = no date-ish token at all."""
    if r["field"] == "time":
        return ("ok", []) if parse_time_text(r["phrase"], field=True) else ("unparsed", [])
    specs = parse_row(r)
    if not specs:
        whole = " ".join(x for x in (r["phrase"], r.get("end", ""), r.get("recur", "")) if x)
        return ("unparsed" if _DATEISH.search(whole) else "nodate"), []
    why = suspicious(r, specs)
    if why and all(w.endswith("_explicit") for w in why):
        return "ok_explicit_past", why
    if why == ["far_past"] and _WD_TOKEN.search(r["phrase"]):
        return "ok_stale_listing", why          # weekday-confirmed past date (last season's page)
    return ("suspicious" if why else "ok"), why


_WD_TOKEN = re.compile(r"(?i)\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\b|(?<![а-я])(?:пн|вт|ср|чт|пт|сб|вс|понедельник|вторник"
                       r"|сред|четверг|пятниц|суббот|воскресень)[а-я]*")
_SHAPE_SUBS = [
    (re.compile(r"\b20\d\d\b"), "\x01Y"),
    (re.compile(r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
                r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?"), "\x01M"),
    (re.compile(r"(?i)(?<![а-я])(?:янв|фев|мар|апр|ма[яйе]|июн|июл|авг|сен|окт|ноя|дек)[а-я]*\.?"), "\x01M"),
    (re.compile(r"(?i)\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?"), "\x01W"),
    (re.compile(r"(?i)(?<![а-я])(?:пн|вт|ср|чт|пт|сб|вс|понедельник|вторник|сред|четверг|пятниц|суббот|воскресень)[а-я]*"), "\x01W"),
    (re.compile(r"\d+"), "\x01D"),
]
_SHAPE_NAMES = {"\x01Y": "YYYY", "\x01M": "MON", "\x01W": "WD", "\x01D": "D"}


def shape(phrase: str) -> str:
    s = phrase
    for rx, rep in _SHAPE_SUBS:
        s = rx.sub(rep, s)
    for k, v in _SHAPE_NAMES.items():
        s = s.replace(k, v)
    return _WS.sub(" ", s).strip()[:70]


def report(rows: list[dict], top: int = 25, field: str = "date", show: int = 2) -> dict:
    cats = collections.Counter()
    fam: dict[str, collections.Counter] = {"unparsed": collections.Counter(), "suspicious": collections.Counter()}
    ex: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for r in rows:
        if r["field"] != field:
            continue
        c, why = categorise(r)
        cats[c] += 1
        if c in fam:
            k = shape(r["phrase"]) + (f"  [{','.join(why)}]" if why else "")
            fam[c][k] += 1
            if len(ex[(c, k)]) < show:
                ex[(c, k)].append(f"{r['phrase'][:90]!r} @{r['today']} {r['city']}/{r['venue'][:25]}")
    n = sum(cats.values())
    print(f"{field}: {n} phrases  " + "  ".join(f"{k}={v} ({v / max(n, 1):.1%})" for k, v in cats.most_common()))
    for c, cnt in fam.items():
        print(f"\n== top {c} families ==")
        for k, v in cnt.most_common(top):
            print(f"{v:5d}  {k}")
            for e in ex[(c, k)]:
                print(f"         {e}")
    return dict(cats)


# ── golden snapshot ───────────────────────────────────────────────────────────

def snapshot(rows: list[dict], path: Path = GOLDEN) -> int:
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(dict(k=row_key(r), out=golden_of(r)), ensure_ascii=False) + "\n")
    return len(rows)


def diff(rows: list[dict], path: Path = GOLDEN) -> list[tuple[dict, object, object]]:
    gold = {}
    for ln in path.read_text().splitlines():
        if ln.strip():
            d = json.loads(ln)
            gold[d["k"]] = d["out"]
    out = []
    for r in rows:
        k = row_key(r)
        if k not in gold:
            continue
        now = golden_of(r)
        if now != gold[k]:
            out.append((r, gold[k], now))
    return out


# ── LLM fallback measure ──────────────────────────────────────────────────────

def llm_measure(rows: list[dict], limit: int, sample: int, cats: tuple[str, ...] = ("unparsed",)) -> None:
    import asyncio
    import random
    from src.normalize import date_llm
    todo = [r for r in rows if r["field"] == "date" and categorise(r)[0] in cats]
    todo.sort(key=lambda r: -r["count"])
    todo = todo[:limit]
    print(f"LLM fallback over {len(todo)} phrases ({','.join(cats)})")

    async def go():
        return await date_llm.normalise_many(
            [(r["phrase"] + (f" – {r['end']}" if r.get("end") else ""), dt.date.fromisoformat(r["today"]),
              r["tz"], r["lang"]) for r in todo])
    res = asyncio.run(go())
    hits = [(r, x) for r, x in zip(todo, res) if x is not None]
    print(f"resolved {len(hits)}/{len(todo)} ({len(hits) / max(len(todo), 1):.0%})")
    random.seed(7)
    for r, x in random.sample(hits, min(sample, len(hits))):
        g = [(s.start, s.end) for s in parse_row(r)]
        print(f"- {r['phrase'][:80]!r} @{r['today']} -> {x.start}..{x.end} {x.kind} "
              f"{sorted(x.byday) if x.byday else ''} {list(x.times)} [{x.matched}]  grammar={g}")
    miss = [r for r, x in zip(todo, res) if x is None]
    print("\nunresolved examples:")
    for r in miss[:15]:
        print(f"- {r['phrase'][:90]!r}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["harvest", "report", "snapshot", "diff", "llm"])
    ap.add_argument("--field", default="date", choices=["date", "time"])
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--limit", type=int, default=150, help="llm: max phrases sent")
    ap.add_argument("--sample", type=int, default=30, help="llm: spot-check sample size")
    ap.add_argument("--cats", default="unparsed", help="llm: comma list of categories to send (unparsed,nodate,suspicious)")
    a = ap.parse_args(argv)
    if a.cmd == "harvest":
        rows = harvest()
        FIX.mkdir(parents=True, exist_ok=True)
        with CORPUS.open("w") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        c = collections.Counter((r["field"], r["city"]) for r in rows)
        print(f"wrote {len(rows)} rows -> {CORPUS.relative_to(ROOT)}  " + " ".join(f"{k[0]}/{k[1]}={v}" for k, v in sorted(c.items())))
        return
    rows = load_corpus()
    if a.cmd == "report":
        report(rows, a.top, a.field)
    elif a.cmd == "snapshot":
        print(f"golden: {snapshot(rows)} rows -> {GOLDEN.relative_to(ROOT)}")
    elif a.cmd == "diff":
        d = diff(rows)
        for r, old, new in d:
            print(f"{r['phrase'][:100]!r} end={r.get('end', '')!r} @{r['today']} {r['city']}\n   was {old}\n   now {new}")
        print(f"{len(d)} changed")
    elif a.cmd == "llm":
        llm_measure(rows, a.limit, a.sample, tuple(a.cats.split(",")))


if __name__ == "__main__":
    main()
