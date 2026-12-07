"""Broker relation (PLAN 5.1 step 6b)."""
import json

from lead_scraper import broker, core


def db_with(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    return db


def lead(db, lid, name, broker_flag=None, **kw):
    cols = {'id': lid, 'name': name, 'city': 'Köln', 'broker': broker_flag, 'batch': 'koeln', **kw}
    db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))


def page(db, lid, kind, url, *blocks):
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (core.ident(lid, url), lid, url, kind, json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(blocks)])))


def test_pm_arm_from_segment(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f','B',2,'{}','found',"
               "'Wir verwalten auch WEG-Anlagen','https://s.de/','qualify')")
    assert broker.run_lead(db, 'B')['relation'] == 'broker_pm_arm'


def test_sister_named_on_page_added_as_lead_and_linked_both_ways(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name', website='https://schmidt-makler.de')
    page(db, 'B', 'impressum', 'https://schmidt-makler.de/impressum',
         'Die Verwaltung Ihrer Immobilie übernimmt unser Schwesterunternehmen Schmidt Hausverwaltung GmbH.')
    db.commit()
    r = broker.run_lead(db, 'B')
    assert r == {'lead_id': 'B', 'relation': 'broker_sister_pm', 'sister': 'Schmidt Hausverwaltung GmbH'}
    b = core.rows(db, "SELECT * FROM leads WHERE id='B'")[0]
    s = json.loads(b['broker_link'])['sister']
    new = core.rows(db, 'SELECT * FROM leads WHERE id=?', (s['lead_id'],))[0]
    assert new['source'] == 'broker_sister' and new['batch'] == 'koeln' and new['broker'] is None
    assert json.loads(new['broker_link'])['broker_of']['name'] == 'Schmidt Immobilienmakler'
    assert 'Schwesterunternehmen' in s['evidence']


def test_firm_name_without_relation_word_is_not_a_sister(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'home', 'https://s.de/', 'Referenz: Wir haben für die Muster Hausverwaltung GmbH verkauft.')
    db.commit()
    assert broker.run_lead(db, 'B')['relation'] == 'broker_only'


def test_sister_by_shared_phone_existing_lead(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name', main_phone='0221 123456')
    lead(db, 'H', 'Schmidt Hausverwaltung GmbH', None, main_phone='+49 221 123456', website='https://schmidt-hv.de')
    db.commit()
    r = broker.run_lead(db, 'B')
    assert r['relation'] == 'broker_sister_pm' and r['sister'] == 'Schmidt Hausverwaltung GmbH'
    assert db.execute('SELECT count(*) FROM leads').fetchone()[0] == 2


def test_owner_match_needs_same_city(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    lead(db, 'H', 'Rhein Hausverwaltung', None, city='Bonn')
    for lid in 'BH':
        db.execute("INSERT INTO contacts(id,lead_id,person,role) VALUES(?,?,'Dr. Hans Schmidt','CEO_owner')", (f'c{lid}', lid))
    db.commit()
    assert broker.run_lead(db, 'B')['relation'] == 'broker_only'
    db.execute("UPDATE leads SET city='Köln' WHERE id='H'")
    assert broker.run_lead(db, 'B')['relation'] == 'broker_sister_pm'


def test_non_broker_untouched(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'H', 'Muster Hausverwaltung')
    assert broker.run_lead(db, 'H')['relation'] is None


def test_sister_from_search_page_only_if_it_names_the_broker(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Krause Immobilienmakler', 'name')
    page(db, 'B', 'search', 'https://news.example/a',
         'Die Hausverwaltung übernimmt das Schwesterunternehmen Rhein Hausverwaltung GmbH.')
    db.commit()
    assert broker.run_lead(db, 'B')['relation'] == 'broker_only'
    page(db, 'B', 'search', 'https://news.example/b',
         'Krause Immobilien und ihr Schwesterunternehmen Krause Hausverwaltung GmbH ziehen um.')
    db.commit()
    assert broker.run_lead(db, 'B')['sister'] == 'Krause Hausverwaltung GmbH'
