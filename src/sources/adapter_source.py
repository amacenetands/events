"""`adapter` source: direct (structured) venue adapters -> RawEvent. Non-direct (auto) -> [].

Partial adapters (pipeline v4 §2.3): when fewer than DATED_MIN of the records parse, the dated
ones are kept and the cards of the undated ones (Rec.card, set by the cards adapter) go to the
per-segment LLM (llm_source.llm_segments) instead of the whole adapter falling through to the
whole-page LLM. `adapter: {partial: false}` restores all-or-nothing; `partial: all` also sends
the undated cards of a >= DATED_MIN adapter (otherwise dropped: "Now open" / "On-demand")."""
from __future__ import annotations

import re
from urllib.parse import urljoin

from ..config import VenueConfig
from ..fetch.types import FetchResult
from ..models import RawEvent
from ..normalize import parse_date_specs, parse_time_text
from .adapters import Adapter, Rec, get_adapter
from .adapters.textutil import _SITE_HOST, set_site_host
from .base import SourceCtx, base_url, register_source

__all__ = ["AdapterSource", "rec_to_raw", "raws_from_html", "partial_raws"]

DATED_MIN = 0.8          # share of adapter records with a parseable date to trust the adapter
# a closing time token with a dangling weekday / "at" before it: "Cranford 20:00" (Orange Tree),
# "… talks Monday 11.30" (V&A), "… on Friday at 7pm"
_TRAILING_TIME = re.compile(
    r"(?:\s+(?:on\s+)?(?:mon|tues|wednes|thurs|fri|satur|sun)days?)?(?:\s+(?:at|@))?"
    r"\s+(?P<t>\d{1,2}(?:[:.]\d\d)?\s?[ap]\.?m\.?|\d{1,2}[:.]\d\d)\s*$", re.I)


def rec_to_raw(rec: Rec, kind: str, base: str = "") -> RawEvent:
    """Structured Rec -> RawEvent (strings as found; url absolute against `base`)."""
    title = rec.title
    tm = _TRAILING_TIME.search(title)
    if tm:
        t = parse_time_text(tm["t"]) or parse_time_text(tm["t"], field=True)
        if t and t in (parse_time_text(rec.time or "", field=True), parse_time_text(rec.date or "")):
            title = title[:tm.start()].strip() or title     # the time lives in `time` / the date
    url = urljoin(base, rec.url) if rec.url and base else rec.url
    return RawEvent(title=title, date_text=rec.date or None, time_text=rec.time or None,
                    url=url or None, desc=rec.desc or None, price_text=rec.price or None,
                    venue=rec.venue or None, category_text=rec.category, audience_text=rec.audience,
                    source_kind=f"adapter:{kind}")


def _parses(rec: Rec, cfg: VenueConfig, ctx: SourceCtx) -> bool:
    order = "mdy" if cfg.fix.date_order == "mdy" else "dmy"
    return bool(parse_date_specs(rec.date, ctx.today, order=order, lang=ctx.city.lang, tz=ctx.city.tz))


def _split(html: str, cfg: VenueConfig, ctx: SourceCtx) -> tuple[str, list[Rec], list[Rec]] | None:
    """(adapter kind, dated recs, undated recs) of a direct adapter; None when not applicable
    (no/indirect adapter, `llm: true`) or no titled records (stat adapter.no_records)."""
    site = cfg.to_legacy_dict()
    site["url"] = cfg.resolved_url(ctx.today.year)
    try:
        adapter = get_adapter(site)
    except KeyError:           # kind served by another source (e.g. spektrix)
        return None
    if not adapter.direct or (cfg.adapter or {}).get("llm"):
        return None
    token = set_site_host(site["url"])
    try:
        recs = [r for r in Adapter.dedupe(adapter.records(html, site, today=ctx.today)) if r.title]
    finally:
        _SITE_HOST.reset(token)
    if not recs:
        ctx.stats["adapter.no_records"] = ctx.stats.get("adapter.no_records", 0) + 1
        return None
    dated = [r for r in recs if r.date and _parses(r, cfg, ctx)]
    return adapter.kind, dated, [r for r in recs if r not in dated]


def _undated_segments(undated: list[Rec]) -> list:
    """One segment per distinct undated card (session records of one card share it)."""
    from .segment import Segment, seg_id
    out, seen = [], set()
    for r in undated:
        if not r.card:
            continue
        sid = seg_id(r.card, r.url)
        if sid not in seen:
            seen.add(sid)
            out.append(Segment(sid, r.card, r.url or "", "adapter"))
    return out


async def partial_raws(html: str, cfg: VenueConfig, ctx: SourceCtx, base: str = "") -> list[RawEvent]:
    """raws_from_html with partial fallthrough: the undated records' cards go to the per-segment
    LLM (stats adapter.partial / adapter.partial_cards) instead of rejecting the adapter."""
    split = _split(html, cfg, ctx)
    if split is None:
        return []
    kind, dated, undated = split
    base = base or cfg.resolved_url(ctx.today.year)
    mode = (cfg.adapter or {}).get("partial", True)
    trusted = len(dated) >= DATED_MIN * (len(dated) + len(undated))
    segs = _undated_segments(undated) if mode and (not trusted or mode == "all") else []
    if not trusted and not segs:
        ctx.stats["adapter.unparsed_venues"] = ctx.stats.get("adapter.unparsed_venues", 0) + 1
        return []
    out = [rec_to_raw(r, kind, base) for r in dated]
    if undated and not segs:
        ctx.stats["adapter.undated"] = ctx.stats.get("adapter.undated", 0) + len(undated)
    if segs:
        from .llm_source import llm_segments
        ctx.stats["adapter.partial"] = ctx.stats.get("adapter.partial", 0) + 1
        ctx.stats["adapter.partial_cards"] = ctx.stats.get("adapter.partial_cards", 0) + len(segs)
        got = await llm_segments(cfg, segs, ctx, base)
        if not cfg.must_determine_venue:
            got = [r.model_copy(update={"venue": None}) if r.venue else r for r in got]
        out += got
    return out


def raws_from_html(html: str, cfg: VenueConfig, ctx: SourceCtx, base: str = "") -> list[RawEvent]:
    """All-or-nothing, no LLM: RawEvents when the venue's adapter is direct and >= DATED_MIN of
    its titled records have a parseable date (the undated ones are dropped, stat adapter.undated);
    otherwise [] (next source). Links resolve against `base` (post-redirect page URL), else the
    listing URL. The source itself runs partial_raws."""
    split = _split(html, cfg, ctx)
    if split is None:
        return []
    kind, dated, undated = split
    if len(dated) < DATED_MIN * (len(dated) + len(undated)):
        ctx.stats["adapter.unparsed_venues"] = ctx.stats.get("adapter.unparsed_venues", 0) + 1
        return []
    if undated:          # "Now open" / "On-demand" cards: dropped, the rest trusted
        ctx.stats["adapter.undated"] = ctx.stats.get("adapter.undated", 0) + len(undated)
    return [rec_to_raw(r, kind, base or cfg.resolved_url(ctx.today.year)) for r in dated]


class AdapterSource:
    """Pure: runs the configured adapter over the fetched listing page."""
    kind = "adapter"

    async def records(self, cfg: VenueConfig, fr: FetchResult | None, ctx: SourceCtx) -> list[RawEvent]:
        if fr is None or not fr.body:
            return []
        out = await partial_raws(fr.body, cfg, ctx, base_url(cfg, fr, ctx))
        ctx.stats["adapter.records"] = ctx.stats.get("adapter.records", 0) + len(out)
        return out


SOURCE = register_source(AdapterSource())
