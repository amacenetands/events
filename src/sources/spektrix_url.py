"""Spektrix `event_url` templates inferred from the venue's own event links.

Spektrix events rarely carry `webUrl`; the venue's site links its own event pages, keyed by something
the API also exposes. `infer_templates` (pure) matches same-site links (listing anchors, embedded JSON,
sitemap <loc>s) against every API event / session value (`spektrix.url_fields`): a path segment or
query value equal to one becomes a placeholder —
  {web_instance_id} {instance_id}   per session (instance.webInstanceId / id)
  {web_event_id} {id} {id_num}      per event (webEventId / id / id's leading digits)
  {slug}                            slugify(event name)
  {year} {month} {day} {category}   first performance / genre attribute slug (only beside one of the above)
A template needs >= MIN_SUPPORT distinct events; most events first, ids before slugs on a tie.
`verify` GETs a sample of rendered URLs (events missing from the links first): 2xx/3xx and the page's
<title>/og:title/<h1> naming the event (soft 404s answer 200 'Event Not Found').
`infer_event_url` = both, run by SpektrixSource when no `adapter.event_url` is configured: an id-based
template sets every link; a name-based ({slug}) one only fills links the listing anchors and sitemaps
did not give (those carry the site's real slugs, e.g. 'matilda-jr-2027'). The result
(template, events matched, sample result) is cached a week per venue in the
scrapes table (key '<listing>#spektrix_event_url', body JSON, '{}' = none found). The onboarding probe
reads it back (`cached_inference`) to propose `event_url`. No template: link_recover / listing fallback.
Stats: spektrix.url_inferred, spektrix.url_infer_none.
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import math
import re
from collections import defaultdict
from typing import Any, Iterable
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

from .spektrix import ID_FIELDS, _site, url_fields

__all__ = ["MIN_SUPPORT", "link_urls", "infer_templates", "render", "names_event", "verify", "name_based", "fill_gaps",
           "infer_event_url", "cached_inference", "proposal_note"]

MIN_SUPPORT = 2               # distinct events a template must reproduce
VERIFY_N = 4                  # sample pages fetched per candidate template
VERIFY_DELAY = 0.5            # seconds between sample fetches
EXACT_FIELDS = ("web_instance_id", "web_event_id", "instance_id", "id", "id_num")   # box-office ids
_SIBLING_FIELDS = ("year", "month", "day", "category")
_EXT = re.compile(r"\.(?:html?|php|aspx?)$", re.I)
_ASSET = re.compile(r"\.(?:jpe?g|png|gif|webp|svg|avif|css|js|pdf|mp4|mp3|ico|woff2?)(?:$|\?)", re.I)


def _ok_value(field: str, v: str) -> bool:
    if not v:
        return False
    if field == "slug":
        return len(v) >= 4 and bool(re.search(r"[a-z]", v))
    return len(v) >= 3


def _index(events: Iterable[dict[str, Any]], insts_by_event: dict[str, list[Any]]) -> dict[str, list[tuple[str, str]]]:
    """lowercased value -> [(field, event id)] for every identifying field of every event / session."""
    idx: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for ev in events:
        if not isinstance(ev, dict) or not isinstance(ev.get("id"), str):
            continue
        eid = ev["id"]
        rows = [url_fields(ev)] + [url_fields(ev, i) for i in insts_by_event.get(eid, ()) if isinstance(i, dict)]
        seen: set[tuple[str, str]] = set()
        for f in rows:
            for k in ID_FIELDS:
                v = f.get(k, "").lower()
                if _ok_value(k, v) and (k, v) not in seen:
                    seen.add((k, v))
                    idx[v].append((k, eid))
    return idx


def _split(u: str) -> tuple[str, list[str], list[tuple[str, str]]] | None:
    """(scheme://host, path segments incl. the leading '', query pairs) of a URL, fragment dropped."""
    try:
        p = urlsplit(u.strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return f"{p.scheme}://{p.netloc}", p.path.split("/"), parse_qsl(p.query, keep_blank_values=True)


def _join(origin: str, segs: list[str], query: list[tuple[str, str]]) -> str:
    q = "&".join(f"{quote(k, safe='{}')}={quote(v, safe='{}')}" for k, v in query)
    return origin + "/".join(segs) + (f"?{q}" if q else "")


def infer_templates(events: list[dict[str, Any]], insts_by_event: dict[str, list[Any]], urls: Iterable[str],
                    min_support: int = MIN_SUPPORT) -> list[tuple[str, set[str]]]:
    """[(template, event ids it reproduces)] best first, from `urls` (the site's own links); only
    templates reproducing >= min_support distinct events (module doc)."""
    idx = _index(events, insts_by_event)
    if not idx:
        return []
    dates = {ev["id"]: {k: url_fields(ev)[k] for k in _SIBLING_FIELDS}
             for ev in events if isinstance(ev, dict) and isinstance(ev.get("id"), str)}
    support: dict[str, set[str]] = defaultdict(set)
    for u in dict.fromkeys(urls):
        sp = _split(u) if isinstance(u, str) and not _ASSET.search(u) else None
        if sp is None:
            continue
        origin, segs, query = sp
        # (where, position, value): path segment i / query pair i
        parts = [("p", i, _EXT.sub("", s).lower()) for i, s in enumerate(segs) if s]
        parts += [("q", i, v.strip().lower()) for i, (_, v) in enumerate(query) if v.strip()]
        for where, i, val in parts:
            for field, eid in idx.get(val, ()):
                s2, q2 = list(segs), list(query)
                ph = "{" + field + "}"
                if where == "p":
                    m = _EXT.search(s2[i])
                    s2[i] = ph + (m.group(0) if m else "")
                else:
                    q2[i] = (q2[i][0], ph)
                d = dates.get(eid, {})
                for j, s in enumerate(s2):           # date / genre segments of the same event (/2027/01/slug)
                    for k in _SIBLING_FIELDS:
                        if (where == "q" or j != i) and d.get(k) and s.lower() == d[k] and (s.isdigit() or k == "category"):
                            s2[j] = "{" + k + "}"
                            break
                support[_join(origin, s2, q2)].add(eid)
    pref = {f: n for n, f in enumerate(ID_FIELDS)}

    def rank(t: str) -> int:
        return min((pref[f] for f in re.findall(r"\{(\w+)\}", t) if f in pref), default=len(pref))
    out = [(t, ids) for t, ids in support.items() if len(ids) >= min_support]
    out.sort(key=lambda x: (-len(x[1]), rank(x[0]), x[0]))
    return out


def render(tpl: str, ev: dict[str, Any], insts: list[Any] = ()) -> str:
    """The template for this event (its first session's fields when the template needs one)."""
    from .spektrix import _url
    inst = next((i for i in insts if isinstance(i, dict)), None)
    return _url({**ev, "webUrl": ""}, tpl, inst)


def _toks(s: str) -> set[str]:
    from .link_recover import _toks as toks
    return toks(re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", s))


_HEAD = re.compile(r"<title[^>]*>(.*?)</title>|<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']*)|"
                   r"<h1[^>]*>(.*?)</h1>", re.I | re.S)


def names_event(page: str, name: str) -> bool:
    """The page's <title>, og:title or an <h1> carries >= 60% of the event name's words (all of a
    one-word name; a name with no word tokens must appear verbatim)."""
    heads = " ".join(next((g for g in m.groups() if g), "") for m in _HEAD.finditer(page or ""))
    heads = _html.unescape(re.sub(r"<[^>]+>", " ", heads))
    nt = _toks(name)
    if not nt:
        return bool(name.strip()) and name.strip().lower() in heads.lower()
    return len(nt & _toks(heads)) >= max(1, math.ceil(0.6 * len(nt)))


def _sample(tpl: str, events: list[dict[str, Any]], insts_by_event: dict[str, list[Any]], seen: set[str],
            n: int) -> list[tuple[str, str]]:
    """(url, name) for up to n events, those not among `seen` first, spread over the list; one per URL."""
    def pick(evs: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
        if k <= 0:
            return []
        if len(evs) <= k:
            return evs
        step = len(evs) / k
        return [evs[int(i * step)] for i in range(k)]
    ok = [e for e in events if isinstance(e, dict) and isinstance(e.get("id"), str)
          and render(tpl, e, insts_by_event.get(e["id"], []))]
    fresh = pick([e for e in ok if e["id"] not in seen], n)
    rest = pick([e for e in ok if e["id"] in seen], n - len(fresh))
    out: dict[str, str] = {}
    for e in fresh + rest:
        out.setdefault(render(tpl, e, insts_by_event.get(e["id"], [])), str(e.get("name") or ""))
    return list(out.items())


def accept(results: list[bool]) -> bool:
    """Verified: >= 2 sample pages and at most one failure in four (all of a sample under 3)."""
    n, ok = len(results), sum(results)
    return n >= 2 and (ok == n if n < 3 else n - ok <= max(1, n // 4))


async def verify(http, tpl: str, events: list[dict[str, Any]], insts_by_event: dict[str, list[Any]],
                 seen: set[str], n: int = VERIFY_N, delay: float = VERIFY_DELAY) -> tuple[bool, list[bool]]:
    """(accepted, per-sample result): GET each sample URL with honest probe headers, politely spaced."""
    from ..fetch.headers import PROBE_HEADERS
    res: list[bool] = []
    for k, (u, name) in enumerate(_sample(tpl, events, insts_by_event, seen, n)):
        if k and delay:
            await asyncio.sleep(delay)
        try:
            r = await http.get(u, headers=PROBE_HEADERS, timeout=15, follow_redirects=True)
            res.append(r.status_code < 400 and names_event(r.text, name))
        except Exception:                                   # noqa: BLE001 — one dead sample
            res.append(False)
    return accept(res), res


def link_urls(bodies: Iterable[tuple[str, str]], listing: str, exclude_hosts: Iterable[str] = ()) -> list[str]:
    """Absolute same-site links (anchors + embedded-JSON links) of the fetched pages, minus the box
    office's own hosts (Spektrix iframe pages are not the venue's event pages)."""
    from .link_recover import page_link_lines
    site = _site(urlsplit(listing).hostname or "")
    skip = {h.lower() for h in exclude_hosts if h}
    out: dict[str, None] = {}
    for html, base in bodies:
        for ln in page_link_lines(html or ""):
            href = ln.rsplit(" -> ", 1)[-1].strip().replace("&amp;", "&")
            u = urljoin(base or listing, href).split("#")[0]
            h = (urlsplit(u).hostname or "").lower()
            if u.startswith("http") and h and _site(h) == site and h not in skip and not h.endswith("spektrix.com"):
                out.setdefault(u, None)
    return list(out)


def _key(listing: str) -> str:
    return listing + "#spektrix_event_url"


def cached_inference(listing: str) -> dict | None:
    """{tpl, support, verified} the last crawl / probe inferred for this listing, or None."""
    from ..dedup import get_cached_html
    hit = get_cached_html(_key(listing))
    try:
        d = json.loads(hit) if hit else None
    except ValueError:
        return None
    return d if isinstance(d, dict) and d.get("tpl") else None


async def infer_event_url(cfg, ctx, body: str | None, base: str, events: list[dict[str, Any]],
                          insts_by_event: dict[str, list[Any]], sc=None) -> dict | None:
    """{tpl, support, verified} for a Spektrix venue without `adapter.event_url`, else None. Links: the listing
    page, then the venue's sitemaps (src/sources/link_recover.py). Cached a week (module doc). Never raises."""
    from ..dedup import get_cached_html, save_html_cache
    try:
        listing = cfg.resolved_url(ctx.today.year)
        key = _key(listing)
        hit = get_cached_html(key, force=getattr(ctx, "force", False))
        if hit is not None:
            try:
                d = json.loads(hit)
            except ValueError:
                d = {}
            return d if isinstance(d, dict) and d.get("tpl") else None
        if getattr(ctx, "offline", False):
            return None
        hosts = [sc.domain] if sc is not None and getattr(sc, "domain", None) else []
        urls = link_urls([(body or "", base)], listing, hosts)
        if not urls:
            return None                                     # nothing to learn from: not cached
        tried: set[str] = set()
        found = await _try(ctx, events, insts_by_event, urls, tried)
        if found is None:
            from .link_recover import _sitemap_locs, sitemap_roots
            roots = sitemap_roots(cfg, listing)
            if roots:
                host = (urlsplit(listing).hostname or "").lower().removeprefix("www.")
                locs = await _sitemap_locs(ctx, roots, host, cfg.name, {})
                if locs:
                    found = await _try(ctx, events, insts_by_event, [u for u, _ in locs], tried)
        save_html_cache(key, json.dumps(found or {}), f"{cfg.name}#spektrix_event_url")
        stat = "spektrix.url_inferred" if found else "spektrix.url_infer_none"
        ctx.stats[stat] = ctx.stats.get(stat, 0) + 1
        return found
    except Exception as ex:                                  # noqa: BLE001 — a link is a nicety
        ctx.errors.append(f"{cfg.name}: spektrix url inference {type(ex).__name__}: {ex}"[:300])
        return None


async def _try(ctx, events, insts_by_event, urls: list[str], tried: set[str]) -> dict | None:
    for tpl, ids in infer_templates(events, insts_by_event, urls)[:2]:
        if tpl in tried:
            continue
        tried.add(tpl)
        ok, res = await verify(ctx.http, tpl, events, insts_by_event, ids)
        if ok:
            return {"tpl": tpl, "support": len(ids), "verified": f"{sum(res)}/{len(res)}"}
    return None


def name_based(tpl: str) -> bool:
    """The template guesses from the event name ({slug}) rather than a box-office id: a site link found
    for the event (anchors, sitemap: often '<slug>-2027') beats it, so it only fills what is left."""
    return not set(re.findall(r"\{(\w+)\}", tpl)) & set(EXACT_FIELDS)


def proposal_note(entry: dict, listing: str) -> list[str]:
    """Onboarding probe: put an id-based inferred template into the proposed entry's adapter (in place)
    as `event_url`; a name-based one stays automatic (a configured template would outrank the site's
    own links). A note line either way."""
    a = entry.get("adapter") or {}
    inf = cached_inference(listing)
    if a.get("kind") != "spektrix" or "event_url" in a or not inf:
        return []
    if name_based(inf["tpl"]):
        return [f"Spektrix links: name-based template {inf['tpl']} inferred (fills events the site's own links "
                f"miss, automatic; {inf.get('support')} events matched, sample verified {inf.get('verified')})"]
    a["event_url"] = inf["tpl"]
    entry["adapter"] = a
    return [f"Spektrix event_url inferred from the site's own links: {inf['tpl']} "
            f"(matched {inf.get('support')} events, sample pages verified {inf.get('verified')})"]


async def fill_gaps(raws: list, cfg, ctx, base: str, inferred: dict) -> list:
    """Name-based template as the last resort: raws still without their own link after the listing
    anchors get the venue's sitemap match first (src/sources/link_recover.py), then the template URL
    (`inferred['by_title']`: title -> rendered URL), kept only when it answers 2xx/3xx (spektrix._check_urls,
    cached a week: only the gaps are checked, a guessed slug can 404 — 'Touch Tour')."""
    from .link_recover import needs_link, recover_from_sitemaps
    from .spektrix import _check_urls
    listing = cfg.resolved_url(ctx.today.year)
    raws = await recover_from_sitemaps(raws, cfg, ctx, listing, base)
    by_title = inferred.get("by_title") or {}
    pos = [i for i, r in enumerate(raws) if needs_link(r, base, listing) and by_title.get(r.title)]
    if not pos:
        return raws
    out = list(raws)
    filled = [out[i].model_copy(update={"url": by_title[out[i].title]}) for i in pos]
    filled = await _check_urls(filled, ctx, cfg.name)
    for i, r in zip(pos, filled):
        out[i] = r
    ctx.stats["links.spektrix_template"] = ctx.stats.get("links.spektrix_template", 0) + sum(1 for r in filled if r.url)
    return out
