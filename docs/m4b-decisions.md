# M4b run: decisions taken without review (7 Dec 2026)

The user asked to proceed with best recommendations up to a 250-lead sheet and review the
decisions later. Each entry: decision, why, how to undo.

1. **Cross-city main lead = earliest batch, re-homed when its Impressum is in the new city.**
   Why: one lead per firm, research kept; the Impressum (legal address) names the head office.
   Undo: `excluded = NULL` on the twin and rerun cleanup without the re-home (discovery._rehome).
2. **Insurer and bank agency domains never match across leads** (allianz.de, ergo.de, ... volksbank*).
   Why: agencies share one domain but are separate firms (Allianz agency in Düsseldorf was made an
   office of a Hamburg Hausverwaltung with a wrong listed website).
3. **Franchise and broker chains (Engel & Völkers, Von Poll, PlanetHome, ...) stay merged across
   cities** as one lead with offices. Why: they are brokers (forced tier C) and KPI 13 has no Fit points.
4. **Municipal housing companies: none hard-coded.** GAG, SWD and WGH Hilden are VdW RW members;
   no Langenfeld municipal company could be verified.
5. **Gap fill run for all 4 cities** (172 searches, ~$9). Why: Düsseldorf association recall 73%
   (below the 80% target), Köln 85%.
6. **Deep sample (cut to 100 by the user, 7 Dec 2026; was 250) = multi-city firms first (cap 20), then a random mix proportional to each city's
   qualified leads (2/3 likely managers, 1/3 other).** Brokers (forced tier C) are left out of the
   sample: their Deep pass is the light tier-C search and the 250 Deep budget is better spent on
   managers. Sample drawn after Qualify, so leads Qualify excluded (not a manager) are not picked.
7. **Sheet = all 250 sample leads, best first** (tier, then Fit, Access), plus the full view of every
   qualified lead of the 4 cities.
8. **Smoke run passed** (10 leads per city: 0 failures, $1.25, ~$0.031 per lead incl. website
   search). Leads without pages were dead sites or robots.txt `Disallow: /` (respected), not crawler bugs.
9. **Full Qualify per city in PLAN order** (Köln, Düsseldorf, Hilden, Langenfeld) with budget caps
   $55 / $50 / $8 / $8 and a 5% failure stop after 50 leads. Estimate before the run: $74 (dry run).
10. **User change (7 Dec 2026): Qualify capped at 500 leads per large city, run in batches of 100.**
    Köln paused after its website searches ($22, cached, not lost); Düsseldorf 500 first, then Köln 500,
    then all of Hilden (80) and Langenfeld (64). The first 500 by lead id (effectively random), not by
    Fit. The 250 Deep sample is drawn from these ~1,150 qualified leads.
11. **User change: speed over size.** Qualify cut to Düsseldorf 200, Köln 200, Hilden and Langenfeld all;
    Deep on 100 (multi-city cap 20) instead of 250. Purpose of the run: check that the extras
    (KPIs 12–16, brokers, guessed e-mail) are fetched properly. Deep can be topped up to 250 later
    (sample_m4b is idempotent: rerun with --size 250 keeps the 100).
12. **User decision: guessed e-mail only with at least 2 agreeing staff addresses** on the domain;
    a single example is no pattern. Shared role addresses (info@, kontakt@) don't count as a contact's
    own address, so such a contact can still get a guess.
13. **Sheet:** one Google Sheet with tabs Sales (best first, one row per company: 97 of the 100, because
    3 sample leads share a company with another), Contacts, Evidence, Full (100 Deep). The full view of
    every lead of the 4 cities stays local (data/exports/full-m4b.csv, 2 MB).
