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
    assert runplan.WORKERS == {'find_website': 32, 'crawl': 16, 'deep': 24, 'sync': 32}
    assert seen['qualify']['workers'] == 32 and seen['qualify']['crawl_workers'] == 16 and seen['qualify']['sync_workers'] == 32
    assert seen['deep']['workers'] == 24 and seen['deep']['sync_workers'] == 32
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


# ---------------------------------------------------------------- source adapters, remainder, backup, offline
def gen_ctx(db, wave, ags='01000001', slug='gross0', county='01001'):
    return runplan.Ctx(db, 'k', [], {'slug': slug, 'ags': ags, 'wave': wave, 'county_ags': county, 'name': 'X'})


def test_adapters_generic_municipality(db, monkeypatch):
    from lead_scraper import directories, discovery, osm
    calls = []
    monkeypatch.setattr(directories, 'run_national', lambda db_, refresh=False, **kw: calls.append(('national', refresh)) or {'members': 1})
    monkeypatch.setattr(directories, 'apply_to_municipality', lambda db_, ags: calls.append(('apply', ags)) or {})
    monkeypatch.setattr(discovery, 'run_municipality', lambda db_, ags, **kw: calls.append(('disc', ags)) or {'n': 1})
    monkeypatch.setattr(osm, 'run_area', lambda db_, key, **kw: calls.append(('osm', key, kw.get('waves'))) or {})
    monkeypatch.setattr(runplan, 'FORCE_NATIONAL', False)
    runplan.ad_discover(gen_ctx(db, 1))
    runplan.ad_discover(gen_ctx(db, 1, ags='01000002', slug='gross1'))
    assert [c for c in calls if c[0] == 'national'] == [('national', False)]            # once per Germany run
    assert calls.index(('national', False)) < calls.index(('disc', '01000001'))
    assert ('apply', '01000002') in calls
    runplan.FORCE_NATIONAL = True
    runplan.ad_discover(gen_ctx(db, 1))
    runplan.FORCE_NATIONAL = False
    assert [c for c in calls if c[0] == 'national'] == [('national', False), ('national', True)]
    runplan.ad_osm(gen_ctx(db, 2))
    assert ('osm', '01000001', None) in calls
    runplan.ad_osm(gen_ctx(db, 3, ags='20000001', county='20000'))
    r = runplan.ad_osm(gen_ctx(db, 3, ags='20000002', county='20000'))
    assert [c for c in calls if c[0] == 'osm' and c[1] == '20000'] == [('osm', '20000', (3,))]   # county queried once
    assert 'skipped' in r
    assert 'skipped' in runplan.ad_directories(gen_ctx(db, 1))


def test_adapters_legacy_city_keeps_pipeline_path(db, monkeypatch):
    from lead_scraper import pipeline
    seen = []
    monkeypatch.setattr(pipeline, 'step_discover', lambda db_, s: seen.append(('d', s)) or {})
    monkeypatch.setattr(pipeline, 'step_osm', lambda db_, s: seen.append(('o', s)) or {})
    monkeypatch.setattr(pipeline, 'step_directories', lambda db_, s, full=False: seen.append(('r', s)) or {})
    ctx = gen_ctx(db, 1, ags='02000000', slug='hamburg')
    runplan.ad_discover(ctx), runplan.ad_osm(ctx), runplan.ad_directories(ctx)
    assert seen == [('d', 'hamburg'), ('o', 'hamburg'), ('r', 'hamburg')]


def test_fill_disabled_by_default(db, monkeypatch):
    from lead_scraper import search
    monkeypatch.delenv('LS_FILL', raising=False)
    monkeypatch.setattr(search, 'discovery_gap_fill', lambda *a, **k: pytest.fail('search must not run'))
    assert 'fill disabled' in runplan.ad_fill(gen_ctx(db, 1))['skipped']
    assert runplan.fill_enabled() is False
    monkeypatch.setenv('LS_FILL', '1')
    assert runplan.fill_enabled() is True


def test_dry_run_has_no_adapter_missing_note(db, tmp_path, monkeypatch):
    monkeypatch.delenv('LS_FILL', raising=False)
    geo.build_plan(db, munis())
    lines = []
    runplan.Runner(db, run_dir=tmp_path / 'run', out=lines.append).run(wave=1, batches=1, dry_run=True)
    txt = '\n'.join(lines)
    assert 'adapter missing' not in txt and 'disabled' in txt


def hamburg_plan(db):
    m = munis()
    m[0].update(ags='02000000', name='Hamburg')
    geo.build_plan(db, m)
    add_leads(db, 'hamburg', 4)
    db.execute("UPDATE leads SET research_status='deep_done' WHERE id='hamburg-000'")
    db.commit()


def test_remainder_batch_first_idempotent_not_recut(db, tmp_path):
    hamburg_plan(db)
    assert runplan.ctl_get(db, 'custom:w1-r01') is None
    f = Fake(db)
    r = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=lambda *a: None)
    lines = []
    runplan.Runner(db, run_dir=tmp_path / 'r2', out=lines.append).run(wave=1, batches=2, dry_run=True)
    assert lines[2].startswith('w1-r01') and 'custom' in lines[2] and '~3 leads' in lines[2]
    assert runplan.ctl_get(db, 'custom:w1-r01') is None                      # a dry run stores nothing
    assert r.run(wave=1, batches=1)['state'] == 'ok'
    assert {c[0] for c in f.calls} == {'w1-r01'} and {c[1] for c in f.calls}.isdisjoint({'discover', 'osm', 'classify'})
    assert 'qualify' in {c[1] for c in f.calls}
    assert runplan.ctl_get(db, 'custom:w1-r01') == 'hamburg'
    db.execute("INSERT INTO leads(id,name,batch,research_status) VALUES('hamburg-new','Neu','hamburg','not_started')")
    db.commit()                                                              # later new lead: the done batch is not cut again
    assert runplan.remainder_batch(db) is None
    f.calls.clear()
    assert r.run(wave=1, batches=1)['state'] == 'ok' and all(c[0] != 'w1-r01' for c in f.calls)


def test_remainder_started_batch_keeps_its_slugs(db):
    hamburg_plan(db)
    b = runplan.remainder_batch(db)
    runplan.sync_batch(db, b)
    db.execute("UPDATE run_state SET status='done' WHERE step='qualify'")
    db.commit()
    again = runplan.remainder_batch(db)
    assert again and [c['slug'] for c in again['cities']] == ['hamburg'] and again['from_step'] == 'qualify'


def test_remainder_none_without_unresearched_or_when_in_rehearsal(db):
    hamburg_plan(db)
    db.execute("UPDATE leads SET research_status='deep_done'")
    db.commit()
    assert runplan.remainder_batch(db) is None
    db2_leads = "UPDATE leads SET research_status='not_started' WHERE id='hamburg-001'"
    db.execute(db2_leads)
    runplan.ctl_set(db, 'custom:rehearsal', 'hamburg')                       # claimed by an unfinished custom batch
    assert runplan.remainder_batch(db) is None


class FakeBackup:
    def __init__(self, rc=0, delay=0.0):
        import threading
        self.calls, self.rc, self.delay, self.running, self.max = [], rc, delay, 0, 0
        self.lock = threading.Lock()

    def __call__(self, tag=None):
        import time
        with self.lock:
            self.running += 1
            self.max = max(self.max, self.running)
        time.sleep(self.delay)
        self.calls.append(tag)
        with self.lock:
            self.running -= 1
        return self.rc


def test_backup_after_batch_wave_and_status(db, tmp_path):
    from lead_scraper import status
    geo.build_plan(db, munis())
    f = Fake(db)
    fb = FakeBackup(rc=2)
    r = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=lambda *a: None, backup_fn=fb)
    n1 = len(geo.batches(db, 1))
    assert r.run(wave=1)['state'] == 'ok'
    assert fb.calls == [f'w1-b{i:02d}' for i in range(1, n1 + 1)] + ['w1']
    assert fb.max == 1
    assert 'returned 2' in (tmp_path / 'run' / 'run.log').read_text()
    d = status.build(db, tmp_path / 'run')
    assert set(d['last_backup']) == {'at', 'ok'} and d['last_backup']['ok'] is False


def test_backup_never_two_at_once_and_daily(db, tmp_path):
    fb = FakeBackup(delay=0.05)
    b = runplan.Backups(fb)
    for t in ('a', 'b', None, None, 'c'):
        b.request(t)
    b.wait()
    while b.thread:
        b.wait()
    assert fb.max == 1 and fb.calls == ['a', 'b', None, 'c']                 # second untagged request not queued twice
    r = runplan.Runner(db, run_dir=tmp_path / 'run', backup_fn=fb)
    r._day = '2000-01-01'
    r.daily_backup()
    r.backups.wait()
    assert fb.calls[-1] is None and r._day != '2000-01-01'


def test_offline_timeout_pauses_step_and_resume_continues(db, tmp_path):
    from lead_scraper import crawl
    f, r = setup_runner(db, tmp_path)
    f.fail['qualify'] = crawl.OfflineTimeout('offline 30 min')
    res = r.run(wave=1, batches=1)
    assert res['state'] == 'paused'
    assert 'resume' in runplan.ctl_get(db, 'message') and runplan.ctl_get(db, 'state') == 'paused'
    row = core.rows(db, "SELECT * FROM run_state WHERE batch_key='w1-b01' AND step='qualify'")[0]
    assert row['status'] == 'paused'                                         # not failed
    assert runplan.batch_status(db, geo.batches(db, 1)[0]) == 'partial'
    f.fail.clear()
    for _ in range(runplan.MAX_ATTEMPTS + 1):                                # offline pauses never count towards give-up
        f.fail['qualify'] = crawl.OfflineTimeout('x')
        assert r.run(wave=1, batches=1)['state'] == 'paused'
    f.fail.clear()
    assert r.run(wave=1, batches=1)['state'] == 'ok'


def test_check_osm_wired(db, monkeypatch, tmp_path):
    from lead_scraper import osm
    geo.build_plan(db, munis())
    src = tmp_path / 'src.sqlite'
    import sqlite3
    sc = sqlite3.connect(src)
    db.backup(sc)
    sc.close()
    ro = core.connect(src)
    seen = {}
    monkeypatch.setattr(osm, 'run_area', lambda d, key, **kw: seen.update(key=key, kw=kw) or {'fetched': 5, 'by_municipality': {'1': {'fetched': 5}}})
    monkeypatch.setattr(osm, '_post', lambda q: {'elements': [{'tags': {'name': 'Kreis'}}]})
    out = runplan.check_osm(ro, '10001', sleep=lambda s: None)
    assert seen['key'] == '10001' and out['area_filter_matched'] is True and out['elements'] == 5


def test_recut_moves_done_cities_out_of_unstarted_batch():
    """An unstarted batch that once held done cities is still re-cut; the done cities get a batch of their own."""
    from lead_scraper import geo
    db = core.connect(':memory:')
    geo.ensure(db)
    rows = [('01000001', 'Big', 'X', 4_000_000, 1, 1, 1), ('01000002', 'Done', 'X', 500_000, 1, 1, 2),
            ('01000003', 'Mid1', 'X', 1_000_000, 1, 1, 3), ('01000004', 'Mid2', 'X', 1_000_000, 1, 1, 4)]
    cols = [r[1] for r in db.execute('PRAGMA table_info(municipalities)')]
    for ags, name, state, pop, wave, bno, ord_ in rows:
        vals = {'ags': ags, 'name': name, 'state': state, 'population': pop, 'wave': wave, 'batch_no': bno, 'ord': ord_,
                'slug': name.lower(), 'county_ags': ags[:5], 'done': 1 if name == 'Done' else 0}
        vals = {k: v for k, v in vals.items() if k in cols}
        db.execute(f"INSERT INTO municipalities({','.join(vals)}) VALUES({','.join('?' * len(vals))})", list(vals.values()))
    db.commit()
    rep = geo.recut_batches(db, target=4000, per_1000=1.6, force=True)
    assert rep['changed']
    bno = {r[0]: r[1] for r in db.execute('SELECT name, batch_no FROM municipalities')}
    assert bno['Done'] not in (bno['Big'], bno['Mid1'])          # done city alone
    assert bno['Big'] != bno['Mid1'] and bno['Mid1'] == bno['Mid2']  # Big (6.4k) alone, Mid1+Mid2 (3.2k) together


def test_default_is_direct_calls_and_env_batch_overrides(monkeypatch):
    import importlib
    from lead_scraper import batchrun
    monkeypatch.delenv('LS_BATCH', raising=False)
    try:
        importlib.reload(batchrun)
        assert batchrun.USE_BATCH == '0' and not batchrun.use_batch(1) and not batchrun.use_batch(100000)
        monkeypatch.setenv('LS_BATCH', '1')
        importlib.reload(batchrun)
        assert batchrun.use_batch(1)
        monkeypatch.setenv('LS_BATCH', 'auto')
        importlib.reload(batchrun)
        assert batchrun.use_batch(batchrun.BATCH_MIN_LEADS) and not batchrun.use_batch(1)
    finally:
        monkeypatch.delenv('LS_BATCH', raising=False)
        importlib.reload(batchrun)


def test_run_dir_and_sync_workers_env(monkeypatch, tmp_path):
    import importlib
    monkeypatch.setenv('LS_RUN_DIR', str(tmp_path / 'rd'))
    monkeypatch.setenv('LS_WORKERS_SYNC', '7')
    try:
        importlib.reload(runplan)
        assert runplan.RUN_DIR == tmp_path / 'rd' and runplan.WORKERS['sync'] == 7
    finally:
        monkeypatch.undo()
        importlib.reload(runplan)
    assert runplan.WORKERS['sync'] == 32


def test_sigusr1_stack_dump_is_python_level_and_lists_all_threads(tmp_path):
    import os
    import signal as sig
    import threading
    import time as t
    old = sig.getsignal(sig.SIGUSR1)
    stop = threading.Event()
    th = threading.Thread(target=stop.wait, name='worker-x', daemon=True)
    th.start()
    try:
        runplan._stack_dumps(tmp_path)
        os.kill(os.getpid(), sig.SIGUSR1)
        t.sleep(0.2)
        text = (tmp_path / 'stacks.log').read_text()
        assert 'stack dump' in text and 'worker-x' in text and 'test_sigusr1_stack_dump' in text
    finally:
        stop.set()
        sig.signal(sig.SIGUSR1, old)
        import faulthandler
        faulthandler.disable()


def test_resume_over_a_finished_batch_takes_no_new_backup(db, tmp_path):
    geo.build_plan(db, munis())
    f = Fake(db)
    fb = FakeBackup()
    r = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=lambda *a: None, backup_fn=fb)
    assert r.run(wave=1)['state'] == 'ok'
    r.backups.wait()
    n = len(fb.calls)
    b = geo.batches(db, 1)[0]
    r._do_batch(b, None, runplan.pilot_stats(db))        # what a resume does with a batch it passes
    r.backups.wait()
    assert len(fb.calls) == n


def test_default_backup_is_its_own_pinned_low_priority_process(monkeypatch):
    import subprocess
    seen = {}

    def run(cmd, **kw):
        seen['cmd'], seen['kw'] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(runplan.os, 'cpu_count', lambda: 16)
    assert runplan._default_backup()(tag='w1-b01') == 0
    cmd = seen['cmd']
    assert cmd[cmd.index('-m') + 1:] == ['lead_scraper.backup', 'run', '--tag', 'w1-b01']
    assert cmd[:3] == ['taskset', '-c', '12-15'] and 'nice' in cmd
    assert seen['kw']['start_new_session'] is True


def test_stop_does_not_wait_for_a_running_backup(db, tmp_path):
    import time
    fb = FakeBackup(delay=3.0)
    r = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=Fake(db).adapters(), out=lambda *a: None, backup_fn=fb)
    r.backups.request('w1-b01')
    r.backups.request('w1')
    r.stop = True
    t = time.monotonic()
    r._finish_backups()
    assert time.monotonic() - t < 1.0
    assert r.backups.thread.daemon


def _spend_rows(db):
    db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES(?,?,?,?)", (core.now(), 'x', 'm', 1.0))
    db.commit()


def test_clean_stop_and_resume_keep_run_started_at_and_budget(db, tmp_path):
    f, r = setup_runner(db, tmp_path, budget_usd=100)
    ad = f.adapters()

    def spend(ctx):
        _spend_rows(db)
        return {}
    ad['discover'] = spend
    r.adapters = ad
    r.on_step = lambda run: (run.run_dir / 'STOP').write_text('') if len(f.calls) == 2 else None
    assert r.run(wave=1, batches=1)['state'] == 'stopped'
    assert runplan.ctl_get(db, 'state') == 'stopped'
    started, rid = runplan.ctl_get(db, 'run_started_at'), runplan.ctl_get(db, 'run_id')
    spent = runplan.spent_since(db, started)
    assert spent >= 1
    r.on_step = None
    r.run(wave=1, batches=1, new_run=False)                      # `resume`
    assert runplan.ctl_get(db, 'run_started_at') == started and runplan.ctl_get(db, 'run_id') == rid
    assert runplan.spent_since(db, runplan.ctl_get(db, 'run_started_at')) >= spent
    r2 = runplan.Runner(db, run_dir=tmp_path / 'run', adapters=ad, out=lambda *a: None)
    db.execute("UPDATE run_state SET status='pending'"); runplan.ctl_set(db, 'state', 'stopped'); db.commit()
    r2.run(wave=1, batches=1)                                    # plain `run` after a stop is the same run too
    assert runplan.ctl_get(db, 'run_started_at') == started


def test_run_after_done_starts_a_new_run(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    runplan.ctl_set(db, 'run_started_at', '2026-01-01T00:00:00+00:00')
    runplan.ctl_set(db, 'state', 'done')
    db.commit()
    r.run(wave=1, batches=1)
    assert runplan.ctl_get(db, 'run_started_at') > '2026-01-01T00:00:00+00:00'


def test_new_run_flag_resets_and_resume_never_does(db, tmp_path):
    f, r = setup_runner(db, tmp_path)
    old = '2026-01-01T00:00:00+00:00'
    runplan.ctl_set(db, 'run_started_at', old)
    runplan.ctl_set(db, 'state', 'stopped')
    db.commit()
    r.run(wave=1, batches=1, new_run=False)
    assert runplan.ctl_get(db, 'run_started_at') == old
    runplan.ctl_set(db, 'state', 'stopped')
    db.commit()
    r.run(wave=1, batches=1, new_run=True)
    assert runplan.ctl_get(db, 'run_started_at') > old
    with pytest.raises(SystemExit):
        runplan.main(['resume', '--new-run'])
