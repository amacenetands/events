"""Venue health: provisional issue guess from fetch observations, recheck dates, triage sections.

Pure functions (no I/O, no network); `scripts/validate_venues.py --triage` feeds them.
The `health:` block itself is `config.Health`; a human/agent confirms the issue, this only guesses.

Symptom comparison is coarse: an observed symptom matches `health.symptom` when both fall in the
same group: fetch_fail = {blocked, error}, no_yield = {empty, zero_events}, disabled = {disabled}.
`stale` (old fetch, still has events) is not a recordable symptom: it matches any recorded
active symptom (health.symptom != disabled), and is NEW when there is no health block.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Optional

from .config import Health
from .fetch.types import is_blocked_page

RECHECK_DAYS = {"wontfix": 180, "open": 30, "seasonal": 90, "watch": 30}
THIN_TEXT = 800           # visible chars below which a fetched page is a JS shell
FULL_TEXT = 2000          # visible chars from which 0 events points at extraction, not the page
FAILED = ("blocked", "error", "empty")      # fetch statuses whose stored html is an OLD good body
PROBE_FIXABLE = ("bot_wall", "http_403", "conn_error", "dead_site")   # a clean probe says these are gone

GROUP = {"blocked": "fetch_fail", "error": "fetch_fail", "empty": "no_yield", "zero_events": "no_yield",
         "disabled": "disabled"}

# wall wording in a fetch note only (page markers go through is_blocked_page, which is text-length
# guarded so hcaptcha/recaptcha script embeds on real pages do not count)
_NOTE_WALL = re.compile(r"bot wall|cf-chl|just a moment|incapsula|ddos-guard|captcha", re.I)
_CONN = re.compile(r"ssl|tls|certificate|connecterror|connecttimeout|remoteprotocol|readerror|timeout|"
                   r"timed out|name or service|nodename|getaddrinfo|connection (?:refused|reset)|"
                   r"HTTP 5\d\d", re.I)
_NOTE_CHARS = re.compile(r"(\d+) visible chars")


def due_date(h: Health) -> date:
    return h.recheck or h.checked + timedelta(days=RECHECK_DAYS[h.verdict])


def is_due(h: Health, today: date) -> bool:
    return due_date(h) <= today


def provisional_issue(*, status: Optional[str], http_code: Optional[int] = None, note: str = "",
                      html: str = "", text_len: Optional[int] = None, has_adapter: bool = False,
                      adapter_rows: int = 0, n_events: int = 0) -> str:
    """Best-guess `health.issue` for a venue that is failing or yields 0 events.
    For blocked/error/empty fetches `html` is ignored (the store keeps the previous good body):
    only status / note / http_code count."""
    note = note or ""
    if status in FAILED:
        html = ""
    if status == "blocked" or (status in ("error", "empty") and _NOTE_WALL.search(note)) \
            or (html and is_blocked_page(html)):
        return "bot_wall"
    if http_code in (401, 403, 429) or re.search(r"HTTP (?:401|403|429)", note):
        return "http_403"
    if status == "error" and (_CONN.search(note) or (http_code or 0) >= 500):
        return "conn_error"
    if status in ("ok", "not_modified", "empty", "api", None) and n_events == 0:
        if has_adapter and adapter_rows == 0 and status in ("ok", "not_modified"):
            return "adapter_broken"
        tl = text_len
        if tl is None:
            m = _NOTE_CHARS.search(note) if status == "empty" else None
            tl = int(m.group(1)) if m else len(html)
        if tl < THIN_TEXT:
            return "js_rendered"
        if tl >= FULL_TEXT:
            return "llm_zero"
    return "other"


def symptom_matches(observed: str, health: Health) -> bool:
    if observed == "stale":
        return health.symptom != "disabled"
    return GROUP.get(observed) == GROUP.get(health.symptom)


def triage_section(symptom: str, health: Optional[Health], today: date, *,
                   probe_ok: Optional[bool] = None) -> str:
    """NEW | FIXED? | RECHECK | KNOWN | '' (healthy, nothing to say).
    `symptom`: observed bucket (blocked|error|empty|zero_events|stale|disabled|ok). For a
    disabled venue (symptom 'disabled') `probe_ok` is the plain-GET probe result, None = not probed;
    a clean probe is FIXED? only when there is no health or its issue is one a probe can clear
    (PROBE_FIXABLE) — thin/JS/no-dates pages load fine without yielding events."""
    if symptom == "disabled" and probe_ok and (health is None or health.issue in PROBE_FIXABLE):
        return "FIXED?"
    if symptom == "ok":
        return "FIXED?" if health else ""
    if health is None:
        return "NEW"
    if not symptom_matches(symptom, health):
        return "NEW"
    return "RECHECK" if is_due(health, today) else "KNOWN"
