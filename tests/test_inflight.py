"""Two batches in flight in one runner process (LS_INFLIGHT=2): threads, own connections, per-batch budget, merge guard,
STOP / resume, failure isolation, batch file cleanup (fakes only, temp DBs, no network)."""
import json
import threading
from types import SimpleNamespace

import pytest

from lead_scraper import batchrun, core, extract, geo, merge, runplan
from test_runplan import add_leads, munis, db  # noqa: F401  (fixture db + synthetic plan)


@pytest.fixture(autouse=True)
def _target(monkeypatch):
    monkeypatch.setattr(geo, 'BATCH_TARGET', 14_500)


def make(db, tmp_path, adapters=None, inflight=2, **kw):
    geo.build_plan(db, munis())
    base = {s: (lambda ctx: {'ok': True}) for s in runplan.STEP_NAMES}
    base.update(adapters or {})
    return runplan.Runner(db, run_dir=tmp_path / 'run', adapters=base, out=lambda *a: None, inflight=inflight, **kw)


def batches(db):
    return geo.batches(db, 1)


def status(db, b):
    return runplan.batch_status(db, b)


def test_batch2_progresses_while_batch1_waits_on_the_batch_api(db, tmp_path):
    b2_reached_report = threading.Event()
    seen = {}

    def qualify(ctx):                      # fake "Batch API wait": batch 1 blocks until batch 2 got through to its last step
        if ctx.batch_key == 'w1-b01':
            seen['b1_blocked'] = True
            assert b2_reached_report.wait(30), 'batch 2 did not progress while batch 1 waited'
        return {'ok': True}

    def report(ctx):
        if ctx.batch_key == 'w1-b02':
            b2_reached_report.set()
        return {'ok': True}
    r = make(db, tmp_path, {'qualify': qualify, 'report': report})
    res = r.run(wave=1, batches=2)
    assert res == {'batches': 2, 'state': 'ok'} and seen['b1_blocked']
    assert [status(db, b) for b in batches(db)[:2]] == ['done', 'done'] and status(db, batches(db)[2]) == 'pending'


def test_at_most_inflight_batches_and_plan_order(db, tmp_path):
    lock, live, peak, started = threading.Lock(), set(), [0], []

    def classify(ctx):
        with lock:
            if ctx.batch_key not in live:
                started.append(ctx.batch_key)
            live.add(ctx.batch_key)
            peak[0] = max(peak[0], len(live))
        threading.Event().wait(0.01)
        return {}

    def report(ctx):
        with lock:
            live.discard(ctx.batch_key)
        return {}
    r = make(db, tmp_path, {'classify': classify, 'report': report})
    order = []
    orig = r._write_active

    def spy():
        for k in r.active:
            if k not in order:
                order.append(k)
        return orig()
    r._write_active = spy
    assert r.run(wave=1)['state'] == 'ok'
    # at most 2 at once; threads are started (registered on the main thread) in plan order
    assert peak[0] <= 2
    keys = [b['key'] for b in batches(db)]
    assert order == keys[:len(order)] and set(started) == set(order)


def test_each_batch_thread_has_its_own_connection(db, tmp_path):
    conns, threads = {}, {}

    def osm(ctx):
        conns.setdefault(ctx.batch_key, set()).add(id(ctx.db))
        threads.setdefault(ctx.batch_key, set()).add(threading.get_ident())
        return {}
    r = make(db, tmp_path, {'osm': osm})
    r.run(wave=1, batches=2)
    a, b = conns['w1-b01'], conns['w1-b02']
    assert len(a) == 1 and len(b) == 1 and a != b and id(db) not in a | b
    assert threads['w1-b01'] != threads['w1-b02'] and threading.get_ident() not in threads['w1-b01'] | threads['w1-b02']


def test_both_threads_write_without_database_is_locked(db, tmp_path):
    rows = 150

    def classify(ctx):
        slug = ctx.city['slug']
        for i in range(rows):                                   # many small implicit transactions from both threads
            ctx.db.execute("INSERT INTO leads(id,name,batch,research_status) VALUES(?,?,?,'not_started')",
                           (f'{slug}-{i}', f'Firm {i}', slug))
            if i % 3 == 0:
                ctx.db.commit()
            else:
                ctx.db.execute('UPDATE leads SET name=name WHERE id=?', (f'{slug}-{i}',))
        ctx.db.commit()
        return {}
    r = make(db, tmp_path, {'classify': classify})
    res = r.run(wave=1, batches=2)
    assert res['state'] == 'ok', runplan.ctl_get(db, 'message')
    cities = [c['slug'] for b in batches(db)[:2] for c in b['cities']]
    assert db.execute('SELECT count(*) FROM leads').fetchone()[0] == rows * len(cities)
    assert all(db.execute('SELECT count(*) FROM leads WHERE batch=?', (s,)).fetchone()[0] == rows for s in cities)


def _usage(db, lead_id, usd, batch_key=None, at=None):
    db.execute('INSERT INTO usage(at,step,lead_id,model,cost_usd,batch_key) VALUES(?,?,?,?,?,?)',
               (at or core.now(), 'x', lead_id, 'm', usd, batch_key))
    db.commit()


def test_batch_spent_counts_only_the_batchs_own_usage(db, tmp_path):
    geo.build_plan(db, munis())
    b1, b2 = batches(db)[:2]
    s1, s2 = b1['cities'][0]['slug'], b2['cities'][0]['slug']
    add_leads(db, s1, 1)
    add_leads(db, s2, 1)
    t0 = '2000-01-01T00:00:00'
    _usage(db, f'{s1}-000', 1.0)
    _usage(db, f'{s2}-000', 10.0)
    _usage(db, None, 0.5, batch_key='w1-b01')
    _usage(db, None, 100.0)                                   # no lead, no batch: nobody's
    sl = lambda b: [c['slug'] for c in b['cities']]            # noqa: E731
    assert runplan.batch_spent(db, 'w1-b01', sl(b1), t0) == pytest.approx(1.5)
    assert runplan.batch_spent(db, 'w1-b02', sl(b2), t0) == pytest.approx(10.0)
    assert runplan.batch_spent(db, 'w1-b01', sl(b1), '2999-01-01T00:00:00') == 0
    rules = runplan.evaluate_stop_rules(db, {**b1}, t0, {'usd_per_lead': 0.0001}, scoped=True)
    assert next(x for x in rules if x['key'] == 'cost_per_lead')['value'] == round(1.5 / 1, 4)


def test_log_usage_records_the_batch_key_of_the_thread(db):
    u = SimpleNamespace(input_tokens=10, output_tokens=5)
    core.BATCH_CTX.key = 'w1-bXX'
    try:
        core.log_usage(db, 'search.x', None, 'gpt-5.4-mini', u)
        core.log_usage(db, 'search.x', 'lead-1', 'gpt-5.4-mini', u)
    finally:
        core.BATCH_CTX.key = None
    core.log_usage(db, 'search.x', None, 'gpt-5.4-mini', u)
    assert [r['batch_key'] for r in core.rows(db, 'SELECT batch_key FROM usage ORDER BY id')] == ['w1-bXX', None, None]


def test_per_batch_budget_pauses_only_the_batch_that_spent(db, tmp_path):
    def classify(ctx):
        if ctx.batch_key == 'w1-b01':                           # only batch 1 spends (on its own leads)
            slug = ctx.city['slug']
            ctx.db.execute("INSERT OR IGNORE INTO leads(id,name,batch,research_status) VALUES(?,?,?,'not_started')",
                           (f'{slug}-s', 'x', slug))
            ctx.db.execute("INSERT INTO usage(at,step,lead_id,model,cost_usd) VALUES(?,?,?,?,?)",
                           (core.now(), 'x', f'{slug}-s', 'm', 1.0))
            ctx.db.commit()
        return {}
    r = make(db, tmp_path, {'classify': classify}, batch_budget_usd=0.5)
    res = r.run(wave=1, batches=2)
    b1, b2 = batches(db)[:2]
    assert res['state'] == 'paused' and 'budget' in runplan.ctl_get(db, 'message')
    assert status(db, b2) == 'done'                              # batch 2's own spend is 0: it finished
    st = {x['step']: x['status'] for x in runplan.batch_rows(db, 'w1-b01')}
    assert st['qualify'] == 'pending' and st['classify'] == 'done'


def test_global_budget_counts_both_batches(db, tmp_path):
    def classify(ctx):
        ctx.db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES(?,?,?,?)", (core.now(), 'x', 'm', 0.3))
        ctx.db.commit()
        return {}
    r = make(db, tmp_path, {'classify': classify}, budget_usd=0.5)
    res = r.run(wave=1, batches=2)
    assert res['state'] == 'paused' and 'budget' in runplan.ctl_get(db, 'message')


def _dup_lead(db, i, slug):
    db.execute("INSERT INTO leads(id,name,batch,research_status,website,city,postcode,street,source,source_ids) "
               "VALUES(?,?,?,'deep_done','https://gamma.de','Köln','50667','Hauptstr. 5','overture','[]')", (i, f'Gamma {i}', slug))
    db.commit()


def test_merge_guard_skips_frozen_batch_and_final_pass_merges(db, tmp_path):
    geo.build_plan(db, munis())
    b1, b2 = batches(db)[:2]
    s1, s2 = b1['cities'][0]['slug'], b2['cities'][0]['slug']
    _dup_lead(db, 'a', s1)
    _dup_lead(db, 'b', s2)
    # unit level: the pair is skipped when either side is frozen, found otherwise
    assert merge.plan(db, frozen_batches={s2})['merges'] == [] and merge.plan(db, frozen_batches={s2})['counts']['frozen_skipped'] == 1
    assert len(merge.plan(db)['merges']) == 1
    tok = merge.FROZEN.set(frozenset({s1}))
    try:
        assert merge.plan(db)['merges'] == []
    finally:
        merge.FROZEN.reset(tok)
    # runner level: both batches are in flight at guard1, each merges its own slugs and must skip the other's lead
    gate, skipped = threading.Barrier(2, timeout=30), []

    def guard1(ctx):
        gate.wait()
        out = merge.run(ctx.db, ctx.joined)
        skipped.append(out['counts']['frozen_skipped'])
        gate.wait()
        return {}
    r = make(db, tmp_path, {'guard1': guard1})
    assert r.run(wave=1, batches=2)['state'] == 'ok'
    assert skipped == [1, 1] or sorted(skipped) == [1, 1]
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='b'")[0]['excluded'] == 'duplicate of a'   # final cross-batch pass
    assert 'final cross-batch merge: merged 1' in (tmp_path / 'run' / 'run.log').read_text()


def test_stop_file_stops_both_and_resume_finishes_both(db, tmp_path):
    fired = []

    def osm(ctx):
        if not fired:
            fired.append(1)
            (tmp_path / 'run' / 'STOP').write_text('')
        return {}
    r = make(db, tmp_path, {'osm': osm})
    res = r.run(wave=1, batches=2)
    assert res['state'] == 'stopped' and runplan.ctl_get(db, 'state') == 'stopped'
    assert not any(status(db, b) == 'done' for b in batches(db))
    assert not [x for k in ('w1-b01', 'w1-b02') for x in runplan.batch_rows(db, k) if x['status'] == 'running']
    r2 = make(db, tmp_path)                                      # resume: same plan, fresh runner
    assert r2.run(wave=1, batches=2)['state'] == 'ok'
    assert [status(db, b) for b in batches(db)[:2]] == ['done', 'done']


def test_signal_style_stop_request(db, tmp_path):
    ev = threading.Event()

    def osm(ctx):
        if not ev.is_set():
            ev.set()
            r.request_stop('signal 15')
        return {}
    r = make(db, tmp_path, {'osm': osm})
    assert r.run(wave=1, batches=2)['state'] == 'stopped'


def test_failure_in_one_batch_does_not_stop_the_other(db, tmp_path):
    failed = threading.Event()

    def classify(ctx):
        if ctx.batch_key == 'w1-b02':
            failed.set()
            raise RuntimeError('boom')
        return {}

    def qualify(ctx):                     # batch 1 is still in flight when batch 2 fails (so a slot is not free yet)
        if ctx.batch_key == 'w1-b01':
            assert failed.wait(30)
            threading.Event().wait(0.5)
        return {}
    r = make(db, tmp_path, {'classify': classify, 'qualify': qualify})
    res = r.run(wave=1, batches=3)
    b1, b2, b3 = batches(db)[:3]
    assert res['state'] == 'failed' and 'boom' in runplan.ctl_get(db, 'message')
    assert status(db, b1) == 'done' and status(db, b2) == 'failed'
    assert status(db, b3) == 'pending'                           # no new batch starts after a failure


def test_crashing_batch_thread_is_a_failure_not_a_crash(db, tmp_path, monkeypatch):
    r = make(db, tmp_path)
    real = runplan.sync_batch

    def boom(db_, batch, smoke=None):
        if batch['key'] == 'w1-b02':
            raise ValueError('db gone')
        return real(db_, batch, smoke)
    monkeypatch.setattr(runplan, 'sync_batch', boom)
    res = r.run(wave=1, batches=2)
    assert res['state'] == 'failed' and status(db, batches(db)[0]) == 'done'


def test_inflight_one_is_the_old_serial_order(db, tmp_path):
    calls = []

    def mk(step):
        def fn(ctx):
            calls.append((ctx.batch_key, step, threading.get_ident()))
            return {}
        return fn
    r = make(db, tmp_path, {s: mk(s) for s in runplan.STEP_NAMES}, inflight=1)
    assert r.run(wave=1, batches=2)['state'] == 'ok'
    keys = [c[0] for c in calls]
    assert keys == sorted(keys) and keys.index('w1-b02') == len(keys) - keys[::-1].index('w1-b01')    # b01 entirely before b02
    assert {c[2] for c in calls} == {threading.get_ident()} and r.db is db                      # main thread, main connection
    assert runplan.ctl_get(db, 'current') == '' and runplan.ctl_get(db, 'active') == '[]'


def test_active_and_current_in_run_control_per_batch(db, tmp_path):
    snap = {}
    both = threading.Barrier(2, timeout=30)

    def qualify(ctx):
        both.wait()
        if ctx.batch_key == 'w1-b01':
            snap['active'] = json.loads(runplan.ctl_get(ctx.db, 'active'))
            snap['current'] = json.loads(runplan.ctl_get(ctx.db, 'current'))
        both.wait()
        return {}
    r = make(db, tmp_path, {'qualify': qualify})
    r.run(wave=1, batches=2)
    assert {a['batch']: a['step'] for a in snap['active']} == {'w1-b01': 'qualify', 'w1-b02': 'qualify'}
    assert all(a['step_started_at'] for a in snap['active']) and snap['current']['batch'] == 'w1-b02'   # most recently started
    assert runplan.ctl_get(db, 'active') == '[]' and runplan.ctl_get(db, 'current') == ''


def test_status_json_has_active_list_and_scope_still_works(db, tmp_path):
    from lead_scraper import status
    geo.build_plan(db, munis())
    runplan.ctl_set(db, 'active', json.dumps([{'batch': 'w1-b01', 'wave': 1, 'step': 'qualify', 'city': 'Gross0', 'step_started_at': '2026-12-10T10:00:00'},
                                              {'batch': 'w1-b02', 'wave': 1, 'step': 'discover', 'city': 'Gross1', 'step_started_at': '2026-12-10T10:05:00'}]))
    runplan.ctl_set(db, 'current', json.dumps({'batch': 'w1-b02', 'wave': 1, 'step': 'discover', 'city': 'Gross1', 'step_started_at': '2026-12-10T10:05:00'}))
    d = status.build(db, tmp_path / 'run')
    assert d['run']['active'] == [{'batch': 'w1-b01', 'step': 'qualify', 'step_started_at': '2026-12-10T10:00:00'},
                                  {'batch': 'w1-b02', 'step': 'discover', 'step_started_at': '2026-12-10T10:05:00'}]
    assert d['run']['current']['batch'] == 'w1-b02'
    runplan.ctl_set(db, 'custom:rehearsal', ','.join(c['slug'] for c in batches(db)[0]['cities'][:2]))
    ds = status.build(db, tmp_path / 'run', scope='rehearsal')
    assert 'active' in ds['run'] and ds['plan']['waves'][0]['label'] == 'Rehearsal'


def test_run_log_lines_carry_the_batch_key(db, tmp_path):
    r = make(db, tmp_path, {'classify': lambda ctx: (ctx.db and r.log('hello from the step') or {})})
    r.run(wave=1, batches=2)
    lines = (tmp_path / 'run' / 'run.log').read_text().splitlines()
    assert any('[w1-b01] hello from the step' in x for x in lines) and any('[w1-b02] STATE' in x or 'w1-b02 report' in x for x in lines)
    assert all(('[w1-b0' in x or 'w1-b0' in x or 'STATE' in x or 'final' in x) for x in lines)


def test_backups_accept_requests_from_several_threads(db):
    import time
    calls = []

    def fn(tag=None):
        calls.append(tag)
        time.sleep(0.01)
        return 0
    b = runplan.Backups(fn)
    ts = [threading.Thread(target=lambda i=i: b.request(f't{i}')) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    b.wait()
    while b.thread is not None:
        b.wait()
    assert sorted(calls) == sorted(f't{i}' for i in range(8)) and b.active == 1 and b.last['ok']


# ------------------------------------------------------------------ batch file cleanup
class FakeApi:
    def __init__(self):
        self.files = self.batches = self
        self.inputs, self.n = {}, 0

    def create(self, file=None, purpose=None, input_file_id=None, endpoint=None, completion_window=None):
        if file is not None:
            self.n += 1
            self.inputs[f'file{self.n}'] = file.read().decode()
            return SimpleNamespace(id=f'file{self.n}')
        return SimpleNamespace(id='batch1', status='validating')

    def retrieve(self, bid):
        return SimpleNamespace(id=bid, status='completed', output_file_id='o1', error_file_id=None)

    def content(self, fid):
        return SimpleNamespace(text=json.dumps({'custom_id': 'A|qualify', 'response': {'status_code': 200, 'body': {}}}))


def _stub_extract(monkeypatch, tmp_path):
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'b')
    monkeypatch.setattr(batchrun, 'KEEP_FILES', False)

    def build(db_, lead_ids, pass_, path=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps({'custom_id': f'{i}|{pass_}', 'body': {}}) + '\n' for i in lead_ids))
        path.with_suffix('.meta.json').write_text(json.dumps({f'{i}|{pass_}': {'lead_id': i} for i in lead_ids}))
        return path
    monkeypatch.setattr(extract, 'build_batch_requests', build)
    monkeypatch.setattr(extract, 'ingest_batch_results',
                        lambda db_, out, meta, today=None, **kw: [{'lead_id': json.loads(x)['custom_id'].split('|')[0]}
                                                                  for x in out.read_text().splitlines()])
    monkeypatch.setattr(extract, 'extract_many', lambda *a, **k: [])


def test_batch_files_deleted_after_ingest_and_rerun_works(db, monkeypatch, tmp_path):
    _stub_extract(monkeypatch, tmp_path)
    res = batchrun.extract_batch(db, ['A'], client=FakeApi(), poll_s=0, sleep=lambda s: None)
    assert [r['lead_id'] for r in res] == ['A']
    assert list((tmp_path / 'b').iterdir()) == []                              # input, output and meta are gone
    assert db.execute('SELECT status FROM batch_jobs').fetchone()[0] == 'ingested'
    res = batchrun.extract_batch(db, ['A'], client=FakeApi(), poll_s=0, sleep=lambda s: None)   # rerun after cleanup
    assert [r['lead_id'] for r in res] == ['A'] and list((tmp_path / 'b').iterdir()) == []


def test_open_job_keeps_its_files_until_ingested_then_resume_ingests_and_cleans(db, monkeypatch, tmp_path):
    _stub_extract(monkeypatch, tmp_path)
    (tmp_path / 'b').mkdir()
    old = tmp_path / 'b' / 'extract-qualify-OLD.jsonl'
    old.write_text(json.dumps({'custom_id': 'A|qualify'}) + '\n')
    meta = old.with_suffix('.meta.json')
    meta.write_text(json.dumps({'A|qualify': {'lead_id': 'A'}}))
    c = FakeApi()
    j = batchrun.submit(db, c, old, 'extract_qualify')
    db.execute('UPDATE batch_jobs SET meta_path=? WHERE id=?', (str(meta), j))
    db.commit()
    assert old.exists() and meta.exists()                                       # still open: needed for resume
    got = batchrun.drain_open(db, c, 'extract_qualify', keep_stem='extract-qualify-NEW', poll_s=0, sleep=lambda s: None)
    assert got == [j] and not old.exists() and not meta.exists()
    assert not list((tmp_path / 'b').glob('*.out.jsonl'))
    assert batchrun.drain_open(db, c, 'extract_qualify', keep_stem='x', poll_s=0, sleep=lambda s: None) == []


def test_keep_files_switch(db, monkeypatch, tmp_path):
    _stub_extract(monkeypatch, tmp_path)
    monkeypatch.setattr(batchrun, 'KEEP_FILES', True)
    batchrun.extract_batch(db, ['A'], client=FakeApi(), poll_s=0, sleep=lambda s: None)
    assert len(list((tmp_path / 'b').iterdir())) == 3


def test_drain_open_leaves_jobs_owned_by_another_batch_thread(db, monkeypatch, tmp_path):
    """Batch 2's Qualify must not wait on or ingest batch 1's job (its own thread does)."""
    _stub_extract(monkeypatch, tmp_path)
    (tmp_path / 'b').mkdir()
    f = tmp_path / 'b' / 'extract-qualify-ONE.jsonl'
    f.write_text(json.dumps({'custom_id': 'A|qualify'}) + '\n')
    core.BATCH_CTX.key = 'w1-b01'
    try:
        j = batchrun.submit(db, FakeApi(), f, 'extract_qualify')
        core.BATCH_CTX.key = 'w1-b02'
        assert batchrun.drain_open(db, FakeApi(), 'extract_qualify', keep_stem='extract-qualify-TWO', poll_s=0, sleep=lambda s: None) == []
        core.BATCH_CTX.key = 'w1-b01'
        assert [x['id'] for x in batchrun.open_jobs(db)] == [j]
    finally:
        core.BATCH_CTX.key = None
        batchrun._release(j)


def test_step_retried_when_database_is_locked(db, tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(runplan.time, 'sleep', lambda s: None)
    calls = []

    def qualify(ctx):
        calls.append(ctx.batch_key)
        if calls.count(ctx.batch_key) == 1:
            raise sqlite3.OperationalError('database is locked')
        return {'ok': True}
    r = make(db, tmp_path, {'qualify': qualify}, inflight=1)
    assert r.run(wave=1, batches=1)['state'] == 'ok' and calls == ['w1-b01', 'w1-b01']


def test_flush_backup_survives_database_is_locked(db, tmp_path, monkeypatch):
    import sqlite3
    r = make(db, tmp_path, inflight=1)
    r.backups = SimpleNamespace(last={'file': 'x.gz'})

    def locked(*a, **k):
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(runplan, 'ctl_set', locked)
    r.flush_backup()                   # no exception: status info only


def test_step_retried_on_api_connection_error(db, tmp_path, monkeypatch):
    monkeypatch.setattr(runplan.time, 'sleep', lambda s: None)
    calls = []

    def fill(ctx):
        calls.append(1)
        if len(calls) == 1:
            raise type('APIConnectionError', (Exception,), {})('Connection error.')
        return {'ok': True}
    r = make(db, tmp_path, {'fill': fill}, inflight=1)
    assert r.run(wave=1, batches=1)['state'] == 'ok' and len(calls) >= 2
