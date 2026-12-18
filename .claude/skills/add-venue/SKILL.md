---
name: add-venue
description: |
  Add a venue (or fix one that yields 0 / bad events) in sites/<city>.yaml: ALWAYS runs the
  onboarding probe (fetch-mode ladder, discover, adapter, test extraction, link/date checks) and
  pastes its YAML, then the post-add checklist. For a whole new city use the new-city skill.
  Trigger: "add venue", "add [venue name] to pipeline", "onboard venue", "fix venue", "/add-venue".
---

# Add venue

Repo `/Users/dtonkonog/code/london_events`. Never bypass a bot wall (no UA spoofing, stealth,
captcha solving): a wall the real-Chrome mode cannot pass is a FAIL.

## 1. Probe (always; never hand-write the entry)

Find the venue's what's-on URL (the listing with dates, own site, local language), then:
```bash
venv/bin/python3 scripts/probe_discovery.py --onboard --name "Venue Name" --url "https://venue.org/whats-on" --type museum --category-hint exhibition --tags family,museums --city london
```
Existing venue (re-probe, diff vs committed YAML): `scripts/probe_discovery.py --onboard "Venue Name"`.
Options: `--modes http,browser` (subset), `--no-chrome`, `--no-llm` (deterministic only), `--no-extract`.

It decides (src/onboard.py) and prints `[PASS|WARN|FAIL]`, the evidence, fix-it notes and a
ready-to-paste entry:
- fetch: cheapest of http → browser → chrome with real event content (chrome only if both fail)
- discover: paginate / next / load_more, kept only if page 2 adds events; `discover.pages` from up to 8
  candidate listing pages (filters, series, what's-on/tickets, family first) kept only if they add
  ≥ max(3, 20%) new dated events (the `extra listing pages` note lists each candidate)
- extract: Spektrix API > inline data (js_array / json adapter, verified) > JSON-LD >
  follow_links (`follow.detail`: every parser scored on ~10 detail pages spread across the listing,
  `detail parsers` line; `max` from the link count) > auto reducer + LLM
- links: `adapter.url_sitemap` when the sitemap fixes listing-only links; Spektrix `event_url` inferred from the
  site's own links (sample-verified); `enrich` when times are on detail pages
- type: touring/multi-venue hint + `must_determine_venue`
- checks: events, real dates, crawl_date_mass, generic-link rate, times

`--type` matters (audience defaults, registry kind, venue naming): museum gallery heritage attraction
library | theatre concert-hall cinema arts-centre music-venue music-school festival | park garden farm
nature | pub bar food-hall pier marina venue | church | orchestra ballet circus choir opera promoter |
aggregator quarter organiser.

## 2. Paste, then fix what the probe flags

Paste the YAML into `sites/<city>.yaml`, add `about:` (human notes, never sent to the LLM) and run
`venv/bin/python3 -m src.config --check`. For each WARN/FAIL apply the probe's note (option list below).
FAIL with no fetch mode: look for a feed, ICS, ticketing API or aggregator; else add the venue with
`disabled: true` + a `health:` block (docs/venue-health.md).

Thin page / 0 events: test a cards adapter on the stored page (the probe stores it) before writing it:
```bash
venv/bin/python3 scripts/validate_venues.py --city london --adapter-check "Venue Name" --adapter '{kind: cards, card: li.event, title: h3, date: .date, link: a}'
```

## 3. Post-add checklist

```bash
venv/bin/python3 main.py crawl --city london --test-site "Venue Name"
venv/bin/python3 scripts/build_registry.py --city london
venv/bin/python3 scripts/validate_venues.py --city london --triage
```
- [ ] `--test-site`: events have title, real date, time where shown, own event URL (not the listing)
- [ ] dates: no pile on today / TBC (crawl_date_mass); recurring claims verified on the page
- [ ] links: spot-check 3 URLs open the right event
- [ ] registry rebuilt; set `venue_id:` if the venue's events also come from aggregators
- [ ] London: add a `"Venue Name": West` row to `registry/london/areas.yaml` (Central/West/North/East/South/Outer)
- [ ] problem venue: `health:` block; `--triage` shows no NEW row for it
- [ ] optional: `scripts/gen_selectors.py --venue "Venue Name" --dry-run` for nav/hero `remove_selectors`

## Automatic for every venue (do not configure)

Consent/cookie dialogs stripped (`fetch.keep_consent: true` opts out) · plain-UA retry on 401/403/5xx ·
per-event link recovery from page anchors + embedded JSON · Spektrix sitemap link recovery · Spektrix
`event_url` inference when none is configured (cached a week; `event_url: false` turns it off) · best URL
chosen in every merge (own page > search > listing) · venue's own listing outranks aggregators/media ·
crawl_date_mass / plausibility / empty / zero-event flags · `type` park/garden/farm/… with
`category_hint: kids` → family audience · `type` aggregator/quarter/organiser/promoter →
`must_determine_venue: true` · follow_links detail pages use chrome for chrome venues ·
chrome light mode + adaptive settle · default series collapse (≥ 3 dates of one title).

## Config options (src/config.py VenueConfig) — when to use

| key | use when |
|---|---|
| `url` | listing with dates; `{YEAR}` for year-stamped URLs |
| `tags` | query groups: family, museums, theatres, evening, daytime |
| `type` | always (see list above) |
| `category_hint` | the venue's main programme: theatre concert exhibition lecture gallery kids festival comedy activity other |
| `weight` | 2–3 for flagship venues (rank) |
| `hint` | LLM needs format help: where dates/times are, what to skip (imperative, LLM-facing) |
| `about` | human notes (never sent to the LLM) |
| `venue_id` | pin the registry venue (aggregator rows then merge into it) |
| `must_determine_venue` | listing spans several places (touring companies; automatic for multi-venue types) |
| `fetch.mode` | from the probe: http, browser (JS page), chrome (bot wall real Chrome passes); `api` = no page (Spektrix only) |
| `fetch.remove_selectors` | nav/hero/newsletter blocks drown the cards |
| `fetch.wait_for` / `delay` | browser modes: cards render late (selector beats delay) |
| `fetch.keep_consent` | consent stripping removes real content (rare) |
| `fetch.gap` | host rate-limits (seconds between fetch starts) |
| `fetch.light` / `settle` | chrome: page needs images/fonts (`light: false`) or fixed settle |
| `extract` | source order; first non-empty wins: jsonld microdata time_tags next_data adapter follow_links spektrix ics llm |
| `merge` | union every source instead of first non-empty |
| `adapter: {kind: cards …}` | repeated cards with CSS selectors (validate with `--adapter-check`) |
| `adapter: {kind: json …}` | event list in a script blob: `script`, `js_after`, `path`, `each`, fields, `url_template` |
| `adapter: {kind: js_array …}` | `var X = [{…}]` literal: `var` + field names |
| `adapter: {kind: spektrix …}` | Spektrix box office: `client`, `domain`, `event_url` (+`event_url_check`; fields {slug} {id} {id_num} {web_event_id} {web_instance_id} {instance_id} {category} {year} {month} {day}), `search_url`, `window_days` |
| `adapter: {kind: tribe / ticketsolve}` | WP Events Calendar REST / Ticketsolve shows.xml as `url` |
| `adapter.url_sitemap` | events link to the listing but the sitemap lists event pages (any kind) |
| `adapter.llm` / `partial` | `llm: true` forces the LLM over direct records; `partial: false` stops undated cards going to the per-card LLM |
| `segment` | force (true) / disable (false) the per-card LLM path |
| `follow` | dates only on detail pages: `link_pattern`, `max`, `detail` (delfont text_range text_date num_range labeled_dates info_labels time_text multi_session scheduled_dates abbr_range green_space) |
| `enrich` | listing lacks time/price/sessions the detail page has: `fields`, `max`, `link_pattern` |
| `discover.paginate` | `?page=N` pager: `param`, `start` (1 for 0-based Drupal), `max_pages`, `template` for /page/N/ |
| `discover.next` | follow a next-link CSS selector (`max_pages`) |
| `discover.load_more` | Load-more XHR: `attr`, `url_template` with `{n}` |
| `discover.pages` | extra listings (filters, sub-programmes; per-page `venue`/`hint`/`adapter`) |
| `discover.sitemap` | sitemap frontier for follow_links (`use: links`) or per-page parse (`use: pages`) |
| `discover.mode` | discovered pages need another fetch mode than the listing |
| `fix.drop_title_re` / `keep_title_re` | drop noise (tours, classes, tour dates abroad) / keep only matching titles |
| `fix.collapse` | one-row-per-day listings → one run/weekly event (docs/venue-hooks.md) |
| `fix.weekly` / `byday` / `range_means_weekly` | verified weekday facts only (comment the source) |
| `fix.time_default` / `date_order` / `url_pattern` / `jsonld_local_time` | fixed start time, mdy/ymd dates, bad URLs → listing, JSON-LD Z times that are local |
| `hook` | last resort Python (docs/venue-hooks.md) |
| `health` | problem venue: why 0 events / disabled (docs/venue-health.md) |
| `disabled` / `skip` | not crawled (with `health:`) |
| `cache_version` | bump to force re-extraction after a hint change |
