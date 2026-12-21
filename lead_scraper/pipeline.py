"""Pipeline orchestrator: runs the stages in PLAN order, resumable per lead.

    python -m lead_scraper.pipeline discover hamburg
    python -m lead_scraper.pipeline directories hamburg
    python -m lead_scraper.pipeline classify --batch hamburg          # name classifier (PLAN 4.4)
    python -m lead_scraper.pipeline sample --batch hamburg --sample pilot1 --size 150
    python -m lead_scraper.pipeline qualify --batch hamburg [--limit N] [--workers 8]
    python -m lead_scraper.pipeline deep --batch hamburg [--limit N]
        qualify/deep options: --dry-run (cost estimate) --budget-usd 50 --max-fail-pct 5 [--min-leads 10]
        --retry-failed (only leads recorded in lead_failures)
    python -m lead_scraper.pipeline cache [--prune http --days 90 [--apply]] [--compress] [--prune-size]
    python -m lead_scraper.pipeline score --batch hamburg
    python -m lead_scraper.pipeline reviews --batch hamburg --test-leads 40 --max-requests 60 [--dry-run]
    python -m lead_scraper.pipeline export --batch hamburg
    # several batches: --batch koeln,duesseldorf,hilden,langenfeld; sample_m4b --sample TAG --size 250 --multi-cap 50
    # export --batch ... --sample TAG --tiers A,B,C --n 250  -> sales view = whole sample, best first
    python -m lead_scraper.pipeline report --batch hamburg

Every step only touches leads that still need it (research_status), so an interrupted run
continues where it stopped. `--sample TAG` limits qualify/deep/score/reviews/export/report to one
research sample (leads.sample) inside the batch.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from lead_scraper import core

# search order = Fit priority (PLAN 2.4): meters, contract, billing + ERP (11 = KPI 8b), building
# manager (4), then the rest. 3 = personal number, 9 (reviews) has its own step.
SEARCH_KPIS = (5, 7, 8, 11, 4, 6, 1, 2, 10, 3)


SAMPLE = None   # set from --sample in main()
AUDIT_HARD = 0  # hard audit findings of this run (main() exits non-zero when > 0)


M4B_BATCHES = ('koeln', 'duesseldorf', 'hilden', 'langenfeld')


def _batches(batch):
    """--batch may be one batch or a comma-separated list (M4b: all four cities)."""
    return [b for b in str(batch).split(',') if b]


def _batch_in(batch, col='batch'):
    bs = _batches(batch)
    return f"{col} IN ({','.join('?' * len(bs))})", bs


def _tag(batch):
    bs = _batches(batch)
    return 'm4b' if set(bs) == set(M4B_BATCHES) else '+'.join(bs)


def _each(fn, batch, *args, **kw):
    """Run a per-batch step for every batch of a comma list: single batch = its result, else {batch: result}."""
    bs = _batches(batch)
    if len(bs) == 1:
        return fn(bs[0], *args, **kw)
    return {b: fn(b, *args, **kw) for b in bs}


def _leads(db, batch, status=None, limit=None, with_website=None, skip=None):
    cond, args = _batch_in(batch)
    sql = f'SELECT * FROM leads WHERE excluded IS NULL AND {cond}'
    if SAMPLE:      # one tag or several, comma-separated (export across samples)
        tags = SAMPLE.split(',')
        sql += f" AND sample IN ({','.join('?' * len(tags))})"
        args.extend(tags)
    if status:
        sql += ' AND research_status=?'
        args.append(status)
    if with_website is True:
        sql += " AND website IS NOT NULL AND website!=''"
    elif with_website is False:
        sql += " AND (website IS NULL OR website='')"
    sql += ' ORDER BY id'
    if skip:                # leads that gave up (core.MAX_ATTEMPTS) go before the limit is applied
        return [l for l in core.rows(db, sql, args) if l['id'] not in skip][:int(limit) if limit else None]
    if limit:
        sql += f' LIMIT {int(limit)}'
    return core.rows(db, sql, args)


def step_discover(db, city, toy=False):
    from lead_scraper import discovery
    return discovery.main([city] + (['--toy'] if toy else []))


def step_osm(db, batch, dry_run=False):
    """OpenStreetMap leads (PLAN 4.2); run after discover, which rewrites Overture base fields."""
    from lead_scraper import osm
    return osm.main(['--batch', batch] + (['--dry-run'] if dry_run else []))


FILL_TERMS = ('Hausverwaltung', 'WEG-Verwaltung')


def step_fill(db, batch, max_calls, terms=FILL_TERMS, dry_run=False):
    """Web-search discovery gap fill (PLAN 4.2): one search per postcode x term for firms the other
    sources miss. New domains seen in the search trace become leads (source 'search') with the
    query postcode; name check (classify), Impressum and research follow like any lead."""
    from lead_scraper import discovery, search
    city, _ = discovery.batch_city(batch)
    pcs = sorted({(r['postcode'] or '')[:5] for r in core.rows(db, 'SELECT postcode FROM leads WHERE batch=?', (batch,))
                  if (r['postcode'] or '')[:5].isdigit() and any(lo <= int(r['postcode'][:5]) <= hi
                                                                for lo, hi in city.postcode_ranges)})
    if dry_run:
        return {'postcodes': len(pcs), 'terms': list(terms), 'max_searches': len(pcs) * len(terms),
                'capped_at': max_calls}
    st = {}
    cands = search.discovery_gap_fill(db, city.name, pcs, terms, max_calls=max_calls, stats=st)
    leads = []
    for c in cands:
        if not c['seen']:
            continue                                   # URL not in the search trace: never trusted
        leads.append({'id': core.ident('search', c['domain']), 'name': c['name_guess'] or c['domain'],
                      'street': None, 'postcode': c['postcode'], 'city': city.name, 'state': city.state,
                      'website': discovery.normalise_website(c['url']), 'main_phone': None, 'general_email': None,
                      'lat': None, 'lon': None, 'category': None, 'source': 'search',
                      'source_ids': core.jdump([{'source': 'search', 'term': c['term'], 'postcode': c['postcode']}]),
                      'raw_json': core.jdump(c), 'wave': city.wave, 'batch': batch})
    leads = [l for l in leads if l['website']]
    ins, upd = discovery.upsert_leads(db, leads) if leads else (0, 0)
    clean = discovery.apply_cleanup(db, batch) if leads else {}
    return {**st, 'postcodes': len(pcs), 'new_leads': ins, 'refreshed': upd, 'clusters': clean.get('clusters')}


def step_directories(db, city, full=False):
    from lead_scraper import directories
    return directories.main([city, '--match'] + (['--full'] if full else []))


def step_classify(db, batch, limit=None, dry_run=False):
    from lead_scraper import classify
    return classify.run(db, batch, limit, dry_run)


PRIORITY_CATEGORIES = ('property_management', 'housing_cooperative')


HOUSING_RX = r'genossenschaft|wohnungsbau|wohnungsunternehmen|baugesellschaft|bauverein'


def step_sample_priority(db, batch, tag, size):
    """Tag a sample of unresearched leads most likely to reach tier A/B: association members first,
    then cooperatives / housing companies, then property-management category or name."""
    import re
    from lead_scraper.discovery import MGMT_TERM_RX, fold
    members = {r['lead_id'] for r in core.rows(db, "SELECT DISTINCT lead_id FROM facts WHERE pass='directory'")}
    pool = core.rows(db, "SELECT id, name, category FROM leads WHERE batch=? AND excluded IS NULL "
                         "AND research_status='not_started' AND sample IS NULL ORDER BY id", (batch,))
    def rank(r):
        if r['id'] in members:
            return 0
        if r['category'] == 'housing_cooperative' or re.search(HOUSING_RX, fold(r['name'])):
            return 1
        if r['category'] == 'property_management' or MGMT_TERM_RX.search(fold(r['name'])):
            return 2
        return 3
    ranked = sorted((r for r in pool if rank(r) < 3), key=lambda r: (rank(r), r['id']))[:size]
    db.executemany('UPDATE leads SET sample=? WHERE id=?', [(tag, r['id']) for r in ranked])
    db.commit()
    by = {}
    for r in ranked:
        by[rank(r)] = by.get(rank(r), 0) + 1
    return {'sample': tag, 'size': len(ranked), 'members': by.get(0, 0), 'housing': by.get(1, 0), 'pm': by.get(2, 0)}


def _likely_split(db, rows_):
    """(likely managers, other) ids: category property_management / housing_cooperative, association
    member, a management term in the name, or name classifier = property_manager."""
    members = {r['lead_id'] for r in core.rows(db, "SELECT DISTINCT lead_id FROM facts WHERE pass='directory'")}
    from lead_scraper.score import likely_manager
    likely = [r['id'] for r in rows_ if likely_manager(r, r['id'] in members)]
    ls = set(likely)
    return likely, [r['id'] for r in rows_ if r['id'] not in ls]


def _draw(rnd, likely, other, need):
    """2/3 from likely, 1/3 from other, random; a short part is topped up from the other. -> (picked, k_likely)"""
    k1 = min(len(likely), round(need * 2 / 3))
    pick = rnd.sample(likely, k1)
    pick += rnd.sample(other, min(len(other), need - k1))
    if len(pick) < need:                                  # other part is short: more managers
        left = [i for i in likely if i not in set(pick)]
        pick += rnd.sample(left, min(len(left), need - len(pick)))
    return pick, k1


def step_sample(db, batch, tag, size, seed=1):
    """Tag a research sample: 2/3 from leads that look like managers (category property_management /
    housing_cooperative, association member, a management term in the name, or name classifier =
    property_manager),
    1/3 from the rest, random within each part. Already researched leads of the batch stay in."""
    import random
    pool = core.rows(db, 'SELECT id, name, category, name_label, research_status, sample FROM leads '
                         'WHERE batch=? AND excluded IS NULL ORDER BY id', (batch,))
    done = [r['id'] for r in pool if r['research_status'] != 'not_started' or r['sample'] == tag]
    rest = [r for r in pool if r['id'] not in set(done)]
    likely, other = _likely_split(db, rest)
    pick, k1 = _draw(random.Random(seed), likely, other, max(0, size - len(done)))
    ids = done + pick
    db.executemany('UPDATE leads SET sample=? WHERE id=?', [(tag, i) for i in ids])
    db.commit()
    return {'sample': tag, 'size': len(ids), 'already_researched': len(done),
            'likely_managers': k1, 'other': len(pick) - k1}


def _quotas(need, counts, caps):
    """Split `need` over batches proportional to counts (largest remainder), at least 1 per batch with
    capacity, never above caps; a shortfall goes to batches with spare capacity (largest first)."""
    total = sum(counts.values()) or 1
    q = {b: need * c // total for b, c in counts.items()}
    for b in sorted(counts, key=lambda b: (-(need * counts[b] % total), b))[:need - sum(q.values())]:
        q[b] += 1
    for b in counts:
        if q[b] == 0 and caps[b] > 0 and need >= len(counts):
            donor = max(q, key=lambda x: q[x])
            if q[donor] > 1:
                q[donor] -= 1
                q[b] = 1
    q = {b: min(v, caps[b]) for b, v in q.items()}
    short = need - sum(q.values())
    for b in sorted(counts, key=lambda b: (-counts[b], b)):
        add = min(short, caps[b] - q[b])
        q[b] += add
        short -= add
    return q


def step_sample_m4b(db, batch, tag, size=250, multi_cap=50, seed=1):
    """M4b Deep sample across several batches: (a) multi-city firms first (a found KPI 13 office in another
    city than the lead's own, most distinct office cities first, at most multi_cap), (b) the rest split
    over the batches proportional to their eligible leads (min 1 each), 2/3 likely managers / 1/3 other.
    Eligible = not excluded, not a broker, qualify finished. Leads already carrying the tag stay in."""
    import json
    import random
    cond, bs = _batch_in(batch)
    elig = core.rows(db, f"SELECT id, name, category, name_label, batch, city, sample FROM leads WHERE {cond} "
                         "AND excluded IS NULL AND (broker IS NULL OR broker='') "
                         "AND research_status IN ('qualify_done', 'deep_done') ORDER BY id", bs)
    kept = {r['id'] for r in core.rows(db, f'SELECT id FROM leads WHERE {cond} AND sample=?', bs + [tag])}
    cities: dict[str, set] = {}
    for f in core.rows(db, "SELECT lead_id, value_json FROM facts WHERE kpi=13 AND status='found'"):
        c = core.norm((json.loads(f['value_json']) or {}).get('city')).casefold()
        if c:
            cities.setdefault(f['lead_id'], set()).add(c)
    multi = {}
    for r in elig:
        other_cities = cities.get(r['id'], set()) - {core.norm(r['city']).casefold()}
        if other_cities:
            multi[r['id']] = len(other_cities)
    order = sorted(multi, key=lambda i: (-multi[i], i))
    kept_multi = [i for i in order if i in kept]
    m_new = [i for i in order if i not in kept][:max(0, min(multi_cap - len(kept_multi), size - len(kept)))]
    chosen = set(kept) | set(m_new)
    need = max(0, size - len(chosen))
    byb = {b: [r for r in elig if r['batch'] == b] for b in bs}
    pools = {b: [r for r in rs if r['id'] not in chosen] for b, rs in byb.items()}
    q = _quotas(need, {b: len(rs) for b, rs in byb.items()}, {b: len(p) for b, p in pools.items()})
    picked = {}
    for b in bs:
        likely, other = _likely_split(db, pools[b])
        picked[b], _ = _draw(random.Random(f'{seed}-{b}'), likely, other, q[b])
    chosen |= {i for v in picked.values() for i in v}
    db.executemany('UPDATE leads SET sample=? WHERE id=?', [(tag, i) for i in sorted(chosen)])
    db.commit()
    per = {b: core.rows(db, 'SELECT count(*) n FROM leads WHERE batch=? AND sample=?', (b, tag))[0]['n'] for b in bs}
    return {'sample': tag, 'size': len(chosen), 'per_batch': per, 'multi_city': len(kept_multi) + len(m_new),
            'eligible': {b: len(rs) for b, rs in byb.items()}, 'kept': len(kept)}


def _attempt(db, lead, step, fn, guard, held):
    """Run fn for one lead; a raise is recorded as a failure (lead_failures) and the lead is held back
    from the rest of the step. Returns fn's result or None. Stops when the guard says so."""
    if guard is not None and not guard.can_start():
        held.add(lead['id'])
        return None
    try:
        out = fn()
    except Exception as e:  # noqa: BLE001 - one lead must not stop the batch
        core.record_failure(db, lead['id'], step, f'{type(e).__name__}: {e}')
        held.add(lead['id'])
        if guard is not None:
            guard.record(False)
        return None
    if guard is not None:
        guard.record(True)
    return out


def _search_parallel(db, leads, search_fn, workers, guard, held, post=None):
    """Run search_fn(conn, lead) for each lead in worker threads (window of `workers` in flight, guard.can_start
    checked before each submit). Each call gets its own sqlite connection (threads must not share db).
    Returns [(lead, result)] for successes, in completion order; failures are recorded and the lead held.
    post(conn, lead, result), if given, runs in the worker right after the search (network prefetch only: the
    worker connection must not be written to; the main thread stays the only writer)."""
    import sqlite3
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    path = next((r[2] for r in db.execute('PRAGMA database_list') if r[1] == 'main'), '')

    def work(lead):
        if not path:                    # in-memory db: cannot open a second connection
            res = search_fn(db, lead)
            if post is not None:
                post(db, lead, res)
            return res
        conn = sqlite3.connect(path, timeout=120)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=120000')
        try:
            res = search_fn(conn, lead)
            if post is not None:
                post(conn, lead, res)
            return res
        finally:
            conn.close()
    done_ok, pending = [], {}
    queue = list(leads)

    def collect(fs):
        for f in fs:
            lead = pending.pop(f)
            try:
                res = f.result()
            except Exception as e:  # noqa: BLE001 - one lead must not stop the batch
                core.record_failure(db, lead['id'], 'qualify', f'{type(e).__name__}: {e}')
                held.add(lead['id'])
                if guard is not None:
                    guard.record(False)
                continue
            if guard is not None:
                guard.record(True)
            done_ok.append((lead, res))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        while queue or pending:
            while queue and len(pending) < max(1, workers):
                lead = queue.pop(0)
                if guard is not None and not guard.can_start():
                    held.add(lead['id'])
                    continue
                pending[ex.submit(work, lead)] = lead
            if pending:
                collect(wait(list(pending), return_when=FIRST_COMPLETED).done)
    return done_ok


def step_qualify(db, batch, limit=None, workers=8, only=None, guard=None, retry_failed=False, crawl_workers=None,
                 sync_workers=None):
    """Qualify pass (PLAN 5.1 steps 1-6c) for leads not yet qualified. A lead that raises is recorded in
    lead_failures and stays not_started, so the next run picks it up; retry_failed runs only those.
    guard (core.Guard): budget / failure-rate stop for new leads (7 Dec 2026).
    workers = website search threads; crawl_workers = crawler threads (default workers); sync_workers = threads of the
    synchronous extraction fallback (default workers // 2)."""
    from lead_scraper import crawl, extract, search, sitelink
    crawl_workers = crawl_workers or workers
    sync_workers = sync_workers or max(1, workers // 2)
    if retry_failed:
        only = core.failed_ids(db, 'qualify') if only is None else only & core.failed_ids(db, 'qualify')
    held: set[str] = set()      # failed or not started because of the guard: nothing more happens to them
    gave = set() if retry_failed else core.gave_up_ids(db, 'qualify')
    gave_up = len(gave & {l['id'] for l in _leads(db, batch, status='not_started')})
    todo = [l for l in _leads(db, batch, status='not_started', limit=limit, skip=gave)
            if only is None or l['id'] in only]

    prefetch_dead: set[str] = set()      # URLs whose prefetch failed at network level (DNS, timeout, refused)

    def prefetch(conn, lead, results):
        # worker thread, network only: warm the HTTP cache so the main thread's fetch_urls reads from disk.
        # Same shared Fetcher as crawl_many (thread-local sessions, per-host locks, robots, net monitor).
        if not results or search.best_website(results):
            return
        try:
            f = crawl.get_fetcher(False)
            for u in [r['url'] for r in results[:4]]:
                if u:
                    res = f.fetch(u, max_bytes=crawl.MAX_PDF_BYTES if crawl.is_pdf_url(u) else crawl.MAX_HTML_BYTES)
                    if getattr(res, 'error', None) and not getattr(res, 'status', 0):     # not cached: main thread would retry it
                        prefetch_dead.add(u)
        except Exception:  # noqa: BLE001 - best effort; the main thread fetches (and records) on its own
            pass

    def find_site(lead, results):
        site = search.best_website(results)
        if site:
            db.execute('UPDATE leads SET website=? WHERE id=?', (site, lead['id']))
            db.commit()
        elif results:
            # 11 Dec 2026: URLs that just failed in the prefetch are not fetched again here (Berlin: dead domains were
            # retried sequentially on this thread, hours for a big city)
            crawl.fetch_urls(db, lead, [r['url'] for r in results[:4] if r['url'] not in prefetch_dead], kind='search')
            sitelink.link(db, batch, only_ids=[lead['id']])     # below-high result: website only if a page confirms the firm
    # step 1: find a website for leads without one (searches in parallel, results applied on this thread)
    for lead, results in _search_parallel(db, [l for l in todo if not l['website']], search.find_website,
                                          workers, guard, held, post=prefetch):
        _attempt(db, lead, 'qualify', lambda lead=lead, results=results: find_site(lead, results), None, held)
    todo = [l for l in _leads(db, batch, status='not_started', limit=limit, skip=gave)
            if (only is None or l['id'] in only) and l['id'] not in held]
    # step 2: crawl own sites
    reports = crawl.crawl_many(db, [l for l in todo if l['website']], workers=crawl_workers)
    for r in reports or []:
        if r.get('error'):                  # crawler crashed on this lead (not a dead site)
            core.record_failure(db, r['lead_id'], 'qualify', r['error'])
            held.add(r['lead_id'])
    # dead own site (DNS failure, 404/410 on the home page, parked domain): Overture's URL is stale -> search for the
    # current one. Blocked / timeout / connection error / no pages is 'unreachable', never searched or replaced.
    dead = {r['lead_id'] for r in reports or [] if r.get('dead_site') and not r.get('error')}
    replaced = 0

    to_crawl = []

    def replace_site(lead, results):
        nonlocal replaced
        site = search.best_website(results)
        if site and core.domain(site) != core.domain(lead['website']):
            db.execute('UPDATE leads SET website=? WHERE id=?', (site, lead['id']))
            db.commit()
            to_crawl.append({**lead, 'website': site})
            replaced += 1
        elif results:
            crawl.fetch_urls(db, lead, [r['url'] for r in results[:4]], kind='search')
    for lead, results in _search_parallel(db, [l for l in todo if l['id'] in dead], search.find_website,
                                          workers, guard, held, post=prefetch):
        _attempt(db, lead, 'qualify', lambda lead=lead, results=results: replace_site(lead, results), None, held)
    if to_crawl:
        for r in crawl.crawl_many(db, to_crawl, workers=crawl_workers) or []:
            if r.get('error'):
                core.record_failure(db, r['lead_id'], 'qualify', r['error'])
                held.add(r['lead_id'])
    todo = [l for l in todo if l['id'] not in held]
    # steps 3-6: extract + checks + non-target check + associations
    ids = [l['id'] for l in todo if core.rows(db, 'SELECT 1 FROM pages WHERE lead_id=? LIMIT 1', (l['id'],))]
    from lead_scraper import batchrun
    if batchrun.use_batch(len(ids)):         # Batch API: half price, results within the wait limit (8 Dec 2026)
        ext = batchrun.extract_batch(db, ids, workers=sync_workers, guard=guard)
    else:
        ext = extract.extract_many(db, ids, workers=sync_workers, guard=guard)
    bad = {r['lead_id']: r['error'] for r in ext if r.get('error')}
    for lid, err in bad.items():
        core.record_failure(db, lid, 'qualify', err)
    stopped = {r['lead_id'] for r in ext if r.get('skipped')}
    held |= set(bad) | stopped
    ids = [i for i in ids if i not in held]
    core.clear_failures(db, ids, 'qualify')
    # step 6c: code-only context signals (digital, offices, ownership; no API cost)
    from lead_scraper import broker, context
    ctx = context.run(db, ids)
    ov = context.overture_offices(db, ids)      # KPI 13 from the Germany extract; skips if it is missing
    # step 6b: broker relation; a sister management firm named on the page becomes a new lead
    brokers = [l['id'] for l in todo if l['id'] not in held
               and core.rows(db, 'SELECT broker FROM leads WHERE id=?', (l['id'],))[0]['broker']]
    brk = broker.run(db, brokers)
    # step 6d: company phones / e-mails from the stored pages (pattern matching, no API cost)
    from lead_scraper import channels
    chan = {'scanned': 0, 'errors': 0}
    for i in ids:
        try:
            channels.scan_lead(db, i, 'rule')
            chan['scanned'] += 1
        except Exception:  # noqa: BLE001 - a channel scan must not fail the lead's qualify
            chan['errors'] += 1
    # no page at all: nothing to read on the web yet; the Deep pass still searches for these
    have_ids = set(ids)
    none = [l['id'] for l in todo if l['id'] not in have_ids and l['id'] not in held]
    db.executemany("UPDATE leads SET research_status='qualify_done' WHERE id=? AND research_status='not_started'",
                   [(i,) for i in none])
    core.clear_failures(db, none, 'qualify')
    db.commit()
    out = {'qualify_candidates': len(todo), 'extracted': len(ids), 'dead_sites': len(dead),
           'dead_site_replaced': replaced, 'no_pages': len(none), 'context': ctx, 'overture_offices': ov, 'brokers': brk, 'channels': chan,
           'gave_up': gave_up,
           'failed': len(core.failed_ids(db, 'qualify') & {l['id'] for l in todo})}
    if guard is not None:
        out['guard'] = guard.report()
    from lead_scraper import noinfo
    out['no_information'] = {k: len(v) for k, v in noinfo.apply(db, batch).items()}   # PLAN 5.1 step 5b
    out['merge'] = step_merge(db, batch)       # merge point 2 of 3 (PLAN 5.1 step 6e)
    cond, bs = _batch_in(batch)
    sisters = core.rows(db, f"SELECT id FROM leads WHERE {cond} AND source='broker_sister' "
                            "AND research_status='not_started'", bs)
    if only is None and sisters and not (guard and guard.reason):   # sister firms found just now: same step
        out['broker_sisters'] = step_qualify(db, batch, None, workers, only={r['id'] for r in sisters}, guard=guard,
                                          crawl_workers=crawl_workers, sync_workers=sync_workers)
    return out


def missing_kpis(db, lead_id):
    """KPIs without a found, current fact, in search order. 4 = no building manager named,
    3 = no confirmed personal number (mobile / Durchwahl)."""
    found = {r['kpi'] for r in core.rows(db, "SELECT kpi FROM facts WHERE lead_id=? AND status='found' "
                                             "AND COALESCE(historical, 0)=0", (lead_id,))}
    if core.rows(db, "SELECT 1 FROM contacts WHERE lead_id=? AND role='building_manager' AND status='found' LIMIT 1", (lead_id,)):
        found.add(4)
    if core.rows(db, "SELECT 1 FROM contacts WHERE lead_id=? AND status='found' AND phone_type IN ('mobile','direct_dial') LIMIT 1", (lead_id,)):
        found.add(3)
    return [k for k in SEARCH_KPIS if k not in found]


DEEP_LINKS = int(os.environ.get('LS_DEEP_LINKS', 4))     # unfetched own-site links fetched in round 1
FORCED_C_KPIS = (5, 7, 8)          # lighter search for brokers (tier D) and VC/PE-owned leads (tier C) (PLAN 5.1 step 7b)


def context_missing(db, lead, round_: int = 1) -> list[int]:
    """Context KPIs that ride along in a search round that runs anyway (after the metering points;
    never a reason to search, 7 Dec 2026). Round 1: ownership and digital until found, legal events
    and offices always. Later rounds: only those still without a found fact. Sister firm for
    brokers without one."""
    found = {r['kpi'] for r in core.rows(db, "SELECT DISTINCT kpi FROM facts WHERE lead_id=? AND status='found' "
                                             "AND kpi IN (12, 13, 14, 15)", (lead['id'],))}
    if round_ == 1:
        found &= {12, 14}
    row = core.rows(db, 'SELECT broker, broker_relation FROM leads WHERE id=?', (lead['id'],))[0]
    out = [k for k in (14, 15, 13, 12) if k not in found]
    if row['broker'] and row['broker_relation'] in (None, 'broker_only'):
        out.append(16)
    return out


def forced_c(db, lead) -> str | None:
    """Light Deep round (7b). Suspect brokers (flag without clear proof, 21 Dec 2026) get it first; proven brokers
    are tier D and are not researched (None)."""
    row = core.rows(db, 'SELECT broker, broker_state FROM leads WHERE id=?', (lead['id'],))[0]
    if row['broker']:
        return None if row['broker_state'] == 'proven' else 'broker'
    for r in core.rows(db, "SELECT value_json FROM facts WHERE lead_id=? AND kpi=14 AND status='found' "
                           "AND COALESCE(historical, 0)=0", (lead['id'],)):
        if json.loads(r['value_json']).get('ownership') == 'vc_pe_owned':
            return 'vc_pe_owned'
    return None


def _deep_begin(db, lead) -> dict:
    """7a: topic crawl of the own site. Returns the lead's deep state; the caller reads st['topic'] pages."""
    from lead_scraper import crawl
    qual_ids = [r['page_id'] for r in core.rows(
        db, "SELECT page_id FROM page_reads WHERE pass='qualify' AND page_id IN "
            "(SELECT id FROM pages WHERE lead_id=?)", (lead['id'],))]
    topic = crawl.topic_crawl(db, lead)
    return {'qual_ids': qual_ids, 'topic': list(topic['page_ids']), 'miss': [],
            'new': [], 'rounds': 0, 'deep_read': set(topic['page_ids']), 'last_got': [],
            'forced': None}


def _topic_args(st) -> tuple[list[str], dict] | None:
    from lead_scraper import extract
    return (st['topic'], {'deep_mode': 'unsent', 'model': extract.DEEP_MODELS[1]}) if st['topic'] else None


def _deep_after_topic(db, lead, st) -> None:
    from lead_scraper import channels
    channels.scan_lead(db, lead['id'], 'deep_rule')       # topic pages may already show who a value belongs to
    st['miss'] = missing_kpis(db, lead['id'])
    st['forced'] = forced_c(db, lead)     # brokers (tier D), VC/PE-owned (tier C): not worth a full search, so one light round


def _deep_round(db, lead, rd, st):
    """7b: one search round (web search is always synchronous): search, fetch pages and unfetched own-site
    links. Returns None when the rounds are over, else (ids, kwargs) for the extraction of this round
    (ids may be empty). Round 1 = luna over new pages + unsent qualify blocks; later rounds = mini over the
    qualify pages in full plus all new pages (budget-split)."""
    from lead_scraper import channels, crawl, extract, search
    todo = missing_kpis(db, lead['id'])
    forced = st['forced']
    if forced:
        todo = [k for k in todo if k in FORCED_C_KPIS]
    chan = '' if forced else channels.gap_hint(db, lead['id'])   # unclear phone/e-mail: may trigger round 1
    if rd['round'] > 1 and not st['last_got']:
        chan = ''                                 # rounds 2-3 only when the round before brought pages
    if not todo and not chan:
        return None
    if rd['round'] == 3 and not st['last_got']:   # round 3 only when round 2 brought new pages
        return None
    if forced and rd['round'] > 1:
        return None
    ctx_k = context_missing(db, lead, rd['round'])        # extras ride along, never trigger
    todo = todo + ([k for k in ctx_k if k in (14, 16)] if forced else ctx_k)
    urls = search.gap_urls(db, lead, todo + ([search.CHANNEL_KPI] if chan else []), max_urls=rd['max_urls'],
                           round_=rd['round'], model=rd['model'], step=rd['step'],
                           channel_hint=chan or None)
    urls = [u['url'] if isinstance(u, dict) else u for u in urls]
    st['rounds'] += 1
    # A page the lead already has (any spelling: trailing slash, www., index page) is not fetched
    # again. Read in this deep pass already -> skipped; read only in qualify (shared budget, maybe
    # cut) -> re-read here on its own budget. 7 Dec 2026: a team page came back with a slash.
    have = {crawl._url_key(crawl.normalize_url(r['url'])): r['id']
            for r in core.rows(db, 'SELECT id, url FROM pages WHERE lead_id=?', (lead['id'],))}
    fresh, reuse = [], []
    for u in filter(None, urls):
        pid = have.get(crawl._url_key(crawl.normalize_url(crawl._with_scheme(u))))
        if pid is None:
            fresh.append(u)
        elif pid not in st['deep_read'] and pid not in reuse:
            reuse.append(pid)
    got = st['last_got'] = list(reuse)
    if rd['round'] == 1 and not forced:
        # own-site links the qualify crawl saw but did not fetch (page limit): the best few
        added = 0
        for l in crawl.unfetched_links(db, lead['id']):
            if added >= DEEP_LINKS:
                break
            if crawl.topic_score(l['url'], l['anchor'] or '')[0] > 0 and l['url'] not in fresh:
                fresh.append(l['url'])
                added += 1
                db.execute('UPDATE site_links SET fetched=1 WHERE lead_id=? AND url=?', (lead['id'], l['url']))
        db.commit()
    if fresh:
        before = set(have.values())
        crawl.fetch_urls(db, lead, fresh, kind='search')
        got += [r['id'] for r in core.rows(db, 'SELECT id FROM pages WHERE lead_id=?', (lead['id'],))
                if r['id'] not in before]
    st['got'] = got
    if rd['round'] == 1:
        # luna: new pages + the parts of the qualify pages qualify did not send
        ids = got + [i for i in st['qual_ids'] if i not in got]
        return ids, {'deep_mode': 'unsent', 'model': extract.DEEP_MODELS[1]}
    # mini: qualify pages in full (cleaned), topic pages, earlier rounds' pages and the new ones
    ids = list(dict.fromkeys(got + st['new'] + st['topic'] + st['qual_ids']))
    return ids, {'deep_mode': 'full', 'model': extract.DEEP_MODELS.get(rd['round'], extract.DEEP_MODELS[2]),
                 'budget_split': True}


def _deep_round_done(db, lead, st, ids) -> None:
    from lead_scraper import channels
    if st['got']:
        st['new'] += st['got']
        st['deep_read'].update(st['got'])
    if ids:
        channels.scan_lead(db, lead['id'], 'deep_rule')    # new pages may show who a value belongs to


def _deep_finish(db, lead, st) -> dict:
    """7c + 6c/6d: LinkedIn, context signals, channel confirmation, status deep_done."""
    from lead_scraper import channels, linkedin
    # 7c. LinkedIn: public links (own pages, search traces) for every contact, then explicit search
    # for senior people (CEO/owner/Vorstand/head of department) still without one
    pub = linkedin.match_public(db, lead)
    li = linkedin.run(db, [(lead, c) for c in linkedin.senior_contacts(db, lead['id'])])
    from lead_scraper import broker, context
    # Lock order is always core.write_lock first, then the SQLite write lock. No write transaction may stay
    # open when scan_lead (which takes write_lock) runs, or two threads wait on each other ("database is locked").
    with core.write_lock:
        context.run_lead(db, lead['id'], commit=True)    # 6c again: topic and search pages are new
    # 6d final: over all pages, now channels whose owner is established are confirmed (office = company,
    # direct/mobile = a contact); only here do lead/contact fields get filled and staff contacts created
    channels.scan_lead(db, lead['id'], 'deep_rule', confirm=True)
    with core.write_lock:
        db.execute("UPDATE leads SET research_status='deep_done' WHERE id=?", (lead['id'],))
        db.commit()
    return {'id': lead['id'], 'missing': st['miss'], 'forced_c': st['forced'], 'topic_pages': len(st['topic']),
            'new_pages': len(st['new']), 'search_rounds': st['rounds'],
            'linkedin_found': li['found'], 'linkedin_public': pub,
            'channels_confirmed': len(core.rows(db, "SELECT 1 FROM channels WHERE lead_id=? AND status='confirmed'", (lead['id'],))),
            'channels_unresolved': len(core.rows(db, "SELECT 1 FROM channels WHERE lead_id=? AND status='pending'", (lead['id'],)))}


def deep_lead(lead):
    """Deep pass for one lead, on its own connection (safe in a worker thread). Synchronous: every
    extraction is a direct call (deep_staged does the same steps for many leads through the Batch API)."""
    from lead_scraper import extract, search
    db = core.connect()
    try:
        st = _deep_begin(db, lead)
        args = _topic_args(st)
        if args:
            extract.extract_lead_deep(db, lead['id'], args[0], **args[1])
        _deep_after_topic(db, lead, st)
        for rd in search.GAP_ROUNDS:
            res = _deep_round(db, lead, rd, st)
            if res is None:
                break
            ids, kw = res
            if ids:
                extract.extract_lead_deep(db, lead['id'], ids, **kw)
            _deep_round_done(db, lead, st, ids)
        return _deep_finish(db, lead, st)
    except Exception as e:  # noqa: BLE001 - one lead must not stop the batch; it stays qualify_done
        return {'id': lead['id'], 'error': f'{type(e).__name__}: {e}'}
    finally:
        db.close()


def _deep_parallel(db, leads, fn, workers):
    """fn(conn, lead) per lead in threads, each with its own connection. [(lead, result | Exception)]."""
    from lead_scraper import batchrun
    return batchrun._sync_pool(db, leads, fn, workers)


DEEP_STAGES = ('topic', 'round1', 'round2', 'round3', 'finish')
_DP_DDL = """CREATE TABLE IF NOT EXISTS deep_progress (
  lead_id TEXT NOT NULL, run_key TEXT, stage TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'done',
  updated_at TEXT, state_json TEXT, PRIMARY KEY (lead_id, stage))"""


def _dp_ensure(db) -> None:
    with core.write_lock:
        db.execute(_DP_DDL)
        db.commit()


def _st_dump(st: dict) -> str:
    return json.dumps(st, ensure_ascii=False, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o))


def _st_load(text: str) -> dict:
    st = json.loads(text)
    st['deep_read'] = set(st.get('deep_read') or [])
    return st


def _dp_mark(db, run_key: str, rows_) -> None:
    """Record 'stage done' (with the lead's deep state) for [(lead_id, stage, st)]. Caller holds no write transaction."""
    now = core.now()
    with core.write_lock:
        db.executemany("INSERT INTO deep_progress(lead_id,run_key,stage,status,updated_at,state_json) VALUES(?,?,?,'done',?,?) "
                       "ON CONFLICT(lead_id,stage) DO UPDATE SET run_key=excluded.run_key, status='done', "
                       "updated_at=excluded.updated_at, state_json=excluded.state_json",
                       [(lid, run_key, stage, now, _st_dump(st)) for lid, stage, st in rows_])
        db.commit()


def _dp_clear(db, lead_ids) -> None:
    lead_ids = list(lead_ids)
    with core.write_lock:
        for i in range(0, len(lead_ids), 500):
            ch = lead_ids[i:i + 500]
            db.execute(f"DELETE FROM deep_progress WHERE lead_id IN ({','.join('?' * len(ch))})", ch)
        db.commit()


def _dp_load(db, lead_ids) -> dict[str, dict[str, tuple[str, str]]]:
    """{lead_id: {stage: (run_key, state_json)}} for the stages done."""
    out: dict[str, dict] = {}
    lead_ids = list(lead_ids)
    for i in range(0, len(lead_ids), 500):
        ch = lead_ids[i:i + 500]
        for r in db.execute(f"SELECT lead_id, stage, run_key, state_json FROM deep_progress WHERE status='done' "
                            f"AND lead_id IN ({','.join('?' * len(ch))})", ch):
            out.setdefault(r[0], {})[r[1]] = (r[2], r[3])
    return out


def deep_staged(db, todo, workers=8, guard=None, client=None, batch_kw=None, today=None, restart=False,
                sync_workers=None) -> tuple[list[dict], dict]:
    """Deep pass for many leads in stages, every extraction through the Batch API (web search stays
    synchronous): topic crawl (all leads) -> batch -> round 1 search + fetch -> batch -> round 2 -> batch ->
    per-lead LinkedIn / context / channels / status. Same steps as deep_lead, in the same order per lead.
    The guard is checked before every stage; leads not reached are skipped (they stay qualify_done).

    Checkpoints (M10, 10 Dec 2026): table deep_progress records per lead which stages are done (with the lead's
    deep state). A rerun skips done stages per lead and resumes at the first unfinished one; a stage whose batch
    was already sent is picked up by batchrun (same run_key -> same file stem), not sent again. A lead is
    deep_done as soon as its own finish stage is done. A lead that already finished (rerun) or restart=True
    starts again from the topic crawl. Returns (results like deep_lead, {stage: seconds})."""
    import collections
    import hashlib
    import time
    from lead_scraper import batchrun, search
    batch_kw = batch_kw or {}
    _dp_ensure(db)
    ids_all = [l['id'] for l in todo]
    prog = _dp_load(db, ids_all)
    reset = [i for i, p in prog.items() if restart or 'finish' in p]
    if reset:
        _dp_clear(db, reset)
        for i in reset:
            prog.pop(i, None)
    keys = collections.Counter(v[0] for p in prog.values() for v in p.values() if v[0])
    key = keys.most_common(1)[0][0] if keys else hashlib.sha1(','.join(sorted(ids_all)).encode()).hexdigest()[:12]
    results: dict[str, dict] = {}
    secs: dict[str, float] = {}
    alive = list(todo)
    st: dict[str, dict] = {}
    for lid, p in prog.items():          # resume: the state after the latest stage done
        last = max(p, key=DEEP_STAGES.index)
        st[lid] = _st_load(p[last][1])
    resumed = {lid: [s for s in DEEP_STAGES if s in p] for lid, p in prog.items()}
    if resumed:
        secs['resumed_leads'] = len(resumed)

    def drop(lead, err):
        results[lead['id']] = {'id': lead['id'], 'error': err}
        if guard is not None:
            guard.record(False)

    def keep(pairs):
        ok = []
        for lead, r in pairs:
            if isinstance(r, Exception):
                drop(lead, f'{type(r).__name__}: {r}')
                if lead in alive:
                    alive.remove(lead)
            else:
                ok.append((lead, r))
        return ok

    def stopped():
        if guard is not None and not guard.can_start():
            for l in alive:
                results.setdefault(l['id'], {'id': l['id'], 'skipped': guard.reason})
            alive.clear()
            return True
        return False

    def extract_jobs(stage, jobs):
        if not jobs:
            return
        t = time.monotonic()
        r = batchrun.extract_stage(db, jobs, stage, key, client=client, workers=sync_workers or max(1, workers // 2),
                                   today=today, **batch_kw)
        secs[stage] = round(time.monotonic() - t, 1)
        secs[f'{stage}_requests'] = r['requests']
        secs[f'{stage}_sync_fallback'] = r['sync']
        for lid, err in r['errors'].items():
            lead = next((l for l in alive if l['id'] == lid), None)
            if lead:
                alive.remove(lead)
                drop(lead, f'extract {stage}: {err}')

    def mark(stage, leads):
        _dp_mark(db, key, [(l['id'], stage, st[l['id']]) for l in leads if l in alive and l['id'] in st])

    need = [l for l in alive if 'topic' not in prog.get(l['id'], {})]
    if need and not stopped():
        t = time.monotonic()
        for lead, r in keep(_deep_parallel(db, need, _deep_begin, workers)):
            st[lead['id']] = r
        secs['topic_crawl'] = round(time.monotonic() - t, 1)
        extract_jobs('topic', [{'lead_id': l['id'], 'ids': a[0], 'kw': a[1]} for l in need if l in alive
                               if (a := _topic_args(st[l['id']]))])
        for lead, _ in keep(_deep_parallel(db, [l for l in need if l in alive],
                                           lambda c, l: _deep_after_topic(c, l, st[l['id']]), workers)):
            pass
        mark('topic', need)
    searching = [l for l in alive if l['id'] in st and not st[l['id']].get('over')]
    for rd in search.GAP_ROUNDS:
        if not searching or stopped():
            break
        step = f"round{rd['round']}"
        cur = [l for l in searching if step not in prog.get(l['id'], {})]
        if cur:
            t = time.monotonic()
            outs = keep(_deep_parallel(db, cur, lambda c, l, rd=rd: _deep_round(c, l, rd, st[l['id']]), workers))
            secs[f'{step}_search'] = round(time.monotonic() - t, 1)
            for l, r in outs:
                if r is None:
                    st[l['id']]['over'] = True
            args = {l['id']: r for l, r in outs if r is not None}
            extract_jobs(step, [{'lead_id': l['id'], 'ids': args[l['id']][0], 'kw': args[l['id']][1]}
                                for l, r in outs if r is not None and l in alive and args[l['id']][0]])
            active = [l for l, r in outs if r is not None and l in alive]
            for lead, _ in keep(_deep_parallel(db, active, lambda c, l: _deep_round_done(c, l, st[l['id']], args[l['id']][0]),
                                               workers)):
                pass
            mark(step, [l for l, _ in outs])
        searching = [l for l in searching if l in alive and not st[l['id']].get('over')]
    todo_fin = [l for l in alive if l['id'] in st]
    if todo_fin and not stopped():
        t = time.monotonic()

        def fin(c, l):
            r = _deep_finish(c, l, st[l['id']])          # sets deep_done for this lead right away
            core.clear_failures(c, [l['id']], 'deep')
            _dp_mark(c, key, [(l['id'], 'finish', st[l['id']])])
            return r
        for lead, r in keep(_deep_parallel(db, todo_fin, fin, max(1, workers // 2))):   # same width as the sync path: SQLite writers
            results[lead['id']] = r
            if guard is not None:
                guard.record(True)
        secs['finish'] = round(time.monotonic() - t, 1)
    return [results.get(l['id'], {'id': l['id'], 'skipped': 'not reached'}) for l in todo], secs


def _deep_guarded(lead, guard):
    """deep_lead behind the guard: a lead not yet started when it trips is skipped, not failed."""
    if guard is not None and not guard.can_start():
        return {'id': lead['id'], 'skipped': guard.reason}
    r = deep_lead(lead)
    if guard is not None:
        guard.record('error' not in r)
    return r


def _deep_unfinished(db, batch, skip=None) -> list[dict]:
    """Leads with checkpoints (deep_progress) but no finished 'finish' stage. extract.apply already sets deep_done after
    the first Deep extraction, so after a crash these leads look done: they are taken into the pool again (M10)."""
    _dp_ensure(db)
    ids = {r[0] for r in db.execute("SELECT DISTINCT lead_id FROM deep_progress WHERE lead_id NOT IN "
                                    "(SELECT lead_id FROM deep_progress WHERE stage='finish' AND status='done')")}
    return [l for l in _leads(db, batch, status='deep_done', skip=skip) if l['id'] in ids]


def deep_pool(db, batch, limit=None, order=None, rerun=False, skip=None):
    """Leads for the deep pass. Default: qualify_done in id order. order='priority' (8 Dec 2026): current
    tier A, B, C (tier D is never researched); within a tier Fit desc, Access desc, id. rerun adds deep_done leads (full rerun).
    A lead without a scores row is analysed in memory (nothing written) and ranked by that result."""
    if order not in (None, 'priority'):
        raise ValueError(f'unknown deep order {order!r}')
    stored_tier = {r['lead_id']: r['tier'] for r in core.rows(db, 'SELECT lead_id, tier FROM scores')}
    # a suspect broker (21 Dec 2026) with stored tier D: the stored tier is stale (scored with the flag), so the fresh
    # in-memory tier decides (nothing written); a proven broker stays out
    suspects = {r['id'] for r in core.rows(db, "SELECT id FROM leads WHERE broker IS NOT NULL AND broker != '' "
                                               "AND COALESCE(broker_state, '') != 'proven'")}
    # a linked sister of a broker (21 Dec 2026, sister rule): stored D non_manager is stale when it has own-page evidence,
    # so it is judged by its fresh in-memory tier as well (suspects set doubles as "fresh tier decides")
    suspects |= {r['id'] for r in core.rows(db, "SELECT id FROM leads WHERE broker_link LIKE '%\"broker_of\"%'")}
    fresh: dict[str, dict] = {}

    def fresh_of(lid):
        if lid not in fresh:
            from lead_scraper import score
            an = score.analyse(db, lid)
            fresh[lid] = {'tier': an['tier'], 'fit': an['fit'], 'access': an['access']}
        return fresh[lid]

    def tier_of(lid):
        t = stored_tier.get(lid)
        return fresh_of(lid)['tier'] if t == 'D' and lid in suspects else t
    if order is None and not rerun:          # tier D needs no Deep research (8 Dec 2026): skipped when scored D
        pool = [l for l in _leads(db, batch, status='qualify_done', skip=skip) + _deep_unfinished(db, batch, skip)
                if tier_of(l['id']) != 'D']
        return pool[:int(limit)] if limit else pool
    pool = _leads(db, batch, status='qualify_done', skip=skip)
    if rerun:
        pool += _leads(db, batch, status='deep_done', skip=skip)
    else:
        pool += _deep_unfinished(db, batch, skip)
    if order == 'priority':
        from lead_scraper import score
        stored = {r['lead_id']: r for r in core.rows(db, 'SELECT lead_id, tier, fit, access FROM scores')}

        def key(l):
            sc = stored.get(l['id'])
            if not sc or sc['tier'] is None or (sc['tier'] == 'D' and l['id'] in suspects):
                sc = fresh_of(l['id'])
            return (score.TIER_ORDER.get(sc['tier'], 9), -(sc['fit'] or 0), -(sc['access'] or 0), l['id'])
        pool.sort(key=key)
        pool = [l for l in pool if key(l)[0] != score.TIER_ORDER['D']]      # tier D: no Deep research
    else:
        pool = [l for l in pool if tier_of(l['id']) != 'D']
        pool.sort(key=lambda l: l['id'])
    return pool[:int(limit)] if limit else pool


def step_merge(db, batch, dry_run=False):
    """Merge (PLAN 5.1 step 6e; code only, idempotent): same register number + court, or same domain + address / managing
    director -> one lead survives; group links (KPI 14) and a review list for the rest. Logged to data/reports/merge.log."""
    from lead_scraper import merge
    r = merge.run(db, batch, dry_run=dry_run)
    return {'counts': r['counts'], 'by_rule': r['by_rule'], 'merged': len(r['applied']), 'new_group_links': r['new_groups'],
            'review_added': r['review_added'],
            **({'proposed': [{k: m[k] for k in ('loser', 'survivor', 'rule', 'key')} for m in r['merges']]} if dry_run else {})}


def step_deep(db, batch, limit=None, workers=8, guard=None, retry_failed=False, order=None, rerun=False,
              sync_workers=None):
    """Deep pass (PLAN 5.1 step 7) for qualified, non-excluded leads, in batch order. Errors are recorded
    in lead_failures (lead stays qualify_done, retried next run; retry_failed = only those)."""
    step_merge(db, batch)                  # merge point 2 of 3: duplicates are not deep-researched twice
    from concurrent.futures import ThreadPoolExecutor
    gave = set() if retry_failed else core.gave_up_ids(db, 'deep')
    gave_up = len(gave & {l['id'] for l in deep_pool(db, batch, order=order, rerun=rerun)})
    todo = deep_pool(db, batch, limit=None if retry_failed else limit, order=order, rerun=rerun, skip=gave)
    if retry_failed:
        failed = core.failed_ids(db, 'deep')
        todo = [l for l in todo if l['id'] in failed][:limit or None]
    from lead_scraper import batchrun
    stages = None
    if batchrun.use_batch(len(todo)):          # every extraction through the Batch API (8 Dec 2026)
        res, stages = deep_staged(db, todo, workers=workers, guard=guard, sync_workers=sync_workers)
    else:
        with ThreadPoolExecutor(max(1, workers // 2)) as ex:
            res = list(ex.map(lambda l: _deep_guarded(l, guard), todo))
    errors = [r for r in res if 'error' in r]
    for r in errors:
        core.record_failure(db, r['id'], 'deep', r['error'])
    core.clear_failures(db, [r['id'] for r in res if 'error' not in r and 'skipped' not in r], 'deep')
    done = [r for r in res if 'error' not in r and 'skipped' not in r]
    out = {'deep_done': len(done), 'failed': len(errors), 'gave_up': gave_up, 'errors': errors[:10],
           'with_topic_pages': sum(1 for r in res if r.get('topic_pages')),
           'with_new_pages': sum(1 for r in res if r.get('new_pages'))}
    if stages is not None:
        out['stages_seconds'] = stages
    out['brokers'] = broker_after_deep(db, [r['id'] for r in done])
    if guard is not None:
        out['guard'] = guard.report()
    if todo:                                             # all leads of the run have channels now: shared-number rule
        from lead_scraper import phone_repair
        out['phone_guard'] = phone_repair.safety_net(db, batch)
        out['site'] = step_site(db, batch)               # own-site pages stored by Deep -> website write-back
    return out


def broker_after_deep(db, ids) -> dict:
    """Step 6b again after Deep (21 Dec 2026): the website check can set the broker flag in the Deep pass, and Deep adds
    facts that change the state (a segment found makes a proven broker a suspect). Relation and state for every flagged
    lead of the run, then a rescore of those leads (the tier depends on the state)."""
    from lead_scraper import broker, score
    ids = [r['id'] for i in ids for r in core.rows(db, "SELECT id FROM leads WHERE id=? AND broker IS NOT NULL AND broker != ''", (i,))]
    if not ids:
        return {'brokers': 0}
    res = broker.run(db, ids)
    for i in ids:
        score.score_lead(db, i, commit=False)
    db.commit()
    return res


def step_site(db, batch, dry_run=False, workers=4):
    """Website write-back + points-to-another-lead (PLAN 5.1 step 1, 10 Dec 2026) for leads of the batch that have
    own-site pages but no website: stores the confirmed website, merges branch offices into their head office, lists
    possible duplicates (data/reports/duplicate-review.json), then crawls the new sites and scans their channels
    (no model call). Dry run: plan only."""
    from lead_scraper import sitelink
    res = _each(lambda b: sitelink.link(db, b, dry_run=dry_run), batch)
    parts = [res] if len(_batches(batch)) == 1 else list(res.values())
    summary = {'link': sum(len(r['plan']['link']) for r in parts), 'branch': sum(len(r['plan']['branch']) for r in parts),
               'duplicate': sum(len(r['plan']['duplicate']) for r in parts)}
    if not dry_run:
        linked = [i for r in parts for i in r['linked']]
        summary['recrawl'] = sitelink.recrawl(db, linked, workers=workers)
    return summary


def estimate_cost(db, batch, step, limit=None, retry_failed=False, order=None, rerun=False):
    """Dry run for qualify / deep: leads x measured average cost per lead (constants in core)."""
    if step == 'deep':
        n = len(deep_pool(db, batch, limit=limit, order=order, rerun=rerun))
        from lead_scraper import batchrun
        per = core.DEEP_USD - (core.DEEP_EXTRACT_USD * (1 - core.BATCH_FACTOR) if batchrun.use_batch(n) else 0)
        return {'step': step, 'leads': n, 'usd_per_lead': round(per, 4), 'estimate_usd': round(n * per, 2),
                'batch': batchrun.use_batch(n)}
    todo = _leads(db, batch, status='not_started', limit=limit)
    if retry_failed:
        todo = [l for l in todo if l['id'] in core.failed_ids(db, 'qualify')]
    no_site = sum(1 for l in todo if not l['website'])
    from lead_scraper import batchrun
    per = core.QUALIFY_EXTRACT_USD * (core.BATCH_FACTOR if batchrun.use_batch(len(todo)) else 1)
    usd = len(todo) * per + no_site * core.FIND_WEBSITE_USD   # dead sites not counted
    return {'step': step, 'leads': len(todo), 'without_website': no_site,
            'usd_per_lead': per, 'usd_per_website_search': core.FIND_WEBSITE_USD,
            'estimate_usd': round(usd, 2)}


def step_cache(db, prune_kind=None, days=None, apply=False, compress=False, prune_size=False):
    """Size report of data/ and data/cache; optional prune of one cache kind (dry run unless --apply).
    compress: one-off gzip of the http page cache in place. prune_size: oldest http files out until under
    LS_CACHE_MAX_GB (only the http page cache; search/serper/places/osm/directories are kept)."""
    from lead_scraper import crawl
    out = {}
    if compress:
        out['compress'] = crawl.compress_cache()
    if prune_size:
        out['prune_size'] = crawl.prune_cache_size()
    out.update(core.cache_report())
    if prune_kind:
        out['prune'] = core.prune_cache(prune_kind, days or 90, apply)
    return out


def step_linkedin(db, batch, tiers=None, n=40):
    """Backfill: LinkedIn URLs for senior people of leads researched before the deep pass did it
    (PLAN 5.1 step 7c). With --tiers: only the leads of that sales view."""
    from lead_scraper import linkedin
    ids = _ids(db, batch)
    lead_ids = top_tier_leads(db, batch, ids, tiers, n) if tiers else (ids or [l['id'] for l in _leads(db, batch)])
    pairs, public = [], 0
    for lid in lead_ids:
        lead = core.rows(db, 'SELECT * FROM leads WHERE id=?', (lid,))[0]
        public += linkedin.match_public(db, lead)
        pairs += [(lead, c) for c in linkedin.senior_contacts(db, lid)]
    return {'leads': len(lead_ids), 'public_links': public, 'senior_contacts': len(pairs), **linkedin.run(db, pairs)}


def step_context(db, batch):
    """Backfill the code-only context KPIs 12-14 (PLAN 5.1 step 6c) for researched leads."""
    from lead_scraper import context
    ids = [r['id'] for r in core.rows(db, "SELECT id FROM leads WHERE batch=? AND research_status != 'not_started' "
                                          "AND excluded IS NULL" + (' AND sample=?' if SAMPLE else ''),
                                      (batch, SAMPLE) if SAMPLE else (batch,))]
    out = context.run(db, ids)
    out['overture_offices'] = context.overture_offices(db, ids)
    return out


def _batch_lead_ids(db, batch) -> list[str]:
    bs = [b for b in str(batch).split(',') if b]
    return [r[0] for r in db.execute(f"SELECT id FROM leads WHERE batch IN ({','.join('?' * len(bs))})", bs)]


def step_guard(db, batch, rescan=False):
    """Safety net before scoring / export (PLAN 5.1 step 8a): the idempotent code-only repairs, so a writer that
    missed the gate still gets cleaned. Phones: normalise / drop impossible values, third-party labels, numbers shared by
    >= 3 unrelated leads (SQL only; rescan=True also re-reads the pages, ~0.2 s per lead). Roles: Impressum labels,
    qualifications, non-target departments, titles printed below the name. Changes are logged to
    data/reports/guard.log; the counts are returned."""
    from lead_scraper import noinfo, phone_repair, roles
    ph = phone_repair.safety_net(db, batch, rescan=rescan)
    lines: list[str] = []
    ro = roles.repair(db, dry_run=False, log=lines.append)
    if lines:
        out = core.reports_dir(db) / 'guard.log'
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open('a') as f:
            f.write(f"# {core.now()} roles.repair batch={batch}\n" + '\n'.join(lines) + '\n')
    roles.dedupe_contacts(db, _batch_lead_ids(db, batch))       # one contacts row per person (16 Dec 2026)
    ni = noinfo.apply(db, batch)              # PLAN 5.1 step 5b: no website, phone or e-mail -> Excluded (or back in)
    from lead_scraper import merge
    if os.environ.get('LS_GUARD_MERGE', '1') == '0':
        # 11 Dec 2026: group_links compares every Impressum parent name with every lead (21 min per city at 40k leads)
        # and merged 4 leads in 7 batches; discovery dedup and the final cross-batch merge pass still run
        mg = {'applied': [], 'new_groups': 0, 'review_added': 0}
        merged = 'skipped (LS_GUARD_MERGE=0)'
    else:
        mg = merge.run(db, batch)             # PLAN 6e, merge point 3 of 3
        merged = len(mg['applied'])
    return {'merge': {'merged': merged, 'new_group_links': mg['new_groups'], 'review_added': mg['review_added']}, 'no_information': {k: len(v) for k, v in ni.items()}, 'phones': ph, 'roles': {k: (len(v) if isinstance(v, set) else v) for k, v in ro.items() if k != 'changes'}}


def step_guard_batch(db, batches, rescan=False):
    """step_guard for the several towns of one batch step (runplan guard1 / guard2), with the same end state as
    `{b: step_guard(db, b) for b in batches}` but the whole-DB work done once, not once per town:
      * phone_repair.shared_numbers read ALL leads / pages / phone channels per call: one SharedIndex is built once and
        refreshed for each town's own leads (the towns still run one after the other in the old order, because a town's
        relabelled numbers can lower another town's shared count below 3, so the order is part of the result);
      * roles.repair works on the whole DB and converges: it is repeated until a pass changes nothing (at most once per
        town, as the loop would); the passes after that are no-ops with identical results, so they are not run but their
        report is reused. It reads leads' name / city, contacts' role fields and page blocks only; phone_repair writes
        main_phone / channels / contacts.phone and noinfo leads.excluded, none of which it reads, so its position
        relative to them does not matter;
      * noinfo.apply(b) looks only at the leads of b (own website / phone / e-mail / channels / contacts / pages) and phone
        repair of another town changes only that town's leads, so one call over all towns equals the per-town calls
        (the excluded / lifted ids are split per town again).
    With the merge pass on (LS_GUARD_MERGE not 0) merge.run of town A can change what town B's repair sees, so that
    setting keeps the exact per-town loop. Returns {town: report} like step_guard (a single town: its report)."""
    from lead_scraper import noinfo, phone_repair, roles
    batches = list(batches)
    if len(batches) <= 1 or os.environ.get('LS_GUARD_MERGE', '1') != '0':
        out = {b: step_guard(db, b, rescan=rescan) for b in batches}
        return out[batches[0]] if len(out) == 1 else out
    joined = ','.join(batches)
    index = phone_repair.SharedIndex(db)
    ph = {b: phone_repair.safety_net(db, b, rescan=rescan, index=index) for b in batches}
    lines: list[str] = []
    roles_reps: list[dict] = []
    for _ in batches:                      # the per-town loop calls it once per town; a pass without a change is a fixpoint
        ro = roles.repair(db, dry_run=False, log=lines.append)
        roles_reps.append({k: (len(v) if isinstance(v, set) else v) for k, v in ro.items() if k != 'changes'})
        if not ro['contacts']:
            break
    roles_reps += [roles_reps[-1]] * (len(batches) - len(roles_reps))      # every later pass would be the same no-op
    if lines:
        out_f = core.reports_dir(db) / 'guard.log'
        out_f.parent.mkdir(parents=True, exist_ok=True)
        with out_f.open('a') as f:
            f.write(f"# {core.now()} roles.repair batch={joined}\n" + '\n'.join(lines) + '\n')
    roles.dedupe_contacts(db, _batch_lead_ids(db, joined))
    ni = noinfo.apply(db, joined)
    by_batch: dict = {}
    for key in ('excluded', 'lifted'):
        ids = ni[key]
        for n in range(0, len(ids), 400):
            part = ids[n:n + 400]
            for r in core.rows(db, f"SELECT id, batch FROM leads WHERE id IN ({','.join('?' * len(part))})", part):
                by_batch.setdefault(r['batch'], {'excluded': [], 'lifted': []})[key].append(r['id'])
    out = {}
    for n, b in enumerate(batches):
        nb = by_batch.get(b, {'excluded': [], 'lifted': []})
        out[b] = {'merge': {'merged': 'skipped (LS_GUARD_MERGE=0)', 'new_group_links': 0, 'review_added': 0},
                  'no_information': {k: len(v) for k, v in nb.items()}, 'phones': ph[b], 'roles': roles_reps[n]}
    return out


def _audit_indexed(db, batch, index):
    """step_audit with a shared phone index brought up to date for this town (its leads' phones / channels may have
    changed since the index was built); the index then equals a fresh shared_numbers(db) scan."""
    if index is not None:
        index.refresh(db, [r['id'] for r in core.rows(db, 'SELECT id FROM leads WHERE batch=?', (batch,))])
    return step_audit(db, batch, index=index)


def step_audit(db, batch, index=None):
    """Audit gate (lead_scraper.audit): one summary line; hard findings are printed loudly and make main() exit 2."""
    global AUDIT_HARD
    from lead_scraper import audit
    res = audit.run_audit(db, batch, lead_ids=_ids(db, batch), tag=_tag(batch), index=index)
    print(res['summary'], file=sys.stderr)
    if res['hard']:
        AUDIT_HARD += res['hard']
        print(f"!!! AUDIT FAILED: {res['hard']} hard findings (phones / shared numbers / contact role labels), see {res['report']}",
              file=sys.stderr)
    return {'counts': res['counts'], 'hard': res['hard'], 'report': res['report']}


def step_score(db, batch, guard=True, index=None):
    """guard=False: the caller already ran the repairs (runplan ad_score: step_guard_batch once per batch step);
    the result's 'guard' is then None.
    index: a phone_repair.SharedIndex for the audit; refreshed here for the town's leads before the audit."""
    from lead_scraper import emailguess, score
    guard = step_guard(db, batch) if guard else None     # repairs first: Fit / Access / best contact see clean data
    r = score.score_all(db, batch=batch, sample=SAMPLE)  # writes Fit, Access, tier, gaps and call notes
    # step 8b: guessed e-mail for the best contact per type, after Access is known (never part of it)
    guesses = 0
    for row in core.rows(db, 'SELECT s.lead_id, s.access_by_type FROM scores s JOIN leads l ON l.id=s.lead_id '
                             'WHERE l.batch=? AND l.excluded IS NULL' + (' AND l.sample=?' if SAMPLE else ''),
                         (batch, SAMPLE) if SAMPLE else (batch,)):
        guesses += len(emailguess.run_lead(db, row['lead_id'], json.loads(row['access_by_type'] or '{}'), commit=False))
    db.commit()
    return {**r, 'email_guesses': guesses, 'guard': guard, 'audit': _audit_indexed(db, batch, index)}


def step_reviews(db, batch, max_requests, dry_run=False):
    """Google reviews (PLAN 5.1 step 8, KPI 9) for researched leads that can reach tier A/B (a segment
    was found), before scoring. Hard request cap; --dry-run counts what would be sent."""
    from lead_scraper import reviews
    ids = set(_ids(db, batch) or [l['id'] for l in _leads(db, batch)])
    rows_ = core.rows(db, """SELECT DISTINCT l.* FROM leads l JOIN facts f ON f.lead_id=l.id AND f.kpi=2
                             AND f.status='found' AND COALESCE(f.historical,0)=0
                             WHERE l.batch=? AND l.excluded IS NULL AND l.research_status='deep_done'
                             ORDER BY l.id""", (batch,))
    leads = [r for r in rows_ if r['id'] in ids]
    return reviews.fetch_reviews(db, leads, max_requests=max_requests, dry_run=dry_run)


def _ids(db, batch):
    return [l['id'] for l in _leads(db, batch)] if SAMPLE else None


def top_tier_leads(db, batch, ids, tiers, n):
    """Leads of the given tiers only, best first (tier order, then Fit, Access), at most n.
    monday is not part of the pipeline: lead_scraper.crm matches, filters and merges separately."""
    from lead_scraper import export
    pick = []
    for lid in ids if ids is not None else [l['id'] for l in _leads(db, batch)]:
        an = export._view(db, lid, None)
        if an['score']['tier'] in tiers:
            pick.append((tiers.index(an['score']['tier']), -(an['score']['fit'] or 0),
                         -(an['score']['access'] or 0), lid))
    # one row per company: Overture has several records per company (branches, old sites), which
    # discovery dedup can miss when the website field differs or is empty
    import re
    from lead_scraper.discovery import fold, registrable
    out, seen = [], set()
    for *_, lid in sorted(pick):
        lead = core.rows(db, 'SELECT name, website FROM leads WHERE id=?', (lid,))[0]
        keys = {registrable(lead['website'] or export.site_guess(db, lid)) or lid,
                'name:' + re.sub(r'[^a-z]', '', fold(lead['name']).replace(' eg', ''))}
        if keys & seen:
            continue
        seen |= keys
        out.append(lid)
        if len(out) >= n:
            break
    return out


def step_channels(db, batch, dry_run=False):
    """Company/personal phones and e-mails from stored pages (rules only, no API cost)."""
    from lead_scraper import channels
    res = channels.run(db, _leads(db, batch), dry_run=dry_run)
    if not dry_run:                                      # cross-lead rule: needs every lead of the batch scanned first
        from lead_scraper import phone_repair
        res['phone_guard'] = phone_repair.safety_net(db, batch)
    return res


def step_export(db, batch, n=None, tiers=None):
    """CSVs: sales view and full view. Default (n=None): every lead, all tiers (10 Dec 2026). `n` (e.g. 40, "--sample 40"):
    the A/B/C test mix of n leads in the sales view. `tiers` (e.g. ['A', 'B']): only those tiers, best first, up to n.
    The final export per Bundesland is `python -m lead_scraper.export final`."""
    from lead_scraper import export
    guard = step_guard(db, batch)                        # a missed writer path is cleaned before it reaches the CSVs
    ids = _ids(db, batch)
    if n is None:
        test = top_tier_leads(db, batch, ids, tiers or list(export.TIERS), 10 ** 9)
    else:
        test = top_tier_leads(db, batch, ids, tiers, n) if tiers else export.select_test_leads(db, batch, n=n, lead_ids=ids)
    tag = f"{_tag(batch)}-{SAMPLE.replace(',', '+')}" if SAMPLE else _tag(batch)
    sales = export.export_batch(db, batch, sales_lead_ids=test, lead_ids=ids, tag=tag)
    return {'sales_rows': len(sales) - 1, 'tag': tag, 'guard': guard, 'audit': step_audit(db, batch)}


def step_report(db, batch):
    q = lambda sql, a=(): core.rows(db, sql, a)
    if SAMPLE:      # report on the sample only: a temp view shadows nothing, so filter via a temp table
        db.execute('DROP TABLE IF EXISTS temp.leads')
        db.execute('CREATE TEMP TABLE leads AS SELECT * FROM main.leads WHERE sample=?', (SAMPLE,))
    rep = {
        'leads': q('SELECT count(*) n FROM leads WHERE batch=?', (batch,))[0]['n'],
        'excluded': {r['reason']: r['n'] for r in q("SELECT CASE WHEN excluded LIKE 'duplicate%' THEN 'duplicate' ELSE excluded END reason, count(*) n FROM leads WHERE batch=? AND excluded IS NOT NULL GROUP BY 1", (batch,))},
        'research_status': {r['research_status']: r['n'] for r in q("SELECT research_status, count(*) n FROM leads WHERE batch=? AND excluded IS NULL GROUP BY 1", (batch,))},
        'tiers': {r['tier']: r['n'] for r in q("SELECT s.tier, count(*) n FROM scores s JOIN leads l ON l.id=s.lead_id WHERE l.batch=? AND l.excluded IS NULL GROUP BY 1", (batch,))},
        'facts_found_by_kpi': {r['kpi']: r['n'] for r in q("SELECT f.kpi, count(DISTINCT f.lead_id) n FROM facts f JOIN leads l ON l.id=f.lead_id WHERE l.batch=? AND f.status='found' GROUP BY 1", (batch,))},
        'facts_rejected': q("SELECT count(*) n FROM facts f JOIN leads l ON l.id=f.lead_id WHERE l.batch=? AND f.status='rejected'", (batch,))[0]['n'],
        'leads_with_building_manager': q("SELECT count(DISTINCT c.lead_id) n FROM contacts c JOIN leads l ON l.id=c.lead_id WHERE l.batch=? AND c.role='building_manager'", (batch,))[0]['n'],
        'leads_with_personal_number': q("SELECT count(DISTINCT c.lead_id) n FROM contacts c JOIN leads l ON l.id=c.lead_id WHERE l.batch=? AND c.phone IS NOT NULL AND c.phone!='' AND c.phone_type IN ('mobile','direct_dial')", (batch,))[0]['n'],
        'usage_by_step': q('SELECT step, model, count(*) calls, sum(input_tokens) inp, sum(output_tokens) out FROM usage GROUP BY step, model'),
    }
    rep['usage_by_step'] = q('SELECT step, model, count(*) calls, sum(input_tokens) inp, sum(output_tokens) out, '
                             'sum(tool_calls) searches FROM usage GROUP BY step, model')
    if SAMPLE:
        db.execute('DROP TABLE temp.leads')
    out = core.reports_dir(db) / f'pipeline-{core.safe_tag(batch)}{"-" + SAMPLE if SAMPLE else ""}.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=2))
    return rep


NO_BATCH_STEPS = ('discover', 'directories', 'cache')    # take a city argument or are not batch-scoped


def _guard(a):
    if a.budget_usd is None and a.max_fail_pct is None:
        return None
    return core.Guard(a.budget_usd, a.max_fail_pct, a.min_leads)


def main(argv=None):
    p = argparse.ArgumentParser(prog='lead_scraper.pipeline')
    p.add_argument('step', choices=['discover', 'osm', 'directories', 'fill', 'classify', 'sample', 'sample_m4b', 'qualify', 'deep', 'merge', 'site', 'context', 'score',
                                    'reviews', 'linkedin', 'channels', 'export', 'report', 'cache'])
    p.add_argument('city', nargs='?')
    p.add_argument('--batch', help='city batch (required for batch-scoped steps; no default)')
    p.add_argument('--sample', help='research sample tag (leads.sample)')
    p.add_argument('--size', type=int, default=150, help='sample: number of leads')
    p.add_argument('--tiers', help='export: only these tiers in the sales view, e.g. A,B')
    p.add_argument('--multi-cap', type=int, default=50, help='sample_m4b: max multi-city firms')
    p.add_argument('--n', type=int, help='export/linkedin with --tiers: leads in the sales view (default --test-leads)')
    p.add_argument('--priority', action='store_true', help='sample: members, then housing companies, then managers')
    p.add_argument('--limit', type=int)
    p.add_argument('--workers', type=int, default=8)
    p.add_argument('--test-leads', type=int, default=40)
    p.add_argument('--mix', type=int, help='export: only an A/B/C test mix of this many leads (default: all leads, all tiers)')
    p.add_argument('--max-requests', type=int, default=60)
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--order', choices=['priority'], help='deep: tier A, B, C, D; Fit, Access within a tier')
    p.add_argument('--rerun', action='store_true', help='deep: also rerun leads that are already deep_done')
    p.add_argument('--retry-failed', action='store_true', help='qualify/deep: only leads recorded in lead_failures')
    p.add_argument('--budget-usd', type=float, help='qualify/deep: stop starting new leads at this spend (USD)')
    p.add_argument('--max-fail-pct', type=float, help='qualify/deep: stop starting new leads above this failure rate (%%)')
    p.add_argument('--min-leads', type=int, default=10, help='leads finished before --max-fail-pct applies')
    p.add_argument('--prune', help='cache: delete files of this cache kind (e.g. http) older than --days')
    p.add_argument('--days', type=int, default=90)
    p.add_argument('--apply', action='store_true', help='cache --prune: really delete (default dry run)')
    p.add_argument('--toy', action='store_true', help='discover: small bbox to validate the code')
    p.add_argument('--full', action='store_true', help='directories: complete member lists')
    p.add_argument('--compress', action='store_true', help='cache: one-off gzip of the existing data/cache/http files')
    p.add_argument('--prune-size', action='store_true', help='cache: delete oldest http cache files until under LS_CACHE_MAX_GB')
    a = p.parse_args(argv)
    if a.batch is None and a.step not in NO_BATCH_STEPS:
        p.error(f'--batch is required for step {a.step!r} (no default city), e.g. --batch hamburg')
    global SAMPLE
    SAMPLE = a.sample if a.step not in ('sample', 'sample_m4b') else None
    db = core.connect()
    if a.step == 'discover':
        r = step_discover(db, a.city or 'hamburg', a.toy)
    elif a.step == 'osm':
        r = step_osm(db, a.batch, a.dry_run)
    elif a.step == 'directories':
        r = step_directories(db, a.city or 'hamburg', a.full)
    elif a.step == 'fill':
        r = step_fill(db, a.batch, a.max_requests, dry_run=a.dry_run)
    elif a.step == 'classify':
        r = step_classify(db, a.batch, a.limit, a.dry_run)
    elif a.step == 'sample':
        r = (step_sample_priority if a.priority else step_sample)(db, a.batch, a.sample or 'pilot1', a.size)
    elif a.step == 'sample_m4b':
        r = step_sample_m4b(db, a.batch, a.sample or 'm4b-deep', a.size if a.size != 150 else 250, a.multi_cap)
    elif a.step in ('qualify', 'deep') and a.dry_run:
        r = estimate_cost(db, a.batch, a.step, a.limit, a.retry_failed, a.order, a.rerun)
    elif a.step == 'qualify':
        r = step_qualify(db, a.batch, a.limit, a.workers, guard=_guard(a), retry_failed=a.retry_failed)
    elif a.step == 'deep':
        r = step_deep(db, a.batch, a.limit, a.workers, guard=_guard(a), retry_failed=a.retry_failed,
                      order=a.order, rerun=a.rerun)
    elif a.step == 'merge':
        r = _each(lambda b: step_merge(db, b, a.dry_run), a.batch)
    elif a.step == 'site':
        r = step_site(db, a.batch, a.dry_run, a.workers)
    elif a.step == 'cache':
        r = step_cache(db, a.prune, a.days, a.apply, compress=a.compress, prune_size=a.prune_size)
    elif a.step == 'context':
        r = _each(lambda b: step_context(db, b), a.batch)
    elif a.step == 'score':
        r = _each(lambda b: step_score(db, b), a.batch)
    elif a.step == 'reviews':
        r = _each(lambda b: step_reviews(db, b, a.max_requests, a.dry_run), a.batch)
    elif a.step == 'channels':
        r = step_channels(db, a.batch, a.dry_run)
    elif a.step == 'linkedin':
        r = step_linkedin(db, a.batch, a.tiers.split(',') if a.tiers else None, a.n or a.test_leads)
    elif a.step == 'export':
        r = step_export(db, a.batch, a.mix or a.n, a.tiers.split(',') if a.tiers else None)   # default: all leads
    else:
        r = _each(lambda b: step_report(db, b), a.batch)
    print(json.dumps(r, ensure_ascii=False, indent=2, default=str) if not isinstance(r, int) else r)
    return 2 if AUDIT_HARD else 0


if __name__ == '__main__':
    sys.exit(main())
