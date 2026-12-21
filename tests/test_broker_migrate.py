"""data/recheck/broker_migrate.py: dry run counts on a tiny fixture, --write guards (placeholder firms only)."""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from lead_scraper import core
from test_broker import FILLER, flag, lead, page

SPEC = importlib.util.spec_from_file_location('broker_migrate', Path(__file__).resolve().parent.parent / 'data/recheck/broker_migrate.py')
bm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bm)


def make_db(tmp_path):
    p = tmp_path / 'm.sqlite'
    db = core.connect(p)
    lead(db, 'P1', 'Alpha Immobilienmakler', 'name', research_status='qualify_done')          # proven
    page(db, 'P1', 'home', 'https://a.de/', FILLER)
    lead(db, 'T1', 'Beta Immobilienmakler', 'name', research_status='qualify_done')           # thin -> suspect, D non_manager
    lead(db, 'S1', 'Gamma Immobilienmakler', 'website', research_status='qualify_done')       # suspect with segment -> fresh C
    page(db, 'S1', 'home', 'https://g.de/', FILLER)
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f','S1',2,?,'found','WEG','u','qualify')",
               (json.dumps({'segment': 'WEG'}),))
    lead(db, 'S2', 'Delta Immobilienmakler', 'website', research_status='deep_done')          # suspect, deep_done
    page(db, 'S2', 'home', 'https://d.de/', FILLER)
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f2','S2',2,?,'found','WEG','u','deep')",
               (json.dumps({'segment': 'WEG'}),))
    lead(db, 'H1', 'Muster Hausverwaltung')
    for i in ('P1', 'T1', 'S1', 'S2'):
        db.execute("INSERT INTO scores(lead_id, tier, fit, call_notes) VALUES(?, 'D', 0, 'alt')", (i,))
    db.execute("INSERT INTO scores(lead_id, tier, fit, call_notes) VALUES('H1', 'C', 7, 'unberührt')")
    db.commit()
    db.close()
    return p


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def test_dry_run_counts_and_plan_file(tmp_path):
    p = make_db(tmp_path)
    before = sha(p)
    plan = tmp_path / 'plan.jsonl'
    out = bm.dry_run(p, plan)
    assert out['flagged_active'] == 4 and out['proven'] == 1 and out['suspect'] == 3
    assert out['suspect_fresh_tier'] == {'D': 1, 'C': 2} and out['suspect_status'] == {'qualify_done': 2, 'deep_done': 1}
    assert out['deep_needed'] == 1 and out['deep_cost_full_usd'] == 0.06 and out['deep_cost_light_usd'] == 0.04
    assert out['suspect_by_reason'] == {'thin_pages': 1, 'arm': 2} and out['never_classified_flagged'] == 4
    rows = {json.loads(l)['lead_id']: json.loads(l) for l in plan.read_text().splitlines()}
    assert rows['S1']['needs_deep'] is True and rows['S2']['needs_deep'] is False
    assert rows['P1']['new_state'] == 'proven' and rows['P1']['fresh_tier'] is None
    assert set(rows['S1']) == {'lead_id', 'source', 'old_state', 'new_state', 'codes', 'old_tier', 'fresh_tier',
                               'research_status', 'needs_deep'}
    assert sha(p) == before                                     # nothing written (WAL/shm aside, main file untouched)


def test_write_refused_without_both_flags(tmp_path, capsys):
    p = make_db(tmp_path)
    before = sha(p)
    for flags in ([], ['--yes-i-have-approval'], ['--snapshot-done']):
        assert bm.main(['--db', str(p), '--write', *flags]) == 2
    assert sha(p) == before
    names = {r[0] for r in core.connect(p).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert bm.SNAP_LEADS not in names


def test_write_run_on_fixture(tmp_path):
    p = make_db(tmp_path)
    log = tmp_path / 'log.jsonl'
    res = bm.write_run(p, log)
    assert res['proven'] == 1 and res['suspect'] == 3 and res['non_affected_scores_hash_unchanged']
    db = core.connect(p)
    st = {r['id']: r['broker_state'] for r in core.rows(db, 'SELECT id, broker_state FROM leads')}
    assert st == {'P1': 'proven', 'T1': 'suspect', 'S1': 'suspect', 'S2': 'suspect', 'H1': None}
    tiers = {r['lead_id']: r['tier'] for r in core.rows(db, 'SELECT lead_id, tier FROM scores')}
    assert tiers['P1'] == 'D' and tiers['T1'] == 'D' and tiers['S1'] == 'C' and tiers['S2'] == 'C' and tiers['H1'] == 'C'
    assert db.execute("SELECT call_notes FROM scores WHERE lead_id='H1'").fetchone()[0] == 'unberührt'
    assert db.execute(f'SELECT count(*) FROM {bm.SNAP_LEADS}').fetchone()[0] == 4
    assert db.execute(f'SELECT tier FROM {bm.SNAP_SCORES} WHERE lead_id=?', ('S1',)).fetchone()[0] == 'D'
    assert db.execute('SELECT count(*) FROM facts').fetchone()[0] == 2                       # facts never deleted
    assert len(log.read_text().splitlines()) == 4
    with pytest.raises(SystemExit):                                                          # snapshot exists: no second run
        bm.write_run(p, log)


def test_write_refused_when_db_is_locked(tmp_path):
    import sqlite3
    p = make_db(tmp_path)
    c = sqlite3.connect(p)
    c.execute('BEGIN IMMEDIATE')
    try:
        assert not bm._lock_free(p)
        with pytest.raises(SystemExit):
            bm.write_run(p, tmp_path / 'l.jsonl')
    finally:
        c.execute('ROLLBACK')
        c.close()
