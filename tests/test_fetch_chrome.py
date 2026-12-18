"""Real-Chrome fetcher (src/fetch/chrome.py) against a faked patchright layer — no browser."""
import asyncio
import sys
import time
import types
from pathlib import Path

import pytest

import src.fetch as F
import src.fetch.chrome as C
from src.config import FetchCfg, VenueConfig, from_legacy
from src.fetch import FetchStatus

FIX = Path(__file__).parent / "fixtures" / "fetch"
GOOD = (FIX / "sadlers_wells.html").read_text(encoding="utf-8")
WALL = (FIX / "southbank_cloudflare.html").read_text(encoding="utf-8")
URL = "https://v.example/on"


class TargetClosedError(Exception):
    pass


class FakePage:
    def __init__(self, htmls):
        self.htmls, self.url, self.closed, self.reads = list(htmls), URL, False, 0
        self.probe, self.handlers = (100, 5, 1000), []

    async def goto(self, url, **kw):
        return types.SimpleNamespace(status=200)

    async def route(self, pattern, handler):
        self.routed = handler

    async def wait_for_selector(self, *a, **kw):
        pass

    async def wait_for_load_state(self, *a, **kw):
        pass

    async def evaluate(self, js, *a, **kw):
        if "innerText" in js:
            return list(self.probe)
        return 0

    def on(self, ev, cb):
        self.handlers.append((ev, cb))

    async def content(self):
        self.reads += 1
        return self.htmls.pop(0) if len(self.htmls) > 1 else self.htmls[0]

    async def close(self):
        self.closed = True


class FakeCtx:
    def __init__(self, htmls):
        self.htmls, self.pages, self.closed, self.die = htmls, [], False, 0

    async def new_page(self):
        if self.die:
            self.die -= 1
            raise TargetClosedError("BrowserContext.new_page: Target page, context or browser has been closed")
        p = FakePage(self.htmls)
        self.pages.append(p)
        return p

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, ctx):
        self.contexts, self.closed = [ctx], False

    async def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, rec):
        self.rec = rec

    async def connect_over_cdp(self, url):
        self.rec.setdefault("cdp_urls", []).append(url)
        self.rec["cdp"] = url
        ctxs = self.rec.get("ctxs")
        ctx = (ctxs.pop(0) if len(ctxs) > 1 else ctxs[0]) if ctxs else self.rec["ctx"]
        self.rec["ctx"] = ctx
        self.rec["browser"] = FakeBrowser(ctx)
        return self.rec["browser"]


class FakePW:
    def __init__(self, rec):
        self.chromium, self.stopped = FakeChromium(rec), False
        rec["pw"] = self

    async def stop(self):
        self.stopped = True


@pytest.fixture
def rec(monkeypatch, tmp_path):
    r = {"ctx": FakeCtx([GOOD]), "launches": [], "quits": []}

    class _Starter:
        async def start(self):
            return FakePW(r)

    async def launch(prof, mode):
        if r.get("fail"):
            raise RuntimeError("open Chrome failed: Chromium distribution 'chrome' is not installed")
        r["launches"].append((prof, mode))
        return 9222 + len(r["launches"]) - 1, 4242 + len(r["launches"]) - 1

    async def quit_(pid, prof):
        r["quits"].append((pid, prof))

    mod = types.ModuleType("patchright.async_api")
    mod.async_playwright = lambda: _Starter()
    monkeypatch.setitem(sys.modules, "patchright", types.ModuleType("patchright"))
    monkeypatch.setitem(sys.modules, "patchright.async_api", mod)
    for k in ("EVENTS_CHROME", "EVENTS_CHROME_CDP", "EVENTS_CHROME_CHALLENGE_WAIT", "EVENTS_CHROME_WINDOW",
              "EVENTS_CHROME_PAGES", "EVENTS_CHROME_SETTLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("EVENTS_CHROME_PROFILE", str(tmp_path / "prof"))
    monkeypatch.setattr(C, "POLL", 0.01)
    monkeypatch.setattr(C, "_launch_chrome", launch)
    monkeypatch.setattr(C, "_quit_chrome", quit_)
    return r


def run(coro_fn):
    async def main():
        try:
            return await coro_fn()
        finally:
            await C.close_chrome()
    return asyncio.run(main())


def fetch(**kw):
    return run(lambda: C.fetch_chrome(URL, delay=0, **kw))


def test_offscreen_launch_flow(rec, tmp_path):
    fr = fetch()
    assert fr.status is FetchStatus.OK and fr.note.startswith("chrome HTTP 200")
    assert rec["launches"] == [(tmp_path / "prof", "offscreen")]
    assert rec["cdp"] == "http://127.0.0.1:9222"
    assert rec["quits"] == [(4242, tmp_path / "prof")]          # close_chrome quit the Chrome we launched
    assert rec["browser"].closed and rec["pw"].stopped and rec["ctx"].pages[0].closed


def test_visible_window_env(rec, monkeypatch, tmp_path):
    monkeypatch.setenv("EVENTS_CHROME_WINDOW", "visible")
    assert fetch().status is FetchStatus.OK
    assert rec["launches"] == [(tmp_path / "prof", "visible")]


def test_launch_cmd_modes(tmp_path):
    off = C._launch_cmd(tmp_path, 9333, "offscreen")
    assert off[:2] == ["open", "-g"] and "-n" in off and "--window-position=-32000,-32000" in off
    assert "--remote-debugging-port=9333" in off and f"--user-data-dir={tmp_path}" in off
    vis = C._launch_cmd(tmp_path, 9333, "visible")
    assert "-g" not in vis and not any(a.startswith("--window-position") for a in vis)
    assert "--remote-debugging-port=9333" in vis


def test_window_mode_default_and_env(monkeypatch):
    monkeypatch.delenv("EVENTS_CHROME_WINDOW", raising=False)
    assert C.window_mode() == "offscreen"
    monkeypatch.setenv("EVENTS_CHROME_WINDOW", "VISIBLE")
    assert C.window_mode() == "visible"
    monkeypatch.setenv("EVENTS_CHROME_WINDOW", "junk")
    assert C.window_mode() == "offscreen"


def test_relaunch_once_on_closed_browser(rec):
    dead, fresh = FakeCtx([GOOD]), FakeCtx([GOOD])
    dead.die = 1
    rec["ctxs"] = [dead, fresh]
    fr = fetch()
    assert fr.status is FetchStatus.OK
    assert len(rec["launches"]) == 2 and len(fresh.pages) == 1 and not dead.pages
    assert rec["quits"][0] == (4242, rec["quits"][0][1])        # the dead one was quit before relaunch


def test_relaunch_only_once(rec):
    dead = FakeCtx([GOOD])
    dead.die = 5
    rec["ctxs"] = [dead]
    fr = fetch()
    assert fr.status is FetchStatus.ERROR and "closed" in fr.note
    assert len(rec["launches"]) == 2


def test_concurrent_closed_errors_relaunch_once(rec):
    dead, fresh = FakeCtx([GOOD]), FakeCtx([GOOD])
    dead.die = 3
    rec["ctxs"] = [dead, fresh]

    async def go():
        return await asyncio.gather(*(C.fetch_chrome(f"https://h{i}.example/", delay=0) for i in range(3)))
    frs = run(go)
    assert [f.status for f in frs] == [FetchStatus.OK] * 3
    assert len(rec["launches"]) == 2


def test_quit_chrome_only_ours(monkeypatch, tmp_path):
    killed = []
    monkeypatch.setattr(C.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    state = {"alive": True}

    def pids(prof):
        return [4242] if state["alive"] and prof == tmp_path else []

    monkeypatch.setattr(C, "_main_pids", pids)
    monkeypatch.undo() if False else None
    # undo the fixture-less patch of _quit_chrome: this test doesn't use `rec`
    asyncio.run(C._quit_chrome(9999, tmp_path))                  # not a Chrome on our profile: untouched
    asyncio.run(C._quit_chrome(4242, tmp_path / "other"))        # wrong profile: untouched
    asyncio.run(C._quit_chrome(None, tmp_path))
    assert killed == []

    def kill(pid, sig):
        killed.append((pid, sig))
        state["alive"] = False
    monkeypatch.setattr(C.os, "kill", kill)
    asyncio.run(C._quit_chrome(4242, tmp_path))
    assert killed == [(4242, C.signal.SIGTERM)]


def test_main_pids_matches_profile_exactly(monkeypatch, tmp_path):
    prof = tmp_path / "prof"
    rows = [
        (1, f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={prof} --remote-debugging-port=1"),
        (2, f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome Helper --type=renderer --user-data-dir={prof}"),
        (3, f"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={prof}-other"),
        (4, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ]
    monkeypatch.setattr(C, "_ps", lambda: rows)
    assert C._main_pids(prof) == [1]


def test_cdp_attach_never_quits(rec, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_CDP", "http://127.0.0.1:9222")
    assert fetch().status is FetchStatus.OK
    assert rec["quits"] == [] and rec["launches"] == [] and not rec["browser"].closed


def test_stale_profile_error_reported(rec):
    rec["fail"] = True
    fr = fetch()
    assert fr.status is FetchStatus.ERROR and "chrome launch failed" in fr.note


def test_default_profile_not_main_chrome(monkeypatch):
    monkeypatch.delenv("EVENTS_CHROME_PROFILE", raising=False)
    p = str(C.profile_dir())
    assert p.endswith(".cache/london_events/chrome-profile") and "Google/Chrome" not in p


def test_cdp_path_does_not_close_users_browser(rec, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_CDP", "http://127.0.0.1:9222")
    fr = fetch()
    assert fr.status is FetchStatus.OK
    assert rec["cdp"] == "http://127.0.0.1:9222" and rec["launches"] == []
    assert not rec["browser"].closed and not rec["ctx"].closed
    assert rec["ctx"].pages[0].closed and rec["pw"].stopped


def test_blocked_then_cleared(rec, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_CHALLENGE_WAIT", "2")
    rec["ctx"].htmls[:] = [WALL, WALL, GOOD]
    fr = fetch()
    assert fr.status is FetchStatus.OK and "challenge cleared" in fr.note and fr.body


def test_still_blocked_after_wait(rec, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_CHALLENGE_WAIT", "0.05")
    rec["ctx"].htmls[:] = [WALL]
    fr = fetch()
    assert fr.status is FetchStatus.BLOCKED and "wall persisted" in fr.note
    assert rec["ctx"].pages[0].reads >= 2


def test_challenge_wait_zero_no_polling(rec, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_CHALLENGE_WAIT", "0")
    rec["ctx"].htmls[:] = [WALL]
    fr = fetch()
    assert fr.status is FetchStatus.BLOCKED and rec["ctx"].pages[0].reads == 1


def test_disabled_gate_no_launch(rec, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME", "0")
    fr = fetch()
    assert fr.status is FetchStatus.ERROR and fr.note == "chrome disabled (EVENTS_CHROME=0)"
    assert rec["launches"] == [] and "pw" not in rec


def test_launch_failure_is_error(rec):
    rec["fail"] = True
    fr = fetch()
    assert fr.status is FetchStatus.ERROR and "chrome launch failed" in fr.note and "not installed" in fr.note


def test_patchright_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "patchright", None)
    monkeypatch.setitem(sys.modules, "patchright.async_api", None)
    monkeypatch.delenv("EVENTS_CHROME", raising=False)
    fr = fetch()
    assert fr.status is FetchStatus.ERROR and "patchright not installed" in fr.note


def _peak_run(urls, monkeypatch, pages=None):
    live, peak = [0], [0]
    orig = FakePage.goto

    async def goto(self, url, **kw):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        await asyncio.sleep(0.02)
        live[0] -= 1
        return await orig(self, url)

    monkeypatch.setattr(FakePage, "goto", goto)
    if pages:
        monkeypatch.setenv("EVENTS_CHROME_PAGES", str(pages))

    async def go():
        return await asyncio.gather(*(C.fetch_chrome(u, delay=0) for u in urls))
    frs = run(go)
    assert [f.status for f in frs] == [FetchStatus.OK] * len(urls)
    return peak[0]


def test_pages_bounded_by_env(rec, monkeypatch):
    urls = [f"https://h{i}.example/" for i in range(10)]
    assert _peak_run(urls, monkeypatch, pages=3) == 3


def test_pages_default_four(rec, monkeypatch):
    urls = [f"https://h{i}.example/" for i in range(10)]
    assert C.max_pages() == 4
    assert _peak_run(urls, monkeypatch) == 4


def test_same_host_serialized(rec, monkeypatch):
    urls = [f"https://same.example/p{i}" for i in range(5)]
    assert _peak_run(urls, monkeypatch, pages=4) == 1


def test_same_host_does_not_hog_slots(rec, monkeypatch):
    urls = ["https://same.example/a", "https://same.example/b"] + [f"https://h{i}.example/" for i in range(3)]
    assert _peak_run(urls, monkeypatch, pages=3) == 3


def test_pages_one_is_serial(rec, monkeypatch):
    urls = [f"https://h{i}.example/" for i in range(4)]
    assert _peak_run(urls, monkeypatch, pages=1) == 1


# ── adaptive settle ──

def test_settle_mode_resolution(monkeypatch):
    monkeypatch.delenv("EVENTS_CHROME_SETTLE", raising=False)
    assert C.settle_mode(None) == "adaptive" and C.settle_mode("fixed") == "fixed"
    monkeypatch.setenv("EVENTS_CHROME_SETTLE", "fixed")
    assert C.settle_mode(None) == "fixed" and C.settle_mode("adaptive") == "adaptive"


def test_adaptive_stops_early_when_stable(rec, monkeypatch):
    monkeypatch.setattr(C, "SETTLE_POLL", 0.01)
    monkeypatch.setattr(C, "SETTLE_STABLE", 0.05)
    monkeypatch.setattr(C, "SETTLE_MIN", 0.02)
    monkeypatch.setattr(C, "SETTLE_MAX", 5.0)
    t = time.monotonic()
    fr = run(lambda: C.fetch_chrome(URL))
    assert fr.status is FetchStatus.OK and time.monotonic() - t < 2.0
    assert "settle cap hit" not in fr.note


def test_adaptive_waits_for_changing_dom_until_cap(rec, monkeypatch):
    monkeypatch.setattr(C, "SETTLE_POLL", 0.01)
    monkeypatch.setattr(C, "SETTLE_STABLE", 0.05)
    monkeypatch.setattr(C, "SETTLE_MIN", 0.0)
    monkeypatch.setattr(C, "SETTLE_MAX", 0.3)
    n = [0]
    orig = FakePage.evaluate

    async def ev(self, js, *a, **kw):
        if "innerText" in js:
            n[0] += 1
            return [n[0], 1, 1]
        return await orig(self, js, *a, **kw)
    monkeypatch.setattr(FakePage, "evaluate", ev)
    fr = run(lambda: C.fetch_chrome(URL))
    assert fr.status is FetchStatus.OK and "settle cap hit" in fr.note and n[0] > 5


def test_inflight_request_delays_settle(rec, monkeypatch):
    monkeypatch.setattr(C, "SETTLE_POLL", 0.01)
    monkeypatch.setattr(C, "SETTLE_STABLE", 0.03)
    monkeypatch.setattr(C, "SETTLE_MIN", 0.0)
    monkeypatch.setattr(C, "SETTLE_MAX", 0.3)
    orig_on = FakePage.on

    def on(self, ev, cb):
        orig_on(self, ev, cb)
        if ev == "request":
            cb(_Req("xhr"))       # never finishes
    monkeypatch.setattr(FakePage, "on", on)
    fr = run(lambda: C.fetch_chrome(URL))
    assert "settle cap hit" in fr.note


def test_delay_or_fixed_uses_legacy_render(rec, monkeypatch):
    called = []

    async def fake_render(page, url, **kw):
        called.append(kw["delay"])
        return GOOD, 200, URL, ""
    monkeypatch.setattr(C, "render", fake_render)
    assert run(lambda: C.fetch_chrome(URL, delay=1.5)).status is FetchStatus.OK
    assert run(lambda: C.fetch_chrome(URL, settle="fixed")).status is FetchStatus.OK
    assert called == [1.5, None]


def test_registry_and_config():
    assert "chrome" in F.FETCHERS
    v = VenueConfig(name="V", url=URL, fetch={"mode": "chrome"})
    assert v.fetch.mode == "chrome" and isinstance(v.fetch, FetchCfg)
    d = v.to_legacy_dict()
    assert d["js_required"] is True and d["chrome"] is True and "stealth" not in d
    assert from_legacy(d).fetch.mode == "chrome"
    from src.config import FetchModeName, TRIED
    assert "chrome" in FetchModeName.__args__ and "chrome" in TRIED


def test_fetch_all_gap_close_and_gate(rec, monkeypatch, tmp_path):
    import sqlite3
    from src import store
    conn = sqlite3.connect(tmp_path / "t.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(store._SCHEMA)
    store._migrate_scrapes(conn)
    monkeypatch.setattr(store, "_conn", conn)
    v = VenueConfig(name="V", url=URL, fetch={"mode": "chrome", "delay": 0})
    gaps = []

    class T(F.HostThrottle):
        async def wait(self, url, gap):
            gaps.append(gap)
    out = asyncio.run(F.fetch_all([v], client=None, throttle=T(), verbose=False))
    assert out["V"].status is FetchStatus.OK and gaps == [F.CHROME_GAP] == [5.0]
    assert rec["browser"].closed and rec["quits"]  # fetch_all closed the chrome we launched
    monkeypatch.setenv("EVENTS_CHROME", "0")
    out = asyncio.run(F.fetch_all([v], client=None, throttle=T(), force=True, verbose=False))
    fr = out["V"]
    assert fr.status is FetchStatus.ERROR and "chrome disabled" in fr.note
    assert fr.body == GOOD and "serving cached body" in fr.note    # cached fallback still applies
    conn.close()


# ── light mode (per-page request aborting) ──

class _Req:
    def __init__(self, rt):
        self.resource_type = rt


class _Route:
    def __init__(self, rt):
        self.request, self.out = _Req(rt), None

    async def abort(self):
        self.out = "abort"

    async def continue_(self):
        self.out = "continue"


@pytest.fixture
def routes(rec, monkeypatch):
    monkeypatch.delenv("EVENTS_CHROME_LIGHT", raising=False)
    got = {}

    async def route(self, pattern, handler):
        got["pattern"], got["handler"] = pattern, handler

    monkeypatch.setattr(FakePage, "route", route, raising=False)
    return got


def test_light_default_on_routes_page(routes):
    assert fetch().status is FetchStatus.OK
    assert routes["pattern"] == "**/*" and routes["handler"] is C._light_route


def test_light_false_opts_out(routes):
    fetch(light=False)
    assert "handler" not in routes


def test_env_overrides_global_default(routes, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_LIGHT", "0")
    fetch()
    assert "handler" not in routes
    monkeypatch.setenv("EVENTS_CHROME_LIGHT", "1")
    fetch()
    assert routes["handler"] is C._light_route


def test_venue_setting_beats_env(routes, monkeypatch):
    monkeypatch.setenv("EVENTS_CHROME_LIGHT", "0")
    fetch(light=True)
    assert routes["handler"] is C._light_route
    routes.clear()
    monkeypatch.setenv("EVENTS_CHROME_LIGHT", "1")
    fetch(light=False)
    assert "handler" not in routes


@pytest.mark.parametrize("rt,out", [
    ("image", "abort"), ("media", "abort"), ("font", "abort"), ("ping", "abort"),
    ("document", "continue"), ("script", "continue"), ("xhr", "continue"), ("fetch", "continue"),
    ("stylesheet", "continue"), ("websocket", "continue"), ("other", "continue"),
])
def test_light_route_blocks_only_heavy(rt, out):
    r = _Route(rt)
    asyncio.run(C._light_route(r))
    assert r.out == out


def test_light_enabled_resolution(monkeypatch):
    monkeypatch.delenv("EVENTS_CHROME_LIGHT", raising=False)
    assert C.light_enabled(None) is C.DEFAULT_LIGHT
    assert C.light_enabled(True) and not C.light_enabled(False)


def test_fetchcfg_light_wired_to_fetch_chrome(monkeypatch):
    seen = {}

    async def fake(url, **kw):
        seen.update(kw)
        return types.SimpleNamespace(status=FetchStatus.OK)

    monkeypatch.setattr(C, "fetch_chrome", fake)
    v = from_legacy({"name": "X", "url": URL, "chrome": True})
    assert v.fetch.light is None
    cfg = VenueConfig.model_validate({**v.model_dump(), "fetch": {"mode": "chrome", "light": False}})
    asyncio.run(F._f_chrome(cfg, URL))
    assert seen["light"] is False and seen["settle"] is None
