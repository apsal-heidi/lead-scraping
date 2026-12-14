"""Resumable Germany-wide runner (PLAN 4.1, 5.1, 7 "Stop rule per batch").

    python -m lead_scraper.runplan plan [--wave1-size 10]
    python -m lead_scraper.runplan status
    python -m lead_scraper.runplan run [--wave 1] [--batches 3] [--until-step qualify] [--dry-run] [--smoke 10]
                                       [--budget-usd X] [--batch-budget-usd Y] [--no-publish]
    python -m lead_scraper.runplan resume              (same as run, no filter: first not-done step of first not-done batch)
    python -m lead_scraper.runplan run --batches-custom rehearsal=koeln,duesseldorf [--from-step qualify] [--dry-run]
                                       (ad-hoc batch of existing city slugs, not-yet-researched leads only)
    python -m lead_scraper.runplan final-export [--out DIR] [--states ...] [--sample N] [--dry-run]
                                       (after the whole run: one xlsx + CSVs per Bundesland, all leads and tiers)
    python -m lead_scraper.runplan skip <batch> <step>
    python -m lead_scraper.runplan retry <batch>

A pipeline batch (w1-b01, ...) is a group of cities (lead_scraper.geo). leads.batch stays the city slug, so
the existing per-city pipeline steps work unchanged. Every step of every batch has a row in `run_state`; a step left
`running` by a crash is simply run again (each pipeline step is idempotent / resumes on its own).
Cities already done before the Germany-wide run (geo.DONE_SLUGS) are skipped.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import sqlite3
import threading
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from lead_scraper import core, geo

RUN_DIR = Path(os.environ.get('LS_RUN_DIR', core.DATA / 'run'))
MAX_ATTEMPTS = 3
INFLIGHT_DEFAULT = 2                    # batches in flight at the same time (env LS_INFLIGHT; Runner(inflight=) default is 1)

# ---------------------------------------------------------------- the step list (single place to change it)
@dataclass(frozen=True)
class Step:
    name: str
    scope: str          # 'city' = once per city, 'batch' = once per pipeline batch (all cities of it)
    label: str


STEPS = (
    Step('discover', 'city', 'Overture / discovery'),
    Step('osm', 'city', 'OpenStreetMap'),
    Step('directories', 'city', 'Association directories'),
    Step('fill', 'city', 'Web-search gap fill'),
    Step('classify', 'city', 'Name classifier'),
    Step('qualify', 'batch', 'Qualify pass'),
    Step('channels', 'batch', 'Phones and e-mails'),
    Step('guard1', 'batch', 'Safety net'),
    Step('deep', 'batch', 'Deep pass (tiers A-C)'),
    Step('context', 'batch', 'Context KPIs'),
    Step('guard2', 'batch', 'Safety net'),
    Step('score', 'batch', 'Score'),
    Step('audit', 'batch', 'Audit'),
    Step('report', 'batch', 'Run report'),
)
STEP_NAMES = tuple(s.name for s in STEPS)
STEP_BY_NAME = {s.name: s for s in STEPS}
SMOKE = 'smoke'                         # pseudo step after classify, only with --smoke N
SMOKE_STEPS = ('qualify', 'channels', 'guard1', 'deep', 'context', 'guard2', 'score', 'audit', 'report')
SMOKE_MAX_FAIL_PCT = 5.0                # PLAN M4b prep 5
STOP_FAIL_PCT = 20.0                    # PLAN 7 stop rule 4
STOP_COST_FACTOR = 1.5                  # PLAN 7 stop rule 5
DIRECTORIES_FULL = True                 # complete member lists in the production run
# Threads per step (10 Dec 2026: OpenAI gpt-5.4-mini limit 30k RPM measured, <0.2% used at 8 workers). Env override LS_WORKERS_<NAME>.
WORKERS = {name: int(os.environ.get(f'LS_WORKERS_{name.upper()}', n))
           for name, n in (('find_website', 32), ('crawl', 16), ('deep', 24), ('sync', 32))}
FILL_MAX_CALLS = 60
LOCK_RETRIES = 3                        # a step that fails with 'database is locked' is retried (steps are idempotent)                     # web searches per city for the gap fill (pipeline default)

# usage.step prefixes -> runner step (for cost estimates); anything else counts only in the pilot total
USAGE_STEP = (('search.discovery', 'fill'), ('classify_names', 'classify'), ('extract_qualify', 'qualify'),
              ('search.find_website', 'qualify'), ('extract_deep', 'deep'), ('search.gap', 'deep'),
              ('search.linkedin', 'deep'), ('reviews', 'deep'))

# USD per active lead of a new city, measured in the rehearsal (Köln + Düsseldorf, 10 Dec 2026, ~2,430 active leads;
# data/reports/rehearsal-20261210.md) with the searches that were free there (cached from the pilots: 323 website
# searches, 167 gap searches) added back: qualify = website search 0.0179 + Qualify extraction 0.0015 (direct, full price;
# 0.0003 in a batch); deep = 28% of leads x 0.058 (0.051 + the extraction share at full price instead of half). Fill is per city (FILL_MAX_CALLS searches) and stays on the measured value.
COST_MODEL = {'qualify': 0.0194, 'classify': 0.00003, 'deep': 0.0162}

CONTROL_DDL = '''
CREATE TABLE IF NOT EXISTS run_state (
  batch_key TEXT NOT NULL, ags TEXT NOT NULL DEFAULT '', step TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', started_at TEXT, finished_at TEXT, seconds REAL,
  report_json TEXT, attempts INTEGER DEFAULT 0, PRIMARY KEY (batch_key, ags, step)
);
CREATE TABLE IF NOT EXISTS run_control (key TEXT PRIMARY KEY, value TEXT);
'''


def ensure(db) -> None:
    geo.ensure(db)
    db.executescript(CONTROL_DDL)
    db.commit()


def ctl_get(db, key: str, default=None):
    r = db.execute('SELECT value FROM run_control WHERE key=?', (key,)).fetchone()
    return r[0] if r else default


def ctl_set(db, key: str, value) -> None:
    db.execute('INSERT INTO run_control(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, '' if value is None else str(value)))
    db.commit()


# ---------------------------------------------------------------- cost model from the usage table
def pilot_stats(db) -> dict:
    """Averages from the cities done before the Germany-wide run: USD per non-excluded lead (total and per runner
    step) and leads per 1,000 inhabitants (to size cities that have no leads yet)."""
    slugs = list(geo.DONE_SLUGS.values())
    q = ','.join('?' * len(slugs))
    leads = core.rows(db, f'SELECT count(*) n FROM leads WHERE excluded IS NULL AND batch IN ({q})', slugs)[0]['n']
    pop = db.execute(f'SELECT coalesce(sum(population),0) FROM municipalities WHERE slug IN ({q})', slugs).fetchone()[0]
    by_step: dict[str, float] = {}
    total = 0.0
    skip = ('abtest', 'probe', 'batchtest')
    for r in core.rows(db, 'SELECT step, sum(cost_usd) usd FROM usage GROUP BY step'):
        st = r['step'] or ''
        if st.startswith(skip):
            continue
        total += r['usd'] or 0
        for pre, name in USAGE_STEP:
            if st.startswith(pre):
                by_step[name] = by_step.get(name, 0) + (r['usd'] or 0)
                break
    n = max(leads, 1)
    measured = {k: v / n for k, v in by_step.items()}
    # The pilot spend divided by all active leads under-states the cost of a new city: only ~1k of the ~5.8k pilot
    # leads went through Qualify / Deep. A new city runs every lead through the pipeline, so the estimate (and the
    # cost stop rule, 1.5x of it) uses the per-lead model of the full-run resource review unless the measured value
    # is higher. Override per step with LS_USD_PER_LEAD_<STEP>.
    per_step = {}
    for k in set(measured) | set(COST_MODEL):
        env = os.environ.get(f'LS_USD_PER_LEAD_{k.upper()}')
        per_step[k] = float(env) if env else max(measured.get(k, 0.0), COST_MODEL.get(k, 0.0))
    return {'leads': leads, 'usd_per_lead': sum(per_step.values()), 'usd_per_lead_by_step': per_step,
            'measured_usd_per_lead': total / n, 'measured_usd_per_lead_by_step': measured,
            'leads_per_1000_pop': (1000 * leads / pop) if pop else 0.0}


def spent_since(db, ts: str | None) -> float:
    if not ts:
        return 0.0
    return float(db.execute('SELECT coalesce(sum(cost_usd),0) FROM usage WHERE at>=?', (ts,)).fetchone()[0] or 0)


def batch_spent(db, key: str, slugs: list[str], ts: str | None) -> float:
    """USD of ONE batch since ts (LS_INFLIGHT>1, where batches run side by side): usage rows of the batch's own leads
    (leads.batch in slugs) plus rows without a lead that a thread of this batch logged (usage.batch_key)."""
    if not ts:
        return 0.0
    q = ','.join('?' * len(slugs)) or "''"
    a = db.execute(f'SELECT coalesce(sum(u.cost_usd),0) FROM usage u JOIN leads l ON l.id=u.lead_id '
                   f'WHERE u.at>=? AND l.batch IN ({q})', (ts, *slugs)).fetchone()[0] or 0
    cols = {r[1] for r in db.execute('PRAGMA table_info(usage)')}
    b = 0
    if 'batch_key' in cols:
        b = db.execute('SELECT coalesce(sum(cost_usd),0) FROM usage WHERE at>=? AND lead_id IS NULL AND batch_key=?',
                       (ts, key)).fetchone()[0] or 0
    return float(a) + float(b)


class BatchGuard(core.Guard):
    """core.Guard whose budget is the GLOBAL one (the process-wide spend counter is right for it) plus an optional
    per-batch cap checked from the database (a few seconds old at most), because with two batches in flight the
    process-wide counter also holds the other batch's spend. `extra()` returns the batch budget still left."""

    def __init__(self, budget_usd, max_fail_pct, min_leads, extra=None, every: float = 3.0):
        super().__init__(budget_usd, max_fail_pct, min_leads)
        self.extra, self.every, self._t = extra, every, 0.0

    def can_start(self) -> bool:
        ok = super().can_start()
        if ok and self.extra is not None and time.monotonic() - self._t >= self.every:
            self._t = time.monotonic()
            try:
                if self.extra() <= 0:
                    with self.lock:
                        self.reason = self.reason or 'batch budget reached'
                        self.skipped += 1
                    return False
            except Exception:                            # noqa: BLE001  a failed look-up must not stop the step
                pass
        return ok


# ---------------------------------------------------------------- adapters (call the pipeline steps)
class Ctx:
    """What an adapter gets: db, batch key, the city (per-city steps) or all open cities (per-batch steps)."""

    def __init__(self, db, batch_key, cities, city=None, guard=None, smoke=False):
        self.db, self.batch_key, self.cities, self.city, self.guard, self.smoke = db, batch_key, cities, city, guard, smoke

    @property
    def slugs(self) -> list[str]:
        return [c['slug'] for c in self.cities]

    @property
    def joined(self) -> str:
        return ','.join(self.slugs)


def _is_legacy(ctx: Ctx) -> bool:
    """The 5 hand-configured cities (discovery.CITIES) keep their original per-city steps."""
    from lead_scraper import discovery
    return ctx.city['slug'] in discovery.CITIES


def _pipe():
    from lead_scraper import pipeline
    return pipeline


def _each_slug(ctx: Ctx, fn):
    out = {s: fn(s) for s in ctx.slugs}
    return out[ctx.slugs[0]] if len(out) == 1 else out


FORCE_NATIONAL = False     # --directories-rerun: fetch the national member lists again
_OSM_COUNTY_FAILED: dict[str, float] = {}   # county -> time.monotonic() of an Overpass failure in this process
OSM_COUNTY_COOLDOWN = 600.0                 # seconds: towns of a failed county skip instead of hammering Overpass
_ONCE_LOCK = threading.Lock()   # once-per-run fetches (national lists, a county's OSM query) must not run twice in two batch threads


def ensure_national(db, force: bool | None = None) -> dict | None:
    """directories.run_national once per Germany run (before the first discover); recorded in run_control."""
    force = FORCE_NATIONAL if force is None else force
    with _ONCE_LOCK:
        if ctl_get(db, 'national_directories_done') and not force:
            return None
        from lead_scraper import directories
        rep = directories.run_national(db, refresh=bool(force))
        ctl_set(db, 'national_directories_done', core.now())
        return rep


def ad_discover(ctx):
    if _is_legacy(ctx):
        return _pipe().step_discover(ctx.db, ctx.city['slug'])
    from lead_scraper import directories, discovery
    national = ensure_national(ctx.db)
    rep = discovery.run_municipality(ctx.db, ctx.city['ags'])
    out = {'discovery': rep, 'directories': directories.apply_to_municipality(ctx.db, ctx.city['ags'])}
    if national is not None:
        out['national'] = national
    return out


def ad_osm(ctx):
    if _is_legacy(ctx):
        return _pipe().step_osm(ctx.db, ctx.city['slug'])
    from lead_scraper import osm
    wave = int(ctx.city.get('wave') or 0)
    if wave in (1, 2):
        try:
            return osm.run_area(ctx.db, ctx.city['ags'])
        except osm.OverpassError as e:            # OSM adds few leads: never stop a batch for it; retried later
            ctl_set(ctx.db, f"osm_retry:{ctx.city['ags']}", core.now())
            return {'skipped': f'overpass unavailable ({e}); marked osm_retry:{ctx.city["ags"]}'}
    county = ctx.city.get('county_ags') or ctx.city['ags'][:5]
    key = f'osm_county:{county}'
    with _ONCE_LOCK:
        if ctl_get(ctx.db, key):
            return {'skipped': f'county {county} already queried'}
        failed = _OSM_COUNTY_FAILED.get(county)
        if failed is not None and time.monotonic() - failed < OSM_COUNTY_COOLDOWN:
            return {'skipped': f'overpass unavailable (county {county} failed recently); marked osm_retry_county:{county}'}
        try:
            rep = osm.run_area(ctx.db, county, waves=(3,))
        except osm.OverpassError as e:            # never stop a batch for OSM; osm_county stays unset so a later run retries
            _OSM_COUNTY_FAILED[county] = time.monotonic()
            ctl_set(ctx.db, f'osm_retry_county:{county}', core.now())
            return {'skipped': f'overpass unavailable ({e}); marked osm_retry_county:{county}'}
        ctl_set(ctx.db, key, core.now())
        return rep


def ad_directories(ctx):
    if _is_legacy(ctx):
        return _pipe().step_directories(ctx.db, ctx.city['slug'], DIRECTORIES_FULL)
    return {'skipped': 'national member list applied in the discover step'}


def fill_enabled() -> bool:
    return os.environ.get('LS_FILL', '') == '1'


def ad_fill(ctx):
    if not fill_enabled():
        return {'skipped': 'skipped (fill disabled)'}
    if _is_legacy(ctx):
        return _pipe().step_fill(ctx.db, ctx.city['slug'], FILL_MAX_CALLS)
    from lead_scraper import discovery, search
    db, c = ctx.db, ctx.city
    city = discovery.city_for_ags(db, c['ags'])
    pcs = geo.postcodes_for(c['ags'], db=db)
    st = {}
    cands = search.discovery_gap_fill(db, city.name, pcs, _pipe().FILL_TERMS, max_calls=FILL_MAX_CALLS, stats=st)
    leads = [{'id': core.ident('search', x['domain']), 'name': x['name_guess'] or x['domain'], 'street': None,
              'postcode': x['postcode'], 'city': city.name, 'state': city.state,
              'website': discovery.normalise_website(x['url']), 'main_phone': None, 'general_email': None,
              'lat': None, 'lon': None, 'category': None, 'source': 'search',
              'source_ids': core.jdump([{'source': 'search', 'term': x['term'], 'postcode': x['postcode']}]),
              'raw_json': core.jdump(x), 'wave': city.wave, 'batch': city.key} for x in cands if x['seen']]
    leads = [l for l in leads if l['website']]
    ins, upd = discovery.upsert_leads(db, leads) if leads else (0, 0)
    clean = discovery.apply_cleanup(db, city.key) if leads else {}
    return {**st, 'postcodes': len(pcs), 'new_leads': ins, 'refreshed': upd, 'clusters': clean.get('clusters')}


def ad_classify(ctx):
    return _pipe().step_classify(ctx.db, ctx.city['slug'])


def ad_qualify(ctx):
    return _pipe().step_qualify(ctx.db, ctx.joined, workers=WORKERS['find_website'], guard=ctx.guard,
                                crawl_workers=WORKERS['crawl'], sync_workers=WORKERS['sync'])


def ad_channels(ctx):
    return _pipe().step_channels(ctx.db, ctx.joined)


def ad_guard(ctx):
    return _pipe().step_guard_batch(ctx.db, ctx.slugs)           # whole-DB repairs once per batch step, not per town


def ad_deep(ctx):
    return _pipe().step_deep(ctx.db, ctx.joined, workers=WORKERS['deep'], guard=ctx.guard, order='priority',
                             sync_workers=WORKERS['sync'])


def ad_context(ctx):
    return _each_slug(ctx, lambda s: _pipe().step_context(ctx.db, s))


def ad_score(ctx):
    # whole-DB repairs once per batch step (step_score's own per-town guard re-scanned the whole DB for every town)
    g = _pipe().step_guard_batch(ctx.db, ctx.slugs)
    if len(ctx.slugs) == 1:
        g = {ctx.slugs[0]: g}
    from lead_scraper import phone_repair
    index = phone_repair.SharedIndex(ctx.db)      # one whole-DB load per batch step; step_score refreshes it per town
    return _each_slug(ctx, lambda s: {**_pipe().step_score(ctx.db, s, guard=False, index=index), 'guard': g.get(s)})


def ad_audit(ctx):
    return _pipe().step_audit(ctx.db, ctx.joined)


def ad_report(ctx):
    return _each_slug(ctx, lambda s: _pipe().step_report(ctx.db, s))


ADAPTERS = {'discover': ad_discover, 'osm': ad_osm, 'directories': ad_directories, 'fill': ad_fill,
            'classify': ad_classify, 'qualify': ad_qualify, 'channels': ad_channels, 'guard1': ad_guard,
            'deep': ad_deep, 'context': ad_context, 'guard2': ad_guard, 'score': ad_score,
            'audit': ad_audit, 'report': ad_report}
GUARDED = ('qualify', 'deep')


# ---------------------------------------------------------------- smoke selection
def select_smoke(db, slug: str, n: int) -> list[str]:
    """First n non-excluded leads of a city by id; leads already tagged 'smoke' (earlier partial run) come first
    so a resumed smoke run keeps its sample. Leads of another research sample are never taken."""
    r = core.rows(db, "SELECT id FROM leads WHERE batch=? AND excluded IS NULL AND (sample IS NULL OR sample=?) "
                      "AND (research_status='not_started' OR sample=?) "
                      "ORDER BY (sample=?) DESC, id LIMIT ?", (slug, SMOKE, SMOKE, SMOKE, int(n)))
    return [x['id'] for x in r]


def tag_smoke(db, slug: str, n: int) -> list[str]:
    ids = select_smoke(db, slug, n)
    db.executemany('UPDATE leads SET sample=? WHERE id=?', [(SMOKE, i) for i in ids])
    db.commit()
    return ids


# ---------------------------------------------------------------- state helpers
def batch_rows(db, key: str, skip_ags=()) -> list[dict]:
    """run_state rows of a batch; rows of steps that no longer exist (the old per-batch 'export') are ignored. skip_ags:
    towns left out by --min-pop: their per-city rows do not count (they may still be 'pending' from an earlier run)."""
    return [r for r in core.rows(db, 'SELECT * FROM run_state WHERE batch_key=?', (key,))
            if r['step'] in STEP_NAMES + (SMOKE,) and not (skip_ags and r['ags'] in skip_ags)]


# ---------------------------------------------------------------- --min-pop (towns below a population are left out)
def stored_min_pop(db) -> int:
    """The population floor of the current run (run_control 'min_pop'); 0 = off."""
    try:
        return max(0, int(ctl_get(db, 'min_pop', 0) or 0))
    except (TypeError, ValueError):
        return 0


def apply_min_pop(batches: list[dict], min_pop: int) -> list[dict]:
    """THE central filter for wave batches: towns with population < min_pop are dropped from 'cities' (so every step,
    per-city and per-batch, only sees the included towns), 'population' and 'done' are recomputed over the rest, and a
    batch left without towns is dropped. 'skip_ags' (the left-out towns) lets batch_status / _batch_complete ignore their
    run_state rows; 'cities_all' keeps the original count. min_pop <= 0 returns the batches untouched."""
    if not min_pop or min_pop <= 0:
        return batches
    out = []
    for b in batches:
        keep = [c for c in b['cities'] if (c['population'] or 0) >= min_pop]
        if not keep:
            continue
        skip = frozenset(c['ags'] for c in b['cities'] if (c['population'] or 0) < min_pop)
        out.append({**b, 'cities': keep, 'population': sum(c['population'] or 0 for c in keep),
                    'done': all(c['done'] for c in keep), 'skip_ags': skip, 'cities_all': len(b['cities']),
                    'min_pop': min_pop})
    return out


def wave_batches(db, wave: int | None = None, min_pop: int | None = None) -> list[dict]:
    """geo.batches with the --min-pop filter (min_pop None = the stored value of the run)."""
    return apply_min_pop(geo.batches(db, wave), stored_min_pop(db) if min_pop is None else min_pop)


def open_cities(batch: dict) -> list[dict]:
    return [c for c in batch['cities'] if not c['done']]


def custom_batch(db, name: str, slugs: list[str]) -> dict:
    """Ad-hoc batch of existing plan cities (e.g. the dress rehearsal 'rehearsal=koeln,duesseldorf'). Cities that were
    done before the Germany-wide run count as open here; the steps only touch leads that still need them (qualify =
    not_started, deep = qualify_done, ...), so already researched leads are left alone."""
    if not name or not slugs:
        raise ValueError('custom batch needs a name and at least one city slug')
    cities = []
    for sl in slugs:
        c = geo.city_by_slug(db, sl)
        if not c:
            raise ValueError(f'unknown city slug {sl!r} (see: python -m lead_scraper.geo show)')
        cities.append({**c, 'done': 0})
    return {'key': name, 'wave': 0, 'batch_no': 0, 'cities': cities, 'population': sum(c['population'] or 0 for c in cities),
            'ord': 0, 'done': False, 'custom': True}


def parse_custom(spec: str) -> tuple[str, list[str]]:
    name, _, rest = spec.partition('=')
    return name.strip(), [x.strip() for x in rest.split(',') if x.strip()]


REMAINDER_KEY = 'w1-r01'
REMAINDER_FROM = 'qualify'


def remainder_batch(db, persist: bool = True) -> dict | None:
    """Done cities (Hamburg, ...) that still hold not-yet-researched leads run as a custom batch at the start of Wave 1,
    from the Qualify step on (no re-discovery). Idempotent: the slug list is stored when the batch is first cut and
    never changes; once its steps are done it is not offered again; cities that sit in another unfinished custom batch
    (the rehearsal) are left to that batch."""
    key = REMAINDER_KEY
    stored = ctl_get(db, f'custom:{key}')
    if stored:
        slugs = [x for x in stored.split(',') if x]
    else:
        busy = set()
        for r in core.rows(db, "SELECT key, value FROM run_control WHERE key LIKE 'custom:%'"):
            k = r['key'][7:]
            rows = batch_rows(db, k)
            if not rows or not {x['status'] for x in rows} <= {'done', 'skipped'}:
                busy |= set(r['value'].split(','))
        slugs = []
        for c in core.rows(db, "SELECT slug FROM municipalities WHERE done=1 ORDER BY ord"):
            n = db.execute("SELECT count(*) FROM leads WHERE batch=? AND excluded IS NULL AND research_status='not_started'",
                           (c['slug'],)).fetchone()[0]
            if n and c['slug'] not in busy:
                slugs.append(c['slug'])
        if not slugs:
            return None
    rows = batch_rows(db, key)
    if rows and {r['status'] for r in rows} <= {'done', 'skipped'}:
        return None
    b = custom_batch(db, key, slugs)
    b.update(wave=1, batch_no=0, from_step=REMAINDER_FROM)
    if persist and not stored:
        ctl_set(db, f'custom:{key}', ','.join(slugs))
    return b


def plan_items(batch: dict, smoke: int | None = None) -> list[tuple[str, str, dict | None]]:
    """[(step, ags, city)] in run order for the open cities of a batch (ags '' for per-batch steps)."""
    cities = open_cities(batch)
    items: list[tuple[str, str, dict | None]] = []
    for s in STEPS:
        if s.scope == 'city':
            items += [(s.name, c['ags'], c) for c in cities]
        else:
            items.append((s.name, '', None))
        if smoke and s.name == 'classify':
            items.append((SMOKE, '', None))
    return items


def sync_batch(db, batch: dict, smoke: int | None = None) -> None:
    for step, ags, _ in plan_items(batch, smoke):
        db.execute("INSERT OR IGNORE INTO run_state(batch_key,ags,step,status,attempts) VALUES(?,?,?,'pending',0)",
                   (batch['key'], ags, step))
    # Towns that were left out (--min-pop) and come back (a later run with a lower / no floor) need the batch-level steps
    # again: their leads did not exist when qualify ... report ran. Those steps only touch leads that still need them.
    city_steps = [s.name for s in STEPS if s.scope == 'city']
    batch_steps = [s.name for s in STEPS if s.scope != 'city']
    ags_in = [c['ags'] for c in open_cities(batch)]
    if ags_in and db.execute(f"SELECT 1 FROM run_state WHERE batch_key=? AND status NOT IN ('done','skipped') "
                             f"AND ags IN ({','.join('?' * len(ags_in))}) "
                             f"AND step IN ({','.join('?' * len(city_steps))}) LIMIT 1",
                             (batch['key'], *ags_in, *city_steps)).fetchone() and any(
            r['status'] == 'done' for r in batch_rows(db, batch['key'], batch.get('skip_ags') or ()) if r['step'] in batch_steps):
        db.execute(f"UPDATE run_state SET status='pending', attempts=0 WHERE batch_key=? AND status='done' "
                   f"AND step IN ({','.join('?' * len(batch_steps))})", (batch['key'], *batch_steps))
    db.commit()


def batch_status(db, batch: dict) -> str:
    if batch['done']:
        return 'done'
    rows = batch_rows(db, batch['key'], batch.get('skip_ags') or ())
    if not rows:
        return 'pending'
    st = {r['status'] for r in rows}
    if st <= {'done', 'skipped'}:
        return 'done'
    if 'failed' in st:
        return 'failed'
    if 'running' in st:
        return 'running'
    if st & {'done', 'skipped', 'paused'} or ctl_get(db, 'paused_batch') == batch['key']:
        return 'partial'
    return 'pending'


def lead_count(db, slugs: list[str]) -> int:
    if not slugs:
        return 0
    return db.execute(f"SELECT count(*) FROM leads WHERE excluded IS NULL AND batch IN ({','.join('?' * len(slugs))})",
                      slugs).fetchone()[0]


# ---------------------------------------------------------------- stop rules (automatic ones)
def evaluate_stop_rules(db, batch: dict, started_at: str | None, pilot: dict | None = None, scoped: bool = False) -> list[dict]:
    """[{key, label, value, limit, ok}] for the rules that can be computed from the database (PLAN 7).
    scoped: the cost rule counts only this batch's own usage (batches in flight side by side)."""
    pilot = pilot or pilot_stats(db)
    slugs = [c['slug'] for c in open_cities(batch)] or [c['slug'] for c in batch['cities']]
    q = ','.join('?' * len(slugs))
    n = max(lead_count(db, slugs), 1)
    failed = db.execute(f"SELECT count(DISTINCT f.lead_id) FROM lead_failures f JOIN leads l ON l.id=f.lead_id "
                        f"WHERE l.batch IN ({q}) AND f.step IN ('qualify','deep')", slugs).fetchone()[0]
    fail_pct = 100 * failed / n
    cost = batch_spent(db, batch['key'], [c['slug'] for c in batch['cities']], started_at) if scoped else spent_since(db, started_at)
    per = cost / n
    limit_cost = STOP_COST_FACTOR * pilot['usd_per_lead']
    hard = int(ctl_get(db, f"audit_hard:{batch['key']}", 0) or 0)
    return [
        {'key': 'failure_share', 'label': 'Leads failing crawl or extraction (dead sites excluded), %',
         'value': round(fail_pct, 2), 'limit': STOP_FAIL_PCT, 'ok': fail_pct <= STOP_FAIL_PCT},
        {'key': 'cost_per_lead', 'label': 'Cost per lead, USD (limit 1.5x pilot)',
         'value': round(per, 4), 'limit': round(limit_cost, 4), 'ok': (limit_cost <= 0) or per <= limit_cost},
        {'key': 'audit_hard', 'label': 'Audit hard failures', 'value': hard, 'limit': 0, 'ok': hard == 0},
    ]


# ---------------------------------------------------------------- DB backups in a background thread
class Backups:
    """Runs backup.run_safe(tag) one at a time in one worker thread (never two at once, never blocks the run).
    Requests queue up (a tagged wave backup is never dropped); an untagged request already waiting is not queued twice.
    The result (`last`: {at, ok}) is read by the main thread; no db access happens in the thread."""

    def __init__(self, fn, log=lambda m: None):
        self.fn, self.log = fn, log
        self.queue: list[str | None] = []
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.last: dict | None = None
        self.active = 0                                  # max concurrent calls seen (test hook)
        self._running = 0

    def request(self, tag: str | None = None) -> None:
        if self.fn is None:
            return
        with self.lock:
            if tag is None and None in self.queue:
                return
            self.queue.append(tag)
            if self.thread is None or not self.thread.is_alive():
                # daemon: a stop request never waits for a running backup (it is its own process and finishes alone)
                self.thread = threading.Thread(target=self._work, name='backup', daemon=True)
                self.thread.start()

    def _work(self) -> None:
        while True:
            with self.lock:
                if not self.queue:
                    self.thread = None
                    return
                tag = self.queue.pop(0)
            self._running += 1
            self.active = max(self.active, self._running)
            try:
                rc = self.fn(tag=tag) if tag else self.fn()
            except BaseException as e:                   # noqa: BLE001  run_safe never raises; belt and braces
                rc = 99
                self.log(f'backup {tag or "daily"} raised {type(e).__name__}')
            self._running -= 1
            ok = rc == 0
            if not ok:
                self.log(f'backup {tag or "daily"} returned {rc}')
            self.last = {'at': core.now(), 'ok': ok}

    def wait(self, timeout: float | None = None) -> None:
        t = self.thread
        if t is not None:
            t.join(timeout)


def _default_backup():
    """Each backup in its own process (12 Dec 2026): snapshot + gzip + upload of a 1.6 GB DB took ~11 min inside the
    runner process (GIL, page cache) and held its shutdown. Pinned to LS_BACKUP_CPUS (default 12-15, away from the
    runner), nice 15, idle I/O class; own session, so stopping the runner does not kill a backup half-way."""
    import shutil
    import subprocess

    def fn(tag=None):
        cmd = [sys.executable, '-m', 'lead_scraper.backup', 'run'] + (['--tag', tag] if tag else [])
        pre = []
        cpus = os.environ.get('LS_BACKUP_CPUS', '12-15')
        if cpus and shutil.which('taskset') and (os.cpu_count() or 1) > 12:
            pre += ['taskset', '-c', cpus]
        pre += ['nice', '-n', '15'] if shutil.which('nice') else []
        pre += ['ionice', '-c', '3'] if shutil.which('ionice') else []
        return subprocess.run(pre + cmd, cwd=str(Path(__file__).resolve().parent.parent), start_new_session=True,
                              stdin=subprocess.DEVNULL).returncode
    return fn


# ---------------------------------------------------------------- the runner
class Runner:
    def __init__(self, db, run_dir: Path | str | None = None, adapters: dict | None = None,
                 budget_usd: float | None = None, batch_budget_usd: float | None = None,
                 on_step=None, smoke: int | None = None, out=print, from_step: str | None = None, backup_fn=None,
                 inflight: int | None = None, min_pop: int | None = None):
        self._tl = threading.local()                     # per batch thread: .db, .key (LS_INFLIGHT>1)
        self._main_db = db
        self.run_dir = Path(run_dir) if run_dir else RUN_DIR
        self.adapters = dict(ADAPTERS if adapters is None else adapters)
        self.budget, self.batch_budget = budget_usd, batch_budget_usd
        self.on_step, self.smoke, self.out = on_step, smoke, out
        if from_step and from_step not in STEP_NAMES:
            raise ValueError(f'unknown step {from_step!r}; steps: {", ".join(STEP_NAMES)}')
        self.from_step = from_step
        self.min_pop_arg = min_pop                       # None = the stored run value; 0 clears it
        self.min_pop = 0
        self.stop = False
        self._guards: dict[int, core.Guard] = {}         # thread id -> the guard of the step that thread runs
        self.inflight = max(1, int(os.environ.get('LS_INFLIGHT', 1) if inflight is None else inflight))
        self._threaded = False                           # True while batches run in threads
        self._path: str | None = None
        self._lock = threading.RLock()                   # active, events, log, hook
        self.active: dict[str, dict] = {}                # batch key -> {batch, wave, step, city, step_started_at}, start order
        self._others: dict[str, list[str]] = {}          # batch key -> its city slugs (merge guard)
        self._events: list[tuple[str, str, str]] = []    # (batch, state, message) of batch threads
        self._hook_lock = threading.Lock()
        self.backups = Backups(backup_fn, self.log)
        self._day = None
        ensure(db)
        self.run_dir.mkdir(parents=True, exist_ok=True)

    # ---- per-thread state: a batch thread has its own connection (and its own guard); everyone else uses the main one
    @property
    def db(self):
        return getattr(self._tl, 'db', None) or self._main_db

    @db.setter
    def db(self, value) -> None:
        self._main_db = value

    @property
    def guard(self):
        return self._guards.get(threading.get_ident())

    @guard.setter
    def guard(self, value) -> None:
        with self._lock:
            if value is None:
                self._guards.pop(threading.get_ident(), None)
            else:
                self._guards[threading.get_ident()] = value

    def _key(self) -> str | None:
        return getattr(self._tl, 'key', None) if self._threaded else None

    # ---- control
    def request_stop(self, why: str = 'stop requested') -> None:
        self.stop = True
        for g in list(self._guards.values()):
            if g.reason is None:
                g.reason = why                         # in-flight leads finish, no new ones start

    def stop_file(self) -> bool:
        return (self.run_dir / 'STOP').exists()

    def log(self, msg: str) -> None:
        key = self._key()
        if key and not msg.startswith(key):
            msg = f'[{key}] {msg}'
        with self._lock, (self.run_dir / 'run.log').open('a') as f:
            f.write(f'{core.now()} {msg}\n')

    def set_state(self, state: str, message: str = '') -> None:
        key = self._key()
        if key:                                          # a batch thread: the run state is decided when all threads ended
            with self._lock:
                self._events.append((key, state, message))
            if state != 'running':
                ctl_set(self.db, 'message', f'{key}: {message}')
            self.log(f'STATE {state} {message}')
            return
        ctl_set(self.db, 'state', state)
        ctl_set(self.db, 'message', message)
        self.log(f'STATE {state} {message}')

    def set_current(self, **kw) -> None:
        key = self._key()
        if key is None:
            ctl_set(self.db, 'current', json.dumps(kw) if kw else '')
            ctl_set(self.db, 'active', json.dumps([kw]) if kw else '[]')
            return
        with self._lock:
            e = self.active.get(key)
            if e is None:
                return
            e.update(kw if kw else {'step': '', 'city': '', 'step_started_at': None})
            self._write_active()

    def _write_active(self) -> None:
        """run_control: `active` = every batch in flight, `current` = the most recently started one (compatibility)."""
        with self._lock:
            lst = [dict(e) for e in self.active.values()]
            ctl_set(self.db, 'active', json.dumps(lst))
            ctl_set(self.db, 'current', json.dumps(lst[-1]) if lst else '')

    # ---- backups
    def flush_backup(self) -> None:
        """Main thread: copy the worker's last result into run_control (status.json shows it, aggregate only)."""
        last = self.backups.last
        try:
            if last and ctl_get(self.db, 'last_backup') != json.dumps(last):
                ctl_set(self.db, 'last_backup', json.dumps(last))
        except sqlite3.OperationalError as e:      # status info only: a long write by a batch never stops the run
            if 'locked' not in str(e):
                raise
            try:
                self.db.rollback()
            except Exception:  # noqa: BLE001
                pass
            self.out(f'last_backup not recorded (database is locked), retried at the next flush')

    def daily_backup(self) -> None:
        today = core.now()[:10]
        with self._lock:
            fire = self._day is not None and today != self._day
            self._day = today
        if fire:
            self.backups.request()

    # ---- budget
    def budget_left(self, batch_started: str | None, batch: dict | None = None) -> float | None:
        """Global budget: all usage since the run started. Batch budget: the batch's own usage only when batches run side
        by side (`batch` given); otherwise everything since the batch started, as before."""
        left = []
        if self.budget is not None:
            left.append(self.budget - spent_since(self.db, ctl_get(self.db, 'run_started_at')))
        if self.batch_budget is not None:
            left.append(self.batch_budget - self._batch_spent(batch_started, batch))
        return min(left) if left else None

    def _batch_spent(self, batch_started, batch, db=None) -> float:
        db = db or self.db
        if batch is not None and self._threaded:
            return batch_spent(db, batch['key'], [c['slug'] for c in batch['cities']], batch_started)
        return spent_since(db, batch_started)

    def _make_guard(self, left, batch: dict, batch_started):
        """Guard of a Qualify / Deep step. Single batch: as before. Batches side by side: the global budget on the
        process-wide counter, the batch budget from the database (only this batch's usage)."""
        if not self._threaded:
            return core.Guard(left, STOP_FAIL_PCT, 10)
        g_left = None if self.budget is None else self.budget - spent_since(self.db, ctl_get(self.db, 'run_started_at'))
        extra = None
        if self.batch_budget is not None:
            path, key = self._db_path(), batch['key']
            slugs = [c['slug'] for c in batch['cities']]

            def extra():
                c = sqlite3.connect(path, timeout=30)
                try:
                    return self.batch_budget - batch_spent(c, key, slugs, batch_started)
                finally:
                    c.close()
        return BatchGuard(g_left, STOP_FAIL_PCT, 10, extra)

    def _db_path(self) -> str:
        """File of the main connection, looked up once on the main thread (a connection is unusable from another thread)."""
        if self._path is None:
            self._path = next((r[2] for r in self._main_db.execute('PRAGMA database_list') if r[1] == 'main'), '')
        return self._path

    def exec_step(self, batch: dict, step: str, ags: str, city: dict | None, smoke_n: int | None) -> str:
        """Returns 'done' | 'failed' | 'interrupted' | 'paused' (budget) | 'offline' (connection lost, step row 'paused')."""
        db, key = self.db, batch['key']
        row = core.rows(db, 'SELECT * FROM run_state WHERE batch_key=? AND ags=? AND step=?', (key, ags, step))[0]
        batch_started = ctl_get(db, f'batch_started:{key}')
        if not batch_started:
            batch_started = core.now()
            ctl_set(db, f'batch_started:{key}', batch_started)
        left = self.budget_left(batch_started, batch if self._threaded else None)
        if left is not None and left <= 0 and step in GUARDED + (SMOKE,):
            self.set_state('paused', f'budget reached before {key}/{step}')
            return 'paused'
        t0, started = time.time(), core.now()
        db.execute("UPDATE run_state SET status='running', started_at=?, finished_at=NULL, attempts=attempts+1 "
                   "WHERE batch_key=? AND ags=? AND step=?", (started, key, ags, step))
        db.commit()
        self.set_current(batch=key, wave=batch['wave'], step=step, city=(city or {}).get('name') or '',
                         step_started_at=started)
        ctx = Ctx(db, key, open_cities(batch), city)                 # db: this thread's own connection
        if self._threaded:
            from lead_scraper import merge
            with self._lock:                             # leads of the other batches in flight are left alone by merges
                merge.FROZEN.set(frozenset(s for k, sl in self._others.items() if k != key for s in sl))
        status, report = 'done', {}
        try:
            if step == SMOKE:
                report = self._smoke(batch, ctx, smoke_n or 10)
            else:
                if step in GUARDED and (left is not None or True):
                    ctx.guard = self.guard = self._make_guard(left, batch, batch_started)
                    if self.stop:
                        self.guard.reason = 'stop requested'
                for attempt in range(LOCK_RETRIES + 1):
                    try:
                        report = self.adapters[step](ctx) or {}
                        break
                    except Exception as e:  # noqa: BLE001
                        # the other batch held the write lock too long, or the network dropped (APIConnectionError)
                        locked = isinstance(e, sqlite3.OperationalError) and 'locked' in str(e)
                        if not (locked or type(e).__name__ in core._TRANSIENT_NAMES) or attempt == LOCK_RETRIES:
                            raise
                        try:
                            db.rollback()
                        except Exception:  # noqa: BLE001
                            pass
                        wait = 30 if isinstance(e, sqlite3.OperationalError) else 120
                        self.out(f'{key}/{step}: {type(e).__name__}: {str(e)[:80]}, retry {attempt + 1}/{LOCK_RETRIES} '
                                 f'in {wait} s')
                        time.sleep(wait)
            g = (report.get('guard') if isinstance(report, dict) else None) or {}
            if g.get('stopped'):
                status = 'interrupted'
                report = {**report, 'interrupted': g['stopped']}
        except KeyboardInterrupt:
            status, report = 'interrupted', {'interrupted': 'KeyboardInterrupt'}
        except _offline_timeout() as e:                  # connection down > 30 min: pause, not a failure
            status, report = 'paused', {'paused': f'offline: {e}'}
        except NotImplementedError as e:
            status, report = 'failed', {'error': f'NotImplementedError: {e}', 'not_implemented': True}
        except Exception as e:                           # noqa: BLE001  any step error stops the run, resume retries
            status, report = 'failed', {'error': f'{type(e).__name__}: {e}', 'trace': traceback.format_exc()[-1500:]}
        finally:
            self.guard = None
        secs = round(time.time() - t0, 2)
        slugs = [city['slug']] if city else ctx.slugs
        report = {'result': _trim(report), 'count': lead_count(db, slugs)}
        hard = _find_hard(report)
        if hard:
            ctl_set(db, f'audit_hard:{key}', int(ctl_get(db, f'audit_hard:{key}', 0) or 0) + hard)
        db.execute("UPDATE run_state SET status=?, finished_at=?, seconds=?, report_json=? "
                   "WHERE batch_key=? AND ags=? AND step=?",
                   ('pending' if status == 'interrupted' else status, core.now(), secs,
                    json.dumps(report, ensure_ascii=False, default=str), key, ags, step))
        db.commit()
        self.log(f"{key} {step}{' ' + city['slug'] if city else ''} {status} {secs}s "
                 f"{json.dumps(report.get('result'), ensure_ascii=False, default=str)[:300]}")
        self.set_current()
        self.flush_backup()
        self.daily_backup()
        if self.on_step:
            try:
                with self._hook_lock:                    # one publisher at a time (status.json, git push)
                    self.on_step(self)
            except Exception as e:                       # noqa: BLE001  publishing must never stop the run
                self.log(f'on_step hook failed: {e}')
        return 'offline' if status == 'paused' else status

    def _smoke(self, batch: dict, ctx: Ctx, n: int) -> dict:
        """First n leads per city through every batch step before the full batch (PLAN M4b prep 5)."""
        pipe = _pipe()
        ids = []
        for c in ctx.cities:
            ids += tag_smoke(self.db, c['slug'], n)
        old = getattr(pipe, 'SAMPLE', None)
        pipe.SAMPLE = SMOKE
        results = {}
        try:
            for st in SMOKE_STEPS:
                sctx = Ctx(self.db, ctx.batch_key, ctx.cities, None, smoke=True)
                if st in GUARDED:
                    sctx.guard = self.guard = core.Guard(self.budget_left(ctl_get(self.db, f'batch_started:{ctx.batch_key}')), None, 10)
                results[st] = _trim(self.adapters[st](sctx) or {})
                self.guard = None
                hard = _find_hard({'result': results[st]})
                if hard:
                    ctl_set(self.db, f'audit_hard:{ctx.batch_key}',
                            int(ctl_get(self.db, f'audit_hard:{ctx.batch_key}', 0) or 0) + hard)
        finally:
            pipe.SAMPLE = old
            self.guard = None
        q = ','.join('?' * len(ids)) or "''"
        failed = self.db.execute(f'SELECT count(DISTINCT lead_id) FROM lead_failures WHERE lead_id IN ({q})', ids).fetchone()[0]
        pct = 100 * failed / max(len(ids), 1)
        return {'leads': len(ids), 'failed': failed, 'failed_pct': round(pct, 2), 'max_pct': SMOKE_MAX_FAIL_PCT,
                'ok': pct <= SMOKE_MAX_FAIL_PCT, 'steps': results}

    # ---- main loop
    def run(self, wave: int | None = None, batches: int | None = None, until_step: str | None = None,
            dry_run: bool = False, custom: list[dict] | None = None, new_run: bool | None = None, min_pop: int | None = None) -> dict:
        """new_run: True = always start a fresh run (budget base and dashboard totals restart); False (`resume`) = never,
        unless no run exists yet; None (`run`) = fresh only after a finished run (state None/''/idle/done)."""
        db = self.db
        if until_step and until_step not in STEP_NAMES:
            raise ValueError(f'unknown step {until_step!r}; steps: {", ".join(STEP_NAMES)}')
        self.min_pop = 0
        if not custom:
            self.min_pop = self._resolve_min_pop(min_pop, persist=not dry_run)
            self._announce_min_pop(wave)
        todo = list(custom) if custom else [b for b in self._wave_batches(wave) if not b['done']]
        if not custom and wave in (None, 1):
            rem = remainder_batch(db, persist=not dry_run)
            if rem:
                todo.insert(0, rem)
        if not todo:
            self.out('nothing to do: no open batches')
            return {'batches': 0}
        if dry_run:
            return self.dry_run(todo[:batches] if batches else todo, until_step)
        # A stopped / paused / failed / crashed ('running') run that is started again is the SAME run: run_started_at is
        # the base of the global budget guard and the dashboard totals and must survive a clean stop.
        if (not ctl_get(db, 'run_started_at') or new_run
                or (new_run is None and ctl_get(db, 'state') in (None, '', 'idle', 'done'))):
            ctl_set(db, 'run_started_at', core.now())
            ctl_set(db, 'run_id', core.ident('run', core.now()))
        self.stop = False
        stop = self.run_dir / 'STOP'
        if stop.exists():
            stop.unlink()                                # a STOP file left over from an earlier run is not a new request
        self.set_state('running', f'wave={wave or "all"} batches={batches or "all"}')
        pilot = pilot_stats(db)
        todo = todo[:batches] if batches else todo
        self._threaded = False
        if self.inflight > 1 and not self.smoke and len(todo) > 1:     # smoke sets the pipeline's global sample: serial
            return self._run_threaded(todo, wave, custom, until_step, pilot)
        n = 0
        for batch in todo:
            n += 1
            res = self._do_batch(batch, until_step, pilot)
            if res:
                self._finish_backups()
                return {'batches': n, **res}
        self._finish_backups()
        self.set_state('done' if (custom or not any(not b['done'] for b in self._wave_batches(wave))) else 'idle',
                       f'{n} batch(es) processed')
        return {'batches': n, 'state': 'ok'}

    def _resolve_min_pop(self, arg: int | None, persist: bool) -> int:
        """--min-pop N: stored in run_control when given (0 clears); without it the stored value stays in force."""
        if arg is None:
            arg = self.min_pop_arg
        if arg is None:
            return stored_min_pop(self.db)
        arg = max(0, int(arg))
        if persist and arg != stored_min_pop(self.db):
            ctl_set(self.db, 'min_pop', str(arg))
        return arg

    def _wave_batches(self, wave: int | None) -> list[dict]:
        return apply_min_pop(geo.batches(self.db, wave), self.min_pop)

    def _announce_min_pop(self, wave: int | None) -> None:
        if self.min_pop > 0:
            self.out(min_pop_line(geo.batches(self.db, wave), self.min_pop, wave))

    def _do_batch(self, batch: dict, until_step: str | None, pilot: dict) -> dict | None:
        """One batch from its first open step to the end (own connection when called in a batch thread). None = ok and
        the next batch may start; else {'state': ...} (and 'rules') that stops the run."""
        db = self.db
        sync_batch(db, batch, self.smoke)
        self._reset_running(batch['key'])
        fs = batch.get('from_step') or self.from_step
        if fs:                                       # steps before --from-step are not part of this run
            before = STEP_NAMES[:STEP_NAMES.index(fs)]
            db.execute(f"UPDATE run_state SET status='skipped', finished_at=? WHERE batch_key=? AND status='pending' "
                       f"AND step IN ({','.join('?' * len(before))})", (core.now(), batch['key'], *before))
            db.commit()
        was_complete = self._batch_complete(batch)
        verdict = self._run_batch(batch, until_step)
        if verdict != 'ok':
            return {'state': verdict}
        if self._batch_complete(batch) and not was_complete:     # a resume passing a finished batch takes no new backup
            self._batch_backups(batch)
        if until_step is None or self._batch_complete(batch):
            rules = evaluate_stop_rules(db, batch, ctl_get(db, f"batch_started:{batch['key']}"), pilot, scoped=self._threaded)
            ctl_set(db, f"rules:{batch['key']}", json.dumps(rules))
            bad = [r for r in rules if not r['ok']]
            if bad:
                self.set_state('paused', f"stop rule on {batch['key']}: " +
                               '; '.join(f"{r['label']} = {r['value']} (limit {r['limit']})" for r in bad))
                ctl_set(db, 'paused_batch', batch['key'])
                return {'state': 'paused', 'rules': bad}
        return None

    # ---- LS_INFLIGHT > 1: batches side by side, each in its own thread with its own connection
    def _batch_thread(self, batch: dict, until_step, pilot, done: queue.Queue, results: dict) -> None:
        key = batch['key']
        self._tl.key = key
        core.BATCH_CTX.key = key                         # usage rows without a lead get this batch key
        db = None
        try:
            db = core.connect(self._db_path(), isolation_level='IMMEDIATE')
            self._tl.db = db
            results[key] = self._do_batch(batch, until_step, pilot)
        except BaseException as e:                       # noqa: BLE001  one batch failing must not kill the other
            self.set_state('failed', f'{key}: {type(e).__name__}: {e}'[:300])
            self.log(f'batch thread crashed: {traceback.format_exc()[-1500:]}')
            results[key] = {'state': 'failed'}
        finally:
            with self._lock:
                self.active.pop(key, None)
                self._others.pop(key, None)
                try:
                    self._write_active()
                except Exception:                        # noqa: BLE001
                    pass
            self._tl.db = None
            if db is not None:
                db.close()
            done.put(key)

    def _run_threaded(self, todo: list[dict], wave, custom, until_step, pilot) -> dict:
        db = self._main_db
        self._path = None
        self._db_path()                                  # on the main thread
        self._threaded = True
        self._events.clear()
        done: queue.Queue = queue.Queue()
        results: dict[str, dict | None] = {}
        threads: dict[str, threading.Thread] = {}
        queue_ = list(todo)
        n = 0
        halted = False
        try:
            while True:
                if not halted and (self.stop or self.stop_file()):
                    halted = True
                    if not self.stop:
                        self.request_stop('STOP file')
                if not halted and any(v for v in results.values()):
                    halted = True                        # a stop rule / pause / failure: no new batch starts, the others finish
                while not halted and queue_ and len(threads) < self.inflight:
                    b = queue_.pop(0)
                    n += 1
                    with self._lock:
                        self.active[b['key']] = {'batch': b['key'], 'wave': b['wave'], 'step': '', 'city': '', 'step_started_at': None}
                        self._others[b['key']] = [c['slug'] for c in b['cities']]
                        self._write_active()
                    t = threading.Thread(target=self._batch_thread, args=(b, until_step, pilot, done, results),
                                         name=f"batch-{b['key']}", daemon=True)
                    threads[b['key']] = t
                    t.start()
                if not threads:
                    break
                try:
                    k = done.get(timeout=2.0)
                except queue.Empty:
                    self.flush_backup()
                    self.daily_backup()
                    continue
                threads.pop(k).join()
        except KeyboardInterrupt:
            self.request_stop('KeyboardInterrupt')
            raise
        finally:
            self._finish_backups()
        bad = {k: v for k, v in results.items() if v}
        if bad:
            rank = {'failed': 0, 'paused': 1, 'stopped': 2}
            state = min((v['state'] for v in bad.values()), key=lambda x: rank.get(x, 3))
            msg = next((m for (_, st, m) in reversed(self._events) if st == state), '')
            self._threaded = False
            self.set_state(state, msg)
            rules = next((v['rules'] for v in bad.values() if v.get('rules')), None)
            return {'batches': n, 'state': state, **({'rules': rules} if rules else {})}
        self._threaded = False
        self._final_merge(n)
        self.set_state('done' if (custom or not any(not b['done'] for b in self._wave_batches(wave))) else 'idle',
                       f'{n} batch(es) processed')
        return {'batches': n, 'state': 'ok'}

    def _final_merge(self, n: int) -> None:
        """Merges that skipped leads of a batch still in flight are picked up now: one merge over all leads, nothing frozen."""
        if n < 2:
            return
        try:
            from lead_scraper import merge
            mg = merge.run(self.db, frozen_batches=())
            self.log(f"final cross-batch merge: merged {len(mg['applied'])}, group links {mg['new_groups']}, review +{mg['review_added']}")
        except Exception as e:                           # noqa: BLE001  never fails the run; `guard` steps can be rerun
            self.log(f'final cross-batch merge failed: {type(e).__name__}: {e}')

    def _batch_backups(self, batch: dict) -> None:
        """After a finished batch: backup tagged w<wave>-b<nn>; when it completes its wave: backup tagged w<wave>."""
        tag = batch['key'] if batch.get('custom') else f"w{batch['wave']}-b{batch['batch_no']:02d}"
        self.backups.request(tag)
        w = batch.get('wave')
        if w and not batch.get('custom'):
            if all(b['done'] or batch_status(self.db, b) == 'done' for b in self._wave_batches(w)):
                self.backups.request(f'w{w}')

    def _finish_backups(self) -> None:
        if self.stop or self.stop_file():                # stop requested: exit now; a running backup process finishes alone
            with self.backups.lock:
                dropped = list(self.backups.queue)
            if dropped:
                self.out(f'stop: {len(dropped)} queued backup(s) not taken: {dropped}')
        else:
            self.backups.wait()
        self.flush_backup()

    def _reset_running(self, key: str) -> None:
        """A step left 'running' by a crash is run again."""
        self.db.execute("UPDATE run_state SET status='pending' WHERE batch_key=? AND status='running'", (key,))
        self.db.commit()

    def _batch_complete(self, batch) -> bool:
        return all(r['status'] in ('done', 'skipped') for r in batch_rows(self.db, batch['key'], batch.get('skip_ags') or ()))

    def _run_batch(self, batch: dict, until_step: str | None) -> str:
        db, key = self.db, batch['key']
        order = {s: i for i, s in enumerate(STEP_NAMES)}
        for step, ags, city in plan_items(batch, self.smoke):
            row = core.rows(db, 'SELECT * FROM run_state WHERE batch_key=? AND ags=? AND step=?', (key, ags, step))[0]
            if until_step and step != SMOKE and order[step] > order[until_step]:
                continue
            if until_step and step == SMOKE and order['classify'] > order[until_step]:
                continue
            if row['status'] in ('done', 'skipped'):
                continue
            if row['attempts'] >= MAX_ATTEMPTS and row['status'] == 'failed':
                self.set_state('failed', f"{key}/{step} failed {row['attempts']} times; fix it, then `retry {key}`")
                return 'failed'
            if self.stop or self.stop_file():
                self.set_state('stopped', 'stop requested')
                return 'stopped'
            res = self.exec_step(batch, step, ags, city, self.smoke)
            if res == 'paused':
                return 'paused'
            if res == 'offline':
                self.set_state('paused', f'{key}/{step}: connection lost for too long; run `resume` when it is back')
                return 'paused'
            if res == 'failed':
                err = json.loads(core.rows(db, 'SELECT report_json FROM run_state WHERE batch_key=? AND ags=? AND step=?',
                                           (key, ags, step))[0]['report_json'])['result'].get('error', '')
                ni = 'not implemented' if 'NotImplementedError' in err else 'failed'
                self.set_state('paused' if ni == 'not implemented' else 'failed', f'{key}/{step}{" " + city["slug"] if city else ""}: {err[:300]}')
                return 'paused' if ni == 'not implemented' else 'failed'
            if res == 'interrupted':
                stopped = self.stop or self.stop_file()
                self.set_state('stopped' if stopped else 'paused', f'{key}/{step} interrupted (budget or stop)')
                return 'stopped' if stopped else 'paused'
            if step == SMOKE:
                rep = json.loads(core.rows(db, 'SELECT report_json FROM run_state WHERE batch_key=? AND ags=? AND step=?',
                                           (key, ags, step))[0]['report_json'])['result']
                if not rep.get('ok', True):
                    self.set_state('paused', f"{key} smoke run: {rep['failed_pct']}% of {rep['leads']} leads failed "
                                             f"(limit {SMOKE_MAX_FAIL_PCT}%)")
                    ctl_set(db, 'paused_batch', key)
                    return 'paused'
            hard = int(ctl_get(db, f'audit_hard:{key}', 0) or 0)
            if hard and step in ('score', 'audit'):
                self.set_state('paused', f'{key}: audit found {hard} hard failure(s)')
                ctl_set(db, 'paused_batch', key)
                return 'paused'
        return 'ok'

    # ---- dry run
    def dry_run(self, todo: list[dict], until_step: str | None) -> dict:
        pilot = pilot_stats(self.db)
        rate = pilot['leads_per_1000_pop']
        order = {s: i for i, s in enumerate(STEP_NAMES)}
        total, plan = 0.0, []
        self.out(f"workers: find_website {WORKERS['find_website']}, crawl {WORKERS['crawl']}, deep {WORKERS['deep']}, "
                 f"sync extraction fallback {WORKERS['sync']}")
        self.out(f"DRY RUN  pilot: {pilot['leads']} leads, ${pilot['usd_per_lead']:.4f}/lead, "
                 f"{rate:.1f} leads per 1,000 inhabitants (5 done cities)")
        for b in todo:
            cities = open_cities(b)
            if b.get('custom'):     # existing city: only the leads not researched yet cost money
                est = {c['slug']: self.db.execute("SELECT count(*) FROM leads WHERE excluded IS NULL AND batch=? "
                                                  "AND research_status='not_started'", (c['slug'],)).fetchone()[0] for c in cities}
            else:
                est = {c['slug']: (lead_count(self.db, [c['slug']]) or int(c['population'] * rate / 1000)) for c in cities}
            n_leads = sum(est.values())
            self.out(f"{b['key']}  wave {b['wave']}{' (custom: not-yet-researched leads only)' if b.get('custom') else ''}  {len(cities)} cities, pop {b['population']:,}, ~{n_leads} leads: "
                     + ', '.join(c['name'] for c in cities))
            btotal = 0.0
            for s in STEPS:
                if until_step and order[s.name] > order[until_step]:
                    break
                if (b.get('from_step') or self.from_step) and order[s.name] < order[b.get('from_step') or self.from_step]:
                    continue
                per = pilot['usd_per_lead_by_step'].get(s.name, 0.0)
                usd = n_leads * per
                btotal += usd
                where = f"x{len(cities)} cities" if s.scope == 'city' else 'batch'
                note = ''
                if s.name == 'fill' and not fill_enabled():
                    usd, note = 0.0, '  [disabled: LS_FILL=1 enables]'
                    btotal -= n_leads * per
                self.out(f"   {s.name:<12}{where:<14}~${usd:8.2f}{note}")
                if self.smoke and s.name == 'classify':
                    smoke_usd = self.smoke * len(cities) * pilot['usd_per_lead']
                    btotal += 0
                    self.out(f"   {SMOKE:<12}{self.smoke} leads/city  ~${smoke_usd:8.2f} (part of the batch cost)")
                plan.append({'batch': b['key'], 'step': s.name, 'scope': s.scope, 'usd': round(usd, 2)})
            self.out(f"   batch total ~${btotal:.2f}")
            total += btotal
        self.out(f'TOTAL estimate ~${total:.2f}  (usage-table averages; nothing was started)')
        return {'dry_run': True, 'estimate_usd': round(total, 2), 'plan': plan}


def _offline_timeout():
    from lead_scraper import crawl
    return crawl.OfflineTimeout


def _trim(report, limit: int = 20000):
    s = json.dumps(report, ensure_ascii=False, default=str)
    return report if len(s) <= limit else {'truncated': s[:limit]}


def _find_hard(obj) -> int:
    """Sum of 'hard' audit findings anywhere in a step report."""
    if isinstance(obj, dict):
        return sum((int(v) if k == 'hard' and isinstance(v, (int, float)) else _find_hard(v)) for k, v in obj.items())
    if isinstance(obj, list):
        return sum(_find_hard(v) for v in obj)
    return 0


# ---------------------------------------------------------------- admin commands
def skip_step(db, key: str, step: str) -> int:
    ensure(db)
    if step not in STEP_NAMES + (SMOKE,):
        raise ValueError(f'unknown step {step!r}')
    b = next((b for b in geo.batches(db) if b['key'] == key), None)
    if not b and ctl_get(db, f'custom:{key}'):
        b = custom_batch(db, key, ctl_get(db, f'custom:{key}').split(','))
    if not b:
        raise ValueError(f'unknown batch {key!r}')
    sync_batch(db, b, 10 if step == SMOKE else None)
    cur = db.execute("UPDATE run_state SET status='skipped', finished_at=? WHERE batch_key=? AND step=? AND status!='done'",
                     (core.now(), key, step))
    db.commit()
    return cur.rowcount


def retry_batch(db, key: str) -> int:
    ensure(db)
    cur = db.execute("UPDATE run_state SET status='pending', attempts=0 WHERE batch_key=? AND status IN ('failed','running')", (key,))
    ctl_set(db, f'audit_hard:{key}', 0)
    if ctl_get(db, 'paused_batch') == key:
        ctl_set(db, 'paused_batch', '')
    if ctl_get(db, 'state') in ('paused', 'failed', 'stopped'):
        ctl_set(db, 'state', 'idle')
        ctl_set(db, 'message', f'{key} reset by retry')
    db.commit()
    return cur.rowcount


def min_pop_line(all_batches: list[dict], min_pop: int, wave: int | None = None) -> str:
    """'min population 5,000: 2,231 of 5,000 towns in wave 3 (N of M batches)'"""
    tot = sum(len(b['cities']) for b in all_batches)
    kept = apply_min_pop(all_batches, min_pop)
    return (f"min population {min_pop:,}: {sum(len(b['cities']) for b in kept):,} of {tot:,} towns in "
            f"{'wave ' + str(wave) if wave else 'all waves'} ({len(kept)} of {len(all_batches)} batches)")


def status_text(db) -> str:
    ensure(db)
    lines = [f"run: {ctl_get(db, 'state', 'idle')}  {ctl_get(db, 'message', '')}"]
    mp = stored_min_pop(db)
    if mp:
        lines.append(min_pop_line(geo.batches(db), mp))
    waves = {}
    allb = apply_min_pop(geo.batches(db), mp)
    for b in allb:
        w = waves.setdefault(b['wave'], [0, 0])
        w[0] += 1
        w[1] += batch_status(db, b) == 'done'
    for w, (n, d) in sorted(waves.items()):
        lines.append(f'wave {w}: {d}/{n} batches done')
    shown = 0
    for b in allb:
        st = batch_status(db, b)
        if st == 'done':
            continue
        rows = batch_rows(db, b['key'])
        cnt = {}
        for r in rows:
            cnt[r['status']] = cnt.get(r['status'], 0) + 1
        lines.append(f"{b['key']:<8} {st:<8} {len(b['cities'])} cities  {cnt}  "
                     + ', '.join(c['name'] for c in b['cities'][:6]))
        shown += 1
        if shown >= 8:
            break
    return '\n'.join(lines)


# ---------------------------------------------------------------- CLI
def _lock(run_dir: Path) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    lock = run_dir / 'run.lock'
    if lock.exists():
        try:
            pid = int(lock.read_text().strip())
            os.kill(pid, 0)
            raise SystemExit(f'another runner is active (pid {pid}); stop it or remove {lock}')
        except (ValueError, ProcessLookupError, PermissionError):
            pass
    lock.write_text(str(os.getpid()))
    return lock


def _stack_dumps(run_dir: Path) -> None:
    """`kill -USR1 <pid>` writes all thread stacks to <run_dir>/stacks.log (hang diagnosis, 11 Dec 2026).

    The dump runs as a Python signal handler on the main thread, holding the GIL (sys._current_frames): safe while the
    other threads run. faulthandler.register(all_threads=True) reads other threads' frames without the GIL and crashed
    the runner twice with a segfault (11 Dec 2026). faulthandler stays enabled for real native crashes only."""
    import faulthandler
    run_dir.mkdir(parents=True, exist_ok=True)
    global _STACK_FILE
    _STACK_FILE = open(run_dir / 'stacks.log', 'a')

    def dump(signum, frame):
        names = {t.ident: t.name for t in threading.enumerate()}
        out = [f'===== {core.now()} stack dump ({len(names)} threads)']
        for ident, fr in sys._current_frames().items():
            out.append(f'Thread {ident:#x} {names.get(ident, "?")} (most recent call last):')
            out.extend(line.rstrip('\n') for line in traceback.format_stack(fr))
        _STACK_FILE.write('\n'.join(out) + '\n')
        _STACK_FILE.flush()
    signal.signal(signal.SIGUSR1, dump)
    faulthandler.enable(file=_STACK_FILE, all_threads=True)    # native crash: best effort, the process dies anyway


_STACK_FILE = None


def _new_run(a) -> bool | None:
    return False if a.cmd == 'resume' else (True if a.new_run else None)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.runplan')
    p.add_argument('cmd', choices=['plan', 'status', 'run', 'resume', 'skip', 'retry', 'final-export', 'check-osm'])
    p.add_argument('args', nargs='*')
    p.add_argument('--wave1-size', type=int, default=None, help='ignored (batches are cut by lead estimate)')
    p.add_argument('--wave', type=int)
    p.add_argument('--batches', type=int)
    p.add_argument('--until-step')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--smoke', type=int)
    p.add_argument('--budget-usd', type=float)
    p.add_argument('--batch-budget-usd', type=float)
    p.add_argument('--no-publish', action='store_true')
    p.add_argument('--batches-custom', metavar='NAME=slug,slug', action='append',
                   help='ad-hoc batch of existing city slugs, e.g. rehearsal=koeln,duesseldorf; repeat for several batches '
                        '(they run in plan order, LS_INFLIGHT at a time)')
    p.add_argument('--min-pop', type=int, default=None, metavar='N',
                   help='run/resume/dry-run: leave out wave-batch towns with population < N (0 = off, clears the stored value; '
                        'without it the stored value stays in force). The towns stay untouched for a later run')
    p.add_argument('--from-step', help='skip the steps before this one (e.g. qualify: no re-discovery of the cities)')
    p.add_argument('--out', help='final-export: output directory (default data/exports/final-<date>/)')
    p.add_argument('--states', help='final-export: comma list of Bundesländer')
    p.add_argument('--sample', type=int, help='final-export: only the A/B/C test mix of N leads per state')
    p.add_argument('--refresh', action='store_true', help='plan: download the Destatis file again')
    p.add_argument('--new-run', action='store_true',
                   help='run: start a fresh run: the global budget (--budget-usd) and the dashboard totals count from now. '
                        'Without it a run continues the earlier one after stopped/paused/failed/crashed (and `resume` never '
                        'resets); only a run after state idle/done starts fresh')
    p.add_argument('--no-backup', action='store_true', help='run: no DB backups after batches / waves / daily')
    p.add_argument('--directories-rerun', action='store_true', help='run: fetch the national association lists again')
    p.add_argument('--county', default=CHECK_OSM_COUNTY, help='check-osm: 5-digit county AGS (default Kreis Mettmann)')
    a = p.parse_args(argv)
    if a.new_run and a.cmd != 'run':
        p.error('--new-run is only valid with `run` (resume always continues the same run)')
    db = core.connect()
    ensure(db)
    if a.cmd == 'plan':
        munis, meta = geo.parse_xlsx(geo.download(a.refresh))
        rep = geo.build_plan(db, munis, meta, a.wave1_size)
        print(json.dumps({k: (v if not isinstance(v, list) else v[:20]) for k, v in rep.items()}, ensure_ascii=False, indent=2))
        for w in (1, 2, 3):
            r = db.execute('SELECT count(*), count(DISTINCT batch_no), coalesce(sum(population),0) FROM municipalities WHERE wave=?', (w,)).fetchone()
            print(f'wave {w}: {r[0]} municipalities, {r[1]} batches, population {r[2]:,}')
        print('plan hash', geo._meta(db, 'plan_hash'), 'version', geo._meta(db, 'plan_version'))
        return 0
    if a.cmd == 'status':
        print(status_text(db))
        return 0
    if a.cmd == 'check-osm':
        print(json.dumps(check_osm(db, a.county), ensure_ascii=False, indent=2))
        return 0
    if a.cmd == 'final-export':
        from lead_scraper import export
        export.final_export(db, a.out, [x.strip() for x in a.states.split(',')] if a.states else None,
                            dry_run=a.dry_run, sample=a.sample)
        return 0
    if a.cmd == 'skip':
        print(skip_step(db, a.args[0], a.args[1]), 'row(s) skipped')
        return 0
    if a.cmd == 'retry':
        print(retry_batch(db, a.args[0]), 'row(s) reset')
        return 0
    if not db.execute('SELECT 1 FROM municipalities LIMIT 1').fetchone():
        raise SystemExit('no plan yet: run `python -m lead_scraper.runplan plan`')
    rc = geo.recut_batches(db)          # R2: no-op unless geo.BATCH_TARGET / LEADS_PER_1000 changed; started batches stay
    if rc.get('changed'):
        print(f"plan re-cut: {rc['batches_before']} -> {rc['batches_after']} unstarted batches (plan v{rc['version']})")
    on_step = None if (a.no_publish or a.dry_run) else _publish_hook()
    global FORCE_NATIONAL
    FORCE_NATIONAL = a.directories_rerun
    runner = Runner(db, budget_usd=a.budget_usd, batch_budget_usd=a.batch_budget_usd, on_step=on_step, smoke=a.smoke,
                    from_step=a.from_step, backup_fn=None if (a.no_backup or a.dry_run) else _default_backup(),
                    inflight=int(os.environ.get('LS_INFLIGHT', INFLIGHT_DEFAULT)), min_pop=a.min_pop)
    custom = None
    if a.batches_custom:
        custom = []
        for spec in a.batches_custom:
            name, slugs = parse_custom(spec)
            custom.append(custom_batch(db, name, slugs))
            if not a.dry_run:
                ctl_set(db, f'custom:{name}', ','.join(slugs))
    if a.dry_run:
        runner.run(a.wave, a.batches, a.until_step, dry_run=True, custom=custom, new_run=_new_run(a))
        return 0
    lock = _lock(runner.run_dir)
    _stack_dumps(runner.run_dir)

    def handler(signum, frame):
        if runner.stop:
            raise KeyboardInterrupt
        runner.request_stop(f'signal {signum}')
        print('stop requested: finishing the current unit, then exiting (repeat to abort now)', file=sys.stderr)
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
    try:
        res = runner.run(a.wave, a.batches, a.until_step, custom=custom, new_run=_new_run(a))
    finally:
        lock.unlink(missing_ok=True)
        _final_status(runner)
    if os.environ.get('LS_SEARCH_CACHE_ONLY') == '1':
        from lead_scraper import search
        msg = f'LS_SEARCH_CACHE_ONLY: search cache misses (no call made): {dict(search.CACHE_ONLY_MISSES)}'
        runner.log(msg)
        print(msg, file=sys.stderr)
    print(json.dumps(res, ensure_ascii=False, default=str))
    if res.get('state') in ('paused', 'stopped', 'failed'):
        print(ctl_get(db, 'message', '') + '\nRun `python -m lead_scraper.runplan resume` to continue.', file=sys.stderr)
    return 0 if res.get('state') in ('ok', None) else 1


CHECK_OSM_COUNTY = '05158'      # Kreis Mettmann (Hilden, Langenfeld)


def check_osm(db, county: str = CHECK_OSM_COUNTY, scratch: Path | None = None, sleep=time.sleep) -> dict:
    """ONE real county query through osm.run_area against a scratch copy of the DB (the real DB is not written; the
    answer is cached in a scratch directory), plus one tiny lookup of the boundary relations that osm.area_filter
    selects for the county and for its first municipality (the 8-digit form is the one waves 1-2 use). Reports the
    elements per municipality and whether the area filters matched."""
    import shutil
    import sqlite3
    import tempfile
    from lead_scraper import osm
    base = scratch or Path(tempfile.mkdtemp(prefix='check-osm-'))
    base.mkdir(parents=True, exist_ok=True)
    try:
        src = db.execute('PRAGMA database_list').fetchone()[2]
        s, d = sqlite3.connect(f'file:{src}?mode=ro', uri=True), sqlite3.connect(base / 'scratch.sqlite')
        s.backup(d)
        s.close()
        d.row_factory = sqlite3.Row
        ids = [r['ags'] for r in core.rows(d, 'SELECT ags FROM municipalities WHERE county_ags=? ORDER BY ord', (county,))]
        if not ids:
            raise SystemExit(f'no municipalities with county {county} in the plan')
        d.execute('UPDATE municipalities SET wave=3 WHERE county_ags=?', (county,))   # scratch only: the county query loads wave 3
        d.commit()
        rep = osm.run_area(d, county, cache_dir=base / 'cache', refresh=True, waves=(3,))
        sleep(osm.RETRY_WAITS[0])                          # never faster than the Overpass pause
        probe = {}
        for label, key in (('county', county), ('municipality', ids[0])):
            q = f'[out:json][timeout:60];\nrel{osm.area_filter(key)};\nout tags;'
            els, err = [], None
            for wait in (0, *osm.RETRY_WAITS):              # same spacing as osm.fetch
                sleep(wait)
                try:
                    els, err = osm._post(q)['elements'], None
                    break
                except Exception as e:                       # noqa: BLE001  report, do not crash the check
                    err = f'{type(e).__name__}: {e}'
            probe[label] = {'ags': key, 'filter': osm.area_filter(key), 'relations': len(els), 'error': err,
                            'names': [e.get('tags', {}).get('name') for e in els][:5]}
        return {'county': county, 'elements': rep['fetched'], 'by_municipality': {a: r.get('fetched', 0) for a, r in rep['by_municipality'].items()},
                'totals': {k: v for k, v in rep.items() if k != 'by_municipality'}, 'area_filter': probe,
                'area_filter_matched': all(v['relations'] > 0 for v in probe.values())}
    finally:
        if scratch is None:
            shutil.rmtree(base, ignore_errors=True)


def _final_status(runner: Runner) -> None:
    if runner.on_step:
        try:
            runner.on_step(runner)
        except Exception:                                # noqa: BLE001
            pass


def _publish_hook():
    """After every step: write data/run/status.json and push it (throttled). Failures are only logged."""
    def hook(runner: Runner):
        from lead_scraper import status
        status.write(runner.db, runner.run_dir)
        res = status.publish(runner.db, runner.run_dir, throttle_s=status.PUBLISH_EVERY_S)
        if res.get('error'):
            runner.log(f"publish: {res['error']}")
    return hook


if __name__ == '__main__':
    sys.exit(main())
