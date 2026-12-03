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
- User decision: use Serper if results are on par or better; quality of KPIs has priority over cost. Serper is not yet the default in code.
- Extraction run-to-run variance (gpt-5.4-mini, low effort): on identical cached pages, KPI 5 ranged from 1 to 4 leads across runs. One tier-A lead's evidence was in the input every run but extracted in only 2 of 4 runs. Variance is larger than the backend difference.
- Long-page and PDF fixes listed above (`5b76100`) were tested on frozen pages.
- Bug found: the Deep pass calls extraction twice (topic-crawl pages, then search pages), and each call deleted all deep facts of the lead. Topic-crawl facts were wiped for every lead with search pages (0 survived on 25 leads). Fix: a call over a subset of pages replaces only facts from those pages. **Uncommitted** in the working tree (`lead_scraper/extract.py`, `lead_scraper/pipeline.py`, `tests/test_extract.py`).
- Experiment in progress: extraction as one call vs split calls (each long page alone), low vs medium effort, two runs each, measuring recall and run-to-run agreement on frozen pages. No result yet.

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
| Serper as optional backend, adopted if on par or better (`serper.py`, session) | Keep OpenAI only | v2 about equal in facts (61 vs 57), better on units and segments, cheaper per lead; quality first per user | Behind on billing and associations; half of evidence off-site; second query-writing model call per step |
| Short template queries with German KPI vocabulary, refine round (`serper.py`, session) | Model writes queries alone; long stacked queries | v1 stacked `site:`, full legal name and five terms; 18 of 32 searches empty | Vocabulary list must be maintained per KPI |
| monday.com matching as a separate script (`crm.py`, `c68c252`) | Matching inside the pipeline | Research stays independent of the sales CRM; no double calls through the export filter | Manual step; the monday export stays local |
| LinkedIn: only profile URLs that appear in search results, never fetched (`linkedin.py`) | Scrape LinkedIn; use LinkedIn for phones and e-mails | LinkedIn terms forbid automated access; contacts come from the company's own pages | Few profiles found (5 of 21 people in Hamburg test) |
| Tenant concerns: keyword filter, then small-model complaint classifier, last 2 years only (`reviews.py`) | Keywords alone; all reviews | Keyword hits alone include non-complaints; old complaints are stale | Google Places cost; only sales-test leads for now |
| OSM and association member lists as extra sources (`osm.py`, `directories.py`, `c1c3d89`, `3bb7325`) | Overture only | Recall; directories are authoritative for membership | ODbL attribution must travel with any published export |
| Headless browser only as fallback for JS-only pages (`crawl.py`, `b9d977b`) | Browser for every page | Cost, speed, robots compliance; plain HTTP works for most sites | Extra dependency (Playwright, Chromium) |
| Per-process, per-thread temp names in `atomic_write` (`795f789`) | File locks; a single writer process | Simple fix for the cache race | None significant |
| Robots.txt respected; IVD skipped (PLAN 4.2, 6 row 22) | Ignore robots for directories | Legal and ethical; IVD disallows automated access | Some sources not covered |
| Extraction via Batch API (PLAN 5.2) with sync calls for search | Sync calls for all | About half price for extraction | Two code paths (sync and batch) |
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
13. **Deep pass wiped earlier facts** (session, uncommitted). Symptom: topic-crawl facts gone for every lead that also had search pages (0 survived on 25 leads). Cause: each extraction call deleted all deep facts of the lead. Fix: a call replaces only facts from the pages it read. Lesson: the scope of a "replace" must match the unit of work; test with two calls in sequence.
14. **Run-to-run variance in extraction** (session, open). Symptom: on identical pages, KPI 5 found 1–4 leads depending on the run; one lead's evidence was extracted in 2 of 4 runs. Cause: model variance at low effort, not a code bug. Status: experiment on split calls and effort levels in progress. Lesson: measure agreement across runs before comparing backends; the variance was larger than the backend difference.
15. **Old pages read as current** (`4a56f51`). Cause: pages without a printed date. Fix: date taken from the URL path (for example `/2018/11/`). Lesson: a missing date defaults to current only by accident; treat it as unknown.
16. **Call notes repeated a line; in-house billing wording mismatched the quote** (`0b987fb`). Fix: duplicate "Fragen" line removed; wording aligned with the quote. Lesson: notes are built from fixed phrases, so wording must match the evidence text the reader will see.
17. **Caretakers scored as building managers** (noted in `docs/scoring.md`, open). Symptom: a Hauswart labelled building manager gets 70 Access points. Proposal: score as "other staff" (15). Status: not found in `score.py` at time of writing (open).
18. **Other false positives tightened** (`c68c252`). Rules added: association must be a membership (not a training or event); trainees count as staff; a direct dial must be labelled in the stored quote; in-house provider needs meter-reading wording. The commit does not record the specific cases. Lesson: each rule should carry an example in its test.

## 5) Open questions

- **Search backend:** Serper is adopted only if on par or better. The comparison was on 33 Hamburg leads over three rounds. Decide: make Serper the default, and re-check cost per lead and per booked demo on a larger batch.
- **Extraction setup:** one call vs split calls per long page, and low vs medium effort, after the frozen-page test (two runs each). Choose by recall and run-to-run agreement. Decide the number of runs needed to trust a result.
- **Caretaker scoring:** `docs/scoring.md` proposes 15 points for caretakers; not implemented in `score.py`. Decide, then update the scoring doc.
- **`docs/scoring.md` is stale and untracked.** It lacks ERP (8b) and tenant concerns (KPI 9). Update it or regenerate from `PLAN.md` 2.4, then commit or drop. `docs/pipeline.html` is also untracked.
- **Uncommitted fixes:** the Deep pass replace-scope fix and related test changes are in the working tree. Commit after review.
- **Overture licence** (PLAN open question 8): CDLA-Permissive-2.0 or ODbL. Resolve before any published export.
- **Scoring weights** are starting values (PLAN 2.4). Calibrate from sales outcomes (demo booked, right person reached). The Google sheet writer is deferred; the sales feedback loop depends on it.
- **Contract-date rules** count months from the run date. A past end date is shown as a question for the call. Check the rule when the first calls are made.
- **Cost:** per-lead cost is measured for search only. Extraction and Deep pass costs need a full-batch figure before the budget review (PLAN 5.4).
- **Tenant reviews** only run for sales-test leads, paid from free Google credits. Decide whether to extend after the sales test.
