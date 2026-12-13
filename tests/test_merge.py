import json

from lead_scraper import core, discovery, merge


def _lead(db, i, name, batch='hh', website='', city='Köln', plz='50667', street='Hauptstr. 5', status='deep_done', phone='', **kw):
    cols = {'id': i, 'name': name, 'batch': batch, 'research_status': status, 'website': website, 'city': city,
            'postcode': plz, 'street': street, 'main_phone': phone, 'source': 'overture', 'source_ids': json.dumps([{'source': 'overture', 'id': i}]), **kw}
    db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})", list(cols.values()))
    db.commit()


def _imp(db, lead, text, url=None, kind='impressum'):
    url = url or f'https://{lead}.de/impressum'
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (lead + url, lead, url, kind, json.dumps([{'id': 'b0', 'text': text}])))
    db.commit()


def _reg(db, lead):
    merge.scan_all(db)
    return core.rows(db, 'SELECT * FROM registry WHERE lead_id=? ORDER BY reg_no', (lead,))


def test_court_variants(tmp_path):
    cases = {
        'Muster Immobilien GmbH Hauptstr 1 Handelsregister: HRB 96814 Registergericht: Amtsgericht Köln': ('HRB', '96814', 'Köln'),
        'Muster Immobilien GmbH · Amtsgericht Düsseldorf, HRB 1234 B · USt': ('HRB', '1234B', 'Düsseldorf'),
        'Muster Immobilien GmbH Registergericht: Hamburg Registernummer: HRB 155 984': ('HRB', '155984', 'Hamburg'),
        'Muster Immobilien GmbH eingetragen beim Amtsgericht Frankfurt am Main unter HRB 108051': ('HRB', '108051', 'Frankfurt am Main'),
        'Muster Immobilien GmbH Registergericht: AG Köln Handelsregisternummer: HRA 14336': ('HRA', '14336', 'Köln'),
    }
    for n, (text, want) in enumerate(cases.items()):
        db = core.connect(tmp_path / f't{n}.sqlite')
        _lead(db, 'a', 'Muster Immobilien GmbH')
        _imp(db, 'a', text)
        r = _reg(db, 'a')[0]
        assert (r['reg_type'], r['reg_no'], r['court']) == want[:2] + (want[2],), text
        assert r['role'] == 'own'


def test_own_vs_general_partner_vs_parent(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Rhein Wohnen GmbH & Co. KG')
    _imp(db, 'a', 'Rhein Wohnen GmbH & Co. KG · Hauptstr. 1 · Registergericht: Amtsgericht Köln · HRA 100 · '
                  'persönlich haftende Gesellschafterin: Rhein Wohnen Verwaltungs GmbH · Amtsgericht Köln · HRB 200 · '
                  'Ein Unternehmen der Nordstern Holding AG · Amtsgericht Hamburg · HRB 300')
    roles = {r['reg_no']: r['role'] for r in _reg(db, 'a')}
    assert roles == {'100': 'own', '200': 'general_partner', '300': 'parent'}


def test_number_without_court_is_not_auto_merged(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Alpha Verwaltung GmbH', website='https://alpha.de')
    _lead(db, 'b', 'Alpha Verwaltung GmbH', website='https://alpha-v.de', city='Bonn')
    _imp(db, 'a', 'Alpha Verwaltung GmbH Amtsgericht Köln HRB 77')
    _imp(db, 'b', 'Alpha Verwaltung GmbH Handelsregister HRB 77')
    p = merge.plan(db)
    assert p['merges'] == []
    assert any('court missing' in r['reason'] for r in p['review'])


def _two(db):
    _lead(db, 'a', 'Beta Hausverwaltung GmbH', website='https://beta.de')
    _lead(db, 'b', 'Beta Hausverwaltung', website='https://beta-hv.de', city='Bonn', plz='53111', status='qualify_done', main_phone='+49 228 1')
    for i in 'ab':
        _imp(db, i, 'Beta Hausverwaltung GmbH Amtsgericht Köln HRB 55')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,phone) VALUES('c1','a','Anna Alt','CEO_owner','+49 1')")
    db.execute("INSERT INTO contacts(id,lead_id,person,role,phone) VALUES('c2','b','Anna Alt','CEO_owner','+49 1')")
    db.execute("INSERT INTO contacts(id,lead_id,person,role,phone) VALUES('c3','b','Bernd Neu','staff','+49 2')")
    for i, f, v in (('f1', 'a', {'number': 5}), ('f2', 'b', {'number': 7}), ('f3', 'b', {'association': 'VDIV'}), ('f4', 'a', {'association': 'VDIV'}), ('f5', 'a', {'association': 'BVI'}), ('f6', 'a', {'association': 'X'})):
        db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status) VALUES(?,?,?,?,'found')", (i, f, 1 if 'number' in v else 10, json.dumps(v)))
    db.commit()


def test_merge_survivor_moves_and_is_idempotent(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _two(db)
    r = merge.run(db, 'hh')
    assert [(x['loser'], x['survivor']) for x in r['applied']] == [('b', 'a')]
    row = core.rows(db, "SELECT excluded, exclusion_evidence, cluster_id FROM leads WHERE id='b'")[0]
    assert row['excluded'] == 'duplicate of a' and 'HRB 55' in row['exclusion_evidence'] and row['cluster_id'] == 'a'
    assert {c['person'] for c in core.rows(db, "SELECT person FROM contacts WHERE lead_id='a'")} == {'Anna Alt', 'Bernd Neu'}
    assert len(core.rows(db, "SELECT 1 FROM contacts WHERE person='Anna Alt'")) == 2          # duplicate stays on the loser, not copied
    assert len(core.rows(db, "SELECT 1 FROM facts WHERE lead_id='a' AND kpi=10 AND value_json LIKE '%VDIV%'")) == 1          # same value not duplicated
    assert len(core.rows(db, "SELECT 1 FROM facts WHERE lead_id='a' AND kpi=1")) == 1           # single-valued: survivor's wins
    off = core.rows(db, "SELECT value_json FROM facts WHERE lead_id='a' AND kpi=13 AND pass='merge'")
    assert off and json.loads(off[0]['value_json'])['city'] == 'Bonn'
    assert core.rows(db, "SELECT main_phone FROM leads WHERE id='a'")[0]['main_phone'] == '+49 228 1'
    assert core.rows(db, "SELECT COUNT(*) n FROM leads")[0]['n'] == 2                            # nothing deleted
    assert merge.run(db, 'hh')['applied'] == []                                                  # idempotent
    assert (core.reports_dir(db) / 'merge.log').read_text().count('merge b') == 1


def test_domain_plus_address_and_review_only_domain(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Gamma Immobilien', website='https://gamma.de')
    _lead(db, 'b', 'Gamma Verwaltung', website='https://www.gamma.de/')
    _lead(db, 'c', 'Delta Wohnen', website='https://delta.de', street='Andere Str. 9')
    _lead(db, 'd', 'Delta Immobilien', website='https://delta.de', street='Nordweg 1', plz='50999')
    r = merge.run(db, 'hh', dry_run=True)
    assert [(m['rule']) for m in r['merges']] == ['domain+address']
    assert any(x['stem'] == 'delta.de' for x in r['review'])


def test_platform_domain_never_matches(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Gamma Immobilien', website='https://gamma.jimdo.com')
    _lead(db, 'b', 'Gamma Verwaltung', website='https://delta.jimdo.com')
    assert merge.plan(db)['merges'] == [] and merge.plan(db)['review'] == []


def test_group_link_fact(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'k', 'Kappa Wohnen GmbH & Co. KG')
    _lead(db, 'g', 'Kappa Verwaltungs GmbH')
    _imp(db, 'k', 'Kappa Wohnen GmbH & Co. KG · Amtsgericht Köln · HRA 99 · persönlich haftende Gesellschafterin: '
                  'Kappa Verwaltungs GmbH · Amtsgericht Köln · HRB 10')
    r = merge.run(db, 'hh')
    assert r['applied'] == [] and r['new_groups'] == 1
    f = core.rows(db, "SELECT * FROM facts WHERE lead_id='k' AND kpi=14")[0]
    v = json.loads(f['value_json'])
    assert v['owner'] == 'Kappa Verwaltungs GmbH' and v['linked_lead_id'] == 'g' and 'HRB 10' in f['quote']
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='g'")[0]['excluded'] is None
    assert merge.run(db, 'hh')['new_groups'] == 0


def test_same_phone_and_similar_name_go_to_review(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Omega Hausverwaltung', phone='+49 221 999111')
    _lead(db, 'b', 'Sigma Immobilien', phone='+49 221 999111', city='Bonn')
    _lead(db, 'c', 'Zeta Grundbesitz Verwaltung', city='Hilden')
    _lead(db, 'd', 'Zeta Grundbesitz Verwaltungen', city='Hilden')
    r = merge.run(db, 'hh')
    assert r['applied'] == [] and r['review_added'] == 2
    f = json.loads((core.reports_dir(db) / 'duplicate-review.json').read_text())
    assert {tuple(x['lead_ids']) for x in f} == {('a', 'b'), ('c', 'd')}
    assert merge.run(db, 'hh')['review_added'] == 0


def test_match_existing_other_batch_same_city_only(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'old', 'Theta Verwaltung', batch='b1', website='https://theta.de', status='deep_done')
    _lead(db, 'new', 'Theta Verwaltung GmbH', batch='b2', website='https://www.theta.de', status='not_started')
    _lead(db, 'far', 'Theta Hausverwaltung', batch='b2', website='https://theta.de', city='Bonn', status='not_started')
    out = merge.match_existing(db, 'b2')
    assert [o['duplicate'] for o in out] == ['new']
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='new'")[0]['excluded'] == 'duplicate of old'
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='far'")[0]['excluded'] is None   # other city: office rule
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='old'")[0]['excluded'] is None


def test_phone_alone_makes_no_office_across_cities(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'kb', 'Kb Düsseldorf Holding', batch='b1', city='Köln', phone='+49 211 2767900', status='not_started')
    _lead(db, 'fa', 'Fantastic44', batch='b2', city='Düsseldorf', phone='+49 211 2767900', status='not_started')
    discovery.apply_cross_city(db, 'b2')
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='fa'")[0]['excluded'] is None
    f = json.loads((core.reports_dir(db) / 'duplicate-review.json').read_text())
    assert f[0]['lead_ids'] == ['fa', 'kb']


def test_upsert_keeps_researched_lead(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'r', 'Rho Verwaltung', batch='b1', website='https://found.de', status='deep_done', phone='+49 221 5')
    db.execute("UPDATE leads SET general_email=NULL WHERE id='r'")
    db.commit()
    new = {c: None for c in discovery.LEAD_COLS}
    new.update(id='r', name='Rho Verwaltung', website=None, main_phone='+49 221 6', general_email='info@found.de', batch='b9',
               source='overture', source_ids=json.dumps([{'source': 'osm', 'id': 'n1'}]), raw_json='{}', wave='1')
    discovery.upsert_leads(db, [new])
    r = core.rows(db, "SELECT * FROM leads WHERE id='r'")[0]
    assert r['website'] == 'https://found.de' and r['batch'] == 'b1' and r['main_phone'] == '+49 221 5'
    assert r['general_email'] == 'info@found.de'                       # empty field filled
    assert {x['id'] for x in json.loads(r['source_ids'])} == {'r', 'n1'}


def _franchise(tmp_path, dom_a='', dom_b=''):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'FALC Immobilien Köln', batch='koeln', city='Köln', website=dom_a, street='Ring 1')
    _lead(db, 'b', 'FALC Immobilien Hamburg-Eimsbüttel', batch='hamburg', city='Hamburg', plz='20259', website=dom_b, street='Ringweg 2')
    for i, n in (('a', 'FALC Immobilien Köln'), ('b', 'FALC Immobilien Hamburg-Eimsbüttel')):
        _imp(db, i, f'{n} GmbH Registergericht: Amtsgericht Siegburg HRA 5518')
    return db


def test_franchise_guard_place_words_only(tmp_path):
    db = _franchise(tmp_path)
    p = merge.plan(db)
    assert p['merges'] == []
    assert any('possible franchise/branch, same register number' in r['reason'] for r in p['review'])


def test_franchise_guard_different_domains(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Alpha Verwaltung GmbH', city='Köln', website='https://alpha-a.de')
    _lead(db, 'b', 'Alpha Verwaltung Rheinland GmbH', city='Bonn', website='https://alpha-b.de')
    _imp(db, 'a', 'Alpha Verwaltung GmbH Amtsgericht Köln HRB 77')
    _imp(db, 'b', 'Alpha Verwaltung Rheinland GmbH Amtsgericht Köln HRB 77')
    p = merge.plan(db)
    assert p['merges'] == [] and any('franchise' in r['reason'] for r in p['review'])


def test_same_register_same_city_still_merges(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Alpha Verwaltung GmbH', website='https://alpha-a.de')
    _lead(db, 'b', 'Alpha Verwaltung', website='https://alpha-b.de')
    _imp(db, 'a', 'Alpha Verwaltung GmbH Amtsgericht Köln HRB 77')
    _imp(db, 'b', 'Alpha Verwaltung GmbH Amtsgericht Köln HRB 77')
    assert len(merge.plan(db)['merges']) == 1


def test_block_list_stops_any_rule(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Alpha Verwaltung GmbH', website='https://alpha.de')
    _lead(db, 'b', 'Alpha Verwaltung', website='https://www.alpha.de')
    assert len(merge.plan(db)['merges']) == 1
    merge.block(db, 'b', 'a', 'test')
    p = merge.plan(db)
    assert p['merges'] == [] and not any(set(r['ids']) == {'a', 'b'} for r in p['review'])


def test_unmerge_restores_and_blocks(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Alpha Verwaltung GmbH', website='https://alpha.de')
    _lead(db, 'b', 'Alpha Verwaltung', website='https://alpha.de', street='Nebenweg 9', plz='50668')
    db.execute("INSERT INTO contacts(id,lead_id,person,role,status) VALUES('c1','b','Max Muster','CEO_owner','found')")
    db.commit()
    surv, lose = 'a', 'b'
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status) VALUES('f9','b',10,'{\"association\": \"VDIV\"}','found')")
    db.commit()
    merge.apply_merge(db, {'loser': lose, 'survivor': surv, 'rule': 'register', 'key': 'k', 'evidence': ''})
    assert db.execute("SELECT lead_id FROM contacts WHERE id='c1'").fetchone()[0] == 'a'
    assert db.execute("SELECT COUNT(*) FROM merge_moves WHERE loser='b'").fetchone()[0] >= 2
    assert db.execute("SELECT excluded FROM leads WHERE id=?", (lose,)).fetchone()[0] == 'duplicate of ' + surv
    out = merge.unmerge(db, lose, 'test')
    assert db.execute("SELECT excluded FROM leads WHERE id=?", (lose,)).fetchone()[0] is None
    assert db.execute("SELECT COUNT(*) FROM facts WHERE lead_id=? AND kpi=13", (surv,)).fetchone()[0] == 0
    assert db.execute("SELECT lead_id FROM contacts WHERE id='c1'").fetchone()[0] == 'b'
    assert db.execute("SELECT lead_id FROM facts WHERE id='f9'").fetchone()[0] == 'b'
    assert db.execute("SELECT COUNT(*) FROM merge_moves").fetchone()[0] == 0
    assert frozenset((lose, surv)) in merge.blocked_pairs(db)
    assert 'unmerge' in (core.reports_dir(db) / 'merge.log').read_text()


def _gp(db, lead, lead_name, entity, others, city='Köln'):
    _lead(db, lead, lead_name, city=city, plz='50667')
    for i, (n, c, site) in enumerate(others):
        _lead(db, f'{lead}o{i}', n, city=c, website=site)
    _imp(db, lead, f'{lead_name} · Amtsgericht {city} · HRA 99 · persönlich haftende Gesellschafterin: {entity} · '
                   f'Amtsgericht {city} · HRB 10')


BAD_GROUP = [
    ('DAHLER & COMPANY Franchise Management GmbH', [('Home Company Düsseldorf', 'Köln', '')]),
    ('Pro-Bau Hausverwaltung Geschäftsführungs GmbH', [('Pro Fi Real Estate UG', 'Köln', '')]),
    ('Verwaltungsgesellschaft Hermanns mbH', [('Hausverwaltung Hermanns', 'Köln', 'https://hv-hermanns.de')]),
    ('COLONIA Beteiligungs GmbH', [('Colonia Immobilien Management Gmbh', 'Köln', '')]),
    ('Verwaltungsgesellschaft Albert Schumacher Nachlass GmbH', [('Schumacher Immobilien', 'Köln', '')]),
    ('GWG Hausbau GmbH', [('Gwg Immobilien Verwaltung Gmbh', 'Köln', 'https://gwg-immo.de')]),
    ('IGB Grundstücksbeteiligungsgesellschaft mbH', [('Igb Projektentwicklung Gmbh', 'Köln', 'https://igb-pe.de')]),
    ('BBF Grundstücksverwaltungs GmbH & Co. KG', [('Grundstücksverwaltungs- Gmbh & Co. Kg', 'Köln', '')]),
    ('AF Anlage GmbH & Co. KG', [('Gellersen Gunnar Anlage- Und Immobilienmanagement', 'Köln', ''), ('Anlage-immobilien', 'Köln', '')]),
    ('Zeit Immobilien GmbH', [('Suitehome Wohnen-auf-zeit', 'Köln', '')]),
    ('RM Rudolf Müller Medien Verwaltung GmbH', [('1A Müller Immobilien', 'Köln', '')]),
]


def test_group_link_bad_name_only_matches_go_to_review(tmp_path):
    for n, (entity, others) in enumerate(BAD_GROUP):
        db = core.connect(tmp_path / f't{n}.sqlite')
        _gp(db, 'k', 'Kappa Wohnen GmbH & Co. KG', entity, others)
        p = merge.plan(db)
        assert p['groups'] == [], entity
        if entity.startswith('BBF'):                  # KG target is never a general partner: dropped, not even reviewed
            continue
        assert any(r['reason'].startswith('possible group link (name only)') and entity in r['reason'] for r in p['review']), entity


def test_group_link_truncated_fragment_dropped(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _gp(db, 'k', 'Kappa Wohnen GmbH & Co. KG', 'zeit Immobilien GmbH', [('Zeit Immobilien', 'Köln', '')])
    p = merge.plan(db)
    assert p['groups'] == [] and not any('possible group link' in r['reason'] for r in p['review'])


def test_group_link_distinctive_name_and_city(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 's', 'Stenner Immobilien KG', city='Hamburg')
    _lead(db, 'a', 'Stenner AG - Vermögensaufbau', city='Hamburg')
    _lead(db, 'b', 'Stenner Verwaltung', city='München')
    _imp(db, 's', 'Stenner Immobilien KG · Amtsgericht Hamburg · HRA 99 · persönlich haftende Gesellschafterin: Stenner AG · Amtsgericht Hamburg · HRB 55')
    g = merge.plan(db)['groups']
    assert [(x['lead'], x['target']) for x in g] == [('s', 'a')]


def test_group_link_distinctive_name_other_city_no_link(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 's', 'Rapp Wohnen KG', city='Bonn', website='https://rapp-wohnen.de')
    _lead(db, 'a', 'Rapp Bautraeger Gmbh', city='Köln', website='https://rapp-bau.de')
    _imp(db, 's', 'Rapp Wohnen KG · Amtsgericht Bonn · HRA 99 · persönlich haftende Gesellschafterin: Rapp Bautraeger GmbH · Amtsgericht Bonn · HRB 55')
    p = merge.plan(db)
    assert p['groups'] == [] and any('possible group link (name only)' in r['reason'] for r in p['review'])


def test_group_link_register_number_cases(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'v', 'Vanmeer', city='Hamburg')
    _lead(db, 'h', 'Hamburger Vermögensverwaltungsgesellschaft mbH', city='Hamburg')
    _imp(db, 'v', 'Vanmeer GmbH · Amtsgericht Hamburg · HRB 11111 · persönlich haftende Gesellschafterin: Hamburger Verm. GmbH · Amtsgericht Hamburg · HRB 89179')
    _imp(db, 'h', 'Hamburger Vermögensverwaltungsgesellschaft mbH · Amtsgericht Hamburg · HRB 89179')
    g = merge.plan(db)['groups']
    assert ('v', 'h') in [(x['lead'], x['target']) for x in g] and 'register number' in g[0]['via']


def _notes(db, lead_id):
    from lead_scraper import score
    score.score_lead(db, lead_id)
    return db.execute('SELECT call_notes FROM scores WHERE lead_id=?', (lead_id,)).fetchone()[0] or ''


def test_doubtful_pair_not_merged_and_noted_in_both_call_notes(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Nordlicht Wohnungsbaugenossenschaft eG', website='https://nordlicht.example')
    _lead(db, 'b', 'Nordlicht Betreuungs GmbH', website='https://www.nordlicht.example/')        # same domain + address, other legal entity
    r = merge.run(db, 'hh')
    assert r['applied'] == [] and len(r['doubtful']) == 1 and r['doubtful_new'] == 1
    assert db.execute('SELECT count(*) FROM leads WHERE excluded IS NOT NULL').fetchone()[0] == 0
    assert db.execute('SELECT count(*) FROM possible_duplicates').fetchone()[0] == 2
    na, nb = _notes(db, 'a'), _notes(db, 'b')
    assert 'Mögliche Dublette / gleiche Firma wie „Nordlicht Betreuungs GmbH“ (gleiche Domain + Adresse) – im Gespräch klären' in na
    assert 'gleiche Firma wie „Nordlicht Wohnungsbaugenossenschaft eG“' in nb
    assert merge.run(db, 'hh')['doubtful_new'] == 0                                              # idempotent


def test_doubtful_different_register_numbers_and_holding(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Sigma Verwaltung GmbH', website='https://sigma.example')
    _lead(db, 'b', 'Sigma Verwaltung GmbH', website='https://sigma.example')
    _imp(db, 'a', 'Sigma Verwaltung GmbH Amtsgericht Köln HRB 11')
    _imp(db, 'b', 'Sigma Verwaltung GmbH Amtsgericht Köln HRB 22')
    _lead(db, 'c', 'Tau Holding GmbH', website='https://tau.example', street='Ringstr. 1')
    _lead(db, 'd', 'Tau Immobilien GmbH', website='https://tau.example', street='Ringstr. 1')
    p = merge.plan(db)
    assert p['merges'] == []
    assert {x['ids'] for x in p['doubtful']} == {('a', 'b'), ('c', 'd')}
    assert {x['why'] for x in p['doubtful']} == {'verschiedene Registernummern', 'Holding / Gruppe und Einzelfirma'}


def test_same_firm_other_spelling_still_merges(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', 'Gamma Immobilien und Hausverwaltung GmbH', website='https://gamma.example')
    _lead(db, 'b', 'GAMMA Immobilien & Hausverwaltung', website='https://gamma.example')
    _lead(db, 'c', 'Delta-Haus Verwaltung GmbH', website='https://delta.example', street='Ringweg 2')
    _lead(db, 'd', 'Delta Haus', website='https://delta.example', street='Ringweg 2')
    r = merge.run(db, 'hh')
    assert len(r['applied']) == 2 and r['doubtful'] == []
    assert db.execute("SELECT count(*) FROM leads WHERE excluded LIKE 'duplicate of %'").fetchone()[0] == 2


# ------------------------------------------------------------------ group_links (pinned behaviour)
def _group_links_reference(db, leads, reg, own, pair_keys, review=None):
    """The pre-index implementation (every register entry against every lead), kept to pin the result."""
    by_no = {}
    for k, rs in own.items():
        for r in rs:
            by_no.setdefault(k, r['lead_id'])
    pw = merge.place_words(db)
    memo: dict = {}
    out, seen = [], set()
    for r in reg:
        if r['role'] == 'own' or r['lead_id'] not in leads:
            continue
        target, via = None, None
        if merge.court_key(r['court']) and (r['reg_type'], merge.re.sub(r'[^0-9A-Za-z]', '', r['reg_no']).upper(), merge.court_key(r['court'])) in by_no:
            target = by_no[(r['reg_type'], merge.re.sub(r'[^0-9A-Za-z]', '', r['reg_no']).upper(), merge.court_key(r['court']))]
            via = f'register number {r["reg_type"]} {r["reg_no"]} {r["court"]}'
        if not target and r['role'] in ('general_partner', 'parent') and r['entity_name']:
            for i, l in leads.items():
                if i == r['lead_id'] or (r['role'] == 'general_partner' and merge._legal_sig(l['name']) == 'kg'):
                    continue
                ok, loose = merge._group_name_match(pw, r['entity_name'], l, leads[r['lead_id']], memo)
                if ok:
                    target, via = i, f'{r["role"]} named in the Impressum'
                    break
                if loose and review is not None and frozenset((i, r['lead_id'])) not in pair_keys:
                    review.append({'ids': [r['lead_id'], i], 'stem': f'group {r["entity_name"]}',
                                   'reason': f'possible group link (name only): {r["entity_name"]} ~ {l["name"]}'})
        if not target or target == r['lead_id'] or frozenset((target, r['lead_id'])) in pair_keys:
            continue
        if (r['lead_id'], target) in seen:
            continue
        seen.add((r['lead_id'], target))
        out.append({'lead': r['lead_id'], 'target': target, 'relation': r['role'], 'via': via, 'quote': r['quote'],
                    'entity': r['entity_name'], 'page_id': r['page_id'], 'block_id': r['block_id']})
    return out


def _rr(lead_id, role, entity=None, reg_type='HRB', reg_no='1', court='Köln'):
    return {'lead_id': lead_id, 'role': role, 'entity_name': entity, 'reg_type': reg_type, 'reg_no': reg_no, 'court': court,
            'quote': 'q', 'page_id': 'p', 'block_id': 'b'}


def _gl(db, leads_spec, reg, own=None):
    """-> (out, review) of the new and the reference implementation, asserted identical."""
    for i, name, kw in leads_spec:
        _lead(db, i, name, **kw)
    leads = {l['id']: l for l in core.rows(db, 'SELECT rowid AS rid, * FROM leads ORDER BY rowid')}
    own = own or {}
    rn, ro = [], []
    n = merge.group_links(db, leads, reg, own, set(), rn)
    o = _group_links_reference(db, leads, reg, own, set(), ro)
    assert n == o and rn == ro
    return n, rn


def test_group_links_register_number(tmp_path):
    db = core.connect(tmp_path / 'g.sqlite')
    own = {('HRB', '4711', 'koeln'): [_rr('b', 'own', reg_no='4711')]}
    reg = [_rr('a', 'parent', 'Zeta Holding GmbH', reg_no='4711')]
    out, review = _gl(db, [('a', 'Alpha Wohnen GmbH', {}), ('b', 'Beta Immo GmbH', {})], reg, own)
    assert [(x['lead'], x['target'], x['via']) for x in out] == [('a', 'b', 'register number HRB 4711 Köln')]


def test_group_links_general_partner_domain(tmp_path):
    db = core.connect(tmp_path / 'g.sqlite')
    reg = [_rr('a', 'general_partner', 'Quarzfeld Verwaltungs GmbH', reg_no='', court='')]
    out, review = _gl(db, [('a', 'Quarzfeld Objekt GmbH & Co. KG', {'website': 'https://quarzfeld-gruppe.de', 'city': 'Köln'}),
                           ('b', 'Quarzfeld GmbH', {'website': 'https://www.quarzfeld-gruppe.de', 'city': 'Bonn'})], reg)
    assert [(x['lead'], x['target'], x['relation']) for x in out] == [('a', 'b', 'general_partner')]


def test_group_links_loose_name_only_review(tmp_path):
    db = core.connect(tmp_path / 'g.sqlite')
    reg = [_rr('a', 'parent', 'Quarzfeld GmbH', reg_no='', court='')]
    out, review = _gl(db, [('a', 'Alpha Wohnen GmbH', {'city': 'Köln'}),
                           ('b', 'Quarzfeld GmbH', {'city': 'Bonn', 'website': 'https://b-quarz.de'})], reg)
    assert out == []
    assert [(x['ids'], x['stem']) for x in review] == [(['a', 'b'], 'group Quarzfeld GmbH')]
    assert 'name only' in review[0]['reason']


def test_group_links_general_partner_skips_kg_target(tmp_path):
    db = core.connect(tmp_path / 'g.sqlite')
    spec = [('a', 'Alpha Wohnen GmbH', {}), ('b', 'Quarzfeld Objekt GmbH & Co. KG', {})]
    out, review = _gl(db, spec, [_rr('a', 'general_partner', 'Quarzfeld Objekt', reg_no='', court='')])
    assert out == [] and review == []
    # a parent entity is not subject to that rule
    out, review = _gl(core.connect(tmp_path / 'g2.sqlite'), spec, [_rr('a', 'parent', 'Quarzfeld Objekt', reg_no='', court='')])
    assert [(x['lead'], x['target']) for x in out] == [('a', 'b')]


def test_group_links_first_match_in_leads_order(tmp_path):
    db = core.connect(tmp_path / 'g.sqlite')
    reg = [_rr('a', 'parent', 'Quarzfeld GmbH', reg_no='', court='')]
    spec = [('a', 'Alpha Wohnen GmbH', {}), ('c', 'Quarzfeld GmbH', {}), ('b', 'Quarzfeld GmbH', {})]
    out, review = _gl(db, spec, reg)
    assert [(x['lead'], x['target']) for x in out] == [('a', 'c')]      # c was inserted before b
