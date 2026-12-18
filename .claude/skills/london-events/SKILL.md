---
name: london-events
description: |
  Crawl + query the London (or Moscow) events pipeline from the command line: full or single-venue
  crawls, dry-run digests, email, cache/DB troubleshooting. For the interactive digest use the
  `events` skill; to add or fix a venue use `add-venue`. Trigger: "run the crawl", "crawl london",
  "london digest", "send the digest", "/london-events".
---

# London events pipeline

```bash
venv/bin/python3 main.py crawl --city london
venv/bin/python3 main.py crawl --city london --test-site "Venue Name"
venv/bin/python3 main.py crawl --city london --parse-only
venv/bin/python3 main.py query --city london --when next:7 --audience family --dry-run
```
Run from `/Users/dtonkonog/code/london_events`. Crawl flags: `--fetch-only`, `--parse-only`
(stored pages, no network except the LLM), `--force-download`, `--force-parse`, `--test-site NAME`
(one venue, printed, not saved), `--no-chrome`. Query: `--when`, `--audience`, `--kinds`, `--time`,
`--preset family|evening|daytime|museums|theatres|standard|moscow`; `--send` emails (default prints).

Legacy one-shot (crawl cached sites, query with the preset, email unless `--dry-run`):
`/Users/dtonkonog/code/london_events/run.sh --dry-run 2>&1 | rtk log`.

## Venues

Adding or fixing a venue: the `add-venue` skill (always runs
`scripts/probe_discovery.py --onboard`, pastes its YAML, then the post-add checklist).
Broken / zero-event venues: the `validate-venues` skill (`--triage`, then re-probe).

## Troubleshooting

- No events from a site: `--test-site "Name"`, then re-probe it (`validate-venues` skill)
- Email not sending: GMAIL_USER + GMAIL_APP_PASSWORD in `.env`
- Storage: `cache/memory.db` — `scrapes` (raw pages, 3-day TTL), `extractions` (LLM cache),
  `event_state` (seen history), `events` (latest crawl per city), `crawls` (freshness)
- Seen events: `sqlite3 cache/memory.db "SELECT fingerprint, seen_date FROM event_state WHERE seen_date IS NOT NULL ORDER BY seen_date DESC LIMIT 20"`;
  reset with `UPDATE event_state SET seen_date=NULL`
