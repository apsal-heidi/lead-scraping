import json

import pytest

from lead_scraper import channels, core, discovery, phone_repair


def _db(tmp_path, name='Hausverwaltung Delseit GmbH', website='https://delseit.de', main_phone=None, postcode='50937'):
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id,name,website,main_phone,postcode,batch) VALUES('L',?,?,?,?,'k')",
               (name, website, main_phone, postcode))
    db.commit()
    return db


def _page(db, kind, blocks, url=None):
    url = url or f'https://delseit.de/{kind}/'
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (core.ident('L', url), 'L', url, kind, json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(blocks)])))
    db.commit()


def _labels(db):
    return {r['value']: r['label'] for r in core.rows(db, "SELECT value, label FROM channels WHERE kind='phone'")}


def _scan(db):
    channels.scan_lead(db, 'L', 'rule')
    return _labels(db)


# --- (a) doubled country code / trunk 0
@pytest.mark.parametrize('raw,pc,want', [
    ('+4949211123456', '40210', '+49211123456'),                  # Düsseldorf, doubled
    ('+49 49 211 123456', '40210', '+49 211 123456'),
    ('+4940345110', '20095', '+4940345110'),                      # fine as it is
    ('+49 4921 12345', '26721', '+49 4921 12345'),                # Emden: real 049x area code in 26xxx
    ('+494921123456', None, '+494921123456'),                     # no postcode, real 049x number: left alone
    ('+49 0211 123456', None, '+49 211 123456'),
    ('+ 049 211 123456', None, '+49 211 123456'),
    ('+49 (0) 211 123456', None, '+49 211 123456'),
    ('0211 123456', None, '0211 123456'),
])
def test_normalize_phone(raw, pc, want):
    assert core.normalize_phone(raw, pc) == want


def test_phone_key_handles_doubled_cc_and_trunk_zero():
    assert core.phone_key('+49 0211 123456') == core.phone_key('0211 123456') == '0211123456'
    assert core.phone_key('+4949 30 1234567') == '0301234567'
    assert core.phone_key('+49 4941 123456') == '04941123456'       # Aurich stays


def test_clean_phone_drops_trunk_zero():
    assert channels.clean_phone('+49 (0) 221 4758013') == '+49 221 4758013'
    assert channels.clean_phone('+49 0221 4758013') == '+49 221 4758013'


def test_overture_import_normalises_main_phone():
    rec = {'id': 'x', 'names': {'primary': 'Valo'}, 'phones': ['+4949221123456'],
           'addresses': [{'freeform': 'Weg 1', 'postcode': '50858'}]}
    city = discovery.City('k', 'Köln', 'NW', (0, 0, 1, 1), ((50000, 51999),))
    assert discovery.to_lead(rec, city, 'b')['main_phone'] == '+49221123456'


# --- (b) dates and incomplete numbers
@pytest.mark.parametrize('raw,ok', [
    ('01.04.2023', False), ('4910469', False), ('97 42 12', False), ('05.01.19', False),
    ('0221 4758013', True), ('+49 221 4758013', True), ('(0221) 4758013', True), ('040 20200-30', True),
])
def test_valid_raw(raw, ok):
    assert channels.valid_raw(raw) is ok


def test_date_and_short_numbers_never_become_channels(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Hausverwaltung Delseit GmbH 50937 Köln · Telefon: 0221 4758013',
                            'Stand: Tel. 01.04.2023', 'Tel. 97 42 12', 'Telefon 4910469'])
    assert list(_scan(db)) == ['0221 4758013']


# --- (c) third-party and emergency numbers
def test_privacy_page_dpo_number_is_third_party(tmp_path):
    db = _db(tmp_path, main_phone='+4922147580130')
    _page(db, 'impressum', ['Hausverwaltung Delseit GmbH 50937 Köln · Telefon: 0221 4758013'])
    _page(db, 'privacy', ['Datenschutzbeauftragter extern', 'Telefon: 0221 28 88 77 66 · E-Mail: datenschutz@edcud.de'])
    lab = _scan(db)
    assert lab['0221 28 88 77 66'] == 'third_party' and lab['0221 4758013'] == 'office'


def test_authority_address_in_block_marks_phone_third_party(tmp_path):
    db = _db(tmp_path)
    _page(db, 'privacy', ['Verantwortlich: Hausverwaltung Delseit GmbH, Köln, Tel. 0221 4758013',
                          'Postfach 20 04 44 · 40102 Düsseldorf · Tel.: 0211/38424-0 · E-Mail: poststelle@ldi.nrw.de'])
    _page(db, 'impressum', ['Hausverwaltung Delseit GmbH 50937 Köln · Telefon: 0221 4758013'])
    assert '0211/38424-0' not in _scan(db) or _labels(db)['0211/38424-0'] == 'third_party'


def test_hamburg_dpo_block_is_dropped(tmp_path):
    db = _db(tmp_path)
    _page(db, 'privacy', ['Der Hamburgische Beauftragte für Datenschutz und Informationsfreiheit · Tel. 040 428 54-4040'])
    assert _scan(db) == {}


def test_own_privacy_page_number_near_main_phone_stays_office(tmp_path):
    db = _db(tmp_path, main_phone='+4940692011 0'.replace(' ', ''))
    _page(db, 'privacy', ['Die verantwortliche Stelle ist Hausverwaltung Delseit GmbH · 50937 Köln · Tel.: 040 69201-0'])
    assert _scan(db)['040 69201-0'] == 'office'


def test_emergency_block_and_heading_are_not_office(tmp_path):
    db = _db(tmp_path)
    _page(db, 'kontakt', ['Hausverwaltung Delseit GmbH 50937 Köln · Telefon: 0221 4758013', 'BEI NOTFÄLLEN',
                          'Tel.: 040 345-110', 'Tel.: 040 99 88 77 · Wichtig: Dies ist die Notdienstzentrale'])
    lab = _scan(db)
    assert lab['0221 4758013'] == 'office'
    assert lab['040 345-110'] == 'third_party' and lab['040 99 88 77'] == 'third_party'


def test_other_business_next_to_number_even_with_own_name(tmp_path):
    db = _db(tmp_path, name='HANSA Baugenossenschaft', website='https://delseit.de')
    _page(db, 'impressum', ['HANSA Baugenossenschaft eG 50937 Köln · Telefon: 0221 4758013'])
    _page(db, 'pdf', ['! Der Zuschuss wird nur bezahlt, wenn das von der HANSA genannte Schlüsseldienst Bulcz: '
                      'Fachunternehmen beauftragt wird. Tel. 040 / 68 55 55'], url='https://delseit.de/flyer.pdf')
    assert _scan(db)['040 / 68 55 55'] == 'third_party'


def test_named_staff_with_emergency_word_in_title_stays_direct(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Hausverwaltung Delseit GmbH 50937 Köln · Telefon: 0221 4758013'])
    _page(db, 'ansprechpartner', ['Kirsten Hollerbach · Entgegennahme von Meldungen in Notfällen · Tel. 0221 4758043'])
    assert _scan(db)['0221 4758043'] != 'third_party'


# --- (d) repair command
def test_repair_normalises_relabels_and_is_idempotent(tmp_path):
    db = _db(tmp_path, main_phone='+4949221123456', postcode='50858')
    _page(db, 'privacy', ['Datenschutz', 'Telefon: 0221 28 88 77 66 · E-Mail: datenschutz@edcud.de'])
    _page(db, 'impressum', ['Hausverwaltung Delseit GmbH 50858 Köln · Telefon: 0221 123456'])
    channels.scan_lead(db, 'L', 'rule')
    db.execute("UPDATE channels SET label='office' WHERE value LIKE '0221 28%'")
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,created_at) VALUES('d','L','phone','01.04.2023','office','t')")
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,created_at) VALUES('e','L','phone','+49 0221 999888','office','t')")
    db.commit()
    log = []
    res = phone_repair.repair(db, log=log.append)
    assert db.execute('SELECT main_phone FROM leads').fetchone()[0] == '+49221123456'
    lab = _labels(db)
    assert lab['0221 28 88 77 66'] == 'third_party' and '01.04.2023' not in lab and '+49 221 999888' in lab
    assert res['channel_deleted'] == 1 and log
    assert phone_repair.repair(db, log=log.append) == {}


def test_shared_number_on_three_domains_is_third_party_group_kept(tmp_path):
    db = core.connect(tmp_path / 's.sqlite')
    for i, (n, w) in enumerate([('Alpha Verwaltung', 'a.de'), ('Beta Immobilien', 'b.de'), ('Gamma Hausverwaltung', 'c.de')]):
        db.execute("INSERT INTO leads(id,name,website,main_phone,batch) VALUES(?,?,?,?, 'k')", (f'L{i}', n, f'https://{w}', '+4940500610'))
    for i, (n, w) in enumerate([('Stöben Wittlinger', 'x.de'), ('Wittlinger Immobilien', 'y.de'), ('Wittlinger Verwaltung', 'z.de')]):
        db.execute("INSERT INTO leads(id,name,website,main_phone,batch) VALUES(?,?,?,?, 'k')", (f'G{i}', n, f'https://{w}', '+4940111222'))
    db.commit()
    phone_repair.repair(db, log=lambda m: None)
    mp = dict(db.execute('SELECT id, main_phone FROM leads').fetchall())
    assert mp['L0'] is None and mp['L1'] is None and mp['L2'] is None
    assert mp['G0'] == '+4940111222'                                # same name token: a group switchboard


def test_repair_commits_per_lead_not_across_the_scan(tmp_path, monkeypatch):
    """No write transaction may stay open while the next lead is processed (two batches in flight: lock timeouts)."""
    from lead_scraper import channels as chm, core, phone_repair
    db = core.connect(tmp_path / 't.sqlite')
    for i in 'abc':
        db.execute("INSERT INTO leads(id, name, batch, postcode, main_phone) VALUES(?, ?, 'b', '10115', ?)",
                   (i, f'Muster {i} GmbH', f'030 12345{ord(i)}'))
    db.commit()
    open_at_lead_start = []

    def norm(v, pc=None):
        if v and v.startswith('030'):
            open_at_lead_start.append(db.in_transaction)      # first call per lead: its main phone
            return '+49 30 ' + v[4:] + '9'                      # changed value -> an UPDATE for every lead
        return v
    monkeypatch.setattr(core, 'normalize_phone', norm)
    monkeypatch.setattr(chm, 'sane_phone', lambda v: True)
    phone_repair.repair(db, apply=True, log=lambda *a: None, batch='b', rescan=False)
    assert len(open_at_lead_start) == 3 and not any(open_at_lead_start)
    assert {r[0] for r in db.execute('SELECT main_phone FROM leads')} != {'030 1234597'}
