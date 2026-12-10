import json

from lead_scraper import core, noinfo, sitelink


def _lead(db, i, name, website='', city='Hamburg', plz='22111', street='Hauptstr. 5', status='deep_done', **kw):
    cols = {'id': i, 'name': name, 'batch': 'hh', 'research_status': status, 'website': website, 'city': city,
            'postcode': plz, 'street': street, **kw}
    db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})", list(cols.values()))
    db.commit()


def _page(db, lead, url, text, kind='search'):
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (lead + url, lead, url, kind, json.dumps([{'id': 'b0', 'text': text}])))
    db.commit()


def test_impressum_on_related_domain_confirms(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Rheinwohnungsbau')
    _page(db, 'a', 'https://www.rheinwohnungsbau.de/impressum/', 'Impressum Rheinwohnungsbau GmbH', kind='impressum')
    r = sitelink.link(db, 'hh')
    assert r['linked'] == ['a']
    assert core.rows(db, "select website from leads where id='a'")[0]['website'] == 'https://rheinwohnungsbau.de/'


def test_name_plus_postcode_on_related_domain_confirms_unrelated_domain_does_not(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Lucks Immobilien')
    _lead(db, 'b', 'Lucks Immobilien Nord')
    _page(db, 'a', 'https://lucks-immobilien.de/', 'Lucks Immobilien, 22111 Hamburg')
    _page(db, 'b', 'https://www.colognepost.com/district/x/', 'Lucks Immobilien Nord, 22111 Hamburg')
    assert sitelink.link(db, 'hh', dry_run=True)['plan']['link'][0]['lead']['id'] == 'a'
    assert [x['lead']['id'] for x in sitelink.plan(db, 'hh')['link']] == ['a']


def test_directory_and_job_hosts_never_confirm(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Mueller Verwaltung')
    for u in ('https://www.11880.com/mueller-verwaltung', 'https://www.gelbeseiten.de/mueller-verwaltung',
              'https://ebz-stellenboerse.de/mueller-verwaltung', 'https://www.northdata.de/mueller-verwaltung'):
        _page(db, 'a', u, 'Mueller Verwaltung 22111 Hamburg Impressum', kind='impressum')
    assert sitelink.confirm_domain(db, core.rows(db, "select * from leads where id='a'")[0]) is None


def test_branch_of_head_office_merges_contacts_and_adds_kpi13(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'h', 'Baugenossenschaft freier Gewerkschafter', website='https://www.bgfg.de/')
    _lead(db, 'b', 'Bgfg Verwalterbüro Horn', city='Hamburg', plz='22111')
    _page(db, 'b', 'https://www.bgfg.de/wohnanlagen/we-110', 'Bgfg Verwalterbüro Horn, 22111 Hamburg')
    db.execute("INSERT INTO contacts(id,lead_id,person,phone) VALUES('c1','h','Anna Alt','+49 40 1')")
    db.execute("INSERT INTO contacts(id,lead_id,person,phone) VALUES('c2','b','Anna Alt','+49 40 1')")   # already there
    db.execute("INSERT INTO contacts(id,lead_id,person,phone) VALUES('c3','b','Bernd Neu','+49 40 2')")
    db.commit()
    r = sitelink.link(db, 'hh')
    assert r['branches'][0]['head'] == 'h' and r['branches'][0]['contacts_moved'] == 1
    row = core.rows(db, "select excluded, exclusion_evidence, cluster_id from leads where id='b'")[0]
    assert row['excluded'] == 'branch_of' and 'h' in row['exclusion_evidence'] and row['cluster_id'] == 'h'
    assert {x['lead_id'] for x in core.rows(db, "select lead_id from contacts where person='Bernd Neu'")} == {'h'}
    assert len(core.rows(db, "select 1 from contacts where person='Anna Alt'")) == 2     # duplicate left, not copied
    f = core.rows(db, "select kpi, lead_id, value_json from facts where pass='branch_of'")
    assert f[0]['lead_id'] == 'h' and f[0]['kpi'] == 13 and json.loads(f[0]['value_json'])['office_lead_id'] == 'b'
    again = sitelink.link(db, 'hh')                                   # idempotent
    assert again['branches'] == [] and len(core.rows(db, "select 1 from facts where pass='branch_of'")) == 1


def test_same_firm_other_name_goes_to_review_list_not_excluded(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'h', 'Niesen Immobilien GmbH', website='https://www.niesen-immobilien.de/')
    _lead(db, 'd', 'Willi Niesen Hausverwaltungen e.K.')
    _page(db, 'd', 'https://www.niesen-immobilien.de/impressum', 'Willi Niesen, Impressum', kind='impressum')
    r = sitelink.link(db, 'hh')
    assert r['branches'] == [] and r['duplicates'] == 1
    assert core.rows(db, "select excluded from leads where id='d'")[0]['excluded'] is None
    lst = json.loads(sitelink.duplicate_file(db).read_text())
    assert lst[0]['stem'] == 'niesen-immobilien.de' and {x['name'] for x in lst[0]['leads']} == {'Niesen Immobilien GmbH', 'Willi Niesen Hausverwaltungen e.K.'}
    assert sitelink.link(db, 'hh')['duplicates'] == 0 or len(json.loads(sitelink.duplicate_file(db).read_text())) == 1


def test_branch_without_website_matched_by_brand_and_city(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'h', 'Saga Unternehmensgruppe', website='https://www.saga-vermietung.de/')
    _lead(db, 'b', 'SAGA-Geschäftsstelle Altona', status='not_started')
    _lead(db, 'x', 'SAGA-Geschäftsstelle Köln', city='Köln', status='not_started')
    r = sitelink.plan(db, 'hh')
    assert [x['lead']['id'] for x in r['branch']] == ['b']


def test_noinfo_keeps_confirmed_site_pages_and_drops_random_search_pages(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Rheinwohnungsbau')
    _lead(db, 'r', 'Rathaus Benrath')
    _page(db, 'a', 'https://www.rheinwohnungsbau.de/impressum/', 'Rheinwohnungsbau GmbH', kind='impressum')
    _page(db, 'r', 'https://duesseldorf-sued-entdecken.de/rathaus', 'Rathaus Benrath 22111 Hauptstr')
    assert noinfo.apply(db, 'hh')['excluded'] == ['r']
