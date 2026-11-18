"""Venue health: schema, provisional issue rules, recheck defaults, triage sections, store observations."""
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from src import health, store
from src.config import Health, VenueConfig, from_legacy

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

H = dict(issue="bot_wall", verdict="wontfix", symptom="blocked", note="CF challenge",
         checked=date(2026, 11, 18), tried=["feed", "browser"])


def h(**kw):
    return Health(**{**H, **kw})


# ── schema ───────────────────────────────────────────────────────────────────

def test_health_ok_and_on_venue():
    v = from_legacy({"name": "X", "url": "https://x.org", "disabled": True,
                     "health": {**H, "checked": "2026-11-18"}})
    assert v.health.checked == date(2026, 11, 18) and v.health.verdict == "wontfix"
    assert v.to_legacy_dict().get("health") is None
    with pytest.raises(ValueError, match="health"):
        from_legacy({"name": "X", "url": "u", "disabled_reason": "legacy"})   # removed key
    with pytest.raises(ValueError):
        VenueConfig(name="X", url="u", disabled_reason="legacy")


@pytest.mark.parametrize("kw", [
    {"issue": "nope"}, {"verdict": "later"}, {"symptom": "weird"}, {"tried": []},
    {"issue": "llm_zero"},                    # wontfix not allowed for this issue
    {"note": "x" * 101}, {"note": ""}, {"checked": None}, {"extra": 1}, {"symptom": "stale"},
    {"recheck": date(2026, 11, 18)}, {"recheck": date(2026, 1, 1)},     # recheck must follow checked
    {"checked": date(2999, 1, 1)},
])
def test_health_rejects(kw):
    with pytest.raises(ValidationError):
        h(**kw)


def test_open_needs_no_tried_and_unknown_tried_warns():
    assert h(verdict="open", issue="llm_zero", tried=[]).tried == []
    with pytest.warns(UserWarning):
        h(tried=["feed", "magic"])


# ── recheck defaults ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("verdict,days", [("wontfix", 180), ("open", 30), ("seasonal", 90), ("watch", 30)])
def test_recheck_defaults(verdict, days):
    x = h(verdict=verdict, issue="bot_wall", tried=["feed"])
    assert (health.due_date(x) - x.checked).days == days


def test_recheck_override_and_due():
    x = h(recheck=date(2027, 1, 1))
    assert health.due_date(x) == date(2027, 1, 1)
    assert not health.is_due(x, date(2026, 12, 31)) and health.is_due(x, date(2027, 1, 1))


# ── provisional issue ────────────────────────────────────────────────────────

@pytest.mark.parametrize("kw,want", [
    (dict(status="blocked"), "bot_wall"),
    (dict(status="error", note="HTTP 403", http_code=403), "http_403"),
    (dict(status="error", note="HTTP 429"), "http_403"),
    (dict(status="error", note="ConnectError: tls"), "conn_error"),
    (dict(status="error", note="HTTP 503"), "conn_error"),
    (dict(status="error", note="timeout 60s"), "conn_error"),
    (dict(status="error", note="boom: Just a moment bot wall"), "bot_wall"),
    (dict(status="ok", has_adapter=True, text_len=5000), "adapter_broken"),
    (dict(status="ok", text_len=300), "js_rendered"),
    (dict(status="ok", text_len=2500), "llm_zero"),
    (dict(status="ok", text_len=1200), "other"),
])
def test_provisional_issue(kw, want):
    assert health.provisional_issue(**kw) == want


# ── triage sections ──────────────────────────────────────────────────────────

T = date(2026, 12, 1)


def test_triage_sections():
    ts = health.triage_section
    assert ts("zero_events", None, T) == "NEW"
    assert ts("ok", None, T) == ""
    assert ts("ok", h(), T) == "FIXED?"
    assert ts("blocked", h(), T) == "KNOWN"                                  # due 2027-05
    assert ts("zero_events", h(), T) == "NEW"                                # symptom changed
    assert ts("blocked", h(recheck=date(2026, 11, 30)), T) == "RECHECK"
    assert ts("disabled", h(symptom="disabled"), T) == "KNOWN"
    assert ts("disabled", h(symptom="disabled"), T, probe_ok=True) == "FIXED?"       # bot_wall: a probe clears it
    jsd = h(symptom="disabled", issue="js_rendered", verdict="open", tried=[], recheck=date(2026, 11, 30))
    assert ts("disabled", jsd, T, probe_ok=True) == "RECHECK"                      # loads fine != yields events
    assert ts("disabled", h(symptom="disabled", issue="js_rendered", verdict="open", tried=[]), T,
              probe_ok=True) == "KNOWN"
    assert ts("disabled", None, T, probe_ok=True) == "FIXED?"
    assert ts("disabled", h(symptom="disabled"), T, probe_ok=False) == "KNOWN"
    assert ts("disabled", None, T) == "NEW"


# ── store observations ───────────────────────────────────────────────────────

def test_scrape_obs_columns_migrate_and_track(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "m.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE scrapes (url_key TEXT PRIMARY KEY, url TEXT, site_name TEXT, html TEXT,"
                 " content_hash TEXT, fetched_at TEXT)")
    store._migrate_scrapes(conn)
    store._migrate_scrapes(conn)                      # idempotent
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scrapes)")}
    assert {"first_failed_at", "fail_streak", "http_code"} <= cols
    monkeypatch.setattr(store, "_conn", conn)
    u = "https://x.test/"
    get = lambda: store.get_scrape(u)
    store.record_scrape_status(u, "X", "error", "HTTP 503", http_code=503)
    a = get()
    assert (a["fail_streak"], a["http_code"]) == (1, 503) and a["first_failed_at"]
    store.record_scrape_status(u, "X", "blocked", "HTTP 403 bot wall", http_code=403)
    b = get()
    assert b["fail_streak"] == 2 and b["first_failed_at"] == a["first_failed_at"] and b["http_code"] == 403
    store.save_scrape(u, "X", "<html>ok</html>", http_code=200)
    c = get()
    assert (c["fail_streak"], c["first_failed_at"], c["http_code"]) == (0, None, 200)


# ── symptom groups, stale, bot-wall detection ────────────────────────────────

def test_symptom_groups_and_stale():
    ts = health.triage_section
    assert ts("error", h(symptom="blocked"), T) == "KNOWN"                    # fetch_fail group
    assert ts("empty", h(symptom="zero_events", issue="llm_zero", verdict="open", tried=[]), T) == "KNOWN"
    assert ts("zero_events", h(symptom="error"), T) == "NEW"                  # crosses groups
    assert ts("stale", h(), T) == "KNOWN"                                     # stale matches active symptoms
    assert ts("stale", h(symptom="disabled"), T) == "NEW"
    assert ts("stale", None, T) == "NEW"


HCAPTCHA = ("<html><head><script src='https://js.hcaptcha.com/1/api.js'></script>"
            "<script src='https://www.google.com/recaptcha/api.js'></script></head><body>"
            + "<p>Whats on at the venue this month, lots of shows.</p>" * 80 + "</body></html>")


def test_captcha_embed_is_not_bot_wall():
    assert health.provisional_issue(status="ok", html=HCAPTCHA, text_len=4000) == "llm_zero"
    wall = "<html><title>Just a moment...</title><body>cf-chl enable javascript</body></html>"
    assert health.provisional_issue(status="ok", html=wall) == "bot_wall"


def test_failed_status_ignores_stored_html():
    old = "<html><title>Just a moment...</title></html>"          # previous body must not count
    assert health.provisional_issue(status="error", note="HTTP 404", html=old) == "other"
    assert health.provisional_issue(status="empty", note="HTTP 200, 87 visible chars", html="x" * 9000) == "js_rendered"


# ── triage over a tmp sites file ─────────────────────────────────────────────

import textwrap
import validate_venues as vv

SITES = """
- {name: Plain, url: "https://a.test/"}
- name: Known
  url: https://b.test/
  health: {issue: bot_wall, verdict: wontfix, symptom: blocked, note: wall, checked: 2026-11-18, tried: [feed]}
- {name: Broken, url: "https://c.test/", bogus_key: 1}
- name: WrongSymptom
  url: https://d.test/
  disabled: true
  health: {issue: bot_wall, verdict: wontfix, symptom: blocked, note: wall, checked: 2026-11-18, tried: [feed]}
- name: Healed
  url: https://f.test/
  health: {issue: llm_zero, verdict: open, symptom: zero_events, note: n, checked: 2026-11-18}
""".replace("2026-11-18", date.today().isoformat())    # checked = today: never drifts into RECHECK


@pytest.fixture
def city(tmp_path, monkeypatch):
    import sqlite3
    from src import config as cfg
    f = tmp_path / "t.yaml"
    f.write_text(textwrap.dedent(SITES))
    c = cfg.CityConfig(name="t", label="T", display_name="T", tz="Europe/London", sites=str(f))
    monkeypatch.setattr(cfg, "get_city", lambda n=None: c)
    conn = sqlite3.connect(tmp_path / "t.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(store._SCHEMA)
    store._migrate_scrapes(conn)
    monkeypatch.setattr(store, "_conn", conn)
    state = {"rows": {}}

    def rows(city, venues=None):
        return [dict(name=v.name, **state["rows"][v.name]) for v in venues if v.name in state["rows"]]
    monkeypatch.setattr(vv, "status_rows", rows)
    state["file"] = f
    return state


def R(bucket, status="ok", events=0, note=""):
    return dict(bucket=bucket, status=status, age_days=1, events=events, note=note, url=None,
                http_code=None, fail_streak=2, html_len=0)


def test_triage_rows_and_exit(city, capsys):
    city["rows"] = {"Plain": R("zero_events"), "Known": R("blocked", "blocked", note="HTTP 403 bot wall"),
                    "Healed": R("ok", events=4)}
    out = vv.triage_rows("t")
    sec = {r["name"]: r["section"] for r in out["rows"]}
    assert sec == {"Plain": "NEW", "Healed": "FIXED?"}
    assert out["known"] == 1
    msgs = " | ".join(out["invalid"])
    assert "Broken" in msgs and "WrongSymptom" in msgs and len(out["invalid"]) == 2   # rest still triaged
    assert vv.run_triage("t", False, False) == 1
    txt = capsys.readouterr().out
    assert "re-enable" not in txt and "remove health block" in txt        # FIXED? hint column
    assert "INVALID=2" in txt
    vv.run_triage("t", False, True)
    ag = capsys.readouterr().out
    assert "action: remove health block" in ag


def test_triage_exit_0_when_only_known(city):
    city["file"].write_text(textwrap.dedent(SITES.split("- {name: Broken")[0]).replace("- {name: Plain, url: \"https://a.test/\"}", ""))
    city["rows"] = {"Known": R("blocked", "blocked", note="bot wall")}
    assert vv.run_triage("t", False, False) == 0


def test_triage_invalid_alone_exits_1(city):
    city["file"].write_text('- {name: Broken, url: "https://c.test/", bogus_key: 1}\n')
    assert vv.run_triage("t", False, False) == 1


def test_failed_fetch_does_not_use_stored_html(city):
    store.save_scrape("https://a.test/", "Plain", "<html>" + "text " * 800 + "</html>")
    city["rows"] = {"Plain": R("error", "error", note="HTTP 404")}
    r = next(r for r in vv.triage_rows("t")["rows"] if r["name"] == "Plain")
    assert r["html"] == "" and r["prov"] == "other"


def test_probe_keys_by_city_and_name(city):
    todo = vv.triage_rows("t", probe_only=True)
    assert todo == {}          # every disabled venue has a not-yet-due health block


# ── http_code plumbing, stale warning ────────────────────────────────────────

def test_classify_rendered_sets_http_code():
    from src.fetch.browser import classify_rendered
    assert classify_rendered("<html>" + "word " * 400 + "</html>", 200, "u").http_code == 200
    assert classify_rendered("", 503, "u").http_code == 503


def test_stale_skips_known_wontfix(monkeypatch):
    import main
    from datetime import datetime, timezone
    from src import dedup
    from src.models import Event
    v = VenueConfig(name="Wall", url="https://w.test/", health=H | {"checked": date.today()})
    monkeypatch.setattr(main._config, "all_venues", lambda: [v])
    monkeypatch.setattr(dedup, "get_html_fetched_at",
                        lambda u: datetime(2020, 1, 1, tzinfo=timezone.utc).isoformat(), raising=False)
    ev = [Event(title="x", venue="Wall", date="2030-01-01", url="u", source="Wall")]
    assert main._stale_venues(ev, 1, city="london") == []
    v2 = v.model_copy(update={"health": None})
    monkeypatch.setattr(main._config, "all_venues", lambda: [v2])
    assert [n for n, _ in main._stale_venues(ev, 1, city="london")] == ["Wall"]
