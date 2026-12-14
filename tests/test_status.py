import json
import subprocess

import pytest

from lead_scraper import core, geo, runplan, status
from tests.test_runplan import add_leads, munis


@pytest.fixture
def db(tmp_path):
    d = core.connect(tmp_path / 't.sqlite')
    runplan.ensure(d)
    geo.build_plan(d, munis())
    return d


def populated(db):
    slug = geo.batches(db, 1)[0]['cities'][0]['slug']
    add_leads(db, slug, 6)
    db.execute("UPDATE leads SET website='https://www.musterhausverwaltung-xyz.de', main_phone='+49 30 1234567', "
               "general_email='info@musterhausverwaltung-xyz.de', name='Muster Hausverwaltung Schmidt GmbH' WHERE id=?", (f'{slug}-000',))
    db.execute("INSERT INTO contacts(id,lead_id,person,phone,phone_type) VALUES('c1',?,'Hildegard Zimmermann','0171 5551234','mobile')", (f'{slug}-000',))
    db.execute("INSERT INTO usage(at,step,model,input_tokens,output_tokens,cost_usd,tool_calls) VALUES(?,?,?,?,?,?,?)",
               (core.now(), 'extract_qualify_batch', 'gpt-x', 100, 20, 0.5, 0))
    core.record_failure(db, f'{slug}-001', 'qualify', 'Timeout: Muster Hausverwaltung Schmidt GmbH not reachable')
    db.commit()


TOP = {'schema', 'generated_at', 'run', 'plan', 'batches', 'totals', 'cost', 'rates', 'timeline', 'stop_rules', 'errors', 'cities', 'last_backup'}


def test_schema_keys(db, tmp_path):
    populated(db)
    d = status.write(db, tmp_path / 'run')
    assert set(d) == TOP and d['schema'] == 1
    assert set(d['run']) == {'id', 'state', 'message', 'started_at', 'elapsed_s', 'current', 'active'}
    assert set(d['run']['current']) == {'batch', 'wave', 'step', 'city', 'step_started_at'}
    assert set(d['plan']) == {'waves', 'batches_total', 'batches_done', 'steps_order'}
    assert set(d['plan']['waves'][0]) == {'wave', 'label', 'batches', 'batches_done', 'cities', 'cities_done', 'population', 'population_done'}
    assert set(d['batches'][0]) == {'key', 'wave', 'status', 'cities', 'population', 'started_at', 'finished_at', 'seconds', 'leads', 'cost_usd', 'steps'}
    assert set(d['totals']) == {'candidates', 'leads', 'excluded', 'by_tier', 'by_status', 'excluded_by_reason', 'with_direct_contact', 'with_website'}
    assert set(d['totals']['by_status']) == {'not_started', 'qualify_done', 'deep_done', 'failed'}
    assert set(d['cost']) == {'usd_total', 'budget_usd', 'by_step', 'by_model', 'tokens_in', 'tokens_out', 'tokens_cached',
                              'web_searches', 'batch_requests', 'sync_requests', 'usd_per_lead'}
    assert set(d['rates']) == {'leads_per_hour', 'usd_per_hour', 'eta_s', 'eta_basis'}
    assert set(d['timeline'][0]) == {'t', 'leads', 'usd', 'tokens'}
    assert set(d['cities'][0]) == {'name', 'slug', 'state', 'population', 'wave', 'batch', 'status', 'leads', 'by_tier'}
    assert d['cost']['batch_requests'] == 1 and d['totals']['by_status']['failed'] == 1 and d['totals']['with_direct_contact'] == 1
    assert (tmp_path / 'run' / 'status.json').exists()


def test_timeline_capped(db):
    for i in range(30):
        db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES(?,?,?,?)", (f'2026-0{1 + i // 10}-0{1 + i % 9}T10:00:00+00:00', 'x', 'm', 1.0))
    db.commit()
    from datetime import datetime, timezone
    tl = status._timeline(db, '', datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert 0 < len(tl) <= status.MAX_TIMELINE


def test_privacy_clean_json_passes(db, tmp_path):
    populated(db)
    text = json.dumps(status.build(db, tmp_path))
    assert status.privacy_scan(text, db) == []


@pytest.mark.parametrize('leak', ['Muster Hausverwaltung Schmidt GmbH', 'Hildegard Zimmermann', 'info@musterhausverwaltung-xyz.de',
                                  'musterhausverwaltung-xyz.de', '030 1234567', '+49 30 1234567', '4930 1234567',
                                  'x 301234567 y', 'https://example.org', 'a1b2c3d4e5f6a7b8c9d0'])
def test_privacy_scan_catches_leaks(db, leak):
    populated(db)
    base = json.dumps({'cities': ['Berlin'], 'n': 5})
    hits = status.privacy_scan(base[:-1] + f', "x": "{leak}"' + '}', db)
    assert hits, leak


def test_privacy_scan_no_false_hit_on_city_substring(db):
    add_leads(db, 'x', 1)
    db.execute("UPDATE leads SET name='Frank' WHERE id='x-000'")
    db.commit()
    assert status.privacy_scan(json.dumps({'c': 'Frankfurt am Main'}), db) == []



def test_privacy_scan_ignores_json_keys(db):
    add_leads(db, 'x', 1)
    db.execute("UPDATE leads SET name='Quixotel' WHERE id='x-000'")
    db.commit()
    assert status.privacy_scan(json.dumps({'stop_rules': [{'quixotel': 0.03, 'limit': 0.05}]}), db) == []
    assert status.privacy_scan(json.dumps({'x': 'Quixotel'}), db)              # as a value it is still a hit

def test_write_refuses_on_hit(db, tmp_path, monkeypatch):
    populated(db)
    monkeypatch.setattr(status, 'build', lambda *a, **k: {'oops': 'Muster Hausverwaltung Schmidt GmbH'})
    with pytest.raises(RuntimeError, match='privacy'):
        status.write(db, tmp_path / 'run')
    assert not (tmp_path / 'run' / 'status.json').exists()


# ---------------------------------------------------------------- publisher (local bare repo, no network)
def git(*a, cwd=None):
    return subprocess.run(['git', *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    r = tmp_path / 'remote.git'
    git('init', '-q', '--bare', '-b', 'main', str(r))
    return str(r)


@pytest.fixture
def dash(tmp_path):
    d = tmp_path / 'dashboard'
    (d / 'js').mkdir(parents=True)
    (d / 'index.html').write_text('<html>v1</html>')
    (d / 'js' / 'app.js').write_text('1')
    (d / 'secret.env').write_text('KEY=1')
    (d / '.hidden.js').write_text('x')
    (d / 'notes.py').write_text('x')
    return d


def log(remote):
    return git('--git-dir', remote, 'log', '--format=%s', 'main').split('\n')


def files(remote):
    return set(git('--git-dir', remote, 'ls-tree', '-r', '--name-only', 'main').split('\n'))


def test_allowlist_files(dash):
    assert set(status.allowed_files(dash)) == {'index.html', 'js/app.js'}


def test_publish_allowlist_history_and_throttle(db, tmp_path, remote, dash):
    populated(db)
    rd = tmp_path / 'run'
    kw = dict(run_dir=rd, repo_url=remote, dashboard_dir=dash, throttle_s=600)
    r = status.publish(db, now=1000.0, **kw)
    assert r['pushed'], r
    assert files(remote) == {'index.html', 'js/app.js', 'status.json', '.nojekyll'}   # nothing but the allowlist
    assert len(log(remote)) == 2 and log(remote)[0].startswith('status ') and log(remote)[1].startswith('site ')
    # throttled
    assert status.publish(db, now=1100.0, **kw) == {'pushed': False, 'skipped': 'throttled'}
    # nothing changed after the throttle: no push, no commit
    assert status.publish(db, now=2000.0, **kw)['skipped'] == 'unchanged'
    # status changes: the single status commit is amended, history stays at 2 commits
    db.execute("INSERT INTO usage(at,step,model,cost_usd) VALUES(?,?,?,?)", (core.now(), 'x', 'm', 2.0))
    db.commit()
    assert status.publish(db, now=3000.0, **kw)['pushed']
    assert len(log(remote)) == 2
    assert json.loads(git('--git-dir', remote, 'show', 'main:status.json'))['cost']['usd_total'] >= 2.5
    # dashboard changes: one new site commit, status commit stays on top
    (dash / 'index.html').write_text('<html>v2</html>')
    assert status.publish(db, now=4000.0, **kw)['pushed']
    lg = log(remote)
    assert len(lg) == 3 and lg[0].startswith('status ') and lg[1].startswith('site ')
    assert git('--git-dir', remote, 'show', 'main:index.html') == '<html>v2</html>'


def test_publish_refuses_on_privacy_hit(db, tmp_path, remote, dash, monkeypatch):
    populated(db)
    monkeypatch.setattr(status, 'build', lambda *a, **k: {'x': 'Hildegard Zimmermann'})
    r = status.publish(db, run_dir=tmp_path / 'run', repo_url=remote, dashboard_dir=dash, now=1000.0)
    assert not r['pushed'] and 'privacy' in r['error']
    assert git('--git-dir', remote, 'rev-list', '--all', '--count') == '0'


def test_publish_repo_not_found_does_not_crash(db, tmp_path, dash):
    r = status.publish(db, run_dir=tmp_path / 'run', repo_url=str(tmp_path / 'nope.git'), dashboard_dir=dash, now=1000.0)
    assert not r['pushed'] and 'not found' in r['error']


def _two_cities(db):
    cs = geo.batches(db, 1)[0]['cities']
    a, b = cs[0]['slug'], cs[1]['slug']
    add_leads(db, a, 4)
    add_leads(db, b, 3)
    other = geo.batches(db, 2)[0]['cities'][0]['slug']
    add_leads(db, other, 5)
    db.execute("INSERT INTO usage(at,step,model,input_tokens,output_tokens,cost_usd,tool_calls) VALUES(?,?,?,?,?,?,?)",
               (core.now(), 'extract_qualify_batch', 'gpt-x', 100, 20, 0.5, 0))
    core.record_failure(db, f'{other}-001', 'qualify', 'Timeout')
    runplan.ctl_set(db, 'custom:rehearsal', f'{a},{b}')
    runplan.ctl_set(db, 'run_started_at', '2020-01-01T00:00:00+00:00')
    runplan.ctl_set(db, 'current', json.dumps({'batch': 'rehearsal', 'wave': 0, 'step': 'qualify', 'city': a}))
    db.commit()
    return a, b


def test_custom_current_batch_does_not_crash(db, tmp_path):
    _two_cities(db)
    d = status.write(db, tmp_path / 'run')
    assert d['run']['current']['batch'] == 'rehearsal'
    assert any(b['key'] == 'rehearsal' for b in d['batches'])
    runplan.ctl_set(db, 'current', json.dumps({'batch': 'no-such-batch'}))
    db.commit()
    assert status.build(db)['stop_rules'] == []                     # unknown key: graceful


def test_scoped_build_counts_only_scope(db, tmp_path):
    a, b = _two_cities(db)
    full = status.build(db)
    d = status.write(db, tmp_path / 'run', scope='rehearsal')
    assert d['totals']['leads'] == 7 and full['totals']['leads'] == 12
    assert {c['slug'] for c in d['cities']} == {a, b}
    assert [x['key'] for x in d['batches']] == ['rehearsal']
    assert len(d['plan']['waves']) == 1 and d['plan']['batches_total'] == 1 and d['plan']['waves'][0]['label'] == 'Rehearsal'
    assert d['totals']['by_status']['failed'] == 0 and full['totals']['by_status']['failed'] == 1
    assert d['cost']['usd_total'] == 0.5


def test_scope_env_var(db, monkeypatch):
    _two_cities(db)
    monkeypatch.setenv('LS_STATUS_SCOPE', 'rehearsal')
    assert status.build(db)['totals']['leads'] == 7


def test_unscoped_build_still_works(db):
    _two_cities(db)
    d = status.build(db)
    assert d['totals']['leads'] == 12 and len(d['plan']['waves']) == 3


def test_run_id_is_not_a_lead_id(db, tmp_path):
    runplan.ctl_set(db, 'run_id', '8a4f582d7a0c94217c44')
    db.commit()
    status.write(db, tmp_path / 'run')


def test_custom_batch_finished_before_run_start_is_hidden(db, tmp_path):
    _two_cities(db)
    db.execute("INSERT OR REPLACE INTO run_state(batch_key, ags, step, status, started_at, finished_at) "
               "VALUES ('rehearsal', '', 'report', 'done', '2026-12-10T18:00:00+00:00', '2026-12-10T18:09:00+00:00')")
    runplan.ctl_set(db, 'run_started_at', '2026-12-11T00:00:00+00:00')
    db.commit()
    assert not any(b['key'] == 'rehearsal' for b in status.build(db)['batches'])     # finished before this run: hidden
    runplan.ctl_set(db, 'run_started_at', '2026-12-10T17:00:00+00:00')
    db.commit()
    assert any(b['key'] == 'rehearsal' for b in status.build(db)['batches'])         # finished during this run: listed


def test_privacy_scan_single_first_name_is_not_a_person_hit(db):
    populated(db)
    db.execute("INSERT INTO contacts(id, lead_id, person) VALUES ('c-x', (SELECT id FROM leads LIMIT 1), 'Sebastian')")
    db.commit()
    assert status.privacy_scan(json.dumps({'cities': ['Sankt Sebastian']}), db) == []


def test_privacy_scan_one_word_lead_name_equal_to_place_name_word(db):
    populated(db)
    m = db.execute('SELECT name FROM municipalities LIMIT 1').fetchone()[0]
    db.execute("UPDATE municipalities SET name=? WHERE name=?", (m + ' am Testfluss', m))
    db.execute("UPDATE leads SET name='Testfluss' WHERE id=(SELECT id FROM leads LIMIT 1 OFFSET 1)")
    db.execute("UPDATE leads SET name='Testfluss Verwaltung GmbH' WHERE id=(SELECT id FROM leads LIMIT 1 OFFSET 2)")
    db.commit()
    assert status.privacy_scan(json.dumps({'cities': [m + ' am Testfluss']}), db) == []
    assert status.privacy_scan(json.dumps({'x': 'Testfluss Verwaltung GmbH'}), db) != []   # full firm names still hit


def test_privacy_scan_lead_name_inside_a_place_name(db):
    populated(db)
    m = db.execute('SELECT name FROM municipalities LIMIT 1').fetchone()[0]
    db.execute("UPDATE municipalities SET name=? WHERE name=?", ('Testheim an der Testach', m))
    db.execute("UPDATE leads SET name='An Der Testach' WHERE id=(SELECT id FROM leads LIMIT 1 OFFSET 1)")
    db.execute("UPDATE leads SET name='Testach Hausverwaltung GmbH' WHERE id=(SELECT id FROM leads LIMIT 1 OFFSET 2)")
    db.commit()
    assert status.privacy_scan(json.dumps({'cities': ['Testheim an der Testach']}), db) == []
    assert status.privacy_scan(json.dumps({'x': 'Testach Hausverwaltung GmbH'}), db) != []


def test_privacy_scan_own_vocabulary_word_is_not_a_lead_name_hit(db):
    populated(db)
    db.execute("UPDATE leads SET name='Research' WHERE id=(SELECT id FROM leads LIMIT 1)")
    db.execute("UPDATE leads SET name='Quixotel' WHERE id=(SELECT id FROM leads LIMIT 1 OFFSET 1)")
    db.execute("UPDATE leads SET name='Muster Hausverwaltung' WHERE id=(SELECT id FROM leads LIMIT 1 OFFSET 2)")
    db.commit()
    own = json.dumps({'eta_basis': '10912 leads still to research in wave 3 (pilot density 3.0 per 1,000 inhabitants)'})
    assert status.privacy_scan(own, db) == []
    assert status.privacy_scan(json.dumps({'x': 'Quixotel'}), db) != []
    assert status.privacy_scan(json.dumps({'x': 'Muster Hausverwaltung'}), db) != []
