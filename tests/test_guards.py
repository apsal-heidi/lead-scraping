"""Live-path phone guards, the pipeline safety net and the audit gate (8 Dec validation defects must not come back)."""
import json
from pathlib import Path

from lead_scraper import audit, channels, core, discovery, osm, phone_repair, pipeline
from test_osm import addr, el, HH


def _lead(db, lid, name, website=None, phone=None, pc='50937', batch='k', **kw):
    db.execute("INSERT INTO leads(id,name,website,main_phone,postcode,batch,city,research_status) VALUES(?,?,?,?,?,?,?,?)",
               (lid, name, website, phone, pc, batch, kw.get('city', 'Köln'), kw.get('status', 'deep_done')))
    db.commit()


def _page(db, lid, kind, blocks, url):
    pid = core.ident(lid, url)
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (pid, lid, url, kind, json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(blocks)])))
    db.commit()
    return pid


# ---- ingest: every source goes through core.clean_phone_value
def test_clean_phone_value_gate():
    cv = core.clean_phone_value
    assert cv('+4949 221 123456', '50667') == '+49 221 123456'
    assert cv('+49 (0) 40 123456') == '+49 40 123456'
    assert cv('+49 0221 123456') == '+49 221 123456'
    assert cv('01.04.2023') is None and cv('97 42 12') is None and cv('4910469') is None and cv('') is None
    assert cv('04921 123456', '26721') == '04921 123456'


def test_osm_import_normalises_and_skips_bad_first_phone():
    e = el(9, {'office': 'property_management', 'name': 'Rhein Hausverwaltung', 'phone': '+4949 221 123456',
               **addr(pc='50667')})
    assert osm.to_lead(e, HH, 'k')['main_phone'] == '+49 221 123456'
    e2 = el(10, {'office': 'property_management', 'name': 'Elbe Hausverwaltung', 'phone': '01.04.2023;+49 (0) 40 555666',
                 **addr(pc='20095')})
    assert osm.to_lead(e2, HH, 'k')['main_phone'] == '+49 40 555666'


def test_upsert_gate_covers_places_directory_and_search_rows(tmp_path):
    db = core.connect(tmp_path / 'u.sqlite')
    rows = []
    for i, raw in enumerate(['+49 (0) 40 123456', '01.04.2023', '+4949 40 765432', '97 42 12']):
        rows.append({'id': f'u{i}', 'name': f'Firma {i}', 'street': None, 'postcode': '20095', 'city': 'Hamburg', 'state': 'HH',
                     'website': f'https://f{i}.de', 'main_phone': raw, 'general_email': None, 'lat': None, 'lon': None,
                     'category': None, 'source': 'directory', 'source_ids': '[]', 'raw_json': '{}', 'wave': 1, 'batch': 'k'})
    discovery.upsert_leads(db, rows)
    got = dict(db.execute('SELECT id, main_phone FROM leads').fetchall())
    assert got == {'u0': '+49 40 123456', 'u1': None, 'u2': '+49 40 765432', 'u3': None}


def test_apply_fills_never_writes_dates_or_doubled_codes(tmp_path):
    db = core.connect(tmp_path / 'f.sqlite')
    _lead(db, 'L', 'Delseit Hausverwaltung GmbH', 'https://delseit.de', None)
    for i, (v, lab) in enumerate([('01.04.2023', 'office'), ('+4949 221 123456', 'office')]):
        db.execute("INSERT INTO channels(id,lead_id,kind,value,label,status,source) VALUES(?,?,?,?,?,'confirmed','rule')",
                   (f'c{i}', 'L', 'phone', v, lab))
    db.commit()
    channels.apply_fills(db, 'L')
    assert db.execute("SELECT main_phone FROM leads WHERE id='L'").fetchone()[0] == '+49 221 123456'


def test_scan_never_stores_date_or_dpo_number(tmp_path):
    db = core.connect(tmp_path / 's.sqlite')
    _lead(db, 'L', 'Delseit Hausverwaltung GmbH', 'https://delseit.de', '+49 221 4758013')
    _page(db, 'L', 'impressum', ['Delseit Hausverwaltung GmbH 50937 Köln · Telefon: 0221 4758013', 'Stand 01.04.2023'],
          'https://delseit.de/impressum/')
    _page(db, 'L', 'privacy', ['Datenschutzbeauftragter', 'Landesbeauftragte für Datenschutz Tel. 0211 38424-0 · '
                               'poststelle@ldi.nrw.de'], 'https://delseit.de/datenschutz/')
    channels.scan_lead(db, 'L', 'rule')
    lab = {r['value']: r['label'] for r in core.rows(db, "SELECT value, label FROM channels WHERE kind='phone'")}
    assert not any('2023' in v for v in lab)
    assert all(lab[v] != 'office' for v in lab if '38424' in v)


def test_notdienst_page_numbers_are_not_office(tmp_path):
    db = core.connect(tmp_path / 'n.sqlite')
    _lead(db, 'L', 'Rosenhof Grundstücksverwaltung GmbH', 'https://rosenhof.de', '+49 40 401938')
    _page(db, 'L', 'impressum', ['Rosenhof Grundstücksverwaltung GmbH · Telefon: 040 401938-0'], 'https://rosenhof.de/impressum/')
    _page(db, 'L', 'tenant', ['Hamburg Wasser · Tel. 040/78 88 33 33 3', 'Wasserwerke Leipzig · Tel. 0341/96 92 10 0'],
          'https://rosenhof.de/notdienst/')
    channels.scan_lead(db, 'L', 'rule')
    lab = {r['value']: r['label'] for r in core.rows(db, "SELECT value, label FROM channels WHERE kind='phone'")}
    assert lab['040/78 88 33 33 3'] == 'third_party' and lab['0341/96 92 10 0'] == 'third_party'


# ---- cross-lead rule in the live run
def _three_unrelated(db):
    for i, (n, w) in enumerate([('Alpha Verwaltung', 'a.de'), ('Beta Immobilien', 'b.de'), ('Gamma Hausverwaltung', 'c.de')]):
        _lead(db, f'L{i}', n, f'https://{w}', '+49 40 500610')
        db.execute("INSERT INTO channels(id,lead_id,kind,value,label,status,source) VALUES(?,?,?,?,?,'confirmed','rule')",
                   (f'ch{i}', f'L{i}', 'phone', '040 77 88 99', 'office'))
    db.commit()


def test_step_channels_marks_number_shared_by_three_unrelated_leads(tmp_path):
    db = core.connect(tmp_path / 'sh.sqlite')
    _three_unrelated(db)
    res = pipeline.step_channels(db, 'k')
    assert res['phone_guard'].get('relabelled_third_party') == 3
    assert {r[0] for r in db.execute("SELECT label FROM channels WHERE kind='phone'")} == {'third_party'}
    assert phone_repair.safety_net(db, 'k') == {}                    # idempotent


def test_safety_net_normalises_rows_a_writer_missed(tmp_path):
    db = core.connect(tmp_path / 'm.sqlite')
    _lead(db, 'A', 'Alpha Verwaltung', 'https://a.de', '+4949 221 123456')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,phone,phone_type) VALUES('c','A','Eva Muster','CEO_owner','01.04.2023','direct_dial')")
    db.commit()
    phone_repair.safety_net(db, 'k')
    assert db.execute("SELECT main_phone FROM leads").fetchone()[0] == '+49 221 123456'
    assert db.execute("SELECT phone FROM contacts").fetchone()[0] is None


# ---- audit gate
def _clean_db(tmp_path, name='clean.sqlite'):
    db = core.connect(tmp_path / name)
    _lead(db, 'C', 'Delseit Hausverwaltung GmbH', 'https://delseit.de', '+49 221 4758013')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,phone,quote,status) VALUES"
               "('cc','C','Eva Delseit','CEO_owner','Geschäftsführerin',NULL,'Eva Delseit Geschäftsführerin','found')")
    db.commit()
    return db


def test_audit_passes_on_clean_batch(tmp_path):
    res = audit.run_audit(_clean_db(tmp_path), 'k', write=False)
    assert res['hard'] == 0 and sum(res['counts'].values()) == 0, res['counts']


def test_audit_flags_each_hard_defect(tmp_path):
    db = _clean_db(tmp_path, 'bad.sqlite')
    _lead(db, 'P1', 'Doppel GmbH', 'https://p1.de', '+4949 221 111222')
    _lead(db, 'P2', 'Datum GmbH', 'https://p2.de', '01.04.2023')
    _lead(db, 'P3', 'Null GmbH', 'https://p3.de', '+49 0221 333444')
    _lead(db, 'P4', 'Kurz GmbH', 'https://p4.de', '97 42 12')
    _three_unrelated(db)
    for cid, role, text, person in [('r1', 'CEO_owner', 'Vertreten durch', 'Anna Lange'),
                                    ('r2', 'head_of_department', 'Dipl.-Ing.', 'Bernd Kurz')]:
        db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,status) VALUES(?,?,?,?,?,'found')",
                   (cid, 'P2' if cid == 'r1' else 'P1', person, role, text))
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,status) VALUES('r3','P3','Carla Hof','head_of_department','Leiterin Personal','found')")
    db.commit()
    res = audit.run_audit(db, 'k', write=False)
    c = res['counts']
    assert c['1'] == 4 and c['2b'] == 6 and c['3a'] >= 2 and res['hard'] >= 12
    assert any('trunk 0' in r['detail'] for r in res['issues']['1'])
    assert any('doubled' in r['detail'] for r in res['issues']['1'])


def test_audit_flags_hidden_ceo_and_reference_portfolio(tmp_path):
    db = _clean_db(tmp_path, 'soft.sqlite')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,quote,status) VALUES"
               "('h','C','Natascha Muster','staff',NULL,'Natascha Muster (Geschäftsführung) · Tel. 0221 123','found')")
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,url,quote,pass) VALUES"
               "('f','C',1,?,'found','https://delseit.de/referenzen','Referenzprojekt: 420 Wohnungen im Viertel, Wärmenetz','deep')",
               (json.dumps({'number': 420, 'qualifier': 'exact', 'scope': 'company', 'geography': None}),))
    db.commit()
    res = audit.run_audit(db, 'k', write=False)
    assert res['counts']['4'] == 1 and res['hard'] == 0


def test_audit_report_files_and_pipeline_exit_code(tmp_path):
    db = _clean_db(tmp_path, 'rep.sqlite')
    _lead(db, 'P1', 'Doppel GmbH', 'https://p1.de', '01.04.2023')
    res = audit.run_audit(db, 'k')
    assert res['report'].endswith('.md') and (tmp_path / 'reports').exists()
    assert list((tmp_path / 'reports').glob('audit-k-*.csv'))
    out = pipeline.step_audit(db, 'k')
    assert out['hard'] >= 1 and pipeline.AUDIT_HARD >= 1
    pipeline.AUDIT_HARD = 0


# ---- length-safe batch tags in file names
def _slugs(n):
    return [f'stadt-{chr(97 + i % 26)}{i // 26 or ""}-lang-genug' for i in range(n)]


def test_safe_tag_short_unchanged():
    assert core.safe_tag('stadt-a+stadt-b') == 'stadt-a+stadt-b'
    assert core.safe_tag('m4b') == 'm4b'


def test_safe_tag_long_is_short_deterministic_and_distinct():
    t1 = '+'.join(_slugs(40))
    t2 = '+'.join(_slugs(39) + ['stadt-zz'])
    a, b = core.safe_tag(t1), core.safe_tag(t1)
    assert a == b and a != core.safe_tag(t2)
    assert len(f'audit-{a}-20260101-000000.md'.encode()) <= 255
    assert a.startswith('+'.join(_slugs(3))) and '+37-more-' in a


def test_run_audit_with_long_tag_writes_report_with_full_city_list(tmp_path):
    db = _clean_db(tmp_path, 'long.sqlite')
    tag = '+'.join(_slugs(30))
    assert len(tag) > 255
    res = audit.run_audit(db, 'k', tag=tag)
    p = Path(res['report'])
    assert p.exists() and len(p.name.encode()) <= 255
    assert tag in p.read_text(encoding='utf-8')
