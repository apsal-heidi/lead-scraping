import openpyxl

from lead_scraper import core, crm

HEADER = ['Name', 'Status', 'Owner', 'Telefon', 'E-Mail', 'PLZ', 'Stadt', 'Item ID (auto generated)']


def _export(tmp_path, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'leads'
    ws.append(['LEADS'])
    ws.append(['Hausverwaltungen Imp'])
    ws.append(HEADER)
    for r in rows:
        ws.append(r)
    p = tmp_path / 'm.xlsx'
    wb.save(p)
    return p


def _db(tmp_path, leads):
    db = core.connect(tmp_path / 't.sqlite')
    for l in leads:
        db.execute('INSERT INTO leads(id,name,website,main_phone,postcode,city,batch) VALUES(?,?,?,?,?,?,?)',
                   (l['id'], l['name'], l.get('website'), l.get('phone'), l.get('pc'), l.get('city', 'Hamburg'), 'hh'))
    db.commit()
    return db


def test_match_rules(tmp_path):
    path = _export(tmp_path, [
        ['Fleet Immobiliengruppe', 'Importiert', 'X', None, 'info@fleet-immobilien.de', '20095', 'Hamburg', 1],
        ['Krase Immobilienverwaltung', 'Neu', 'Y', '494012345678', 'a@gmx.de', '22301', 'Hamburg', 2],
        ['Ruppert Immobilien GmbH', 'Neu', 'Z', None, None, '97070', 'Würzburg', 3],
        ['Saga Unternehmensgruppe', 'Neu', 'Z', None, None, None, 'Hamburg', 4],
    ])
    db = _db(tmp_path, [
        {'id': 'a', 'name': 'Fleet Immobilien GmbH', 'website': 'https://www.fleet-immobilien.de'},
        {'id': 'b', 'name': 'Winterhuder HV', 'phone': '040 12345678'},
        {'id': 'c', 'name': 'Ruppert Immobilien Gmbh & Co. Kg'},
        {'id': 'd', 'name': 'SAGA Unternehmensgruppe'},
        {'id': 'e', 'name': 'Neue HV', 'website': 'https://neue-hv.de'},
    ])
    r = crm.run(db, path, 'hh')
    got = {x['id']: x['crm_match'] for x in core.rows(db, 'SELECT id, crm_match FROM leads')}
    assert '"domain fleet-immobilien.de"' in got['a']
    assert '"phone"' in got['b']
    assert got['c'] is None                 # same name, other city: not a duplicate
    assert '"name + city"' in got['d']
    assert got['e'] is None                 # freemail domains never match
    assert r['matched'] == 3
