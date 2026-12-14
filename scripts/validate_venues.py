#!/usr/bin/env python3
"""
Venue checks for sites/<city>.yaml: live reachability + page fingerprint, or the offline
fetch/coverage status of the last crawl.

Usage:
  python scripts/validate_venues.py --city moscow            # reachability (HTTP GET, 8 concurrent)
  python scripts/validate_venues.py --city moscow --dead-only
  python scripts/validate_venues.py --venue "Barbican"       # one venue (name substring), any city
  python scripts/validate_venues.py --city moscow --probe    # + platform / JSON-LD / feeds / suggestion
  python scripts/validate_venues.py --url https://x/afisha/ --city moscow   # probe a URL not yet in YAML
  python scripts/validate_venues.py --city moscow --status   # offline: last fetch status + events per venue
  python scripts/validate_venues.py --city moscow --adapter-check "Venue" \
      --adapter '{kind: cards, card: li.event, title: h3, date: .when}'   # offline, on the stored page
  python scripts/validate_venues.py --fix-skip               # also check skip:true / disabled venues
  python scripts/validate_venues.py --triage [--city X|all]  # offline: last crawl vs `health:` -> NEW / FIXED? / RECHECK / INVALID / KNOWN
  python scripts/validate_venues.py --triage --probe-disabled  # + plain GET of disabled venues due recheck (no bypass)
  python scripts/validate_venues.py --triage --agent         # YAML worklist (NEW + RECHECK) for an agent
      (--triage also prints COVERAGE: regression / aggregator_only / unconfigured_venue and
       VALIDATION: crawl_date_mass / ungrounded_title / plausibility flags; --no-validate skips them)

Browser-mode venues are fetched over plain HTTP too: a 200 there only proves the host is up.
Exit 1 when any checked venue is dead (or, with --status, never fetched / blocked / 0 events,
or, with --triage, any NEW / FIXED? venue).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TIMEOUT = 20.0
CONCURRENCY = 8
THIN_TEXT = 1500          # visible chars below which a listing is "thin" (JS shell / needs browser)
STALE_DAYS = 7

_FEED = re.compile(r"""<link[^>]+type=["'](application/(?:rss|atom)\+xml|text/calendar)["'][^>]*>""", re.I)
_ICS_HREF = re.compile(r"""href=["']([^"']+?(?:\.ics|[?&]ical=1|/ical/?|webcal:[^"']+))["']""", re.I)
_HREF = re.compile(r"""href=["']([^"']+)["']""", re.I)
_NEXT = re.compile(r"""<script[^>]+id=["']__NEXT_DATA__["']|window\.__NUXT__""", re.I)
_TIME_TAG = re.compile(r"<time[^>]+datetime=", re.I)


# ── pure page fingerprint (tested offline) ───────────────────────────────────

def probe_page(html: str, url: str = "") -> dict:
    """What a listing page offers the pipeline: platform, JSON-LD events, feeds, SSR data."""
    from src.fetch.types import is_blocked_page, visible_text
    from src.sources.jsonld import event_nodes
    from src.sources.platforms import detect_platform
    feeds = []
    for m in _FEED.finditer(html):
        h = _HREF.search(m.group(0))
        if h:
            feeds.append(h.group(1))
    feeds += [h for h in _ICS_HREF.findall(html) if h not in feeds]
    try:
        n_ld = len(event_nodes(html))
    except Exception:   # noqa: BLE001 — malformed LD must not sink a probe
        n_ld = 0
    plat = detect_platform(html, url)
    return {
        "blocked": is_blocked_page(html),
        "text_len": len(visible_text(html)),
        "platform": f"{plat[0]}:{plat[1]}" if plat else None,
        "jsonld_events": n_ld,
        "time_tags": len(_TIME_TAG.findall(html)),
        "ssr_data": bool(_NEXT.search(html)),
        "feeds": feeds[:5],
    }


def suggest(p: dict) -> dict:
    """First guess at `fetch` / `extract` for a probed page; the agent confirms with --test-site."""
    if p["blocked"]:
        return {"fetch": None, "extract": None,
                "why": "bot wall: find a feed/ICS/platform API/aggregator, else disable"}
    if p["platform"] and p["platform"].startswith("spektrix"):
        return {"fetch": "http", "extract": ["spektrix", "jsonld", "llm"], "why": p["platform"]}
    if p["jsonld_events"] >= 3:
        return {"fetch": "http", "extract": ["jsonld", "llm"], "why": f"{p['jsonld_events']} JSON-LD events"}
    if p["text_len"] < THIN_TEXT:
        return {"fetch": "browser", "extract": ["jsonld", "adapter", "llm"],
                "why": f"thin page ({p['text_len']} chars): JS-rendered, or propose an adapter"}
    return {"fetch": "http", "extract": ["jsonld", "adapter", "llm"], "why": "server-rendered listing"}


def adapter_check(html: str, adapter: dict, today, lang: str = "en", min_records: int = 3,
                  order: str = "dmy") -> dict:
    """Run an adapter config over a page: records, how many carry a parseable date, verdict.
    ok = ≥ min_records records and ≥ 80% of them dated (what `direct` adapters need)."""
    from src.normalize.dates import parse_date_text
    from src.sources.adapters import get_adapter
    recs = get_adapter({"adapter": adapter}).records(html, {"adapter": adapter}, today=today)
    dated = 0
    for r in recs:
        try:
            if r.date and parse_date_text(r.date, today, lang=lang, order=order) is not None:
                dated += 1
        except Exception:   # noqa: BLE001
            pass
    ok = len(recs) >= min_records and dated >= 0.8 * len(recs)
    return {"records": len(recs), "dated": dated, "ok": ok,
            "sample": [r.line()[:140] for r in recs[:5]]}


def run_adapter_check(city: str | None, venue: str, adapter_yaml: str | None, min_records: int) -> int:
    import yaml
    from src.config import get_city, venues_from_file
    from src.fetch import cached_result
    from src.query import city_today, Filter
    c = get_city(city)
    cfg = next((v for v in venues_from_file(c.sites_path) if v.name.lower() == venue.lower()), None)
    if cfg is None:
        print(f"no venue {venue!r} in {c.sites}")
        return 1
    adapter = yaml.safe_load(adapter_yaml) if adapter_yaml else cfg.adapter
    if not isinstance(adapter, dict) or "kind" not in adapter:
        print("--adapter must be a YAML mapping with `kind` (or the venue must have one)")
        return 1
    today = city_today(Filter(city=c.name))
    fr = cached_result(cfg, today)
    if not fr.body:
        print(f"{cfg.name}: {fr.status.value} — {fr.note}. Fetch it first: "
              f"main.py crawl --city {c.name} --test-site \"{cfg.name}\"")
        return 1
    try:
        r = adapter_check(fr.body, adapter, today, c.lang, min_records, cfg.fix.date_order)
    except KeyError as e:          # unknown kind, or a required key (cards: `card`) missing
        print(f"bad adapter {adapter}: {e}")
        return 1
    print(f"{cfg.name}: {r['records']} records, {r['dated']} with a parseable date -> "
          f"{'OK' if r['ok'] else 'NOT OK'} (adapter {adapter})")
    for line in r["sample"]:
        print("  " + line)
    return 0 if r["ok"] else 1


# ── live checks ──────────────────────────────────────────────────────────────

def _headers(lang: str) -> dict:
    from src.fetch.headers import HEADERS
    al = {"en": "en-GB,en;q=0.9"}.get(lang, f"{lang},en;q=0.7")
    return {**HEADERS, "Accept-Language": al}


async def check_url(client: httpx.AsyncClient, name: str, url: str, mode: str = "http",
                    probe: bool = False) -> dict:
    """GET (redirects followed). ok = reachable; warn = 403/429/503 or a bot wall (likely fine
    in a browser, but the http fetcher will be blocked); ssl = only works with verify off."""
    r0 = {"name": name, "url": url, "mode": mode, "ok": False, "warn": False, "ssl": False, "final": None,
          "bot_wall": False}
    try:
        try:
            r = await client.get(url, timeout=TIMEOUT)
        except httpx.ConnectError as e:
            if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
                raise
            async with httpx.AsyncClient(headers=client.headers, follow_redirects=True, verify=False) as c2:
                r = await c2.get(url, timeout=TIMEOUT)
            r0["ssl"] = True
    except httpx.TimeoutException:
        return {**r0, "status": "TIMEOUT"}
    except httpx.TooManyRedirects:
        return {**r0, "status": "REDIRECT_LOOP"}
    except Exception as e:   # noqa: BLE001
        return {**r0, "status": f"ERR:{type(e).__name__}"}
    final = str(r.url)
    out = {**r0, "status": r.status_code,
           "final": final if final.rstrip("/") != url.rstrip("/") else None}
    body = r.text if r.status_code < 500 or r.status_code == 503 else ""   # walls are often 503
    p = probe_page(body, final) if body else None
    blocked = bool(p and p["blocked"])
    out["bot_wall"] = blocked
    out["ok"] = r.status_code < 400 or r.status_code in (403, 429)
    out["warn"] = r.status_code in (403, 429, 503) or blocked or out["ssl"]
    if r.status_code == 503 and blocked:
        out["ok"] = True
    if probe and p:
        out["probe"] = p
        out["suggest"] = suggest(p)
    return out


def _select(city: str | None, venue: str | None, fix_skip: bool):
    from src.config import get_city, load_cities, venues_from_file
    cities = [get_city(city)] if city else list(load_cities().values())
    out, skipped = [], []
    for c in cities:
        if not c.sites_path.exists():
            continue
        for v in venues_from_file(c.sites_path):
            if venue and venue.lower() not in v.name.lower():
                continue
            if (v.skip or v.disabled) and not fix_skip:
                skipped.append(v.name)
                continue
            out.append((c, v))
    return out, skipped


async def run(city: str | None, venue: str | None, dead_only: bool, fix_skip: bool, probe: bool,
              as_json: bool) -> int:
    from datetime import date
    pairs, skipped = _select(city, venue, fix_skip)
    if not pairs:
        print("no venues matched")
        return 1
    lang = pairs[0][0].lang
    print(f"Checking {len(pairs)} venues ({len(skipped)} skip/disabled not checked)...\n", flush=True)
    sem = asyncio.Semaphore(CONCURRENCY)
    year = date.today().year
    async with httpx.AsyncClient(headers=_headers(lang), follow_redirects=True,
                                 limits=httpx.Limits(max_connections=2 * CONCURRENCY)) as client:
        async def one(v):
            async with sem:
                return await check_url(client, v.name, v.resolved_url(year), v.fetch.mode, probe)
        results = await asyncio.gather(*(one(v) for _, v in pairs))

    if as_json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return 1 if any(not r["ok"] for r in results) else 0
    ok = [r for r in results if r["ok"] and not r["warn"]]
    warned = [r for r in results if r["ok"] and r["warn"]]
    dead = [r for r in results if not r["ok"]]

    def line(tag: str, r: dict) -> str:
        s = f"  {tag:<4} {str(r['status']):>13}  {r['name']}"
        if r["mode"] != "http":
            s += f"  [{r['mode']}]"
        if r["ssl"]:
            s += "  (bad TLS cert: works only with verify off)"
        if r.get("bot_wall"):
            s += "  (bot wall)"
        if r["final"]:
            s += f"\n{'':>21}→ {r['final']}"
        if "probe" in r:
            p, sg = r["probe"], r["suggest"]
            s += (f"\n{'':>21}platform={p['platform']} jsonld={p['jsonld_events']} time_tags={p['time_tags']}"
                  f" ssr={p['ssr_data']} text={p['text_len']} feeds={p['feeds'] or '-'}"
                  f"\n{'':>21}suggest: fetch={sg['fetch']} extract={sg['extract']} ({sg['why']})")
        return s

    if not dead_only:
        for r in ok:
            print(line("OK", r))
        for r in warned:
            print(line("WARN", r))
    if dead:
        print(f"\n{'=' * 50}\nDEAD ({len(dead)}):")
        for r in dead:
            print(line("DEAD", r))
            print(f"{'':>21}{r['url']}")
    print(f"\nSummary: {len(ok)} OK · {len(warned)} warn (403/429/503, bot wall or bad cert) · "
          f"{len(dead)} dead · {len(skipped)} skip/disabled not checked")
    return 1 if dead else 0


async def run_url(url: str, city: str | None) -> int:
    from src.config import get_city
    async with httpx.AsyncClient(headers=_headers(get_city(city).lang), follow_redirects=True) as client:
        r = await check_url(client, url, url, probe=True)
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r["ok"] else 1


# ── offline status (last crawl) ──────────────────────────────────────────────

def status_rows(city: str, venues=None) -> list[dict]:
    """One row per active venue of `city`: last fetch status/age + events in the table."""
    from src import events_db
    from src.fetch.report import fetch_status_report
    counts: dict[str, int] = {}
    for e in events_db.load_events(city).events:
        counts[e.source] = counts.get(e.source, 0) + 1
    now = datetime.now(timezone.utc)
    out = []
    for r in fetch_status_report(city if venues is None else venues):
        age = None
        if r.get("fetched_at"):
            d = datetime.fromisoformat(r["fetched_at"])
            age = (now - (d if d.tzinfo else d.replace(tzinfo=timezone.utc))).total_seconds() / 86400
        st = r.get("status")
        bucket = ("no_fetch_row" if st is None and not r.get("fetched_at")
                  else "blocked" if st == "blocked"
                  else "error" if st in ("error", "empty")
                  else "stale" if age is not None and age > STALE_DAYS
                  else "zero_events" if not counts.get(r["name"])
                  else "ok")
        out.append({"name": r["name"], "bucket": bucket, "status": st, "age_days": age,
                    "events": counts.get(r["name"], 0), "note": r.get("note"), "url": r.get("url"),
                    "http_code": r.get("http_code"), "fail_streak": r.get("fail_streak") or 0,
                    "html_len": r.get("html_len") or 0})
    return out


def run_status(city: str) -> int:
    rows = status_rows(city)
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["bucket"], []).append(r)
    for b in ("no_fetch_row", "blocked", "error", "stale", "zero_events", "ok"):
        rs = by.get(b, [])
        if not rs:
            continue
        print(f"\n{b} ({len(rs)}):")
        for r in sorted(rs, key=lambda r: -r["events"]):
            age = f"{r['age_days']:.1f}d" if r["age_days"] is not None else "-"
            note = f"  {r['note'][:70]}" if r.get("note") and b != "ok" else ""
            print(f"  {r['events']:>4} ev  {age:>6}  {r['name']}{note}")
    print("\nSummary: " + " · ".join(f"{len(by.get(b, []))} {b}" for b in
                                     ("ok", "zero_events", "stale", "error", "blocked", "no_fetch_row")))
    return 0 if len(by.get("ok", [])) == len(rows) else 1


# ── triage: last crawl vs `health:` ──────────────────────────────────────────

TRIAGE_SECTIONS = ("NEW", "FIXED?", "RECHECK", "INVALID")


async def probe_disabled(items: dict[tuple[str, str], tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """Plain GET (city-language crawler headers, no bypass, no retries, no LLM) per
    {(city, name): (url, lang)}. ok = a page's worth of text, not a wall.
    Returns {(city, name): {ok, status, http_code, note, text_len}}."""
    from src.fetch.http import classify
    from src.fetch.types import FetchStatus, visible_text
    from src.health import THIN_TEXT
    sem = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient(follow_redirects=True) as client:
        async def one(url, lang):
            async with sem:
                try:
                    fr = classify(await client.get(url, headers=_headers(lang), timeout=TIMEOUT), url)
                except Exception as e:      # noqa: BLE001
                    from src.fetch.types import FetchResult
                    fr = FetchResult(FetchStatus.ERROR, url=url, note=f"{type(e).__name__}: {e}"[:300])
            n = len(visible_text(fr.body))
            return {"ok": fr.status is FetchStatus.OK and n >= THIN_TEXT, "status": fr.status.value,
                    "http_code": fr.http_code, "note": fr.note, "text_len": n}
        res = await asyncio.gather(*(one(u, lang) for u, lang in items.values()))
    return dict(zip(items, res))


def triage_rows(city: str, probes: dict | None = None, probe_only: bool = False) -> dict:
    """Classify every problem venue of `city` against its `health:` block. A bad entry becomes an
    INVALID message; the rest of the city is still triaged.
    -> {rows: [{section, city, name, url, symptom, prov, health, streak, html, disabled}], known, unfetched, invalid: [msg], today}.
    probes: {(city, name): probe result} for disabled venues (None = not probed).
    probe_only: just the disabled venues that need probing, {(city, name): (url, lang)}."""
    from zoneinfo import ZoneInfo
    from src import store
    from src.config import get_city, venues_lenient
    from src.fetch.types import visible_text
    from src.health import FAILED, is_due, provisional_issue, triage_section
    c = get_city(city)
    today = datetime.now(ZoneInfo(c.tz)).date()
    out = {"rows": [], "known": 0, "unfetched": 0, "invalid": [], "today": today}
    cfgs, bad = venues_lenient(c.sites_path)
    out["invalid"] += [f"{n}: {m}" for n, m in bad]
    good = []
    for v in cfgs:
        off = v.disabled or v.skip
        if v.health and (v.health.symptom == "disabled") != off:
            out["invalid"].append(f"{v.name}: health.symptom must be "
                                  f"{'disabled for a disabled/skip venue' if off else 'an active symptom, not disabled'}"
                                  f" (got {v.health.symptom!r})")
        elif v.city is None or v.city.lower() == c.name:
            good.append(v)
    off = [v for v in good if v.disabled or v.skip]
    active = [v for v in good if v not in off and not set(c.parked_tags) & set(v.tags)]
    by_name = {v.name: v for v in good}
    if probe_only:
        return {(c.name, v.name): (v.resolved_url(today.year), c.lang) for v in off
                if v.health is None or is_due(v.health, today)}

    def add(v, symptom, section, prov, streak=0, html=""):
        if section == "KNOWN":
            out["known"] += 1
        elif section:
            out["rows"].append({"section": section, "city": c.name, "name": v.name,
                                "url": v.resolved_url(today.year), "symptom": symptom, "prov": prov,
                                "health": v.health, "streak": streak, "html": html,
                                "disabled": symptom == "disabled"})

    for r in status_rows(c.name, active):
        v = by_name.get(r["name"])
        if v is None:
            continue
        if r["bucket"] == "no_fetch_row":
            out["unfetched"] += 1
            continue
        symptom = "empty" if r["bucket"] == "error" and r["status"] == "empty" else r["bucket"]
        sec = triage_section(symptom, v.health, today)
        html, prov = "", "-"
        if sec in ("NEW", "RECHECK"):
            if r["status"] not in FAILED:       # a failed fetch leaves the previous good body in the store
                html = (store.get_scrape(v.resolved_url(today.year)) or {}).get("html") or ""
            rows = 0
            if v.adapter and html:
                try:
                    from src.query import Filter, city_today
                    rows = adapter_check(html, v.adapter, city_today(Filter(city=c.name)), c.lang)["records"]
                except Exception:   # noqa: BLE001
                    rows = 0
            prov = provisional_issue(status=r["status"], http_code=r["http_code"], note=r["note"] or "",
                                     html=html, text_len=len(visible_text(html)) if html else None,
                                     has_adapter=bool(v.adapter), adapter_rows=rows, n_events=r["events"])
        add(v, symptom, sec, prov, r["fail_streak"], html)
    for v in off:
        p = (probes or {}).get((c.name, v.name))
        sec = triage_section("disabled", v.health, today, probe_ok=p["ok"] if p else None)
        prov = "-"
        if p and not p["ok"]:
            prov = provisional_issue(status=p["status"], http_code=p["http_code"], note=p["note"],
                                     text_len=p["text_len"], n_events=0)
        add(v, "disabled", sec, prov)
    return out


def _hint(r: dict) -> str:
    if r["section"] != "FIXED?":
        return ""
    return "re-enable; remove health block" if r["disabled"] else "remove health block"


def _health_cols(h) -> tuple[str, str]:
    if h is None:
        return "-", "-"
    return f"{h.issue}/{h.verdict}", f"{h.checked}"


COVERAGE_RULES = ("regression", "aggregator_only", "unconfigured_venue", "time_fill_drop")


def validation_rows(cities: list[str]) -> dict[str, list[dict]]:
    """{city: rolled-up src/validate issues over the current DB set} (offline; no writes)."""
    from src import validate
    out = {}
    for cn in cities:
        try:
            out[cn] = validate.rollup(validate.audit_city(cn))
        except Exception as e:   # noqa: BLE001 — a validator bug must not hide the triage
            out[cn] = [{"rule": "validate_failed", "level": "source", "source": "-", "venue": "", "n": 0,
                        "detail": f"{type(e).__name__}: {e}"[:200], "action": "flag"}]
    return out


def _vname(i: dict) -> str:
    return (i["venue"] if i["level"] == "venue" else i["source"]) or i["venue"] or "-"


def run_triage(city: str | None, probe: bool, agent: bool, validate: bool = True) -> int:
    from src.config import city_names, get_city
    cities = [city] if city else city_names()
    vrows = validation_rows(cities) if validate else {}
    probes: dict = {}
    if probe:
        todo = {}
        for cn in cities:
            todo.update(triage_rows(cn, probe_only=True))
        probes = asyncio.run(probe_disabled(todo)) if todo else {}
    res = {cn: triage_rows(cn, probes) for cn in cities}
    allrows = [r for cn in cities for r in res[cn]["rows"]]
    rows = allrows
    invalid = [(cn, m) for cn in cities for m in res[cn]["invalid"]]
    if agent:
        import yaml
        items = []
        for r in allrows:
            if r["section"] == "INVALID":
                continue
            h = r["health"]
            prev = {**h.model_dump(mode="json", exclude_none=True)} if h else None
            path = None
            if r["html"]:
                d = Path(__file__).resolve().parent.parent / "cache" / "triage" / r["city"]
                d.mkdir(parents=True, exist_ok=True)
                path = str(d / (re.sub(r"[^A-Za-z0-9]+", "-", r["name"]).strip("-").lower() + ".html"))
                Path(path).write_text(r["html"], encoding="utf-8")
            it = {"section": r["section"], "city": r["city"], "name": r["name"], "url": r["url"],
                  "symptom": r["symptom"], "prov_issue": r["prov"], "prev_health": prev, "cached_html_path": path}
            if r["section"] == "FIXED?":
                it["action"] = _hint(r)
            items.append(it)
        items += [{"section": "INVALID", "city": cn, "error": m} for cn, m in invalid]
        items += [{"section": "COVERAGE" if i["rule"] in COVERAGE_RULES else "VALIDATION", "city": cn,
                   "rule": i["rule"], "name": _vname(i), "n": i["n"], "detail": i["detail"]}
                  for cn, rs in vrows.items() for i in rs]
        print(yaml.safe_dump(items, allow_unicode=True, sort_keys=False, width=200), end="")
    else:
        print("section\tcity\tname\tsymptom\tprov_issue\thealth\tchecked\tage/streak\thint")
        for sec in TRIAGE_SECTIONS:
            rs = [r for r in rows if r["section"] == sec]
            inv = invalid if sec == "INVALID" else []
            if not rs and not inv:
                continue
            print(f"## {sec} ({len(rs) + len(inv)})")
            for cn, m in inv:
                print(f"INVALID\t{cn}\t-\t-\t-\t-\t-\t-\t{m}")
            for r in rs:
                h, chk = _health_cols(r["health"])
                age = f"{(res[r['city']]['today'] - r['health'].checked).days}d" if r["health"] else "-"
                print(f"{sec}\t{r['city']}\t{r['name']}\t{r['symptom']}\t{r['prov']}\t{h}\t{chk}"
                      f"\t{age}/s{r['streak']}\t{_hint(r)}")
        print("## KNOWN: " + (" ".join(f"{cn}={res[cn]['known']}" for cn in cities if res[cn]["known"]) or "-"))
        try:       # media leads about venues we crawl but have no row for (main.py media -> cache/media/missed.json)
            mm = json.loads((Path(__file__).resolve().parent.parent / "cache" / "media" / "missed.json").read_text())
            if mm.get("venues"):
                print(f"## MEDIA-MISSED ({mm['date']}; see output/media_missed_{mm['date']}.md): " + " ".join(
                    f"{v.replace(' ', '_')}={r['missed']}/{r['ours']}rows"
                    for v, r in sorted(mm["venues"].items(), key=lambda kv: -kv[1]["missed"])[:12]))
        except (OSError, ValueError, KeyError):
            pass
        for sec, want in (("COVERAGE", True), ("VALIDATION", False)):
            rs = [(cn, i) for cn in cities for i in vrows.get(cn, []) if (i["rule"] in COVERAGE_RULES) == want]
            if rs:
                print(f"## {sec} ({len(rs)}): rule\tcity\tsource/venue\tn\tdetail")
                for cn, i in rs:
                    print(f"{sec}\t{i['rule']}\t{cn}\t{_vname(i)}\tn={i['n']}\t{i['detail'][:140]}")
        unf = " ".join(f"{cn}={res[cn]['unfetched']}" for cn in cities if res[cn]["unfetched"])
        if unf:
            print(f"## UNFETCHED (never crawled, not triaged): {unf}")
        print("## counts " + " ".join(
            f"{sec}={sum(r['section'] == sec for r in rows) + (len(invalid) if sec == 'INVALID' else 0)}"
            for sec in TRIAGE_SECTIONS))
    return 1 if invalid or any(r["section"] in ("NEW", "FIXED?") for r in rows) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--city", help="cities.yaml name (default: every city; --status/--url: london)")
    p.add_argument("--venue", metavar="NAME", help="only venues whose name contains this")
    p.add_argument("--dead-only", action="store_true", help="only print failures")
    p.add_argument("--fix-skip", action="store_true", help="also check skip:true / disabled venues")
    p.add_argument("--probe", action="store_true", help="fingerprint each page and suggest fetch/extract")
    p.add_argument("--url", help="probe one URL (not yet in sites/<city>.yaml)")
    p.add_argument("--status", action="store_true", help="offline: last fetch status + events per venue")
    p.add_argument("--triage", action="store_true",
                   help="offline: last crawl vs health: blocks -> NEW / FIXED? / RECHECK / INVALID / KNOWN")
    p.add_argument("--probe-disabled", action="store_true",
                   help="with --triage: plain GET of disabled/skip venues due recheck")
    p.add_argument("--agent", action="store_true", help="with --triage: YAML worklist (NEW + RECHECK)")
    p.add_argument("--no-validate", action="store_true",
                   help="with --triage: skip the COVERAGE / VALIDATION sections (src/validate.py over the DB set)")
    p.add_argument("--json", action="store_true", help="machine-readable results")
    p.add_argument("--adapter-check", metavar="NAME", help="offline: run an adapter on NAME's stored page")
    p.add_argument("--adapter", help="YAML mapping for --adapter-check (default: the venue's own adapter:)")
    p.add_argument("--min-records", type=int, default=3)
    a = p.parse_args(argv)
    if a.city and a.city.lower() == "all":
        a.city = None
    elif a.city:
        from src.config import city_names
        if a.city.lower() not in city_names():
            p.error(f"unknown city {a.city!r}; known: {', '.join(city_names())}")
        a.city = a.city.lower()
    if a.triage:
        return run_triage(a.city, a.probe_disabled, a.agent, validate=not a.no_validate)
    if a.status:
        return run_status(a.city or "london")
    if a.adapter_check:
        return run_adapter_check(a.city, a.adapter_check, a.adapter, a.min_records)
    if a.url:
        return asyncio.run(run_url(a.url, a.city))
    return asyncio.run(run(a.city, a.venue, a.dead_only, a.fix_skip, a.probe, a.json))


if __name__ == "__main__":
    sys.exit(main())
