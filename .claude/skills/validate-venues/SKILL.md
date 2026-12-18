---
name: validate-venues
description: |
  Validate venues in sites/<city>.yaml — HTTP-check every URL, report dead links and bot walls,
  triage zero-event / blocked venues against their health records, and re-probe a broken venue
  with the onboarding probe to get a fixed YAML entry. Trigger: "validate venues", "check urls",
  "which venues are broken", "venue health", "triage venues", "/validate-venues".
---

# Venue validator

Repo `/Users/dtonkonog/code/london_events`. `scripts/validate_venues.py` checks; the onboarding probe
(`scripts/probe_discovery.py --onboard`, the add-venue skill) fixes. Never bypass a bot wall.

## Run it

```bash
venv/bin/python3 scripts/validate_venues.py --city london
venv/bin/python3 scripts/validate_venues.py --city london --dead-only
venv/bin/python3 scripts/validate_venues.py --city london --status
venv/bin/python3 scripts/validate_venues.py --city london --triage
venv/bin/python3 scripts/validate_venues.py --city london --triage --agent
venv/bin/python3 scripts/validate_venues.py --triage --probe-disabled
```
- default: GET each URL (20 s, 8 concurrent): OK / WARN (403, 429, 503, bot wall, bad TLS) / DEAD
- `--status` (offline): last crawl per venue: ok, zero_events, stale, error, blocked, no_fetch_row
- `--triage` (offline): last crawl vs `health:` → NEW / FIXED? / RECHECK / INVALID / KNOWN, plus
  COVERAGE (regression, aggregator_only) and VALIDATION (crawl_date_mass, ungrounded titles);
  `--agent` = YAML worklist; `--probe-disabled` re-GETs disabled venues due a recheck
- Browser/chrome venues are fetched over plain HTTP here: 200 only proves the host is up

## Fix a broken / zero-event venue

1. Re-probe it (the same probe that onboards new venues; diff vs the committed entry):
   ```bash
   venv/bin/python3 scripts/probe_discovery.py --onboard "Venue Name" --city london
   ```
   `vs committed:` lists what the probe would change (fetch mode, extract, adapter, follow, discover).
   Apply the probe's entry / notes (option table: add-venue skill), keep `about:`/`health:`.
2. Moved page: update `url` (redirects print `→ final url`). Dead / squatted domain: `disabled: true`.
3. Probe FAIL (no fetch mode has content, chrome included): feed / ICS / ticketing API / aggregator,
   else `disabled: true` + `health:` (issue, verdict, symptom, note ≤ 100 chars, checked, tried).
4. Confirm:
   ```bash
   venv/bin/python3 main.py crawl --city london --test-site "Venue Name"
   ```
   then re-run `--triage`: the venue must not be NEW.

`health:` schema and triage rules: docs/venue-health.md. Offline adapter test on the stored page:
`scripts/validate_venues.py --adapter-check "Venue Name" --adapter '{kind: cards, …}'`.
