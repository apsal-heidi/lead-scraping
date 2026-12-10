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
import signal
import threading
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from lead_scraper import core, geo

RUN_DIR = core.DATA / 'run'
MAX_ATTEMPTS = 3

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
           for name, n in (('find_website', 32), ('crawl', 16), ('deep', 24), ('sync', 4))}
FILL_MAX_CALLS = 60                     # web searches per city for the gap fill (pipeline default)

# usage.step prefixes -> runner step (for cost estimates); anything else counts only in the pilot total
USAGE_STEP = (('search.discovery', 'fill'), ('classify_names', 'classify'), ('extract_qualify', 'qualify'),
              ('search.find_website', 'qualify'), ('extract_deep', 'deep'), ('search.gap', 'deep'),
              ('search.linkedin', 'deep'), ('reviews', 'deep'))

# USD per active lead of a new city (data/reports/fullrun-review-resources-20261210.md, 3.2): qualify = website search
# for leads without a site 0.0151 + again for dead sites 0.0054 + Qualify extraction 0.0017; deep = 35% of leads x 0.05.
# Fill is per city (postcodes x 2 searches) and stays on the measured value. Re-measure after the rehearsal.
COST_MODEL = {'qualify': 0.0222, 'classify': 0.00003, 'deep': 0.0175}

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


def ensure_national(db, force: bool | None = None) -> dict | None:
    """directories.run_national once per Germany run (before the first discover); recorded in run_control."""
    force = FORCE_NATIONAL if force is None else force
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
        return osm.run_area(ctx.db, ctx.city['ags'])
    county = ctx.city.get('county_ags') or ctx.city['ags'][:5]
    key = f'osm_county:{county}'
    if ctl_get(ctx.db, key):
        return {'skipped': f'county {county} already queried'}
    rep = osm.run_area(ctx.db, county, waves=(3,))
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
    return _each_slug(ctx, lambda s: _pipe().step_guard(ctx.db, s))


def ad_deep(ctx):
    return _pipe().step_deep(ctx.db, ctx.joined, workers=WORKERS['deep'], guard=ctx.guard, order='priority',
                             sync_workers=WORKERS['sync'])


def ad_context(ctx):
    return _each_slug(ctx, lambda s: _pipe().step_context(ctx.db, s))


def ad_score(ctx):
    return _each_slug(ctx, lambda s: _pipe().step_score(ctx.db, s))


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
def batch_rows(db, key: str) -> list[dict]:
    """run_state rows of a batch; rows of steps that no longer exist (the old per-batch 'export') are ignored."""
    return [r for r in core.rows(db, 'SELECT * FROM run_state WHERE batch_key=?', (key,)) if r['step'] in STEP_NAMES + (SMOKE,)]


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
    db.commit()


def batch_status(db, batch: dict) -> str:
    if batch['done']:
        return 'done'
    rows = batch_rows(db, batch['key'])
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
def evaluate_stop_rules(db, batch: dict, started_at: str | None, pilot: dict | None = None) -> list[dict]:
    """[{key, label, value, limit, ok}] for the rules that can be computed from the database (PLAN 7)."""
    pilot = pilot or pilot_stats(db)
    slugs = [c['slug'] for c in open_cities(batch)] or [c['slug'] for c in batch['cities']]
    q = ','.join('?' * len(slugs))
    n = max(lead_count(db, slugs), 1)
    failed = db.execute(f"SELECT count(DISTINCT f.lead_id) FROM lead_failures f JOIN leads l ON l.id=f.lead_id "
                        f"WHERE l.batch IN ({q}) AND f.step IN ('qualify','deep')", slugs).fetchone()[0]
    fail_pct = 100 * failed / n
    cost = spent_since(db, started_at)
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
                self.thread = threading.Thread(target=self._work, name='backup', daemon=False)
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
    from lead_scraper import backup
    return lambda tag=None: backup.run_safe(tag=tag) if tag else backup.run_safe()


# ---------------------------------------------------------------- the runner
class Runner:
    def __init__(self, db, run_dir: Path | str | None = None, adapters: dict | None = None,
                 budget_usd: float | None = None, batch_budget_usd: float | None = None,
                 on_step=None, smoke: int | None = None, out=print, from_step: str | None = None, backup_fn=None):
        self.db = db
        self.run_dir = Path(run_dir) if run_dir else RUN_DIR
        self.adapters = dict(ADAPTERS if adapters is None else adapters)
        self.budget, self.batch_budget = budget_usd, batch_budget_usd
        self.on_step, self.smoke, self.out = on_step, smoke, out
        if from_step and from_step not in STEP_NAMES:
            raise ValueError(f'unknown step {from_step!r}; steps: {", ".join(STEP_NAMES)}')
        self.from_step = from_step
        self.stop = False
        self.guard = None
        self.backups = Backups(backup_fn, self.log)
        self._day = None
        ensure(db)
        self.run_dir.mkdir(parents=True, exist_ok=True)

    # ---- control
    def request_stop(self, why: str = 'stop requested') -> None:
        self.stop = True
        if self.guard is not None and self.guard.reason is None:
            self.guard.reason = why                    # in-flight leads finish, no new ones start

    def stop_file(self) -> bool:
        return (self.run_dir / 'STOP').exists()

    def log(self, msg: str) -> None:
        with (self.run_dir / 'run.log').open('a') as f:
            f.write(f'{core.now()} {msg}\n')

    def set_state(self, state: str, message: str = '') -> None:
        ctl_set(self.db, 'state', state)
        ctl_set(self.db, 'message', message)
        self.log(f'STATE {state} {message}')

    def set_current(self, **kw) -> None:
        ctl_set(self.db, 'current', json.dumps(kw) if kw else '')

    # ---- backups
    def flush_backup(self) -> None:
        """Main thread: copy the worker's last result into run_control (status.json shows it, aggregate only)."""
        last = self.backups.last
        if last and ctl_get(self.db, 'last_backup') != json.dumps(last):
            ctl_set(self.db, 'last_backup', json.dumps(last))

    def daily_backup(self) -> None:
        today = core.now()[:10]
        if self._day is None:
            self._day = today
        elif today != self._day:
            self._day = today
            self.backups.request()

    # ---- budget
    def budget_left(self, batch_started: str | None) -> float | None:
        left = []
        if self.budget is not None:
            left.append(self.budget - spent_since(self.db, ctl_get(self.db, 'run_started_at')))
        if self.batch_budget is not None:
            left.append(self.batch_budget - spent_since(self.db, batch_started))
        return min(left) if left else None

    # ---- one step
    def exec_step(self, batch: dict, step: str, ags: str, city: dict | None, smoke_n: int | None) -> str:
        """Returns 'done' | 'failed' | 'interrupted' | 'paused' (budget) | 'offline' (connection lost, step row 'paused')."""
        db, key = self.db, batch['key']
        row = core.rows(db, 'SELECT * FROM run_state WHERE batch_key=? AND ags=? AND step=?', (key, ags, step))[0]
        batch_started = ctl_get(db, f'batch_started:{key}')
        if not batch_started:
            batch_started = core.now()
            ctl_set(db, f'batch_started:{key}', batch_started)
        left = self.budget_left(batch_started)
        if left is not None and left <= 0 and step in GUARDED + (SMOKE,):
            self.set_state('paused', f'budget reached before {key}/{step}')
            return 'paused'
        t0, started = time.time(), core.now()
        db.execute("UPDATE run_state SET status='running', started_at=?, finished_at=NULL, attempts=attempts+1 "
                   "WHERE batch_key=? AND ags=? AND step=?", (started, key, ags, step))
        db.commit()
        self.set_current(batch=key, wave=batch['wave'], step=step, city=(city or {}).get('name') or '',
                         step_started_at=started)
        ctx = Ctx(db, key, open_cities(batch), city)
        status, report = 'done', {}
        try:
            if step == SMOKE:
                report = self._smoke(batch, ctx, smoke_n or 10)
            else:
                if step in GUARDED and (left is not None or True):
                    ctx.guard = self.guard = core.Guard(left, STOP_FAIL_PCT, 10)
                    if self.stop:
                        self.guard.reason = 'stop requested'
                report = self.adapters[step](ctx) or {}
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
            dry_run: bool = False, custom: list[dict] | None = None) -> dict:
        db = self.db
        if until_step and until_step not in STEP_NAMES:
            raise ValueError(f'unknown step {until_step!r}; steps: {", ".join(STEP_NAMES)}')
        todo = list(custom) if custom else [b for b in geo.batches(db, wave) if not b['done']]
        if not custom and wave in (None, 1):
            rem = remainder_batch(db, persist=not dry_run)
            if rem:
                todo.insert(0, rem)
        if not todo:
            self.out('nothing to do: no open batches')
            return {'batches': 0}
        if dry_run:
            return self.dry_run(todo[:batches] if batches else todo, until_step)
        if not ctl_get(db, 'run_started_at') or ctl_get(db, 'state') in (None, '', 'idle', 'done', 'stopped'):
            ctl_set(db, 'run_started_at', core.now())
            ctl_set(db, 'run_id', core.ident('run', core.now()))
        self.stop = False
        stop = self.run_dir / 'STOP'
        if stop.exists():
            stop.unlink()                                # a STOP file left over from an earlier run is not a new request
        self.set_state('running', f'wave={wave or "all"} batches={batches or "all"}')
        pilot = pilot_stats(db)
        n = 0
        for batch in todo:
            if batches and n >= batches:
                break
            n += 1
            sync_batch(db, batch, self.smoke)
            self._reset_running(batch['key'])
            fs = batch.get('from_step') or self.from_step
            if fs:                                       # steps before --from-step are not part of this run
                before = STEP_NAMES[:STEP_NAMES.index(fs)]
                db.execute(f"UPDATE run_state SET status='skipped', finished_at=? WHERE batch_key=? AND status='pending' "
                           f"AND step IN ({','.join('?' * len(before))})", (core.now(), batch['key'], *before))
                db.commit()
            verdict = self._run_batch(batch, until_step)
            if verdict != 'ok':
                self._finish_backups()
                return {'batches': n, 'state': verdict}
            if self._batch_complete(batch):
                self._batch_backups(batch)
            if until_step is None or self._batch_complete(batch):
                rules = evaluate_stop_rules(db, batch, ctl_get(db, f"batch_started:{batch['key']}"), pilot)
                ctl_set(db, f"rules:{batch['key']}", json.dumps(rules))
                bad = [r for r in rules if not r['ok']]
                if bad:
                    self.set_state('paused', f"stop rule on {batch['key']}: " +
                                   '; '.join(f"{r['label']} = {r['value']} (limit {r['limit']})" for r in bad))
                    ctl_set(db, 'paused_batch', batch['key'])
                    self._finish_backups()
                    return {'batches': n, 'state': 'paused', 'rules': bad}
        self._finish_backups()
        self.set_state('done' if (custom or not any(not b['done'] for b in geo.batches(db, wave))) else 'idle',
                       f'{n} batch(es) processed')
        return {'batches': n, 'state': 'ok'}

    def _batch_backups(self, batch: dict) -> None:
        """After a finished batch: backup tagged w<wave>-b<nn>; when it completes its wave: backup tagged w<wave>."""
        tag = batch['key'] if batch.get('custom') else f"w{batch['wave']}-b{batch['batch_no']:02d}"
        self.backups.request(tag)
        w = batch.get('wave')
        if w and not batch.get('custom'):
            if all(b['done'] or batch_status(self.db, b) == 'done' for b in geo.batches(self.db, w)):
                self.backups.request(f'w{w}')

    def _finish_backups(self) -> None:
        self.backups.wait()
        self.flush_backup()

    def _reset_running(self, key: str) -> None:
        """A step left 'running' by a crash is run again."""
        self.db.execute("UPDATE run_state SET status='pending' WHERE batch_key=? AND status='running'", (key,))
        self.db.commit()

    def _batch_complete(self, batch) -> bool:
        return all(r['status'] in ('done', 'skipped') for r in batch_rows(self.db, batch['key']))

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


def status_text(db) -> str:
    ensure(db)
    lines = [f"run: {ctl_get(db, 'state', 'idle')}  {ctl_get(db, 'message', '')}"]
    waves = {}
    allb = geo.batches(db)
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
    p.add_argument('--batches-custom', metavar='NAME=slug,slug', help='ad-hoc batch of existing city slugs, e.g. rehearsal=koeln,duesseldorf')
    p.add_argument('--from-step', help='skip the steps before this one (e.g. qualify: no re-discovery of the cities)')
    p.add_argument('--out', help='final-export: output directory (default data/exports/final-<date>/)')
    p.add_argument('--states', help='final-export: comma list of Bundesländer')
    p.add_argument('--sample', type=int, help='final-export: only the A/B/C test mix of N leads per state')
    p.add_argument('--refresh', action='store_true', help='plan: download the Destatis file again')
    p.add_argument('--no-backup', action='store_true', help='run: no DB backups after batches / waves / daily')
    p.add_argument('--directories-rerun', action='store_true', help='run: fetch the national association lists again')
    p.add_argument('--county', default=CHECK_OSM_COUNTY, help='check-osm: 5-digit county AGS (default Kreis Mettmann)')
    a = p.parse_args(argv)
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
                    from_step=a.from_step, backup_fn=None if (a.no_backup or a.dry_run) else _default_backup())
    custom = None
    if a.batches_custom:
        name, slugs = parse_custom(a.batches_custom)
        custom = [custom_batch(db, name, slugs)]
        if not a.dry_run:
            ctl_set(db, f'custom:{name}', ','.join(slugs))
    if a.dry_run:
        runner.run(a.wave, a.batches, a.until_step, dry_run=True, custom=custom)
        return 0
    lock = _lock(runner.run_dir)

    def handler(signum, frame):
        if runner.stop:
            raise KeyboardInterrupt
        runner.request_stop(f'signal {signum}')
        print('stop requested: finishing the current unit, then exiting (repeat to abort now)', file=sys.stderr)
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
    try:
        res = runner.run(a.wave, a.batches, a.until_step, custom=custom)
    finally:
        lock.unlink(missing_ok=True)
        _final_status(runner)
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
