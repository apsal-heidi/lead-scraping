"""Offline tests for discovery: relevance/city filter, exclusion rule, dedup, pipeline idempotency."""
import json

import pytest

from lead_scraper import core
from lead_scraper import discovery as d

HH = d.CITIES['hamburg']


def rec(oid, name, primary='property_management', alternates=None, hierarchy=None, locality='Hamburg',
        postcode='22765', region='DE-HH', country='DE', websites=None, phones=None, emails=None,
        status='open', confidence=0.8):
    return {
        'id': oid, 'names': {'primary': name}, 'confidence': confidence,
        'taxonomy': {'primary': primary, 'alternates': alternates, 'hierarchy': hierarchy or []},
        'basic_category': None, 'websites': websites, 'phones': phones, 'emails': emails,
        'addresses': [{'freeform': 'Teststr. 1', 'locality': locality, 'postcode': postcode,
                       'region': region, 'country': country}],
        'operating_status': status, 'bbox': {'xmin': 9.93, 'xmax': 9.93, 'ymin': 53.55, 'ymax': 53.55},
    }


# ------------------------------------------------------------ relevance
@pytest.mark.parametrize('kw,expected', [
    (dict(name='Foo GmbH', primary='property_management'), 'category'),
    (dict(name='Foo GmbH', primary='real_estate_agent'), 'category'),
    (dict(name='Foo GmbH', primary='lodging', alternates=['housing_cooperative']), 'category'),
    (dict(name='Foo', primary='builder', hierarchy=['services_and_business', 'real_estate_service', 'builder', 'home_developer']), 'category'),
    (dict(name='Foo Vermessung', primary='land_surveying', hierarchy=['services_and_business', 'real_estate_service', 'land_surveying']), None),
    (dict(name='Müller Hausverwaltung GmbH', primary='janitorial_service'), 'name'),
    (dict(name='WEG-Verwaltung Nord', primary='professional_service'), 'name'),
    (dict(name='Grundstücksverwaltung Meyer', primary=None), 'name'),
    (dict(name='Wohnungsbaugenossenschaft Süderelbe', primary='condominium'), 'name'),
    (dict(name='Bau & Wohngenossenschaft Osterkirchenviertel eG', primary='building_or_construction_service'), 'name'),
    (dict(name='Acme Property Management', primary='b2b_service'), 'name'),
    (dict(name='Harms Vermögensverwaltung GmbH', primary='business_consulting'), None),
    (dict(name='Wendler Verwaltungsgesellschaft mbH', primary='road_contractor'), None),
    (dict(name='Rohrleitungsbau Genossenschaft', primary='plumbing'), None),
    (dict(name='Café Zeit', primary='cafe'), None),
])
def test_relevance(kw, expected):
    assert d.relevance(rec('x', **kw)) == expected


@pytest.mark.parametrize('kw,expected', [
    (dict(), True),
    (dict(locality='HAMBURG', postcode='20095'), True),
    (dict(locality='Hamburg-Altona', postcode='22767'), True),
    (dict(locality='Ottensen', postcode='22765'), True),
    (dict(locality='St. Pauli', postcode='20359'), True),
    (dict(locality='Hamburg', postcode=None), True),
    (dict(locality=None, postcode='22765', region='DE-HH'), True),
    (dict(locality=None, postcode='21039', region='DE-SH'), False),
    (dict(locality='Wentorf bei Hamburg', postcode='21465'), False),
    (dict(locality='Hamburg', postcode='21465'), False),          # postcode outside Hamburg
    (dict(locality='Seevetal', postcode='21217'), False),
    (dict(locality='Oststeinbek', postcode='22113'), False),       # shared postcode, other town
    (dict(locality='Norderstedt', postcode='22844'), False),
    (dict(country='AT'), False),
])
def test_in_city(kw, expected):
    assert d.in_city(rec('x', 'Foo Hausverwaltung', **kw), HH) is expected


# ------------------------------------------------------------ websites / domains
def test_normalise_website():
    assert d.normalise_website('https://www.Mueller-HV.de/impressum?x=1') == 'https://www.mueller-hv.de'
    assert d.normalise_website('mueller-hv.de') == 'https://mueller-hv.de'
    assert d.normalise_website('http://foo.de/') == 'http://foo.de'
    assert d.normalise_website('https://www.facebook.com/muellerhv') is None
    assert d.normalise_website('mailto:info@foo.de') is None
    assert d.pick_website(['https://instagram.com/x', 'https://foo.de/a']) == 'https://foo.de'
    assert d.normalise_website('https://mueller.jimdofree.com/kontakt') == 'https://mueller.jimdofree.com'


def test_domain_keys_ignore_platforms_and_freemail():
    assert d.domain_keys('https://www.mueller-hv.de', 'info@mueller-hv.de') == {'mueller-hv.de'}
    assert d.domain_keys('https://shop.mueller-hv.de', None) == {'mueller-hv.de'}
    assert d.domain_keys('https://mueller.jimdofree.com', 'mueller@gmx.de') == set()
    assert d.domain_keys(None, 'info@other-firm.de') == {'other-firm.de'}
    assert d.domain_keys(None, 'x@web.de') == set()


# ------------------------------------------------------------ exclusion rule
@pytest.mark.parametrize('name,status,reason,caretaker', [
    ('Müller Hausverwaltung GmbH', 'open', None, False),
    ('Schmidt Immobilienmakler', 'open', None, False),        # brokers: flag, not exclusion
    ('Schmidt Immobilien Makler & Verwaltung', 'open', None, False),
    ('Maklerbüro Nord', None, None, False),
    ('Engel & Völkers Hamburg Ottensen', 'open', None, False),
    ('ista Deutschland GmbH', 'open', 'metering_competitor', False),
    ('Techem Energy Services', 'open', 'metering_competitor', False),
    ('Wärmemessdienst Nord GmbH', 'open', 'metering_competitor', False),
    ('Engelmann Hausverwaltung', 'open', None, False),          # surname, not the meter maker
    ('Glasreinigung Blitz', 'open', 'cleaning', False),
    ('Hausverwaltung & Gebäudereinigung Kurt', 'open', None, False),
    ('Hausmeisterservice & Gebäudereinigung Ali', 'open', None, True),
    ('Hauswart Peters', 'open', None, True),
    ('Nord Gewerbeimmobilien GmbH', 'open', 'commercial_only', False),
    ('Gewerbe- und Wohnimmobilien Meyer', 'open', None, False),
    ('Müller Hausverwaltung GmbH', 'permanently_closed', 'closed', False),
    ('XY Immobilien', 'open', None, False),                     # unclear -> kept
])
def test_classify(name, status, reason, caretaker):
    assert d.classify(name, 'real_estate_agent', status) == (reason, caretaker)


# ------------------------------------------------------------ dedup
def row(i, name, website=None, phone=None, email=None, postcode='22765', category='property_management', street='A 1'):
    return {'id': i, 'name': name, 'website': website, 'main_phone': phone, 'general_email': email,
            'postcode': postcode, 'category': category, 'street': street, 'raw_json': '{}'}


def test_dedup_domain_phone_name():
    rows = [
        row('a', 'Müller HV', website='https://www.mueller-hv.de'),
        row('b', 'Müller Hausverwaltung GmbH', website='http://mueller-hv.de', phone='+49 40 123456', email='info@mueller-hv.de'),
        row('c', 'Mueller HV Büro', phone='040 123456'),                        # phone -> b
        row('d', 'Schulz Immobilien GmbH', postcode='20095'),
        row('e', 'Schulz Immobilien', postcode='20095'),                        # name + postcode -> d
        row('f', 'Schulz Immobilien', postcode='22111'),                        # other postcode
    ]
    r = d.dedup(rows)
    assert r.cluster['a'] == r.cluster['b'] == r.cluster['c'] == 'b'           # b is most complete
    assert r.cluster['d'] == r.cluster['e']
    assert r.cluster['f'] == 'f'


def test_dedup_never_on_platform_hosts():
    rows = [row('a', 'Alpha HV', website='https://www.facebook.com/alpha'),
            row('b', 'Beta HV', website='https://www.facebook.com/beta'),
            row('c', 'Gamma HV', website='https://gamma.jimdofree.com', email='g@gmx.de'),
            row('d', 'Delta HV', website='https://delta.jimdofree.com', email='d@gmx.de')]
    r = d.dedup(rows)
    assert len(set(r.cluster.values())) == 4


def test_dedup_blocks_phone_match_across_different_domains():
    rows = [row('a', 'SAGA Unternehmensgruppe', website='https://saga.hamburg', phone='040 42666'),
            row('b', 'SAGA Siedlungs-AG Service', website='https://saga-service.de', phone='040 42666')]
    r = d.dedup(rows)
    assert r.cluster['a'] != r.cluster['b']
    assert r.blocked and r.blocked[0]['match'] == 'phone'
    assert r.group_review and r.group_review[0]['stem'] == 'saga'


def test_dedup_prefers_non_excluded_representative():
    rows = [row('a', 'Meyer Immobilienmakler', website='https://meyer.de', phone='040 1', email='a@meyer.de'),
            row('b', 'Meyer Hausverwaltung', website='https://meyer.de')]
    r = d.dedup(rows, own_reason={'a': 'broker', 'b': None})
    assert r.cluster['a'] == r.cluster['b'] == 'b'


# ------------------------------------------------------------ pipeline (offline, temp DB)
def records():
    return [
        rec('o1', 'Müller Hausverwaltung GmbH', websites=['https://www.mueller-hv.de'], phones=['+494012345678']),
        rec('o2', 'Müller Hausverwaltung', primary='real_estate_service', phones=['+49 40 12345678']),
        rec('o3', 'Schmidt Immobilienmakler', primary='real_estate_agent', websites=['https://schmidt.de']),
        rec('o4', 'Hausmeisterservice Ali', primary='janitorial_service'),            # not relevant (no mgmt term, no category)
        rec('o5', 'Hausmeister & Hausverwaltung Ali', primary='janitorial_service', emails=['ali@hv-ali.de']),
        rec('o6', 'Pizza Napoli', primary='pizza_restaurant'),
        rec('o7', 'Seevetal Hausverwaltung', locality='Seevetal', postcode='21217', region='DE-NI'),
        rec('o8', 'Alte Hausverwaltung', status='permanently_closed'),
    ]


def test_process_and_idempotent(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    rep = d.process(db, records(), HH, batch='t')
    assert rep['raw_rows_in_bbox'] == 8
    assert rep['relevant'] == 6 and rep['in_city'] == 5
    assert rep['inserted'] == 5 and rep['duplicates_merged'] == 1
    assert rep['excluded_by_reason'] == {'closed': 1}
    assert rep['caretaker_flags'] == 1 and rep['kept'] == 3 and rep['broker_flags'] == 1
    rows = {r['id']: r for r in core.rows(db, 'SELECT * FROM leads')}
    l1 = rows[core.ident('overture', 'o1')]
    assert l1['website'] == 'https://www.mueller-hv.de' and l1['state'] == 'Hamburg' and l1['wave'] == 'pilot'
    assert json.loads(l1['source_ids'])[0]['id'] == 'o1'
    l2 = rows[core.ident('overture', 'o2')]
    assert l2['excluded'] == f'duplicate of {l1["id"]}' and l2['cluster_id'] == l1['id']

    # simulate a later stage setting its own exclusion; a rerun must not overwrite it
    l5 = core.ident('overture', 'o5')
    db.execute("UPDATE leads SET excluded='website_says_caretaker_only', exclusion_evidence='q', "
               "caretaker_check='neither' WHERE id=?", (l5,))
    db.commit()
    rep2 = d.process(db, records(), HH, batch='t')
    assert rep2['inserted'] == 0 and rep2['updated'] == 5
    r5 = core.rows(db, 'SELECT excluded, caretaker_check FROM leads WHERE id=?', (l5,))[0]
    assert r5 == {'excluded': 'website_says_caretaker_only', 'caretaker_check': 'neither'}
    assert core.rows(db, 'SELECT COUNT(*) n FROM leads')[0]['n'] == 5

    # stale rows (no longer passing the filter) are removed on rerun
    rep3 = d.process(db, records()[:2], HH, batch='t')
    assert rep3['stale_removed'] == 3


def test_sample_for_review(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    d.process(db, records(), HH, batch='t')
    s = d.sample_for_review(db, n=50, seed=1, batch='t')
    assert {r['sample'] for r in s} == {'kept', 'excluded'}
    assert sum(r['sample'] == 'kept' for r in s) == 3          # the broker is kept (flagged)
    assert sum(r['sample'] == 'excluded' for r in s) == 2     # 1 rule exclusion + 1 duplicate
    assert s == d.sample_for_review(db, n=50, seed=1, batch='t')


def test_dedup_ignores_listing_subdomains_and_prefers_non_caretaker_name():
    rows = [row('a', 'Bruhn GmbH', website='http://bruhn.placestars.com'),
            row('b', 'Nyegaard-Stift', website='http://nyegaard.placestars.com'),
            row('c', 'Bauverein Eg Hausmeister', website='https://bve.de', phone='040 1', email='x@bve.de'),
            row('d', 'Bauverein der Elbgemeinden eG', website='https://www.bve.de')]
    r = d.dedup(rows)
    assert r.cluster['a'] != r.cluster['b']
    assert r.cluster['c'] == r.cluster['d'] == 'd'


@pytest.mark.parametrize('name,broker', [
    ('Schmidt Immobilienmakler', True), ('Engel & Völkers Hamburg Ottensen', True),
    ('Makler & Hausverwaltung Meyer', False),              # management word: a manager, no flag
    ('Müller Hausverwaltung GmbH', False),
])
def test_is_broker_name(name, broker):
    assert d.is_broker_name(name) is broker


# ------------------------------------------------------------ M4b cities (7 Dec 2026)
def test_nrw_cities_configured():
    for key, name in (('koeln', 'Köln'), ('duesseldorf', 'Düsseldorf'), ('hilden', 'Hilden'),
                      ('langenfeld', 'Langenfeld')):
        c = d.CITIES[key]
        assert c.name == name and c.state == 'Nordrhein-Westfalen' and c.region == 'DE-NW'
        assert c.wave == 'm4b' and c.postcode_sufficient and c.toy_bbox
        assert d.batch_city(key) == (c, c.bbox) and d.batch_city(key + '-toy')[1] == c.toy_bbox
    assert not d.CITIES['hamburg'].postcode_sufficient


@pytest.mark.parametrize('key,kw,expected', [
    ('koeln', dict(locality='Ehrenfeld', postcode='50823'), True),      # district not listed
    ('koeln', dict(locality='Porz', postcode='51145'), True),
    ('koeln', dict(locality='Cologne', postcode='50667'), True),        # alias
    ('koeln', dict(locality='Koeln', postcode=None), True),
    ('koeln', dict(locality='Leverkusen', postcode='51373'), False),
    ('duesseldorf', dict(locality='Oberkassel', postcode='40545'), True),
    ('duesseldorf', dict(locality='Dusseldorf', postcode='40213'), True),
    ('duesseldorf', dict(locality='Meerbusch', postcode='40667'), False),
    ('duesseldorf', dict(locality='Neuss', postcode='41460'), False),
    ('hilden', dict(locality='Hilden', postcode='40721'), True),
    ('hilden', dict(locality='Mitte', postcode='40723'), True),
    ('hilden', dict(locality='Monheim am Rhein', postcode='40789'), False),
    ('langenfeld', dict(locality='Langenfeld (Rheinland)', postcode='40764'), True),
    ('langenfeld', dict(locality='Richrath', postcode='40764'), True),
    ('langenfeld', dict(locality='Monheim am Rhein', postcode='40789'), False),
    ('koeln', dict(country='AT', postcode='50667'), False),
])
def test_in_city_nrw(key, kw, expected):
    assert d.in_city(rec('x', 'Foo Hausverwaltung', **kw), d.CITIES[key]) is expected


def test_city_words_generic():
    for w in ('koeln', 'duesseldorf', 'hilden', 'langenfeld', 'rheinland', 'nrw'):
        assert w in d.GENERIC_TOKENS
    assert d.name_stem('Kölner Hausverwaltung Müller GmbH') == d.name_stem('Hausverwaltung Müller GmbH')


def test_germany_domain_index(tmp_path):
    import duckdb
    p = tmp_path / 'de.parquet'
    c = duckdb.connect()
    c.execute("""COPY (SELECT * FROM (VALUES
        ('a', {'primary': 'Acme Hausverwaltung Köln'}, ['https://www.acme-hv.de/koeln'], ['x'], [],
         [{'locality': 'Köln', 'postcode': '50667', 'country': 'DE'}]),
        ('b', {'primary': 'Acme Hausverwaltung Hamburg'}, ['http://acme-hv.de'], [], ['info@acme-hv.de'],
         [{'locality': 'Hamburg', 'postcode': '20095', 'country': 'DE'}]),
        ('c', {'primary': 'Solo'}, ['https://facebook.com/solo'], [], [],
         [{'locality': 'Bonn', 'postcode': '53111', 'country': 'DE'}])
    ) t(id, names, websites, phones, emails, addresses)) TO '%s' (FORMAT parquet)""" % p)
    idx = d.germany_domain_index(p)
    assert set(idx) == {'acme-hv.de'}
    assert [(e['id'], e['city'], e['postcode']) for e in idx['acme-hv.de']] == \
        [('a', 'Köln', '50667'), ('b', 'Hamburg', '20095')]
    assert idx['acme-hv.de'][0]['name'] == 'Acme Hausverwaltung Köln'


def test_fetch_overture_germany_cached(tmp_path):
    out = tmp_path / 'germany-re.parquet'
    out.write_bytes(b'')
    assert d.fetch_overture_germany(out=out) == out      # cached: no network
