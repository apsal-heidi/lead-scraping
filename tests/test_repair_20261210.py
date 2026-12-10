import json
import sqlite3

from lead_scraper import core, merge, repair_20261210 as rep


def _lead(db, i, name, batch='koeln', website='', phone='', status='deep_done', **kw):
    cols = {'id': i, 'name': name, 'batch': batch, 'research_status': status, 'website': website, 'city': 'Köln', 'postcode': '50667',
            'street': 'Hauptstr. 5', 'main_phone': phone, 'source': 'overture', 'source_ids': json.dumps([]), **kw}
    db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})", list(cols.values()))
    db.commit()


def _setup(tmp_path):
    db = core.connect(tmp_path / 'main.sqlite')
    _lead(db, 'r1', 'Zeta Hausverwaltung GmbH', phone='+4922111111')            # restored, genuine twin of r2 -> merged
    _lead(db, 'r2', 'Zeta Hausverwaltung', phone='+4922111111')
    _lead(db, 'r3', 'Omega Wohnen GmbH', phone='+4922222222')                   # restored, other firm sharing the phone -> note
    _lead(db, 'r4', 'Kappa Verwaltung GmbH', phone='+4922222222')
    _lead(db, 'm1', 'Lambda Wohnungsbaugenossenschaft eG', website='https://lambda.example')
    _lead(db, 'm2', 'Lambda Betreuungs GmbH', website='https://lambda.example')  # merged at 22:01, other legal entity
    _lead(db, 'm3', 'Sigma Immobilien GmbH', website='https://sigma.example')
    _lead(db, 'm4', 'SIGMA Immobilien GmbH', website='https://sigma.example')    # merged at 22:01, same firm -> stays
    snap = tmp_path / 'snap.sqlite'
    out = sqlite3.connect(snap)
    db.backup(out)
    out.close()
    ts = '2026-12-10T20:02:13+00:00'
    db.execute("UPDATE leads SET excluded='duplicate of r2', cluster_id='r2', updated_at=? WHERE id='r1'", (ts,))
    db.execute("UPDATE leads SET excluded='duplicate of r4', cluster_id='r4', updated_at=? WHERE id='r3'", (ts,))
    db.commit()
    for lo, su in (('m2', 'm1'), ('m4', 'm3')):
        merge.apply_merge(db, {'loser': lo, 'survivor': su, 'rule': 'domain+address', 'key': 'x'})
        db.execute('UPDATE leads SET updated_at=? WHERE id=?', ('2026-12-10T22:01:19+00:00', lo))
    db.commit()
    return db, snap


def test_dry_run_writes_nothing(tmp_path):
    db, snap = _setup(tmp_path)
    s = rep.run(db, snap, apply=False)
    assert (s['restored'], s['merged_properly'], s['noted_after_restore'], s['unmerged'], s['kept_merges']) == (2, 1, 1, 1, 1)
    assert db.execute("SELECT count(*) FROM leads WHERE excluded IS NOT NULL").fetchone()[0] == 4
    assert not (tmp_path / 'backup.sqlite').exists()


def test_apply_restores_merges_properly_unmerges_doubtful_and_notes(tmp_path):
    db, snap = _setup(tmp_path)
    s = rep.run(db, snap, apply=True, backup_path=tmp_path / 'backup.sqlite')
    assert (tmp_path / 'backup.sqlite').exists() and s['backup'].startswith('written')
    ex = dict(db.execute('SELECT id, excluded FROM leads').fetchall())
    assert ex['r3'] is None and ex['r4'] is None                       # restored, doubtful: no merge
    assert (ex['r1'] is None) != (ex['r2'] is None)                    # genuine twins: exactly one survives
    assert ex['m2'] is None and ex['m1'] is None                       # doubtful 22:01 merge undone
    assert ex['m4'] == 'duplicate of m3' and ex['m3'] is None          # same firm: merge kept
    pairs = {tuple(sorted(r)) for r in db.execute('SELECT lead_id, other_id FROM possible_duplicates')}
    assert pairs == {('r3', 'r4'), ('m1', 'm2')}
    assert db.execute("SELECT 1 FROM merge_block WHERE (lead_a='m1' AND lead_b='m2')").fetchone()
