"""
SQLite persistence engine — single shared WAL connection.
Replaces: seen_events.json, exhibition_cache.json, parse_cache.json,
          download_meta.json, downloads/, extractions/
"""
import sqlite3
import hashlib
from pathlib import Path
from datetime import datetime, timezone

CACHE_DIR = Path(__file__).parent.parent / "cache"
DB_PATH = CACHE_DIR / "memory.db"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _url_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:24]


# one shared connection, WAL, dict rows
CACHE_DIR.mkdir(exist_ok=True)
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute("PRAGMA busy_timeout=30000")

_SCHEMA = """
-- STORE 1: raw scrapes (html as TEXT — single source of truth, no orphan files)
CREATE TABLE IF NOT EXISTS scrapes (
    url_key      TEXT PRIMARY KEY,
    url          TEXT NOT NULL,
    site_name    TEXT NOT NULL,
    html         TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    fetched_at   TEXT NOT NULL
);
-- STORE 2: parsed LLM results (merges old parse_cache.json + extractions/*.json)
CREATE TABLE IF NOT EXISTS extractions (
    site_name    TEXT,
    model        TEXT NOT NULL DEFAULT 'haiku',
    content_hash TEXT,
    events_json  TEXT NOT NULL,
    extracted_at TEXT NOT NULL,
    event_count  INTEGER NOT NULL,
    PRIMARY KEY (site_name, model)
);
-- TAG: per-event state (seen history + exhibition retention w/ payload)
CREATE TABLE IF NOT EXISTS event_state (
    fingerprint  TEXT PRIMARY KEY,
    seen_date    TEXT,
    cached_until TEXT,
    source       TEXT,
    event_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_seen  ON event_state(seen_date);
CREATE INDEX IF NOT EXISTS idx_until ON event_state(cached_until);
"""
_conn.executescript(_SCHEMA)

# Migration: if extractions has no 'model' column, rename+recreate with provenance.
# Atomic: one explicit transaction (DDL is transactional in SQLite); rolls back on
# any error so a half-migrated schema can't lose rows. Idempotent (guarded by cols).
def _migrate_extractions() -> None:
    cols = [r[1] for r in _conn.execute("PRAGMA table_info(extractions)").fetchall()]
    if not cols or "model" in cols:
        return
    print("[migrate] extractions → (site_name,model)")
    prev = _conn.isolation_level
    _conn.isolation_level = None          # manual transaction control
    try:
        _conn.execute("BEGIN IMMEDIATE")
        _conn.execute("DROP TABLE IF EXISTS extractions_old")
        _conn.execute("ALTER TABLE extractions RENAME TO extractions_old")
        _conn.execute("""
            CREATE TABLE extractions (
                site_name    TEXT,
                model        TEXT NOT NULL DEFAULT 'haiku',
                content_hash TEXT,
                events_json  TEXT NOT NULL,
                extracted_at TEXT NOT NULL,
                event_count  INTEGER NOT NULL,
                PRIMARY KEY (site_name, model)
            )""")
        _conn.execute("""
            INSERT INTO extractions(site_name,model,content_hash,events_json,extracted_at,event_count)
                SELECT site_name,'haiku',content_hash,events_json,extracted_at,event_count
                FROM extractions_old""")
        _conn.execute("DROP TABLE extractions_old")
        _conn.execute("COMMIT")
    except Exception:
        try:
            _conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        _conn.isolation_level = prev


try:
    _migrate_extractions()
except Exception as _mig_exc:
    print(f"[migrate] extractions migration skipped (rolled back): {_mig_exc}")


# ── scrape fetch status (pipeline v3 fetch layer) ─────────────────────────────
# Additive columns on `scrapes`: last fetch outcome per URL + HTTP validators.
# `html`/`fetched_at` only ever move on a good fetch (ok / not_modified); a wall or
# error only updates status/status_at/note. A URL with no good scrape yet gets a
# placeholder row (html='', fetched_at=SCRAPE_EPOCH) so its status is still reported.
SCRAPE_STATUS_COLS = ("status", "status_at", "etag", "last_modified", "final_url", "note")
# Health observations: when the current failure run began, how many fetches failed in a row, last HTTP code.
SCRAPE_OBS_COLS = {"first_failed_at": "TEXT", "fail_streak": "INTEGER", "http_code": "INTEGER"}
SCRAPE_EPOCH = "1970-01-01T00:00:00+00:00"
FAIL_STATUSES = ("blocked", "error", "empty")


def _migrate_scrapes(conn: sqlite3.Connection | None = None) -> None:
    conn = conn or _conn
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scrapes)").fetchall()}
    with conn:
        for c in SCRAPE_STATUS_COLS:
            if c not in cols:
                conn.execute(f"ALTER TABLE scrapes ADD COLUMN {c} TEXT")
        for c, t in SCRAPE_OBS_COLS.items():
            if c not in cols:
                conn.execute(f"ALTER TABLE scrapes ADD COLUMN {c} {t}")


try:
    _migrate_scrapes()
except Exception as _mig_exc:
    print(f"[migrate] scrapes status columns skipped: {_mig_exc}")


def get_scrape(url: str) -> dict | None:
    """Stored scrape row for url (html may be '' for a never-good placeholder)."""
    row = _conn.execute("SELECT * FROM scrapes WHERE url_key=?", (_url_key(url),)).fetchone()
    return dict(row) if row else None


def _with_migration(fn):
    """Retry once after (re)running _migrate_scrapes when the status columns are missing
    (e.g. the import-time migration lost a lock race)."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except sqlite3.OperationalError:
            _migrate_scrapes()
            return fn(*a, **kw)
    return wrapper


@_with_migration
def save_scrape(url: str, site_name: str, html: str, *, status: str = "ok",
                etag: str | None = None, last_modified: str | None = None,
                final_url: str | None = None, note: str = "", http_code: int | None = None) -> None:
    """Store a good body (+validators, status). Only call for a good fetch (resets the fail streak)."""
    now = _now()
    content_hash = hashlib.sha256(html.encode()).hexdigest()[:16]
    with _conn:
        _conn.execute(
            """INSERT OR REPLACE INTO scrapes(url_key, url, site_name, html, content_hash, fetched_at,
                   status, status_at, etag, last_modified, final_url, note,
                   first_failed_at, fail_streak, http_code)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,0,?)""",
            (_url_key(url), url, site_name, html, content_hash, now,
             status, now, etag, last_modified, final_url, note, http_code),
        )


@_with_migration
def record_scrape_status(url: str, site_name: str, status: str, note: str = "", *,
                         revalidated: bool = False, etag: str | None = None,
                         last_modified: str | None = None, final_url: str | None = None,
                         http_code: int | None = None) -> None:
    """Record a fetch outcome without touching the stored body. `revalidated` (a 304)
    also refreshes fetched_at and the validators the server sent. blocked/error/empty
    extend the fail streak (first_failed_at = start of the run); anything else resets it."""
    now = _now()
    key = _url_key(url)
    failed = status in FAIL_STATUSES
    with _conn:
        if _conn.execute("SELECT 1 FROM scrapes WHERE url_key=?", (key,)).fetchone() is None:
            _conn.execute(
                """INSERT INTO scrapes(url_key, url, site_name, html, content_hash, fetched_at,
                       status, status_at, final_url, note, first_failed_at, fail_streak, http_code)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (key, url, site_name, "", "", SCRAPE_EPOCH, status, now, final_url, note,
                 now if failed else None, int(failed), http_code),
            )
            return
        _conn.execute(
            """UPDATE scrapes SET status=?, status_at=?, note=?, site_name=?,
                   final_url=COALESCE(?, final_url) WHERE url_key=?""",
            (status, now, note, site_name, final_url, key),
        )
        _conn.execute(
            """UPDATE scrapes SET http_code=?,
                   fail_streak=CASE WHEN ? THEN COALESCE(fail_streak, 0) + 1 ELSE 0 END,
                   first_failed_at=CASE WHEN ? THEN COALESCE(first_failed_at, ?) ELSE NULL END
               WHERE url_key=?""",
            (http_code, failed, failed, now, key),
        )
        if revalidated:
            _conn.execute(
                """UPDATE scrapes SET fetched_at=?, etag=COALESCE(?, etag),
                       last_modified=COALESCE(?, last_modified), final_url=COALESCE(?, final_url)
                   WHERE url_key=?""",
                (now, etag, last_modified, final_url, key),
            )


def scrape_status_rows(site_names: list[str]) -> list[dict]:
    """Last fetch status per site_name (latest status_at if a name has several URLs)."""
    names = list(dict.fromkeys(site_names))
    if not names:
        return []
    q = ",".join("?" * len(names))
    rows = _conn.execute(
        f"""SELECT site_name, url, status, status_at, note, fetched_at, etag, last_modified,
                   final_url, first_failed_at, fail_streak, http_code, length(html) AS html_len
            FROM scrapes WHERE site_name IN ({q})
            ORDER BY COALESCE(status_at, fetched_at) DESC""", names,
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        if not d["html_len"]:
            d["fetched_at"] = None          # placeholder row: never had a good scrape
        out.setdefault(r["site_name"], d)
    return [out[n] for n in names if n in out]


# ── per-segment LLM extractions (pipeline v4 §2.3) ────────────────────────────
# Rows in `extractions` keyed site_name = "<venue>#seg:<key>", content_hash = <key> (hash of
# the segment text + prompt/logic versions + venue header): an unchanged card is re-used across
# crawls, whatever else changed on the page. `segment_cache_prune` drops a venue's rows that
# were not re-used for `days`.
SEG_SEP = "#seg:"


def segment_row_name(venue: str, key: str) -> str:
    return f"{venue}{SEG_SEP}{key}"


def segment_cache_get(venue: str, keys: list[str], prefer: str | None = None,
                      trusted_empty: tuple[str, ...] = ("haiku", "claude", "deepseek", "claude-api")
                      ) -> dict[str, tuple[list[dict], str]]:
    """{key: (event dicts, model)} for the cached segments among `keys` (content hash must match).
    A non-empty row beats an empty one; `prefer` model first; an empty from an untrusted (weak)
    model is not a hit."""
    import json
    keys = list(dict.fromkeys(keys))
    out: dict[str, tuple[list[dict], str]] = {}
    for i in range(0, len(keys), 400):
        part = keys[i:i + 400]
        names = [segment_row_name(venue, k) for k in part]
        q = ",".join("?" * len(names))
        rows = _conn.execute(f"SELECT site_name, model, content_hash, events_json FROM extractions "
                             f"WHERE site_name IN ({q})", names).fetchall()
        for r in sorted(rows, key=lambda r: 0 if r["model"] == prefer else 1):
            key = r["site_name"].rsplit(SEG_SEP, 1)[1]
            if r["content_hash"] != key:
                continue
            try:
                evs = json.loads(r["events_json"])
            except ValueError:
                continue
            if not isinstance(evs, list) or (not evs and r["model"] not in trusted_empty):
                continue
            if key not in out or (evs and not out[key][0]):
                out[key] = (evs, r["model"])
    return out


def segment_cache_put(venue: str, results: dict[str, list[dict]], model: str) -> None:
    """Store one LLM result per segment key (empties too: a card with no event)."""
    import json
    now = _now()
    with _conn:
        _conn.executemany(
            """INSERT OR REPLACE INTO extractions(site_name, model, content_hash, events_json, extracted_at, event_count)
               VALUES(?,?,?,?,?,?)""",
            [(segment_row_name(venue, k), model, k, json.dumps(v), now, len(v)) for k, v in results.items()])


def segment_cache_touch(venue: str, keys: list[str]) -> None:
    """Mark re-used segment rows as fresh (extracted_at = now) so pruning keeps them."""
    if not keys:
        return
    now = _now()
    with _conn:
        _conn.executemany("UPDATE extractions SET extracted_at=? WHERE site_name=?",
                          [(now, segment_row_name(venue, k)) for k in dict.fromkeys(keys)])


def segment_cache_prune(venue: str, days: int = 30) -> int:
    """Delete this venue's segment rows not written or re-used in the last `days`."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    like = venue.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + SEG_SEP + "%"
    with _conn:
        cur = _conn.execute("DELETE FROM extractions WHERE site_name LIKE ? ESCAPE '\\' AND extracted_at < ?",
                            (like, cutoff))
    return cur.rowcount
