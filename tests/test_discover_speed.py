"""Pins the behaviour of match_existing (candidate filter) and of the memoised domain helpers (placeholder firms only)."""
import json
import random
import shutil
from collections import defaultdict

from lead_scraper import core, discovery, merge, portals


def _lead(db, i, name, batch, website='', phone='', email='', plz='50667', city='Musterstadt', status='not_started'):
    cols = {'id': i, 'name': name, 'batch': batch, 'research_status': status, 'website': website or None, 'city': city,
            'postcode': plz, 'street': 'Teststr. 1', 'main_phone': phone or None, 'general_email': email or None,
            'source': 'overture', 'source_ids': json.dumps([{'source': 'overture', 'id': i}]), 'raw_json': '{}'}
    db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})", list(cols.values()))
    db.commit()


def _reference(db, batch):
    """match_existing as it was before the candidate filter: dedup over ALL other active leads."""
    mine = core.rows(db, "SELECT * FROM leads WHERE batch=? AND excluded IS NULL AND research_status='not_started'", (batch,))
    others = core.rows(db, "SELECT * FROM leads WHERE batch!=? AND excluded IS NULL AND COALESCE(cluster_id, id)=id ORDER BY rowid", (batch,))
    res = discovery.dedup(mine + others)
    by_id = {r['id']: r for r in mine + others}
    mine_ids = {r['id'] for r in mine}
    members = defaultdict(list)
    for i, rep in res.cluster.items():
        members[rep].append(i)
    out = []
    for rep, ids in members.items():
        existing = [i for i in ids if i not in mine_ids]
        if not existing:
            continue
        main = by_id[existing[0]]
        for i in ids:
            if i in mine_ids and core.norm(by_id[i].get('city')).casefold() == core.norm(main.get('city')).casefold():
                out.append({'duplicate': i, 'main': main['id'], 'city': by_id[i].get('city')})
    return out


def test_chain_through_another_existing_lead(tmp_path):
    # new --phone-- mid (other batch) --domain-- first (other batch, smallest id): the chain must be followed, main = 'a-first'
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a-first', 'Alpha Verwaltung', 'b1', website='https://alpha-muster.de', status='deep_done')
    _lead(db, 'm-mid', 'Alpha Hausverwaltung', 'b1', website='https://www.alpha-muster.de', phone='+49 221 1234567', plz='50668', status='deep_done')
    _lead(db, 'z-new', 'Zeta Immobilien', 'b2', phone='0221 1234567', plz='50670')
    _lead(db, 'q-unrelated', 'Quark Verwaltung', 'b1', website='https://quark-muster.de', status='deep_done')
    out = merge.match_existing(db, 'b2')
    assert out == [{'duplicate': 'z-new', 'main': 'a-first', 'city': 'Musterstadt'}]
    assert core.rows(db, "SELECT excluded FROM leads WHERE id='z-new'")[0]['excluded'] == 'duplicate of a-first'


def test_name_postcode_and_email_domain_links(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'o1', 'Beta Wohnungsverwaltung GmbH', 'b1', plz='40210', status='deep_done')
    _lead(db, 'o2', 'Gamma Verwaltung', 'b1', website='https://gamma-muster.de', status='deep_done')
    _lead(db, 'n1', 'Beta Wohnungsverwaltung', 'b2', plz='40210')
    _lead(db, 'n2', 'Gamma Hausverwaltung', 'b2', email='info@gamma-muster.de', plz='40211')
    _lead(db, 'n3', 'Delta Verwaltung', 'b2', plz='40212')
    out = merge.match_existing(db, 'b2')
    assert {(o['duplicate'], o['main']) for o in out} == {('n1', 'o1'), ('n2', 'o2')}


def test_only_ids_and_no_candidates(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'o1', 'Eta Verwaltung', 'b1', website='https://eta-muster.de', status='deep_done')
    _lead(db, 'n1', 'Eta Verwaltung', 'b2', website='https://eta-muster.de')
    _lead(db, 'n2', 'Theta Verwaltung', 'b2', website='https://eta-muster.de')
    assert merge.match_existing(db, 'b2', only_ids={'n2'}) == [{'duplicate': 'n2', 'main': 'o1', 'city': 'Musterstadt'}]
    assert merge.match_existing(db, 'nothing') == []


def test_random_equals_full_dedup(tmp_path):
    rnd = random.Random(5)
    names = ['Alpha', 'Beta', 'Gamma', 'Delta', 'Eta', 'Theta', 'Iota', 'Kappa']
    for seed in range(12):
        rnd.seed(seed)
        a, b = tmp_path / f'a{seed}.sqlite', tmp_path / f'b{seed}.sqlite'
        db = core.connect(a)
        for n in range(60):
            nm = rnd.choice(names)
            dom = rnd.choice(['', '', f'https://{rnd.choice(names).lower()}-muster.de', 'https://www.facebook.com/x'])
            _lead(db, f'id{n:03d}', f'{nm} {rnd.choice(["Verwaltung", "Immobilien GmbH", "Hausverwaltung"])}',
                  rnd.choice(['b1', 'b2', 'b3']), website=dom,
                  phone=rnd.choice(['', '', f'0221 55{rnd.randrange(6)}000']),
                  email=rnd.choice(['', '', f'x@{rnd.choice(names).lower()}-muster.de', 'x@gmx.de']),
                  plz=rnd.choice(['50667', '50668', '50669']), city=rnd.choice(['Musterstadt', 'Musterstadt', 'Neustadt']),
                  status=rnd.choice(['not_started', 'not_started', 'deep_done']))
        db.close()
        shutil.copy(a, b)
        d1, d2 = core.connect(a), core.connect(b)
        want = _reference(d1, 'b2')
        got = merge.match_existing(d2, 'b2')
        assert got == [w for w in want if w['duplicate'] in {g['duplicate'] for g in got}] and len(got) == len(want)
        assert want == got


def test_domain_caches_pure_and_fresh_sets():
    assert core.domain('https://www.Muster-Firma.DE/x') == 'muster-firma.de'
    assert core.domain('https://www.Muster-Firma.DE/x') == 'muster-firma.de'
    assert core.domain(None) == '' and core.domain('') == ''
    assert discovery.registrable('https://shop.muster-firma.co.uk/a') == 'muster-firma.co.uk'
    assert discovery.registrable('https://shop.muster-firma.co.uk/a') == 'muster-firma.co.uk'
    k = discovery.domain_keys('https://www.muster-firma.de', 'a@muster-firma.de')
    assert k == {'muster-firma.de'}
    k.add('mutated.de')                                   # callers (dedup) mutate the returned set
    assert discovery.domain_keys('https://www.muster-firma.de', 'a@muster-firma.de') == {'muster-firma.de'}
    assert discovery.domain_keys('https://www.facebook.com/x', 'a@gmx.de') == set()


def test_city_portal_cache_follows_place_list():
    try:
        portals.set_places(['Musterstadt'])
        assert portals.is_city_portal('https://musterstadt.de') is True
        assert portals.is_city_portal('https://musterstadt.de') is True
        assert discovery.domain_keys('https://musterstadt.de', None) == set()
        portals.set_places(['Andernstadt'])
        assert portals.is_city_portal('https://musterstadt.de') is False
        assert discovery.domain_keys('https://musterstadt.de', None) == {'musterstadt.de'}
    finally:
        portals.set_places(None)
