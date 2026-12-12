"""Offline tests for the M4b hardening: retries, failed leads, budget / failure guard, write safety,
cache report, export at full size (7 Dec 2026)."""
import threading
import time
from pathlib import Path

import pytest

from lead_scraper import core, export, extract, pipeline, score
from test_score import TODAY, Fx


class HttpError(Exception):
    def __init__(self, status, headers=None):
        super().__init__(f'http {status}')
        self.status_code = status
        self.response = type('R', (), {'headers': headers or {}})()


def flaky(errors, result='ok'):
    calls = []

    def fn(**kw):
        calls.append(kw)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return result
    fn.calls = calls
    return fn


# ------------------------------------------------------------------ 1. retries
def test_retry_transient_then_success_with_backoff():
    sleeps = []
    fn = flaky([HttpError(429), HttpError(503), TimeoutError()])
    assert core.with_retry(fn, sleep=sleeps.append) == 'ok'
    assert len(fn.calls) == 4 and len(sleeps) == 3
    assert sleeps[0] < sleeps[1] < sleeps[2]                 # exponential


def test_retry_after_header_respected():
    sleeps = []
    core.with_retry(flaky([HttpError(429, {'retry-after': '7'})]), sleep=sleeps.append)
    assert sleeps == [7.0]


def test_no_retry_for_other_4xx():
    fn = flaky([HttpError(400)])
    with pytest.raises(HttpError):
        core.with_retry(fn, sleep=lambda s: None)
    assert len(fn.calls) == 1


def test_gives_up_after_max_attempts():
    fn = flaky([HttpError(500)] * 10)
    with pytest.raises(HttpError):
        core.with_retry(fn, sleep=lambda s: None)
    assert len(fn.calls) == core.RETRY_ATTEMPTS


def test_create_response_retries_client_call(monkeypatch):
    monkeypatch.setattr(core.time, 'sleep', lambda s: None)
    create = flaky([ConnectionError('reset')], result='resp')
    client = type('C', (), {'responses': type('R', (), {'create': staticmethod(create)})()})()
    assert core.create_response(client, model='m') == 'resp'
    assert len(create.calls) == 2


def test_extract_call_model_keeps_max_output_tokens_error_unretried(monkeypatch):
    monkeypatch.setattr(core.time, 'sleep', lambda s: None)
    resp = type('Resp', (), {'output_text': '', 'status': 'incomplete',
                             'incomplete_details': 'max_output_tokens', 'usage': None})()
    create = flaky([], result=resp)
    client = type('C', (), {'responses': type('R', (), {'create': staticmethod(create)})()})()
    with pytest.raises(extract.ExtractError, match='max_output_tokens'):
        extract.call_model(client, {})
    assert len(create.calls) == 1


# ------------------------------------------------------------------ cost, guard
def test_cost_and_guard_budget():
    assert core.cost_usd('gpt-5.4-mini', 1_000_000, 0) == pytest.approx(0.75)
    assert core.cost_usd('gpt-6-luna', 0, 1_000_000, tool_calls=2) == pytest.approx(0.52)
    g = core.Guard(budget_usd=0.05)
    assert g.can_start()
    core.SPEND[0] += 0.06
    assert not g.can_start() and 'budget' in g.reason
    assert g.report()['not_started'] == 1


def test_log_usage_stores_cost(tmp_path):
    db = core.connect(tmp_path / 'u.sqlite')
    u = type('U', (), {'input_tokens': 10_000, 'output_tokens': 1_000})()
    before = core.spent()
    core.log_usage(db, 'x', 'L1', 'gpt-5.4-mini', u)
    row = core.rows(db, 'SELECT cost_usd FROM usage')[0]
    assert row['cost_usd'] == pytest.approx(0.0075 + 0.0045) and core.spent() - before == pytest.approx(0.012)


def test_guard_failure_rate_after_min_leads():
    g = core.Guard(max_fail_pct=5, min_leads=10)
    for _ in range(9):
        g.record(False)
    assert g.can_start()                                     # fewer than 10 leads finished
    g.record(False)
    assert not g.can_start() and 'failure rate' in g.reason


# ------------------------------------------------------------------ 2. failed leads
def test_failure_recorded_attempts_and_cleared(tmp_path):
    db = core.connect(tmp_path / 'f.sqlite')
    core.record_failure(db, 'L1', 'deep', 'boom ' * 200)
    core.record_failure(db, 'L1', 'deep', 'boom again')
    r = core.rows(db, 'SELECT * FROM lead_failures')
    assert len(r) == 1 and r[0]['attempts'] == 2 and r[0]['error'] == 'boom again'
    assert core.failed_ids(db, 'deep') == {'L1'} and core.failed_ids(db, 'qualify') == set()
    core.clear_failures(db, ['L1'], 'deep')
    assert core.failed_ids(db, 'deep') == set()


def test_migration_adds_table_to_old_db(tmp_path):
    import sqlite3
    p = tmp_path / 'old.sqlite'
    c = sqlite3.connect(p)
    c.execute('CREATE TABLE leads(id TEXT PRIMARY KEY, name TEXT)')
    c.commit()
    c.close()
    db = core.connect(p)
    assert core.rows(db, "SELECT name FROM sqlite_master WHERE name='lead_failures'")


@pytest.fixture
def deep_db(tmp_path, monkeypatch):
    p = tmp_path / 'd.sqlite'
    f = Fx(p)
    for i in range(6):
        f.lead(f'L{i}', name=f'Firma {i}')
    f.db.commit()
    monkeypatch.setattr(core, 'connect', lambda path=p: _conn(path))
    return f.db


def _conn(path):
    import sqlite3
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def test_deep_failure_does_not_kill_batch_and_retry_failed(deep_db, monkeypatch):
    bad = {'L1', 'L4'}
    def fake(lead):
        if lead['id'] in bad:
            return {'id': lead['id'], 'error': 'RuntimeError: boom'}
        return {'id': lead['id'], 'topic_pages': 0, 'new_pages': 0}
    monkeypatch.setattr(pipeline, 'deep_lead', fake)
    r = pipeline.step_deep(deep_db, 'b1', workers=4)
    assert r['deep_done'] == 4 and r['failed'] == 2
    assert core.failed_ids(deep_db, 'deep') == bad
    bad.clear()                                              # fixed: only failed leads are retried
    seen = []
    monkeypatch.setattr(pipeline, 'deep_lead', lambda l: seen.append(l['id']) or {'id': l['id']})
    r = pipeline.step_deep(deep_db, 'b1', workers=2, retry_failed=True)
    assert sorted(seen) == ['L1', 'L4'] and r['failed'] == 0
    assert core.failed_ids(deep_db, 'deep') == set()


def test_deep_budget_stops_new_leads_only(deep_db, monkeypatch):
    done = []
    def fake(lead):
        done.append(lead['id'])
        core.SPEND[0] += 0.10
        return {'id': lead['id']}
    monkeypatch.setattr(pipeline, 'deep_lead', fake)
    r = pipeline.step_deep(deep_db, 'b1', workers=2, guard=core.Guard(budget_usd=0.25))   # 1 worker
    assert 3 <= len(done) < 6
    assert r['guard']['stopped'] and r['guard']['not_started'] == 6 - len(done)
    assert r['deep_done'] == len(done)


def test_deep_failure_pct_stops_step(deep_db, monkeypatch):
    monkeypatch.setattr(pipeline, 'deep_lead', lambda l: {'id': l['id'], 'error': 'x'})
    r = pipeline.step_deep(deep_db, 'b1', workers=2, guard=core.Guard(max_fail_pct=5, min_leads=2))
    assert r['failed'] == 2 and r['guard']['not_started'] == 4 and 'failure rate' in r['guard']['stopped']
    assert core.failed_ids(deep_db, 'deep') == {'L0', 'L1'}


def test_extract_many_guard_skips_and_qualify_records_failure(tmp_path):
    from test_extract import FakeClient, seed, model_output, TODAY as T
    db = core.connect(tmp_path / 'e.sqlite')
    seed(db, 'L1')
    seed(db, 'L2')
    g = core.Guard(budget_usd=0.01)
    core.SPEND[0] += 1.0
    res = extract.extract_many(db, ['L1', 'L2'], workers=1, client=FakeClient({}), today=T, guard=g)
    assert [r.get('skipped') for r in res] == [g.reason] * 2


def test_estimate_cost(deep_db):
    deep_db.execute("UPDATE leads SET research_status='not_started', website=NULL WHERE id IN ('L0','L1')")
    deep_db.execute("UPDATE leads SET research_status='not_started' WHERE id IN ('L2')")
    q = pipeline.estimate_cost(deep_db, 'b1', 'qualify')
    assert q['leads'] == 3 and q['without_website'] == 2
    assert q['estimate_usd'] == round(3 * core.QUALIFY_EXTRACT_USD + 2 * core.FIND_WEBSITE_USD, 2)
    d = pipeline.estimate_cost(deep_db, 'b1', 'deep')
    assert d['leads'] == 3 and d['estimate_usd'] == round(3 * core.DEEP_USD, 2)


# ------------------------------------------------------------------ 4. one writer
def test_threads_with_own_connections_write_without_lock_errors(tmp_path):
    p = tmp_path / 'w.sqlite'
    core.connect(p).close()
    errors = []

    def work(n):
        db = core.connect(p)
        try:
            u = type('U', (), {'input_tokens': 1, 'output_tokens': 1})()
            for i in range(40):
                core.log_usage(db, 'x', f'L{n}', 'gpt-5.4-mini', u)
                core.record_failure(db, f'L{n}-{i % 5}', 'deep', 'e')
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            db.close()
    ts = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    db = core.connect(p)
    assert core.rows(db, 'SELECT count(*) n FROM usage')[0]['n'] == 320


# ------------------------------------------------------------------ 5. cache
def test_cache_report_and_prune(tmp_path):
    import os
    (tmp_path / 'cache' / 'http').mkdir(parents=True)
    old, new = tmp_path / 'cache' / 'http' / 'a.json', tmp_path / 'cache' / 'http' / 'b.json'
    old.write_text('x' * 1000)
    new.write_text('y' * 1000)
    os.utime(old, (1, 1))
    rep = core.cache_report(tmp_path)
    assert rep['cache_mb'] == {'http': 0.0} and 'cache' in rep['data_mb']
    dry = core.prune_cache('http', 30, root=tmp_path / 'cache')
    assert dry['files'] == 1 and not dry['deleted'] and old.exists()
    core.prune_cache('http', 30, apply=True, root=tmp_path / 'cache')
    assert not old.exists() and new.exists()


# ------------------------------------------------------------------ 6. export at full size
def test_export_2000_leads_fast(tmp_path):
    f = Fx(tmp_path / 'big.sqlite')
    for i in range(2000):
        lid = f.lead(f'L{i:04d}', name=f'Verwaltung {i}')
        f.seg('WEG' if i % 2 else 'rental', lead=lid)
        f.fact(8, {'billing': 'external_provider', 'provider': None}, lead=lid)
        f.fact(1, {'number': 100 + i, 'qualifier': 'approx', 'unit_type': 'residential', 'scope': 'company',
                   'geography': None}, lead=lid)
        f.contact('Max Muster', 'CEO_owner', lead=lid, phone='040 123', phone_type='other')
    f.db.commit()
    t = time.time()
    score.score_all(f.db, TODAY)
    sales = export.export_batch(f.db, 'b1', out_dir=tmp_path / 'out', today=TODAY,
                                sales_lead_ids=export.select_test_leads(f.db, 'b1', n=40, today=TODAY))
    took = time.time() - t
    assert len(sales) - 1 == 40
    full = (tmp_path / 'out' / 'full-b1.csv').read_text().splitlines()
    assert len(full) > 2000                                  # header + 2000 leads (multi-line cells aside)
    assert took < 60, took


def test_qualify_failure_recorded_lead_stays_not_started_and_retried(deep_db, monkeypatch):
    from lead_scraper import broker, context, crawl
    deep_db.execute("UPDATE leads SET research_status='not_started'")
    for i in range(3):
        deep_db.execute("INSERT INTO pages(id, lead_id, url) VALUES(?,?,?)", (f'P{i}', f'L{i}', f'https://x.de/{i}'))
    deep_db.commit()
    monkeypatch.setattr(crawl, 'crawl_many', lambda db, leads, workers=1: [])
    monkeypatch.setattr(context, 'run', lambda db, ids: {})
    monkeypatch.setattr(broker, 'run', lambda db, ids: {})
    calls = []

    def fake_extract(db, ids, workers=1, guard=None, **kw):
        calls.append(sorted(ids))
        return [{'lead_id': i, 'error': 'ExtractError: bad'} if i == 'L1' and len(calls) == 1 else {'lead_id': i}
                for i in ids]
    monkeypatch.setattr(extract, 'extract_many', fake_extract)
    r = pipeline.step_qualify(deep_db, 'b1', workers=2)
    assert r['failed'] == 1 and core.failed_ids(deep_db, 'qualify') == {'L1'}
    assert core.rows(deep_db, "SELECT research_status FROM leads WHERE id='L1'")[0]['research_status'] == 'not_started'
    pipeline.step_qualify(deep_db, 'b1', workers=2, retry_failed=True)
    assert calls[1] == ['L1'] and core.failed_ids(deep_db, 'qualify') == set()


# ------------------------------------------------------------------ attempt cap, overture wiring, overflow (7 Dec 2026)
def test_gave_up_ids_threshold(deep_db):
    for _ in range(core.MAX_ATTEMPTS):
        core.record_failure(deep_db, 'L1', 'deep', 'x')
    core.record_failure(deep_db, 'L2', 'deep', 'x')
    assert core.gave_up_ids(deep_db, 'deep') == {'L1'} and core.gave_up_ids(deep_db, 'qualify') == set()


def test_deep_skips_gave_up_unless_retry_failed(deep_db, monkeypatch):
    for _ in range(core.MAX_ATTEMPTS):
        core.record_failure(deep_db, 'L1', 'deep', 'x')
    seen = []
    monkeypatch.setattr(pipeline, 'deep_lead', lambda l: seen.append(l['id']) or {'id': l['id']})
    r = pipeline.step_deep(deep_db, 'b1', workers=2, limit=3)
    assert 'L1' not in seen and len(seen) == 3 and r['gave_up'] == 1       # limit counts only runnable leads
    seen.clear()
    r = pipeline.step_deep(deep_db, 'b1', workers=2, retry_failed=True)
    assert seen == ['L1'] and r['gave_up'] == 0


def _qualify_stubs(deep_db, monkeypatch):
    from lead_scraper import broker, context, crawl
    deep_db.execute("UPDATE leads SET research_status='not_started'")
    for i in range(3):
        deep_db.execute("INSERT INTO pages(id, lead_id, url) VALUES(?,?,?)", (f'P{i}', f'L{i}', f'https://x.de/{i}'))
    deep_db.commit()
    monkeypatch.setattr(crawl, 'crawl_many', lambda db, leads, workers=1: [])
    monkeypatch.setattr(context, 'run', lambda db, ids: {})
    monkeypatch.setattr(context, 'overture_offices', lambda db, ids: {'cities': len(ids)})
    monkeypatch.setattr(broker, 'run', lambda db, ids: {})
    seen = []
    monkeypatch.setattr(extract, 'extract_many',
                        lambda db, ids, workers=1, guard=None, **kw: seen.append(sorted(ids)) or [{'lead_id': i} for i in ids])
    return seen


def test_qualify_skips_gave_up_and_wires_overture(deep_db, monkeypatch):
    seen = _qualify_stubs(deep_db, monkeypatch)
    for _ in range(core.MAX_ATTEMPTS):
        core.record_failure(deep_db, 'L1', 'qualify', 'bad json')
    r = pipeline.step_qualify(deep_db, 'b1', workers=2)
    assert seen == [['L0', 'L2']] and r['gave_up'] == 1 and r['overture_offices'] == {'cities': 2}
    r = pipeline.step_qualify(deep_db, 'b1', workers=2, retry_failed=True)
    assert seen[1] == ['L1'] and r['gave_up'] == 0


def test_step_context_includes_overture(deep_db, monkeypatch):
    from lead_scraper import context
    monkeypatch.setattr(context, 'run', lambda db, ids: {'leads': len(ids)})
    monkeypatch.setattr(context, 'overture_offices', lambda db, ids: {'skipped': 'no extract'})
    r = pipeline.step_context(deep_db, 'b1')
    assert r['leads'] == 6 and r['overture_offices'] == {'skipped': 'no extract'}


def test_extract_many_overflow_falls_back_to_extract_lead(tmp_path):
    from test_extract import FakeClient, seed, TODAY as T, NO_WEBSITE
    from types import SimpleNamespace
    db = core.connect(tmp_path / 'o.sqlite')
    seed(db, 'L1')
    budgets = []

    class Over(FakeClient):
        def create(self, **body):
            budgets.append(body['max_output_tokens'])
            if len(budgets) == 1:
                return SimpleNamespace(output_text='', status='incomplete',
                                       incomplete_details=SimpleNamespace(reason='max_output_tokens'),
                                       usage=SimpleNamespace(input_tokens=1, output_tokens=1))
            return super().create(**body)
    g = core.Guard(max_fail_pct=1, min_leads=1)
    c = Over({'facts': [], 'contacts': [], 'website_check': NO_WEBSITE})
    res = extract.extract_many(db, ['L1'], workers=1, client=c, today=T, guard=g)
    assert not res[0].get('error') and g.reason is None
    assert budgets == [extract.MAX_OUTPUT_TOKENS, 2 * extract.MAX_OUTPUT_TOKENS]   # no repeat of the failing call


# ------------------------------------------------------------------ parallel website search in qualify (7 Dec 2026)
def _par_setup(deep_db, monkeypatch, *, nosite=True):
    from lead_scraper import broker, context, crawl, search
    deep_db.execute("UPDATE leads SET research_status='not_started', website=?", ('' if nosite else 'https://old.de',))
    deep_db.commit()
    monkeypatch.setattr(crawl, 'crawl_many', lambda db, leads, workers=1: [])
    monkeypatch.setattr(crawl, 'fetch_urls', lambda *a, **k: {})
    monkeypatch.setattr(context, 'run', lambda db, ids: {})
    monkeypatch.setattr(context, 'overture_offices', lambda db, ids: {})
    monkeypatch.setattr(broker, 'run', lambda db, ids: {})
    monkeypatch.setattr(extract, 'extract_many', lambda db, ids, workers=1, guard=None, **kw: [])
    return search, crawl


def test_qualify_site_search_parallel_applies_and_records_failures(deep_db, monkeypatch):
    search, _ = _par_setup(deep_db, monkeypatch)
    state = {'cur': 0, 'max': 0}
    lock = threading.Lock()

    def fake_find(db, lead):
        with lock:
            state['cur'] += 1
            state['max'] = max(state['max'], state['cur'])
        time.sleep(0.15)
        with lock:
            state['cur'] -= 1
        if lead['id'] == 'L2':
            raise RuntimeError('boom')
        return [{'url': f"https://{lead['id'].lower()}.de", 'kind': 'own_site', 'confidence': 'high', 'seen': True}]
    monkeypatch.setattr(search, 'find_website', fake_find)
    pipeline.step_qualify(deep_db, 'b1', workers=4)
    assert state['max'] > 1
    sites = {r['id']: r['website'] for r in core.rows(deep_db, 'SELECT id, website FROM leads')}
    assert sites['L0'] == 'https://l0.de/' and sites['L5'] == 'https://l5.de/' and not sites['L2']
    assert core.failed_ids(deep_db, 'qualify') == {'L2'}


def test_qualify_site_search_respects_guard(deep_db, monkeypatch):
    search, _ = _par_setup(deep_db, monkeypatch)
    calls = []

    class G:
        n = 0

        def can_start(self):
            return len(calls) + len(pend) < 2

        def record(self, ok):
            pass

        def report(self):
            return {}
    pend = []
    monkeypatch.setattr(search, 'find_website', lambda db, lead: calls.append(lead['id']) or [])
    pipeline.step_qualify(deep_db, 'b1', workers=1, guard=G())
    assert len(calls) == 2


def test_qualify_dead_site_replacement_parallel(deep_db, monkeypatch):
    search, crawl = _par_setup(deep_db, monkeypatch, nosite=False)
    crawled = []

    def fake_crawl(db, leads, workers=1):
        crawled.append(sorted((l['id'], l['website']) for l in leads))
        if len(crawled) == 1:
            return [{'lead_id': l['id'], 'dead_site': True} for l in leads if l['id'] in ('L0', 'L1')]
        return []
    monkeypatch.setattr(crawl, 'crawl_many', fake_crawl)
    state = {'cur': 0, 'max': 0}
    lock = threading.Lock()

    def fake_find(db, lead):
        with lock:
            state['cur'] += 1
            state['max'] = max(state['max'], state['cur'])
        time.sleep(0.15)
        with lock:
            state['cur'] -= 1
        return [{'url': f"https://new-{lead['id'].lower()}.de", 'kind': 'own_site', 'confidence': 'high', 'seen': True}]
    monkeypatch.setattr(search, 'find_website', fake_find)
    r = pipeline.step_qualify(deep_db, 'b1', workers=4)
    assert state['max'] > 1 and r['dead_site_replaced'] == 2
    assert crawled[1] == [('L0', 'https://new-l0.de/'), ('L1', 'https://new-l1.de/')]
    assert core.rows(deep_db, "SELECT website FROM leads WHERE id='L0'")[0]['website'] == 'https://new-l0.de/'


def test_qualify_unreachable_sites_are_never_searched_or_replaced(deep_db, monkeypatch):
    search, crawl = _par_setup(deep_db, monkeypatch, nosite=False)
    monkeypatch.setattr(crawl, 'crawl_many', lambda db, leads, workers=1: [
        {'lead_id': l['id'], 'dead_site': False, 'unreachable': True, 'blocked': True, 'pages_total': 0} for l in leads])
    called = []
    monkeypatch.setattr(search, 'find_website', lambda db, lead: called.append(lead['id']) or [])
    r = pipeline.step_qualify(deep_db, 'b1', workers=2)
    assert called == [] and r['dead_sites'] == 0 and r['dead_site_replaced'] == 0


def test_qualify_prefetch_in_workers_main_thread_reads_cache(deep_db, monkeypatch):
    from lead_scraper import crawl, sitelink
    search, _ = _par_setup(deep_db, monkeypatch)
    cache, calls, lock = {}, [], threading.Lock()   # url -> body; calls = (thread id, url, was_network)

    class FakeFetcher:
        def fetch(self, url, max_bytes=0):
            with lock:
                hit = url in cache
            if not hit:
                time.sleep(0.05)
                with lock:
                    cache[url] = 'body'
            calls.append((threading.get_ident(), url, not hit))
            return url

    stored, linked = [], []
    monkeypatch.setattr(crawl, 'get_fetcher', lambda refresh=False: FakeFetcher())

    def fake_fetch_urls(db, lead, urls, kind='search', **kw):
        f = crawl.get_fetcher()
        for u in urls:
            f.fetch(u)
        stored.append((lead['id'], list(urls)))
        return {}
    monkeypatch.setattr(crawl, 'fetch_urls', fake_fetch_urls)
    monkeypatch.setattr(sitelink, 'link', lambda db, batch, **k: linked.append((batch, k['only_ids'])) or {})
    monkeypatch.setattr(search, 'find_website', lambda db, lead: [
        {'url': f"https://x{i}.de/{lead['id']}", 'kind': 'x', 'confidence': 'low', 'seen': True} for i in range(6)])
    main = threading.get_ident()
    pipeline.step_qualify(deep_db, 'b1', workers=4)
    assert len(stored) == 6 and all(len(u) == 4 for _, u in stored)       # same pages as before: top-4 per lead
    assert all(b == 'b1' for b, _ in linked) and len(linked) == 6          # batch slug, not None
    net = [c for c in calls if c[2]]
    assert len(net) == 24 and all(t != main for t, _, _ in net)             # network only in worker threads
    assert all(c[2] is False for c in calls if c[0] == main)                # main thread: cache hits only
    assert any(c[0] == main for c in calls)


def test_search_parallel_post_runs_in_worker_and_default_unchanged(deep_db):
    leads = [{'id': f'L{i}'} for i in range(4)]
    ids = []
    out = pipeline._search_parallel(deep_db, leads, lambda c, l: l['id'], 2, None, set(),
                                    post=lambda c, l, r: ids.append(threading.get_ident()))
    assert sorted(r for _, r in out) == ['L0', 'L1', 'L2', 'L3'] and threading.get_ident() not in ids
    assert len(pipeline._search_parallel(deep_db, leads, lambda c, l: 1, 2, None, set())) == 4


def test_qualify_skips_urls_that_failed_in_prefetch(deep_db, monkeypatch):
    from types import SimpleNamespace
    from lead_scraper import crawl, sitelink
    search, _ = _par_setup(deep_db, monkeypatch)
    main, net_main = threading.get_ident(), []

    class FakeFetcher:
        def fetch(self, url, max_bytes=0):
            dead = '/dead' in url
            if threading.get_ident() == main:
                net_main.append(url)
            return SimpleNamespace(error='dns' if dead else None, status=0 if dead else 200)

    stored = []
    monkeypatch.setattr(crawl, 'get_fetcher', lambda refresh=False: FakeFetcher())
    monkeypatch.setattr(crawl, 'fetch_urls', lambda db, lead, urls, kind='search', **kw: stored.append(list(urls)) or {})
    monkeypatch.setattr(sitelink, 'link', lambda db, batch, **k: {})
    monkeypatch.setattr(search, 'find_website', lambda db, lead: [
        {'url': f"https://x{i}.de/{'dead' if i % 2 else 'ok'}/{lead['id']}", 'kind': 'x', 'confidence': 'low',
         'seen': True} for i in range(4)])
    pipeline.step_qualify(deep_db, 'b1', workers=4)
    assert stored and all(len(u) == 2 and all('/ok/' in x for x in u) for u in stored)     # dead URLs not passed again


def test_guard_merge_can_be_switched_off(deep_db, monkeypatch):
    from lead_scraper import merge, noinfo, phone_repair, roles
    called = []
    monkeypatch.setattr(phone_repair, 'safety_net', lambda db, batch, rescan=False: {})
    monkeypatch.setattr(roles, 'repair', lambda db, dry_run=False, log=None: {})
    monkeypatch.setattr(noinfo, 'apply', lambda db, batch: {})
    monkeypatch.setattr(merge, 'run', lambda db, batch: called.append(batch) or
                        {'applied': [1], 'new_groups': 0, 'review_added': 0})
    monkeypatch.setenv('LS_GUARD_MERGE', '0')
    assert pipeline.step_guard(deep_db, 'b1')['merge']['merged'].startswith('skipped') and called == []
    monkeypatch.delenv('LS_GUARD_MERGE')
    assert pipeline.step_guard(deep_db, 'b1')['merge']['merged'] == 1 and called == ['b1']


def test_sitemap_index_with_many_dead_children_is_capped():
    """An index listing hundreds of failing child sitemaps must not be fetched in full (one Deep lead hung 40+ min)."""
    from lead_scraper import crawl
    kids = ''.join(f'<sitemap><loc>https://muster-hv.example/page-sitemap{i}.xml</loc></sitemap>' for i in range(500))
    index = f'<?xml version="1.0"?><sitemapindex>{kids}</sitemapindex>'.encode()
    calls = []

    class F:
        def robots(self, url):
            return None, None

        def fetch(self, url, max_bytes=None):
            calls.append(url)
            if url.endswith('/sitemap.xml'):
                return crawl.FetchResult(url=url, status=200, body=index)
            return crawl.FetchResult(url=url, status=404, error='http_404')
    assert crawl.sitemap_urls(F(), 'https://muster-hv.example/') == []
    assert len(calls) <= crawl.MAX_SITEMAP_FETCHES


def test_openai_client_has_a_bounded_read_timeout(monkeypatch):
    """A silently dead connection must fail within minutes, not the SDK's 600 s x 5 attempts."""
    from lead_scraper import core
    monkeypatch.setattr(core, 'read_key', lambda p: 'sk-test')
    t = core.openai_client().timeout
    assert t.read <= 300 and t.connect <= 10
