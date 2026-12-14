#!/usr/bin/env python3
"""Evaluate SerpApi Google Events as a coverage benchmark / gap finder.

Usage (venv/bin/python3 scripts/eval_serpapi.py ...):
  --offline-fixture PATH   use a saved response, no key/network
  --pages N                pages per query (start=0,10,..), default 1
  --refresh                ignore cache/serpapi
  --queries "a" "b"        override query set
Needs SERPAPI_API_KEY in env/.env (not in fixture mode).
Quota: SerpApi free plan = 250 searches/month (pricing page), 50/hour; cached
repeats within 1h are free upstream; local cache protects quota anyway.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache" / "serpapi"
DB = ROOT / "cache" / "memory.db"
API = "https://serpapi.com/search.json"

DEFAULT_QUERIES = [
    "kids events in London",
    "family events London this weekend",
    "children's theatre London",
    "kids science events London",
    "family christmas events London",
    "kids workshops London",
    "baby toddler events London",
    "family rave London",
]
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

try:
    from rapidfuzz import fuzz
    def title_sim(a: str, b: str) -> float:  # 0..100
        return fuzz.token_set_ratio(a, b)
    TITLE_MIN = 85.0
except ImportError:
    def title_sim(a: str, b: str) -> float:
        ta, tb = set(a.split()), set(b.split())
        inter = " ".join(sorted(ta & tb))
        sa, sb = (inter + " " + " ".join(sorted(ta - tb))).strip(), (inter + " " + " ".join(sorted(tb - ta))).strip()
        r = lambda x, y: SequenceMatcher(None, x, y).ratio() * 100
        return max(r(a, b), r(sa, sb), r(inter, sa) if inter else 0, r(inter, sb) if inter else 0)
    TITLE_MIN = 80.0


def load_key() -> str | None:
    key = os.environ.get("SERPAPI_API_KEY")
    if key:
        return key
    envp = ROOT / ".env"
    if envp.exists():
        try:
            from dotenv import dotenv_values
            return dotenv_values(envp).get("SERPAPI_API_KEY")
        except ImportError:
            for line in envp.read_text().splitlines():
                k, _, v = line.partition("=")
                if k.strip() == "SERPAPI_API_KEY":
                    return v.strip().strip("'\"")
    return None


def norm_title(s: str) -> str:
    s = re.sub(r"[^\w\s]", " ", (s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def parse_start(s: str | None, today: date) -> str | None:
    """'Dec 13' -> ISO date; year inferred (nearest to today, within -60d..+300d)."""
    if not s:
        return None
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?", s)
    if not m or m.group(1).lower() not in MONTHS:
        return None
    mo, d = MONTHS[m.group(1).lower()], int(m.group(2))
    years = [int(m.group(3))] if m.group(3) else [today.year - 1, today.year, today.year + 1]
    best = None
    for y in years:
        try:
            dt = date(y, mo, d)
        except ValueError:
            continue
        if best is None or abs((dt - today).days) < abs((best - today).days):
            best = dt
    return best.isoformat() if best else None


def domain(url: str) -> str:
    h = urlparse(url if "//" in url else "//" + url).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def normalize(ev: dict, today: date) -> dict:
    d = ev.get("date") or {}
    venue = (ev.get("venue") or {}).get("name") or ""
    addr = ev.get("address") or []
    tickets = [t["link"] for t in ev.get("ticket_info") or [] if t.get("link")]
    return {
        "title": (ev.get("title") or "").strip(),
        "start_date": parse_start(d.get("start_date"), today),
        "when": d.get("when") or "",
        "venue": venue.strip() or (addr[0].split(",")[0].strip() if addr else ""),
        "address": ", ".join(addr),
        "link": ev.get("link") or "",
        "ticket_links": tickets,
    }


def dedupe(evs: list[dict]) -> list[dict]:
    seen, out = set(), []
    for e in evs:
        k = (norm_title(e["title"]), e["start_date"], norm_title(e["venue"]))
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def load_ours(conn: sqlite3.Connection, city: str = "london") -> list[dict]:
    rows = []
    for (j,) in conn.execute("select event_json from events where city=?", (city,)):
        e = json.loads(j)
        e["_nt"] = norm_title(e.get("title", ""))
        rows.append(e)
    return rows


def _url_key(u: str) -> str:
    p = urlparse(u or "")
    return (p.netloc.lower().removeprefix("www.") + p.path.rstrip("/")) if p.netloc else ""


def match(g: dict, ours: list[dict]) -> dict | None:
    """Best of our events matching google event g, or None."""
    gt = norm_title(g["title"])
    gv = norm_title(g["venue"])
    gurls = {_url_key(u) for u in g["ticket_links"] + [g["link"]] if u}
    gurls.discard("")
    best, best_score = None, -1.0
    for o in ours:
        d0, d1 = o.get("date"), o.get("end_date") or o.get("date")
        url_hit = bool(gurls) and _url_key(o.get("url", "")) in gurls and _url_key(o.get("url", "")) != ""
        date_ok = bool(g["start_date"] and d0 and d0 <= g["start_date"] <= (d1 or d0))
        if not (date_ok or url_hit):
            continue
        ts = title_sim(gt, o["_nt"])
        # url hit on a specific (non-root) path counts alone only with date ok
        if not ((date_ok and ts >= TITLE_MIN) or (url_hit and date_ok) or
                (url_hit and ts >= TITLE_MIN)):
            continue
        ov = norm_title(o.get("venue", ""))
        bonus = 10 if gv and ov and title_sim(gv, ov) >= 80 else 0
        score = ts + bonus + (20 if url_hit else 0)
        if score > best_score:
            best, best_score = o, score
    return best


def fetch(query: str, start: int, key: str, refresh: bool, stats: dict, htichips: str) -> dict:
    params = {"engine": "google_events", "q": query, "hl": "en", "gl": "uk",
              "location": "London, England, United Kingdom"}
    if htichips:
        params["htichips"] = htichips
    if start:
        params["start"] = start
    sha = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()[:16]
    path = CACHE / f"{sha}.json"
    if path.exists() and not refresh:
        stats["cached"] += 1
        return json.loads(path.read_text())
    import httpx
    r = httpx.get(API, params={**params, "api_key": key}, timeout=60)
    r.raise_for_status()
    data = r.json()
    CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    stats["searches"] += 1
    return data


def report(gev: list[dict], matched: list[tuple], unmatched: list[dict], stats: dict) -> str:
    n = len(gev)
    pct = 100 * len(matched) / n if n else 0
    L = [f"# SerpApi Google Events eval {date.today()}", "",
         f"- searches used (API): {stats['searches']}, cache hits: {stats['cached']}",
         f"- google events (deduped): {n}", f"- matched: {len(matched)} ({pct:.0f}%)",
         f"- unmatched: {len(unmatched)}", "", "## Candidate venues/sources to add", ""]
    by = defaultdict(list)
    for g in unmatched:
        by[g["venue"] or "(unknown)"].append(g)
    L.append("| venue | n | sample titles | link domains |")
    L.append("|---|---|---|---|")
    for v, es in sorted(by.items(), key=lambda kv: -len(kv[1])):
        doms = sorted({domain(u) for e in es for u in e["ticket_links"] + ([e["link"]] if e["link"] else [])})
        L.append(f"| {v} | {len(es)} | {'; '.join(e['title'] for e in es[:3])} | {', '.join(doms[:4])} |")
    L += ["", "## Matched", ""]
    for g, o in matched:
        L.append(f"- {g['start_date']} {g['title']} -> {o.get('title')} ({o.get('source')})")
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline-fixture")
    ap.add_argument("--pages", type=int, default=1)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--queries", nargs="+", default=DEFAULT_QUERIES)
    ap.add_argument("--htichips", default="date:week")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--city", default="london")
    a = ap.parse_args(argv)
    today = date.today()
    stats = {"searches": 0, "cached": 0}
    raw: list[dict] = []
    if a.offline_fixture:
        raw = json.loads(Path(a.offline_fixture).read_text()).get("events_results", [])
    else:
        key = load_key()
        if not key:
            print("ERROR: SERPAPI_API_KEY missing (env or .env)", file=sys.stderr)
            return 2
        for q in a.queries:
            for p in range(a.pages):
                data = fetch(q, p * 10, key, a.refresh, stats, a.htichips)
                raw += data.get("events_results", [])
    gev = dedupe([normalize(e, today) for e in raw])
    conn = sqlite3.connect(a.db)
    ours = load_ours(conn, a.city)
    matched, unmatched = [], []
    for g in gev:
        o = match(g, ours)
        (matched.append((g, o)) if o else unmatched.append(g))
    md = report(gev, matched, unmatched, stats)
    out = ROOT / "output" / f"serpapi_eval_{today}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(md)
    print(md)
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
