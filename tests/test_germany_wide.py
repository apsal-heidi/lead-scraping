"""Offline tests for M2 (Germany-wide sources by AGS), M3 (city portals) and M4 follow-up (never lose data on a Stage 1 rerun).
Boundaries here are synthetic boxes; nothing reads data/geo or the network."""
import json

import duckdb
import pytest
import shapely

from lead_scraper import core, directories, geo, noinfo, portals, osm
from lead_scraper import discovery as d
from lead_scraper import search
from test_discovery import rec

A, B, C = '12345001', '12345002', '12999001'      # A and B in county 12345, C elsewhere


def box(x0, y0, x1, y1):
    return shapely.box(x0, y0, x1, y1)


@pytest.fixture
def bounds(tmp_path, monkeypatch):
    p = tmp_path / 'gem.parquet'
    c = duckdb.connect()
    c.execute('CREATE TABLE g(ags VARCHAR, name VARCHAR, county_ags VARCHAR, minx DOUBLE, miny DOUBLE, maxx DOUBLE, maxy DOUBLE, npts INTEGER, wkb BLOB)')
    for ags, name, g in ((A, 'Alt-Stadt', box(9.0, 53.0, 10.0, 54.0)), (B, 'Beta (Saale)', box(10.0, 53.0, 11.0, 54.0)),
                         (C, 'Gamma', box(20.0, 53.0, 21.0, 54.0))):
        c.execute('INSERT INTO g VALUES (?,?,?,?,?,?,?,?,?)', (ags, name, ags[:5], *g.bounds, 5, shapely.to_wkb(g)))
    c.execute(f"COPY g TO '{p}' (FORMAT parquet)")
    b = geo.Boundaries(p)
    monkeypatch.setitem(geo._BOUNDARIES, str(geo.BOUNDARIES), b)
    return b


@pytest.fixture
def db(tmp_path, bounds):
    db = core.connect(tmp_path / 't.sqlite')
    geo.ensure(db)
    for i, (ags, name, wave, pc) in enumerate(((A, 'Alt-Stadt', 1, '10001'), (B, 'Beta (Saale)', 3, '10002'), (C, 'Gamma', 3, '20001'))):
        db.execute('INSERT INTO municipalities(ags,name,slug,state,county_ags,county,population,wave,batch_no,ord,postcode) '
                   'VALUES (?,?,?,?,?,?,?,?,?,?,?)', (ags, name, geo.slugify(name), 'Teststaat', ags[:5], 'K', 1000, wave, 1, i + 1, pc))
    db.commit()
    return db


# ---------------------------------------------------------------- geo
def test_locate_and_bbox(bounds):
    assert bounds.locate(9.5, 53.5) == A and bounds.locate(10.5, 53.5) == B
    assert bounds.locate(15.0, 53.5) is None and bounds.locate(None, 53.5) is None
    assert bounds.locate(9.99999, 53.5) in (A, B)
    assert bounds.locate(10.0003, 55.0) is None
    assert bounds.locate_many([9.5, 20.5], [53.5, 53.5]) == [A, C]
    assert bounds.bbox(A) == (9.0, 53.0, 10.0, 54.0)
    assert bounds.bbox('12345') == (9.0, 53.0, 11.0, 54.0)             # county = union of its municipalities
    assert bounds.municipalities_of('12345') == [A, B]


def test_assign_by_address_and_polygon_first(bounds):
    table = {'10001': {A: 5}, '10500': {A: 1, B: 1}, '10600': {A: 9, B: 1}}
    assert geo.assign_by_address('10001', 'Whatever', bounds, table) == A
    assert geo.assign_by_address('10500', 'Beta', bounds, table) == B                  # town name decides
    assert geo.assign_by_address('10500', 'Unknown', bounds, table) is None            # ambiguous
    assert geo.assign_by_address('10600', 'Ortsteil X', bounds, table) == A            # >= 80 % share
    assert geo.assign_by_address(None, 'Gamma', bounds, table) == C                    # unique name, no postcode
    assert geo.assign_by_address(None, 'Beta', bounds, table) == B                     # 'Beta (Saale)' via variant
    assert geo.assign(53.5, 10.5, '10001', 'Alt-Stadt', bounds) == (B, 'polygon')      # coordinates beat the address
    assert geo.assign(None, None, '10001', 'x', bounds)[1] in ('address', 'none')


def test_postcodes_for(bounds, db):
    table = {'10001': {A: 5}, '10500': {A: 1, B: 4}, '10600': {A: 9, B: 1}}
    assert geo.postcodes_for(B, table=table, db=db) == ['10002', '10500']
    assert geo.postcodes_for(A, table=table, db=db) == ['10001', '10600']


# ---------------------------------------------------------------- discovery by AGS
def test_city_for_ags_and_in_city(db):
    city = d.city_for_ags(db, B)
    assert city.ags == B and city.key == 'beta-saale' and city.bbox == (10.0, 53.0, 11.0, 54.0) and city.wave == 'w3'
    assert 'beta' in city.aliases
    r = rec('x1', 'Beta Hausverwaltung', locality='Anderswo', postcode='99999')
    r['bbox'] = {'xmin': 10.5, 'xmax': 10.5, 'ymin': 53.5, 'ymax': 53.5}
    assert d.in_city(r, city)                                                           # by coordinates, address ignored
    assert not d.in_city(r, d.city_for_ags(db, A))
    assert d.in_city({**r, 'ags': A}, d.city_for_ags(db, A))                          # stored column wins


def test_run_municipality_from_germany_extract(db, tmp_path):
    src = tmp_path / 'g.parquet'
    c = duckdb.connect()
    rows = [rec('a1', 'Alt Hausverwaltung', websites=['https://alt-hv.de'], phones=['+4930123456'], postcode='10001', locality='Alt-Stadt'),
            rec('b1', 'Beta Hausverwaltung', postcode='10002', locality='Beta'),
            rec('b2', 'Beta Pizza', primary='pizza_restaurant', postcode='10002')]
    rows[1]['bbox'] = rows[2]['bbox'] = {'xmin': 10.5, 'xmax': 10.5, 'ymin': 53.5, 'ymax': 53.5}
    rows[0]['bbox'] = {'xmin': 9.5, 'xmax': 9.5, 'ymin': 53.5, 'ymax': 53.5}
    for r in rows:
        r['ags'] = d.record_ags(r)
    c.execute('CREATE TABLE t(id VARCHAR, names STRUCT("primary" VARCHAR), websites VARCHAR[], phones VARCHAR[], emails VARCHAR[], '
              'addresses STRUCT(freeform VARCHAR, locality VARCHAR, postcode VARCHAR, region VARCHAR, country VARCHAR)[], '
              'taxonomy STRUCT("primary" VARCHAR, hierarchy VARCHAR[], alternates VARCHAR[]), basic_category VARCHAR, '
              'operating_status VARCHAR, bbox STRUCT(xmin DOUBLE, xmax DOUBLE, ymin DOUBLE, ymax DOUBLE), ags VARCHAR)')
    for r in rows:
        c.execute('INSERT INTO t VALUES (?,?,?,?,?,?,?,?,?,?,?)', (r['id'], r['names'], r['websites'], r['phones'], r['emails'],
                                                                  r['addresses'], r['taxonomy'], r['basic_category'], r['operating_status'], r['bbox'], r['ags']))
    c.execute(f"COPY t TO '{src}' (FORMAT parquet)")
    rep = d.run_municipality(db, B, fetch_impressum=False, path=src)
    assert rep['in_city'] == 1 and rep['inserted'] == 1 and rep['kept'] == 1
    lead = core.rows(db, "SELECT * FROM leads")[0]
    assert lead['batch'] == 'beta-saale' and lead['city'] == 'Beta (Saale)' and lead['wave'] == 'w3'
    assert 'ags' not in json.loads(lead['raw_json'])
    assert d.load_records_for_ags(A, src)[0]['id'] == 'a1'


# ---------------------------------------------------------------- OSM by AGS
def el(i, lat, lon, tags):
    return {'type': 'node', 'id': i, 'lat': lat, 'lon': lon, 'tags': {'office': 'property_management', **tags}}


def test_osm_area_filter():
    assert osm.area_filter('05158016') == '["boundary"="administrative"]["de:amtlicher_gemeindeschluessel"="05158016"]'
    assert '~"^05158(000)?$"' in osm.area_filter('05158')


def test_osm_run_area_county_assigns_by_polygon(db, tmp_path):
    data = {'osm3s': {'timestamp_osm_base': 't'}, 'elements': [
        el(1, 53.5, 10.5, {'name': 'Beta WEG-Verwaltung'}),         # municipality B (wave 3)
        el(2, 53.5, 9.5, {'name': 'Alt WEG-Verwaltung'}),           # municipality A (wave 1: skipped by default)
        el(3, 53.5, 15.0, {'name': 'Draussen Verwaltung'}),         # outside everything
    ]}
    cache = tmp_path / 'osm'
    key = osm.cache_path(geo.boundaries().bbox('12345'), None, cache)
    key.parent.mkdir(parents=True)
    key.write_text(json.dumps(data))
    rep = osm.run_area(db, '12345', cache_dir=cache)
    assert rep['municipalities'] == 1 and rep['new_leads'] == 1 and rep['outside_targets'] == 2
    lead = core.rows(db, 'SELECT * FROM leads')[0]
    assert lead['batch'] == 'beta-saale' and lead['source'] == 'osm' and lead['city'] == 'Beta (Saale)'
    rep2 = osm.run_area(db, '12345', cache_dir=cache, waves=(1, 3))
    assert rep2['municipalities'] == 2 and core.rows(db, "SELECT count(*) n FROM leads")[0]['n'] == 2


def test_osm_run_area_municipality_uses_area_marker(db, tmp_path):
    city = d.city_for_ags(db, A)
    data = {'osm3s': {}, 'elements': [
        el(7, 53.5, 10.5, {'name': 'Im Gebiet Hausverwaltung'}),     # polygon says B, but the OSM area lists it
        {'type': osm.AREA_MARKER, 'id': 1, 'tags': {'members': 'node/7'}},
        el(8, 53.5, 10.6, {'name': 'Nachbar Hausverwaltung'}),
    ]}
    cache = tmp_path / 'osm'
    p = osm.cache_path(city.bbox, osm.area_filter(A), cache)
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(data))
    rep = osm.run_area(db, A, cache_dir=cache)
    assert rep['in_city'] == 1 and rep['new_leads'] == 1


# ---------------------------------------------------------------- directories
def test_parse_new_association_lists():
    bb = '''<ul id="all-contacts"><li id="cl-1"><div class="contact-list-hidden-name">X</div>
      <span class="contact-list-contact-name">Muster Immobilien GmbH</span><span class="contact-list-phone contact-list-phone-1"><a href="tel:03000">030-00</a></span>
      <div class="contact-list-address"><span class="contact-list-address-line-1">Rembrandtstraße 16</span><span class="contact-list-address-country-and-state">12157 Berlin</span></div>
      <div class="contact-list-custom-field-value"><a href="http://www.muster-immo.example">www.muster-immo.example</a></div></li></ul>'''
    r = directories.parse_vdiv_bb(bb, 'u')[0]
    assert (r['name'], r['postcode'], r['city'], r['website'], r['association']) == ('Muster Immobilien GmbH', '12157', 'Berlin', 'http://www.muster-immo.example', 'VDIV Berlin-Brandenburg')
    nds = 'x<script>var m=[{"name":"M \\u0026 M Hausverwaltung","zip":"38690","phone":"05321 / 00","lat":51.9,"lon":10.4,"page":"http://muster-hv.example/","address":"1, Musterweg, Goslar, Niedersachsen","email":"i@muster-hv.example"}];</script>'
    r = directories.parse_vdiv_nds(nds, 'u')[0]
    assert (r['city'], r['street'], r['postcode'], r['lat']) == ('Goslar', 'Musterweg 1', '38690', 51.9)
    rps = '<div class="single-mitglied"><h2 class="single-mitglied__title">Muster Verwaltung</h2><p class="single-mitglied__adresse">Musterstraße 5<br>53424 Remagen</p><p class="single-mitglied__website">http://www.muster-verw.example</p></div>'
    r = directories.parse_vdiv_rps(rps, 'u')[0]
    assert (r['street'], r['postcode'], r['city']) == ('Musterstraße 5', '53424', 'Remagen')
    by = '<a class="company" href="http://x.de"><span class="company__name"> Bau eG </span><span class="company__address"> 91522&nbsp;Ansbach </span></a><div class="company" href=""><span class="company__name">Ohne Ort</span><span class="company__address">&nbsp;</span></div>'
    out = directories.parse_vdw_by(by, 'u')
    assert out[0]['postcode'] == '91522' and out[0]['city'] == 'Ansbach' and out[1]['city'] == ''
    vtw = '<li class="mitglied-item"><a href="http://wbg.de" class="fw-bold">WBG eG</a><span class="float-md-end">Weimar</span></li><li class="mitglied-item"><span class="fw-bold">Ohne Link</span><span>Gera</span></li>'
    out = directories.parse_vtw(vtw, 'u')
    assert [(c['name'], c['city'], c['website']) for c in out] == [('WBG eG', 'Weimar', 'http://wbg.de'), ('Ohne Link', 'Gera', '')]
    assert directories._plz_city('Brandenburg 14776') == ('14776', 'Brandenburg')
    assert directories._plz_city('Ahrensfelde, Deutschland') == ('', 'Ahrensfelde')


def test_apply_candidates_matches_adds_and_is_idempotent(db):
    lead = {'id': 'L1', 'name': 'Beta Hausverwaltung GmbH', 'street': None, 'postcode': '10002', 'city': 'Beta (Saale)', 'state': 'T',
            'website': 'https://beta-hv.de', 'main_phone': None, 'general_email': None, 'lat': None, 'lon': None, 'category': 'property_management',
            'source': 'overture', 'source_ids': '[]', 'raw_json': '{}', 'wave': 'w3', 'batch': 'beta-saale'}
    d.upsert_leads(db, [lead])
    c1 = directories.cand('vdiv_x', 'VDIV Test', 'http://list', 'Beta Hausverwaltung', 'https://www.beta-hv.de', postcode='10002', city='Beta')
    c2 = directories.cand('vdiv_x', 'VDIV Test', 'http://list', 'Neue Verwaltung KG', 'https://neu.de', postcode='10002', city='Beta')
    c3 = directories.cand('vdiv_x', 'VDIV Test', 'http://list', 'Nirgendwo', postcode='99999', city='Nowhere')
    cands = [c1, c2, c3]
    for c, a in zip(cands, (B, B, None)):
        c['ags'] = a
    rep = directories.apply_candidates(db, cands)
    assert rep['matched'] == 1 and rep['added'] == 1 and rep['unassigned'] == 1
    assert core.rows(db, "SELECT count(*) n FROM facts WHERE kpi=10")[0]['n'] == 2         # matched lead + new member lead
    new = core.rows(db, "SELECT * FROM leads WHERE source='directory'")[0]
    assert new['batch'] == 'beta-saale' and new['category'] == 'property_management'
    directories.apply_candidates(db, cands)
    assert core.rows(db, "SELECT count(*) n FROM facts WHERE kpi=10")[0]['n'] == 2
    assert core.rows(db, "SELECT count(*) n FROM leads")[0]['n'] == 2
    assert directories.apply_candidates(db, cands, only_ags=A)['members'] == 0


# ---------------------------------------------------------------- M3 portals
@pytest.fixture
def places():
    portals.set_places(['Köln', 'Essen', 'München', 'Bad Homburg v.d.Höhe', 'Mettmann', 'Hamburg', 'Hilden'])
    yield
    portals.set_places(None)


@pytest.mark.parametrize('host', [
    'muenchen.de', 'www.essen.de', 'koeln.de', 'koln.de', 'stadt-koeln.de', 'landkreis-mettmann.de', 'kreis-mettmann.de',
    'gemeinde-hilden.de', 'samtgemeinde-hilden.de', 'amt-hilden.de', 'verbandsgemeinde-hilden.de', 'bad-homburg.de', 'badhomburg.de',
    'xyz.nrw.de', 'www.a.bayern.de', 'stadtplanung.hamburg.de', 'x.berlin.de', 'https://www.hilden.de/rathaus',
    'meinestadt.de', 'stadtbranchenbuch.com', 'cylex.de', 'cylex-branchenbuch.de', 'cylex.com', 'golocal.de'])
def test_portals_are_platforms(places, host):
    assert portals.is_city_portal(host)
    assert search.host_class('https://' + host.removeprefix('https://')) in ('directory', 'platform')


@pytest.mark.parametrize('host', [
    'firm-nrw.de', 'hausverwaltung-hamburg.de', 'koeln-immobilien.de', 'immobilien.koeln', 'immo.hamburg', 'stadtwerke-koeln.de',
    'stadtbau.de', 'mueller-hv.de', 'kreis-unbekannt.de', 'hilden.immo', 'hausverwaltung.de', 'wohnen-in-essen.de'])
def test_firm_domains_with_place_names_stay_firm_sites(places, host):
    assert not portals.is_city_portal(host)
    assert search.host_class('https://' + host) == 'web'
    assert not d.is_platform_domain(d.registrable(host))
    assert d.normalise_website('https://' + host) == f'https://{host}'


def test_portal_wired_into_dedup_website_and_noinfo(places, tmp_path):
    assert d.is_platform_domain('essen.de') and d.is_platform_domain('nrw.de')
    assert d.domain_keys('https://www.essen.de/x', None) == set()
    assert d.normalise_website('https://www.essen.de/hv') is None
    assert d.normalise_website('https://stadt-hilden.de') is None
    assert d.domain_keys('https://hv-essen.de', None) == {'hv-essen.de'}
    db = core.connect(tmp_path / 'n.sqlite')
    for i, site in enumerate(('https://www.essen.de/firma', 'https://hv-essen.de')):
        db.execute("INSERT INTO leads(id,name,website,research_status,batch) VALUES (?,?,?,'qualify_done','b')", (f'L{i}', f'F{i}', site))
    db.commit()
    assert noinfo.find(db, ['L0', 'L1']) == {'L0'}                 # portal link alone is no website


# ---------------------------------------------------------------- M4 follow-up
def base(**kw):
    r = {'id': 'L1', 'name': 'Alt GmbH', 'street': 'Weg 1', 'postcode': '10001', 'city': 'Alt-Stadt', 'state': 'T',
         'website': 'https://alt.de', 'main_phone': '+4930123456', 'general_email': 'i@alt.de', 'lat': 53.5, 'lon': 9.5,
         'category': 'property_management', 'source': 'overture',
         'source_ids': core.jdump([{'source': 'overture', 'id': 'o1', 'release': 'r1'}]), 'raw_json': '{"a": 1}', 'wave': 'w1', 'batch': 'alt'}
    r.update(kw)
    return r


EMPTY = dict(name='', street=None, postcode='  ', city=None, website='', main_phone=None, general_email=None, lat=None, lon=None, category=None)


@pytest.mark.parametrize('status', [None, 'not_started', 'qualify_done', 'deep_done'])
def test_rerun_empty_values_never_overwrite(tmp_path, status):
    db = core.connect(tmp_path / 'u.sqlite')
    d.upsert_leads(db, [base()])
    if status:
        db.execute('UPDATE leads SET research_status=? WHERE id=?', (status, 'L1'))
        db.commit()
    d.upsert_leads(db, [base(**EMPTY, source_ids='[]')])
    r = core.rows(db, 'SELECT * FROM leads')[0]
    for k, v in base().items():
        if k not in ('source_ids',):
            assert r[k] == v, k


def test_rerun_refresh_rules(tmp_path):
    db = core.connect(tmp_path / 'u.sqlite')
    new = base(name='Neu GmbH', street='Neu 2', postcode='10009', city='Neustadt', category='real_estate_agent', lat=53.6, lon=9.6,
               website='https://neu.de', main_phone='+4930999999', general_email='n@neu.de', batch='anders',
               source_ids=core.jdump([{'source': 'overture', 'id': 'o1', 'release': 'r2'}]))
    d.upsert_leads(db, [base()])
    d.upsert_leads(db, [new])                                      # not_started: base fields refresh, contacts do not
    r = core.rows(db, 'SELECT * FROM leads')[0]
    assert (r['name'], r['street'], r['postcode'], r['city'], r['category'], r['lat'], r['lon']) == ('Neu GmbH', 'Neu 2', '10009', 'Neustadt', 'real_estate_agent', 53.6, 9.6)
    assert (r['website'], r['main_phone'], r['general_email']) == ('https://alt.de', '+4930123456', 'i@alt.de')
    assert r['batch'] == 'alt'
    assert len(json.loads(r['source_ids'])) == 2                  # merged, old entry kept
    db.execute("UPDATE leads SET research_status='qualify_done' WHERE id='L1'")
    db.commit()
    d.upsert_leads(db, [base(name='Dritter Name', street='X 3', source_ids=core.jdump([{'source': 'osm', 'id': 'n1'}]))])
    r = core.rows(db, 'SELECT * FROM leads')[0]
    assert (r['name'], r['street']) == ('Neu GmbH', 'Neu 2')      # researched: no refresh
    assert len(json.loads(r['source_ids'])) == 3


def test_rerun_fills_empty_fields_and_empty_batch(tmp_path):
    db = core.connect(tmp_path / 'u.sqlite')
    d.upsert_leads(db, [base(**{**EMPTY, 'name': 'Alt GmbH'}, batch='')])
    db.execute("UPDATE leads SET research_status='qualify_done'")
    db.commit()
    d.upsert_leads(db, [base()])
    r = core.rows(db, 'SELECT * FROM leads')[0]
    assert (r['website'], r['main_phone'], r['general_email'], r['batch'], r['street']) == ('https://alt.de', '+4930123456', 'i@alt.de', 'alt', 'Weg 1')


def test_apply_candidates_never_excludes_existing_leads(db):
    def lead(i, status, name):
        return {'id': i, 'name': name, 'street': None, 'postcode': '10002', 'city': 'Beta (Saale)', 'state': 'T', 'website': None,
                'main_phone': '+4930123456', 'general_email': None, 'lat': None, 'lon': None, 'category': 'property_management',
                'source': 'overture', 'source_ids': '[]', 'raw_json': '{}', 'wave': 'w3', 'batch': 'beta-saale', 'research_status': status}
    d.upsert_leads(db, [lead(f'E{n}', 'deep_done' if n == 1 else 'qualify_done', f'Firma Nummer{n} Verwaltung') for n in range(1, 5)])
    db.execute("UPDATE leads SET research_status=CASE id WHEN 'E1' THEN 'deep_done' ELSE 'qualify_done' END")
    db.commit()
    c = directories.cand('vdiv_x', 'VDIV Test', 'http://list', 'Ganz Anderer Name', phone='030 123456', postcode='10002', city='Beta')
    c['ags'] = B
    rep = directories.apply_candidates(db, [c])
    assert rep['added'] == 1
    old = core.rows(db, "SELECT id, excluded FROM leads WHERE source='overture'")
    assert all(r['excluded'] is None for r in old), old                       # existing (researched) leads untouched
    new = core.rows(db, "SELECT excluded FROM leads WHERE source='directory'")[0]
    assert new['excluded'] == 'duplicate of E1'                                 # the new row may still become a duplicate
