#!/usr/bin/env python3
"""Gold pairs for the cross-source matcher (pipeline v4 §2.5, step 5): mine, label, evaluate.

  mine   --city london            candidate pairs from the city's stored rows (cache/memory.db, read-only):
                                  pairs the legacy tidy passes merge, pairs src/cluster.py merges, the
                                  matcher's near misses, and hard negatives (same venue + day, other show;
                                  same title + day, other venue; same show at another start time).
                                  → cache/gold_candidates_<city>.jsonl (label: null) + common-words sidecar
  label  --labels FILE.tsv        id<TAB>same|diff<TAB>why  → merged into the gold file (existing labels kept
                                  unless the TSV repeats the id)
  eval   [--gold FILE] [--context] precision/recall of merge decisions, legacy vs cluster. Default: each gold
                                  pair in isolation ([a, b] through each dedupe; common words from the
                                  sidecar). --context: in the city's current rows (same output cluster),
                                  falling back to the pair alone for rows no longer stored
  counts [--cities a,b]           output rows per city, legacy vs cluster (read-only)

Gold record: {id, city, a: {title, venue, date, end_date, time, kind, byday, category, source, url,
unconfirmed}, b: {…}, label: same|diff, why, tags[], origin[], labeled_by}. LLM-judge decisions
(CLUSTER_LLM_JUDGE=1) are appended to cache/gold_pairs_judged.jsonl in the same shape for review.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import cluster as C  # noqa: E402
from src import tidy as T  # noqa: E402
from src.models import Event  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
CITIES = ("london", "moscow", "cambridge", "oxford", "bournemouth")


def gold_path(city: str) -> Path:
    return FIX / f"gold_pairs_{city}.jsonl"


def common_path(city: str) -> Path:
    return FIX / f"gold_pairs_{city}_common.txt"


# ── loading ──────────────────────────────────────────────────────────────────

def observations(city: str) -> tuple[date, list[Event]]:
    """The rows tidy's dedupe sees at query time (main.run_query: stored fixes, classify, prepare)."""
    from main import city_today
    from src import config as _config, events_db
    from src.classify import classify
    from src.query import Filter
    from src.sources.html_sites import configured_site_names
    from src.venues.fixes import apply_fixes_stored
    loaded = events_db.load_events(city)
    today = city_today(Filter(city=city))
    ev = apply_fixes_stored(loaded.events, _config.all_venues(), today, loaded.crawl_ids, loaded.crawl_id)
    names = {n.lower() for n in configured_site_names(city=city, include_disabled=True)}
    return today, T.prepare(classify(ev), today, names)


def event_of(d: dict) -> Event:
    return Event(**{k: v for k, v in d.items() if v is not None or k in ("time", "end_date")})


def _components(n: int, edges: list[tuple[int, int]]) -> list[list[int]]:
    p = list(range(n))

    def f(x: int) -> int:
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x
    for a, b in edges:
        p[f(a)] = f(b)
    g: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        g[f(i)].append(i)
    return [v for v in g.values() if len(v) > 1]


def _pairs_of(groups: list[list[int]]) -> set[tuple[int, int]]:
    return {(x, y) for g in groups for x in g for y in g if x < y}


def legacy_groups(events: list[Event]) -> list[list[int]]:
    log: list = []
    T.dedupe_legacy(events, log)
    idx = {id(e): i for i, e in enumerate(events)}
    return _components(len(events), [(idx[a], idx[b]) for a, b, _r in log])


# ── mine ─────────────────────────────────────────────────────────────────────

def mine(city: str, out: Path, seed: int = 7, n_neg: int = 60) -> None:
    _today, ev = observations(city)
    common = C.common_words(ev)
    common_path(city).write_text("\n".join(sorted(common)) + "\n")
    old = _pairs_of(legacy_groups(ev))
    scored: list[C.Pair] = []
    _out, groups = C.resolve_events(ev, pairs_out=scored, common=common)
    new = _pairs_of(groups)
    score = {(min(p.a, p.b), max(p.a, p.b)): p for p in scored}
    cand: dict[tuple[int, int], set[str]] = defaultdict(set)
    for k in old:
        cand[k].add("old")
    for k in new:
        cand[k].add("new")
    for k, p in score.items():
        if k not in old and k not in new and p.score >= 0.45:
            cand[k].add("near")
    # hard negatives
    obs = C.observe(ev)
    rnd = random.Random(seed)
    by_vd: dict[tuple, list[int]] = defaultdict(list)
    by_td: dict[tuple, list[int]] = defaultdict(list)
    for o in obs:
        if o.one and o.venue_key:
            by_vd[(o.venue_key, o.d0)].append(o.i)
        if o.one:
            by_td[(C.norm_title(o.event.title), o.d0)].append(o.i)
    neg: list[tuple[tuple[int, int], str]] = []
    for g in by_vd.values():
        for x in g:
            for y in g:
                if x < y and ev[x].source != ev[y].source and C.title_sim(ev[x].title, ev[y].title)[0] < 0.85:
                    neg.append(((x, y), "neg:same_venue_day"))
    for g in by_td.values():
        for x in g:
            for y in g:
                if x < y and ev[x].source != ev[y].source:
                    tag = ("neg:other_time" if ev[x].time and ev[y].time and ev[x].time != ev[y].time
                           else "neg:title_day")
                    neg.append(((x, y), tag))
    rnd.shuffle(neg)
    per: dict[str, int] = defaultdict(int)
    for k, tag in neg:
        if k in cand or per[tag] >= n_neg // 2:
            continue
        per[tag] += 1
        cand[k].add(tag)
    with open(out, "w") as fh:
        for (x, y), origin in sorted(cand.items()):
            p = score.get((x, y))
            rec = {"id": C.pair_key(ev[x], ev[y]), "city": city, "a": C.obs_dict(ev[x]), "b": C.obs_dict(ev[y]),
                   "label": None, "origin": sorted(origin), "score": p.score if p else None,
                   "why_score": p.why if p else None}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"{city}: {len(ev)} rows, old {len(old)} pairs, new {len(new)} pairs, "
          f"both {len(old & new)}, candidates {len(cand)} → {out}")


# ── label ────────────────────────────────────────────────────────────────────

def label(cands: Path, labels: Path, gold: Path) -> None:
    lab: dict[str, tuple[str, str, list[str]]] = {}
    for line in labels.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        tags = parts[3].split(",") if len(parts) > 3 and parts[3] else []
        lab[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "", tags)
    recs = {r["id"]: r for r in load(gold)} if gold.exists() else {}
    for r in load(cands):
        if r["id"] in lab:
            lv, why, tags = lab[r["id"]]
            if lv not in ("same", "diff"):
                continue
            r.update(label=lv, why=why, tags=tags or [o for o in r["origin"] if o.startswith("neg:")],
                     labeled_by="agent")
            r.pop("score", None)
            r.pop("why_score", None)
            recs[r["id"]] = r
    with open(gold, "w") as fh:
        for r in sorted(recs.values(), key=lambda r: (r["a"]["date"], r["a"]["title"], r["id"])):
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    n = len(recs)
    print(f"{gold}: {n} pairs ({sum(r['label'] == 'same' for r in recs.values())} same)")


def load(path: Path) -> list[dict]:
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


# ── eval ─────────────────────────────────────────────────────────────────────

def decide(rec: dict, common: set[str] | None = None) -> tuple[bool, bool]:
    """(legacy merges the pair, cluster merges the pair), each run on [a, b] alone."""
    a, b = event_of(rec["a"]), event_of(rec["b"])
    old = len(T.dedupe_legacy([a, b])) == 1
    new = len(C.resolve_events([a, b], common=common)[0]) == 1
    return old, new


def prf(pred: list[bool], gold: list[bool]) -> dict:
    tp = sum(p and g for p, g in zip(pred, gold))
    fp = sum(p and not g for p, g in zip(pred, gold))
    fn = sum(g and not p for p, g in zip(pred, gold))
    P = tp / (tp + fp) if tp + fp else 1.0
    R = tp / (tp + fn) if tp + fn else 1.0
    return {"tp": tp, "fp": fp, "fn": fn, "P": round(P, 3), "R": round(R, 3),
            "F1": round(2 * P * R / (P + R), 3) if P + R else 0.0}


def context_decider(city: str):
    """Decisions in context: both rows located in the city's current rows, each dedupe run on the whole
    city, merged = same output cluster. Pairs whose rows are gone (or manual) fall back to [a, b] alone."""
    _t, ev = observations(city)
    key = {json.dumps(C.obs_dict(e), sort_keys=True): i for i, e in enumerate(ev)}
    root_old: dict[int, int] = {}
    for k, g in enumerate(legacy_groups(ev)):
        for i in g:
            root_old[i] = k
    root_new: dict[int, int] = {}
    for k, g in enumerate(C.resolve_events(ev)[1]):
        for i in g:
            root_new[i] = k
    stats = {"in_context": 0, "pair_only": 0}

    def decide_ctx(rec: dict, common: set[str] | None) -> tuple[bool, bool]:
        ia = key.get(json.dumps(rec["a"], sort_keys=True))
        ib = key.get(json.dumps(rec["b"], sort_keys=True))
        if ia is None or ib is None:
            stats["pair_only"] += 1
            return decide(rec, common)
        stats["in_context"] += 1
        same_old = ia in root_old and root_old.get(ia) == root_old.get(ib)
        return same_old, root_new[ia] == root_new[ib]
    return decide_ctx, stats


def evaluate(gold: Path, city: str = "london", verbose: bool = True, context: bool = False) -> dict:
    recs = [r for r in load(gold) if r.get("label") in ("same", "diff")]
    cp = common_path(city)
    common = set(cp.read_text().split()) if cp.exists() else None
    dec, stats = context_decider(city) if context else (decide, {})
    g, po, pn, dis = [], [], [], []
    for r in recs:
        o, n = dec(r, common)
        y = r["label"] == "same"
        g.append(y)
        po.append(o)
        pn.append(n)
        if o != y or n != y:
            dis.append((r, o, n))
    res = {"mode": "context" if context else "pair", **stats, "pairs": len(recs), "same": sum(g),
           "diff": len(g) - sum(g), "legacy": prf(po, g), "cluster": prf(pn, g)}
    if verbose:
        print(json.dumps({k: v for k, v in res.items()}, indent=None))
        for r, o, n in dis:
            a, b = r["a"], r["b"]
            print(f"  gold={r['label']:4} old={'M' if o else '-'} new={'M' if n else '-'}  "
                  f"{a['title'][:40]!r} @{a['venue'][:22]} {a['date']} {a['time']} [{a['source'][:20]}]  <>  "
                  f"{b['title'][:40]!r} @{b['venue'][:22]} {b['date']} {b['time']} [{b['source'][:20]}]")
    res["disagreements"] = dis
    return res


def counts(cities: list[str]) -> None:
    for city in cities:
        _t, ev = observations(city)
        old = T.dedupe_legacy(ev)
        new = C.dedupe(ev)
        print(f"{city:12} in {len(ev):5}  legacy {len(old):5}  cluster {len(new):5}  "
              f"unconfirmed legacy {sum(e.unconfirmed for e in old)} cluster {sum(e.unconfirmed for e in new)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mine")
    m.add_argument("--city", default="london")
    m.add_argument("--out")
    lb = sub.add_parser("label")
    lb.add_argument("--city", default="london")
    lb.add_argument("--cands")
    lb.add_argument("--labels", required=True)
    e = sub.add_parser("eval")
    e.add_argument("--city", default="london")
    e.add_argument("--gold")
    e.add_argument("--context", action="store_true", help="decide in the city's current rows (reads cache/memory.db)")
    c = sub.add_parser("counts")
    c.add_argument("--cities", default=",".join(CITIES))
    a = ap.parse_args()
    if a.cmd == "mine":
        mine(a.city, Path(a.out or ROOT / "cache" / f"gold_candidates_{a.city}.jsonl"))
    elif a.cmd == "label":
        label(Path(a.cands or ROOT / "cache" / f"gold_candidates_{a.city}.jsonl"), Path(a.labels), gold_path(a.city))
    elif a.cmd == "eval":
        evaluate(Path(a.gold or gold_path(a.city)), a.city, context=a.context)
    else:
        counts(a.cities.split(","))


if __name__ == "__main__":
    main()
