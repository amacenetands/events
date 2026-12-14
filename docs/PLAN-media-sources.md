# Plan: media and aggregator sources + cross-source merge

Status: proposal, 2026-12-12. Research came from 5 subagents (event tracing, outlet survey, Royal Institution and science, state of the art, codebase map). The candidate list is in `docs/media-outlets.yaml`.

## 0. What the two seed events showed

| Event | In DB? | Problem |
|---|---|---|
| The Snow Queen of Spitsbergen, Half Moon Theatre, 9–12 Dec 2026 | yes (Half Moon venue) | **Wrong dates**: DB has 12-05, 12-09, 12-19 and 2027-01-16, but the real run is 9–12 Dec. The row is tagged `theatres` only and is missing `family`, even though the audience is `kids`. |
| Big Fish Little Fish snowball family rave, London Museum Docklands, 12 Dec 14:00 | yes | Classified `category: exhibition` when it should be music/activity. |
| Royal Institution family lectures | 3 rows | `/whats-on` renders no event list. At least 7 kids events are missed (Family Fun Days, `(family)` lectures, holiday workshops). |

**Lesson**: niche events are often already on a crawled venue page, and are lost to extraction or classification errors. Media sources help in two ways: (a) **recall** for venues we don't track, and (b) **QA**. A media mention that conflicts with our row (date or category) flags an extraction bug.

Mainstream outlets (Time Out, Londonist, Mumsnet, Kids Pass) did **not** cover either seed event in 2026. The sources that did were the **organiser** (bigfishlittlefishevents.com), the **council listing** (towerhamletsarts.org.uk), **per-performance aggregators** (oazis.app, huddlepin.com), press-release-fed sites (parents-news.co.uk, londonxlondon.com) and small blogs (loureviews.blog). The niche lives in organisers, councils and aggregators, not in big media.

## 1. Quick fixes (config + small code, no new architecture)

1. **Royal Institution**: switch to follow-links over detail pages (`follow.detail: labeled_dates`). Each event page has a Date/Times/Price/Audience/Type block. Discovery goes through `sitemap.xml` (`/whats-on/<slug>`), which needs the new `follow.from: sitemap` option (see §3.4). Filter on Audience = "Children 12 and under | Families", the `(family)` suffix, and `family-fun-day-*`. Tickets are on Eventbrite, whose JSON-LD can be used for enrich.
2. **Half Moon dates**: debug the detail/date parse (likely the schools performances and the public performances get mixed up). Add the venue to the gold set.
3. **Half Moon tags**: add `family` (it is a children's theatre).
4. **Category for "rave" / "disco" / "party" + kids**: classify as music/activity, not exhibition. Add a classify rule and a gold case.
5. **New science venues missing from sites**: Francis Crick Institute, ZSL London Zoo, Grant Museum (UCL), STEMettes. Crick, ZSL and Grant returned 403 or Cloudflare to curl, so `health` triage is expected.

## 2. Source tiers (what to add)

Each source gets a new `source_type` in `sites/*.yaml`: `venue | organiser | council | ticketing | aggregator | media | newsletter`.

| Tier | Sources | Access | Role |
|---|---|---|---|
| A. Structured listings | Eventbrite London kids/family, Skiddle (API key), AllEvents London kids, Meetup family, Fever (ItemList → detail), Billetto | Event JSON-LD, existing `jsonld` source | Canonical-ish events from small organisers |
| B. Organisers | Big Fish Little Fish `/events-region/uk/`, plus other promoters found in tier C/D (discovery loop, §5) | HTML cards / JSON-LD | Recurring niche series across many venues |
| C. Council / civic | Tower Hamlets Arts (already crawled; add the family category `?cat=44`), Royal Parks, GLA `london.gov.uk/events`, borough what's-on pages, libraries | HTML adapter | Free and community events |
| D. Media (RSS) | Secret London `/feed/`, Londonist `/feed` (HTML is behind Cloudflare, the feed is 200), IanVisits, London Mums Magazine, Families Online, Mini Travellers, MyLondon `/rss.xml`, Hackney Citizen, Evening Standard `/going-out/rss`, Parents News, London x London | RSS → listicle extractor | **Leads only**: resolve to the canonical URL |
| E. Listicle pages (no RSS) | Time Out Kids, DesignMyNight family, Kidrated seasonal, bablands, Citizen Femme, LouReviews seasonal | HTML → listicle extractor | Leads only |
| F. Per-performance aggregators | oazis.app, huddlepin.com | HTML | Gap-finder and QA. Oazis links to the official page, Huddlepin does not, so Huddlepin is low priority |
| G. Newsletters | The London Scoop, Time Out Kids newsletter, venue newsletters (RI, London Museum, Half Moon …) | Dedicated Gmail inbox → reducer → listicle extractor | Earliest announcements, with links to the canonical page |
| H. APIs (evaluate) | Data Thistle (UK feed, quote needed), Ticketmaster Discovery (free key), SerpApi `google_events` (gap report) | REST | Coverage benchmark, not a primary source |
| Skip | Facebook (no public event API), Instagram, TikTok, X, Nextdoor, WhatsApp, DICE (nightlife), Visit London (Cloudflare wontfix), dead sites (littlelondonmagazine, childfriendlylondon) | — | Facebook coverage can come in indirectly via AllEvents |

## 3. Pipeline changes

### 3.1 Data model
- `VenueConfig.source_type` (default `venue`). Existing `type: aggregator` rows map to it.
- `Event.provenance: list[{source, source_type, url, title, seen_at}]`, which replaces the single `source` for display. Keep `source` for the winner.
- `Event.status: confirmed | lead`. A **lead** is an event mentioned by media or newsletter that has not been matched to a canonical record.
- `Event.canonical_url`: the official venue or ticket URL, once resolved.

### 3.2 Listicle / lead extractor (`src/sources/media.py`)
1. Input: an RSS item or listicle page, plus `published_at`.
2. Prefilter: keep items mentioning kids/family/children/half-term/ages, or with a known family venue in the text (cheap keyword and venue-alias pass, no LLM).
3. Chunk by heading or list item. The LLM returns an array of `{title, venue?, date_text?, time_text?, price_text?, age_text?, links[], evidence_quote}`. Every field is nullable. The prompt carries the publish date so relative dates ("this Saturday") resolve correctly.
4. **Link-follow**: strip utm params, resolve redirects (Vuelio and affiliate trackers), and classify each outbound link: known venue domain → the canonical event page; ticketing domain → ticket page; else ignore. Fetch the canonical page with the existing detail fetcher and extract from there. The media text only fills gaps.
5. Output: RawEvents with `source_kind="media"` and `status=lead`.

### 3.3 Cross-source merge (extend `src/tidy.py`)
Precedence: **venue > organiser > ticketing > council > aggregator > media/newsletter**. A lower tier never overwrites a non-null field from a higher tier. It may only fill nulls and append to `provenance`.

1. **Deterministic keys**: same `canonical_url` (normalized via `src/normalize/urls.py`), the same ticket ID (Eventbrite, Ticketsolve or Spektrix id), or a media outbound link that equals a canonical event URL → attach.
2. **Block**: `(venue_id, date ±1 day)`. For venue-less leads, block on `(title_norm tokens, date)`. A venue alias table (Half Moon / Half Moon Young People's Theatre; Museum of London Docklands → London Museum Docklands) is needed and can be seeded from sites names plus Wikidata.
3. **Score**: rapidfuzz `token_set_ratio` on titles normalized by stripping venue names, years and words like "tickets", "family" and "(family)". Extend the existing `_merge_same_slot` distinctive-word logic, plus time proximity. ≥0.85 auto-merge; <0.55 keep separate; the band in between goes to an LLM judge (qwen, Haiku fallback), cached in `extractions`.
4. **Series safety**: never merge across different dates or instances. Collapse per-performance aggregator rows (Oazis) into the canonical run's sessions.
5. **Orphan leads**: shown only when title, date and venue are all present, flagged "unconfirmed". Matching re-runs on every crawl. If a lead's venue isn't in sites, it becomes a **venue candidate** (§5).
6. **Conflict QA**: when a merged lead disagrees with the canonical row on date or category, write it to `cache/conflicts.jsonl` and surface it in the `validate_venues --triage` report. This would have caught the Half Moon dates.

### 3.4 Fetch / discovery
- `follow.from: sitemap` (+ `lastmod` incremental): needed for RI, and useful for any venue whose listing is JS-only.
- RSS source kind (`extract: [rss]`): fetch the feed, take items newer than the last seen GUID, and pass them to the media extractor.
- Content-hash skip: skip the LLM when the reduced text is unchanged.

### 3.5 Ranking and query
- `rank.py`: a small capped boost by the count of distinct `provenance` outlets (buzz signal).
- Digest: show "also in: Secret London, Londonist" as links.
- `/events` filter `--status lead` to show or hide unconfirmed events.

## 4. Evaluation
- Gold pairs: ~200 labelled (same/different) pairs from the first media crawl. Track **merge precision** first, because a false merge hides a real event.
- Recall probe: each weekend, run SerpApi `google_events` with "kids events London" and diff against the DB. Missing venues go into the venue-candidate queue.
- Add the seed events (Snow Queen, BFLF rave, RI family lectures) to the gold set as regression cases.

## 5. Discovery loop (venue candidates)
Unmatched leads with a resolvable official domain not in `sites/*.yaml` → `cache/venue_candidates.jsonl` (domain, sample events, outlets citing it, count). A weekly review feeds the `/new-city`-style add-venue flow. This is how organisers like Big Fish Little Fish get found automatically.

## 6. Rollout order
1. §1 quick fixes (RI sitemap follow, Half Moon dates and tag, rave category). *Small, immediate value.*
2. Tier A JSON-LD listings (Eventbrite kids, AllEvents, Skiddle key) plus the `source_type` and `provenance` model plus deterministic-key merge.
3. Tier B/C organisers and councils (config only).
4. RSS source plus the listicle/lead extractor plus fuzzy/LLM merge plus conflict QA (Tier D/E).
5. Newsletter inbox (Tier G).
6. Gap report via SerpApi or Data Thistle trial; discovery loop.

## 7. Risks
- **Copyright**: store facts and links only, never article text beyond a short evidence quote.
- **ToS**: no Facebook or Instagram scraping. Eventbrite and AllEvents come from public pages with JSON-LD, at a polite rate.
- **Bot blocks**: per memory, fake-Chrome headers cause blocks, so use the project's plain UA and the retry path.
- **Noise**: aggregators such as Extra Chill and Techno Airlines carry wrong venues, so they are excluded.
