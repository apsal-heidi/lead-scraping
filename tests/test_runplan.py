import json

import pytest

from lead_scraper import core, geo, runplan


def munis(n1=25, n2=45):
    """Synthetic Destatis rows: n1 big cities, n2 mid towns, 3 counties of small places."""
    out = []
    for i in range(n1):
        out.append({'ags': f'0{i + 1:07d}', 'name': f'Gross{i}', 'state': 'S', 'county_ags': f'0{i + 1:04d}', 'county': 'K',
                    'population': 900_000 - i * 10_000, 'postcode': None, 'lat': None, 'lon': None})
    for i in range(n2):
        out.append({'ags': f'1{i + 1:07d}', 'name': f'Mittel{i}', 'state': 'S', 'county_ags': '10001', 'county': 'KM',
                    'population': 90_000 - i * 1_000, 'postcode': None, 'lat': None, 'lon': None})
    for k, pops in enumerate(([5000, 4000], [9000], [1000, 800, 700])):
        for j, p in enumerate(pops):
            out.append({'ags': f'2{k}{j:06d}', 'name': f'Klein{k}{j}', 'state': 'S', 'county_ags': f'2{k}000', 'county': f'KK{k}',
                        'population': p, 'postcode': None, 'lat': None, 'lon': None})
    return out


@pytest.fixture(autouse=True)
def _target(monkeypatch):
    monkeypatch.setattr(geo, 'BATCH_TARGET', 14_500)     # synthetic wave-1 cities: 10 per batch


@pytest.fixture
def db(tmp_path):
    d = core.connect(tmp_path / 't.sqlite')
    runplan.ensure(d)
    return d


def order(db):
    return [tuple(r) for r in db.execute('SELECT ags, wave, batch_no, ord, slug FROM municipalities ORDER BY ord')]


def test_plan_waves_and_batches(db):
    geo.build_plan(db, munis())
    w = {r[0]: r[1:] for r in db.execute('SELECT wave, count(*), count(DISTINCT batch_no) FROM municipalities GROUP BY wave')}
    assert w[1] == (25, 3) and w[2] == (45, 1)           # cut by estimated leads: 10 per wave-1 batch, wave 2 in one
    assert w[3] == (6, 1)                                  # three small counties fit one batch of ~4,000 estimated leads
    b3 = [b for b in geo.batches(db, 3)]
    assert [len(b['cities']) for b in b3] == [6]


def test_wave3_counties_by_population(db):
    geo.build_plan(db, munis())
    pops = [b['population'] for b in geo.batches(db, 3)]
    assert pops == sorted(pops, reverse=True)


def test_plan_deterministic_and_stable(db, tmp_path):
    geo.build_plan(db, munis())
    first = order(db)
    h = geo.plan_hash(db)
    d2 = core.connect(tmp_path / 'u.sqlite')
    geo.build_plan(d2, list(reversed(munis())))
    assert order(d2) == first                              # input order does not matter
    # regenerate: same file -> nothing changes; new file with a new town and changed population -> append only
    rep = geo.build_plan(db, munis())
    assert rep['added'] == [] and geo.plan_hash(db) == h
    new = munis()
    new[0]['population'] = 50_000                          # shrank below 100k: stays in wave 1 (no reshuffle)
    new.append({'ags': '99000001', 'name': 'Neu', 'state': 'S', 'county_ags': '99000', 'county': 'N', 'population': 500_000,
                'postcode': None, 'lat': None, 'lon': None})
    rep = geo.build_plan(db, new)
    assert [a['ags'] for a in rep['added']] == ['99000001'] and rep['population_changed'][0]['wave_now'] == 2
    assert order(db)[:-1] == first                        # every old row identical
    last = order(db)[-1]
    assert last[0] == '99000001' and last[3] == len(first) + 1 and last[2] > max(r[2] for r in first if r[1] == 1)


def test_slugs_and_done_cities(db):
    m = munis(2, 0)
    m[0].update(ags='02000000', name='Hamburg')
    m[1].update(ags='05315000', name='Köln')
    m.append({'ags': '99000002', 'name': 'Köln', 'state': 'S', 'county_ags': '99000', 'county': 'Elsewhere',
              'population': 3000, 'postcode': None, 'lat': None, 'lon': None})
    m.append({'ags': '99000003', 'name': 'Düren-Süß', 'state': 'S', 'county_ags': '99000', 'county': 'Elsewhere',
              'population': 2000, 'postcode': None, 'lat': None, 'lon': None})
    geo.build_plan(db, m)
    s = {r[0]: r[1] for r in db.execute('SELECT ags, slug FROM municipalities')}
    assert s['02000000'] == 'hamburg' and s['05315000'] == 'koeln'
    assert s['99000002'] == 'koeln-elsewhere' and s['99000003'] == 'dueren-suess'
    assert db.execute('SELECT done FROM municipalities WHERE ags=?', ('05315000',)).fetchone()[0] == 1
    assert geo.slugify('Straße am Würm') == 'strasse-am-wuerm' and geo.clean_name('Halle (Saale), Stadt') == 'Halle (Saale)'


def test_wave1_size_ignored_after_creation(db):
    geo.build_plan(db, munis(), wave1_size=10)
    rep = geo.build_plan(db, munis(), wave1_size=5)
    assert 'wave1_size_ignored' in rep and len(geo.batches(db, 1)) == 3


# ---------------------------------------------------------------- runner
class Fake:
    def __init__(self, db):
        self.calls, self.db, self.fail = [], db, {}

    def adapters(self):
        def mk(step):
            def fn(ctx):
                self.calls.append((ctx.batch_key, step, (ctx.city or {}).get('slug')))
                if step in self.fail:
                    raise self.fail[step]
                return {'ok': True}
            return fn
        return {s: mk(s) for s in runplan.STEP_NAMES}


def add_leads(db, slug, n, excluded=None):
    for i in range(n):
        db.execute("INSERT INTO leads(id,name,batch,excluded,research_status) VALUES(?,?,?,?,'not_started')",
                   (f'{slug}-{i:03d}', f'Firm {slug} {i}', slug, excluded))
    db.commit()


def setup_runner(db, tmp_path, **kw):
    geo.build_plan(db, munis())
    f = Fake(db)
    return f, runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=lambda *a: None, **kw)


def test_full_batch_order_and_done(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'ok'
    cities = [c['slug'] for c in geo.batches(db, 1)[0]['cities']]
    steps = [c[1] for c in f.calls]
    assert steps[:5 * 10] == [s for s in ('discover', 'osm', 'directories', 'fill', 'classify') for _ in cities]
    assert steps[50:] == [s for s in runplan.STEP_NAMES[5:]]
    assert runplan.batch_status(db, geo.batches(db, 1)[0]) == 'done'
    assert (tmp_path / 'run' / 'run.log').read_text().count('done') >= 15


def test_resume_after_crashed_running_step(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    r.run(wave=1, batches=1, until_step='classify')
    b = geo.batches(db, 1)[0]
    # simulate a crash in the middle of qualify: row left 'running'
    runplan.sync_batch(db, b)
    db.execute("UPDATE run_state SET status='running', attempts=1 WHERE batch_key=? AND step='qualify'", (b['key'],))
    db.commit()
    f.calls.clear()
    r2 = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=lambda *a: None)
    r2.run()                                              # resume: first not-done step of the first not-done batch
    assert f.calls[0][:2] == (b['key'], 'qualify') and [c[1] for c in f.calls[:2]] == ['qualify', 'channels']
    assert 'discover' not in [c[1] for c in f.calls[:20]] or f.calls[0][1] == 'qualify'
    row = core.rows(db, "SELECT * FROM run_state WHERE batch_key=? AND step='qualify'", (b['key'],))[0]
    assert row['status'] == 'done' and row['attempts'] == 2


def test_not_implemented_pauses_and_retry(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    f.fail['discover'] = NotImplementedError('no parquet')
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'paused'
    assert runplan.ctl_get(db, 'state') == 'paused' and 'no parquet' in runplan.ctl_get(db, 'message')
    f.fail.clear()
    runplan.retry_batch(db, 'w1-b01')
    assert r.run(wave=1, batches=1)['state'] == 'ok'


def test_failed_step_stops_and_gives_up_after_attempts(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    f.fail['qualify'] = RuntimeError('boom')
    for _ in range(runplan.MAX_ATTEMPTS):
        assert r.run(wave=1, batches=1)['state'] == 'failed'
    r.run(wave=1, batches=1)
    assert 'retry' in runplan.ctl_get(db, 'message')
    f.fail.clear()
    runplan.retry_batch(db, 'w1-b01')
    assert r.run(wave=1, batches=1)['state'] == 'ok'


def test_skip_step(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    runplan.skip_step(db, 'w1-b01', 'osm')
    r.run(wave=1, batches=1)
    assert 'osm' not in [c[1] for c in f.calls]


def test_stop_file_between_steps(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    r.on_step = lambda run: (run.run_dir / 'STOP').write_text('') if len(f.calls) == 3 else None
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'stopped' and len(f.calls) == 3
    assert runplan.ctl_get(db, 'state') == 'stopped'


def test_stop_rule_failure_share(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    b = geo.batches(db, 1)[0]
    slug = b['cities'][0]['slug']
    add_leads(db, slug, 10)
    for i in range(3):                                     # 30% > 20%
        core.record_failure(db, f'{slug}-{i:03d}', 'qualify', 'Timeout: x')
    rules = {x['key']: x for x in runplan.evaluate_stop_rules(db, b, None, {'usd_per_lead': 0.01})}
    assert not rules['failure_share']['ok'] and rules['failure_share']['value'] == 30.0
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'paused' and runplan.ctl_get(db, 'state') == 'paused'
    assert 'failing' in runplan.ctl_get(db, 'message')
    # the next batch is not started
    assert not any(c[0] == 'w1-b02' for c in f.calls)


def test_stop_rule_cost_per_lead(db):
    geo.build_plan(db, munis())
    b = geo.batches(db, 1)[0]
    add_leads(db, b['cities'][0]['slug'], 10)
    db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES('2026-12-01T10:00:00+00:00','x','m',1.0)")
    db.commit()
    rules = {x['key']: x for x in runplan.evaluate_stop_rules(db, b, '2026-12-01T00:00:00+00:00', {'usd_per_lead': 0.05})}
    assert rules['cost_per_lead']['value'] == 0.1 and not rules['cost_per_lead']['ok']   # 0.1 > 1.5 * 0.05
    rules = {x['key']: x for x in runplan.evaluate_stop_rules(db, b, '2026-12-01T00:00:00+00:00', {'usd_per_lead': 0.08})}
    assert rules['cost_per_lead']['ok']


def test_audit_hard_pauses(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    ad = f.adapters()
    ad['audit'] = lambda ctx: {'counts': {}, 'hard': 2}
    r.adapters = ad
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'paused' and 'hard' in runplan.ctl_get(db, 'message')


def test_budget_guard(db, tmp_path):
    f, r = setup_runner(db, tmp_path, budget_usd=0.5)
    ad = f.adapters()

    def spend(ctx):
        db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES(?,?,?,?)", (core.now(), 'x', 'm', 1.0))
        db.commit()
        return {}
    ad['classify'] = spend
    r.adapters = ad
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'paused' and 'budget' in runplan.ctl_get(db, 'message')
    assert 'qualify' not in [c[1] for c in f.calls]


def test_batch_budget(db, tmp_path):
    f, r = setup_runner(db, tmp_path, batch_budget_usd=0.5)
    ad = f.adapters()
    ad['classify'] = lambda ctx: (db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES(?,?,?,?)", (core.now(), 'x', 'm', 1.0)), db.commit(), {})[2]
    r.adapters = ad
    assert r.run(wave=1, batches=1)['state'] == 'paused'


def test_until_step_and_batches_limit(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    r.run(wave=1, batches=2, until_step='qualify')
    assert {c[0] for c in f.calls} == {'w1-b01', 'w1-b02'} and f.calls[-1][1] == 'qualify'
    assert 'channels' not in [c[1] for c in f.calls]


def test_done_cities_skipped(db, tmp_path):
    m = munis()
    m[0].update(ags='02000000', name='Hamburg')
    geo.build_plan(db, m)
    f = Fake(db)
    r = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=lambda *a: None)
    r.run(wave=1, batches=1, until_step='discover')
    assert 'hamburg' not in [c[2] for c in f.calls] and len(f.calls) == 10   # done city sits in its own batch


def test_dry_run_changes_nothing(db, tmp_path):
    geo.build_plan(db, munis())
    lines = []
    r = runplan.Runner(db, run_dir=tmp_path / 'run', out=lines.append, smoke=10)
    res = r.run(wave=1, batches=2, dry_run=True)
    assert res['dry_run'] and any('TOTAL' in l for l in lines) and any('smoke' in l for l in lines)
    assert db.execute('SELECT count(*) FROM run_state').fetchone()[0] == 0


def test_smoke_selection(db):
    add_leads(db, 'berlin', 30)
    db.execute("UPDATE leads SET excluded='closed' WHERE id='berlin-000'")
    db.execute("UPDATE leads SET research_status='qualify_done' WHERE id='berlin-001'")
    db.execute("UPDATE leads SET sample='pilot1' WHERE id='berlin-002'")
    db.commit()
    ids = runplan.select_smoke(db, 'berlin', 10)
    assert ids == [f'berlin-{i:03d}' for i in range(3, 13)]
    runplan.tag_smoke(db, 'berlin', 10)
    assert runplan.select_smoke(db, 'berlin', 10) == ids   # stable on resume


def test_smoke_step_runs_all_steps_and_checks_failure_rate(db, tmp_path):
    f, r = setup_runner(db, tmp_path, smoke=5)
    b = geo.batches(db, 1)[0]
    for c in b['cities']:
        add_leads(db, c['slug'], 12)
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'ok'
    rep = json.loads(core.rows(db, "SELECT report_json FROM run_state WHERE step='smoke'")[0]['report_json'])['result']
    assert rep['leads'] == 50 and set(rep['steps']) == set(runplan.SMOKE_STEPS)
    assert db.execute("SELECT count(*) FROM leads WHERE sample='smoke'").fetchone()[0] == 50
    # failure rate above 5% pauses
    f2, r2 = setup_runner(core.connect(tmp_path / 'z.sqlite'), tmp_path / 'z', smoke=5)
    db2 = r2.db
    for c in geo.batches(db2, 1)[0]['cities']:
        add_leads(db2, c['slug'], 12)
    ad = f2.adapters()

    def bad_qualify(ctx):
        for c in ctx.cities:
            core.record_failure(db2, f"{c['slug']}-000", 'qualify', 'Err: x')
        return {}
    ad['qualify'] = bad_qualify
    r2.adapters = ad
    assert r2.run(wave=1, batches=1)['state'] == 'paused' and 'smoke' in runplan.ctl_get(db2, 'message')


def test_step_constant_marks_scope():
    assert [s.name for s in runplan.STEPS if s.scope == 'city'] == ['discover', 'osm', 'directories', 'fill', 'classify']
    assert runplan.STEP_NAMES[5:9] == ('qualify', 'channels', 'guard1', 'deep')


# ---------------------------------------------------------------- R2: batches cut by estimated lead count
def _unit(pop, state='S', done=False):
    return {'est': geo.est_leads(pop), 'state': state, 'done': done}


def test_cut_units_target_overflow_and_own_batch():
    # 1.6 leads per 1,000: 1.5M = 2,400; 4M = 6,400 (own batch)
    units = [_unit(4_000_000), _unit(1_000_000), _unit(1_000_000), _unit(1_000_000), _unit(100_000)]
    assert geo.cut_units(units, 4000) == [1, 2, 2, 3, 3]
    assert geo.cut_units([_unit(10_000)] * 3, 4000) == [1, 1, 1]


def test_cut_units_state_change_closes_when_full_and_done_never_mixes():
    full = [_unit(1_700_000, 'A'), _unit(100_000, 'B')]            # 2,720 (68%) + B: below 75%, mixes
    assert geo.cut_units(full, 4000) == [1, 1]
    full = [_unit(1_900_000, 'A'), _unit(100_000, 'B')]            # 3,040 (76%): B starts a new batch
    assert geo.cut_units(full, 4000) == [1, 2]
    assert geo.cut_units([_unit(10_000, done=True), _unit(10_000)], 4000) == [1, 2]


def test_build_rows_default_target_hamburg_berlin():
    m = munis(3, 0)
    m[0]['population'] = 3_700_000
    rows = geo.build_rows(m, target=4000)
    assert [r['batch_no'] for r in rows if r['wave'] == 1] == [1, 2, 2]     # Berlin (~5.9k) alone, the other two together


def test_recut_only_not_started_and_stable(db):
    geo.build_plan(db, munis())
    b1 = [b for b in geo.batches(db, 1)]
    assert len(b1) == 3
    # w1-b01 has started; b02 and b03 have not
    runplan.sync_batch(db, b1[0])
    db.execute("UPDATE run_state SET status='done' WHERE batch_key='w1-b01' AND step='discover'")
    db.commit()
    keep = {c['ags']: (c['batch_no'], c['ord']) for c in b1[0]['cities']}
    rep = geo.recut_batches(db, target=1, per_1000=1.0)          # same signature as stored? no: new -> re-cut
    assert rep['changed'] and rep['version'] == 2
    after = geo.batches(db, 1)
    assert [(c['ags'], c['batch_no'], c['ord']) for c in after[0]['cities']] == [(a, *v) for a, v in keep.items()]
    assert all(len(b['cities']) == 1 for b in after[1:]) and after[1]['batch_no'] > 3   # new numbers, none reused
    assert [b['key'] for b in after[1:]][0] not in {b['key'] for b in b1}
    h = geo.plan_hash(db)
    assert geo.recut_batches(db, target=1, per_1000=1.0) == {'changed': False} and geo.plan_hash(db) == h
    assert geo.recut_batches(db, target=1, per_1000=1.0, force=True)['changed'] is False   # same cut: no change, no bump
    assert geo.build_plan(db, munis())['recut']['changed']                 # back to the default target: re-cut again
    assert geo.build_plan(db, munis())['recut'] == {'changed': False}      # same file, same settings: stable


def test_done_batches_never_recut(db):
    m = munis(3, 0)
    m[0].update(ags='02000000', name='Hamburg')
    geo.build_plan(db, m)
    d = [c for c in geo.batches(db, 1)[0]['cities']]
    assert d[0]['done'] == 1
    geo.recut_batches(db, target=1, per_1000=1.0)
    assert geo.batches(db, 1)[0]['cities'][0]['ags'] == '02000000'


# ---------------------------------------------------------------- M12 / workers / M11
def test_no_per_batch_export_step():
    assert 'export' not in runplan.STEP_NAMES and 'export' not in runplan.SMOKE_STEPS
    assert 'score' in runplan.STEP_NAMES and 'audit' in runplan.STEP_NAMES and 'report' in runplan.STEP_NAMES


def test_old_export_rows_do_not_block_batch_done(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    b = geo.batches(db, 1)[0]
    runplan.sync_batch(db, b)
    db.execute("INSERT INTO run_state(batch_key,ags,step,status) VALUES(?,?,?,'pending')", (b['key'], '', 'export'))
    db.execute("UPDATE run_state SET status='done' WHERE step!='export'")
    db.commit()
    assert runplan.batch_status(db, b) == 'done'


def test_workers_per_step_are_passed(db, tmp_path, monkeypatch):
    seen = {}
    import inspect
    from lead_scraper import pipeline
    q_params = set(inspect.signature(pipeline.step_qualify).parameters)
    d_params = set(inspect.signature(pipeline.step_deep).parameters)
    monkeypatch.setattr(pipeline, 'step_qualify', lambda db_, b, **kw: seen.setdefault('qualify', kw) or {})
    monkeypatch.setattr(pipeline, 'step_deep', lambda db_, b, **kw: seen.setdefault('deep', kw) or {})
    ctx = runplan.Ctx(db, 'k', [{'slug': 'a', 'ags': '1'}])
    runplan.ad_qualify(ctx)
    runplan.ad_deep(ctx)
    assert runplan.WORKERS == {'find_website': 32, 'crawl': 16, 'deep': 24, 'sync': 4}
    assert seen['qualify']['workers'] == 32 and seen['qualify']['crawl_workers'] == 16 and seen['qualify']['sync_workers'] == 4
    assert seen['deep']['workers'] == 24 and seen['deep']['sync_workers'] == 4
    assert {'workers', 'crawl_workers', 'sync_workers'} <= q_params and {'workers', 'sync_workers'} <= d_params


def test_custom_batch_of_existing_slugs_runs_open_and_dry_run(db, tmp_path):
    m = munis()
    m[0].update(ags='05315000', name='Köln')
    m[1].update(ags='05111000', name='Düsseldorf')
    geo.build_plan(db, m)
    add_leads(db, 'koeln', 3)
    db.execute("UPDATE leads SET research_status='deep_done' WHERE id='koeln-000'")
    db.commit()
    cb = runplan.custom_batch(db, 'rehearsal', ['koeln', 'duesseldorf'])
    assert [c['slug'] for c in runplan.open_cities(cb)] == ['koeln', 'duesseldorf']      # done cities are open here
    with pytest.raises(ValueError):
        runplan.custom_batch(db, 'x', ['nirgendwo'])
    lines = []
    r = runplan.Runner(db, run_dir=tmp_path / 'run', out=lines.append, from_step='qualify')
    res = r.run(dry_run=True, custom=[cb])
    assert res['dry_run'] and any('custom' in l for l in lines) and not any(' discover ' in l for l in lines)
    assert db.execute('SELECT count(*) FROM run_state').fetchone()[0] == 0
    f = Fake(db)
    r2 = runplan.Runner(db, run_dir=tmp_path / 'run2', adapters=f.adapters(), out=lambda *a: None, from_step='qualify')
    assert r2.run(custom=[cb])['state'] == 'ok'
    assert {c[1] for c in f.calls}.isdisjoint({'discover', 'osm', 'directories', 'fill', 'classify'})
    assert all(c[0] == 'rehearsal' for c in f.calls) and 'qualify' in {c[1] for c in f.calls}


def test_final_export_command_is_wired(db, monkeypatch, tmp_path):
    from lead_scraper import export
    got = {}
    monkeypatch.setattr(export, 'final_export', lambda db_, out, states, **kw: got.update(out=out, states=states, **kw))
    monkeypatch.setattr(core, 'connect', lambda *a, **k: db)
    assert runplan.main(['final-export', '--out', str(tmp_path / 'o'), '--states', 'hamburg,bayern', '--dry-run']) == 0
    assert got['states'] == ['hamburg', 'bayern'] and got['dry_run'] is True
