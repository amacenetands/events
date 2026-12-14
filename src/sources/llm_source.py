"""`llm` source: reduced listing text -> LLM copies raw strings -> RawEvent.

The model only finds events and copies title/date/time/price/link/etc. verbatim
(src/extract.py holds the prompt + batching/caching engine); sources/build.py does
every date/time/price conversion.

Two paths (pipeline v4 §2.3):
- per-segment: when sources/segment.py finds a card grid (>= 3 cards covering most of the
  page's date tokens), each card is a tagged block; every event cites its block and only uses
  that block's facts; results are cached per card. Mode: env LLM_SEGMENT = auto (default) |
  off | on, per venue `adapter: {kind: auto, segment: false|true}`.
- whole page (fallback): the reduced page text; requests from concurrently parsed venues are
  coalesced into multi-site batches (extract.BATCH_SIZE) under one shared semaphore.
The text the model saw is kept per venue (`seen_text`, ctx.page_text) for validate.py grounding.
"""
from __future__ import annotations

import asyncio
import os
import re
import weakref
from datetime import date
from urllib.parse import urljoin, urlsplit

from .. import extract as ex
from ..config import VenueConfig
from ..fetch.types import FetchResult
from ..models import RawEvent
from ..normalize import price_amounts
from ..normalize.urls import match_title_url
from .base import SourceCtx, base_url, register_source
from .reduce import reduce_site
from .segment import Segmentation, segment_page

__all__ = ["LlmSource", "site_data", "fill_urls", "verify_prices", "segment_mode", "segments_for",
           "seen_text", "PAGE_TEXTS", "llm_segments"]

SEGMENT_MODE = os.environ.get("LLM_SEGMENT", "auto").lower()      # auto | off | on
PAGE_TEXTS: dict[str, tuple[date, str]] = {}    # venue -> (crawl day, text the LLM saw) in this process

IDLE_FLUSH = 0.3          # s without a new request before a partial batch is sent
_HTML_TAG = re.compile(r"<\s*(?:!doctype|html|head|body|div|span|a|p|ul|ol|li|script|article|section|main"
                       r"|h[1-6]|meta|link|img|table|nav|header|footer)\b", re.I)


def _bump(ctx: SourceCtx, key: str, n: int = 1) -> None:
    ctx.stats[key] = ctx.stats.get(key, 0) + n


def site_data(cfg: VenueConfig, fr: FetchResult, ctx: SourceCtx) -> dict | None:
    """Engine input for one venue (reduced records + prompt header fields); None if thin.
    A cached body without HTML tags is legacy browser markdown and is reduced as text
    (kept until those scrapes rows age out)."""
    listing = cfg.resolved_url(ctx.today.year)
    site = cfg.to_legacy_dict()
    site["url"] = base_url(cfg, fr, ctx)
    html = fr.body if _HTML_TAG.search(fr.body or "") else ""
    red = reduce_site(html, site, pre_text=None if html else fr.body, today=ctx.today)
    if red.thin:
        return None
    return {
        "name": cfg.name, "url": listing, "base": site["url"], "text": red.text, "chunks": red.chunks,
        "category_hint": cfg.category_hint, "hint": cfg.hint or "",
        "lang": ctx.city.lang, "must_determine_venue": cfg.must_determine_venue,
        "cache_version": cfg.cache_version,
        "fetched_at": fr.fetched_at.isoformat() if fr.fetched_at else None,
    }


def _on_page(url: str, text: str) -> bool:
    """The model's link occurs in the reduced text (as given, or its path)."""
    if url in text:
        return True
    path = urlsplit(url).path
    return len(path) > 1 and path in text


def fill_urls(raws: list[RawEvent], text: str, base: str, pattern: str | None = None,
              listing: str | None = None) -> list[RawEvent]:
    """Absolute per-event links: a link not found in `text` (invented) or missing / equal
    to the listing is re-derived from the line uniquely labelled with the title, else dropped
    (build falls back to the listing page)."""
    lines = [ln for ln in (text or "").splitlines() if "->" in ln or "](" in ln or "http" in ln]
    own = {(listing or base).rstrip("/"), base.rstrip("/")}
    out = []
    for r in raws:
        u = (r.url or "").strip()
        keep = u and _on_page(u, text or "") and urljoin(base, u).rstrip("/") not in own
        if keep:
            new = urljoin(base, u)
        else:
            new = match_title_url(r.title, lines, base, pattern=pattern)
        out.append(r.model_copy(update={"url": new or None}) if new != r.url else r)
    return out


_CARD = re.compile(r"^\s*\[C\]\s")       # reducer's visible-card line ("[C] …"); [J] = JSON-LD only


def _squash(s: str) -> str:
    """Case-folded alphanumerics only: '£19 | £17 Advance' -> '1917advance'."""
    return re.sub(r"[\W_]+", "", (s or "").casefold())


def _body(line: str) -> str:
    return line.split(" -> ", 1)[0]


def _own_card(title: str, cards: list[str]) -> str | None:
    """The single [C] card line naming `title`; None when not uniquely identifiable."""
    t = _squash(title)
    if len(t) < 4:
        return None
    hits = [ln for ln in cards if t in _squash(_body(ln))]
    return hits[0] if len(hits) == 1 else None


def _on_card(price: str, line: str) -> bool:
    """The price occurs on the card: same amounts ('£10.00' == '£10'), or the same squashed text."""
    want = price_amounts(price)
    if want:
        return want <= price_amounts(_body(line))
    return bool(_squash(price)) and _squash(price) in _squash(_body(line))


def verify_prices(raws: list[RawEvent], text: str, ctx: SourceCtx) -> list[RawEvent]:
    """Drop a price the model copied from a neighbouring card: only when it is absent from the
    event's own [C] card and present on a different one (stat llm.price_dropped). Anything
    else is kept; when not confirmed on the own card it counts as llm.price_unverified."""
    cards = [ln for ln in (text or "").splitlines() if _CARD.match(ln)]
    out = []
    for r in raws:
        if r.price_text:
            own = _own_card(r.title, cards)
            if own is None or not _on_card(r.price_text, own):
                other = [ln for ln in cards if ln is not own and _on_card(r.price_text, ln)]
                if own is not None and other and price_amounts(r.price_text):
                    _bump(ctx, "llm.price_dropped")
                    r = r.model_copy(update={"price_text": None})
                else:
                    _bump(ctx, "llm.price_unverified")
        out.append(r)
    return out


class _Batcher:
    """Coalesces concurrent per-venue requests into engine calls on one event loop."""

    def __init__(self) -> None:
        self.pending: list[tuple[dict, bool, date, asyncio.Future]] = []
        self.timer: asyncio.TimerHandle | None = None
        self.sem = asyncio.Semaphore(ex._CONCURRENCY)
        self.tasks: set[asyncio.Task] = set()

    async def submit(self, site: dict, force: bool, today: date) -> tuple[list[dict], list[str]]:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.pending.append((site, force, today, fut))
        if self.timer:
            self.timer.cancel()
        if len(self.pending) >= ex.BATCH_SIZE:
            self._flush()
        else:
            self.timer = loop.call_later(IDLE_FLUSH, self._flush)
        return await fut

    def _flush(self) -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None
        batch, self.pending = self.pending, []
        groups: dict[tuple[bool, date], list] = {}
        for item in batch:
            groups.setdefault((item[1], item[2]), []).append(item)
        for (force, today), items in groups.items():
            t = asyncio.ensure_future(self._run(items, force, today))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)

    async def _run(self, items: list, force: bool, today: date) -> None:
        errors: list[tuple[str, str]] = []
        try:
            res = await ex.extract_raw_batch_async([s for s, *_ in items], errors=errors, force_parse=force,
                                                   today=today, sem=self.sem)
        except Exception as e:   # noqa: BLE001 — delivered to each waiting venue (safe_records catches)
            for *_, fut in items:
                if not fut.done():
                    fut.set_exception(e)
            return
        for s, *_, fut in items:
            name = s["name"]
            errs = [msg for n, msg in errors if n == name]
            if not fut.done():
                fut.set_result((res.get(name, []), errs))


_batchers: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Batcher]" = weakref.WeakKeyDictionary()


def _batcher() -> _Batcher:
    loop = asyncio.get_running_loop()
    b = _batchers.get(loop)
    if b is None:
        b = _batchers[loop] = _Batcher()
    return b


def segment_mode(cfg: VenueConfig) -> str:
    """off | auto | on for this venue: `segment: false|true` (legacy `adapter: {segment: …}`) beats
    env LLM_SEGMENT."""
    v = cfg.segment if cfg.segment is not None else (cfg.adapter or {}).get("segment")
    if v is False:
        return "off"
    if v is True:
        return "on"
    return SEGMENT_MODE if SEGMENT_MODE in ("auto", "off", "on") else "auto"


def segments_for(cfg: VenueConfig, fr: FetchResult, ctx: SourceCtx) -> Segmentation | None:
    """The page's segmentation when the per-segment path applies (mode on: >= 1 segment;
    auto: Segmentation.usable), else None (whole-page path)."""
    mode = segment_mode(cfg)
    if mode == "off" or not _HTML_TAG.search(fr.body or ""):
        return None
    site = cfg.to_legacy_dict()
    try:
        seg = segment_page(fr.body, site, today=ctx.today)
    except Exception as e:      # noqa: BLE001 — an odd DOM falls back to the whole page
        _bump(ctx, "llm.segment_raised")
        print(f"  [segment] {cfg.name}: {type(e).__name__}: {str(e)[:60]}", flush=True)
        return None
    if mode == "on" and seg.segments:
        return seg
    return seg if seg.usable else None


def _seg_text(segs) -> str:
    return "\n".join(s.text + (f" -> {s.link}" if s.link else "") for s in segs)


def _remember(cfg: VenueConfig, ctx: SourceCtx, text: str) -> None:
    PAGE_TEXTS[cfg.name] = (ctx.today, text)
    ctx.page_text[cfg.name] = text


def seen_text(cfg: VenueConfig, fr: FetchResult, ctx: SourceCtx) -> str | None:
    """The text the LLM sees for this venue's page: this process's record when the crawl day
    matches, else recomputed offline (card texts on the per-segment path, else the reduced page)."""
    hit = PAGE_TEXTS.get(cfg.name)
    if hit is not None and hit[0] == ctx.today:
        return hit[1]
    if not fr.body:
        return None
    seg = segments_for(cfg, fr, ctx)
    if seg is not None:
        return _seg_text(seg.segments)
    site = site_data(cfg, fr, ctx)
    return site["text"] if site else None


def _anchor_for(title: str | None, anchors: list) -> str | None:
    """The inner link whose text is (part of) the event title."""
    t = re.sub(r"\W+", " ", (title or "").casefold()).strip()
    if len(t) < 3:
        return None
    for text, href in anchors:
        a = re.sub(r"\W+", " ", text.casefold()).strip()
        if len(a) >= 3 and (a in t or t in a):
            return href
    return None


def _seg_url(url: str | None, seg, base: str, title: str | None = None) -> str | None:
    """The event link: the model's when it occurs in its own card, else the card's link. A card
    with links to several pages (a day block of films) takes the link whose text matches the
    event's title; with no match it has no link rather than the first film's."""
    anchors = getattr(seg, "anchors", None)
    if anchors:
        h = _anchor_for(title, anchors)
        if h:
            return urljoin(base, h)
        if len(anchors) >= 3:
            return None
    u = (url or "").strip()
    if u and (u in seg.text or u == seg.link or (seg.link and urlsplit(u).path == urlsplit(seg.link).path)):
        return urljoin(base, u)
    return urljoin(base, seg.link) if seg.link else None


async def llm_segments(cfg: VenueConfig, segs: list, ctx: SourceCtx, base: str,
                       site: dict | None = None) -> list[RawEvent]:
    """RawEvents from per-segment extraction of `segs` (also used by adapter_source for the
    cards its adapter could not date). Errors go to ctx.errors ("llm segments i/n failed")."""
    site = site or {"name": cfg.name, "url": cfg.resolved_url(ctx.today.year), "category_hint": cfg.category_hint,
                    "hint": cfg.hint or "", "lang": ctx.city.lang, "must_determine_venue": cfg.must_determine_venue,
                    "cache_version": cfg.cache_version}
    errs: list[str] = []
    by_seg = await ex.extract_segments_async(site, segs, force_parse=ctx.force_parse, today=ctx.today,
                                             sem=_batcher().sem, errors=errs, stats=ctx.stats)
    for msg in errs:
        _bump(ctx, "llm.partial")
        ctx.errors.append(f"{cfg.name}: llm {msg}")
    raws: list[RawEvent] = []
    for s in segs:
        for r in ex.to_raws(by_seg.get(s.id, []), ctx.stats):
            raws.append(r.model_copy(update={"url": _seg_url(r.url, s, base, r.title)}))
    _bump(ctx, "llm.segments", len(segs))
    return raws


class LlmSource:
    """LLM over the listing page: per card segment, else the reduced page (network: the LLM backend only)."""
    kind = "llm"

    async def records(self, cfg: VenueConfig, fr: FetchResult | None, ctx: SourceCtx) -> list[RawEvent]:
        if fr is None or not fr.body:
            return []
        site = site_data(cfg, fr, ctx)
        seg = segments_for(cfg, fr, ctx)
        if seg is not None:
            n_err = len(ctx.errors)
            raws = await llm_segments(cfg, seg.segments, ctx, base_url(cfg, fr, ctx), site)
            if raws or len(ctx.errors) > n_err or site is None:
                _remember(cfg, ctx, _seg_text(seg.segments))
                if not cfg.must_determine_venue:
                    raws = [r.model_copy(update={"venue": None}) if r.venue else r for r in raws]
                _bump(ctx, "llm.segment_path")
                _bump(ctx, "llm.records", len(raws))
                return raws
            _bump(ctx, "llm.segment_empty")     # wrong grid (a carousel of non-events?): whole page
        if site is None:
            _bump(ctx, "llm.thin")
            return []
        _remember(cfg, ctx, site["text"])
        hit = ex.cached_records(site, ctx.force_parse)      # cache hits skip the batch queue
        if hit is not None:
            dicts, errs = hit[0], []
            _bump(ctx, "llm.cache_hits")
        else:
            dicts, errs = await _batcher().submit(site, ctx.force_parse, ctx.today)
        for msg in errs:
            _bump(ctx, "llm.failed" if msg.startswith("failed") else "llm.partial")
            ctx.errors.append(f"{cfg.name}: llm {msg}")
        raws = ex.to_raws(dicts, ctx.stats)
        if not cfg.must_determine_venue:
            raws = [r.model_copy(update={"venue": None}) if r.venue else r for r in raws]
        raws = fill_urls(raws, site["text"], site["base"], cfg.fix.url_pattern, site["url"])
        raws = verify_prices(raws, site["text"], ctx)
        _bump(ctx, "llm.records", len(raws))
        return raws


SOURCE = register_source(LlmSource())
