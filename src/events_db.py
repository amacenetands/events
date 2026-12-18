"""Crawl output store: one row per (city, event_key) in cache/memory.db `events`."""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass

from .models import Event
from .store import _conn, _now
from .query import is_banned_url

CRAWL_RETENTION_DAYS = 90
PRUNE_GRACE_DAYS = 1           # rows whose last day is before today - this are deleted on save
_DDL = """
CREATE TABLE IF NOT EXISTS events (
    city         TEXT NOT NULL,
    event_key    TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    source       TEXT NOT NULL,
    event_json   TEXT NOT NULL,
    tags         TEXT NOT NULL DEFAULT '[]',
    first_seen   TEXT NOT NULL,
    extracted_at TEXT NOT NULL,
    crawl_id     TEXT NOT NULL,
    PRIMARY KEY (city, event_key)
);
CREATE INDEX IF NOT EXISTS idx_events_city ON events(city);
CREATE TABLE IF NOT EXISTS crawls (
    crawl_id   TEXT PRIMARY KEY,
    city       TEXT NOT NULL,
    crawled_at TEXT NOT NULL,
    n_events   INTEGER NOT NULL,
    oldest_fetched_at TEXT
);
"""
_ready = False


def init_db() -> None:
    """Create/migrate tables (lazy; safe to call repeatedly)."""
    global _ready
    if _ready:
        return
    cols = [r[1] for r in _conn.execute("PRAGMA table_info(events)")]
    if cols and "event_key" not in cols:       # old schema: PK (city, fingerprint) -> rebuild
        old = _conn.execute("SELECT * FROM events").fetchall()
        with _conn:
            _conn.execute("DROP TABLE events")
            _conn.executescript(_DDL)
            for r in old:
                try:
                    key = Event(**json.loads(r["event_json"])).event_key()
                except Exception:
                    continue
                _conn.execute(
                    "INSERT OR REPLACE INTO events(city,event_key,fingerprint,source,event_json,tags,"
                    "first_seen,extracted_at,crawl_id) VALUES(?,?,?,?,?,?,?,?,?)",
                    (r["city"], key, r["fingerprint"], r["source"], r["event_json"], r["tags"],
                     r["first_seen"], r["extracted_at"], r["crawl_id"]))
    else:
        _conn.executescript(_DDL)
    ccols = [r[1] for r in _conn.execute("PRAGMA table_info(crawls)")]
    if "oldest_fetched_at" not in ccols:
        _conn.execute("ALTER TABLE crawls ADD COLUMN oldest_fetched_at TEXT")
    _ready = True


@dataclass
class Loaded:
    events: list[Event]
    tags_by_source: dict[str, set]
    first_seen: dict[str, str]         # fingerprint -> earliest iso ts
    crawled_at: datetime | None
    n_events: int
    n_bad: int = 0                     # undecodable rows skipped
    oldest_fetched_at: datetime | None = None
    crawl_ids: list[str] | None = None   # per event (aligned with `events`): the crawl that wrote the row
    crawl_id: str | None = None          # the city's latest crawl


def _errored(sources: set[str], errors: list[str]) -> set[str]:
    return {s for s in sources if any(er == s or er.startswith(s + " (") or er.startswith(s + ":")
                                      for er in errors)}


def _today(city: str) -> date:
    """Today in the city's timezone."""
    from .query import Filter, city_today
    return city_today(Filter(city=city))


def _last_day(d: dict) -> date | None:
    """Last day of a stored event (None = keep: open run / open weekly series / TBC)."""
    if d.get("date_undetermined"):
        return None                                   # TBC rows: no reliable date to expire on
    end = d.get("end_date")
    if end:
        return date.fromisoformat(str(end)[:10])
    kind = d.get("kind") or "one_off"
    if kind == "run" or (kind == "recurring" and d.get("byday")):
        return None
    return date.fromisoformat(str(d["date"])[:10]) if d.get("date") else None


def prune_past(city: str, today: date | None = None) -> int:
    """Delete the city's rows that ended before today - PRUNE_GRACE_DAYS. Returns rows deleted."""
    init_db()
    cut = (today or _today(city)) - timedelta(days=PRUNE_GRACE_DAYS)
    dead = []
    for r in _conn.execute("SELECT event_key, event_json FROM events WHERE city=?", (city,)):
        try:
            last = _last_day(json.loads(r["event_json"]))
        except Exception:
            continue
        if last is not None and last < cut:
            dead.append(r["event_key"])
    with _conn:
        _conn.executemany("DELETE FROM events WHERE city=? AND event_key=?", [(city, k) for k in dead])
    return len(dead)


def _key_rank(e: Event) -> tuple[int, int]:
    """Lower wins an event_key collision: cluster trust tier (venue > organiser > ticketing > council >
    aggregator > media), then a source named after the venue."""
    from .cluster import TIER, _name_own, source_kind
    try:
        tier = TIER[source_kind(e)]
    except Exception:
        tier = len(TIER)
    return (tier, int(not _name_own(e.source, e.venue)))


def merged_key_url(win: Event, lose: Event, generic: set[str] | None = None) -> str:
    """URL of the row kept on an event_key collision: the winner's, unless it is generic (listing,
    site root, shared by several titles) or names another event and the dropped row has a better
    one (src/normalize/event_url.py)."""
    from .normalize.event_url import pick_url
    return pick_url([(win.url, 0), (lose.url, 1)], win.title, win.venue, generic) or win.url


def save_crawl(city: str, events: list[Event], tags_by_source: dict[str, list[str]],
               errors: list[str] | None = None, oldest_fetched_at: str | None = None,
               stats: dict | None = None, today: date | None = None) -> str:
    """Merge this crawl into the city's rows.

    Rows are replaced only for sources that produced events AND did not error this crawl.
    Sources that errored (events merged in, old rows kept), came back empty/thin or were not
    crawled keep their previous rows. first_seen is preserved per fingerprint.
    Then rows that ended before yesterday (city tz) are pruned; count in stats["pruned"].
    """
    init_db()
    errors = errors or []
    crawl_id = uuid.uuid4().hex[:12]
    now = _now()
    old = {}
    for r in _conn.execute("SELECT fingerprint, first_seen FROM events WHERE city=?", (city,)):
        if r["fingerprint"] not in old or r["first_seen"] < old[r["fingerprint"]]:
            old[r["fingerprint"]] = r["first_seen"]
    new_sources = {e.source for e in events}
    bad = _errored(new_sources, errors)
    replace_sources = new_sources - bad
    with _conn:
        for s in replace_sources:
            _conn.execute("DELETE FROM events WHERE city=? AND source=?", (city, s))
        # event_key is source-free (title|venue|date|time): an aggregator naming the venue collides
        # with the venue's own row. One row per key; the venue's own source wins over others.
        from .cluster import family_audience
        from .normalize.event_url import generic_keys
        gen = generic_keys(events)
        best: dict[str, Event] = {}
        for e in events:
            k = e.event_key()
            if k not in best:
                best[k] = e
                continue
            win, lose = (e, best[k]) if _key_rank(e) < _key_rank(best[k]) else (best[k], e)
            upd = {}
            fam = family_audience(win, [lose])     # keep the dropped row's kids/family signal
            if fam:
                upd["audience"] = fam
            u = merged_key_url(win, lose, gen)     # the dropped row's event page beats a listing link
            if u != win.url:
                upd["url"] = u
            best[k] = win.model_copy(update=upd) if upd else win
        for k, e in best.items():
            prev = _conn.execute("SELECT source, event_json FROM events WHERE city=? AND event_key=?",
                                 (city, k)).fetchone()
            if prev is not None and prev["source"] not in replace_sources and prev["source"] != e.source:
                try:                          # kept row (source not recrawled) outranks this one
                    if _key_rank(Event(**json.loads(prev["event_json"]))) < _key_rank(e):
                        continue
                except Exception:
                    pass
            fp = e.fingerprint()
            _conn.execute(
                "INSERT OR REPLACE INTO events(city,event_key,fingerprint,source,event_json,tags,first_seen,"
                "extracted_at,crawl_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (city, k, fp, e.source, e.model_dump_json(),
                 json.dumps(tags_by_source.get(e.source, [])), old.get(fp, now), now, crawl_id),
            )
    pruned = prune_past(city, today)
    if stats is not None:
        stats["pruned"] = pruned
    with _conn:
        total = _conn.execute("SELECT COUNT(*) FROM events WHERE city=?", (city,)).fetchone()[0]
        _conn.execute("INSERT INTO crawls(crawl_id,city,crawled_at,n_events,oldest_fetched_at) VALUES(?,?,?,?,?)",
                      (crawl_id, city, now, total, oldest_fetched_at))
        cut = (datetime.now(timezone.utc) - timedelta(days=CRAWL_RETENTION_DAYS)).isoformat()
        _conn.execute("DELETE FROM crawls WHERE crawled_at < ?", (cut,))
    return crawl_id


MEDIA_SUFFIX = " (media)"


def replace_media(city: str, events: list[Event], today: date | None = None) -> int:
    """Idempotently store media-lead rows (source '<outlet> (media)'): all previous media rows of the
    city are deleted, venue/crawled rows and the `crawls` freshness record are never touched.
    Keys are namespaced by source ('m' + hash) because a matched lead copies its canonical row's
    title/venue/date and would otherwise overwrite it. Returns rows written."""
    import hashlib
    init_db()
    now = _now()
    old = {}
    for r in _conn.execute("SELECT fingerprint, first_seen FROM events WHERE city=?", (city,)):
        if r["fingerprint"] not in old or r["first_seen"] < old[r["fingerprint"]]:
            old[r["fingerprint"]] = r["first_seen"]
    n = 0
    with _conn:
        _conn.execute("DELETE FROM events WHERE city=? AND source LIKE ?", (city, "%" + MEDIA_SUFFIX))
        for e in events:
            k = "m" + hashlib.sha1(f"{e.source}|{e.event_key()}".encode()).hexdigest()[:15]
            fp = e.fingerprint()
            cur = _conn.execute(
                "INSERT OR REPLACE INTO events(city,event_key,fingerprint,source,event_json,tags,first_seen,"
                "extracted_at,crawl_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (city, k, fp, e.source, e.model_dump_json(), json.dumps(["family", "media"]),
                 old.get(fp, now), now, "media"))
            n += cur.rowcount
    prune_past(city, today)
    return n


def source_counts(city: str) -> dict[str, int]:
    """{source: stored rows} for the city (live eval's fallback previous count)."""
    init_db()
    return {r[0]: r[1] for r in _conn.execute(
        "SELECT source, COUNT(*) FROM events WHERE city=? GROUP BY source", (city,))}


def _switched_off_venues() -> set[str]:
    """Names of venues marked `disabled` or `skip` in any sites file."""
    try:
        from . import config
        return {v.name for v in config.all_venues() if getattr(v, "disabled", False) or getattr(v, "skip", False)}
    except Exception:
        return set()


def load_events(city: str) -> Loaded:
    init_db()
    rows = _conn.execute(
        "SELECT fingerprint, source, event_json, tags, first_seen, crawl_id FROM events WHERE city=?", (city,)
    ).fetchall()
    off = _switched_off_venues()
    events, tags, first, bad, cids = [], {}, {}, 0, []
    for r in rows:
        if r["source"] in off:   # disabled/skip venue: its last rows are frozen, never refreshed
            continue
        try:
            e = Event(**json.loads(r["event_json"]))
        except Exception:
            bad += 1
            continue
        if is_banned_url(e.url):
            continue
        events.append(e)
        cids.append(r["crawl_id"])
        tags[r["source"]] = set(json.loads(r["tags"] or "[]"))
        fp = r["fingerprint"]
        if fp not in first or r["first_seen"] < first[fp]:
            first[fp] = r["first_seen"]
    if bad:
        print(f"WARNING: {bad} undecodable {city} event rows skipped")
    c = _conn.execute(
        "SELECT crawl_id, crawled_at, n_events, oldest_fetched_at FROM crawls WHERE city=? ORDER BY crawled_at DESC LIMIT 1",
        (city,)).fetchone()
    at = datetime.fromisoformat(c["crawled_at"]) if c else None
    of = None
    if c and c["oldest_fetched_at"]:
        try:
            of = datetime.fromisoformat(c["oldest_fetched_at"])
            if of.tzinfo is None:
                of = of.replace(tzinfo=timezone.utc)
        except ValueError:
            of = None
    return Loaded(events, tags, first, at, c["n_events"] if c else 0, bad, of, cids, c["crawl_id"] if c else None)


def age_days(at: datetime | None) -> float | None:
    if at is None:
        return None
    return (datetime.now(timezone.utc) - at).total_seconds() / 86400


def purge_banned(city: str | None = None) -> int:
    """Delete rows whose event url host is banned (eventbrite.*). Returns rows deleted."""
    init_db()
    rows = _conn.execute("SELECT city, event_key, event_json FROM events" + (" WHERE city=?" if city else ""),
                         (city,) if city else ()).fetchall()
    n = 0
    with _conn:
        for r in rows:
            try:
                url = json.loads(r["event_json"]).get("url")
            except Exception:
                continue
            if is_banned_url(url):
                _conn.execute("DELETE FROM events WHERE city=? AND event_key=?", (r["city"], r["event_key"]))
                n += 1
    return n
