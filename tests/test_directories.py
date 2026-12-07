"""Offline tests for lead_scraper.directories: parsers (hand-written HTML snippets, fictional firms) and matching."""
import json

import pytest

from lead_scraper import directories as d
from lead_scraper.core import connect, rows

VDIV_NORD_HTML = '''<html><body><div class="elementor-accordion">
<div class="elementor-accordion-item"><div class="elementor-tab-title"><a class="elementor-accordion-title">
  <span class="vn-member-title" data-name="muster &amp; partner gmbh" data-zip="22763">
  <span class="name">Muster &amp; Partner GmbH</span><span class="location">22763 &nbsp; Hamburg</span></span></a></div>
 <div class="elementor-tab-content"><div class="vn-member-info">
  <h3>Muster &#038; Partner GmbH</h3>
  <p>
     Beispielweg 5.2  <br>
     22763      Hamburg   </p>
  <p>Telefon: 040 / 123 456-0<br>Fax: 040 / 123 456-15<br>
     E-Mail: <a href="mailto:info@muster-partner.de">info@muster-partner.de</a><br>
     Internet: <a href="https://muster-partner.de/" target="_blank" rel="nofollow">https://muster-partner.de/</a></p>
  <div class="contact"><a class="elementor-button" href="mailto:info@muster-partner.de">Kontakt</a></div>
 </div></div></div>
<div class="elementor-accordion-item"><div class="elementor-tab-content"><div class="vn-member-info">
  <h3>Erika Beispiel Hausverwaltung</h3>
  <p>Inh. Frau Erika Beispiel</p>
  <p>Am Eck 5a<br>24536 Neumünster</p>
  <p>Telefon: 04321 / 26087<br>E-Mail: <a href="mailto:x@example.org">x@example.org</a></p>
 </div></div></div>
</div></body></html>'''

BVI_HTML = '''<div class="result">
<div class="card-xsmall bg-blau-10 mt8" data-markerid="1" data-latitude="53.5" data-longitude="10.0">
  <div class="d-flex"><div><p class="h-xsmall txt-blau-100">  "home" Testverwaltung GmbH  </p></div></div>
  <label class="label">Anschrift</label>
  <p class="txt-blau-100">Teststraße 71<br>   22081    Hamburg   <br>
    <a href="http://maps.apple.com/?q=Teststra%C3%9Fe%2071" class="link mt8">Routenplaner öffnen</a></p>
  <hr><label class="label">Ansprechpartner</label>
  <a class="link" href="" style="pointer-events: none;"><svg><path d="M0"/></svg> Max Muster </a>
  <a class="link mt8" href="tel:+49%2040%20999888"><svg><path d="M0"/></svg> +49 40 999888 </a>
  <a class="link mt8" href="javascript:decryptUnicorn(abc)">max<span class="unicorn"><span>_at_</span></span>test.de</a>
  <a class="link mt8" target="_blank" href="https://www.testverwaltung.com"><svg></svg> www.testverwaltung.com </a>
</div>
<div class="card-xsmall bg-blau-10 mt8" data-markerid="2">
  <p class="h-xsmall txt-blau-100">Süd Verwaltung e.K.</p>
  <p class="txt-blau-100">Hauptstr. 1<br>80331 München<br></p>
</div></div>'''

VNW_HTML = '''<html><body><main class="main"><div class="frame frame-type-text">
<h2>VNW-Mitgliedsunternehmen in Hamburg</h2>
<h3>Dem VNW-Landesverband Hamburg gehören gegenwärtig <strong>71 </strong>Genossenschaften an.</h3>
<p> </p>
<p><strong>BEISPIEL-BAUGENOSSENSCHAFT EG</strong><br><strong>GENOSSENSCHAFTLICHES WOHNUNGSUNTERNEHMEN</strong><br>Hamburg<br>
   <a href="http://www.beispiel-bg.de" target="_blank">www.beispiel-bg.de</a></p>
<p><strong>BAUGENOSSENSCHAFT OHNE WEBSEITE E.G.</strong><br>Hamburg</p>
<p><strong>SCHWABEN WOHNEN GMBH</strong><br>Stuttgart<br><a href="https://schwaben.example">schwaben.example</a></p>
<p><a href="/mitgliedsunternehmen/hamburg">HAMBURG</a></p>
<p><strong>Hinweis:</strong></p>
</div></main></body></html>'''

WBG_INDEX_HTML = '''<main><div class="avia-image-overlay-wrap">
<a href="https://wohnungsbaugenossenschaften-hh.de/genossenschaften/beispiel/" class="avia_image"><img src="x.png"></a>
<a href="https://wohnungsbaugenossenschaften-hh.de/genossenschaften/beispiel/" class="avia_image">dup</a>
<a href="https://wohnungsbaugenossenschaften-hh.de/genossenschaften/zweite-eg/">2</a>
<a href="https://wohnungsbaugenossenschaften-hh.de/genossenschaften/">Genossenschaften</a>
<a href="https://wohnungsbaugenossenschaften-hh.de/2026/05/21/news/">news</a>
<a href="https://wohnungsbaugenossenschaften-hh.de/wp-content/uploads/Adressen.pdf">PDF</a>
</div></main>'''

WBG_DETAIL_HTML = '''<main role="main"><div><div>
<div><h3>Beispiel Spar- und Bauverein eG</h3></div>
<section><div><h6>Spareinrichtung</h6><p>Gegründet 1892, rund 7.000 Wohnungen.</p></div></section>
<section><div><p>Barnerstraße 14 a<br> 22765 Hamburg</p>
<p>Telefon 040 38 90 10 – 0</p>
<p><a href="https://www.beispiel-bv.de/" target="_blank">www.beispiel-bv.de</a></p></div></section>
<div><a href="https://wohnungsbaugenossenschaften-hh.de/genossenschaften/">Genossenschaften</a></div>
</div></div></main>'''


# ---------------------------------------------------------------- parsers

def test_parse_vdiv_nord():
    cs = d.parse_vdiv_nord(VDIV_NORD_HTML, 'https://vdiv-nord.de/verbandsmitglieder/')
    assert len(cs) == 2
    a, b = cs
    assert a['name'] == 'Muster & Partner GmbH'
    assert (a['street'], a['postcode'], a['city']) == ('Beispielweg 5.2', '22763', 'Hamburg')
    assert a['phone'] == '040 / 123 456-0'
    assert a['website'] == 'https://muster-partner.de/'
    assert a['association'] == 'VDIV' and a['source'] == 'vdiv_nord'
    assert a['quote'] == 'Muster & Partner GmbH, Beispielweg 5.2, 22763 Hamburg'
    assert (b['postcode'], b['city'], b['website']) == ('24536', 'Neumünster', '')
    assert d.is_city(a, 'hamburg') and not d.is_city(b, 'hamburg')


def test_parse_bvi():
    cs = d.parse_bvi(BVI_HTML, 'https://www.bvi-verwalter.de/verwaltersuche/')
    assert len(cs) == 2
    a = cs[0]
    assert a['name'] == '"home" Testverwaltung GmbH'
    assert (a['street'], a['postcode'], a['city']) == ('Teststraße 71', '22081', 'Hamburg')
    assert a['phone'] == '+49 40 999888'
    assert a['website'] == 'https://www.testverwaltung.com'      # maps link skipped
    assert cs[1]['city'] == 'München' and cs[1]['website'] == ''


def test_parse_vnw():
    cs = d.parse_vnw(VNW_HTML, 'https://www.vnw.de/mitgliedsunternehmen/hamburg')
    assert [c['name'] for c in cs] == ['BEISPIEL-BAUGENOSSENSCHAFT EG', 'BAUGENOSSENSCHAFT OHNE WEBSEITE E.G.',
                                       'SCHWABEN WOHNEN GMBH']
    assert cs[0]['city'] == 'Hamburg' and cs[0]['website'] == 'http://www.beispiel-bg.de'
    assert cs[1]['website'] == '' and cs[2]['city'] == 'Stuttgart'
    assert [c['name'] for c in cs if d.is_city(c, 'hamburg')] == [c['name'] for c in cs[:2]]


def test_wbg_hh_index_and_detail():
    url = 'https://wohnungsbaugenossenschaften-hh.de/genossenschaften/'
    assert d.wbg_hh_detail_links(WBG_INDEX_HTML, url) == [url + 'beispiel/', url + 'zweite-eg/']
    [c] = d.parse_wbg_hh_detail(WBG_DETAIL_HTML, url + 'beispiel/')
    assert c['name'] == 'Beispiel Spar- und Bauverein eG'
    assert (c['street'], c['postcode'], c['city']) == ('Barnerstraße 14 a', '22765', 'Hamburg')
    assert c['phone'] == '040 38 90 10 – 0'
    assert c['website'] == 'https://www.beispiel-bv.de/'
    assert c['association'] == 'WBG-HH'


def test_parsers_tolerate_garbage():
    for fn in (d.parse_vdiv_nord, d.parse_bvi, d.parse_vnw, d.parse_wbg_hh_detail):
        assert fn('<html><body><p>nothing</p></body></html>', 'u') == []
        assert fn('', 'u') == []


# ---------------------------------------------------------------- helpers

def test_name_key_and_domain():
    assert d.name_key('Muster & Partner GmbH & Co. KG') == d.name_key('MUSTER  PARTNER gmbh')
    assert d.name_key('Baugenossenschaft Fuhlsbüttel e.G.') == 'baugenossenschaft fuhlsbuettel'
    assert d.name_key('BAUGENOSSENSCHAFT FUHLSBÜTTEL EG') == 'baugenossenschaft fuhlsbuettel'
    assert d.reg_domain('https://www.kontakt.muster-partner.de/x') == 'muster-partner.de'
    assert d.reg_domain('beispiel.co.uk') == 'beispiel.co.uk'
    assert d.reg_domain('https://firma.jimdosite.com') == ''        # shared platform host
    assert d.reg_domain('https://www.facebook.com/firma') == ''
    assert d.phone_keys('040 / 123 456-0') == {'0401234560', '040123456'}


# ---------------------------------------------------------------- matching and recall

@pytest.fixture
def db(tmp_path):
    db = connect(tmp_path / 't.sqlite')
    leads = [
        # id, name, website, phone, postcode, city, cluster_id, excluded
        ('L1', 'Muster & Partner Immobilien', 'http://muster-partner.de', None, '22763', 'Hamburg', None, None),
        ('L2', 'Andere Firma GmbH', None, '+49 40 999888', '22081', 'Hamburg', None, None),
        ('L3', 'Beispiel Baugenossenschaft eG', None, None, None, 'Hamburg', None, None),
        ('L4', 'Wullbeispiel & Eckmuster GmbH & Co. KG', None, None, '22767', 'Hamburg', None, None),
        ('L5', 'Muster & Partner (Dublette)', 'https://muster-partner.de', None, '22763', 'Hamburg', 'L1', None),
        ('L6', 'Jimdo Firma', 'https://firma.jimdosite.com', None, '20095', 'Hamburg', None, None),
        ('L7', 'Kirchenkreis', 'https://kirche.example', None, '20095', 'Hamburg', None, 'non_target'),
    ]
    db.executemany('INSERT INTO leads(id, name, website, main_phone, postcode, city, cluster_id, excluded) '
                   'VALUES (?,?,?,?,?,?,?,?)', leads)
    db.commit()
    return db


def _c(source, assoc, name, **kw):
    return d.cand(source, assoc, f'https://dir.example/{source}', name, **kw)


def candidates():
    return [
        _c('vdiv_nord', 'VDIV', 'Muster & Partner GmbH', website='https://www.muster-partner.de/',
           phone='040 1', street='Beispielweg 5', postcode='22763', city='Hamburg'),       # domain -> L1
        _c('bvi', 'BVI', 'Test GmbH', website='', phone='040 999888-0', postcode='22081', city='Hamburg'),  # phone
        _c('vnw', 'VNW', 'BEISPIEL BAUGENOSSENSCHAFT E.G.', city='Hamburg'),               # name + city -> L3
        _c('vdiv_nord', 'VDIV', 'Wullbeispiel & Eckmuster Immobilien', postcode='22767', city='Hamburg'),  # tokens
        _c('vdiv_nord', 'VDIV', 'Firma Jimdo', website='https://firma.jimdosite.com', postcode='22111',
           city='Hamburg'),                                                                 # shared host: no
        _c('bvi', 'BVI', 'Muster Hausverwaltung', postcode='22763', city='Hamburg'),        # generic only: no
        _c('vnw', 'VNW', 'KIRCHENKREIS', website='kirche.example', city='Hamburg'),         # matches excluded L7
    ]


def test_match_rules(db):
    idx = d.LeadIndex(d.load_leads(db))
    got = [idx.match(c) for c in candidates()]
    assert got == [(['L1'], 'domain'), (['L2'], 'phone'), (['L3'], 'name_city'), (['L4'], 'name_postcode'),
                   ([], ''), ([], ''), (['L7'], 'domain')]


def test_match_to_leads_writes_facts_idempotently(db):
    for _ in range(2):
        matched, unmatched = d.match_to_leads(db, candidates(), write_report=False)
    assert len(matched) == 5 and [c['name'] for c in unmatched] == ['Firma Jimdo', 'Muster Hausverwaltung']
    facts = rows(db, 'SELECT * FROM facts ORDER BY lead_id')
    assert [f['lead_id'] for f in facts] == ['L1', 'L2', 'L3', 'L4', 'L7']     # no duplicate on re-run, L5 -> L1
    f = facts[0]
    assert (f['kpi'], f['status'], f['pass']) == (10, 'found', 'directory')
    assert json.loads(f['value_json']) == {'association': 'VDIV'}
    assert f['url'] == 'https://dir.example/vdiv_nord'
    assert f['quote'].startswith('Muster & Partner GmbH, Beispielweg 5')
    assert 'domain' in f['reason']
    assert rows(db, 'SELECT count(*) n FROM leads')[0]['n'] == 7                  # no lead inserted


def test_recall(db):
    cs = candidates() + [_c('vnw', 'VNW', 'Muster & Partner GmbH', website='muster-partner.de', city='Hamburg')]
    rep = d.recall(db, cs, write_report=False)
    vd, bvi, vnw = rep['per_source']['vdiv_nord'], rep['per_source']['bvi'], rep['per_source']['vnw']
    assert (vd['members'], vd['matched'], vd['recall']) == (3, 2, 0.667)
    assert (bvi['members'], bvi['matched']) == (2, 1)
    assert (vnw['members'], vnw['matched'], vnw['matched_only_excluded']) == (3, 3, 1)
    assert vd['missing'] == ['Firma Jimdo']
    o = rep['overall']                      # Muster & Partner appears in two sources -> one company
    assert (o['members_unique'], o['matched']) == (7, 5)
    assert o['below_target'] is True
    assert o['covered_postcodes']['postcodes'] == 4     # 22763, 22081, 22767, 20095
    assert (o['covered_postcodes']['members_unique'], o['covered_postcodes']['matched']) == (4, 3)


def test_name_city_variants(db):
    db.execute("INSERT INTO leads(id, name, city) VALUES ('L8', 'Bau & Wohngenossenschaft Kastanienviertel Eg.', "
               "'Hamburg'), ('L9', 'Lindenhof Gartenblick Wohnen GmbH', 'Hamburg')")
    idx = d.LeadIndex(d.load_leads(db))
    assert idx.match(_c('vnw', 'VNW', 'BAU UND WOHNGENOSSENSCHAFT KASTANIENVIERTEL EG', city='Hamburg')) \
        == (['L8'], 'name_city')
    assert idx.match(_c('vnw', 'VNW', 'GARTENBLICK LINDENHOF GMBH', city='Hamburg')) == (['L9'], 'name_city')
    assert idx.match(_c('vnw', 'VNW', 'LINDENHOF EG', city='Hamburg')) == ([], '')     # one token: no
    assert idx.match(_c('vnw', 'VNW', 'GARTENBLICK LINDENHOF GMBH', city='Kiel')) == ([], '')


def test_collect_toy_limits(monkeypatch):
    pages = {
        'https://vdiv-nord.de/verbandsmitglieder/': VDIV_NORD_HTML,
        'https://www.bvi-verwalter.de/verwaltersuche/': BVI_HTML,
        'https://www.vnw.de/mitgliedsunternehmen/hamburg': VNW_HTML,
        'https://wohnungsbaugenossenschaften-hh.de/genossenschaften/': WBG_INDEX_HTML,
    }
    fetched = []

    class FakeFetcher:
        def get(self, source, url):
            fetched.append(url)
            return pages.get(url, WBG_DETAIL_HTML)

    cands, stats = d.collect('hamburg', FakeFetcher(), max_pages=2, limit=1)
    assert {s: st['kept'] for s, st in stats.items()} == {'vdiv_nord': 1, 'bvi': 1, 'vnw': 1, 'wbg_hh': 1}
    assert stats['wbg_hh']['pages'] == 2 and len(fetched) == 5     # wbg: index + 1 detail page
    assert all(c['city'] == 'Hamburg' for c in cands)


def test_unmatched_members_become_leads(db):
    _, unmatched = d.match_to_leads(db, candidates(), write_report=False)
    unmatched.append(_c('vnw', 'VNW', 'Kieler Wohnungsbau eG', postcode='24103', city='Kiel'))   # outside
    rep = d.add_members_as_leads(db, unmatched, 'hamburg', 'hamburg')
    assert rep['added'] == 2 and rep['outside_city'] == 1 and rep['without_website'] == 1
    new = rows(db, "SELECT * FROM leads WHERE source='directory' ORDER BY name")
    assert [l['name'] for l in new] == ['Firma Jimdo', 'Muster Hausverwaltung']
    assert all(l['batch'] == 'hamburg' and l['category'] == 'property_management' for l in new)
    # second run: the members now match their own leads; nothing is added twice
    matched, unmatched2 = d.match_to_leads(db, candidates(), write_report=False)
    assert d.add_members_as_leads(db, unmatched2, 'hamburg', 'hamburg')['added'] == 0
    assert rows(db, "SELECT count(*) n FROM facts WHERE kpi=10 AND lead_id IN (SELECT id FROM leads WHERE source='directory')")[0]['n'] == 2


def test_in_batch_city():
    from lead_scraper.discovery import CITIES
    hh = CITIES['hamburg']
    assert d.in_batch_city({'postcode': '22763'}, hh) and not d.in_batch_city({'postcode': '24103'}, hh)
    assert d.in_batch_city({'city': 'Hamburg-Altona'}, hh) and d.in_batch_city({'city': 'Ottensen'}, hh)
    assert not d.in_batch_city({'city': 'Norderstedt'}, hh) and not d.in_batch_city({}, hh)


VDW_RW_HTML = '''<main><h2>Mitgliederliste:</h2><table id="tablepress-5" class="tablepress"><thead>
<tr class="row-1"><th>Firma</th><th>PLZ</th><th>Ort</th><th>Straße</th><th>Internet</th></tr></thead><tbody>
<tr class="row-2"><td class="column-1">Beispiel Städtische Wohnungs- gesellschaft mbH</td><td>50667</td><td>Köln</td><td>Teststraße 1</td><td>www.beispiel-wg.example</td></tr>
<tr class="row-3"><td class="column-1">Bau- und Siedlungsverein Muster eG</td><td>40764</td><td>Langenfeld</td><td>Probeweg 2 a</td><td></td></tr>
<tr class="row-4"><td class="column-1">Bielefelder Beispielverein eG</td><td>33604</td><td>Bielefeld</td><td>Oststraße 43</td><td>https://bbv.example</td></tr>
</tbody></table></main>'''


def test_parse_vdw_rw():
    out = d.parse_vdw_rw(VDW_RW_HTML, 'https://vdw-rw.de/der-verband/mitgliederliste/')
    assert [c['name'] for c in out] == ['Beispiel Städtische Wohnungsgesellschaft mbH',
                                        'Bau- und Siedlungsverein Muster eG', 'Bielefelder Beispielverein eG']
    a = out[0]
    assert (a['postcode'], a['city'], a['street'], a['website'], a['association'], a['source']) == \
        ('50667', 'Köln', 'Teststraße 1', 'https://www.beispiel-wg.example', 'VdW Rheinland Westfalen', 'vdw_rw')
    assert out[1]['website'] == '' and out[2]['website'] == 'https://bbv.example'
    assert d.parse_vdw_rw('<html></html>', 'u') == []


def test_canon_association_vdw_rw():
    from lead_scraper.checks import association_in, canon_association
    for n in ('VdW Rheinland Westfalen', 'VdW RW', 'VdW Rheinland-Westfalen e.V.'):
        assert canon_association(n) == 'VdW Rheinland Westfalen' == d.VDW_RW
    assert canon_association('VdW Bayern') == 'VdW Bayern'
    assert association_in('Mitglied im VdW Rheinland Westfalen', 'VdW Rheinland Westfalen')


NRW = ('koeln', 'duesseldorf', 'hilden', 'langenfeld')


def test_nrw_sources_and_skipped():
    for c in NRW:
        assert set(d.SOURCES[c]) == {'bvi', 'vdw_rw'}
        assert {s['source'] for s in d.SKIPPED[c]} == {'vdiv_nrw', 'ivd'}
    assert d.SOURCES['koeln']['vdw_rw'][1] is d.parse_vdw_rw


def test_nrw_city_filter():
    from lead_scraper.discovery import CITIES
    assert d.is_city({'city': 'Köln', 'postcode': ''}, 'koeln')
    assert d.is_city({'city': 'Düsseldorf', 'postcode': ''}, 'duesseldorf')
    assert d.is_city({'city': 'Langenfeld (Rheinland)', 'postcode': ''}, 'langenfeld')
    assert d.is_city({'city': 'Rodenkirchen', 'postcode': '50996'}, 'koeln')          # district, postcode in range
    assert not d.is_city({'city': 'Langenfeld', 'postcode': '40764'}, 'hilden')
    assert not d.is_city({'city': 'Bielefeld', 'postcode': '33604'}, 'koeln')
    assert d.in_batch_city({'postcode': '40723'}, CITIES['hilden'])
    assert d.name_key('Gemeinnütziger Bauverein Hilden eG') == 'gemeinnuetziger bauverein hilden'
    assert d.distinctive('gag koelner wohnen') == frozenset({'gag'})


def test_collect_nrw_filters_and_municipal(monkeypatch):
    class FakeFetcher:
        def get(self, source, url):
            return VDW_RW_HTML if source == 'vdw_rw' else BVI_HTML

    cands, stats = d.collect('langenfeld', FakeFetcher(), None, None)
    assert [c['name'] for c in cands] == ['Bau- und Siedlungsverein Muster eG']
    assert stats['vdw_rw']['parsed'] == 3 and stats['vdw_rw']['in_city'] == 1 and 'municipal' not in stats
    monkeypatch.setitem(d.MUNICIPAL, 'langenfeld', [{'name': 'Stadt Beispiel Wohnen GmbH', 'city': 'Langenfeld',
                                                    'website': 'https://sbw.example', 'postcode': '40764',
                                                    'verify': 'https://sbw.example/impressum'}])
    cands, stats = d.collect('langenfeld', FakeFetcher(), None, None)
    m = [c for c in cands if c['source'] == 'municipal']
    assert len(m) == 1 and m[0]['association'] == '' and m[0]['url'] == 'https://sbw.example/impressum'
    assert stats['municipal']['kept'] == 1
