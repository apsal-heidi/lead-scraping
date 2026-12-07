# Development log: Germany lead pipeline

Record of how the lead pipeline was built: the timeline, the design choices and their alternatives, the bugs and what they taught us. The spec is `PLAN.md`; scoring is in `docs/scoring.md`. Commit hashes refer to `main`. Items marked **(session)** are decisions from the 3 Dec 2026 working session; those not yet committed say so.

## 1) Overview

- Goal: a Germany-wide list of B2B leads (property managers and housing companies) for Heidi Systems, each researched for the ten Criteria-sheet KPIs. Every KPI value carries a URL and a verbatim quote.
- Two stages: Stage 1 collects and filters leads (Overture Places, OpenStreetMap, association directories, web-search fill). Stage 2 researches them (own-site crawl, one structured extraction call per lead, code checks, Deep pass, reviews, scoring, call notes).
- Quality over count: no lead is dropped for quality; scores guide sales. A wrong fact is worse than a missing one.
- SQLite is the master copy. CSV export (Google Sheet upload by hand; the sheet writer is deferred). Contact data stays local; LinkedIn is never fetched.
- Models: OpenAI for extraction (structured output), name and review classification, and search. Search backend choice (OpenAI `web_search` or Serper) is still being decided; OpenAI is the default in code.
- Most of the early work went into checks and matching, not model prompts. Most bugs were in quote matching, page layout, and where data gets replaced or deduplicated.

## 2) Timeline

All dates from git (author dates) unless marked **(session)**.

**2026-12-02**

- `d4c8688` Plan for the Germany expansion: KPIs from the Criteria sheet, Fit/Access scoring, call notes, Overture discovery, pilot milestones. Draft spec, based on the Berlin prototype's lessons (the case study is a reference only; the code is not ported).
- `8717a2e` M0: pipeline modules, 289 offline tests, end-to-end run on toy data (Hamburg-Altona). Modules: discovery, directories, crawl, checks, extract, search, reviews, score, notes, export, pipeline. Integration fixes: search-result pages count as evidence; contact details come from the blocks after the card's reference block.
- `a8663fe` Pilot fixes: card quotes spanning several blocks (name, role, phone) are matched against the reference block plus up to four following blocks; website-check exclusions only from the lead's own site; parked pages never count; dead own site triggers a web search; Deep pass uses a thread pool with one connection per lead.
- `6662fb3` M1/M2: name classifier for borderline names (`classify.py`, code guards on broker and not_property_manager), personal-number rule (mobile or labelled Durchwahl/direkt only), sample step and `--sample` filter.
- `b6bb8f2` Project moved to the repo root (the `lead-scraper/` folder removed). OpenAI key file read from the root (git-ignored).
- `0b987fb` M3/M3b: Hamburg pilot of 150 leads: 10 excluded by the website check, 140 researched, tiers A 1 / B 4 / C 135. 40 sales-test leads exported; Google reviews fetched for those 40. Fixes: conditional legal wording for KPI 5 becomes `found_indirect`; in-house billing wording; a duplicate "Fragen" line removed.
- `4a56f51` Sales sheet limited to A/B tiers; priority sample (association members, housing companies, managers); tier export over several samples with one row per company; page dates taken from the URL path when the page prints none.
- `1e128d3`, `0462d1e` monday.com CRM matching (domain, phone, name + postcode, name + city). First placed inside the pipeline, with research running on monday leads too and matching after scoring.
- `6285d1a`, `af5a38e` "Weitere Kontakte" column in the sales sheet: up to three more contacts, unconfirmed numbers marked as given with the name.
- `1ddc9bb` LinkedIn profile URLs for senior contacts (one web search per person; URL kept only if it is a `/in/` profile in the search trace and matches name and company). Hamburg test: 21 people searched, 5 profiles found.
- `fd0720b` ERP as KPI 8b under billing method (+5 Fit): fixed list of property-management software, code checks (not part of the company name, software wording for ambiguous names).
- `575a1ee` Deep pass: 7a own-site topic crawl (candidate URLs from home page, read pages and sitemaps, scored by path and link text, max 8 pages per lead); 7b gap search covers KPIs 1–8, 8b, 10 in Fit priority order. KPI 6 had been left out by mistake.
- `bde3e75` Gap search keeps association directory pages.
- `c68c252` monday moved out of the pipeline into `crm.py` (separate script); LinkedIn in the Deep pass (7c, up to 3 senior people); tenant reviews classified before scoring (complaint classifier, last 2 years only, KPI 9 +5 Fit); stricter checks (in-house provider needs meter-reading wording, association must be a membership, trainees count as staff, direct dial must be labelled in the stored quote).
- `b2001f4` PLAN updated to the above.

**2026-12-03**

- `b9d977b`, `e929278` Headless-Chromium (Playwright) fallback for JavaScript-only pages. Same rules as plain HTTP (robots.txt, per-host lock and delay, no clicks or forms, no downloads). Rendered page used only if it gives more blocks. `LS_BROWSER=0` turns it off.
- `3bb7325`, `f030eff` OpenStreetMap (Overpass) as the second Stage 1 source: one query per batch, cached raw JSON, retries 30 and 60 s, ODbL attribution in the module. Dedup rank prefers non-OSM rows so an OSM duplicate never replaces an Overture row.
- `c1c3d89` Association member lists become leads (source `directory`) when unmatched; `osm` and `fill` pipeline steps; web-search fill per postcode and term, only URLs present in the search trace.
- `fc84d7c` PLAN: association members, OSM and web-search fill as lead sources; browser fallback; sheet writer deferred.
- `795f789` Serper added as optional search backend (`--search serper` or `LS_SEARCH_BACKEND`). Per-process, per-thread temp files for cache writes (`core.atomic_write`).
- `5b76100` Serper query plan v2 (template queries per missing KPI, model writer at medium effort, refine round, selector sees up to 90 dated results). Long pages: page head, then KPI-keyword blocks with heading and following blocks. PDF columns decided per page. Quote matching drops line-break hyphens; fuzzy threshold 0.9 to 0.85. Control characters stripped before lxml.

**2026-12-03 (session)**: findings from the Serper comparison and extraction tests, not all committed.

- Serper v1 tested on Hamburg: 18 of 32 searches returned nothing. Cause: queries stacked `site:`, the full legal name and five terms. Google redirect links (`google.com/goto?url=...`) also unusable. Both fixed in v2 (`5b76100`).
- Three-round comparison on the same 33 Hamburg leads (committed in part, the comparison itself is not in git): Serper about 61 deep facts vs OpenAI about 57. Serper better on unit counts (13 vs 7 leads) and segments; level on metering; slightly behind on billing (7.3 vs 8.7 leads) and associations. Search cost per lead $0.052 (Serper) vs $0.079 (OpenAI). About half of Serper's evidence came from off-site pages (job boards, association pages, annual reports).
- User decision: use Serper if results are on par or better; quality of KPIs has priority over cost. Serper is not yet the default in code. **Superseded by the rerun below**: the earlier rounds were run before the deep-pass wipe fix (`b7986d4`), and they understated OpenAI's lead on billing.
- Search backend rerun with the fixed deep-pass extraction (33 leads; per arm one search run and two extraction samples, union reported). Columns: lead-KPI pairs (union); billing KPI 8 leads; tier A+B leads; search cost per lead.
  - OpenAI web search: 83 / 18 / 24–25 / $0.080 (gap $0.055 + LinkedIn $0.025, from the first pilot's full measurement; this run's searches were cached)
  - Serper, writer at medium effort: 73 / 12 / 24–25 / $0.045 (Google queries only $0.007; writer and refine reasoning tokens $0.027)
  - Serper, writer at low effort: 69 / 9 / 21–22 / $0.020
  - Serper was better on unit counts (KPI 1: 18 vs 15) and LinkedIn profiles (28 at medium, 26 at low, vs 21 for OpenAI); level on metering KPIs 5 and 6. OpenAI was clearly better on billing (KPI 8) and associations (KPI 10: 6–7 for Serper vs 10 for OpenAI).
  - Low writer effort cuts Serper's search cost by 55% but loses quality (KPI 8: 9 vs 12; tiers A+B 21–22 vs 24–25).
- Setting `LS_SERPER_EFFORT` added to choose the writer effort; default medium (commit `77ba3c2`, part of the record-cache key).
- Decision pending with the user: keep OpenAI web search as the default for the gap search, or use a hybrid (Serper at medium effort for LinkedIn, where it is better and cheaper).
- User correction: the priority KPI is remote metering (KPI 5, meter setup: remote-readable, read in person, retrofit planned). Billing (KPI 8) comes after it. The earlier search-backend conclusions weighted billing too heavily.
- Re-read of the 33-lead search comparison (fixed extraction, two extraction samples, union) on metering. Columns: KPI 5 leads / KPI 6 leads.
  - OpenAI (mini): 5 / 3
  - Serper, writer at medium effort: 6 (all 5 of OpenAI's plus 1) / 4
  - Serper, writer at low effort: 4 / 4
  - KPI 7 (contract end) found on 0 leads in every arm.
  - On the priority KPI, Serper at medium writer effort was on par or slightly better, at about 25% lower total cost ($0.116 vs $0.155 per lead with A+B). It was behind on billing (12 vs 17 leads) and associations.
  - The numbers are small (5–6 of 33 leads). The test ran before the topic-crawl change (`81165c2`) and the new Serper templates.
- Diagnosis of the Serper gap: of 21 lead-KPI pairs that OpenAI search found and Serper (low writer effort) missed, 12 were on pages Google never returned, 8 of them on the company's own site (about-us, privacy policy, Impressum, career pages, job PDFs).
- Fix, committed as `81165c2` ("Topic crawl: about, privacy policy and Impressum pages; Serper: targeted templates, writer model setting"): the own-site topic crawl now also fetches one about page, one privacy policy (names processors such as the metering service and the ERP vendor) and one Impressum (cooperatives name their auditing association) per lead. Page budget 8 to 10. Effect with OpenAI search and gpt-5.4-mini: 88 lead-KPI pairs vs 83 before; metering provider (KPI 6) 7 leads vs 3.
- Serper templates extended (`site:<domain>` queries, own-site job ads, billing words, association names) with writer examples; the writer model is configurable. Not measured: the 2,500 free Serper credits ran out mid-test (HTTP 400 "Not enough credits"), so the extended templates have no result yet.
- Alternative search APIs researched (no measurement): nothing cheaper with Google results than Serper ($0.30–1.00 per 1,000 queries). DataForSEO standard queue $0.60 per 1,000 (slow queue, $50 deposit). Own-index APIs (Brave, Exa, You.com, Perplexity, Tavily) $4–8 per 1,000. Google Custom Search closed to new customers (shutdown 1 Jan 2027). Bing Search API retired August 2025.
- Cheaper-model test (`gpt-6-luna`, OpenAI's recommended low-cost model, $0.10 / $0.50 per 1M tokens vs gpt-5.4-mini $0.75 / $4.50). 33 leads, two extraction samples, union reported. Columns: lead-KPI pairs / billing KPI 8 leads / tier A+B leads.
  - mini search + mini extraction: 88 / 17 / 24–23
  - luna extraction on mini's pages: 73 / 9
  - luna search + mini extraction: 73 / 11
  - luna search + luna extraction: 76 / 8 / 23–20
  - luna extraction at medium effort: 70 / 12
  - Cost per lead: mini setup about $0.124 (one read) and $0.155 (A+B); luna setup about $0.056 and $0.060.
- Decision: keep gpt-5.4-mini for search and extraction (quality first). Luna is cheaper but loses about 15–20% of lead-KPI pairs and about half the billing facts.
- Next step (planned, pending the user's go): A+B extraction with gpt-5.4-mini, one call plus split calls, union of the two. Expected about +20% lead-KPI pairs, total about $0.155 per lead.
- Extraction run-to-run variance (gpt-5.4-mini, low effort): on identical cached pages, KPI 5 ranged from 1 to 4 leads across runs. One tier-A lead's evidence was in the input every run but extracted in only 2 of 4 runs. Variance is larger than the backend difference.
- Long-page and PDF fixes listed above (`5b76100`) were tested on frozen pages.
- Bug found: the Deep pass calls extraction twice (topic-crawl pages, then search pages), and each call deleted all deep facts of the lead. Topic-crawl facts were wiped for every lead with search pages (0 survived on 25 leads). Fix: a call over a subset of pages replaces only facts from those pages. Committed as `b7986d4` ("Deep pass: a call over some pages no longer wipes the lead's other deep facts"). Measured on frozen pages, 33 leads, 2 runs each: 77–83 deep facts vs about 59 before the fix; tier A/B leads 24–25 vs 22.
- Extraction experiment on frozen pages (only the extraction setup varied, 2 runs per setup, 33 leads). Columns: lead-KPI pairs found per run; agreement between the two runs (Jaccard over lead-KPI pairs); union of both runs; cost.
  - A: one call, low effort: 69 and 64 pairs; agreement 0.77; union 75; $0.48
  - B: split calls (each long page alone), low: 67 and 67; 0.81; union 74; $0.78
  - C: one call, medium effort: 56 and 64; 0.67; union 72; $0.88. 4 calls failed (max_output_tokens: reasoning tokens use the 12k output budget)
  - D: split, medium: 66 and 68; 0.79; union 75; $1.41
- Decision: keep A (one call, low effort) as the default. Split calls and medium effort stay as off-by-default options (`LS_DEEP_SPLIT`, `LS_DEEP_EFFORT`). More effort or smaller inputs did not raise coverage.
- Regex-gated metering read (luna), uncommitted, not yet wired into the pipeline. Code picks keyword blocks (each hit plus one neighbour before and after; 24k chars per lead; metering words and providers ranked first). gpt-6-luna at low effort judges only those excerpts for KPI 5 (meter setup), 6 (provider), 7 (contract end), 8 (billing) and 11 (ERP). Facts stored with `pass='meter'` beside the deep pass. New code: `extract.build_meter_input`, `prepare_meter`, `extract_lead_meter`; `prompts.METER_GUIDE` (KPI text sliced from `FIELD_GUIDE`, so the two prompts cannot drift) and `METER_OUTPUT_SCHEMA`. Settings: `LS_METER_MODEL` (default gpt-6-luna), `LS_METER_EFFORT` (low), `LS_METER_CHARS` (24000).
- Test on the 33 pilot leads (frozen pages, lead-KPI pairs): one mini read 78 / 75; mini + mini 87 (KPI 5: 6 leads); mini + luna meter read 82 / 81 (KPI 5: 5 / 6); mini + mini + luna 90. On the metering KPIs (5, 6, 7, 8, 11 summed) mini + luna 38 / 34 vs mini + mini 37. Luna added no KPI 5 lead. It found 4 of mini's 5, and missed one whose block it was shown (model recall, not the regex). It found the pilot's first KPI 7 (provider switch announced). Of 9 facts luna added, 1 was wrong (security-deposit settlement read as in-house billing). Cost: luna about $0.0002 per lead with batch vs about $0.0085 for a second mini read with batch.
- **Search test on 78 unsearched Hamburg leads (pilot3), not committed.** Three arms, each with mini extraction and two extraction reads (union reported): OpenAI web search; Serper (new key) with gpt-6-luna as query writer at medium effort; Serper with gpt-5.4-mini as writer at medium effort. The selector stays on mini in both Serper arms. 5 leads with network errors were dropped from all arms; 73 compared.
  - Lead-KPI pairs (union): OpenAI 20, Serper + luna 23, Serper + mini 26.
  - KPI 5 (remote metering): 0 leads in every arm. The sample is small managers, 30 of them without a website, so this test cannot judge remote metering.
  - Billing (KPI 8): OpenAI 3 leads, each Serper arm 2. LinkedIn people: OpenAI 11, Serper + luna 15, Serper + mini 17.
  - Cost per lead with batch extraction: OpenAI $0.087 (web-search calls $0.061 of it). Serper + luna $0.031 (21.9 Serper queries = $0.022 at $1 per 1k; luna writer tokens tiny; mini selector most of the rest). Serper + mini about $0.060 after correcting for cache: it reused the luna arm's cached Serper results, so its own count of 8 queries per lead understates it. The mini writer at medium effort spends about $0.026 per lead on reasoning output.

**2026-12-07**: decisions and the search-cost test.

- KPI changes approved (PLAN `8d9e9bc`, `a50256a`): brokers kept in tier C with a sister-firm relation; KPIs 12–15 (digitalisation, cities active, ownership, legal history) with 0 Fit points and cited third-party sources; leads owned by VC- or PE-funded acquirers (Buena, Theo, Erste Hausverwaltung/Odevo, COTINGA) forced to tier C, because they usually buy metering by tender; guessed e-mail (step 8b) for the second round of contact, never part of Access. Not built yet.
- Search backend: OpenAI only. Serper code removed (`2a7eb3e`).
- gpt-5.4-mini runs one web search more than `max_tool_calls` (cap 1 → 2, 2 → 3, 3 → 4); gpt-6-luna keeps to the cap. Caps are now per step (`search.STEP_CAPS`, `LS_CAP_<STEP>`).
- LinkedIn: public profile links (own pages, search traces) for every contact first; explicit search only for senior people; one gpt-6-luna call per lead by default (`a0ce3ec`).
- Search test on the 33 pilot leads (`data/compare/eff6`, not in git). KPI 5 leads / billing / lead-KPI pairs / LinkedIn / search cost per lead:
  - A, mini gap cap 3 + per-person mini LinkedIn: 7 / 12 / 80 / 26 / $0.128
  - D, same gap search repeated + per-lead luna LinkedIn: 4 / 12 / 80 / 34 / $0.070
  - B, mini gap with fewer searches: 5 / 12 / 73 / 25 / $0.066
  - C, luna gap search: 4 / 11 / 76 / 30 / $0.035
  - The same gap search found KPI 5 for 7 and then 4 leads; 8 leads across the 4 runs, 3 in every run. One search run finds about half of what is findable, so model differences are within noise.
- Historical threshold raised from 2 to 5 years; historical facts appear in the call notes as "Historisch (…), bitte prüfen" when the KPI has no current fact (`d775705`). 19 facts on 13 Hamburg leads were demoted under the old rule and need one re-read.
- Luna metering read removed (it added 3–4 pairs, no KPI 5 lead, and a third model call); the wider KPI keyword regex and the soft-hyphen fix stay.
- M4b final test run decided: Köln, Düsseldorf, Hilden, Langenfeld, large cities first; deep research on a sample of 250 leads.
- Overture places licence checked: CDLA-Permissive-2.0, and Apache 2.0 for Foursquare-sourced places since the September 2025 release; no ODbL.

## 3) Design decisions

| Decision | Alternatives | Why | Tradeoff |
|---|---|---|---|
| Overture Places bulk data for discovery (`d4c8688`) | Google Places Text Search (60-result cap per query, per district); scraping directories | Free; one national query per release; no per-query cap (Berlin test: 87% of Google candidates also in Overture) | Licence unclear (CDLA-Permissive vs ODbL, open question); category cannot separate brokers; no ratings or reviews |
| Stage 1 before Stage 2; exclude by name, then by website check (PLAN 4.3, 5.1) | Research everything immediately | Cheap exclusion before any paid step; the website check catches names that hide non-targets | Two places decide exclusion (name rule, website check) |
| Lead never dropped for quality; Deep pass on every non-excluded lead (PLAN 1, 5.0) | Drop low-Fit leads | Sales decides with scores; precision over recall; the case study's breadth-first approach cost time | More paid calls per batch; budget is a safety stop only |
| Code checks, no model reviewer (PLAN 6 row 1) | A second model reviews each fact | Case-study reviewer cost about 7x more and rejected good facts over wording | Checks are rules that must be maintained; several bugs were in those rules |
| Model returns ref and short quote; code slices the stored evidence from the page (PLAN 2.2, `checks.py`) | Store the model's own text; exact match only | Stored text is always real page text; fewer repair calls | Fuzzy matching thresholds need tuning; page layout bugs show up as false rejects |
| Fuzzy quote match at 0.85, numbers always exact (`checks.py` FUZZY_MIN) | 0.9 (earlier), exact only | Quote-not-found rejections fell from 21 to 8–12 after hyphen fix and threshold change | More borderline matches; numbers carry the precision |
| Structured Outputs with strict schema (PLAN 5.1 step 3) | Free JSON with repair calls | Case study had 15 of 35 calls as repairs | Schema must be kept in step with prompts |
| Short one-page field guide (`prompts.py`) | Long per-KPI prompt | Long prompt made the model skip fields it had described | Less guidance on edge cases; those go into code |
| Long pages: page head, then keyword blocks with heading and following blocks, then document order (`5b76100`) | First N characters only | Evidence deep in magazine PDFs was cut | Keyword choice decides what the model sees |
| Per-page decision for two-column PDF layout (`5b76100`) | One decision per document (30% two-column threshold) | A report averaged 27% two-column lines (under the threshold) while 13 of 41 pages were two-column | Layout heuristic per page; still a heuristic |
| Fit and Access as two scores (PLAN 2.4) | One combined score | A big manager with only an info@ address would look as good as a reachable building manager | Two numbers to explain on the sheet |
| Target the building manager for every management type, including own stock; no size dependence (PLAN 2.4) | Owner or CEO as contact; size-based Access | The person who feels the metering pain day to day is the building manager, not the board | Small firms where the owner is also the manager get 70 points |
| Segment is a gate for tiers A/B, not points (PLAN 2.4) | +25 for "manages apartments" | Case study: almost every lead had it; it separated nothing | Leads without a found segment land in C |
| SQLite master copy; sheet rebuilt from it (PLAN 5.3) | Sheet as master; Sheets API writes during runs | Resumable, offline rebuild; no sheet writes mid-run | Sheet writer deferred (3 Dec); CSV upload by hand for now |
| Search returns URLs only; snippets are never evidence (`search.py` docstring, PLAN 6 row 16) | Trust snippets; search-answer text as facts | Prevents facts from search snippets that the page does not contain | Each search hit costs a page fetch |
| Deep pass: own-site topic crawl first (7a), then search for missing KPIs (7b) (`575a1ee`) | Web search first for all KPIs | 83% of facts found by search were on the lead's own site, on pages the first crawl skipped; crawl has no API cost | About 190 lines of crawl logic; 8-page cap per lead can miss pages |
| OpenAI `web_search` as default backend (`search.py`) | Serper (Google results via API) | Existing and tested; Serper v1 was poor | OpenAI costs more per lead ($0.079 vs $0.052) |
| Serper as optional backend, adopted if on par or better (`serper.py`, session) | Keep OpenAI only | v2 about equal in facts (61 vs 57), better on units and segments, cheaper per lead; quality first per user | Behind on billing and associations; half of evidence off-site; second query-writing model call per step. The rerun after the wipe fix changed the picture: OpenAI leads on billing and associations (see rerun) |
| Serper writer effort set by `LS_SERPER_EFFORT`, default medium (`77ba3c2`) (session) | Fixed low effort (cheapest) | Low effort saves 55% of Serper search cost but drops KPI 8 from 12 to 9 leads and tiers A+B from 24–25 to 21–22 | Medium costs about $0.025 more per lead than low |
| Own-site topic crawl also fetches one about page, one privacy policy and one Impressum per lead; page budget 8 to 10 (`81165c2`) (session) | Rely on search to find these pages | Half of the Serper gap sat on the company's own site, on pages Google did not return; the privacy policy names processors and the Impressum names auditing associations | Two more page fetches per lead; budget raised from 8 to 10 |
| Keep gpt-5.4-mini for search and extraction; luna not adopted (session) | gpt-6-luna for cost ($0.10 / $0.50 per 1M tokens vs $0.75 / $4.50) | Luna cuts cost per lead by about half but loses about 15–20% of lead-KPI pairs and about half the billing facts; tested per role (search and extraction separately, then crossed) | Higher cost per lead; quality first per user priority |
| Gap search: OpenAI web search kept as default; hybrid under review (Serper medium for LinkedIn) (session, pending) | Serper for all search; Serper low effort | Priority is remote metering (KPI 5), where Serper medium is on par or slightly better and about 25% cheaper; OpenAI is better on billing (KPI 8) and associations, which rank after metering; Serper better on units and LinkedIn at lower cost | Two backends to maintain if the hybrid is chosen; numbers are small (5–6 of 33 leads on KPI 5); user decision pending |
| Short template queries with German KPI vocabulary, refine round (`serper.py`, session) | Model writes queries alone; long stacked queries | v1 stacked `site:`, full legal name and five terms; 18 of 32 searches empty | Vocabulary list must be maintained per KPI |
| monday.com matching as a separate script (`crm.py`, `c68c252`) | Matching inside the pipeline | Research stays independent of the sales CRM; no double calls through the export filter | Manual step; the monday export stays local |
| LinkedIn: only profile URLs that appear in search results, never fetched (`linkedin.py`) | Scrape LinkedIn; use LinkedIn for phones and e-mails | LinkedIn terms forbid automated access; contacts come from the company's own pages | Few profiles found (5 of 21 people in Hamburg test) |
| Tenant concerns: keyword filter, then small-model complaint classifier, last 2 years only (`reviews.py`) | Keywords alone; all reviews | Keyword hits alone include non-complaints; old complaints are stale | Google Places cost; only sales-test leads for now |
| OSM and association member lists as extra sources (`osm.py`, `directories.py`, `c1c3d89`, `3bb7325`) | Overture only | Recall; directories are authoritative for membership | ODbL attribution must travel with any published export |
| Headless browser only as fallback for JS-only pages (`crawl.py`, `b9d977b`) | Browser for every page | Cost, speed, robots compliance; plain HTTP works for most sites | Extra dependency (Playwright, Chromium) |
| Per-process, per-thread temp names in `atomic_write` (`795f789`) | File locks; a single writer process | Simple fix for the cache race | None significant |
| Robots.txt respected; IVD skipped (PLAN 4.2, 6 row 22) | Ignore robots for directories | Legal and ethical; IVD disallows automated access | Some sources not covered |
| Extraction via Batch API (PLAN 5.2) with sync calls for search | Sync calls for all | About half price for extraction | Two code paths (sync and batch) |
| One extraction call per lead at low effort as default; split calls and medium effort off by default (`LS_DEEP_SPLIT`, `LS_DEEP_EFFORT`) (session) | Split each long page into its own call; medium effort | Frozen-page test: split and medium did not raise coverage (union 74–75 vs 75 for A) and cost 1.6–2.9x more ($0.78–1.41 vs $0.48 for 33 leads) | Run-to-run disagreement (about 20%) remains; the lever left is running twice and taking the union (open question) |
| Replace scope of a deep extraction call limited to the pages it read (`b7986d4`) (session) | Replace all deep facts of the lead on each call | Two calls per lead (topic-crawl pages, then search pages) must not erase each other | Facts from a re-run only replace facts from the same pages |
| Expanded KPI keyword regex for long-page selection: remote-reading terms (fernauslesbar, Fernauslesung, Verbrauchsausstattung, Funk but not Funktion, UVI, Umrüstung, Hausgeld, etc.); Impower and Alco added to the ERP list (found in a job ad) (`extract.py`, `prompts.py`, session, uncommitted) | Old regex | Half of accepted KPI 5 quotes did not match the old regex, so long-page selection could drop remote-metering passages | No measurable change on this 33-lead set (few pages overflow the budget) |
| Regex-gated metering read by gpt-6-luna at low effort as a separate pass (`extract.py`, session, uncommitted) | Second full mini read for KPI 5 (about $0.0085 per lead with batch) | Luna read costs about $0.0002 per lead with batch; it found a KPI 7 fact the mini runs missed | Luna added no KPI 5 lead and one wrong fact in 9 added; second mini read gave more pairs (87) and 6 KPI 5 leads |
| Contact data and names stay local; never in git or logs (PLAN 5.3) | Keep contacts in repo | Personal data; sales outreach needs its own legal basis | Sales sheet is a manual copy |

## 4) Bugs and lessons

Each entry: symptom, cause, fix, lesson.

1. **Contacts lost where a card spans blocks** (`a8663fe`). Symptom: name, role and phone of one card not matched as one contact. Cause: the quote was matched only against the reference block. Fix: match against the reference block plus up to four following blocks. Lesson: page layout is a sequence of blocks; a match can cross them.
2. **Good leads excluded by the website check** (`a8663fe`). Symptom: exclusions on wrong grounds. Cause: exclusion evidence came from other sites and from parked or placeholder pages. Fix: exclusions only from the lead's own site; parked pages ignored; "not_property_manager" rejected when the category or name says manager. Lesson: the exclusion path must be as strict as the fact path. Exclusion is a fact claim too.
3. **Leads stuck with a dead own site** (`a8663fe`). Fix: website search fallback. Lesson: a dead source is a state to handle, not a failure to ignore.
4. **OSM duplicates displaced Overture rows** (`c1c3d89`, `3bb7325`). Cause: deduplication picked the representative without knowing the source. Fix: source rank (`SOURCE_RANK`); a researched row always stays representative. Lesson: the choice of representative decides which data survives; make it explicit.
5. **KPI 6 missing from gap search** (`575a1ee`). Cause: a hand-written list of KPIs omitted one. Fix: list corrected. Lesson: derive such lists from one source (the KPI definitions) or test them.
6. **Gap search dropped association directory pages** (`bde3e75`). Cause not recorded in the commit. Fix: directory pages kept, with a test. Lesson: filters on URLs need a test per source type.
7. **Serper v1 returned nothing for 18 of 32 searches** (session). Cause: queries stacked `site:`, the full legal name and five terms; Google redirect links were unusable. Fix: short template queries per KPI, the company's short name, German vocabulary; redirect links dropped (`5b76100`). Lesson: search queries must be short; check result counts before judging a backend.
8. **Facts deep in long PDFs missing** (session, `5b76100`). Cause: only the first N characters were sent to the model. Fix: keyword-selected blocks with heading and following blocks. Lesson: truncation silently drops evidence; log what was sent.
9. **Two-column PDFs rejected as wrong quotes** (session, `5b76100`). Cause: `pdftotext -layout` interleaved two columns; the model quoted in reading order; the quote check then failed on true facts. Fix: decide the column layout per page. Lesson: a document-level average hides per-page layout (27% average vs 13 of 41 pages two-column).
10. **Quotes not found because of hyphenation** (session, `5b76100`). Cause: soft hyphens and line-break hyphens ("Mit- gliedern") broke the match. Fix: drop them on both page and quote; threshold 0.85. Result: quote-not-found rejections from 21 to 8–12. Lesson: normalise the page text the way the model sees it.
11. **Cache write race** (session, `795f789`). Symptom: `FileNotFoundError` when two runs wrote the same cache key. Cause: both used one `.tmp` path. Fix: temp name unique per process and thread. Lesson: any shared path in a cache needs a unique temp name.
12. **Control characters crashed lxml** (session, `5b76100`). Symptom: one lead failed. Cause: XML-invalid control characters in fetched HTML. Fix: strip before parsing. Lesson: fetched content is untrusted input; sanitise at the boundary.
13. **Deep pass wiped earlier facts** (session, fixed in `b7986d4`). Symptom: topic-crawl facts gone for every lead that also had search pages (0 survived on 25 leads). Cause: each extraction call deleted all deep facts of the lead. Fix: a call replaces only facts from the pages it read. Measured effect: 77–83 deep facts vs about 59 before; tier A/B leads 24–25 vs 22. Lesson: the scope of a "replace" must match the unit of work; test with two calls in sequence.
14. **Run-to-run variance in extraction** (session, open; decision taken). Symptom: on identical pages, KPI 5 found 1–4 leads depending on the run; one lead's evidence was extracted in 2 of 4 runs. Cause: model variance, not a code bug. Measured: about 20% disagreement between two runs of the same setup (Jaccard 0.77–0.81 at low effort). Split calls and medium effort did not reduce it, and medium effort caused failed calls (reasoning tokens use the 12k output budget). Decision: keep one call at low effort; the union of two runs gives about +10% lead-KPI pairs. Lesson: measure agreement across runs before comparing backends or settings; the variance was larger than the backend difference and larger than the effect of any setting tested.
15. **Old pages read as current** (`4a56f51`). Cause: pages without a printed date. Fix: date taken from the URL path (for example `/2018/11/`). Lesson: a missing date defaults to current only by accident; treat it as unknown.
16. **Call notes repeated a line; in-house billing wording mismatched the quote** (`0b987fb`). Fix: duplicate "Fragen" line removed; wording aligned with the quote. Lesson: notes are built from fixed phrases, so wording must match the evidence text the reader will see.
17. **Caretakers scored as building managers** (noted in `docs/scoring.md`, open). Symptom: a Hauswart labelled building manager gets 70 Access points. Proposal: score as "other staff" (15). Status: not found in `score.py` at time of writing (open).
18. **Other false positives tightened** (`c68c252`). Rules added: association must be a membership (not a training or event); trainees count as staff; a direct dial must be labelled in the stored quote; in-house provider needs meter-reading wording. The commit does not record the specific cases. Lesson: each rule should carry an example in its test.

19. **Serper missed pages on the company's own site** (session, fixed in `81165c2`). Symptom: of 21 lead-KPI pairs OpenAI search found and Serper (low writer effort) missed, 12 were on pages Google never returned, 8 of those on the company's own site (about-us, privacy policy, Impressum, career pages, job PDFs). Cause: the search backend cannot see pages the index does not return, and the own-site crawl did not fetch about, privacy-policy or Impressum pages. Fix: the topic crawl fetches one about page, one privacy policy and one Impressum per lead; budget 8 to 10. Effect: 88 vs 83 lead-KPI pairs; metering provider (KPI 6) 7 leads vs 3. Lesson: before blaming a search backend, check which pages its misses came from; the fix may be in the crawler.
21. **Soft hyphens hid keywords** (session, uncommitted). Symptom: the keyword regex missed words with a soft hyphen (U+00AD, for example "Be­triebskosten"). Cause: the hyphen splits the word in the page text. Fix: keyword matching strips soft hyphens first. Lesson: check fetched text for invisible characters before matching.
22. **Scratch script failed with ModuleNotFoundError** (session). Cause: scratch scripts ran outside the repo without PYTHONPATH. Fix: run them with the repo on the import path. No API cost. Lesson: test scripts must set up imports the same way the app does.
23. **Legal blog text passed as KPI 5 evidence** (session, open). Symptom: a mini KPI 5 hit came from generic legal text ("Wo fernablesbare Geräte vorhanden sind ..."), and the check accepted it as found. Cause: the conditional-wording check does not cover "wo ... vorhanden". Fix: open (see open questions). Lesson: a conditional legal sentence is not an in-house fact; each conditional form needs its own check.
20. **Cheaper model lost on search and extraction** (session, decision taken). Symptom: gpt-6-luna cut cost per lead by about half but lost 15–20% of lead-KPI pairs and about half the billing facts. Cause: the model is weaker at both roles; tested per role (search with mini and extraction with luna, and the reverse). Decision: stay with gpt-5.4-mini. Lesson: test a cheaper model one role at a time, then crossed; a saving in one role can hide a loss in the other.
24. **Serper query count underestimated** (session). Symptom: cost estimates from older runs assumed 11 Serper queries per lead. Cause: Serper v3 uses about 22 per lead (12 templates, writer, refine). Fix: none in code; plan with 22. The 2,500 free credits cover about 110 leads (379 left). Lesson: re-count queries after each change to the query plan.
25. **Deep pass never searches for a missing website** (session, open). Symptom: 0 of 30 website-less leads got a website in any arm. Lesson: a lead without a website stays without one under the current deep pass; a website search step would need to be added.

## 5) Open questions

- **Search backend:** the rerun (after the wipe fix) gives two readings. On the priority KPI (remote metering, KPI 5 and 6), Serper at medium writer effort is on par or slightly better and about 25% cheaper. On billing (KPI 8, ranked after metering) and associations, OpenAI is better. Pending user decision: OpenAI for the gap search (default), Serper medium for metering and LinkedIn (hybrid), or Serper for all. The earlier recommendation to stay with OpenAI rested on billing and is withdrawn. Serper's extended templates (see above) are not yet measured; the 2,500 free credits are used up.
- **Confirmation test (open):** about 100 leads, KPI 5 and 6 as primary metric, both backends, paid Serper credits required. Decide whether to run it before the hybrid choice.
- **Other search APIs:** none measured. Google-result APIs cost about the same as Serper or more; own-index APIs cost $4–8 per 1,000. Decide whether any is worth a test.
- **A+B extraction with gpt-5.4-mini (the default model):** planned as one call plus split calls, union of the two. Expected about +20% lead-KPI pairs, total about $0.155 per lead. Pending the user's go. The cheaper model is not part of this plan.
- **Extraction setup:** decided for now (one call, low effort; split and medium off by default). Open: run the deep extraction twice and take the union, which would add about +10% lead-KPI pairs for about +$0.015 per lead. Decide whether that is worth it, and how to handle the second run's extra false positives (checks still apply per run).
- **Caretaker scoring:** `docs/scoring.md` proposes 15 points for caretakers; not implemented in `score.py`. Decide, then update the scoring doc.
- **`docs/scoring.md` is stale and untracked.** It lacks ERP (8b) and tenant concerns (KPI 9). Update it or regenerate from `PLAN.md` 2.4, then commit or drop. `docs/pipeline.html` is also untracked.
- **Working tree:** the Deep pass replace-scope fix is committed (`b7986d4`). Check `git status` for any remaining uncommitted changes before the next review.
- **Overture licence** (PLAN open question 8): resolved 7 Dec, CDLA-Permissive-2.0 plus Apache 2.0 for Foursquare-sourced places.
- **Scoring weights** are starting values (PLAN 2.4). Calibrate from sales outcomes (demo booked, right person reached). The Google sheet writer is deferred; the sales feedback loop depends on it.
- **Contract-date rules** count months from the run date. A past end date is shown as a question for the call. Check the rule when the first calls are made.
- **Cost:** per-lead cost is measured for search only. Extraction and Deep pass costs need a full-batch figure before the budget review (PLAN 5.4).
- **Tenant reviews** only run for sales-test leads, paid from free Google credits. Decide whether to extend after the sales test.
- **Meter pass wiring:** decided 7 Dec: removed.
- **Second mini read for KPI 5:** keep a second full mini read for KPI 5 and KPI 1/2/10? It gives the most pairs but costs about 40 times the luna read.
- **Conditional-wording check:** extend it to "wo ... vorhanden" forms (bug 23).
- **Switch to Serper?** Decided 7 Dec: no, OpenAI search only; Serper code removed.
