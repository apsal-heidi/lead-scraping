"""Offline tests for lead_scraper.verify: sampler quotas, text-fragment links, server, report maths."""
import json
import threading
import urllib.error
import urllib.request
from collections import Counter

import pytest

from lead_scraper import verify

CITIES = ['Köln', 'Düsseldorf', 'Hamburg', 'Hilden', 'Langenfeld']
TYPES = ['wohnungen', 'segment', 'ablesung', 'verband', 'ansprechpartner', 'telefon_zentrale', 'broker']


def fake_pop():
    pop = []
    for i in range(60):
        tier = 'A' if i < 3 else 'B' if i < 20 else 'C' if i < 45 else 'D'
        for j, t in enumerate(TYPES[:3 + i % 4] if i % 9 else TYPES):
            pop.append({'lead_id': f'L{i:02d}', 'firma': f'Firma {i}', 'website': '', 'tier': tier, 'city': CITIES[i % 5],
                        'segment': 'WEG', 'type': t, 'label': t, 'shown': f'v{i}-{j}', 'detail': {}, 'sources': [{'url': 'https://x.de'}],
                        'other_values': []})
    return pop


def test_sampler_quotas(monkeypatch):
    pop = fake_pop()
    got = verify.sample_facts(pop, 40, 7)
    assert len(got) == 40 and len({(f['lead_id'], f['type']) for f in got}) == 40
    cnt = Counter(f['type'] for f in got)
    for t in TYPES:
        assert cnt[t] >= (verify.MIN_EXTRA if t == 'broker' else verify.MIN_PER_TYPE)
    cities = Counter(f['city'] for f in got)
    assert all(cities[c] >= verify.MIN_PER_CITY for c in CITIES)
    assert max(Counter(f['lead_id'] for f in got).values()) <= verify.MAX_PER_LEAD
    assert {'L00', 'L01', 'L02'} <= {f['lead_id'] for f in got}          # every A lead contributes
    assert verify.sample_facts(pop, 40, 7) == got                        # deterministic
    assert verify.sample_facts(pop, 40, 8) != got


def test_rare_type_takes_all():
    pop = fake_pop()
    pop = [f for f in pop if f['type'] != 'broker'] + [f for f in pop if f['type'] == 'broker'][:2]
    got = verify.sample_facts(pop, 30, 1)
    assert sum(f['type'] == 'broker' for f in got) == 2


def test_make_doc_and_coverage(monkeypatch):
    pop = fake_pop()
    doc = verify.make_doc(pop, verify.sample_facts(pop, 40, 3), 40, 3)
    assert doc['facts'][0]['id'] == 'F001' and doc['meta']["n_facts"] == 40
    assert sum(doc['meta']['sample']['by_tier'].values()) == 40
    assert 'type x city' in verify.coverage_text(doc['facts'])


def test_url_highlight():
    u = verify.url_highlight('https://a.de/x', '„Wir verwalten 3.500 Wohnungen – in Köln, Hamburg und mehr heute.')
    assert u.startswith('https://a.de/x#:~:text=Wir%20verwalten%203.500%20Wohnungen')
    assert u.endswith('K%C3%B6ln') or 'K%C3%B6ln' in u
    assert len(u.split('text=')[1].split('%20')) <= 8
    assert verify.url_highlight('https://a.de/p.pdf', 'hello world') == 'https://a.de/p.pdf'
    assert verify.url_highlight('https://a.de/x', '') == 'https://a.de/x'
    assert '%2D' in verify.url_highlight('https://a.de/x#old', 'Haus-Verwaltung GmbH') and '#old' not in verify.url_highlight('https://a.de/x#old', 'a b')


def test_stored_text_window():
    blocks = [{'id': f'b{i}', 'text': 'x' * 500 + str(i)} for i in range(10)]
    t = verify.stored_text(blocks, 'b5', 'q')
    assert len(t) == 1200 and '5' in t


@pytest.fixture
def server(tmp_path):
    (tmp_path / 'facts.json').write_text(json.dumps({'facts': [
        {'id': 'F001', 'firma': 'A', 'tier': 'A', 'city': 'Köln', 'type': 'wohnungen', 'shown': '10', 'sources': [{'url': 'https://u'}]}]}))
    srv = verify.make_server(tmp_path, 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv, tmp_path, f'http://127.0.0.1:{srv.server_address[1]}'
    srv.shutdown()
    srv.server_close()


def post(base, body):
    req = urllib.request.Request(base + '/api/verdict', json.dumps(body).encode(), {'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_server(server):
    srv, tmp, base = server
    assert srv.server_address[0] == '127.0.0.1'
    assert json.loads(urllib.request.urlopen(base + '/api/verdicts').read()) == {}
    assert urllib.request.urlopen(base + '/').status == 200
    assert post(base, {'id': 'F999', 'verdict': 'correct'})[0] == 400
    assert post(base, {'id': 'F001', 'verdict': 'maybe'})[0] == 400
    code, data = post(base, {'id': 'F001', 'verdict': 'partial', 'note': 'n', 'correct_value': '9'})
    assert code == 200 and data['F001']['verdict'] == 'partial' and data['F001']['correct_value'] == '9' and data['F001']['ts']
    assert json.loads((tmp / 'verdicts.json').read_text()) == data
    assert not list(tmp.glob('*.tmp'))
    csv_text = urllib.request.urlopen(base + '/api/export.csv').read().decode()
    assert 'F001,A,A,Köln,wohnungen,10,https://u,partial,n,9' in csv_text
    assert post(base, {'id': 'F001', 'verdict': None})[1] == {}


def test_report_maths():
    facts = [{'id': f'F{i}', 'type': 'wohnungen', 'tier': 'A' if i < 3 else 'B', 'city': 'Köln', 'firma': 'x', 'shown': 's'} for i in range(5)]
    v = {'F0': {'verdict': 'correct'}, 'F1': {'verdict': 'partial'}, 'F2': {'verdict': 'incorrect'}, 'F3': {'verdict': 'cant_check'}}
    a = verify.accuracy(facts, v, 'type')['wohnungen']
    assert (a['n'], a['accuracy'], a['cant_check'], a['open']) == (3, 0.5, 1, 1)
    assert verify.accuracy(facts, v, 'tier')['A']['accuracy'] == 0.5
    assert verify.accuracy(facts, v, 'tier')['B']['accuracy'] is None
    assert 'Overall accuracy' in verify.report_text(facts, v)
