# Lead Scraper Germany: plan

Status: draft, 2 Dec 2026. Owner: apsal-heidi.

## 1. Goal

Build a list of every German property manager and housing company that could buy Heidi, then
research each one for the KPIs in the **Criteria sheet**
([Google Sheet](https://docs.google.com/spreadsheets/d/1UQMyi8qdUtK4yyDruV_Dlrv3fIPHXLW3DR4Zpf-jaG8)).
Every KPI value carries evidence: the source URL and a quote from that page.

**Priority: lead quality, not lead count or KPI coverage.**

A short list of leads with a high chance of converting (demo booked) beats a long list with high
KPI coverage. The short list is the top of the ranked sheet. In practice:

- Research focuses on the facts that drive conversion: meter reading, contract end, billing
  method, and the building manager (5.0).
- A wrong fact is worse than a missing one (precision over recall).
- No lead is dropped for quality. Scores and a Checked column guide sales, and sales decides
  whom to filter.
- Success is measured by demos booked (section 7), not by how many leads or KPI cells are filled.

Work runs in two stages, in this order:

1. **Collect the lead list.** Find every candidate company across Germany (top cities first),
   remove duplicates, set aside non-targets. Cheap: no model calls except the web-search gap fill
   (4.2) and a name classifier (4.4).
2. **Research the KPIs.** Read each lead's own pages and other public sources. Extract the sheet
   KPIs with quotes, check them in code, score, and publish to a Google Sheet.

### Inputs and how much each is trusted

| Input | Role |
|---|---|
| Criteria sheet (10 KPIs) | **Source of truth.** What a lead record must contain. |
| Case study (`/home/apsal/workspace/case-study`, [dashboard](https://apzl.github.io/case-study-dashboard/index.html)) | Berlin prototype. Its KPIs, scores and tiers are **assumptions**. Its lessons are kept (section 6). Its code is **not** ported; this is a fresh rewrite. |
| Case-study notes (`docs/design-notes.md`, `docs/results.md`, development journal, `research/scaling-blockers.md`) | Lists of mistakes to avoid (section 6). |
| Berlin prototype database: 2,009 companies after dedup, 1,115 final leads, 7,216 quoted facts | Benchmark cohort for measuring the new pipeline (section 7). |

### Decisions taken (2 Dec 2026)

| Topic | Decision |
|---|---|
| Code base | Fresh rewrite in this repo (`lead-scraping`); the case study is used as a reference only |
| Destination | Google Sheet |
| Rollout | Top cities first (~80 cities over 100k inhabitants), then the rest of Germany |
| Paid contact/data enrichment | Decide after the pilot, based on measured coverage gaps |
| Discovery source | **Overture Maps Places** (free bulk data) instead of Google Places Text Search |
| Tenant concerns source | Google Places reviews for the **30–50 sales-test leads only** (M3b), paid from the remaining free credits, to see how often reviews exist and mention metering. Decide after. |
| monday.com CRM | Separate script, not part of the pipeline (section 9) |
| Model provider | **OpenAI API** for web search and fact extraction. Key file `openai.key` in the repo root (git-ignored). |
| Priority | Higher-quality leads with a higher chance of conversion over number of leads or KPI coverage. Nothing dropped for quality: sales filters by scores. |
| Conversion | **Demo booked** |
| Exclusions | One list, used everywhere (4.3): metering competitors, cleaning firms, commercial-only managers, closed businesses, and businesses that are not property managers at all (e.g. a fashion showroom filed under real estate). Managers with both apartments and commercial property are kept. Caretakers are kept and flagged, decided case by case. |
| Research order | Collect and filter first, then research. The Deep pass runs on **every** non-excluded lead, in wave order, not Fit order. The budget is a safety stop only. |
| Scores | Fit and Access (2.4). Fit order: meters read in person > contract end > billing method > rest. Tender = weakest contract-end signal (2 points). Billing: external 15 > mixed 12 > in-house 10; ERP named +5 (KPI 8b, 3 Dec 2026). Contract "hot" window: 12 months. Association scores once (VDIV 5, other 2); all memberships shown. Fit capped at 100. Tier A needs meters read in person or a contract signal. Access targets the **person with the most decision power we can reach directly** (8 Dec 2026), one best contact per type, no size dependence. |
| Brokers (7 Dec 2026; changed 21 Dec 2026) | No longer excluded. Kept and flagged. A broker is tier D only with clear proof (state `proven`, 2.4). A flagged lead without clear proof is `suspect`: it is researched and scored like any other lead, and can reach tier B or C. A sister management firm is its own lead, scored normally; both rows show the relation. |
| KPIs added (7 Dec 2026) | Digitalisation affinity (12), cities active (13), ownership (14), legal history (15). Flags, fields and call notes only: **0 Fit points**. A lead owned by a **VC- or private-equity-funded acquirer** (Buena, Theo, Erste Hausverwaltung/Odevo, COTINGA, …) is always tier C: these owners usually buy metering by tender, which Heidi doesn't want. Research for these KPIs is not limited to the company's own site: news, trade media and business pages count, always cited (2.2). |
| Call notes | Per lead, in German: only valid, lead-specific points worth knowing before a call, built from evidence. No scripted sentences, no generic points, no fixed order (2.5). |

---

## 2. KPIs: the sheet is the spec

### 2.1 Sheet KPIs mapped to definitions, sources and Berlin yield

"Berlin yield" means the share of researched Berlin companies where the prototype found the fact
(`docs/results.md`). It shows what to expect from public sources.

| # | Sheet KPI | Definition used in the pipeline | Values | Main public sources | Berlin yield |
|---|---|---|---|---|---|
| 1 | **Portfolio size** | Number of apartments the company manages or owns | integer, qualifier (`exact` / `approx` / `at_least`), unit type (`residential` / `mixed` / `unspecified`), scope (`company` / `group` / `region`), band (<100, 100–999, 1,000+ = key account) | Own website (Über uns, Leistungen), annual reports, association member profiles, job ads ("wir verwalten 3.000 Einheiten") | 18% (13% usable) |
| 2 | **Segment** | What the company manages | multi: `WEG`, `rental` (Mietverwaltung), `own_stock` (Eigenbestand, e.g. Genossenschaft) | Own website, directory category | 73% |
| 3 | **Personal contact number** | Phone number of a named person that is **not** the office main line, and is confirmed personal: a mobile number, or the page calls it Durchwahl / direkt | number, type (`mobile` / `direct_dial`), linked person; other numbers next to a name are stored as `other` and shown as office lines | Impressum, Team and Kontakt pages, PDFs | ~22% (named contact with direct line) |
| 4 | **Role of contact person** | Role of each named contact, per management type, with the buildings they are responsible for | role: `building_manager` (= the sheet's "property manager": Verwalter, Objektbetreuer, Bestandsbetreuer), `CEO_owner` (= "CEO": Geschäftsführer, Inhaber, Vorstand), `staff`; plus two roles added for Access: `billing_staff` (Betriebs-/Heizkostenabrechnung) and `head_of_department`. Also: role text as written; type `WEG` / `rental` / `own_stock` (or none stated); responsibility (buildings, addresses, districts as published); flag when the owner is also the building manager | Team and contact pages, Impressum, cooperatives' neighbourhood contact lists, job ads | 55% named contact (one per company; per-building yield measured in the pilot) |
| 5 | **Current meter reading setup** | Can meters be read remotely? | `not_remote_readable` (on-site reading, Ableser, Ablesetermin), `retrofit_planned`, `remote_readable`; one value per building group when they differ | Tenant info pages, notices, FAQs, job ads | ~13% any metering fact, 2% deadline signal |
| 6 | **Current meter provider** | Metering company used today | normalised name (ista, Techem, Brunata-Metrona, Minol, Kalo, …) or `in_house` | Website, tenant portal links, tenant notices | ~1% |
| 7 | **End of contract** | End date of the contract with the current provider | date or year; signal (`end_date`, `switch_intent`, `tender`) | Website or news (announced switch), rarely published. A tender only if a crawled page or search result happens to mention one (no dedicated tender search; see 8.9). **Mostly a sales-call field.** | <1% |
| 8 | **Billing method** | Who prepares the heating/utility cost bill | `in_house`, `external_provider`, `mixed` (part of the portfolio billed in-house and part by an outside provider, e.g. by building or by cost type) | Website (Leistungen, Mieterservice), job ads ("Heizkostenabrechnung") | ~13% |
| 8b | **ERP** (under billing method) | Property-management software the company works with; the meter data and bill go into it | canonical name from a fixed list (Domus, Haufe PowerHaus, Haufe axera, iX-Haus, Wodis, RELion, SAP, Karthago, Immoware24, Hausperfekt, objego, WinCASA, Fairwalter, GES); others not stored. Rejected when the word is part of the company name; SAP/Haufe/Aareon/Domus need software wording next to them; a list of systems ("z. B. Domus oder Karthago") is indirect. Stored as KPI 11 in the database. | Job ads ("Kenntnisse in Domus"), privacy notice processor lists, partner pages | new |
| 9 | **Tenant concerns** | Metering complaints tenants post online | count of metering-related reviews / reviews read, themes (late bill, estimated reading, back payment, missed appointment), latest date, quote **without reviewer name** | Google reviews, **sales-test leads only** (5.1 step 8) | new, not collected in Berlin |
| 10 | **Association** | Membership in a trade or housing association | multi: `VDIV` (+ state branch), `BVI`, `BBU` (Berlin-Brandenburg), other GdW regional associations (VNW, VdW Bayern, VdW Rheinland Westfalen, vbw, …), `Haus & Grund`, `IVD`, other. All memberships are shown. | Association member directories, "Mitglied im …" text and logos on the website | 20% VDIV in Berlin |
| 12 | **Digitalisation affinity** (added 7 Dec 2026) | Signs the firm is open to digital tools: a named portal or app (casavi, facilioo, Mieter-App, Eigentümerportal), digital invoice processing, online owners' meetings, software named in job ads; marketing wording ("Innovation", "digitale Verwaltung") also counts | flag `digital`, evidence per mention, kind (`tool` / `process` / `wording`) | Own website, trade media, news, software vendors' customer stories, job ads | Hamburg: digital or innovation wording on 140 of 412 crawled leads |
| 13 | **Cities active** (added 7 Dec 2026) | Cities where the firm has an office or manages buildings | count + list of cities, each with evidence | Standorte/Niederlassungen pages, Impressum branches, Overture places with the same domain (Germany-wide), directory branch entries, news on new offices, the same firm found in other city waves | new |
| 14 | **Ownership** (added 7 Dec 2026) | Parent company or owner; above all, whether a **VC- or private-equity-funded acquirer** owns the firm | `independent` / `group` (parent named) / `vc_pe_owned` (acquirer named, date) | Impressum ("Ein Unternehmen der …", Gesellschafter), acquirer websites (case pages, subsidiary lists), press releases, law-firm deal notices, trade media, Handelsregister shareholder list (4.2) | Hamburg: parent or group wording on 44 leads, Gesellschafter named on 23 |
| 15 | **Legal history** (added 7 Dec 2026) | Events worth knowing before a call, last 5 years: takeover or merger, change of shareholders, new managing director, renaming, change of seat | list of events, each with date and evidence | News, press releases, Handelsregister announcements (A/B leads only, 4.2) | new |
| B | **Broker relation** (flag, added 7 Dec 2026) | For brokers (Makler): does the firm manage property itself, or does it have a sister management firm? | `broker_pm_arm` / `broker_sister_pm` (linked lead + details) / `broker_only` | Own website, Impressum, same owner, phone or domain as another lead, one web search | Hamburg: 145 leads excluded as brokers before 7 Dec 2026 |

### 2.2 Rules that apply to every KPI

**Status of each KPI cell.** Unknown is not "no". The Berlin run showed most metering facts are
never published, and the sheet must keep that visible so sales asks on the call.

| Status | Meaning | Scores? |
|---|---|---|
| `found` | Value with direct, current evidence | yes |
| `found_indirect` | Value with indirect evidence, e.g. a provider named only in a privacy notice | no; shown with "(indirect)" |
| `not_published` | Sources read, nothing found. Also used when the only evidence is older than **5 years** (`historical`; was 2 years until 7 Dec 2026: firms don't publish these details every year, and contracts and meter setups often run longer). The old fact stays on the Evidence tab, flagged historical, and appears in the call notes marked "Historisch, bitte prüfen" (2.5). | no |
| `not_researched` | Not looked at yet | no |
| `rejected` | A checker found the fact wrong (5.0, Check). Kept in the database, removed from the sheet; the lead is re-scored. | no |

**Evidence.** Every value has a URL, a quote and the date read.

- Code slices the supporting span from the saved page: one sentence, one list item or one table
  row, at most ~50 words.
- The sheet shows up to 20 words of it, centred on the value.
- "Same quote" (e.g. a phone and the person's name) means the same sentence, list item or table
  row.
- Search snippets are never evidence; the original page is fetched and checked.

**Third-party sources** (news, trade media, business directories, acquirer and vendor sites, the
Handelsregister; added 7 Dec 2026). They are welcome for every KPI, and the citation is part of
the fact:

- Each fact stores the URL, publisher, publication date, quote and source type (`own_site`,
  `news`, `trade_media`, `register`, `directory`, `acquirer_site`, `vendor_site`).
- The sheet and the call notes show the source inline, e.g. "gehört zu Buena seit 02/2026
  (Quelle: KPMG Law, 03/2026, Link)".
- Wrong-company check: the company name must appear on the page, together with the city, the
  address or the register number. A namesake counts as a stop-rule error (section 7). Name
  matches are exact: "Wohnungsunternehmen Theo Urbach" is not the acquirer Theo.
- Age: news older than 5 years is `historical` (as above). Ownership and register events keep
  their date and stay current until a newer event replaces them.
- Conflicts: when the own site and a third-party page disagree, both are shown and neither scores
  or sets a flag until checked.

**Scores use `found` values only.** One quote can score in only one KPI. If the same quote gives
both a provider name and external billing ("Abrechnung durch ista"), billing scores and the
provider is shown without points.

**Research gaps column:** lists the priority 1–3 KPIs (5, 7, 8) and the building manager when their
status is `not_published` or `not_researched`, e.g. "ask: meter reading, contract end". Sales asks
about these on the call.

### 2.3 Base fields (needed to identify a lead; not KPIs)

Company name, legal form, street, postcode, city, state (Bundesland), website, office main line,
general e-mail, source IDs (Overture ID, directory URL or search URL; Google place ID when matched
for reviews), discovery sources, duplicate cluster ID, exclusion reason (if excluded), research
status (`not_started` / `qualify_done` / `deep_done`), last researched date.

### 2.4 Prioritisation: Fit and Access

Two separate scores, as in the case study, rebuilt on the sheet KPIs:

- **Fit** answers "is this a good customer now?"
- **Access** answers "can sales reach the building manager?"

One combined score would hide the second question: a big manager with only an info@ address
would look as good as one whose building manager has a published direct number.

**Fit (0–100, capped).** The order follows the sales priority:

1. Meters read in person
2. End of contract with the current provider
3. Current billing method
4. The rest

| Priority | KPI | Value | Points |
|---|---|---|---|
| 1 | Meter reading setup (5) | `not_remote_readable` for at least one building group | **35** |
| | | `retrofit_planned` | 20 |
| | | `remote_readable` | 0, shown as "remote-readable (known)" |
| 2 | End of contract (7): **best signal only** | ends in under 12 months, or `switch_intent` | **25** |
| | | ends in 12 to under 24 months | 15 |
| | | ends in 24 months or later | 5 |
| | | `tender` only, no end date | 2 |
| 3 | Billing method (8) | `external_provider` / `mixed` / `in_house` | **15** / 12 / 10 |
| 3 | ERP (8b) | ERP named, direct evidence (may come from the same quote as billing) | 5 |
| 4 | Portfolio size (1) | 1,000+ / 100–999 / under 100 apartments | 10 / 7 / 3 |
| 4 | Meter provider (6) | external provider named, direct evidence (not `in_house`, not indirect) | 5 |
| 4 | Tenant concerns (9) | ≥1 metering/billing complaint in Google reviews from the last 2 years | 5 |
| 4 | Association (10) | VDIV (Heidi is VDIV's partner), else any other | 5, else 2 (scored once) |

Notes on Fit:

- **Maximum** is 35 + 25 + 15 + 5 (ERP) + 10 + 5 + 5 + 5 (tenant concerns) = 105, capped at 100.
- At their top values each level outweighs the next on its own (35 > 25 > 15 > 10). Lower values
  can overlap (e.g. `in_house` 10 = 1,000+ apartments 10). The tier A rule below keeps the top
  tier tied to priority 1–2 signals.
- **Contract dates:**
  - Months are counted from the scoring run.
  - A year-only date counts as 31 Dec of that year.
  - A past end date counts as `not_published`, and the research gaps say "ask: contract renewed?".
- **Portfolio band** (rule revised 9 Dec 2026 after the validation run):
  - Counts only a company-wide number: `company`-scope facts, plus `region` facts about managing the
    whole firm ("deutschlandweit", "bundesweit", "insgesamt", no geography) with a management verb.
    Group totals (another entity) are shown but not scored.
  - Never counted, even when tagged `company`: references and single projects, one building, street
    or quarter ("3 Immobilien im Agnes-Viertel mit 40 Einheiten"), service thresholds ("ab 30
    Einheiten"), sub-networks (Wärmenetz, Glasfaser), built/realised units.
  - `approx` and `at_least` use the stated number. `mixed` and `unspecified` unit types count.
  - The most recent candidate wins, but when candidates from the last 24 months differ by more than
    3x, the largest wins.
  - **Plausibility check:** a chosen number is flagged, not shown, scores no Fit and is added to the
    research gaps ("Wohnungen unplausibel: …") when it is under 50 for a firm with at least 3 named
    contacts or a cooperative / Wohnungsbau legal form, or when another company-wide or group number
    is at least 10x larger.
- Meters read in person are urgent: meters must be remote-readable from 1 Jan 2027, a month after
  this plan.
- **No points for KPIs 12–15 or the broker flag** (decided 7 Dec 2026). They appear as fields,
  flags and call notes. Cities active is not used as a size proxy either.
- **Segment (2) is a gate, not points.** A lead needs a `found` residential segment (WEG, rental,
  own stock) to reach tier A or B. In the case study, "manages apartments +25" went to almost
  every lead and separated nothing.

**Tiers (rule-based):**

**Forced tier C** (7 Dec 2026): leads owned by a VC- or private-equity-funded acquirer (KPI 14
`vc_pe_owned`) are always tier C, even with meter or contract signals. **Tier D** (8 Dec 2026; changed 21 Dec 2026):
brokers with clear proof (state `proven`) and non-managers, below C; they get the same light Deep
pass as forced C and are researched last. Fit is still computed for sorting. A broker's sister management firm is its own
lead and is tiered normally.

**Broker state** (21 Dec 2026): a broker flag is a note, not a verdict. `leads.broker_state` is `proven` or `suspect`
(NULL = not a broker); `broker_evidence` stores the evidence codes and the rule version. A lead is `proven` only
when there is no management evidence (no KPI 1, 2 or 8 found, no building manager contact, no management term on
its own pages), its own pages were read (at least 1,500 characters of text), and there is a strong broker word
(Makler, Immobilienvermittlung, a brokerage brand) in the name or the website quote, or a weaker quote and no
"Verwaltung" wording on its own pages (rule R9, evaluated 21 Dec 2026 on 150 hand-labelled leads: precision 80 of 80,
recall 83 %). Every other flagged lead is `suspect`: it is scored without the flag (so it can be A, B or C, and
may reach B only when its Fit earns it and the management label was verified in the research), gets the light Deep
round (KPIs 5, 7, 8; 5.1 step 7b) first, and stays in D with all its KPIs and a "Makler-Hinweis unklar" note only if
no management is shown after the research rounds. The state is recomputed after every step that can change the
evidence; `proven` falls back to `suspect` when management evidence appears later.

| Tier | Rule |
|---|---|
| **A** | Not forced C, segment found **and** either meters read in person (`not_remote_readable`) **or** a contract signal (ends in under 12 months, or `switch_intent`) |
| **B** | Not forced C, segment found, Fit ≥ 15, not A |
| **C** | Everything else, including segment not found and VC/PE-owned leads |
| **D** | Brokers with clear proof (state `proven`), and leads that are not property managers (no management signal in category, name or association list, and no segment found); suspect brokers that stay unclear after the research rounds (8 Dec 2026; changed 21 Dec 2026) |

Expect a small A tier: in Berlin only ~2% had a meter-reading signal and under 1% a contract
signal. Most leads sit in B or C until sales fills the gaps on calls.

**Access (0–100) = decision power (0–60) + channel (0–40).** (Changed 8 Dec 2026: the main target is a sale, so the person who decides scores higher; before, the building manager scored highest.)

**Target: the decision-maker we can reach directly.** The higher the decision power, the higher the
score, and a direct contact (personal number or published personal e-mail) counts more than rank: a
property manager with a direct number beats a CEO reachable only through the office line. The
building manager still matters as the person who feels the metering pain; the flag below keeps
showing whether one was found. **Access does not depend on company size.**

**Contacts are kept per type and per building group.**

- A lead can have several contacts: one or more per management type it runs (WEG, rental, own
  stock).
- Each contact records the buildings, addresses, districts or portfolio part they are responsible
  for, when published.
- Contacts with no type stated (owner, CEO, other staff, or a building manager whose type the page
  doesn't say) count for every type the lead runs.
- Typical places this is published: team pages ("Ihre Ansprechpartnerin für die Objekte in Altona"),
  cooperatives' contact pages by neighbourhood or address, WEG contact lists, tenant service pages,
  job ads.

**Decision power** (the same scale for every type):

| Contact role (KPI 4) | WEG | Rental | Own stock | Points |
|---|---|---|---|---|
| **Owner / CEO / Vorstand** (also when the same person is the building manager) | | | | **60** |
| **Head of department** | Leiter WEG-Verwaltung | Leiter Mietverwaltung | Leiter Bestandsmanagement, Technik, Betriebskosten | 50 |
| **Building manager** of that type | WEG-Verwalter, Objektbetreuer WEG | Mietverwalter, Objektbetreuer | Objektbetreuer, Bestandsbetreuer, Kundenbetreuer, Hausbewirtschafter | 45 |
| **Billing staff** | Abrechnung, Hausgeld | Betriebs-/Nebenkostenabrechnung | Betriebskosten, Heizkostenabrechnung | 30 |
| **Caretaker** (Hauswart, Hausmeister, Hausbetreuer, Haustechniker) and **other staff** | | | | 10, whatever role the extraction gave |
| **Non-target departments** (9 Dec 2026): HR / Personal / Talent / Recruiting, Kommunikation / PR / Presse / Marketing / Social Media, IT / EDV / Digital | | | | 10 (other staff), even with Leitung / Head of / Director in the title |
| No named person | | | | 0 |

| Channel | Points |
|---|---|
| Direct contact of that person: personal number (KPI 3: tied to the person in the same quote, different from the office main line, and mobile or labelled Durchwahl/direkt) **or** a published personal e-mail (confirmed channel) | 40 |
| Otherwise, the lead has an office line or a general e-mail | 10 |
| No channel at all | 0 |

So a lead with no named person but an office line gets Access 10, and one with nothing gets 0.

**Access uses evidence only.** A guessed e-mail (5.1 step 8b) never counts as a channel and never
changes Access (7 Dec 2026).

Notes on Access:

- **Same person:** the Impressum names the owner, and the team page or contact block lists the
  same name as Verwalter or Ansprechpartner for buildings.
- **Per type:** each management type the lead runs gets its own best contact and Access score.
  Sales picks the contact for the product they pitch. The lead's overall Access is the highest of
  these.
- **Decision makers rank first** (9 Dec 2026): when choosing the best contact and ordering Weitere
  Kontakte, decision roles (owner/CEO/Vorstand, head of department, building manager) always rank
  above non-decision roles (billing staff, caretaker, other staff); within each group the Access
  points decide. The Access number itself stays decision power + channel, so a direct line alone
  never puts a non-decision contact above a Geschäftsführer, while a head of WEG with a direct
  line still beats a CEO reachable only through the office line.
- **Role text** (9 Dec 2026): the printed designation is read next to, below or before the name
  (close wording counts: Geschäftsführung = Geschäftsführer). Impressum labels are not roles:
  "Vertreten durch" / "Vertretungsberechtigt" / "Inh." alone mean owner/CEO, a label plus a title
  keeps the title. Qualifications alone (Dipl.-…, Immobilienkauffrau (IHK), Architekt) and
  company names are not roles. A person whose surname is the firm's name (and first name, when the
  firm name has one) counts as owner when no other role is printed.
- **Tie-break between equal contacts:** responsibility for named buildings published, then the
  personal number, then the most recent page date.
- **Label for sales**, e.g. "WEG: building manager, responsible for Altona/Ottensen, personal
  number". The **Building manager found** flag is `yes` when the best contact is a building manager (not a caretaker) or an owner who is also the building manager.
- The lead's KPI 3 and KPI 4 cells on the Leads tab show the overall best contact. The Contacts
  tab lists all contacts.

**Order on the sheet:** Tier → Fit → Access → Portfolio size (the number; unknown sizes last).

**Calibration:** weights are starting values.

- Pilot: sales calls leads across tiers (M3b). Demo rate and right-person rate per tier show
  whether the ranking predicts conversion.
- After the monday merge (section 9): Fit and Access weights are learned from demo outcomes (8.1).

### 2.5 Call notes (Gesprächsnotizen)

One cell per lead with the points worth knowing before dialling. Not a script: short notes, in
German.

**Rules:**

- **Only valid, lead-specific points.** Each point states one fact about this lead from `found`,
  direct evidence, with its source and an evidence link. Optionally it adds a few words on why the
  fact matters.
- **Nothing generic.** No product claims or boilerplate that would fit any lead. No indirect or
  rejected facts.
- **Historical facts** (older than 5 years) of KPIs 5, 7, 8, 6 and 8b appear only when that KPI has
  no current fact, as "Historisch (source, date), bitte prüfen: …" in past tense. The KPI stays in
  the Fragen line. They never score.
- **Short:** at most 5 points. Order doesn't matter. If more than 5 apply, the higher-priority KPIs
  (2.4) win.
- **Third-party points name their source** (publisher and date), see 2.2.
- **No evidence, no points.** A lead with no valid points gets only the "Fragen" line, or stays
  empty.
- **Built by code** from fixed German phrases per point type, filled with the lead's values. No
  model writes free text, so nothing gets invented.

**Point types that can appear** (only when the evidence exists):

| Point type | Source | Example |
|---|---|---|
| Meters read in person | KPI 5 `not_remote_readable` | "Zähler werden vor Ort abgelesen (Aushang Ablesetermin, 03/2026): Fernablesepflicht seit 01.01.2027, Mieter dürfen Heizkosten um 3 % kürzen" |
| Meters already remote-readable | KPI 5 `remote_readable` | "Zähler bereits fernablesbar (Mieterinfo, 2025)" |
| Retrofit planned | KPI 5 `retrofit_planned` | "Umrüstung auf Funkzähler geplant (News, 09/2026)" |
| Contract end or switch | KPI 7 | "Vertrag mit Techem endet 06/2027" / "Wechsel des Messdienstes angekündigt" |
| Tenant metering complaints | KPI 9 (sales-test leads for now) | "3 von 5 Google-Bewertungen: verspätete Heizkostenabrechnung" |
| Billing setup | KPI 8 / 6 | "Abrechnung durch ista" / "Heizkostenabrechnung in Eigenregie" / "teils intern, teils extern" |
| ERP | KPI 8b | "Verwaltungssoftware: Domus (Stellenanzeige, 10/2026)" |
| Portfolio size | KPI 1 | "ca. 2.400 Wohnungen (Über uns): Key Account" |
| Digitalisation | KPI 12 | "Digitalisierung der Rechnungsverarbeitung (News auf der Website, 09/2026)" / "Eigentümerportal casavi" |
| VC/PE owner | KPI 14 `vc_pe_owned` | "Gehört zu Buena seit 02/2026 (Quelle: KPMG Law, 03/2026): Ausschreibung wahrscheinlich" |
| Broker relation | flag B | On the broker: "Makler; Schwesterfirma X Hausverwaltung GmbH (Lead, Impressum)". On the sister firm: "Schwesterfirma des Maklers Y (Impressum)" |
| Contact specifics | KPI 4 | "Frau X betreut die WEGs in Altona/Ottensen" / "Inhaber ist zugleich Verwalter" (only when it adds to the contact columns) |
| Fragen (open questions) | research gaps (2.2) | "Fragen: Ablesung, Vertragsende" |

VDIV/association, cities active, parent group and legal events are no call-note points any more
(8 Dec 2026): they have their own Sales columns (Verband, Weitere Städte, Muttergesellschaft / Gruppe, Ereignisse), so
the 5 points go to the rest.

---

## 3. What is trimmed from the case study and why

Kept, because it matches a sheet KPI: units → **Portfolio size**; management type → **Segment**;
contact + contact tier → **Personal contact number**, **Role**; metering + 2027 signal → **Meter
reading setup**, **Billing method**; metering provider → **Provider**; metering contract →
**End of contract**; VDIV/BBU/BVI flags → **Association**.

Kept and rebuilt: **Fit score, Access score, tiers A–D** (2.4).

- Fit now follows the sheet KPIs in sales priority order. Segment became a gate instead of +25.
  Tiers are rule-based.
- Access now targets the building manager who feels the metering pain, for every type of
  management, with one best contact per type. The building groups each contact covers are
  recorded. Size plays no part. The case study ranked one contact per company and treated the
  owner as the second-best role everywhere.

Not carried over, because they are not in the sheet or were assumptions:

| Case-study item | Status | Why |
|---|---|---|
| Generated sales opener | Rebuilt as Call notes (2.5) | Sales wants evidence-based points before a call, not scripted sentences. |
| Heating type (central/individual) | Moved (8.3) | Not in the sheet. It affects the 2027 obligation, so it is a likely first addition. |
| Property-management software (Domus, Karthago, casavi, …) | Back as KPI 8b ERP (3 Dec 2026); portals like casavi count for digitalisation (KPI 12) | Found for 11% of Berlin companies. |
| Hiring signal (LinkedIn job ads) | Moved (8.5) | Not in the sheet. Job ad **text** is still read as a source for KPIs 1, 4, 5 and 8. |
| LinkedIn contact search | Moved (8.6), partly back as step 7c | Most expensive step in Berlin ($0.05/lead, 60% of model spend) when used to find contacts. Now only profile links for senior contacts already found on the website, for up to 3 senior people per lead in the deep pass (5.1 step 7c). Phones never come from LinkedIn. |
| Dedicated tender search | Moved (8.9) | Low priority. Tenders found by chance still score 2 (2.4). |
| Berlin office, service area and property facts; districts | Dropped | Berlin-specific. Location becomes plain base data (city, state). |
| Personal e-mail, e-mail pattern guessing | Back as a **guessed e-mail** field (7 Dec 2026, 5.1 step 8b). **Sales view (8 Dec 2026):** the best contact's published e-mail ("E-Mail direkt") and the guess ("E-Mail (geraten)") are both shown | The guess is only for the second round of contact, never for cold outreach, never counted as a real address, never scored; always labelled "geraten". |
| Rental listings enrichment, ALKIS/GIS joins, OpenRegister documents | Dropped | Low yield in case-study trials. |
| Dashboard, Excel workbook | Dropped | Replaced by the Google Sheet. |

---

## 4. Stage 1: collect the lead list

No model calls, except the web-search gap fill (4.2) and the name classifier (4.4).

### 4.1 Geography backbone

- Municipality list with population and state from Destatis (Gemeindeverzeichnis GV-ISys), and
  postcode areas from OpenStreetMap. Used to order the work and to assign leads to cities.
  - **Wave 1:** the ~80 cities with 100k+ inhabitants, largest first, in batches of 10 cities.
  - **Wave 2:** cities with 20k–100k inhabitants.
  - **Wave 3:** everything else, by county (Landkreis). Runs with `--min-pop 5000` (2,231 of
    10,045 towns, 13 Dec 2026). Towns below 5,000 inhabitants stay in the database and are
    reassessed after this pass. The web-search gap fill (4.2) is off for Wave 3.
- Overture is a bulk download, so there is no per-query result cap and no need to search
  postcode by postcode. The whole of Germany is one local query per monthly release. Waves
  control only the order of research and publishing.

### 4.2 Sources

**Main source: Overture Maps Places**, a free monthly release. It merges Meta, Microsoft,
Foursquare and other sources into one dataset with name, address, phones, websites, e-mails,
category and confidence. It is read with DuckDB straight from the public S3 bucket, filtered to
Germany, and saved as a local Parquet file per release.

Berlin test (release 2026-11-18, against case-study data, matching on domain, phone or exact name):

| Check | Result |
|---|---|
| Case-study Google Places raw candidates (before relevance filter) also in Overture | 2,222 / 2,566 (87%) |
| Final Berlin leads also in Overture, any category | 931 / 1,115 (83%) |
| Same, only under property-manager categories or names | 684 (61%). 268 leads are filed as `real_estate_agent`, so the filter must include it. |
| Overture records in Berlin that look like property managers | 1,990: 68% with a website, 92% with a phone, 10% with an e-mail |
| Ratings and reviews | none, so tenant concerns need Google (5.1 step 8) |

**Overture category filter:** `property_management`, `housing_cooperative`, `real_estate_agent`,
`real_estate_service`, `home_developer`, or a name matching management terms (Hausverwaltung,
Immobilienverwaltung, WEG-Verwaltung, Mietverwaltung, Wohnungsbau, Genossenschaft, …). Category
can't separate brokers from managers. Brokers are flagged, not removed (7 Dec 2026): by name keywords in
4.3 and 4.4, and by the website check in the Qualify pass (5.1 step 5).

**Licence** (checked 7 Dec 2026, [Overture attribution page](https://docs.overturemaps.org/attribution),
[places guide](https://docs.overturemaps.org/guides/places)): the places theme is **CDLA-Permissive-2.0**,
and since the September 2025 release places sourced from Foursquare are **Apache 2.0**; no ODbL and no
share-alike. Internal use and the sales sheet need no licence text (CDLA treats analysis output as
"Results"). Any published copy credits "© Overture Maps Foundation" and, for Apache 2.0 rows, ships the
licence text with a note of changes. Re-check the per-source licences on each new release.

| Source | Gives | Cost / notes |
|---|---|---|
| **Overture Maps Places** | Name, address, phones, websites, e-mails, category, confidence, source datasets | Free. The main source (above). |
| **OpenAI web search, per postcode or city** ("Hausverwaltung 20095 Hamburg", "WEG-Verwaltung …") | URLs of firms missing from Overture. Address and phone then come from the Impressum. | OpenAI credits. Returns URLs only; the crawler fetches and checks them. Gap filler for the ~15% Overture misses. Pipeline step `fill`: one search per postcode × term (Hausverwaltung, WEG-Verwaltung), only URLs present in the search trace become leads (source `search`), capped per run. Hamburg: 100 postcodes × 2 terms = 200 searches. |
| OpenStreetMap (Overpass), per city | Name, address, website, phone | Free, ODbL attribution. Pipeline step `osm`, run after `discover`; one Overpass query per batch; elements without an address count when inside the city boundary (`osm.CITY_AREAS`, one entry per city). Hamburg: 61 firms, 40 new leads, 21 merged into Overture leads (filling 16 empty fields). |
| VDIV member search (all 10 state branches) | Official names; **Association = VDIV** | Free. Heidi is a VDIV partner. **All association lists are lead sources** (decided 3 Dec 2026): members the other sources miss become leads (source `directory`) after the recall check; the batch dedup merges members already present under another spelling. Hamburg: 49 added, 4 of them merged as duplicates, 19 without a website (found in the qualify pass). |
| BVI Verwaltersuche (national) | Names; Association = BVI | Free. |
| GdW regional associations (BBU, VNW, VdW Bayern, VdW Rheinland Westfalen, vbw, VdWg, …) and wohnungsbaugenossenschaften.de | Housing companies and cooperatives; Association = that branch | Free. Markup differs per site, so build one small parser each, only where member lists are public. |
| Municipal housing company lists per city | Large housing companies | Free. Verify every hard-coded entry against its website, unlike the Berlin list typed from memory. |
| IVD | — | **Skip:** robots.txt disallows automated access. |
| ~~**Handelsregister**~~ (handelsregister.de, added 7 Dec 2026; **skipped 10 Dec 2026**: automated lookups are a grey zone under the portal's usage rules, max. 60 per hour, and Hamburg/Mecklenburg-Vorpommern lookups were unavailable; KPIs 14/15 come from the Impressum, the register number (5.1 step 6e) and third-party sources instead) | Shareholder list (Gesellschafterliste), register announcements: KPIs 14 and 15 | Free, no official API. Usage rules as quoted by secondary sources (the portal's own rules page could not be reached, open question 9): **at most 60 searches or retrievals per hour**, no systematic retrieval to build full or partial copies of the register. So: only A/B leads and leads with an ownership hint, at most 50 lookups per hour, one company at a time, only the cited facts are stored, never the extracts. |
| **VC/PE acquirer list** (`checks.ACQUIRERS`, added 7 Dec 2026) | Acquirer names, known subsidiaries and acquired firms: KPI 14 | Each entry has a source URL (mistake 17). Start: Buena (buena.com/en/succession; Krasemann, Verwaltung Runkel), Theo/hallo theo, Erste Hausverwaltung (majority owned by Odevo since 12/2024), COTINGA Group (subsidiaries Friesecke, Heye, Janus REO, Renkes, Stennmanns, PASS, Frohling). Acquirer sites are crawled monthly and the firms they name are matched to leads by exact name and city. |
| Overture places, Germany-wide domain match | Other offices of the same firm: KPI 13 | Free; uses the Germany extract planned for the waves. |
| Gelbe Seiten, Das Örtliche, 11880 | Listings | **Single-company lookups only** (leads without a website, 5.1 step 1). Copying large parts of a database is restricted under German database law (§87b UrhG), and Gelbe Seiten blocks its search pages in robots.txt. |
| Google Places Text Search | — | **Not used for discovery.** Used only for reviews of the sales-test leads (5.1 step 8). |

All fetches: respect robots.txt, rate limit per host, cache raw HTML/JSON by URL hash, and use one
honest User-Agent.

### 4.3 Clean-up

1. **Deduplicate** on registrable domain, then normalised phone, then name + postcode. Never match
   on shared platform hosts (facebook, jimdo, immoscout, …). Group vs subsidiary duplicates
   go to a review list instead of being merged automatically. Branch offices without own website or
   phone ("X Verwalterbüro Y", "X Geschäftsstelle Y") are matched to the head office by brand and
   city, and by the site the website search finds (5.1 step 1); they become branch addresses of the
   head office, not leads of their own (10 Dec 2026).
   **Merge point 1 of 3** (10 Dec 2026, see 5.1 step 6e): this dedup runs against **all leads
   already in the database**, not only the current batch, so a firm found again in a later city
   becomes an office of the existing lead (cross-city rule) before any paid step.
2. **Exclude non-targets** (they are not customers at all; this is not a quality filter). The list:
   - metering competitors (ista, Techem, Brunata, Minol, Kalo, and other Messdienst firms)
   - cleaning firms
   - commercial-only managers
   - closed businesses (Overture `operating_status`, dead websites)
   - not a property manager at all: other businesses that Overture files under real estate
     (shops, showrooms, trades, lawyers, insurers, ...)

   This step uses a keyword rule on name and Overture category, before any paid step, plus a hand
   check of 50 random kept and 50 random excluded rows per wave. Non-targets the name can't reveal
   (e.g. "XY Immobilien" that only sells, or only manages offices) are caught by the website
   check in the Qualify pass (5.1 step 5).

   **Brokers (Makler) are kept** (7 Dec 2026) and flagged `broker`. The flag is a note, not an exclusion: state
   `proven` (clear proof, tier D) or `suspect` (researched like any lead; 2.4, changed 21 Dec 2026). Evidence is stored
   in `broker_evidence`. The Qualify pass checks for an own management arm or a sister management firm (5.1 step 6b).

   **Caretaker firms (Hausmeisterservice) are kept, flagged `caretaker_check`.** Some also manage
   buildings, or coordinate meter-reading access. The Qualify pass records which, and sales or the
   hand check decides case by case.
3. **Recall check per wave:** the share of directory members in that area (VDIV, BVI, GdW branches)
   that Overture plus web search also found. Below 80% means the category filter or search queries
   need fixing before the next wave. Berlin stays a second benchmark: the case-study Google list
   gives a direct comparison there.

### 4.4 Name classifier for borderline names

Leads whose name has no management term go to a cheap model call (50 names per call: name,
Overture category, website domain). Labels: `property_manager` / `broker` / `not_property_manager`
/ `unclear`. Only `not_property_manager` excludes, and `broker` sets the broker flag (7 Dec 2026); both only when the name
itself shows it. Code checks that:
- `broker` needs sales wording in the name (Makler, Vermittlung, Verkauf, a brokerage brand).
- `not_property_manager` needs the model to point to the business word in the name (Glaserei,
  Boutique, Kanzlei, ...). Real-estate, developer, holding and generic words never count, and a
  name with a real-estate word (Immobilien, Wohnungs-, Grundstücks-, Verwaltung) is never excluded.
  "Haus" counts as a real-estate word only on its own or as Haus-/Hausverwaltung/Hausverwalter,
  not inside another word (Rathaus, Autohaus, Brauhaus, Kaufhaus can be excluded; 10 Dec 2026).
- Everything else is `unclear` and is decided by the website check (5.1 step 5).
- Developers (Bauträger, Projektentwicklung) stay in: they may manage what they built.

Model: the mini model (nano ignored "when in doubt: unclear" in the first test). Name-excluded
leads go to the Excluded tab with the label, so a wrong one can be revived.

### 4.5 Stage 1 output

`leads` table in SQLite, plus the **Leads** tab of the Google Sheet with base fields only and all
KPIs set to `not_researched`. Sales can already see the full list per city.

**Size estimate (to be measured):** in Berlin, 2,093 candidates entered the database for 3.9M
inhabitants, which became 1,115 leads after dedup and filtering. Scaled to Germany (84M), that is
about **45k candidates and 20–25k leads**. VDIV alone has about 4,100–4,300 member firms managing
8.7M units.

---

## 5. Stage 2: research the KPIs with evidence

### 5.0 Passes

Collect and filter first (Stage 1, then the Qualify pass), then research every remaining lead in
depth. **No lead is dropped for quality.** Every non-excluded lead stays on the Leads tab with its
scores, and sales decides whom to filter.

| Pass | Runs on | Steps (5.1) | Purpose |
|---|---|---|---|
| **Qualify** | every lead from Stage 1 | 1–6 | Find the website (if missing), crawl, extract, check in code, catch non-targets the name hid, record associations. Labels the lead (segment found, named person found, site alive, caretaker role) and gives first KPI values. |
| **Deep** | every non-excluded lead, in wave order (batch by batch), not Fit order | 7–8 | Topic crawl of the own site (job ads, tenant notices, magazines, portfolio pages), then a web search for every KPI still missing, in Fit priority order. Reviews for sales-test leads only. |
| **Score and publish** | every lead, after each pass | 9–10 | Compute Fit, Access, tier, research gaps (2.4) and call notes (2.5), and publish to the sheet. Leads appear after Qualify and are updated after Deep. |
| **Check** | tier-A leads first, then a sample of B | 11 | A person checks the evidence of the priority KPIs and the contact (~2 min per lead). Sets the **Checked** column. Not a gate: unchecked leads still appear. |

- **Budget:** the Deep pass has a per-batch safety budget, set after the pilot as part of the
  OpenAI cost review. If a batch hits it, the run pauses and reports. It does not skip leads.
- **Checked values:** `not_checked`, `ok`, `corrected`. A fact the checker finds wrong is set to
  `rejected` (2.2) and the lead is re-scored. Its error class goes into the stop-rule count
  (section 7).

### 5.1 Steps

**Qualify pass**

1. **Find the website** (only for leads without one): one web search for the company's site or
   its directory pages (Gelbe Seiten, 11880, Das Örtliche), merged into one call. Found pages go
   to step 2. In Berlin this was the costliest step per useful result ($0.043/firm, 6–35%
   success), so it runs only on leads that passed exclusion.
   - **Website write-back** (10 Dec 2026): a site found with less than high confidence (step 1) or
     later in Deep is stored as the lead's website when a page on that domain confirms the firm
     (Impressum, or name plus street/postcode). The lead then gets the normal own-site crawl
     (step 2) and the phone/e-mail scan (6d). Found in the NRW run: leads with own-site pages but no
     website, so no Impressum crawl and no Telefon Zentrale (e.g. Willi Niesen Hausverwaltungen).
   - **Points to another lead** (10 Dec 2026): if the found site is the website of another lead,
     the lead is not researched on its own. A **branch office** (the name carries the other lead's
     brand or short name, e.g. "Bgfg Verwalterbüro Horn" → Baugenossenschaft freier Gewerkschafter,
     bgfg.de) is merged into that lead as a branch address (KPI 13). Anything else goes to the
     duplicate review list (4.3) as a **possible duplicate** with both names and the shared domain
     (e.g. Willi Niesen Hausverwaltungen e.K. → Niesen Immobilien GmbH).
2. **Crawl the company's own site** (plain HTTP; headless Chromium via Playwright only as fallback
   for JavaScript-only pages, same robots.txt, delay and cache rules; `LS_BROWSER=0` turns it off). Up to about 10 pages,
   split into numbered text blocks and saved:
   - Impressum: always gets a reserved slot; it supplied half of Berlin's contacts
   - Ansprechpartner: often listed per building, address or neighbourhood; also gets a reserved
     slot
   - Team, Kontakt, Über uns, Leistungen, Mieterservice/FAQ
   - linked PDFs (pdftotext, OCR fallback)
3. **Extract** with one OpenAI call per lead, using **Structured Outputs** (strict JSON schema).
   - The model returns, per KPI: value, block ref and a short exact quote from that block.
   - Code finds the quote in the saved block and slices the full sentence, list item or table row
     around it (2.2); that slice, not the model's text, is stored as evidence.
   - This removes the quote mismatches and repair calls that made up 15 of 35 calls in the Berlin
     pilot.
   - **Model and input (8 Dec 2026):** gpt-6-luna (`LS_QUALIFY_MODEL`), not the whole pages but a
     cleaned, relevant selection: menus, cookie and generic DSGVO text, social/copyright lines and
     footers repeated across pages are dropped (blocks with a phone, e-mail, address, unit count,
     role or KPI word are never dropped); per page the head, the KPI/contact/topic sections and
     their neighbours go in, contact pages whole; block ids are kept so quotes still verify.
     A/B on 40 leads: KPI facts 83 vs 80 (mini), cost $0.0015 vs $0.0155 per lead; luna returns
     fewer contacts with phone or e-mail (70 vs 143), which Deep round 2 recovers.
     `page_reads` records which blocks each pass sent.
   - **Batch API for every extraction** (8 Dec 2026) when a run has 20+ leads: one batch per stage,
     cancel after `LS_BATCH_WAIT_MIN` and run the rest synchronously, resumable via `batch_jobs`.
     Web search stays synchronous (no batch discount on search fees).
4. **Check in code (no model reviewer):**
   - The quote must be on the page.
   - Numbers, phones and e-mails must be inside the quote.
   - Enum values must be valid.
   - A personal number must differ from the office main line and appear in the same quote as the
     person's name.
   - The known traps (section 6) are coded as rules.
   - **Write-time rules** (9 Dec 2026, after the validation run):
     - Every contact write path reads the printed title next to, below or before the name
       ("Vertreten durch: …", "(Geschäftsführung)"). Impressum labels, qualifications and company
       names are removed from the role text; the surname rule applies.
     - HR/Talent, Kommunikation/PR/Marketing and IT are staff. A model "staff" with a printed
       decision title is upgraded (not caretakers).
     - KPI 1 parses Tsd/Tausend/Mio and rejects references, single buildings or quarters,
       thresholds, sub-networks and built units, with a reason.
     - Every phone goes through one gate (upsert_leads, OSM, channels, contacts): fixes +4949, a
       trunk 0 after +49 and (0); drops dates and numbers without area code.
     - Numbers from data-protection, authority or emergency pages, or from other businesses, are
       third_party, never Telefon Zentrale.
5. **Non-target website check:** if the extracted services show commercial-only, cleaning-only, metering services, or no property management at
   all (another business; only when no residential segment or building manager was found), the lead moves to the
   Excluded tab with the quote as the reason. Caretaker firms get their `caretaker_check` role
   recorded (also manages buildings / coordinates meter access / neither).
5b. **No information** (10 Dec 2026): a lead with **no website** (none in the lead record and no
   page of its own site stored; directory, register and portal pages don't count) **and no phone or
   e-mail anywhere** (lead record, contacts, confirmed channels) moves to the Excluded tab with
   reason `no_information`. Sales can't call or verify it (found in the NRW run: "Halle 17",
   "Rathaus Düsseldorf-Benrath", "Göttersiedlung Am Königsforst", tier D, Fit 0, nothing found).
   Checked after Qualify, after Deep and before every score and export; a lead that later gets a
   website, phone or e-mail comes back automatically.
6. **Association:** from directory hits in Stage 1, plus "Mitglied im …" text or logo alt text on
   the crawled pages.
6b. **Broker relation** (flag B; 7 Dec 2026; for leads flagged `broker` by name or by broker-only
   services): own management arm from the extracted services (`broker_pm_arm`); sister management
   firm from the Impressum or footer, or another lead with the same owner or managing director,
   phone, address or domain (`broker_sister_pm`, linked both ways, with the sister firm's name,
   website, city and evidence). Otherwise `broker_only`. A sister firm not yet in the database is
   added as a lead (source `broker_sister`). Changed 21 Dec 2026: this step also sets the broker state
   (`proven` | `suspect`, rule R9, 2.4) from the stored evidence; an own management arm (KPI 2 found or a building
   manager contact) makes the lead `suspect`. The step runs after the Qualify pass and again after every Deep
   round, because the broker flag can be set later by the website check (until 21 Dec 2026 it ran once, so 552 leads
   flagged in the Deep pass never got a relation).
6c. **Code-only signals from the crawled pages** (no model call): digitalisation wording and tools
   (KPI 12), parent or owner wording in the Impressum (KPI 14, matched against the acquirer list,
   4.2), branch addresses (KPI 13).
6d. **Phones and e-mails by pattern** (8 Dec 2026, `channels`): every number and address on the
   stored pages, labelled office / direct / mobile / unclear / third_party (emergency and
   service-provider lists, other firms), with page, block and quote. Stored as **pending**: nothing
   reaches the lead, contacts or sheet until Deep confirms it. A value other than the company's
   main number or general e-mail is only useful with a person **and** designation in a relevant
   role; otherwise it stays pending.
6e. **Merge** (10 Dec 2026; code only, `merge`). Runs at three points: (1) Stage 1 dedup (4.3),
   (2) here, after Qualify and before Deep, so a duplicate is never deep-researched twice, and
   (3) in the safety net before every score and export (8c). Idempotent; every merge logged.
   - **Register number** read by code from the Impressum: type (HRB, HRA, GnR, PR, VR), number
     **and court** (numbers are unique only per court). Only the number printed next to the
     lead's own firm name counts as its own; other numbers on the page (parent, general partner of
     a GmbH & Co. KG, sister firms) are stored as related entities with their names.
     Measured 10 Dec 2026: 62% of leads with an Impressum print one (court found in 92%); of 25
     numbers shared by two leads, ~14 were the same company, ~7 parent/subsidiary or brand, ~4 wrong
     matches without a court.
   - **Automatic merge** (same legal entity): same register type + number + court as each lead's
     own number; or same confirmed website domain plus the same street address or managing
     director. The lead with more evidence survives and takes over facts, contacts, sources and
     offices; the other is marked `duplicate of <id>`, never deleted. A branch office (5.1 step 1)
     becomes an office address (KPI 13).
   - **Group link, not merged:** a lead whose Impressum names another lead's company (parent,
     general partner, "ein Unternehmen der …") or prints another lead's own register number. Shown
     in "Muttergesellschaft / Gruppe" (KPI 14) with the quote.
   - **Review list** (`data/reports/duplicate-review.json`): weaker matches (same domain only, same
     phone only, similar name in the same city, family firms).

**Deep pass**

7. **Deep research** in two parts (changed 3 Dec 2026 after the Hamburg pilot: 83% of the facts the
   web search found were on the lead's own site, on pages the first crawl skips):
   - **7a. Topic crawl of the own site** (no API cost). Candidate URLs come from the home page, the
     pages already read and the site's sitemaps (robots.txt `Sitemap:` lines, `/sitemap.xml`,
     `/sitemap_index.xml`, `/wp-sitemap.xml`). Code scores each URL by its path and link text:
     meter/billing words (Ablesung, Heizkosten, Betriebskosten, Zähler, Verbrauch, UVI) > job ads
     (Karriere, Stellenangebote; billing or building-management jobs higher) > tenant/member
     magazines, reports and flyers (PDF) > portfolio and reference pages > news > Standorte /
     Niederlassungen pages (KPI 13). Pages dated older
     than 5 years, application forms, internships/apprenticeships, Exposés, sample documents and
     pagination are skipped. Job and news listings are followed one level to matching detail pages.
     At most 8 pages per lead (per kind: job 3, PDF 3, tenant 4, portfolio 2, news 2). Steps 3–4
     run on them.
   - **7b. Web search for every KPI still missing** after 7a, in Fit priority order: 5, 7, 8,
     8b ERP, 4 (building manager), 6, 1, 2, 10, 3 (personal number). KPI 9 has its own step (8).
     The OpenAI `web_search` tool returns URLs only (job boards, news, PDFs on other hosts,
     association directories, own-site pages 7a missed). The crawler fetches those pages, and steps
     3–4 run on them, reading **every KPI from every new page**. Snippets are never accepted.
     **Search in rounds** (decided 7 Dec 2026), not one targeted search per KPI:
     1. **Round 1, broad (gpt-6-luna):** every missing KPI and every keyword in one call, as many
        pages about the company as possible (own-site `site:` searches with different keywords and
        PDFs, then the wider web), up to 10 URLs.
     2. **Round 2 (gpt-5.4-mini):** only the KPIs still missing after round 1's pages are read. The
        prompt lists the pages already read, so the search looks elsewhere. Up to 6 URLs.
     3. **Round 3 (gpt-5.4-mini):** the same, if anything is still missing **and round 2 brought
        new pages** (7 Dec 2026: round 3 added 2 of 104 lead-KPI pairs, none for KPI 5 or billing).
        **Off by default since 8 Dec 2026** (`LS_GAP_ROUNDS=2`).
     **Extraction per round (8 Dec 2026):** round 1 reads with gpt-6-luna the new pages, the blocks
     of the qualify pages that qualify did **not** send, and up to 4 relevant own-site links the
     crawler saw but did not fetch (`site_links`). Round 2 reads with gpt-5.4-mini **all pages in
     full** (cleaned, not cut; split into budget groups), so details luna missed are caught. Deep
     facts merge; a later round never deletes an earlier valid fact. Deep runs in stages across all
     leads (topic crawl, round 1, round 2), one extraction batch per stage. Unclear phones/e-mails
     and pending personal ones without a known person are a search gap (KPI 17): the search looks
     for the person and their designation behind the value. Tier D gets no Deep. Test on 30 leads:
     $0.039 per lead, facts 127 vs 66 in the old Deep.
     A round runs only if something is missing. Why rounds: the same single search found KPI 5 for
     7 leads in one run and 4 in the next (8 leads across 4 runs), so one search finds about half of
     what is findable.
     - **One search per round** (7 Dec 2026): `max_tool_calls` 1 plus a prompt line ("use the web
       search tool exactly once, with several queries in that one search"); without the line
       gpt-5.4-mini runs 2. Test on 33 pilot leads, 3 rounds against the earlier single mini search
       (cap 3): KPI 5 on 6 and 8 leads (two runs) against 7 and 4, billing on 15 and 19 against 12,
       lead-KPI pairs 93 and 104 against 80, at $0.10 per lead (search $0.067, extraction $0.036)
       against $0.15.
     - **Pages already held are not fetched again** (any spelling: trailing slash, `www.`, index
       page). A page already read in the deep pass (7a or an earlier round) is skipped; a page read
       only in qualify (shared input budget, long pages cut) is read again from the stored copy on its
       own budget. Found 7 Dec 2026: a team page came back with a trailing slash and was read again.
     - **Deep-pass contacts: relevant roles only** (7 Dec 2026): building manager, billing staff,
       head of department, CEO/owner. Other staff (HR, cleaning, reception, trainees, caretakers) are
       not extracted again. Since 8 Dec 2026 staff contacts stay in the database only: not on the
       sheet and not counted for Access. The deep call is
       given the contacts already stored (name, role, phone and e-mail yes/no) and returns only new
       people or new details for known ones. In the pilot, staff were 48% of contact rows, and one
       team page of 85 people filled the 12,000-token output limit.
     - **Output limit guard:** if a deep call still hits the output limit, its pages are split in
       half and read again; a single page is retried once with twice the output budget.
   - **Search backend: OpenAI `web_search`** (decided 7 Dec 2026, after the Serper comparison: on par
     in quality, cheaper, but Serper credits are bought separately while OpenAI credits are already
     available). The Serper code is removed.
     - **Same rounds, more KPIs:** the context KPIs 12–15 and the broker relation are asked in the
       same rounds, after the metering KPIs, not in a separate search step. Metering (5) stays first.
       They ride along in every round that runs anyway (round 1: all; rounds 2–3: only those still
       not found) and **never start a round on their own**: a round runs only when a metering or
       other scoring KPI is missing (decided 7 Dec 2026).
     - **Caps per step** (`search.STEP_CAPS`, `LS_CAP_<STEP>`): gpt-5.4-mini runs one search more than
       the cap (measured 7 Dec 2026: cap 1 → 2 searches, 2 → 3, 3 → 4); gpt-6-luna keeps to it. Each
       search costs $0.01 plus its content tokens, so the caps are set from the 33-lead test.
     - **Forced tier C and tier D leads** (VC/PE-owned, brokers, non-managers, 2.4) get a lighter gap call: only the broker
       relation, ownership and the metering KPIs, with a lower cap. No lead is skipped. Changed 21 Dec 2026: suspect
       brokers (2.4) get this light round first; the Deep pool selects them by their fresh tier (scored without the
       flag), not by the stored tier D, so a former tier D suspect that now scores A, B or C is researched.
   - **7c. LinkedIn profiles** (moved into the deep pass 3 Dec 2026; changed 7 Dec 2026):
     - **Public links first, for every named contact, no API cost:** linkedin.com/in/ links on the
       lead's own crawled pages (raw HTML in the fetch cache) and in the search traces already paid
       for (gap search sources). Accepted when exactly one link carries the contact's first and last
       name in its URL.
     - **Explicit search only for senior people:** up to 3 CEO / owner / Vorstand /
       head-of-department people per lead, CEO first, still without a link. Never for other staff
       (caretakers, cleaners, technicians, assistants).
     - **One gpt-6-luna web-search call per lead** for all its senior people (default since 7 Dec
       2026, `LS_LINKEDIN_MODE=lead`; cap 2).
     - LinkedIn itself is never fetched (its terms forbid automated access); only profile URLs that
       appear in the search results are used.
     - Code accepts a URL only if it is a personal profile (`linkedin.com/in/...`), it appears in the
       search trace (not only in the model's answer), first and last name match the profile name or
       URL, and the company is named in the result. Otherwise no link (stored as "searched, not
       found", so it is not searched again).
     - Phones and e-mails never come from LinkedIn. The `linkedin` step backfills older leads.
     - Hamburg test (33 leads): 21 senior people searched, 5 profiles found.
   - **7d. Context sources** (7 Dec 2026): KPIs 12–15 and the broker relation, beyond the own site.
     - **No separate search call:** asked in the 7b gap call (above), e.g. takeover, digitalisation,
       Standorte and managing-director news, and for brokers a sister management firm.
     - Found pages are fetched and checked like any other (2.2, third-party rules).
     - **Acquirer reverse match:** monthly crawl of the acquirer sites (4.2); named firms are
       matched to leads by exact name and city.
     - ~~**Handelsregister**~~: skipped (10 Dec 2026, see 4.2).
8. **Tenant reviews (KPI 9, +5 Fit; decided 3 Dec 2026):** after the deep pass and **before
   scoring**, for every researched lead that can reach tier A/B (a segment was found).
   - One Google Places Text Search per lead ("name, street, city"), with a field mask of only
     `places.id,places.displayName,places.formattedAddress,places.websiteUri,places.rating,places.userRatingCount,places.reviews`.
     That makes it one call per lead (Text Search Enterprise + Atmosphere SKU).
   - Accept the match only if the address or website agrees with the lead.
   - Google returns at most 5 reviews per place.
   - **Spending limit:** a hard request cap, a budget alert on the Google Cloud project, and a
     dry-run count before sending (Hamburg pilot 1+2: 163 leads, 127 requests not yet cached).
   - A keyword filter (Ablesung, Ableser, Heizkosten-/Neben-/Betriebskostenabrechnung,
     Nachzahlung, Messdienst names) runs first, then a **complaint classifier** (gpt-5.4-mini):
     a review counts only if it is about meter reading, the utility bill or the metering company
     **and** the reviewer is unhappy about it. Themes: late bill, estimated reading, back payment,
     wrong bill, missed reading appointment, other.
   - **Only reviews from the last 2 years count**; older complaints are kept in the count but
     never scored.
   - Store the review excerpt, date and rating; **no reviewer names**.

8b. **Guessed e-mail** (added 7 Dec 2026; code only, no model or search calls): for the best
   Access contact of each management type that has **no published e-mail**.
   - **Purpose:** the second round of contact, after the first call, so sales can show they already
     have the address. **Never used for cold outreach.**
   - **Pattern** from the published personal addresses of other contacts on the **same domain**:
     `high` when at least 2 agree and none contradicts, `low` when only 1 shows it, no guess when
     the firm's addresses use mixed patterns. Hamburg (7 Dec 2026): 210 leads have a named contact
     without an e-mail; for 51 the pattern is known. Patterns seen: f.last 161, last 157,
     first.last 132, flast 9.
   - **Names:** titles (Dr., Prof., Dipl.-Ing.) dropped; umlauts, double and middle names written the
     way the firm's own addresses write them.
   - **Check:** the domain must have an MX record. Mail servers are never probed and no test mail is
     sent.
   - **Stored apart:** field `email_guess` with confidence, pattern and the example addresses it came
     from. Never written to `email`, never treated as evidence, **never part of Access (2.4)**,
     no call-note point.

8c. **Safety net** (9 Dec 2026; code only, `step_guard`): runs the phone safety net (the phone gate
   on stored rows, third-party relabel, numbers shared by 3+ leads with different domains that none
   prints on its own Impressum/Kontakt page), the role repair (`roles.repair`), the no-information
   check (5b) and the merge (6e, point 3). Runs after the
   channel scan, after Deep, and before every score and export. Only fixes stored data, no model or
   web calls; idempotent; about 1 s per 6,000 leads; every change logged in `data/reports/`.

**After each pass**

9. **Score:** Fit, Access, tier and research gaps (2.4); call notes (2.5).
   - **Audit** (9 Dec 2026, `lead_scraper.audit`) after score and export.
     - **Hard checks:** bad phone formats; a number shared by 3+ unrelated leads; a label,
       qualification, company name or non-target department as the shown contact. Any hit prints
       "AUDIT FAILED" and the run exits with code 2.
     - **Soft checks** (reported only): office numbers from privacy or emergency pages; a
       non-decision contact shown while a decision maker exists; a CEO-like title on the page for a
       contact stored as staff; an implausible or reference-like portfolio.
     - Reports: `data/reports/audit-<batch>-<ts>.md/.csv`.
10. **Publish** to the Google Sheet (5.3).
11. **Check** (people, see 5.0).

### 5.2 OpenAI setup

- Key read from the file path in config (`OPENAI_KEY_FILE=openai.key`), never printed, never
  logged, never committed. `.gitignore` already covers `*.key`. Set a **monthly budget limit** on
  the OpenAI project; the old pipeline once routed a batch to an unfunded account through a stray
  environment variable.
- **Models are config values, not code.** The key currently lists `gpt-5.4-mini`, `gpt-5.4-nano`,
  `gpt-5.5` and others. Pilot candidates: a mini-class model for extraction and a nano-class model
  for classification and review themes. The pilot measures accuracy per dollar on the benchmark
  cohort (M3); the choice is made at M4.
- **Batch API** for extraction (about half price, asynchronous, fits the resumable batch design).
  Synchronous calls only for web-search steps (1, 7, and the 4.2 gap fill).
- **Short prompt:** a one-page field guide per KPI. In Berlin, a longer prompt made the model skip
  fields it had itself described.

### 5.3 Google Sheet layout

| Tab | Content |
|---|---|
| **Leads** | **All non-excluded leads**, with filters, so sales selects by Tier, Fit, Access and flags. One row per lead, sorted Tier → Fit → Access → Portfolio size. Columns: Tier, Fit, Fit breakdown ("meters read in person +35; VDIV +5"), Access (highest across types), best contact + Access label per type (WEG, rental, own stock), Building manager found, Call notes, Research gaps, Research status, Checked, `caretaker_check` flag, Broker relation (flag + sister firm or broker: name, website, city, link), Digital flag, Cities active (count + list), Owner (independent / group / VC-PE owner, with source), Legal history (latest events, with source), E-Mail (geraten) of the best contact (step 8b, always labelled as a guess), base fields, then for each KPI: value, status (2.2), evidence link. KPI 3 and 4 cells show the overall best contact. |
| **Sales** (8 Dec 2026) | The sheet the sales team works from, one row per company, with a filter on every column. Tier, Firma, Bezirk/PLZ (the office we found, in the search city), Weitere Städte (other office cities, incl. the Impressum seat of the same company), Website, Segment, Wohnungen; single-value filter columns Ablesung (KPI 5), Abrechnung (8), Messdienst (6), Vertragsende (7), Software (11); best contact: Ansprechpartner, Rolle, Verwaltungsart, Zuständigkeit, Telefon direkt, E-Mail direkt, LinkedIn; Telefon Zentrale, E-Mail Zentrale, E-Mail (geraten); Weitere Kontakte (3, by decision power) + Alle Kontakte (link to the lead's rows in Contacts); Gesprächsnotizen, Fragen, Muttergesellschaft / Gruppe (other legal entity in the Impressum with its city, and/or the KPI 14 group or VC/PE owner), Ereignisse, Verband, Fit, Access, Quellen; then the sales feedback columns. Website and LinkedIn are links. An **Erklärung** tab describes every column. |
| **Contacts** | One row per named contact: lead ID, management type (or "all"), role, role text, responsibility (buildings, addresses, districts), personal number, e-mail (published), **E-Mail (geraten)** (step 8b: address, confidence, pattern source; labelled as a guess), Access, LinkedIn (senior contacts, step 7c), evidence link |
| **Evidence** | One row per fact: lead ID, KPI, value, status, quote, URL, source type, publisher, publication date, date read, historical flag |
| **Excluded** | Non-targets (the 4.3 list) with the reason and, when found by the website check, the quote |
| **Sources & runs** | Per wave and batch: candidates, excluded, leads per tier, Deep passes run, precision of checked facts, demos booked per tier, cost per lead and per booked demo |
| **Sales feedback** | Per called lead: right person reached (y/n), lead fit as described (y/n), demo booked (y/n), which call-notes point opened the conversation, wrong facts noted. Feeds calibration (2.4) and the stop rule (section 7). |
| **Definitions** | The KPI definitions (2.1), statuses (2.2), scoring tables (2.4) and call-notes point types (2.5) |

- Written by a Google service account with access to the sheet only. **Deferred (3 Dec 2026):** until
  then the export writes CSV files and the sheet is updated by uploading them.
- SQLite is the master copy. The sheet is rebuilt from it with no network or model calls besides
  the Sheets API.
- **Size:** about 70 columns on Leads (≈17 base fields, ≈12 score and flag columns, 30 KPI columns,
  ≈9 per-type contact columns). 25k leads × 70 ≈ 1.75M cells, under the 10M-cell limit together
  with the other tabs. If Evidence grows too large, split it into one tab per wave.
- **Personal data:** names and direct numbers stay in the private sheet. Never put them in git,
  logs, or any public copy. Outreach needs its own legal basis (B2B legitimate interest, opt-out).

### 5.4 Cost estimate (to be replaced by pilot numbers)

| Item | Estimate |
|---|---|
| Discovery (Overture, OSM, directories) | free |
| Discovery gap fill (OpenAI web search per postcode/city) | OpenAI credits; measured in the pilot |
| Qualify pass, per lead (crawl + one extraction, Batch prices) | ≈ $0.02; Berlin extraction was $0.018 on Claude Haiku |
| Qualify pass, 20–25k leads after exclusion | ≈ $400–500, plus website searches for leads without a site |
| Deep pass, per lead (web search, more pages) | measured in the pilot; may be several times the Qualify pass |
| Tenant reviews (30–50 sales-test leads) | remaining Google free credits; hard request cap |
| **Main cost measure** | **cost per booked demo**, then cost per lead |

OpenAI costs are reviewed after the pilot (M4).

---

## 6. Mistakes from the case study and how the rewrite avoids them

| # | Mistake in the case study | Rule in the rewrite |
|---|---|---|
| 1 | A second model reviewed every fact. It cost about 7× more, rejected good facts over wording, and didn't change sales decisions. | No model reviewer. Code checks only (5.1 step 4) plus hand checks (Check pass, fact samples). |
| 2 | Exact quote matching was too strict; loose matching let invented facts through. | Span-anchored quotes: the model copies a short quote, code locates it in the block and slices the sentence around it (2.2). Numbers, phones and e-mails must be inside the slice. |
| 3 | Malformed output triggered repair calls (15 of 35 calls). | Structured Outputs with a strict schema. |
| 4 | Parking spaces counted as flats. | Rule: units must be Wohnungen/Wohneinheiten/Einheiten; Stellplätze/Garagen are rejected. |
| 5 | Regional totals read as city totals; group totals read as one company. | Store `scope` (`company` / `group` / `region`) and the geography as written. Only `company` scope scores. Never add up numbers. |
| 6 | Smoke detectors read as heat meters. | Rule: Rauchwarnmelder is never a consumption meter. |
| 7 | Old job ads and dated pages read as current. | Store the page or ad date. Facts older than 5 years are flagged `historical`; the KPI stays `not_published` and the call notes show them for verification (2.2, 2.5). Page dates are detected for only about 7% of pages (7 Dec 2026), so date detection is improved before the 4-city run. |
| 8 | "Our customers" misread as "existing Heidi customer", which excluded good leads. | No existing-customer field until the CRM merge (section 9). |
| 9 | A metering provider named only in a privacy notice or an example list counted as their provider. | Status `found_indirect`: shown, never scored (2.2). |
| 10 | Cleaning, caretaker and letting firms slipped into the top tiers. | The 4.3 exclusion list by name, then the website check (5.1 step 5). Caretakers kept with a `caretaker_check` flag and decided case by case. Hand check per wave. |
| 11 | Places queries hit the 60-result cap per district. | Discovery uses Overture bulk data, which has no per-query cap (4.1). |
| 12 | Four parallel writers caused "database is locked"; Scrapy shards deleted each other's queues. | SQLite in WAL mode with a busy timeout, or one writer process; a separate job directory per worker. |
| 13 | Long runs died on the laptop. | Small batches with saved ID files. Every stage is idempotent and resumable. Batch API jobs are tracked by ID. |
| 14 | The Impressum was dropped by the page budget, so contacts were lost. | Impressum and Ansprechpartner pages always get reserved crawl slots. |
| 15 | Website search for firms without a site cost the most per result. | Queries merged into one call; runs only for leads that passed exclusion (5.1 step 1). |
| 16 | Search snippets were tempting as evidence. | Snippets only give URLs; the page itself is fetched and checked. |
| 17 | A hard-coded list was typed from memory (Berlin state-owned companies). | Every hard-coded entry carries a verified source URL. |
| 18 | New adapters were built for one-off edge cases. | A new source is added only if it raises KPI yield on a second cohort. |
| 19 | Before/after comparisons ran on changing data. | A frozen benchmark cohort with a hand-labelled answer key (M1). |
| 20 | A long prompt made the model skip fields. | A one-page field guide. Fields that structured data can answer (address, association from a directory) are set by code, not the model. |
| 21 | Expecting metering facts from websites (1–2% yield). | KPIs 5–7 are "found if published, otherwise ask on the call" (research gaps). The Deep pass searches further, with a bounded source list. |
| 22 | IVD's robots.txt disallowed scraping. | Check robots.txt per host and log every skip. |
| 23 | Optimised for breadth: company count (the "~2,000 companies" competitor benchmark) and indicator yield, with loose acceptance of facts. | Quality first: research focuses on the facts that drive conversion, precision beats recall, and success is measured by demos booked. Nothing is dropped for quality; scores and checks guide sales, and sales filters. |

---

## 7. Milestones

| # | Milestone | Done when |
|---|---|---|
| M0 | **Setup:** repo skeleton (`lead_scraper/` package, config, SQLite schema for leads, pages, blocks, facts, contacts, runs, sales feedback), key handling, OpenAI budget limit, Sheets service account, CI tests offline with model calls faked | `pytest` passes and a dry run prints a request and cost estimate without spending |
| M1 | **Benchmark cohort:** 150 Berlin companies from the prototype database (mixed sizes and segments), with hand-labelled values for the 10 KPIs | Answer key file committed (no personal data; contact fields stored as present/absent) |
| M2 | **Stage 1, pilot city:** default Hamburg (second-largest city; VNW directory). Overture extract for Germany, web-search gap fill for the city, OSM, directories, dedup, exclusion, recall check | Recall ≥ 80% against VDIV/BVI/VNW members in the city; Berlin re-check against the case-study Google list; hand check of exclusions done; lead count and web-search cost reported |
| M3 | **Stage 2, pilot:** Qualify and Deep passes on all pilot-city leads and on the benchmark cohort; Check of A leads | Precision on a 100-fact hand sample: **≥ 98% for priority 1–3 KPIs and contacts**, ≥ 95% for the rest. Model accuracy per dollar measured. Coverage reported but not a target. |
| M3b | **Sales test:** pick 30–50 pilot leads (mostly A, some B and C as a control); collect their Google reviews (5.1 step 8); sales calls them and fills the Sales feedback tab | Per tier: right person reached, fit as described, demo booked. A should beat B and C clearly; if not, the scores are recalibrated before Wave 1. Review availability measured. |
| M4 | **Decisions after the pilot:** score weights (from M3b), tenant concerns (collect for all, switch source, or sales-call field), paid enrichment (KPIs 3 and 4 gaps), model, Deep pass budget, OpenAI cost review | Decisions recorded in this file |
| M4b | **Final test run, 4 cities** (decided 7 Dec 2026): Köln, Düsseldorf, Hilden, Langenfeld. Large cities first, then the small ones, so firms already researched in a large city are linked as offices in the small city and not researched again. Everything approved before it is built; hardening and smoke runs below | No crashes; under 2% of leads fail for reasons other than a dead site; multi-city firms hand-checked (20); precision targets as M3; cost per lead measured; readiness review held. Only then M5. |
| M5 | **Wave 1:** ~80 cities over 100k, in batches of 10 cities | Sheet filled per batch. Run report after each batch; stop rule checked. |
| M6 | **Waves 2–3:** smaller cities and counties | Germany complete; refresh cycle defined |

**M4b preparation** (in this order):

1. **Build what is approved:** brokers with the sister-firm relation, KPIs 12–15 and the acquirer
   list, forced tier C, context KPIs in the gap call, lighter search for tier C, guessed e-mail (8b),
   better page dates (5.1 step 2 note). Handelsregister skipped (10 Dec 2026).
2. **New-city setup:** Germany-wide Overture extract (after open question 8), OSM city boundaries,
   postcodes for the gap fill, regional association parsers (VDIV NRW, VdW Rheinland Westfalen),
   municipal housing companies.
3. **Cross-city rule:** the same firm (domain, phone, or name + owner) found in another city becomes
   an office of the existing lead (KPI 13), not a merged duplicate and not a second deep research.
4. **Hardening:** retries with backoff for network errors and OpenAI limits; failed leads marked and
   retried; a per-batch budget guard and a dry-run cost estimate; one SQLite writer under load; cache
   size per 1,000 leads; the export at full size.
5. **Smoke run:** 10 leads per city through every step before each batch; stop if more than 5% fail.
6. **Order:** Köln, then Düsseldorf, then Hilden and Langenfeld.
7. **Scope:** Stage 1 and the Qualify pass on every lead; the Deep pass on a sample of 250 leads
   across the 4 cities (multi-city firms first, then a random mix by city size). Estimate: Qualify
   ≈ 2,800 leads × $0.02 plus website searches for leads without a site; Deep 250 × ≈ $0.10.

**Stop rule per batch** (pause and fix before the next batch if any of these happens):

1. Precision on the sampled priority facts or contacts drops below 98% (other facts: below 95%).
2. A wrong-company fact (namesake, parent or sister company) is found in a checked lead.
3. Sales marks more than 20% of called A leads as "not as described" or "wrong person".
4. More than 20% of leads fail crawl or extraction for reasons other than a dead site.
5. Cost per lead goes over 1.5× the pilot figure.

---

## 8. Expansion plan (after Wave 1, or on demand)

1. **Score calibration.** Learn the Fit and Access weights (2.4) from CRM outcomes after the
   monday merge (demo booked or not, who agreed to it) instead of starting values.
2. **Call-notes refinement:** drop point types that never open a conversation and add ones sales
   asks for, based on the Sales feedback tab and later CRM outcomes.
3. **Heating type** (central vs individual; individual heating changes the 2027 obligation).
4. ~~Property-management software~~: done as KPI 8b ERP (3 Dec 2026).
5. **Hiring signal** from public job ads (growing or stretched team).
6. **LinkedIn contact search** for roles, if KPI 4 coverage is low after the pilot. (Profile links
   for senior contacts already found run as 5.1 step 7c.)
7. **Paid B2B enrichment** for personal numbers, if M4 approves it.
8. **More tenant-concern sources:** portals and forums, with company matching.
9. **Dedicated tender search (low priority):** a regular feed from TED and the states' eVergabe
   portals for metering-service tenders, mainly from municipal housing companies.
10. **Refresh cycle:** monthly re-crawl of changed pages only (ETag / content hash). Leads that
    failed crawl or were excluded by the website check are re-checked. Weekly check of job ads
    (and tenders, if 8.9 is built).

---

## 9. monday.com merge (separate script, not a pipeline step)

Decided 3 Dec 2026: the pipeline researches every lead, monday leads included, and knows nothing
about monday. A separate script (`lead_scraper/crm.py`) compares the results with the monday export:

- **Match** on website or e-mail domain, then phone, then name + postcode, then name within the
  same city (few monday rows have a website).
- **Merge file:** each matched monday item next to the newly researched details (tier, scores,
  KPIs, notes, sources), for writing back into monday.
- **Sales-sheet filter:** drops companies already in monday from a sales CSV, so test sheets
  don't lead to double calls.
- Demo outcomes become labels for score calibration (8.1).

The earlier note analysis of the monday export (call notes, demo predictors) feeds the definitions
of KPIs 3–5 and the call notes. The export's "Imp - Hook" column shows the hooks sales already
uses, a check for the call-notes point types (2.5).

---

## 10. Open questions (defaults used until answered)

| # | Question | Default |
|---|---|---|
| 1 | Pilot city | Hamburg |
| 2 | Monthly budget cap for OpenAI | $300 for the pilot; reviewed at M4 |
| 3 | Google Places key for the sales-test reviews: which project holds the remaining free credits, and how many requests do they cover? | Request cap set from the remaining credit balance before any call |
| 4 | Google Sheet: new sheet, or tabs added to the Criteria sheet? | New sheet; the Criteria sheet stays the spec |
| 5 | Does a direct-dial extension (Durchwahl) count as a "personal contact number", or only mobile numbers? | **Decided:** a number counts as personal only if it is a mobile number or the page calls it a personal line (Durchwahl, direkt). A second office number printed next to a name is not proof; it is shown as an office line ("bei Name angegeben"). Extension-only numbers ("-23") are not combined with the main line. |
| 6 | Who hand-labels the benchmark cohort (M1), checks fact samples and checks A leads? | apsal-heidi: ~2 h per fact sample, ~2 min per A lead |
| 7 | Who on the sales team calls the M3b pilot leads, and when? | To agree before M3 ends |
| 8 | Overture places licence and attribution terms | **Decided 7 Dec 2026:** CDLA-Permissive-2.0, Apache 2.0 for Foursquare-sourced places, no ODbL (4.2). Credit "© Overture Maps Foundation" on any published copy. |
| 9 | ~~Handelsregister usage rules~~ (closed 10 Dec 2026: Handelsregister skipped, 4.2): the portal's rules page could not be reached (7 Dec 2026); limits known only from secondary sources | Use the stricter reading (≤ 50 lookups per hour, A/B leads and ownership hints only, no extracts stored). Build the step last; confirm the rules with the portal support first. |
| 10 | VC/PE acquirer list: who keeps it current? | apsal-heidi plus sales add names; each entry needs a source URL. Reviewed per wave. |
| 11 | Guessed e-mails (step 8b) are personal data generated by us: is the legitimate-interest note for GDPR in place? | Field kept internal (private sheet); used only in the second round of contact, never for cold e-mail. Check with whoever handles legal at Heidi before the first use. |
| 12 | M4b research scope | **Decided 7 Dec 2026:** Stage 1 and the Qualify pass on every lead of the 4 cities; the Deep pass on a sample of **250 leads** across the 4 cities (multi-city firms first, then a random mix by city size). |
