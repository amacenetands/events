"""Real-Chrome fetcher for venues whose bot walls block the headless modes (`fetch: {mode: chrome}`).

A real, headful Google Chrome with a persistent profile (so a person can pass a challenge once and the
cookies stay), driven over CDP. No captcha solving, no evasion tricks (real Chrome also blocks in
headless mode on these walls, so headful it is). If a page is still a wall we wait up to
EVENTS_CHROME_CHALLENGE_WAIT s for it to clear (JS challenges often auto-pass; the user may click),
then re-read it.

Launch (default, EVENTS_CHROME_WINDOW=offscreen): macOS `open -g -n -a "Google Chrome" --args
--remote-debugging-port=<free port> --user-data-dir=<profile> --window-position=-32000,-32000 ...`
then `connect_over_cdp`. The window is off-screen (invisible); Chrome may still grab focus briefly
when it starts / opens tabs (macOS activates it; `open -g` does not prevent that). We own the process:
`close_chrome()` quits only the Chrome we started (by pid, and only if its command line still uses our
profile dir). A leftover Chrome from a crash on the same profile is reused through its
DevToolsActivePort file; a Chrome on that profile without a debug port is reported as an error.
On a closed browser (TargetClosedError) we relaunch once and retry the fetch.

Env:
  EVENTS_CHROME=0                 disable (unattended runs; also `main.py crawl --no-chrome`):
                                  returns ERROR with no network, so the cached fallback body applies
  EVENTS_CHROME_WINDOW=offscreen|visible   offscreen (default) or a normal on-screen window (use when
                                  a person must pass a challenge once)
  EVENTS_CHROME_PAGES=N           concurrent pages in the one shared context (default 4; never 2 on one host)
  EVENTS_CHROME_PROFILE=<dir>     profile dir (default ~/.cache/london_events/chrome-profile; never
                                  the user's main profile)
  EVENTS_CHROME_CDP=<url>         attach to an already-running Chrome (http://127.0.0.1:9222) instead
                                  of launching; we only close pages we opened, never the browser
  EVENTS_CHROME_CHALLENGE_WAIT=N  s to wait for a bot wall to clear (default 20)
  EVENTS_CHROME_LIGHT=0/1         global default for light mode (ON unless =0) (a venue's `fetch.light` true/false wins)
  EVENTS_CHROME_SETTLE=adaptive|fixed   global default settle (adaptive unless =fixed); a venue's `fetch.settle` wins

Settle: adaptive (default) polls every 0.3 s (scrolling to the bottom on the 1st and 3rd poll) until text length, link
count and page height are unchanged for 1 s with no script/xhr/fetch/document request in flight
(min 0.5 s, max NETWORKIDLE_CAP + DEFAULT_SETTLE). `fixed` = the legacy browser.render flow (capped
networkidle + fixed 3 s). A venue `fetch.delay` or `fetch.settle: fixed` forces the fixed flow.

Light mode (per page, `page.route`; nothing context-wide, so a venue can opt out and the profile /
cookies / other pages are untouched): aborts only resource types image, media, font, ping. NEVER
document, xhr, fetch, script, stylesheet, websocket: listings load through them and bot walls
(Imperva, Cloudflare) need their scripts. We do not use `--blink-settings=imagesEnabled=false`
(global to the shared context) and do not block analytics hosts by name.

One shared browser/context per process / event loop (lazy; `close_chrome()` at shutdown). Pages run
EVENTS_CHROME_PAGES at a time; fetches to one host are strictly serialized (fetch_all's HostThrottle
only spaces starts). Patchright is imported lazily; every failure is an ERROR FetchResult.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .browser import (DEFAULT_SETTLE, NETWORKIDLE_CAP, WAIT_FOR_CAP, _REMOVE_JS, classify_rendered, render)
from .types import FetchResult, FetchStatus, is_blocked_page

DEFAULT_PROFILE = "~/.cache/london_events/chrome-profile"
DEFAULT_CHALLENGE_WAIT = 20.0
DEFAULT_PAGES = 4
POLL = 2.0                      # s between wall re-checks
LIGHT_BLOCK_TYPES = frozenset({"image", "media", "font", "ping"})
DEFAULT_LIGHT = True            # global default when neither the venue nor EVENTS_CHROME_LIGHT says
DEFAULT_SETTLE_MODE = "adaptive"
SETTLE_POLL, SETTLE_STABLE, SETTLE_MIN = 0.3, 1.0, 0.5
SCROLL_AT = (0, 2)              # probe iterations that scroll to the bottom (lazy listings; no endless infinite scroll)
SETTLE_MAX = NETWORKIDLE_CAP + DEFAULT_SETTLE
CHROME_APP = "Google Chrome"
LAUNCH_WAIT = 30.0              # s for the debug port to answer after launch
QUIT_WAIT = 6.0                 # s for a SIGTERMed Chrome to exit before SIGKILL
_NET_TYPES = frozenset({"document", "xhr", "fetch", "script"})

# Per-event-loop state (see browser.py): dropped when a new loop shows up.
_pw = None
_browser: Any = None
_ctx: Any = None
_cdp = False                    # _ctx belongs to the user's Chrome (attached over CDP)
_proc_pid: int | None = None    # main pid of the Chrome WE launched / adopted (None when attached)
_gen = 0                        # bumped on every (re)launch teardown; stale failures don't relaunch twice
_opened: set = set()            # pages we opened (closed on shutdown, CDP included)
_host_locks: dict[str, asyncio.Lock] = {}
_lock: asyncio.Lock | None = None
_slot: asyncio.Semaphore | None = None
_loop: asyncio.AbstractEventLoop | None = None


def chrome_enabled() -> bool:
    return os.environ.get("EVENTS_CHROME", "1").strip() != "0"


def profile_dir() -> Path:
    return Path(os.environ.get("EVENTS_CHROME_PROFILE") or DEFAULT_PROFILE).expanduser()


def window_mode() -> str:
    return "visible" if os.environ.get("EVENTS_CHROME_WINDOW", "").strip().lower() == "visible" else "offscreen"


def max_pages() -> int:
    try:
        return max(1, int(os.environ.get("EVENTS_CHROME_PAGES", DEFAULT_PAGES)))
    except ValueError:
        return DEFAULT_PAGES


def settle_mode(settle: str | None = None) -> str:
    """venue `fetch.settle` wins; None -> EVENTS_CHROME_SETTLE; else DEFAULT_SETTLE_MODE."""
    if settle in ("fixed", "adaptive"):
        return settle
    env = os.environ.get("EVENTS_CHROME_SETTLE", "").strip().lower()
    return env if env in ("fixed", "adaptive") else DEFAULT_SETTLE_MODE


def _challenge_wait() -> float:
    try:
        return max(0.0, float(os.environ.get("EVENTS_CHROME_CHALLENGE_WAIT", DEFAULT_CHALLENGE_WAIT)))
    except ValueError:
        return DEFAULT_CHALLENGE_WAIT


def light_enabled(light: bool | None = None) -> bool:
    """venue `fetch.light` (True/False) wins; None -> EVENTS_CHROME_LIGHT=0/1; else DEFAULT_LIGHT."""
    if light is not None:
        return bool(light)
    env = os.environ.get("EVENTS_CHROME_LIGHT", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return DEFAULT_LIGHT


async def _light_route(route) -> None:
    """Abort heavy, non-structural resources; everything else passes untouched."""
    try:
        if route.request.resource_type in LIGHT_BLOCK_TYPES:
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass                    # request already gone (page closed / navigated away)


def _is_closed_error(e: BaseException) -> bool:
    return type(e).__name__ == "TargetClosedError" or "has been closed" in str(e).lower() \
        or "browser closed" in str(e).lower() or "connection closed" in str(e).lower()


# ── process management (the Chrome we launch via `open -g`) ──

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _ps() -> list[tuple[int, str]]:
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit():
            rows.append((int(pid), cmd))
    return rows


def _main_pids(prof: Path) -> list[int]:
    """Browser (non-helper) processes whose command line uses exactly this profile dir."""
    pat = re.compile(r"--user-data-dir=" + re.escape(str(prof)) + r"(\s|$)")
    return [pid for pid, cmd in _ps()
            if pat.search(cmd) and "--type=" not in cmd and "Google Chrome" in cmd]


def _pid_uses_profile(pid: int, prof: Path) -> bool:
    return pid in _main_pids(prof)


def _cdp_alive(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
        return True
    except Exception:
        return False


def _devtools_port(prof: Path) -> int | None:
    try:
        return int((prof / "DevToolsActivePort").read_text().split()[0])
    except Exception:
        return None


def _chrome_args(prof: Path, port: int, mode: str) -> list[str]:
    args = [f"--remote-debugging-port={port}", f"--user-data-dir={prof}",
            "--no-first-run", "--no-default-browser-check"]
    if mode == "offscreen":
        args += ["--window-position=-32000,-32000", "--window-size=1280,900"]
    return args


def _launch_cmd(prof: Path, port: int, mode: str) -> list[str]:
    """macOS `open`: -g (don't bring to foreground) for offscreen, -n (own instance for our profile)."""
    cmd = ["open"] + (["-g"] if mode == "offscreen" else []) + ["-n", "-a", CHROME_APP, "--args"]
    return cmd + _chrome_args(prof, port, mode) + ["about:blank"]


async def _launch_chrome(prof: Path, mode: str) -> tuple[int, int | None]:
    """Start (or adopt a leftover) Chrome on `prof`; returns (debug port, main pid)."""
    prof.mkdir(parents=True, exist_ok=True)
    for pid in _main_pids(prof):                        # leftover from a crash / earlier run
        port = _devtools_port(prof)
        if port and await asyncio.to_thread(_cdp_alive, port):
            return port, pid
        raise RuntimeError(f"a Chrome (pid {pid}) is already running on profile {prof} without a "
                           f"reachable debug port; quit it (or set EVENTS_CHROME_PROFILE / EVENTS_CHROME_CDP)")
    try:
        (prof / "DevToolsActivePort").unlink()          # stale from a dead Chrome
    except OSError:
        pass
    port = _free_port()
    r = await asyncio.to_thread(subprocess.run, _launch_cmd(prof, port, mode), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"open Chrome failed: {(r.stderr or r.stdout).strip()[:200]}")
    deadline = time.monotonic() + LAUNCH_WAIT
    while time.monotonic() < deadline:
        if await asyncio.to_thread(_cdp_alive, port):
            pids = _main_pids(prof)
            return port, (pids[0] if pids else None)
        await asyncio.sleep(0.3)
    raise RuntimeError(f"Chrome did not open its debug port within {LAUNCH_WAIT:g}s "
                       f"(profile locked by another Chrome?)")


async def _quit_chrome(pid: int | None, prof: Path) -> None:
    """SIGTERM then SIGKILL OUR Chrome only: the pid must still be a main Chrome on our profile dir."""
    if pid is None or not _pid_uses_profile(pid, prof):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + QUIT_WAIT
    while time.monotonic() < deadline:
        if not _pid_uses_profile(pid, prof):
            return
        await asyncio.sleep(0.2)
    if _pid_uses_profile(pid, prof):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# ── shared state ──

def _ensure_state() -> None:
    global _pw, _browser, _ctx, _cdp, _proc_pid, _lock, _slot, _loop
    loop = asyncio.get_running_loop()
    if _loop is not loop:
        _pw, _browser, _ctx, _cdp, _proc_pid, _loop = None, None, None, False, None, loop   # dead loop
        _opened.clear()
        _host_locks.clear()
        _lock, _slot = asyncio.Lock(), asyncio.Semaphore(max_pages())


async def _get_context() -> tuple[Any, int]:
    """(shared context, generation). Launches / attaches lazily."""
    global _pw, _browser, _ctx, _cdp, _proc_pid
    _ensure_state()
    assert _lock is not None
    async with _lock:
        if _ctx is not None:
            return _ctx, _gen
        from patchright.async_api import async_playwright  # lazy: optional dependency
        if _pw is None:
            _pw = await async_playwright().start()
        cdp = os.environ.get("EVENTS_CHROME_CDP", "").strip()
        if cdp:
            browser = await _pw.chromium.connect_over_cdp(cdp)
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            _cdp, _proc_pid = True, None
        else:
            port, pid = await _launch_chrome(profile_dir(), window_mode())
            try:
                browser = await _pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            except Exception:
                await _quit_chrome(pid, profile_dir())
                raise
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            _cdp, _proc_pid = False, pid
        _browser, _ctx = browser, ctx
        return ctx, _gen


async def _teardown() -> None:
    """Drop the context; quit the Chrome we own (never an attached one). Caller holds _lock."""
    global _browser, _ctx, _proc_pid, _gen
    b, pid, own = _browser, _proc_pid, not _cdp
    _browser, _ctx, _proc_pid = None, None, None
    _gen += 1
    _opened.clear()
    if b is not None and own:
        try:
            await asyncio.wait_for(b.close(), 5)
        except Exception:
            pass
    if own:
        await _quit_chrome(pid, profile_dir())


async def _invalidate(gen: int) -> None:
    """The browser died under `gen`: tear it down once so the next _get_context relaunches."""
    _ensure_state()
    assert _lock is not None
    async with _lock:
        if gen == _gen and _ctx is not None:
            await _teardown()


async def close_chrome() -> None:
    """Close pages, quit the Chrome we launched, stop the driver (idempotent). Attached (CDP) Chrome stays open."""
    global _pw, _browser, _ctx, _cdp, _proc_pid, _lock, _slot, _loop
    if _loop is not None and _loop is asyncio.get_running_loop():
        for pg in list(_opened):
            try:
                await pg.close()
            except Exception:
                pass
        if _ctx is not None:
            if _lock is not None:
                async with _lock:
                    await _teardown()
            else:
                await _teardown()
        if _pw is not None:
            try:
                await _pw.stop()
            except Exception:
                pass
    _opened.clear()
    _host_locks.clear()
    _pw, _browser, _ctx, _cdp, _proc_pid, _lock, _slot, _loop = None, None, None, False, None, None, None, None


# ── rendering ──

_PROBE_JS = """(scroll) => { const b = document.body;
  if (b && scroll) window.scrollTo(0, b.scrollHeight);
  return b ? [b.innerText.length, document.links.length, b.scrollHeight] : [0, 0, 0]; }"""


async def _render_adaptive(page, url: str, *, wait_for: str | None, remove_selectors: list[str],
                           timeout: float) -> tuple[str, int | None, str, str]:
    """goto -> optional selector -> poll (scroll to bottom + text/link/height signature) until stable
    for SETTLE_STABLE s with nothing in flight -> remove selectors -> content."""
    notes: list[str] = []
    inflight: set = set()

    def _start(req):
        if req.resource_type in _NET_TYPES:
            inflight.add(req)

    def _end(req):
        inflight.discard(req)

    page.on("request", _start)
    page.on("requestfinished", _end)
    page.on("requestfailed", _end)
    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
    code = resp.status if resp is not None else None
    if wait_for:
        try:
            await page.wait_for_selector(wait_for, timeout=min(WAIT_FOR_CAP, timeout) * 1000)
        except Exception:
            notes.append(f"wait_for {wait_for!r} timed out")
    t0 = time.monotonic()
    last, since, n = None, t0, 0
    while True:
        try:
            sig = tuple(await page.evaluate(_PROBE_JS, n in SCROLL_AT))   # scroll twice, like the fixed flow
        except Exception:
            sig = None                                  # mid-navigation: treat as changing
        now = time.monotonic()
        if sig != last or inflight:
            last, since = sig, now
        if (now - t0 >= SETTLE_MIN and now - since >= SETTLE_STABLE) or now - t0 >= SETTLE_MAX:
            if now - since < SETTLE_STABLE:
                notes.append("settle cap hit")
            break
        n += 1
        await asyncio.sleep(SETTLE_POLL)
    if remove_selectors:
        try:
            n = await page.evaluate(_REMOVE_JS, list(remove_selectors))
            notes.append(f"removed {n} nodes")
        except Exception as e:
            notes.append(f"remove_selectors failed: {type(e).__name__}")
    html = await page.content()
    return html, code, page.url, "; ".join(notes)


async def _await_clear(page, wait: float) -> tuple[str, bool]:
    """Poll until the page is no longer a bot wall (max `wait` s). Returns (html, cleared)."""
    deadline = time.monotonic() + wait
    html = await page.content()
    while is_blocked_page(html) and time.monotonic() < deadline:
        await asyncio.sleep(min(POLL, max(0.0, deadline - time.monotonic())))
        try:
            html = await page.content()
        except Exception:
            break
    return html, not is_blocked_page(html)


async def _fetch_once(ctx, url: str, *, wait_for, rm, delay, timeout, light, settle) -> FetchResult:
    page = None
    try:
        page = await ctx.new_page()
        _opened.add(page)
        if light_enabled(light):
            await page.route("**/*", _light_route)
        cap = timeout + NETWORKIDLE_CAP + WAIT_FOR_CAP + 10
        if delay is None and settle_mode(settle) == "adaptive":
            coro = _render_adaptive(page, url, wait_for=wait_for, remove_selectors=rm, timeout=timeout)
        else:
            coro = render(page, url, wait_for=wait_for, remove_selectors=rm, delay=delay, timeout=timeout)
        html, code, final, note = await asyncio.wait_for(coro, timeout=cap)
        fr = classify_rendered(html, code, final, note, label="chrome")
        wait = _challenge_wait()
        if fr.status is FetchStatus.BLOCKED and wait > 0:
            html, cleared = await _await_clear(page, wait)
            if cleared:
                try:
                    await page.wait_for_load_state("networkidle", timeout=NETWORKIDLE_CAP * 1000)
                except Exception:
                    pass
                if rm:
                    try:
                        await page.evaluate(_REMOVE_JS, list(rm))
                    except Exception:
                        pass
                html = await page.content()
                note = f"{note}; challenge cleared" if note else "challenge cleared"
            else:
                note = f"{note}; wall persisted {wait:g}s" if note else f"wall persisted {wait:g}s"
            fr = classify_rendered(html, code, page.url, note, label="chrome")
        return fr
    finally:
        if page is not None:
            _opened.discard(page)
            try:
                await page.close()
            except Exception:
                pass


async def fetch_chrome(url: str, *, wait_for: str | None = None,
                       remove_selectors: list[str] | None = None, delay: float | None = None,
                       timeout: float = 60, light: bool | None = None,
                       settle: str | None = None) -> FetchResult:
    """Render url in real Chrome (persistent profile). Never raises.
    `light`: True/False forces light mode for this page, None = EVENTS_CHROME_LIGHT / DEFAULT_LIGHT.
    `settle`: "fixed"/"adaptive", None = EVENTS_CHROME_SETTLE / adaptive (a `delay` forces fixed).
    Up to EVENTS_CHROME_PAGES pages at once, never two on one host; a closed browser is relaunched once."""
    if not chrome_enabled():
        return FetchResult(FetchStatus.ERROR, url=url, note="chrome disabled (EVENTS_CHROME=0)")
    _ensure_state()
    assert _slot is not None
    host = (urlsplit(url).hostname or "").lower()
    hl = _host_locks.setdefault(host, asyncio.Lock())
    rm = remove_selectors or []
    async with hl:
        async with _slot:
            for attempt in (1, 2):
                try:
                    ctx, gen = await _get_context()
                except ImportError:
                    return FetchResult(FetchStatus.ERROR, url=url, note="chrome: patchright not installed")
                except Exception as e:
                    return FetchResult(FetchStatus.ERROR, url=url,
                                       note=f"chrome launch failed (is Google Chrome installed? profile locked "
                                            f"by another Chrome?): {type(e).__name__}: {e}"[:300])
                try:
                    return await _fetch_once(ctx, url, wait_for=wait_for, rm=rm, delay=delay,
                                             timeout=timeout, light=light, settle=settle)
                except Exception as e:
                    if _is_closed_error(e):                 # browser died / window closed: relaunch
                        await _invalidate(gen)
                        if attempt == 1:
                            continue
                    return FetchResult(FetchStatus.ERROR, url=url,
                                       note=f"chrome: {type(e).__name__}: {e}"[:300])
    return FetchResult(FetchStatus.ERROR, url=url, note="chrome: unreachable")
