"""runplan score step: the whole-DB guard repairs run once per batch step (step_guard_batch), step_score per town without
its own guard; end state = the old per-town step_score(db, town) path."""
import json

import pytest

from lead_scraper import core, emailguess, pipeline, runplan

TOWNS = ['t1', 't2', 't3']
SHARED = '+49 30 5550100'


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv('LS_GUARD_MERGE', '0')
    monkeypatch.setenv('LS_REPORTS_DIR', str(tmp_path / 'reports'))
    monkeypatch.setattr(core, 'now', lambda: '2026-12-13T00:00:00+00:00')
    monkeypatch.setattr(emailguess.run_lead, '__defaults__', (True, lambda d: True))     # no DNS in tests


def _lead(db, i, town, name, website, phone=None):
    db.execute('INSERT INTO leads(id,name,website,main_phone,postcode,batch,research_status) '
               "VALUES(?,?,?,?,'10115',?,'deep_done')", (i, name, website, phone, town))


def _chan(db, lead, value):
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,status,source) VALUES(?,?,'phone',?,'office','confirmed','rule')",
               (core.ident(lead, 'phone', core.phone_key(value)), lead, value))


def _build(path):
    db = core.connect(path)
    for i, (town, name, dom) in enumerate([('t1', 'Muster Hausverwaltung GmbH', 'muster'),
                                            ('t2', 'Beispiel Immobilien GmbH', 'beispiel'),
                                            ('t3', 'Test Wohnungsbau GmbH', 'testwohn'),
                                            ('t3', 'Probe Verwaltung GmbH', 'probe')]):
        _lead(db, f'S{i}', town, name, f'https://{dom}.example', phone=SHARED if i == 0 else None)
        _chan(db, f'S{i}', SHARED)
        _chan(db, f'S{i}', f'+49 30 77700{i}')
    _lead(db, 'D1', 't2', 'Doppel Verwaltung GmbH', 'https://doppel.example', phone='+4949211123456')
    _chan(db, 'D1', '+4949211123456')
    _lead(db, 'N1', 't1', 'Leer Hausverwaltung GmbH', None)
    db.commit()
    return db


def _state(db):
    return {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t} ORDER BY 1')]
            for t in ('leads', 'channels', 'contacts', 'scores', 'facts')}


def _ctx(db, towns=TOWNS):
    return runplan.Ctx(db, 'b', [{'slug': t} for t in towns])


def test_ad_score_guards_once_and_scores_without_town_guard(tmp_path, monkeypatch):
    db = _build(tmp_path / 'a.sqlite')
    calls = []
    monkeypatch.setattr(pipeline, 'step_guard_batch', lambda d, b, rescan=False: calls.append(('batch', list(b))) or {t: {'g': t} for t in b})
    monkeypatch.setattr(pipeline, 'step_guard', lambda *a, **k: calls.append(('town',)) or {})
    monkeypatch.setattr(pipeline, 'step_score', lambda d, b, guard=True, **k: calls.append(('score', b, guard)) or {'n': b, 'guard': None})
    out = runplan.ad_score(_ctx(db))
    assert calls == [('batch', TOWNS)] + [('score', t, False) for t in TOWNS]
    assert {t: out[t]['guard'] for t in TOWNS} == {t: {'g': t} for t in TOWNS}      # report['guard'] still present


def test_ad_score_single_town(tmp_path, monkeypatch):
    db = _build(tmp_path / 'a.sqlite')
    monkeypatch.setattr(pipeline, 'step_guard_batch', lambda d, b, rescan=False: {'stopped': None})
    monkeypatch.setattr(pipeline, 'step_score', lambda d, b, guard=True, **k: {'guard': None})
    assert runplan.ad_score(_ctx(db, ['t1'])) == {'guard': {'stopped': None}}


def test_step_score_guard_flag(tmp_path):
    db = _build(tmp_path / 'a.sqlite')
    assert pipeline.step_score(db, 't1', guard=False)['guard'] is None
    assert pipeline.step_score(db, 't1')['guard'] is not None


def test_ad_score_equals_per_town_step_score(tmp_path):
    old, new = _build(tmp_path / 'old.sqlite'), _build(tmp_path / 'new.sqlite')
    r_old = {t: pipeline.step_score(old, t) for t in TOWNS}
    r_new = runplan.ad_score(_ctx(new))
    assert _state(old) == _state(new)
    assert old.execute("SELECT count(*) FROM scores").fetchone()[0] >= 4
    assert old.execute("SELECT main_phone FROM leads WHERE id='D1'").fetchone()[0] == '+49211123456'
    assert set(r_new) == set(TOWNS)
    for t in TOWNS:
        assert json.loads(json.dumps(r_new[t]['guard'], default=list)) == json.loads(json.dumps(r_old[t]['guard'], default=list))
        assert r_new[t]['email_guesses'] == r_old[t]['email_guesses']
