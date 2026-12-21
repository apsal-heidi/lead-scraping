"""Broker relation (PLAN 5.1 step 6b)."""
import json

import pytest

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
    assert r == {'lead_id': 'B', 'relation': 'broker_sister_pm', 'sister': 'Schmidt Hausverwaltung GmbH', 'state': 'suspect'}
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


# ---------------------------------------------------------------- broker state, rule R9 (21 Dec 2026)
FILLER = 'Wir beraten Eigentümer und Interessenten persönlich, kompetent und mit viel Erfahrung in der Region. ' * 17   # > 1500 chars


def flag(db, lid, quote, url='https://s.de/'):
    link = json.loads(core.rows(db, 'SELECT broker_link FROM leads WHERE id=?', (lid,))[0]['broker_link'] or '{}')
    link['flag_evidence'] = {'quote': quote, 'url': url}
    db.execute('UPDATE leads SET broker_link=? WHERE id=?', (json.dumps(link), lid))


def state(db, lid):
    return broker.classify_state(db, lid)


def test_state_proven_strong_quote_long_pages(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Muster Immobilien', 'website')
    flag(db, 'B', 'Wir sind Ihr Makler für Eigentumswohnungen')
    page(db, 'B', 'home', 'https://s.de/', FILLER)
    r = state(db, 'B')
    assert r['state'] == 'proven' and r['codes'] == ['quote_strong']
    row = core.rows(db, "SELECT broker_state, broker_evidence FROM leads WHERE id='B'")[0]
    ev = json.loads(row['broker_evidence'])
    assert row['broker_state'] == 'proven' and ev['rule'] == 'R9' and ev['codes'] == ['quote_strong'] and ev['date']


def test_state_name_strong_word(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'home', 'https://s.de/', FILLER)
    assert state(db, 'B') == {'lead_id': 'B', 'state': 'proven', 'codes': ['name_strong']}


def test_state_thin_pages_are_suspect(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'home', 'https://s.de/', 'Willkommen.')
    r = state(db, 'B')
    assert r['state'] == 'suspect' and r['codes'] == ['thin_pages']
    lead(db, 'N', 'Muster Immobilien', 'website')               # no page at all
    assert state(db, 'N')['state'] == 'suspect'


def test_state_weak_quote_needs_no_verwaltung_wording(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Muster Immobilien', 'website')
    flag(db, 'B', 'Verkauf und Vermietung von Immobilien')
    page(db, 'B', 'home', 'https://s.de/', FILLER)
    r = state(db, 'B')
    assert r['state'] == 'proven' and r['codes'] == ['quote_weak_noverw']
    page(db, 'B', 'services', 'https://s.de/leistungen', 'Unsere Verwaltung kümmert sich um Ihre Objekte.')
    assert state(db, 'B')['state'] == 'suspect'                 # "Verwaltung" on own pages: weak quote is not enough
    flag(db, 'B', 'Makler für Verkauf und Vermietung')          # strong word needs no "no verwalt" condition
    assert state(db, 'B')['state'] == 'proven'


def test_state_no_strong_word_is_suspect(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Muster Immobilien', 'website')
    flag(db, 'B', 'Wir bieten Beratung rund um das Haus')
    page(db, 'B', 'home', 'https://s.de/', FILLER)
    r = state(db, 'B')
    assert r['state'] == 'suspect' and r['codes'] == ['no_strong_word']


def test_state_management_evidence_blocks_proof(tmp_path):
    db = db_with(tmp_path)
    for lid, setup in (('K2', "INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f2','K2',2,'{}','found','q','u','qualify')"),
                       ('K1', "INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f1','K1',1,'{}','found_indirect','q','u','qualify')"),
                       ('K8', "INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f8','K8',8,'{}','found','q','u','qualify')"),
                       ('BM', "INSERT INTO contacts(id,lead_id,person,role) VALUES('c1','BM','Erika Muster','building_manager')"),
                       ('CP', "UPDATE leads SET category='property_management' WHERE id='CP'")):
        lead(db, lid, 'Muster Immobilienmakler', 'name')
        page(db, lid, 'home', 'https://s.de/' + lid, FILLER)
        db.execute(setup)
    lead(db, 'NM', 'Muster Makler Hausverwaltung', 'name')
    page(db, 'NM', 'home', 'https://s.de/nm', FILLER)
    want = {'K2': 'kpi2', 'K1': 'kpi1', 'K8': 'kpi8', 'BM': 'building_manager', 'CP': 'cat_pm', 'NM': 'name_mgmt'}
    for lid, code in want.items():
        r = state(db, lid)
        assert r['state'] == 'suspect' and code in r['codes'], lid


def test_state_kpi2_downgrades_proven_to_suspect(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'home', 'https://s.de/', FILLER)
    assert state(db, 'B')['state'] == 'proven'
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,quote,url,pass) VALUES('f','B',2,'{}','found','WEG','u','deep')")
    assert broker.run_lead(db, 'B')['state'] == 'suspect'       # run_lead sets relation and state together
    row = core.rows(db, "SELECT broker_relation, broker_state FROM leads WHERE id='B'")[0]
    assert row == {'broker_relation': 'broker_pm_arm', 'broker_state': 'suspect'}


@pytest.mark.parametrize('text', [
    'Wir bieten Verwaltung der Inserate auf allen Portalen an.',
    'Kreisverwaltung Köln und Verwaltungs-GmbH sind unsere Partner.',
    'Mietverwaltung für Verkäufer von Immobilien',
    'Wir vermitteln Kontakte zu Hausverwaltungen in Ihrer Nähe.',
    'Wir arbeiten eng mit der Müller Hausverwaltung zusammen.',
    'Für die Datenverwaltung nutzen wir ein CRM. Wir empfehlen Ihnen eine Hausverwaltung.',
    'Hausverwaltung: Stellenangebot, wir suchen Verstärkung (m/w/d).',
])
def test_boilerplate_and_referral_wording_is_not_management(tmp_path, text):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'home', 'https://s.de/', FILLER, text)
    r = state(db, 'B')
    assert r['state'] == 'proven', text


@pytest.mark.parametrize('text', ['Wir bieten WEG-Verwaltung und Hausverwaltung an.', 'Wir sind Hausverwalter für Wohnanlagen.',
                                  'Verwaltung von Wohnungseigentum ist unser Kerngeschäft.'])
def test_real_management_wording_on_own_pages_blocks(tmp_path, text):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'services', 'https://s.de/', FILLER, text)
    r = state(db, 'B')
    assert r['state'] == 'suspect' and 'mgmt_term' in r['codes']


def test_management_wording_on_search_page_is_ignored_and_not_text(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'B', 'Schmidt Immobilienmakler', 'name')
    page(db, 'B', 'home', 'https://s.de/', FILLER)
    page(db, 'B', 'search', 'https://other.de/', 'Schmidt bietet WEG-Verwaltung an.')
    assert state(db, 'B')['state'] == 'proven'


def test_state_not_a_broker_stays_null(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'H', 'Muster Hausverwaltung')
    assert state(db, 'H')['state'] is None
    assert core.rows(db, "SELECT broker_state FROM leads WHERE id='H'")[0]['broker_state'] is None


def test_run_counts_states(tmp_path):
    db = db_with(tmp_path)
    lead(db, 'P', 'Schmidt Immobilienmakler', 'name')
    page(db, 'P', 'home', 'https://s.de/', FILLER)
    lead(db, 'S', 'Muster Immobilien', 'website')
    res = broker.run(db, ['P', 'S'])
    assert res['brokers'] == 2 and res['proven'] == 1 and res['suspect'] == 1


def test_columns_migrate_into_old_db(tmp_path):
    import sqlite3
    p = tmp_path / 'old.sqlite'
    c = sqlite3.connect(p)
    c.execute('CREATE TABLE leads(id TEXT PRIMARY KEY, name TEXT, broker TEXT)')
    c.commit()
    c.close()
    db = core.connect(p)
    cols = {r[1] for r in db.execute('PRAGMA table_info(leads)')}
    assert {'broker_state', 'broker_evidence'} <= cols
