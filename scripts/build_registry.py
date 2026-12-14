#!/usr/bin/env python3
"""Build the venue registry (registry/<city>/venues.yaml + sources.yaml) mechanically, and eval it.

Seeds (pipeline v4 §2.1, F5):
  1. sites/<city>.yaml: every non-aggregator source is a venue; pages of one site on one host
     ("Design Museum" + "Design Museum Talks", "… — Выставки" / "… — Мероприятия") collapse into
     one venue; source names, parenthesis-free and ' / '-split names become aliases; a URL host
     becomes a venue domain only when exactly one venue uses it (not ticketing hosts like atgtickets).
     discover pages / sitemaps with their own `venue:` (NMM → Cutty Sark) add that venue.
  2. registry/<city>/overrides.yaml (hand-edited): aliases, areas, kinds, merges, source kinds.
  3. cache/memory.db `events`: venue strings that do not resolve against 1+2 are clustered by
     their distinctive words into `status: candidate` venues (the review queue).
sites/*.yaml is never written. Output is deterministic (sorted).

  venv/bin/python3 scripts/build_registry.py                 # all cities
  venv/bin/python3 scripts/build_registry.py --city london --dry-run
  venv/bin/python3 scripts/build_registry.py --eval [--city london]   # read-only before/after report
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from src import config  # noqa: E402
from src import registry as R  # noqa: E402

DB = ROOT / "cache" / "memory.db"

# hosts that sell tickets for many venues: never a venue's domain
SHARED_HOSTS = {"atgtickets.com", "dice.fm", "lwtheatres.co.uk", "delfontmackintosh.co.uk", "nimaxtheatres.com",
                "eventbrite.co.uk", "eventbrite.com", "ticketmaster.co.uk", "seetickets.com", "skiddle.com",
                "songkick.com", "wegottickets.com", "ticketsolve.com", "ticketsource.co.uk", "universe.com",
                "fatsoma.com", "designmynight.com", "feverup.com", "nationaltrust.org.uk", "english-heritage.org.uk",
                "facebook.com", "instagram.com", "google.com", "yandex.ru", "afisha.ru", "kassir.ru", "mos.ru"}

_PC = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b")

_TYPE_KIND = {"museum", "gallery", "heritage", "attraction", "library", "theatre", "concert-hall", "cinema",
              "arts-centre", "music-venue", "music-school", "festival", "church", "park", "garden", "farm",
              "nature", "university", "cultural-venue", "venue", "society"}
_GROUP_KIND = {"perform": "venue", "collect": "museum", "outdoor": "park", "church": "church", "area": "area"}
_WORD_KIND = {"theatre": "theatre", "museum": "museum", "gallery": "gallery", "cinema": "cinema",
              "church": "church", "cathedral": "church", "abbey": "church", "park": "park", "garden": "garden",
              "heath": "park", "common": "park", "hall": "concert-hall", "library": "library"}

_TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"]))


def slug(name: str) -> str:
    s = "".join(_TR.get(c, c) for c in name.casefold())
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = re.sub(r"['’`]", "", s.replace("&", " and "))
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60].strip("-") or "venue"


def host(url: str | None) -> str:
    try:
        return urlsplit((url or "").replace("{YEAR}", "2026")).netloc.lower().split(":")[0].removeprefix("www.")
    except ValueError:
        return ""


base_name = R.base_name


def name_variants(name: str) -> list[str]:
    out = [name, base_name(name)]
    np_ = " ".join(re.sub(r"\([^)]*\)", " ", name).split())
    out.append(np_)
    if " / " in name:
        out += [p.strip() for p in name.split(" / ")]
    return [x for x in dict.fromkeys(out) if x and R.tokens(x)]


def kind_of(vtype: str | None, name: str) -> str | None:
    if vtype in _TYPE_KIND:
        return vtype
    ts = [t for t in R.tokens(name) if t in _WORD_KIND]
    if ts:
        return _WORD_KIND[ts[0] if re.search(r"[а-я]", name.casefold()) else ts[-1]]
    g = R.word_kind(name)
    return _GROUP_KIND.get(g) if g else None


def _related(a: str, b: str, city_words: frozenset[str]) -> bool:
    """Two source names on one host name the same place (differ only by generic words)."""
    ta, tb = frozenset(R.tokens(base_name(a))), frozenset(R.tokens(base_name(b)))
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    generic = R.DROP | city_words | frozenset(R.tokens("church state государственный"))
    return small < big and (big - small) <= generic and bool(small - generic)


# ── seeding from sites ───────────────────────────────────────────────────────

def seed_city(city: config.CityConfig) -> tuple[list[dict], list[dict], set[str]]:
    """(venue dicts, source dicts, aggregator hosts) for one city from its sites file."""
    vcs = config.venues_from_file(city.sites_path) if city.sites_path.exists() else []
    city_words = frozenset(R.tokens(f"{city.name} {city.display_name}"))
    per_record = [v for v in vcs if v.type == "aggregator"]
    placed = [v for v in vcs if v.type != "aggregator"]
    # union-find over sources that are one place
    parent = list(range(len(placed)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    by_host: dict[str, list[int]] = defaultdict(list)
    for i, v in enumerate(placed):
        by_host[host(v.url)].append(i)
    for idx in by_host.values():
        for a in idx:
            for b in idx:
                if a < b and _related(placed[a].name, placed[b].name, city_words):
                    parent[find(b)] = find(a)
    by_key: dict[str, int] = {}
    for i, v in enumerate(placed):                       # same place name across hosts, or same explicit venue_id
        k = f"id:{v.venue_id}" if v.venue_id else R.key(base_name(v.name))
        if k in by_key:
            parent[find(i)] = find(by_key[k])
        else:
            by_key[k] = i
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(placed)):
        groups[find(i)].append(i)

    venues: list[dict] = []
    sources: list[dict] = []
    src_venue: dict[str, str] = {}
    for members in groups.values():
        ms = [placed[i] for i in members]
        plain = [m for m in ms if base_name(m.name) == R.strip_page(m.name)]
        rep = min(plain or ms, key=lambda m: (len(m.name), m.name))
        name = base_name(rep.name)
        aliases = []
        for m in ms:
            aliases += name_variants(m.name)
        vtype = next((m.type for m in ms if m.type), None)
        pc = next((p.group(0) for m in ms for p in [_PC.search(m.about or "")] if p), None)
        hosts = sorted({host(m.url) for m in ms} | {host(p.url) for m in ms if m.discover for p in m.discover.pages}
                       | {host(s.url) for m in ms if m.discover for s in m.discover.sitemap})
        explicit = next((m.venue_id for m in ms if m.venue_id), None)
        d = {"id": explicit or slug(name), "name": name, "kind": kind_of(vtype, name), "status": "active",
             "aliases": _dedupe_aliases(name, aliases), "_hosts": [h for h in hosts if h],
             "tags": sorted({t for m in ms for t in m.tags}), "sources": sorted(m.name for m in ms),
             "_members": [m.name for m in ms]}
        if pc:
            d["postcode"] = pc
        venues.append(d)
        for m in ms:
            src_venue[m.name] = d["id"]
    # discover pages / sitemaps naming their own venue (multi-venue institutions)
    for v in placed:
        sub = [p.venue for p in (v.discover.pages if v.discover else []) if p.venue]
        sub += [s.venue for s in (v.discover.sitemap if v.discover else []) if s.venue]
        for n in sub:
            if not any(R.key(n) in {R.key(x["name"]), *map(R.key, x["aliases"])} for x in venues):
                venues.append({"id": slug(n), "name": n, "kind": kind_of(v.type, n), "status": "active", "aliases": [],
                               "_hosts": [], "tags": sorted(v.tags), "sources": [v.name], "_members": []})
    for v in vcs:
        if v.type == "aggregator":
            sources.append({"source": v.name, "kind": "aggregator", "binding": "per_record"})
        else:
            sources.append({"source": v.name, "kind": "venue_site",
                            "binding": "per_record" if v.must_determine_venue else "fixed",
                            "venue_id": src_venue[v.name]})
    return venues, sources, {host(v.url) for v in per_record}


def _dedupe_aliases(name: str, aliases: list[str]) -> list[str]:
    seen = {R.key(name)}
    out = []
    for a in aliases:
        k = R.key(a)
        if k and k not in seen:
            seen.add(k)
            out.append(a)
    return out


# ── overrides ────────────────────────────────────────────────────────────────

def read_overrides(city: str) -> dict:
    p = ROOT / "registry" / city / "overrides.yaml"
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text()) or {}


def read_review(city: str) -> set[str]:
    """Ids the user dropped in registry/<city>/review.yaml (confirm: is read by the onboarding flow)."""
    p = ROOT / "registry" / city / "review.yaml"
    if not p.exists():
        return set()
    return set((yaml.safe_load(p.read_text()) or {}).get("drop") or [])


def apply_overrides(venues: list[dict], sources: list[dict], ov: dict) -> None:
    by_id = {v["id"]: v for v in venues}
    for patch in ov.get("venues") or []:
        vid = patch["id"]
        if vid not in by_id:
            if "name" not in patch:
                raise ValueError(f"override {vid!r}: unknown id and no name to add it")
            d = {"id": vid, "name": patch["name"], "kind": patch.get("kind") or kind_of(None, patch["name"]),
                 "status": patch.get("status", "active"), "aliases": [], "_hosts": [], "tags": [], "sources": []}
            venues.append(d)
            by_id[vid] = d
        d = by_id[vid]
        for k, val in patch.items():
            if k in ("aliases", "domains", "tags"):
                d[k] = list(dict.fromkeys([*(d.get(k) or []), *val]))
            elif k != "id":
                d[k] = val
        d["aliases"] = _dedupe_aliases(d["name"], d["aliases"])
    for vid in ov.get("nonplace") or []:          # performers/organisers: never resolve to a place
        if vid not in by_id:
            raise ValueError(f"override nonplace: unknown venue id {vid!r}")
        by_id[vid]["status"] = "nonplace"
    for a in ov.get("areas") or []:
        names = [a] if isinstance(a, str) else list(a)
        aid = "area-" + slug(names[0])
        if aid not in by_id:
            d = {"id": aid, "name": names[0], "kind": "area", "status": "area", "aliases": names[1:],
                 "_hosts": [], "tags": [], "sources": []}
            venues.append(d)
            by_id[aid] = d
    sp = ov.get("sources") or {}
    for s in sources:
        if s["source"] in sp:
            s.update(sp[s["source"]])


# ── DB candidates ────────────────────────────────────────────────────────────

def db_rows(city: str, db: Path = DB) -> list[tuple[str, str, str]]:
    """(source, venue, url) per current row of `city` (read-only)."""
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT source, event_json FROM events WHERE city=?", (city,)).fetchall()
    finally:
        con.close()
    out = []
    for src, js in rows:
        try:
            d = json.loads(js)
        except ValueError:
            continue
        out.append((src, (d.get("venue") or "").strip(), d.get("url") or ""))
    return out


def _core_key(name: str) -> str:
    core = set(R.tokens(name)) - R.DROP
    return " ".join(sorted(core))


def candidates(city: str, reg: R.Registry, rows: list[tuple[str, str, str]], merge: dict[str, str]
               ) -> tuple[list[dict], dict[str, list[str]]]:
    """Unresolved venue strings → candidate venues (clustered by distinctive words);
    merges from overrides fold a cluster into an existing venue (returned as id → aliases)."""
    clusters: dict[str, dict] = {}
    for src, ven, url in rows:
        r = reg.resolve(ven, url, src, city)
        if r.method != "candidate" or not r.candidate:
            continue
        ck = _core_key(r.candidate)
        if len(ck.replace(" ", "")) < 3:
            continue
        c = clusters.setdefault(ck, {"forms": Counter(), "sources": Counter(), "n": 0})
        c["forms"][r.candidate] += 1
        c["sources"][src] += 1
        c["n"] += 1
    # fold clusters into each other with the runtime matcher: 'OVO Arena Wembley' → 'Wembley Arena',
    # 'BOXPARK Wembley' → 'Boxpark' (fewest words first, so the plainer name is the cluster)
    order = sorted(clusters, key=lambda k: (len(k.split()), k))
    kept: dict[str, dict] = {}
    for ck in order:
        c = clusters[ck]
        name = max(c["forms"], key=lambda f: (c["forms"][f], -len(f), f))
        tmp = R.Registry({k: R.Venue(id=k, name=max(x["forms"], key=x["forms"].get), city=city, status="candidate",
                                     aliases=tuple(x["forms"])) for k, x in kept.items()}, {})
        hit, _ = tmp._token_match([city], frozenset(R.tokens(name)))
        if hit:
            kept[hit]["forms"].update(c["forms"])
            kept[hit]["sources"].update(c["sources"])
            kept[hit]["n"] += c["n"]
        else:
            kept[ck] = c
    clusters = kept
    out: list[dict] = []
    folded: dict[str, list[str]] = defaultdict(list)
    for ck, c in clusters.items():
        name = max(c["forms"], key=lambda f: (c["forms"][f], -len(f), f))
        cid = slug(name)
        forms = sorted(c["forms"], key=lambda f: (-c["forms"][f], f))
        if cid in merge:
            folded[merge[cid]] += forms
            continue
        row = {"id": cid, "name": name, "kind": kind_of(None, name), "status": "candidate",
               "aliases": _dedupe_aliases(name, forms), "_hosts": [], "tags": [], "seen": c["n"],
               "sources": [s for s, _ in c["sources"].most_common(5)]}
        near = _near(reg, city, name)
        if near:
            row["near"] = near
        out.append(row)
    return out, folded


def _near(reg: R.Registry, city: str, name: str) -> list[str]:
    """Active venues sharing all of one side's distinctive words with this candidate (the old
    substring logic would have called them the same place): review — alias it via overrides
    `merge:`, or leave it a separate place."""
    q = set(R.tokens(name)) - R.DROP
    out = []
    for v in reg.venues.values():
        if v.city != city or v.status != "active":
            continue
        for n in (v.name, *v.aliases):
            e = set(R.tokens(n)) - R.DROP
            if q and e and (q <= e or e <= q) and len("".join((q & e) - set(R._KIND_WORDS))) >= 4:
                out.append(v.id)
                break
    return sorted(out)[:5]


# ── assembly ─────────────────────────────────────────────────────────────────

def _unique_ids(per_city: dict[str, list[dict]]) -> None:
    """Ids are global: a clash across or within cities gets -<city>, then -2, -3 …; source
    bindings follow via the returned renames applied by the caller."""
    seen: set[str] = set()
    for city in sorted(per_city):
        for d in per_city[city]:
            vid = d["id"]
            if vid in seen:
                vid = f"{d['id']}-{city}"
                n = 2
                while vid in seen:
                    vid = f"{d['id']}-{city}-{n}"
                    n += 1
                d["_renamed_from"] = d["id"]
                d["id"] = vid
            seen.add(vid)


def finalize(venues: list[dict], hosts: dict[str, set[str]]) -> list[dict]:
    out = []
    for d in venues:
        doms = sorted(h for h in d.get("_hosts", []) if h not in SHARED_HOSTS and hosts.get(h) == {d["id"]})
        row = {"id": d["id"], "name": d["name"]}
        if d.get("kind"):
            row["kind"] = d["kind"]
        row["status"] = d["status"]
        for k in ("aliases",):
            if d.get(k):
                row[k] = d[k]
        if doms or d.get("domains"):
            row["domains"] = sorted(set(doms) | set(d.get("domains") or []))
        for k in ("geo", "postcode", "borough"):
            if d.get(k):
                row[k] = d[k]
        if d.get("tags"):
            row["tags"] = d["tags"]
        if d.get("seen"):
            row["seen"] = d["seen"]
        if d.get("sources"):
            row["sources"] = d["sources"]
        if d.get("near"):
            row["near"] = d["near"]
        out.append(row)
    order = {"active": 0, "nonplace": 1, "candidate": 2, "dropped": 3, "area": 4}
    return sorted(out, key=lambda r: (order.get(r["status"], 3), -r.get("seen", 0), r["name"].casefold(), r["id"]))


_HEAD = """# GENERATED by scripts/build_registry.py — do not edit; put hand changes in overrides.yaml.
# Venue registry (pipeline v4 §2.1): one row per real place. status: active (a configured source is
# this venue) | candidate (seen only in rows from aggregators/organisers/media — review queue) | area | dropped | nonplace
# (exact-match only; never equal to a venue). Fields: id, name, kind, aliases, domains (hosts owned by
# this venue alone), geo, postcode, borough, tags, seen (rows, candidates), sources.
"""
_HEAD_SRC = """# GENERATED by scripts/build_registry.py — do not edit; put hand changes in overrides.yaml (sources:).
# Source → venue binding. binding: fixed (rows are at venue_id unless they name another venue) |
# per_record (each row names its venue; venue_id, if set, is the home venue for rows that do not).
# kind: venue_site | organiser | aggregator (media sources "<outlet> (media)" are per_record implicitly).
"""


def build_all(only: str | None = None, *, db: Path = DB, write: bool = True,
              with_db: bool = True) -> dict[str, tuple[list[dict], list[dict]]]:
    cities = config.load_cities()
    seeded: dict[str, tuple[list[dict], list[dict], dict[str, set[str]]]] = {}
    for name, c in cities.items():
        v, s, h = seed_city(c)
        apply_overrides(v, s, read_overrides(name))
        seeded[name] = (v, s, h)
    _unique_ids({c: seeded[c][0] for c in seeded})
    hosts: dict[str, set[str]] = defaultdict(set)
    for v, s, agg in seeded.values():
        by_src = {m: d["id"] for d in v for m in d.get("_members", [])}
        for x in s:                                     # ids may have been made unique: rebind
            if x.get("venue_id"):
                x["venue_id"] = by_src.get(x["source"], x["venue_id"])
        for d in v:
            for h in d.get("_hosts", []):
                hosts[h].add(d["id"])
        for h in agg:
            hosts[h].add("<aggregator>")
    base = {c: (finalize(v, hosts), s) for c, (v, s, _h) in seeded.items()}
    result: dict[str, tuple[list[dict], list[dict]]] = {}
    reg0 = R.build(base)
    taken = {r["id"] for c in base for r in base[c][0]}
    for name in cities:
        venues, sources = base[name]
        if with_db:
            ov = read_overrides(name)
            cands, folded = candidates(name, reg0, db_rows(name, db), ov.get("merge") or {})
            for c in cands:
                if c["id"] in taken:
                    c["id"] = f"{c['id']}-{name}" if f"{c['id']}-{name}" not in taken else f"{c['id']}-x{len(taken)}"
                taken.add(c["id"])
            for vid, forms in folded.items():
                for r in venues:
                    if r["id"] == vid:
                        r["aliases"] = _dedupe_aliases(r["name"], [*(r.get("aliases") or []), *forms])
            dropped = read_review(name)
            for c in cands:
                if c["id"] in dropped:                  # still resolves (rows keep their place); queues skip it
                    c["status"] = "dropped"
            venues = venues + finalize(cands, {})
            venues = finalize([{**r, "_hosts": []} for r in venues], {})
        result[name] = (venues, sources)
    if write:
        for name, (venues, sources) in result.items():
            if only and name != only:
                continue
            d = ROOT / "registry" / name
            d.mkdir(parents=True, exist_ok=True)
            dump = lambda x: yaml.safe_dump(x, allow_unicode=True, sort_keys=False, width=120)  # noqa: E731
            (d / "venues.yaml").write_text(_HEAD + dump({"venues": venues}))
            (d / "sources.yaml").write_text(_HEAD_SRC + dump({"sources": sorted(sources, key=lambda s: s["source"])}))
    return result


# ── eval ─────────────────────────────────────────────────────────────────────

def _rid(e) -> tuple:
    return (e.source, e.title, str(e.date), e.time, e.url, e.kind)


def eval_city(city: str, reg: R.Registry, top: int = 30) -> dict:
    rows = db_rows(city)
    strings = Counter((v or "") for _s, v, _u in rows)
    by_method: Counter = Counter()
    rows_by_method: Counter = Counter()
    ids: set[str] = set()
    unresolved: Counter = Counter()
    cand: Counter = Counter()
    for src, ven, url in rows:
        r = reg.resolve(ven, url, src, city)
        rows_by_method[r.method] += 1
        if r.venue_id:
            ids.add(r.venue_id)
            if r.status == "candidate":
                cand[reg.venues[r.venue_id].name] += 1
        elif r.method == "candidate":
            unresolved[r.candidate] += 1
    for v in strings:
        by_method[reg.resolve(v, None, None, city).method] += 1
    return {"rows": len(rows), "venue_strings": len(strings), "distinct_ids": len(ids),
            "rows_by_method": dict(rows_by_method.most_common()),
            "candidate_venues_top": cand.most_common(top), "unresolved_top": unresolved.most_common(top)}


def eval_tidy(city: str) -> dict:
    """tidy() on the city's current rows (the run_query path), registry off vs on. Read-only."""
    from datetime import date as _date
    from src import events_db
    from src.classify import classify
    from src.tidy import tidy
    from src.venues.fixes import apply_fixes_stored
    from src.sources.html_sites import configured_site_names
    loaded = events_db.load_events(city)
    today = _date.today()
    evs = apply_fixes_stored(loaded.events, config.all_venues(), today, loaded.crawl_ids, loaded.crawl_id)
    evs = classify(evs)
    names = {n.lower() for n in configured_site_names(city=city, include_disabled=True)}
    with R.disabled():
        before = tidy(evs, today, names)
    R.set_enabled(True)
    after = tidy(evs, today, names)
    b, a = {_rid(e) for e in before}, {_rid(e) for e in after}
    return {"rows_in": len(evs), "before": len(before), "after": len(after),
            "merges_gained": sorted(b - a), "merges_lost": sorted(a - b)}


def eval_pairs(city: str) -> dict:
    """Every pair of distinct (venue, source) seen in the city's rows that shares a word: the
    tidy._same_venue and media venue_eq verdicts with the registry off vs on (flips listed)."""
    from src.media.match import venue_eq
    from src.models import Event
    from src.tidy import _same_venue
    from datetime import date as _date
    seen: dict[tuple[str, str], str] = {}
    for src, ven, url in db_rows(city):
        seen.setdefault((src, ven), url)
    evs = [Event(title="x", venue=v or s, date=_date(2026, 1, 1), url=u, source=s) for (s, v), u in seen.items()]
    by_tok: dict[str, list[int]] = defaultdict(list)
    for i, e in enumerate(evs):
        for t in set(R.tokens(e.venue)) - R.DROP:
            by_tok[t].append(i)
    pairs = {(i, j) for ids in by_tok.values() for i in ids for j in ids if i < j and evs[i].venue != evs[j].venue}
    out = {"pairs": len(pairs), "tidy": Counter(), "media": Counter(), "tidy_flips": [], "media_flips": []}
    for i, j in sorted(pairs):
        a, b = evs[i], evs[j]
        with R.disabled():
            t0, m0 = _same_venue(a, b), venue_eq(a.venue, b.venue)
        t1, m1 = _same_venue(a, b), venue_eq(a.venue, b.venue)
        for name, x0, x1 in (("tidy", t0, t1), ("media", m0, m1)):
            out[name][f"{x0}->{x1}"] += 1
            if x0 != x1:
                out[f"{name}_flips"].append(f"{'+' if x1 else '-'} {a.venue!r} ({a.source}) ~ {b.venue!r} ({b.source})")
    return out


def four_cases(reg: R.Registry) -> list[tuple[str, str]]:
    from datetime import date as _date
    from src.models import Event
    from src.tidy import dedupe_cross_source
    out = []
    r = reg.resolve("Hampstead Heath", "https://zippos.co.uk/tickets", "londonist (media)", "london")
    ht = reg.resolve("Hampstead Theatre", None, None, "london")
    out.append(("zippos: 'Hampstead Heath' vs Hampstead Theatre",
                f"heath={r.venue_id or r.method} theatre={ht.venue_id} same_place={reg.same_place(r, ht)}"))
    for v in ("Covent Garden", "near Covent Garden", "Space House (Covent Garden/Holborn)", "Museum of Architecture"):
        a = reg.resolve(v, None, "mummytravels (media)", "london")
        gm = reg.resolve("Garden Museum", None, None, "london")
        out.append((f"gingerbread: {v!r} vs Garden Museum",
                    f"{a.venue_id or a.area_id or a.method} same_place={reg.same_place(a, gm)}"))
    for s in ("Design Museum ‹p2›", "Design Museum Future Exhibitions", "Design Museum Talks"):
        a = reg.resolve(s, "https://designmuseum.org/x", s, "london")
        out.append((f"fake venue: {s!r}", f"{a.venue_id} via {a.method}"))
    d = _date(2026, 12, 12)
    museum = Event(title="Big Fish Little Fish pirate snowball family rave", venue="London Museum Docklands",
                   date=d, time="14:00", url="https://www.londonmuseum.org.uk/whats-on/snowball-family-rave/",
                   source="London Museum Docklands")
    for v in ("Museum of London Docklands", "LONDON MUSEUM DOCKLANDS", "London Museum"):
        bflf = Event(title="Pirate Snow Ball", venue=v, date=d, time="14:00",
                     url="https://bigfishlittlefish.co.uk/event/pirate-snow-ball", source="Big Fish Little Fish")
        with R.disabled():
            n0 = len(dedupe_cross_source([museum, bflf]))
        n1 = len(dedupe_cross_source([museum, bflf]))
        out.append((f"pirate snow ball: BFLF venue {v!r}", f"rows before={n0} after={n1} "
                    f"(venue→{reg.resolve(v, bflf.url, bflf.source, 'london').venue_id})"))
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--city")
    p.add_argument("--dry-run", action="store_true", help="build, print counts, write nothing")
    p.add_argument("--no-db", action="store_true", help="skip DB-observed candidates")
    p.add_argument("--eval", action="store_true", help="read-only report on the current registry files")
    a = p.parse_args(argv)
    if a.eval:
        reg = R.get_registry()
        sites_only = R.Registry({k: v for k, v in reg.venues.items() if v.status != "candidate"}, reg.sources)
        for c in ([a.city] if a.city else list(config.load_cities())):
            full, base = eval_city(c, reg), eval_city(c, sites_only)
            print(f"== {c}: rows {full['rows']}, venue strings {full['venue_strings']}")
            print(f"  sites-only registry: ids {base['distinct_ids']}  rows_by_method {base['rows_by_method']}")
            print(f"  full registry:       ids {full['distinct_ids']}  rows_by_method {full['rows_by_method']}")
            if c == (a.city or "london"):
                print("  top candidate venues (rows):", full["candidate_venues_top"])
                print("  unresolved (rows):", full["unresolved_top"])
        if (a.city or "london") == "london":
            t = eval_tidy("london")
            print(f"== tidy london: in {t['rows_in']} → before {t['before']} / after {t['after']}")
            print(f"  merges gained ({len(t['merges_gained'])}):")
            for x in t["merges_gained"]:
                print("   +", x)
            print(f"  merges lost ({len(t['merges_lost'])}):")
            for x in t["merges_lost"]:
                print("   -", x)
            pp = eval_pairs("london")
            print(f"== venue-pair verdicts london ({pp['pairs']} pairs sharing a word): "
                  f"tidy {dict(pp['tidy'])}  media {dict(pp['media'])}")
            for k in ("tidy_flips", "media_flips"):
                print(f"  {k} ({len(pp[k])}):")
                for x in pp[k]:
                    print("   ", x)
            print("== 4 cases")
            for k, v in four_cases(reg):
                print(f"  {k}: {v}")
        return 0
    res = build_all(a.city, write=not a.dry_run, with_db=not a.no_db)
    for c, (v, s) in res.items():
        if a.city and c != a.city:
            continue
        st = Counter(x["status"] for x in v)
        print(f"{c}: venues {dict(st)}, sources {len(s)} "
              f"(per_record {sum(1 for x in s if x['binding'] == 'per_record')}), "
              f"domains {sum(len(x.get('domains', [])) for x in v)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
