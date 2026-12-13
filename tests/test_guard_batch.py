"""step_guard_batch (runplan guard1 / guard2): whole-DB repairs once per batch step, end state = the per-town loop."""
import json

import pytest

from lead_scraper import core, noinfo, phone_repair, pipeline, roles, runplan

TOWNS = ['t1', 't2', 't3', 't4']
SHARED = '+49 30 5550100'


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv('LS_GUARD_MERGE', '0')
    monkeypatch.setenv('LS_REPORTS_DIR', str(tmp_path / 'reports'))
    monkeypatch.setattr(core, 'now', lambda: '2026-12-13T00:00:00+00:00')      # updated_at must not differ by a second


def _lead(db, i, town, name, website, main_phone=None, status='qualify_done', email=None, postcode='10115'):
    db.execute('INSERT INTO leads(id,name,website,main_phone,postcode,batch,research_status,general_email) '
               'VALUES(?,?,?,?,?,?,?,?)', (i, name, website, main_phone, postcode, town, status, email))


def _chan(db, lead, value, label='office', status='confirmed'):
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,status,source) VALUES(?,?,'phone',?,?,?,'rule')",
               (core.ident(lead, 'phone', core.phone_key(value)), lead, value, label, status))


def _build(path):
    db = core.connect(path)
    # one number printed for 4 unrelated firms over 3 towns, on none of their own pages: shared-number rule
    for i, (town, name, dom) in enumerate([('t1', 'Alpha Wohnwerk', 'alpha'), ('t2', 'Bravo Haus', 'bravo'),
                                            ('t3', 'Cobalt Immo', 'cobalt'), ('t3', 'Delta Besitz', 'delta')]):
        _lead(db, f'S{i}', town, name, f'https://{dom}.example', main_phone=SHARED if i == 0 else None)
        _chan(db, f'S{i}', SHARED)
        _chan(db, f'S{i}', f'+49 30 77700{i}')
    # doubled country code in a main phone, a channel and a contact phone
    _lead(db, 'D1', 't4', 'Echo Verwaltung', 'https://echo.example', main_phone='+4949211123456', postcode='40210')
    _chan(db, 'D1', '+4949211123456')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,phone,status) VALUES('cD','D1','Max Muster','staff','x','+4949211123456','found')")
    # a role text that is only a qualification
    _lead(db, 'R1', 't2', 'Foxtrot Immobilien', 'https://fox.example', main_phone='+49 40 123456')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,status) VALUES('cR','R1','Erika Beispiel','staff','Dipl.-Ing.','found')")
    # no website / phone / e-mail: Excluded (t2, t4); one excluded lead that regained a phone (t3)
    _lead(db, 'N1', 't2', 'Golf Leer', None)
    _lead(db, 'N2', 't4', 'Hotel Leer', None)
    _lead(db, 'N3', 't3', 'India Leer', None, main_phone='+49 40 998877')
    db.execute("UPDATE leads SET excluded='no_information' WHERE id='N3'")
    db.commit()
    return db


def _state(db):
    out = {}
    for t, order in (('leads', 'id'), ('channels', 'id'), ('contacts', 'id')):
        out[t] = [tuple(r) for r in db.execute(f'SELECT * FROM {t} ORDER BY {order}')]
    return out


def _clean(rep):
    return json.loads(json.dumps(rep, default=list))


def test_batch_guard_equals_per_town_loop(tmp_path):
    old, new = _build(tmp_path / 'old.sqlite'), _build(tmp_path / 'new.sqlite')
    r_old = {s: pipeline.step_guard(old, s) for s in TOWNS}
    r_new = pipeline.step_guard_batch(new, TOWNS)
    assert _state(old) == _state(new)
    # the fixture really exercised the repairs
    assert old.execute("SELECT count(*) FROM channels WHERE label='third_party'").fetchone()[0] >= 1
    assert old.execute("SELECT main_phone FROM leads WHERE id='D1'").fetchone()[0] == '+49211123456'
    assert old.execute("SELECT excluded FROM leads WHERE id='N1'").fetchone()[0] == 'no_information'
    assert old.execute("SELECT excluded FROM leads WHERE id='N3'").fetchone()[0] is None
    assert old.execute("SELECT role_text FROM contacts WHERE id='cR'").fetchone()[0] != 'Dipl.-Ing.'
    # reports: same towns, same phone / no-information counts, roles counted once (first town) as in the loop
    assert set(r_new) == set(r_old)
    for s in TOWNS:
        assert _clean(r_new[s]['phones']) == _clean(r_old[s]['phones'])
        assert r_new[s]['no_information'] == r_old[s]['no_information']
        assert r_new[s]['merge'] == r_old[s]['merge']
    for s in TOWNS:
        assert r_new[s]['roles'] == r_old[s]['roles']


def test_order_dependent_shared_numbers_match_the_loop(tmp_path):
    """3 leads / 3 towns share a number: once town 1 relabelled its channel only 2 remain, so towns 2 and 3 keep theirs
    (per-town loop). The batch guard must reproduce that, not relabel everything at once."""
    def mk(path):
        db = core.connect(path)
        for i, t in enumerate(['t1', 't2', 't3']):
            _lead(db, f'S{i}', t, ['Alpha Wohnwerk', 'Bravo Haus', 'Cobalt Immo'][i], f'https://f{i}.example')
            _chan(db, f'S{i}', SHARED)
        db.commit()
        return db
    old, new = mk(tmp_path / 'a.sqlite'), mk(tmp_path / 'b.sqlite')
    for s in ['t1', 't2', 't3']:
        pipeline.step_guard(old, s)
    pipeline.step_guard_batch(new, ['t1', 't2', 't3'])
    assert _state(old) == _state(new)
    assert [r[0] for r in old.execute('SELECT label FROM channels ORDER BY lead_id')] == ['third_party', 'office', 'office']


def test_global_repairs_run_once_per_batch_step(tmp_path, monkeypatch):
    db = _build(tmp_path / 'c.sqlite')
    calls = {'roles': 0, 'noinfo': [], 'safety': [], 'index': 0}
    real_roles, real_noinfo, real_net = roles.repair, noinfo.apply, phone_repair.safety_net
    real_init = phone_repair.SharedIndex.__init__

    def roles_(*a, **k):
        calls['roles'] += 1
        return real_roles(*a, **k)

    def noinfo_(db_, batch=None, **k):
        calls['noinfo'].append(batch)
        return real_noinfo(db_, batch, **k)

    def net(db_, batch=None, **k):
        calls['safety'].append(batch)
        return real_net(db_, batch, **k)

    def init(self, db_):
        calls['index'] += 1
        real_init(self, db_)
    monkeypatch.setattr(roles, 'repair', roles_)
    monkeypatch.setattr(noinfo, 'apply', noinfo_)
    monkeypatch.setattr(phone_repair, 'safety_net', net)
    monkeypatch.setattr(phone_repair.SharedIndex, '__init__', init)
    rep = pipeline.step_guard_batch(db, TOWNS)
    assert calls['roles'] == 2 and calls['index'] == 1     # roles: the pass that fixes + the pass that finds nothing; index once
    assert calls['noinfo'] == [','.join(TOWNS)]
    assert calls['safety'] == TOWNS                                      # per-town phone repair still runs for every town
    assert list(rep) == TOWNS
    guard_log = (tmp_path / 'reports' / 'guard.log').read_text()
    assert guard_log.count('roles.repair') == 1


def test_shared_index_equals_shared_numbers_after_refresh(tmp_path):
    db = _build(tmp_path / 'd.sqlite')
    idx = phone_repair.SharedIndex(db)
    assert idx.shared()[0].keys() == phone_repair.shared_numbers(db)[0].keys() and idx.shared()[0]
    db.execute("UPDATE channels SET label='third_party' WHERE lead_id IN ('S0','S1')")
    db.execute("UPDATE leads SET main_phone=NULL WHERE id='S0'")
    db.commit()
    idx.refresh(db, ['S0', 'S1'])
    assert idx.shared()[0].keys() == phone_repair.shared_numbers(db)[0].keys() == set()


def test_single_town_and_merge_on_fall_back_to_step_guard(tmp_path, monkeypatch):
    db = _build(tmp_path / 'e.sqlite')
    seen = []
    monkeypatch.setattr(pipeline, 'step_guard', lambda db_, b, rescan=False: seen.append(b) or {'x': b})
    assert pipeline.step_guard_batch(db, ['t1']) == {'x': 't1'}
    monkeypatch.setenv('LS_GUARD_MERGE', '1')
    assert pipeline.step_guard_batch(db, ['t1', 't2']) == {'t1': {'x': 't1'}, 't2': {'x': 't2'}}
    assert seen == ['t1', 't1', 't2']


def test_ad_guard_uses_batch_guard(tmp_path, monkeypatch):
    db = _build(tmp_path / 'f.sqlite')
    got = []
    monkeypatch.setattr(pipeline, 'step_guard_batch', lambda db_, slugs, **k: got.append(list(slugs)) or {})
    ctx = runplan.Ctx(db, 'k', [{'slug': s} for s in TOWNS])
    runplan.ad_guard(ctx)
    assert got == [TOWNS]
