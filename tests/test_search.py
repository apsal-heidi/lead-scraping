"""Offline tests for lead_scraper.search (mocked OpenAI Responses API)."""
import json

import pytest

from lead_scraper import core, search


def fake_response(results, sources=(), citations=(), opened=(), status='completed'):
    """A Responses API result shaped like resp.model_dump(): web_search_call items + one message."""
    out = [{'type': 'web_search_call', 'id': 'ws1', 'status': 'completed',
            'action': {'type': 'search', 'query': 'q', 'queries': ['q'],
                       'sources': [{'type': 'url', 'url': u} for u in sources]}}]
    for u in opened:
        out.append({'type': 'web_search_call', 'id': 'ws2', 'status': 'completed',
                    'action': {'type': 'open_page', 'url': u}})
    text = json.dumps({'results': results})
    out.append({'type': 'message', 'role': 'assistant', 'content': [{
        'type': 'output_text', 'text': text,
        'annotations': [{'type': 'url_citation', 'url': u, 'title': 't', 'start_index': 0, 'end_index': 1}
                        for u in citations]}]})
    return {'status': status, 'output': out, 'usage': {'input_tokens': 1000, 'output_tokens': 200}}


class FakeClient:
    def __init__(self, *responses):
        self.queue = list(responses)
        self.calls = []
        self.responses = self

    def create(self, **kw):
        self.calls.append(kw)
        return self.queue.pop(0)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(search, 'SEARCH_CACHE', tmp_path / 'cache' / 'search')
    d = core.connect(tmp_path / 't.sqlite')
    yield d
    d.close()


LEAD = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'street': 'Musterstraße 1',
        'postcode': '20095', 'city': 'Hamburg', 'website': None}


def test_clean_url_strips_tracking_and_fragment():
    assert search.clean_url('https://www.Example.de/a?utm_source=openai&x=1#top') == 'https://www.example.de/a?x=1'
    assert search.clean_url('example.de') == 'https://example.de/'
    assert search.clean_url('mailto:a@b.de') == ''
    assert search.clean_url('javascript:void(0)') == ''


def test_parse_response_extracts_all_url_kinds():
    r = fake_response([{'url': 'https://a.de/x', 'kind': 'own_site', 'confidence': 'high', 'why': ''}],
                      sources=['https://a.de/x?utm_source=openai', 'https://b.de/'],
                      citations=['https://c.de/p?utm_source=openai'], opened=['https://d.de/'])
    p = search.parse_response(r)
    assert p['sources'] == ['https://a.de/x', 'https://b.de/']
    assert [c['url'] for c in p['citations']] == ['https://c.de/p']
    assert p['opened'] == ['https://d.de/']
    assert p['parsed']['results'][0]['url'] == 'https://a.de/x'
    assert p['web_search_calls'] == 2


def test_parse_response_tolerates_prose_around_json():
    r = fake_response([])
    r['output'][-1]['content'][0]['text'] = 'Here you go: {"results": [{"url": "https://x.de"}]} done'
    assert search.parse_response(r)['parsed']['results'][0]['url'] == 'https://x.de'


def test_find_website_ranks_and_corrects_kinds(db):
    resp = fake_response([
        {'url': 'https://www.gelbeseiten.de/gsbiz/123', 'kind': 'own_site', 'confidence': 'high', 'why': 'listing'},
        {'url': 'https://muster-hv.de/', 'kind': 'own_site', 'confidence': 'high', 'why': 'impressum'},
        {'url': 'https://facebook.com/muster', 'kind': 'own_site', 'confidence': 'high', 'why': ''},
        {'url': 'https://invented.de/', 'kind': 'own_site', 'confidence': 'high', 'why': ''},
    ], sources=['https://muster-hv.de/', 'https://www.gelbeseiten.de/gsbiz/123', 'https://facebook.com/muster'])
    client = FakeClient(resp)
    res = search.find_website(db, LEAD, client=client)
    assert res[0]['url'] == 'https://muster-hv.de/' and res[0]['kind'] == 'own_site' and res[0]['confidence'] == 'high'
    kinds = {r['url']: (r['kind'], r['confidence']) for r in res}
    assert kinds['https://www.gelbeseiten.de/gsbiz/123'][0] == 'directory'
    assert kinds['https://facebook.com/muster'][0] == 'other'
    assert kinds['https://invented.de/'] == ('own_site', 'medium')     # not seen -> downgraded
    assert search.best_website(res) == 'https://muster-hv.de/'
    # the request used the web_search tool, structured output and German location
    kw = client.calls[0]
    assert kw['tools'][0]['type'] == 'web_search'
    assert kw['tools'][0]['user_location']['country'] == 'DE'
    assert kw['text']['format']['type'] == 'json_schema'
    assert 'web_search_call.action.sources' in kw['include']
    assert kw['max_tool_calls'] == search.MAX_TOOL_CALLS
    # usage logged
    u = core.rows(db, 'SELECT * FROM usage')
    assert len(u) == 1 and u[0]['step'] == 'search.find_website' and u[0]['input_tokens'] == 1000


def test_best_website_none_without_high_own_site(db):
    resp = fake_response([{'url': 'https://www.11880.com/x', 'kind': 'directory', 'confidence': 'high', 'why': ''}],
                         sources=['https://www.11880.com/x'])
    res = search.find_website(db, LEAD, client=FakeClient(resp))
    assert search.best_website(res) is None


def test_cache_prevents_second_call(db, tmp_path):
    resp = fake_response([{'url': 'https://muster-hv.de/', 'kind': 'own_site', 'confidence': 'high', 'why': ''}],
                         sources=['https://muster-hv.de/'])
    client = FakeClient(resp)
    a = search.find_website(db, LEAD, client=client)
    b = search.find_website(db, LEAD, client=client)      # would raise IndexError if called again
    assert a == b and len(client.calls) == 1
    files = list((tmp_path / 'cache' / 'search').glob('*.json'))
    assert len(files) == 1
    rec = json.loads(files[0].read_text())
    assert rec['query'] and rec['items'] and rec['usage']['input_tokens'] == 1000
    assert len(core.rows(db, 'SELECT * FROM usage')) == 1          # cache hit is not logged again


def test_gap_urls_filters_and_caps(db):
    db.execute("INSERT INTO pages(id,lead_id,url) VALUES('p1','L1','https://muster-hv.de/mieter')")
    items = [{'url': f'https://muster-hv.de/doc{i}.pdf', 'kpis': [5], 'why': 'notice'} for i in range(8)]
    items.insert(0, {'url': 'https://muster-hv.de/mieter', 'kpis': [5], 'why': 'already crawled'})
    items.insert(1, {'url': 'https://www.dasoertliche.de/x', 'kpis': [8], 'why': 'dir'})
    items.insert(2, {'url': 'https://www.muster-hv.de/', 'kpis': [8], 'why': 'home page'})
    resp = fake_response(items, sources=[i['url'] for i in items])
    client = FakeClient(resp)
    res = search.gap_urls(db, {**LEAD, 'website': 'https://muster-hv.de'}, [5, 7, 8, 4, 1], client=client)
    assert len(res) == 6
    urls = [r['url'] for r in res]
    assert 'https://muster-hv.de/' not in urls
    assert 'https://muster-hv.de/mieter' not in urls
    assert not any('dasoertliche' in u for u in urls)
    assert all(set(r) >= {'url', 'why', 'kpis'} for r in res)
    prompt = client.calls[0]['input']
    assert 'KPI 5' in prompt and 'KPI 7' in prompt and 'KPI 1:' in prompt and 'KPI 6:' not in prompt
    assert 'site:muster-hv.de' in prompt
    assert prompt.index('KPI 5') < prompt.index('KPI 1:')          # priority order kept


def test_gap_urls_no_call_without_relevant_kpis(db):
    client = FakeClient()
    assert search.gap_urls(db, LEAD, [9], client=client) == []      # reviews: own step
    assert client.calls == []


def test_discovery_respects_cap_and_known_domains(db):
    db.execute("INSERT INTO leads(id,name,website) VALUES('x','Known','https://www.known-hv.de')")
    db.commit()
    r1 = fake_response([{'url': 'https://known-hv.de/', 'name': 'Known', 'why': ''},
                        {'url': 'https://new-hv.de/?utm_source=openai', 'name': 'New HV', 'why': ''},
                        {'url': 'https://www.immobilienscout24.de/x', 'name': 'Portal', 'why': ''}],
                       sources=['https://new-hv.de/'])
    r2 = fake_response([{'url': 'https://new-hv.de/kontakt', 'name': 'New HV', 'why': ''},
                        {'url': 'https://other-hv.de/', 'name': 'Other', 'why': ''}])
    client = FakeClient(r1, r2)
    st = {}
    res = search.discovery_gap_fill(db, 'Hamburg', ['20095', '20097'], ['Hausverwaltung', 'WEG-Verwaltung'],
                                    max_calls=2, client=client, stats=st)
    assert len(client.calls) == 2
    assert st['calls_made'] == 2 and st['skipped_cap'] == 2
    assert {r['domain'] for r in res} == {'new-hv.de', 'other-hv.de'}
    assert next(r for r in res if r['domain'] == 'new-hv.de')['name_guess'] == 'New HV'
    # re-run: cached queries are read free, cap still holds for the rest
    st2 = {}
    search.discovery_gap_fill(db, 'Hamburg', ['20095', '20097'], ['Hausverwaltung', 'WEG-Verwaltung'],
                              max_calls=0, client=FakeClient(), stats=st2)
    assert st2['cached'] == 2 and st2['calls_made'] == 0 and st2['skipped_cap'] == 2


def test_every_researched_kpi_is_searched():
    """All KPIs except 9 (Google reviews, own step) are in the gap search, ERP (11 = 8b) included."""
    from lead_scraper import pipeline
    want = {1, 2, 3, 4, 5, 6, 7, 8, 10, 11}
    assert set(search.KPI_HINTS) == want | {12, 13, 14, 15, 16, 17}     # 17 = unclear contact channel; context KPIs: asked, never a trigger
    assert set(pipeline.SEARCH_KPIS) == want and len(pipeline.SEARCH_KPIS) == len(want)
    assert pipeline.SEARCH_KPIS[:4] == (5, 7, 8, 11)
    assert 'ERP' in search.KPI_HINTS[11]


def test_gap_urls_keeps_association_directories(db):
    items = [{'url': 'https://www.vdiv.de/mitglied/muster-hv', 'kpis': [10], 'why': 'member'},
             {'url': 'https://www.gelbeseiten.de/muster-hv', 'kpis': [1], 'why': 'listing'}]
    client = FakeClient(fake_response(items, sources=[i['url'] for i in items]))
    res = search.gap_urls(db, LEAD, [10, 1], client=client)
    urls = [r['url'] for r in res]
    assert any('vdiv.de' in u for u in urls) and not any('gelbeseiten' in u for u in urls)


def test_gap_rounds_broad_first_then_missing_only():
    lead = {**LEAD, 'website': 'https://muster-hv.de'}
    p1 = search.gap_prompt(lead, [5, 8, 1], 10, 1)
    assert 'as many public pages' in p1 and 'site:muster-hv.de' in p1 and 'KPI 1:' in p1
    p2 = search.gap_prompt(lead, [5], 6, 2, ['https://muster-hv.de/mieter', 'https://jobs.example/x'])
    assert 'Search round 2' in p2 and 'https://muster-hv.de/mieter' in p2 and 'do not return' in p2
    assert 'KPI 5:' in p2 and 'KPI 8:' not in p2
    assert [r['model'] for r in search._ALL_ROUNDS] == ['gpt-6-luna', 'gpt-5.4-mini', 'gpt-5.4-mini']
    assert len(search.GAP_ROUNDS) == 2          # LS_GAP_ROUNDS default (round 3 off)


def test_round_prompt_puts_missing_scoring_kpis_first_extras_after():
    p = search.gap_prompt({'name': 'Muster HV', 'city': 'Köln', 'website': 'https://m.de'}, [5, 8, 14, 15], 6, 2,
                          ['https://m.de/a'])
    pri, extra = p.index('PRIORITY'), p.index('ALSO USEFUL')
    assert pri < p.index('KPI 5:') < p.index('KPI 8:') < extra < p.index('KPI 14:')
    assert 'pages for PRIORITY points first' in p
    assert 'ALSO USEFUL' not in search.gap_prompt({'name': 'X', 'city': 'Köln'}, [5], 6, 2, [])


def _prompt_args():
    return dict(prompt='p', fmt=search.WEBSITE_FMT)


def test_cache_only_hit_returns_cached_record(db, monkeypatch):
    c = FakeClient(fake_response([{'url': 'https://a.de', 'kind': 'own_site', 'confidence': 'high', 'why': 'x'}]))
    first = search.run_search(db, 'find_website', 'l1', client=c, **_prompt_args())
    monkeypatch.setenv('LS_SEARCH_CACHE_ONLY', '1')
    rec = search.run_search(db, 'find_website', 'l1', client=FakeClient(), **_prompt_args())
    assert rec['cached'] is True and rec['items'] == first['items'] and 'skipped' not in rec


def test_cache_only_miss_no_call_no_file_and_counted(db, monkeypatch):
    monkeypatch.setenv('LS_SEARCH_CACHE_ONLY', '1')
    monkeypatch.setattr(search, 'CACHE_ONLY_MISSES', {})
    c = FakeClient()
    rec = search.run_search(db, 'find_website', 'l1', client=c, **_prompt_args())
    assert c.calls == []
    assert not search.SEARCH_CACHE.exists() or not list(search.SEARCH_CACHE.rglob('*.json'))
    assert rec['skipped'] == 'cache_only' and rec['items'] == [] and rec['cached'] is False
    assert rec['parse_ok'] is False and rec['usage'] is None and rec['web_search_calls'] == 0
    assert rec['citations'] == rec['sources'] == rec['opened'] == rec['queries'] == []
    search.run_search(db, 'find_website', 'l2', client=c, **_prompt_args())
    assert search.CACHE_ONLY_MISSES == {'find_website': 2}


def test_reports_dir_env_override(db, monkeypatch, tmp_path):
    monkeypatch.setenv('LS_REPORTS_DIR', str(tmp_path / 'rep'))
    assert core.reports_dir(db) == tmp_path / 'rep'
