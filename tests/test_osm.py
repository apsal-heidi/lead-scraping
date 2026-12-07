"""Offline tests for the OSM source: parsing, name filter, merge with Overture, insert, fetch policy."""
import json

import pytest
import requests

from lead_scraper import core
from lead_scraper import discovery as d
from lead_scraper import osm
from test_discovery import rec

HH = d.CITIES['hamburg']


def el(i, tags, typ='node', center=False):
    e = {'type': typ, 'id': i, 'tags': tags}
    if center:
        e['center'] = {'lat': 53.56, 'lon': 9.95}
    else:
        e.update(lat=53.55, lon=9.93)
    return e


def addr(street='Teststr.', no='1', pc='22765', city='Hamburg'):
    return {'addr:street': street, 'addr:housenumber': no, 'addr:postcode': pc, 'addr:city': city}


def canned():
    return {'version': 0.6, 'osm3s': {'timestamp_osm_base': '2026-12-01T00:00:00Z'}, 'elements': [
        # same firm as Overture o1 (domain), extra e-mail
        el(1, {'office': 'property_management', 'name': 'Müller Hausverwaltung',
               'website': 'https://mueller-hv.de/kontakt', 'email': 'info@mueller-hv.de', **addr()}),
        # same firm as Overture o2 (phone only, no domain on either side)
        el(2, {'office': 'company', 'name': 'Schulz Immobilienverwaltung GmbH',
               'contact:phone': '+49 40 555666; +49 40 555667', **addr(pc='20095')}),
        # new firm, a way with center, contact:* keys
        el(3, {'office': 'property_management', 'name': 'Elbe WEG-Verwaltung',
               'contact:website': 'elbe-weg.de', 'contact:email': 'Post@Elbe-WEG.de', **addr(pc='22767')},
           typ='way', center=True),
        # estate agent with a management word -> kept; without -> dropped
        el(4, {'office': 'estate_agent', 'name': 'Nord Immobilien Makler & Verwaltung', **addr(pc='22767')}),
        el(5, {'office': 'estate_agent', 'name': 'Schmidt Immobilien', **addr()}),
        # shop without management name -> dropped; broker name under the category passes, then excluded
        el(6, {'shop': 'furniture', 'name': 'Wohnungsauflösung Express', **addr()}),
        el(7, {'office': 'property_management', 'name': 'Schmidt Immobilienmakler', **addr()}),
        el(8, {'office': 'property_management', 'name': 'Wentorf Hausverwaltung',
               **addr(pc='21465', city='Wentorf bei Hamburg')}),           # outside the city
        el(9, {'office': 'property_management'}),                           # no name
        el(10, {'office': 'housing_cooperative', 'name': 'Wärmemessdienst Nord eG', **addr()}),  # metering
    ]}


# ------------------------------------------------------------ query
def test_query_uses_batch_bbox():
    city, bbox = d.batch_city('hamburg')
    assert city is HH and bbox == HH.bbox
    q = osm.build_query(bbox)
    assert '[bbox:53.39,9.73,53.74,10.33]' in q and '[out:json]' in q and 'out tags center;' in q
    assert d.batch_city('hamburg-toy')[1] == HH.toy_bbox


# ------------------------------------------------------------ name filter
@pytest.mark.parametrize('tags,expected', [
    ({'office': 'property_management', 'name': 'Foo GmbH'}, 'category'),
    ({'office': 'housing_cooperative', 'name': 'Bar eG'}, 'category'),
    ({'office': 'estate_agent', 'name': 'Foo Immobilien'}, None),
    ({'office': 'estate_agent', 'name': 'Foo Immobilien & Verwaltung'}, 'category'),
    ({'office': 'company', 'name': 'Grundstücksverwaltung Meyer'}, 'name'),
    ({'shop': 'yes', 'name': 'Wohnungsbaugenossenschaft Süderelbe'}, 'name'),
    ({'company': 'yes', 'name': 'Acme Property Management'}, 'name'),
    ({'office': 'company', 'name': 'Harms Vermögensverwaltung GmbH'}, None),
    ({'shop': 'furniture', 'name': 'Wohnungsauflösung Express'}, None),
    ({'amenity': 'cafe', 'name': 'Hausverwaltung Café'}, None),
    ({'office': 'property_management'}, None),
])
def test_relevance(tags, expected):
    assert osm.relevance(tags) == expected


# ------------------------------------------------------------ parsing
def test_select_parses_fields():
    leads, counts = osm.select(canned(), HH, 'hamburg')
    assert counts == {'fetched': 10, 'relevant': 7, 'not_in_city': 1, 'in_city': 6}
    by = {json.loads(l['source_ids'])[0]['id']: l for l in leads}
    a = by['node/1']
    assert a['id'] == core.ident('osm', 'node/1') and a['source'] == 'osm' and a['batch'] == 'hamburg'
    assert a['website'] == 'https://mueller-hv.de' and a['general_email'] == 'info@mueller-hv.de'
    assert a['street'] == 'Teststr. 1' and a['postcode'] == '22765' and a['city'] == 'Hamburg'
    assert a['category'] == 'property_management' and (a['lat'], a['lon']) == (53.55, 9.93)
    assert by['node/2']['main_phone'] == '+49 40 555666' and by['node/2']['category'] == 'osm:office=company'
    w = by['way/3']
    assert w['website'] == 'https://elbe-weg.de' and w['general_email'] == 'post@elbe-weg.de'
    assert (w['lat'], w['lon']) == (53.56, 9.95)
    assert by['node/4']['category'] == 'real_estate_agent'
    assert json.loads(a['source_ids'])[0]['timestamp'] == '2026-12-01T00:00:00Z'


# ------------------------------------------------------------ load: merge + insert (temp DB)
def overture():
    return [rec('o1', 'Müller Hausverwaltung GmbH', websites=['https://www.mueller-hv.de'],
                phones=['+49 40 1234567']),
            rec('o2', 'Schulz Immobilienverwaltung', postcode='20095', phones=['040 555666'])]


def test_process_merges_and_inserts(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    d.process(db, overture(), HH, batch='hamburg')
    rep = osm.process(db, canned(), HH, 'hamburg')
    # 6 in city: 2 merged into Overture, 2 new (way/3, node/4), 1 broker (kept, flagged), 1 rule-excluded (metering)
    assert rep['fetched'] == 10 and rep['inserted'] == 6
    assert rep['merged'] == 2 and rep['excluded'] == 1 and rep['new_leads'] == 3
    rows = {r['id']: r for r in core.rows(db, 'SELECT * FROM leads')}
    o1, o2 = core.ident('overture', 'o1'), core.ident('overture', 'o2')
    assert rows[core.ident('osm', 'node/1')]['excluded'] == f'duplicate of {o1}'      # domain
    assert rows[core.ident('osm', 'node/2')]['excluded'] == f'duplicate of {o2}'      # phone
    assert rows[o1]['excluded'] is None and rows[o2]['excluded'] is None
    # kept Overture row gets the e-mail only OSM had, and the OSM id
    assert rows[o1]['general_email'] == 'info@mueller-hv.de'
    assert rows[o1]['website'] == 'https://www.mueller-hv.de'                         # not overwritten
    assert {s['source'] for s in json.loads(rows[o1]['source_ids'])} == {'overture', 'osm'}
    assert rep['kept_rows_enriched'] == 2
    new = rows[core.ident('osm', 'way/3')]
    assert new['excluded'] is None and new['cluster_id'] == new['id'] and new['source'] == 'osm'
    assert rows[core.ident('osm', 'node/7')]['excluded'] is None
    assert rows[core.ident('osm', 'node/7')]['broker'] == 'name'
    assert rows[core.ident('osm', 'node/10')]['excluded'] == 'metering_competitor'

    # rerun: idempotent, no new rows, source_ids not doubled
    rep2 = osm.process(db, canned(), HH, 'hamburg')
    assert rep2['inserted'] == 0 and rep2['merged'] == 2 and rep2['new_leads'] == 3
    assert core.rows(db, 'SELECT COUNT(*) n FROM leads')[0]['n'] == 8
    o1row = core.rows(db, 'SELECT source_ids FROM leads WHERE id=?', (o1,))[0]
    assert len(json.loads(o1row['source_ids'])) == 2

    # Overture rerun keeps OSM rows (its stale removal is per source) and the clusters
    d.process(db, overture(), HH, batch='hamburg')
    assert core.rows(db, "SELECT COUNT(*) n FROM leads WHERE source='osm'")[0]['n'] == 6
    assert core.rows(db, 'SELECT excluded FROM leads WHERE id=?',
                     (core.ident('osm', 'node/1'),))[0]['excluded'] == f'duplicate of {o1}'


def test_osm_row_never_displaces_overture_rep(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    d.process(db, [rec('o9', 'Elbe WEG-Verwaltung', postcode='22767')], HH, batch='hamburg')
    osm.process(db, canned(), HH, 'hamburg')            # way/3 is more complete, same name + postcode
    o9 = core.ident('overture', 'o9')
    assert core.rows(db, 'SELECT excluded FROM leads WHERE id=?', (core.ident('osm', 'way/3'),))[0]['excluded'] \
        == f'duplicate of {o9}'
    assert core.rows(db, 'SELECT website FROM leads WHERE id=?', (o9,))[0]['website'] == 'https://elbe-weg.de'


def test_stale_osm_rows_removed(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    osm.process(db, canned(), HH, 'hamburg')
    data = canned()
    data['elements'] = data['elements'][:1]
    rep = osm.process(db, data, HH, 'hamburg')
    assert rep['stale_removed'] == 5 and rep['new_leads'] == 1


# ------------------------------------------------------------ fetch: cache + retry policy
class Resp:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def test_fetch_caches_and_retries_slowly(tmp_path, monkeypatch):
    calls, waits = [], []
    replies = [Resp(429), Resp(200, canned())]
    monkeypatch.setattr(osm.requests, 'post', lambda *a, **k: calls.append(k) or replies.pop(0))
    data = osm.fetch(HH.bbox, cache_dir=tmp_path, sleep=waits.append)
    assert len(data['elements']) == 10 and waits == [30] and len(calls) == 2
    assert calls[0]['headers']['User-Agent'] == core.UA and calls[0]['timeout'] > osm.SERVER_TIMEOUT
    assert osm.cache_path(HH.bbox, cache_dir=tmp_path).exists()
    # cached: no further network call
    monkeypatch.setattr(osm.requests, 'post', lambda *a, **k: pytest.fail('network used'))
    assert osm.fetch(HH.bbox, cache_dir=tmp_path) == data


def test_fetch_gives_up_after_two_retries_and_rejects_partial(tmp_path, monkeypatch):
    waits = []
    partial = {'elements': [], 'remark': 'runtime error: Query timed out in "query" at line 3'}
    monkeypatch.setattr(osm.requests, 'post', lambda *a, **k: Resp(200, partial))
    with pytest.raises(osm.OverpassError):
        osm.fetch(HH.bbox, cache_dir=tmp_path, sleep=waits.append)
    assert waits == [30, 60] and not osm.cache_path(HH.bbox, cache_dir=tmp_path).exists()


def test_run_uses_cache_and_logs(tmp_path):
    p = osm.cache_path(HH.bbox, osm.CITY_AREAS['hamburg'], tmp_path)
    p.write_text(json.dumps(canned()))
    db = core.connect(tmp_path / 't.sqlite')
    rep = osm.run(db, 'hamburg', cache_dir=tmp_path)
    assert {'fetched', 'new_leads', 'merged', 'excluded'} <= set(rep)
    assert rep['fetched'] == 10 and rep['new_leads'] == 5 and rep['merged'] == 0   # incl. the flagged broker
    assert core.rows(db, "SELECT step FROM runs")[0]['step'] == 'osm'


def test_city_area_decides_for_elements_without_address():
    data = canned()
    data['elements'] += [
        el(11, {'office': 'property_management', 'name': 'SAGA Geschäftsstelle Altona'}),     # inside area
        el(12, {'office': 'property_management', 'name': 'Norder Hausverwaltung'}),           # outside
        el(13, {'office': 'property_management', 'name': 'Quickborn Hausverwaltung',          # address wins
                **addr(pc='25451', city='Quickborn')}),
        {'type': osm.AREA_MARKER, 'id': 1, 'tags': {'members': 'node/11;node/13'}},
    ]
    leads, counts = osm.select(data, HH, 'hamburg')
    ids = {json.loads(l['source_ids'])[0]['id'] for l in leads}
    assert 'node/11' in ids and not ids & {'node/12', 'node/13'}
    assert counts['fetched'] == 13 and counts['in_city'] == 7
    q = osm.build_query(HH.bbox, osm.CITY_AREAS['hamburg'])
    assert '"ISO3166-2"="DE-HH"' in q and f'make {osm.AREA_MARKER}' in q
    assert osm.cache_path(HH.bbox) != osm.cache_path(HH.bbox, osm.CITY_AREAS['hamburg'])


def test_nrw_city_areas():
    for key, ags in (('koeln', '05315000'), ('duesseldorf', '05111000'), ('hilden', '05158016'),
                     ('langenfeld', '05158020')):
        city, bbox = d.batch_city(key)
        q = osm.build_query(bbox, osm.CITY_AREAS[key])
        assert f'["boundary"="administrative"]["de:amtlicher_gemeindeschluessel"="{ags}"]' in q
        assert f'make {osm.AREA_MARKER}' in q and f'[bbox:{bbox[1]},{bbox[0]},{bbox[3]},{bbox[2]}]' in q
