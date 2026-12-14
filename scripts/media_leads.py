#!/usr/bin/env python3
"""Prototype: media RSS -> family prefilter -> LLM leads -> link resolve -> match vs crawl. Read-only vs events DB.

  venv/bin/python scripts/media_leads.py --feeds all --days 21 --limit-articles 40 [--dry]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from src.config import load_venues  # noqa: E402
from src.llm import run_llm, current_model_label  # noqa: E402
from src.media import feeds as F  # noqa: E402
from src.media import leads as L  # noqa: E402
from src.media import match as M  # noqa: E402

ORDER = ["new:unknown_venue", "new:no_venue", "new:known_venue", "matched:url", "matched:fuzzy", "ambiguous", "conflict", "undated"]


def load_site_info():
    vs = load_venues("london", include_disabled=True)
    names = [v.name for v in vs]
    fam = [v.name for v in vs if "family" in v.tags]
    hosts = {}
    for v in vs:
        if v.type == "aggregator" or not v.url:
            continue
        h = L.host_of(v.url)
        if h and h not in hosts:
            hosts[h] = v.name
    return names, fam, hosts


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feeds", default="all")
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--limit-articles", type=int, default=0, help="max articles sent to the LLM (0 = no cap)")
    ap.add_argument("--dry", action="store_true", help="fetch + prefilter only, no LLM")
    ap.add_argument("--today", default="2026-12-12")
    ap.add_argument("--per-feed-cap", type=int, default=25, help="max articles per feed sent to the LLM (0 = no cap)")
    ap.add_argument("--conc", type=int, default=4)
    a = ap.parse_args()
    today = date.fromisoformat(a.today)
    now = datetime(today.year, today.month, today.day, 23, 59, tzinfo=timezone.utc)
    names = list(F.FEEDS) if a.feeds == "all" else [x.strip() for x in a.feeds.split(",")]
    site_names, fam_names, venue_hosts = load_site_info()
    aliases = F.venue_aliases(fam_names)
    events = M.load_events("london", since=today)
    print(f"events in crawl (ending >= {today}): {len(events)}; venue hosts: {len(venue_hosts)}; family aliases: {len(aliases)}")
    stats = defaultdict(Counter)
    t0 = time.time()
    sem = asyncio.Semaphore(8)
    async with F.make_client() as client:
        async def load_feed(n):
            items = await F.fetch_feed(client, n, F.FEEDS[n], today.isoformat())
            return n, items
        feeds = dict(await asyncio.gather(*(load_feed(n) for n in names)))

        async def prep(it):
            async with sem:
                text, links = await F.item_text_links(client, it)
            keep, why = F.prefilter(it, text, aliases)
            return it, text, links, keep, why
        feeds = {n: F.recent(its, now, a.days) for n, its in feeds.items()}
        feeds, fstat = F.filter_syndicated(feeds)
        names = list(feeds)
        kept = defaultdict(list)
        for n, items in feeds.items():
            stats[n]["items"] = len(items)
            if not items:
                print(f"[{n}] 0 items (feed down/empty)")
            for it, text, links, keep, why in await asyncio.gather(*(prep(i) for i in items)):
                if keep:
                    kept[n].append((it, text, links, why))
            stats[n]["kept"] = len(kept[n])
            fstat[n]["family_pass"] = len(kept[n])
            print(f"[{n}] items={stats[n]['items']} kept={stats[n]['kept']} dropped={stats[n]['items'] - stats[n]['kept']}")
        nqs = [n for n in names if n in F.NQ_FEEDS or n == F.NQ_SYND]
        if nqs:
            print("\nNewsquest: feed raw national synd_dupe local family_pass")
            for n in nqs:
                f = fstat[n]
                print(f"  {n:28}{f['raw']:>5}{f['national']:>5}{f['synd_dupe']:>5}{f['local']:>5}{f['family_pass']:>5}")
        if a.dry:
            for n in kept:
                for it, _, _, why in kept[n][:3]:
                    print(f"  keep {n}: {it.title[:70]} ({why})")
            return
        if a.per_feed_cap:
            for n in kept:
                kept[n] = sorted(kept[n], key=lambda e: e[0].published or now, reverse=True)[:a.per_feed_cap]
        # round-robin across feeds so a small limit still samples every outlet
        queue, i = [], 0
        while any(len(v) > i for v in kept.values()):
            for n in kept:
                if len(kept[n]) > i:
                    queue.append((n,) + kept[n][i])
            i += 1
        if a.limit_articles:
            queue = queue[:a.limit_articles]
        llm_stats = {}

        async def llm(p):
            return await run_llm(p, max_output_tokens=4000, timeout=180, retries=2)
        lsem = asyncio.Semaphore(a.conc)

        async def work(n, it, text, links, why):
            async with lsem:
                try:
                    ls = await L.extract_leads(it, text, links, today, llm, llm_stats)
                except Exception as e:
                    print(f"  LLM fail {it.link}: {type(e).__name__}: {e}")
                    ls = []
            stats[n]["articles"] += 1
            return n, ls
        res = await asyncio.gather(*(work(*q) for q in queue))
        all_leads = []
        for n, ls in res:
            stats[n]["leads"] += len(ls)
            all_leads += ls
        # link resolution
        rsem = asyncio.Semaphore(8)

        async def res_link(l):
            if l["link"]:
                async with rsem:
                    l["link_final"] = await L.resolve_url(client, l["link"])
            else:
                l["link_final"] = None
            l["link_kind"], l["venue_link_venue"] = L.classify_link(l["link_final"], venue_hosts)
        await asyncio.gather(*(res_link(l) for l in all_leads))
    n_raw = len(all_leads)
    kept, dropped = L.process_leads(all_leads, site_names)
    n_dupes = n_raw - len(kept) - len(dropped)
    for l in dropped:
        l.update(status="filtered", base_status="filtered", conflict="", score=0.0, our=None)
        l["dates"] = [str(d) for d in l["dates"]] if l["dates"] else None
    all_leads = kept
    # match
    for l in all_leads:
        m = M.match_lead(l, events, site_names)
        l["status"] = "conflict" if m.conflict else m.status
        l["base_status"] = m.status
        l["conflict"] = m.conflict
        l["score"] = m.score
        l["our"] = {"source": m.ev.source, "title": m.ev.title, "date": str(m.ev.start), "venue": m.ev.venue, "url": m.ev.url} if m.ev else None
        l["dates"] = [str(d) for d in l["dates"]] if l["dates"] else None
        stats[l["outlet"]][l["base_status"].split(":")[0]] += 1
    out_dir = ROOT / "output"
    out_dir.mkdir(exist_ok=True)
    (ROOT / "cache" / "media").mkdir(parents=True, exist_ok=True)
    with open(ROOT / "cache" / "media" / "leads.jsonl", "w") as f:
        for l in all_leads + dropped:
            f.write(json.dumps(l, ensure_ascii=False, default=str) + "\n")
    groups = defaultdict(list)
    for l in all_leads:
        groups[l["status"]].append(l)
    lines = [f"# Media leads {today} ({len(all_leads)} family leads; {len(dropped)} filtered, {n_dupes} cross-article dupes merged)\n"]
    for st in ORDER:
        ls = groups.get(st, [])
        if not ls:
            continue
        lines.append(f"\n## {st} ({len(ls)})\n")
        for l in sorted(ls, key=lambda x: (not x["family"], x["dates"] or [""])):
            our = f"{l['our']['source']} / {l['our']['title']} ({l['our']['date']}) s={l['score']}" if l["our"] else ""
            cf = f" CONFLICT[{l['conflict']}]" if l["conflict"] else ""
            lines.append(" | ".join([l["outlet"], l["article_title"][:60], l["title"], l["venue"] or "-",
                                     l["date_text"] or "-", l["time_text"] or "-", l["price_text"] or "-",
                                     l["link_final"] or "-", f"{l['base_status']}{cf} {our}".strip()]) + (f" [+{len(l['outlets']) - 1} outlets]" if len(l.get("outlets", [])) > 1 else ""))
    if dropped:
        lines.append("\n## filtered (" + str(len(dropped)) + ")\n")
        lines.append(", ".join(f"{r}={n}" for r, n in Counter(l["filtered"] for l in dropped).most_common()))
    (out_dir / f"media_leads_{today}.md").write_text("\n".join(lines) + "\n")
    print(f"\n{'feed':16}{'items':>6}{'kept':>6}{'arts':>6}{'leads':>6}{'match%':>8}{'new%':>6}")
    for n in names:
        s = stats[n]
        tot = s["leads"] or 1
        print(f"{n:16}{s['items']:>6}{s['kept']:>6}{s['articles']:>6}{s['leads']:>6}{100 * s['matched'] // tot:>8}{100 * s['new'] // tot:>6}")
    fam = Counter(l["outlet"] for l in all_leads if l.get("family"))
    tf = sum(fam.values()) or 1
    print("family leads by outlet:", ", ".join(f"{o}={c} ({100 * c // tf}%)" for o, c in fam.most_common()), f"total={tf}")
    print("filtered:", dict(Counter(l["filtered"] for l in dropped)), f"dupes_merged={n_dupes}")
    print("status:", dict(Counter(l["status"] for l in all_leads)))
    print(f"LLM backend={current_model_label()} calls={llm_stats.get('llm_calls', 0)} (cached excluded) time={time.time() - t0:.0f}s")
    print(f"wrote output/media_leads_{today}.md, cache/media/leads.jsonl")


if __name__ == "__main__":
    asyncio.run(main())
