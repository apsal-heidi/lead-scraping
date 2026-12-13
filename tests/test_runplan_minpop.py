"""--min-pop: towns below a population floor are left out of wave batches (placeholder towns only)."""
import pytest

from lead_scraper import core, geo, runplan


def munis():
    out = []
    for i in range(25):
        out.append({'ags': f'0{i + 1:07d}', 'name': f'Gross{i}', 'state': 'S', 'county_ags': f'0{i + 1:04d}', 'county': 'K',
                    'population': 900_000 - i * 10_000, 'postcode': None, 'lat': None, 'lon': None})
    for k, pops in enumerate(([5000, 4000], [9000], [1000, 800, 700])):
        for j, p in enumerate(pops):
            out.append({'ags': f'2{k}{j:06d}', 'name': f'Klein{k}{j}', 'state': 'S', 'county_ags': f'2{k}000', 'county': f'KK{k}',
                        'population': p, 'postcode': None, 'lat': None, 'lon': None})
    return out


@pytest.fixture(autouse=True)
def _target(monkeypatch):
    monkeypatch.setattr(geo, 'BATCH_TARGET', 14_500)


@pytest.fixture
def db(tmp_path):
    d = core.connect(tmp_path / 't.sqlite')
    runplan.ensure(d)
    geo.build_plan(d, munis())
    return d


class Fake:
    def __init__(self):
        self.calls = []

    def adapters(self):
        def mk(step):
            def fn(ctx):
                self.calls.append((ctx.batch_key, step, (ctx.city or {}).get('slug'), tuple(ctx.slugs)))
                return {'ok': True}
            return fn
        return {s: mk(s) for s in runplan.STEP_NAMES}


def runner(db, tmp_path, f, **kw):
    return runplan.Runner(db, run_dir=tmp_path / 'run', adapters=f.adapters(), out=kw.pop('out', lambda *a: None), **kw)


def w3_slugs(db, min_pop=0):
    return [c['slug'] for b in runplan.wave_batches(db, 3, min_pop) for c in b['cities']]


def test_filter_off_returns_batches_untouched(db):
    full = geo.batches(db, 3)
    assert len(full) == 1 and len(full[0]['cities']) == 6
    assert runplan.apply_min_pop(full, 0) is full


def test_filter_counts(db):
    b = runplan.apply_min_pop(geo.batches(db, 3), 5000)
    assert [len(x['cities']) for x in b] == [2] and b[0]['population'] == 14000 and b[0]['cities_all'] == 6
    assert len(b[0]['skip_ags']) == 4


def test_empty_batch_is_skipped(db):
    assert runplan.apply_min_pop(geo.batches(db, 3), 10_000) == []
    f = Fake()
    r = runner(db, db_path(db), f)
    assert r.run(wave=3, min_pop=10_000) == {'batches': 0} and not f.calls


def db_path(db):
    from pathlib import Path
    return Path(db.execute('PRAGMA database_list').fetchone()[2]).parent


def test_run_only_included_towns_batch_level_steps_too(db, tmp_path):
    f = Fake()
    r = runner(db, tmp_path, f)
    res = r.run(wave=3, min_pop=5000)
    assert res['state'] == 'ok'
    inc = set(w3_slugs(db, 5000))
    assert len(inc) == 2
    assert {c[2] for c in f.calls if c[2]} == inc                       # per-city steps: only included towns
    assert all(set(c[3]) == inc for c in f.calls if not c[2])           # batch-level steps: only their slugs
    assert [c[1] for c in f.calls if not c[2]] == list(runplan.STEP_NAMES[5:])
    b = runplan.wave_batches(db, 3, 5000)[0]
    assert runplan.batch_status(db, b) == 'done'                        # done with the small towns still untouched
    assert core.rows(db, "SELECT count(*) n FROM run_state WHERE status='pending'")[0]['n'] == 0


def test_done_ness_ignores_pending_rows_of_left_out_towns(db, tmp_path):
    f = Fake()
    runner(db, tmp_path, f).run(wave=3, min_pop=0, until_step='classify')          # all 6 towns through classify
    r = runner(db, tmp_path, f)
    # finish only the included towns: the other 4 keep pending rows? no: they are done; simulate a stale pending row
    db.execute("UPDATE run_state SET status='pending' WHERE ags IN (SELECT ags FROM municipalities WHERE population<5000)")
    db.commit()
    b_full = geo.batches(db, 3)[0]
    assert runplan.batch_status(db, b_full) != 'done'
    f.calls.clear()
    assert r.run(wave=3, min_pop=5000)['state'] == 'ok'
    assert {c[2] for c in f.calls if c[2]} == set()                    # nothing left for the included towns' city steps
    assert runplan.batch_status(db, runplan.wave_batches(db, 3, 5000)[0]) == 'done'
    assert runplan.batch_status(db, geo.batches(db, 3)[0]) != 'done'   # the left-out towns are still open


def test_persisted_value_reused_on_resume_and_zero_clears(db, tmp_path):
    f = Fake()
    runner(db, tmp_path, f).run(wave=3, min_pop=5000, until_step='classify')
    assert runplan.stored_min_pop(db) == 5000
    lines = []
    f.calls.clear()
    r = runner(db, tmp_path, f, out=lines.append)
    r.run(wave=3, new_run=False)                                        # resume without the flag
    assert r.min_pop == 5000 and any('min population 5,000: 2 of 6 towns in wave 3' in l for l in lines)
    assert not [c for c in f.calls if c[2]]                             # city steps already done: nothing new
    assert 'min population 5,000' in runplan.status_text(db)
    f.calls.clear()
    r2 = runner(db, tmp_path, f)
    r2.run(wave=3, min_pop=0, new_run=False)
    assert runplan.stored_min_pop(db) == 0 and 'min population' not in runplan.status_text(db)
    assert {c[2] for c in f.calls if c[2]} == {c['slug'] for c in geo.batches(db, 3)[0]['cities']} - set(w3_slugs(db, 5000))


def test_small_towns_come_back_and_batch_steps_rerun(db, tmp_path):
    f = Fake()
    runner(db, tmp_path, f).run(wave=3, min_pop=5000)
    f.calls.clear()
    runner(db, tmp_path, f).run(wave=3, min_pop=0, new_run=False)
    small = {c['slug'] for c in geo.batches(db, 3)[0]['cities']} - set(w3_slugs(db, 5000))
    assert {c[2] for c in f.calls if c[2]} == small
    batch_calls = [c for c in f.calls if not c[2]]
    assert [c[1] for c in batch_calls] == list(runplan.STEP_NAMES[5:])
    assert all(len(c[3]) == 6 for c in batch_calls)                     # batch-level steps cover the whole batch again


def test_dry_run_with_min_pop_counts_only_included_and_persists_nothing(db, tmp_path):
    lines = []
    r = runner(db, tmp_path, Fake(), out=lines.append)
    res = r.run(wave=3, dry_run=True, min_pop=5000)
    assert res['dry_run'] and any('2 cities' in l for l in lines) and any('min population 5,000' in l for l in lines)
    assert runplan.stored_min_pop(db) == 0
    assert db.execute('SELECT count(*) FROM run_state').fetchone()[0] == 0


def test_custom_batches_unaffected(db, tmp_path):
    cb = runplan.custom_batch(db, 'cust', ['klein00', 'klein20'])      # 5000 and 1000
    f = Fake()
    r = runner(db, tmp_path, f)
    runplan.ctl_set(db, 'min_pop', '5000')
    assert r.run(custom=[cb], min_pop=9000)['state'] == 'ok'
    assert {c[2] for c in f.calls if c[2]} == {'klein00', 'klein20'}
    assert runplan.stored_min_pop(db) == 5000                           # custom runs neither read nor write it


def test_status_json_uses_filtered_plan(db):
    from lead_scraper import status
    runplan.ctl_set(db, 'min_pop', '5000')
    w = {x['wave']: x for x in status.build(db)['plan']['waves']}
    assert w[3]['cities'] == 2
