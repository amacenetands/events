# Venue health spec (repo /Users/dtonkonog/code/london_events, venv/bin/python)

Goal: remember WHY a venue yields 0 events / fails, whether known+unfixable or new, so a future
`--triage` run shows only changes, token-efficiently.

## YAML: `health:` block on a venue entry (only problem venues). Replaced `disabled_reason` (removed).
```yaml
health:
  issue: bot_wall          # enum ISSUES
  verdict: wontfix         # enum VERDICTS
  symptom: disabled        # disabled/skip venues: always `disabled`; active: blocked|error|empty|zero_events (stale is not recordable)
  note: Cloudflare JS challenge; no feed/API found   # <=100 chars
  checked: 2026-11-18      # date assessed (YYYY-MM-DD)
  tried: [feed, api, xhr, alt_url, browser, chrome]          # required when verdict=wontfix
  recheck: 2027-05-18      # optional; default checked + {wontfix:180, open:30, seasonal:90, watch:30} days
```
ISSUES: bot_wall, http_403, conn_error, dead_site, js_rendered, hub_page, no_dates, llm_zero,
adapter_broken, off_topic, off_season, other.
VERDICTS: wontfix, open, seasonal, watch.
TRIED vocab: feed, api, xhr, alt_url, browser, chrome, sitemap, ticketing, adapter (free extra strings allowed but warn).
Loader rules (config.py, pydantic): unknown issue/verdict -> error; wontfix requires non-empty tried;
wontfix allowed only for issue in {bot_wall, http_403, conn_error, dead_site, off_topic}; note <=100 chars;

## Python provisional issue rules (src/health.py, pure function, testable)
from fetch row (status, http code, html_len, note/error text, cached html) + reduced text len + adapter rows + event count:
- bot_wall: challenge markers (cf-chl, "Just a moment", Incapsula, _Incapsula_Resource, captcha, smartcaptcha, ddos-guard) or status blocked
- http_403: 403/401/429 without markers
- conn_error: TLS/SSL, ConnectError, RemoteProtocolError, timeout, 5xx
- adapter_broken: venue has adapter, fetch ok, 0 rows
- js_rendered: fetch ok, reduced text < ~800 chars (or html large but reduced tiny)
- llm_zero: reduced text >= 2000 chars and 0 events
- else other
Machine observations stay in DB (store.py scrapes): add first_failed_at, fail_streak, http_code if absent (lightweight ALTER, migration-safe).

## Triage: `scripts/validate_venues.py --triage [--city X|all] [--probe-disabled] [--agent]`
Compare last crawl vs health. Sections (compact TSV, one line/venue: city, name, symptom, prov_issue, health issue/verdict, checked, age/streak):
- NEW: failing/0 events, no health, or observed symptom != health.symptom
- FIXED?: has health but now yields events (active) / probe OK (disabled)
- RECHECK: recheck date passed (today from city tz, no hardcoded dates)
- INVALID: schema problems (should be caught by loader; report anyway)
- KNOWN: count per city only
--probe-disabled: plain HTTP GET (existing fetch headers, no bypass, no LLM) only for disabled/skip venues due recheck; 200 + reasonable size + no challenge markers -> FIXED?.
--agent: YAML list for NEW+RECHECK: {city, name, url, symptom, prov_issue, prev_health, cached_html_path}.
Exit 1 if NEW or FIXED? non-empty, else 0.

## Wire-ins
- main._stale_venues warning: skip venues whose health verdict in {wontfix, seasonal} and not due recheck.
- .claude/skills/new-city/SKILL.md: write `health:` instead of disabled_reason.
- tests: schema validation, provisional-issue rules, triage section classification, recheck defaults. Never hardcode dates except tests.


## Workflow (e.g. in 6 months)
1. `main.py crawl --city <c>` per city.
2. `venv/bin/python scripts/validate_venues.py --triage --city all --probe-disabled` → only NEW / FIXED? / RECHECK / INVALID rows; KNOWN is a count.
3. `--triage --agent --city <c>` → YAML worklist; hand to Sonnet agents to fix or re-diagnose (update `health`, `checked` = today).
   Each fix starts with `scripts/probe_discovery.py --onboard "<venue>"`: it re-runs the fetch-mode ladder
   (http → browser → chrome), discover, adapter choice and a test extraction, prints `vs committed:` diffs and
   PASS/WARN/FAIL; a FAIL with no fetch mode is the evidence for `issue: bot_wall` + `tried: [browser, chrome, …]`.
Symptom matching is coarse: fetch_fail={blocked,error}, no_yield={empty,zero_events}, disabled; `stale` matches any active symptom.

## Fetch mode: chrome
`fetch: {mode: chrome}` renders in the user's real, headful Google Chrome (src/fetch/chrome.py; real Chrome in headless mode is blocked by these walls). Launch: `open -g -n -a "Google Chrome"` with an off-screen window + `--remote-debugging-port`, then CDP; persistent profile `~/.cache/london_events/chrome-profile`. We quit only the Chrome we launched (by pid, only if it uses our profile). A closed browser is relaunched once and the fetch retried.
Knobs (env): `EVENTS_CHROME_WINDOW=offscreen|visible` (visible when a person must pass a challenge), `EVENTS_CHROME_PAGES=N` concurrent pages (default 4; never two on one host), `EVENTS_CHROME_PROFILE`, `EVENTS_CHROME_CDP=<url>` (attach to your own Chrome, never closed), `EVENTS_CHROME_CHALLENGE_WAIT`, `EVENTS_CHROME_LIGHT`, `EVENTS_CHROME_SETTLE=adaptive|fixed`, `EVENTS_CHROME=0` (off).
Light mode is on by default: per-page `page.route` aborts image/media/font/ping only (never document/xhr/fetch/script/stylesheet; walls need their scripts). Opt out per venue with `fetch: {mode: chrome, light: false}`, globally with `EVENTS_CHROME_LIGHT=0`.
Settle is adaptive by default: poll text length / link count / height every 0.3 s until stable 1 s with nothing in flight (min 0.5 s, max 13 s). `fetch.delay` or `fetch: {mode: chrome, settle: fixed}` restores the legacy networkidle + fixed 3 s.
