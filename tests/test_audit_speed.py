"""audit / noinfo.find restricted to the audited leads, run_audit with a shared phone index: same results as before."""
import json

from lead_scraper import audit, core, noinfo, phone_repair, portals, sitelink

SHARED = '+49 30 5550100'


def _lead(db, i, batch, name, website=None, phone=None, email=None, status='deep_done'):
    db.execute('INSERT INTO leads(id,name,website,main_phone,general_email,postcode,batch,research_status) VALUES(?,?,?,?,?,?,?,?)',
               (i, name, website, phone, email, '10115', batch, status))


def _chan(db, lead, value, label='office', status='confirmed'):
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,status,source) VALUES(?,?,'phone',?,?,?,'rule')",
               (core.ident(lead, 'phone', core.phone_key(value) + label), lead, value, label, status))


def _build(path):
    db = core.connect(path)
    names = ['Muster Hausverwaltung GmbH', 'Beispiel Immobilien GmbH', 'Test Wohnungsbau GmbH', 'Probe Verwaltung GmbH']
    for i, n in enumerate(names):                       # one shared number over towns a (2 leads) and b (2 leads)
        _lead(db, f'S{i}', 'ab'[i // 2], n, f'https://dom{i}.example', phone=SHARED if i == 0 else None)
        _chan(db, f'S{i}', SHARED)
        _chan(db, f'S{i}', f'+49 30 77700{i}')
    _lead(db, 'B1', 'b', 'Bad Verwaltung GmbH', 'https://bad.example', phone='12345')       # phone defect
    _lead(db, 'N1', 'a', 'Leer Hausverwaltung GmbH')                                           # no information
    _lead(db, 'N2', 'b', 'Leer Immobilien GmbH')
    _lead(db, 'P1', 'a', 'Portal Verwaltung GmbH', 'https://www.berlin.de/firma', status='qualify_done')
    _lead(db, 'M1', 'b', 'Mail Verwaltung GmbH', email='info@mail.example', status='qualify_done')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,phone,status) VALUES('c1','S1','Max Muster','staff','030 1234567','found')")
    db.execute("INSERT INTO contacts(id,lead_id,person,role,phone,status) VALUES('c2','B1','Erika Probe','staff','12','found')")
    db.execute("INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES('pg','N2','https://x.example/impressum','impressum',?)",
               (json.dumps([{'id': 'b0', 'text': 'Leer Immobilien GmbH Impressum'}]),))
    db.commit()
    return db


def _old_find(db, lead_ids):
    """noinfo.find as it was: whole-DB scans, intersected with the ids at the end."""
    ids = set(lead_ids)
    if not ids:
        return set()
    have = {r['id'] for r in core.rows(db, 'SELECT id, website, main_phone, general_email FROM leads')
            if (r['main_phone'] or '').strip() or (r['general_email'] or '').strip()
            or ((r['website'] or '').strip() and not portals.is_city_portal(r['website']))}
    page_ids = {r['lead_id'] for r in core.rows(db, 'SELECT DISTINCT lead_id FROM pages')} & (ids - have)
    for l in core.rows(db, f"SELECT * FROM leads WHERE id IN ({','.join('?' * len(page_ids))})", list(page_ids)) if page_ids else []:
        if sitelink.confirm_domain(db, l):
            have.add(l['id'])
    have |= {r['lead_id'] for r in core.rows(
        db, "SELECT lead_id FROM contacts WHERE COALESCE(status,'found')='found' "
            "AND (TRIM(COALESCE(phone,''))!='' OR TRIM(COALESCE(email,''))!='')")}
    have |= {r['lead_id'] for r in core.rows(
        db, "SELECT lead_id FROM channels WHERE status='confirmed' AND label!='third_party' AND TRIM(COALESCE(value,''))!=''")}
    return ids - have


def _norm(res):
    return {k: v for k, v in res.items() if k != 'report'}


def test_noinfo_find_equals_old(tmp_path):
    db = _build(tmp_path / 'a.sqlite')
    all_ids = [r['id'] for r in core.rows(db, 'SELECT id FROM leads')]
    for ids in (all_ids, ['N1'], ['N1', 'N2', 'P1', 'M1'], [r['id'] for r in core.rows(db, "SELECT id FROM leads WHERE batch='b'")], [], ['nope']):
        assert noinfo.find(db, ids) == _old_find(db, ids)
    assert noinfo.find(db, ['N1', 'N2', 'P1', 'M1']) == {'N1', 'N2', 'P1'}
    big = [f'X{i}' for i in range(1000)] + ['N1']              # more ids than one chunk
    assert noinfo.find(db, big) == _old_find(db, big)


def test_noinfo_find_scans_only_given_leads(tmp_path, monkeypatch):
    db = _build(tmp_path / 'a.sqlite')
    seen = []
    real = portals.is_city_portal
    monkeypatch.setattr(portals, 'is_city_portal', lambda w: seen.append(w) or real(w))
    noinfo.find(db, ['P1'])
    assert seen == ['https://www.berlin.de/firma']


def test_audit_with_index_equals_without(tmp_path):
    db = _build(tmp_path / 'a.sqlite')
    out = tmp_path / 'r'
    for batch in ('a', 'b', 'a,b'):
        plain = audit.run_audit(db, batch, out_dir=out, tag='x')
        idx = phone_repair.SharedIndex(db)
        fast = audit.run_audit(db, batch, out_dir=out, tag='y', index=idx)
        assert _norm(plain) == _norm(fast)
    assert plain['counts']['2b'] == 4 and plain['counts']['1'] >= 2 and plain['counts']['6'] >= 1      # 'a,b' run


def test_shared_number_across_batches_and_refresh(tmp_path):
    db = _build(tmp_path / 'a.sqlite')
    idx = phone_repair.SharedIndex(db)
    res = audit.run_audit(db, 'a', write=False, index=idx)
    assert res['counts']['2b'] == 2                              # S0 and S1 of town a; S2 / S3 sit in town b
    db.execute("DELETE FROM channels WHERE lead_id IN ('S2','S3') AND value=?", (SHARED,))      # a repair in town b
    db.commit()
    stale = audit.run_audit(db, 'a', write=False, index=idx)
    assert stale['counts']['2b'] == 2                            # index not refreshed yet: still the old state
    idx.refresh(db, ['S2', 'S3'])
    fresh = audit.run_audit(db, 'a', write=False)
    assert _norm(audit.run_audit(db, 'a', write=False, index=idx)) == _norm(fresh)
    assert fresh['counts']['2b'] == 0


def test_audited_rows_keep_table_order(tmp_path):
    db = _build(tmp_path / 'a.sqlite')
    sel = {'S3': 1, 'S0': 1, 'B1': 1}
    got = audit._rows_of(db, "SELECT rowid AS _rid, * FROM channels WHERE kind='phone'", sel)
    want = [r for r in core.rows(db, "SELECT * FROM channels WHERE kind='phone'") if r['lead_id'] in sel]
    assert got == want and got
