# Lead Scraper Germany

Pipeline that finds German property managers and housing companies and researches each one for
the Criteria-sheet KPIs, with evidence (URL + quote) for every fact. Plan: [PLAN.md](PLAN.md).

## Setup

```bash
uv venv .venv --python 3.12 && uv pip install -p .venv/bin/python -r requirements.txt
.venv/bin/python -m playwright install chromium    # crawl fallback for JS-only sites (LS_BROWSER=0 turns it off)
# keys (git-ignored, never printed): ./openai.key and ./google_places.key
```

## Run (SQLite is the master copy; every step is resumable; `--sample TAG` limits research steps to one sample)

```bash
python -m lead_scraper.pipeline discover hamburg [--toy]        # Overture -> leads, dedup, exclusions
python -m lead_scraper.pipeline directories hamburg [--full]    # VDIV Nord, BVI, VNW, cooperatives -> KPI 10, recall
python -m lead_scraper.pipeline classify --batch hamburg        # name classifier for borderline names (PLAN 4.4)
python -m lead_scraper.pipeline sample --batch hamburg --sample pilot1 --size 150   # tag a research sample
python -m lead_scraper.pipeline qualify --batch hamburg [--sample pilot1] [--limit N]   # website search, crawl, extract, checks
python -m lead_scraper.pipeline deep --batch hamburg [--limit N]      # web-search gap pass for KPIs 5/7/8 + contacts
python -m lead_scraper.pipeline score --batch hamburg                 # Fit, Access, tier, gaps, call notes
python -m lead_scraper.pipeline reviews --batch hamburg --test-leads 40 --max-requests 60 [--dry-run]
python -m lead_scraper.crm data/crm/monday-export.xlsx --batch hamburg   # mark leads sales already has (monday)
python -m lead_scraper.pipeline sample --batch hamburg --sample pilot3 --size 150 --priority   # members > housing > managers, skips monday leads
python -m lead_scraper.pipeline linkedin --batch hamburg --sample pilot1,pilot2 --tiers A,B --exclude-crm --test-leads 33   # senior contacts' LinkedIn (step 8b)
python -m lead_scraper.pipeline export --batch hamburg [--sample pilot1,pilot2] [--tiers A,B] [--exclude-crm]   # CSVs: sales view + full view
python -m lead_scraper.pipeline report --batch hamburg
python -m pytest -q                                                   # offline tests
```

## Modules

| Module | Step |
|---|---|
| `core.py` | paths, config, schema, KPI enums, OpenAI client |
| `discovery.py` | Overture Maps Places extract, relevance filter, dedup, non-target rules (PLAN 4) |
| `directories.py` | association member lists, KPI 10 facts, recall check |
| `classify.py` | name classifier for borderline names, with code guards (PLAN 4.4) |
| `crm.py` | match leads against the monday export (domain, phone, name + postcode/city); matched leads stay out of sales sheets |
| `crawl.py` | own-site crawl into numbered text blocks (PLAN 5.1 step 2) |
| `prompts.py`, `extract.py`, `checks.py` | structured extraction + code checks, no model reviewer (steps 3–6) |
| `search.py` | OpenAI web search: website finder, gap URLs, discovery gap fill (steps 1, 7) |
| `reviews.py` | Google reviews for sales-test leads (step 8) |
| `linkedin.py` | LinkedIn profile links for senior contacts via web search, checked in code (step 8b) |
| `score.py`, `notes.py` | Fit, Access, tiers, research gaps, call notes (PLAN 2.4–2.5) |
| `export.py` | sales and full CSV views, test-lead selection (PLAN 5.3) |
| `pipeline.py` | orchestrator |

Contact data stays local: `data/` is git-ignored.
