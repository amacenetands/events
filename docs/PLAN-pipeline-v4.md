# Pipeline v4 — design proposal

Status: proposal, 2026-12-12. Based on the bugs found while cross-checking our DB against news coverage (docs/PLAN-media-sources.md) and the root-cause notes from the fix pass. Nothing here is implemented yet.

## 1. Why bugs keep recurring

Each fix this session was local (a cards adapter, a date regex, a classify rule), but they fall into **seven failure classes**. Each class comes from a design assumption, so new venues keep hitting the same ones.

| # | Failure class | Examples (2026-12) | Design assumption behind it |
|---|---|---|---|
| F1 | **Listing hides events or sessions** | RI `/whats-on` renders 0 events (3 → 32 via sitemap). RMG "See all" is client-side JSON (43 → 189). Design Museum future-exhibitions page. Horniman "load more", British Library and Tate Britain page 2+, NMM Play Tuesdays only in the sitemap | One entry = one URL (`config.py:259`). No discovery stage: no pagination, load-more, sitemap or API probing |
| F2 | **LLM mis-segments flattened page text** | Half Moon: Snow Queen given Gifts' and Twinkle's dates. Fulham Palace title taken from the blurb, cards dropped. Design Museum cards dropped, titles cut. Vortex, Ciné Lumière and Open City rows dated the crawl date | 260 of 331 live venues send the whole reduced page to the LLM, which has to find card boundaries itself. Adapters are all-or-nothing (80% dated rule, `adapter_source.py:59`) |
| F3 | **No grounding or plausibility check** | Family show at 23:30. Undetermined dates fall back to `date=today` silently (`build.py:190`). Mass "crawl-date" rows go unnoticed | Nothing between build and store checks LLM output against the page, or checks values for sanity |
| F4 | **Venue default stored as a fact** | Rave → "exhibition". Museum play sessions → exhibition/theatre. Kids lectures min_age 13 | `category_hint` is copied into `category` with no record of where it came from (`build.py:83-92`). `classify` has to guess when to override it, with per-venue-type exceptions (`classify.py:240-255`) |
| F5 | **Venue identity is a free string** | "Pirate Snow Ball" vs the museum row not merged. Zippos "Hampstead Heath" → "Hampstead Theatre". Gingerbread City → "Garden Museum". Extra pages show up as fake venues ("Design Museum Future Exhibitions") | No venue registry (ids, aliases, domain, geo). Dedup and mapping compare names by substring |
| F6 | **Dedup is a pile of ad-hoc passes** | 6 passes in `tidy.dedupe_cross_source` (title+date, untimed vs timed, same slot, same venue+day, own run, media attach), each added for one bug | Rows are dropped, not clustered. No single matching score. Provenance was bolted on (`also_in`) |
| F7 | **Silent recall loss** | Woolwich Works never configured; its events reached us only via Primary Times. Southbank blocked, likewise only via the aggregator. NMM missed 9 family series, which only news coverage revealed | Health checks only fetch status. No signal for "venue seen only via aggregator or media", or for event counts dropping |
| F8 | **Date grammar patched one case at a time** | "Opens X – Until Y", "Now until – 23 Dec", `_fix_pm_typo` | `dates.py` regex accretion. Each new phrasing is a code change |

## 2. Proposed architecture

```
 registry ─┐
           ▼
 ① DISCOVER ──► ② FETCH ──► ③ SEGMENT ──► ④ EXTRACT ──► ⑤ VALIDATE ──► ⑥ RESOLVE ──► ⑦ PUBLISH
 frontier of     cache +      DOM blocks /    structured    grounding +     observations    query /
 URLs per        change       feed items /    first, LLM    plausibility    → clusters      digest
 source          detection    API records     per segment   + field         (canonical
                                                            provenance      events)
                       ▲                                         │                 │
                       └──────────── ⑧ COVERAGE MONITOR ◄────────┴─────────────────┘
```

### 2.1 Registry: separate *venue* from *source* from *page* (fixes F1, F5)
- `venues.yaml`: `id, name, aliases[], domains[], geo, borough, tags, kind`. One row per real place. Seed it from the current `sites/*.yaml` names, existing aliases and Wikidata/OSM.
- `sources.yaml`: `id, kind (venue_site | organiser | aggregator | council | ticketing | media | newsletter), trust tier, discovery[], extractor, venue_binding (fixed venue_id | per_record)`.
  - One source can have many entry points, for example Design Museum current page + future page + talks.
  - An organiser (Big Fish Little Fish, Raver Tots) is `per_record` and must resolve against the registry or create a *venue candidate*.
- **Migration:** a script splits today's `VenueConfig` mechanically. `about`, `hint`, `health` and `fix` stay with the source.

### 2.2 Discovery stage (fixes F1, part of F7)
- Discovery strategies are pluggable and tried in order, with the result recorded per source:
  1. known platform API: Spektrix, Ticketsolve, Tribe, RMG-style JSON;
  2. `sitemap.xml` filtered by pattern and ordered by `lastmod`;
  3. RSS/Atom/ICS feeds;
  4. listing pages + pagination / "load more" (`?page=N`, `data-next-page`) up to a cap;
  5. browser render as a last resort.
- Output: a **URL frontier** of event detail pages plus listing pages, each with a content hash. Unchanged pages skip extraction, which pays for crawling more detail pages.
- Auto-probe on `/new-city` and in health triage: sitemap, feed, wp-json, ICS, page 2. Today this is done by hand per venue.

### 2.3 Segment before extracting (fixes F2)
- **Segmenter:** find repeated sibling DOM subtrees, i.e. card grids with the same tag/class signature ×N. Emit one segment per card with a stable id. If a card holds session rows, emit them as sub-segments. This generalises the Half Moon `session:` fix.
- **Extraction cascade per segment:** JSON-LD / API → declarative adapter (selectors) → **LLM on a single segment**, not the whole page.
  - A per-segment LLM call cannot bleed dates between cards.
  - It is cached by segment hash, so it is cheaper on re-crawls.
- **Adapters become partial:** a `Rec` can carry venue, category, audience and age (started in the fix pass). Records missing a date fall through to the LLM *individually*, instead of the whole adapter being rejected.

### 2.4 Validate: grounding + plausibility + field provenance (fixes F3, F4)
- **Grounding:** the title must appear in the segment text, and the date string must appear within N chars of it. Otherwise flag the row and drop it or retry it.
- **Plausibility rules:**
  - kids/family start time outside 08:00–20:00 → suspicious;
  - more than 50% of a source's rows on the crawl date → source-level alarm;
  - a run longer than 18 months, an end before the start, or a weekday mismatch → flag.
- **Typed field provenance:** each of `category`, `audience`, `min_age`, `time` stores `{value, origin: stated | structured | title_kw | llm | venue_default, confidence}`.
  - The classifier becomes **precedence resolution**: stated > structured > title_kw > llm > venue_default. It no longer overwrites values.
  - Per-venue-type override hacks (`classify.py:240-255`) disappear.
  - Add an `activity` category (play sessions, soft play, clubs) so museum sessions stop being forced into exhibition/workshop/theatre.

### 2.5 Resolve: observations → clusters (fixes F5, F6)
- Store **every source row as an observation**: `obs(source_id, url, fetched_at, fields+provenance, raw evidence)`. Never drop rows before resolution.
- **Venue resolution** via the registry: aliases, domain of the event URL, geo/postcode, then `venue_candidate`.
- **Event resolution:**
  1. deterministic keys: canonical URL, ticket ids (Eventbrite, Spektrix, Ticketsolve), outbound link equality;
  2. blocking on `(venue_id, date ±1)`;
  3. score = title similarity (squashed core plus token-set) + time + kind;
  4. auto-merge above the high threshold; send the ambiguous band to an LLM judge, cached and logged to a gold pair set.
- **Cluster representative:** fields chosen per field by source trust tier (venue > organiser > ticketing > council > aggregator > media) and provenance. `also_in` becomes simply "the other members of the cluster".
- This replaces all 6 tidy passes with one model, which we can test from gold pairs, not from incident-driven unit tests.

### 2.6 Coverage monitor (fixes F7)
New health signals per venue, written to `validate_venues --triage`:
- **aggregator/media-only:** clusters at a registry venue with no observation from that venue's own source. That means the venue crawl is missing or broken (Woolwich Works, NMM).
- **count drift:** this crawl's event count vs the trailing median for the source; a big drop → `health.issue: regression`.
- **frontier gap:** sitemap event URLs with no extracted event (RI, Play Tuesdays).
- **external gap:** weekly SerpApi Google Events plus the media missed report.

### 2.7 Date/time normalisation (fixes F8)
- Keep the deterministic parser, but drive it from a **phrase corpus**: every `raw_date` seen across all sites, deduplicated, about 5k phrases, as a regression set.
- Unparsed phrases go to an LLM normaliser that returns ISO plus the matched substring. The result is cached per phrase and reviewed weekly into grammar rules.
- New phrasings stop being silent bugs: they are reported as "unparsed phrases this crawl".

## 3. Rollout (each step shippable alone)

| Step | Change | Size | Payoff |
|---|---|---|---|
| 1 | Validation: plausibility rules + crawl-date alarm + "aggregator/media-only venue" and count-drift signals in triage | S | Catches F2, F3 and F7 bugs automatically (would have flagged Half Moon, Vortex, Ciné Lumière, Woolwich Works, NMM) |
| 2 | Multi-entry sources + discovery (sitemap/pagination/load-more probes, frontier + content hash) | M | F1. Horniman, British Library, Tate Britain, RMG and RI without per-venue code |
| 3 | DOM segmenter + per-segment LLM + partial adapters | M | F2. Biggest accuracy lever; 260 venues affected |
| 4 | Venue registry (ids/aliases/domains/geo), seeded from sites + media | M | F5. Prerequisite for 5 |
| 5 | Observations/clusters store, replacing tidy passes; gold pair eval | L | F6. Clean provenance, one tunable matcher |
| 6 | Field provenance + precedence classifier + `activity` category | M | F4 |
| 7 | Date phrase corpus + LLM normaliser fallback | S–M | F8 |

Steps 1 and 2 are cheap and catch most of the current bug classes. Steps 3–5 are the real redesign. They can land behind a flag, with old and new compared on the gold sets (`cache/eval.jsonl`, venue gold, media gold pairs).

## 4. Risks
- **LLM cost** of per-segment extraction. Mitigate with segment-hash caching and content-hash skips; most segments don't change between crawls.
- **Registry upkeep.** Mitigate with auto-seeding and the venue-candidate queue, plus human review in triage.
- **Migration churn** in `sites/*.yaml`. A mechanical splitter script plus a schema validator. Keep the `VenueConfig` loader as a compatibility shim for one release.
