"""Offline tests for the Serper search backend (no network: fake Serper session and OpenAI client)."""
import json
from types import SimpleNamespace

import pytest

from lead_scraper import core, linkedin, search, serper


class FakeOpenAI:
    """Answers the query-writer call, then the selector call, from canned JSON."""
    def __init__(self, queries, picks):
        self.answers = [{'queries': queries}, {'results': picks}]
        self.calls = []
        self.responses = self

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(output_text=json.dumps(self.answers.pop(0)),
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20))


class FakeSerper:
    def __init__(self, organic):
        self.organic, self.calls = organic, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(json['q'])
        return SimpleNamespace(status_code=200, json=lambda: {'organic': self.organic, 'credits': 1})


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(serper, 'SERPER_CACHE', tmp_path / 'serper')
    monkeypatch.setattr(serper, 'RECORD_CACHE', tmp_path / 'rec')
    d = core.connect(tmp_path / 't.sqlite')
    yield d
    d.close()


ORGANIC = [{'title': 'Ablesetermine 2026 - Muster HV', 'link': 'https://muster-hv.de/ablesung?utm_source=x',
            'snippet': 'Der Ableser kommt im Januar'},
           {'title': 'Stellenanzeige Objektbetreuer', 'link': 'https://www.stepstone.de/job/123', 'snippet': 'Domus'}]


def test_run_search_serper_record_shape_and_cache(db):
    oa = FakeOpenAI(['site:muster-hv.de Ablesetermin', 'Muster HV Stellenanzeige'],
                    [{'url': 'https://muster-hv.de/ablesung', 'kpis': [5], 'why': 'notice'},
                     {'url': 'https://erfunden.de/x', 'kpis': [8], 'why': 'made up'}])
    http = FakeSerper(ORGANIC)
    rec = serper.run_search_serper(db, 'search.gap', 'L1', 'find pages', search.GAP_FMT, client=oa,
                                   session=http, api_key='k')
    assert http.calls == ['site:muster-hv.de Ablesetermin', 'Muster HV Stellenanzeige']
    assert rec['sources'] == ['https://muster-hv.de/ablesung', 'https://www.stepstone.de/job/123']
    assert len(rec['items']) == 2 and rec['serper_sent'] == 2
    seen = search._seen(rec)
    assert search._seen_match('https://muster-hv.de/ablesung', seen)
    assert not search._seen_match('https://erfunden.de/x', seen)          # never trusted
    u = core.rows(db, "SELECT step, model, tool_calls FROM usage ORDER BY id")
    assert [(r['step'], r['model']) for r in u] == [('search.gap.queries', serper.MODEL), ('search.gap.serper', 'serper'),
                                                     ('search.gap.select', serper.MODEL)]
    assert u[1]['tool_calls'] == 2
    # cached: no new calls
    oa2, http2 = FakeOpenAI([], []), FakeSerper([])
    rec2 = serper.run_search_serper(db, 'search.gap', 'L1', 'find pages', search.GAP_FMT, client=oa2, session=http2)
    assert rec2['cached'] and oa2.calls == [] and http2.calls == []


def test_backend_switch_routes_linkedin(db, monkeypatch):
    monkeypatch.setattr(search, 'BACKEND', 'serper')
    organic = [{'title': 'Eva Klein – Geschäftsführerin – Muster Hausverwaltung | LinkedIn',
                'link': 'https://de.linkedin.com/in/eva-klein-123', 'snippet': 'Muster Hausverwaltung GmbH'}]
    oa = FakeOpenAI(['site:linkedin.com/in "Eva Klein" "Muster"'],
                    [{'url': 'https://de.linkedin.com/in/eva-klein-123', 'name_on_profile': 'Eva Klein',
                      'company_on_profile': 'Muster Hausverwaltung GmbH'}])
    monkeypatch.setattr(serper, 'serper_search', lambda q, **kw: ({'organic': organic}, False))
    lead = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'city': 'Hamburg'}
    url = linkedin.find_profile(db, lead, {'person': 'Eva Klein', 'role_text': 'Geschäftsführerin'}, client=oa)
    assert url == 'https://de.linkedin.com/in/eva-klein-123'


def test_no_results_no_selector_call(db):
    oa = FakeOpenAI(['q1'], [])
    rec = serper.run_search_serper(db, 'search.find_website', 'L1', 'task', search.WEBSITE_FMT, client=oa,
                                   session=FakeSerper([]), api_key='k')
    assert rec['items'] == [] and len(oa.calls) == 1


def test_google_redirect_links_dropped(db):
    organic = ORGANIC + [{'title': 'Muster HV', 'link': 'https://www.google.com/goto?url=CAESZwHEIk&gsessionid=x',
                          'snippet': 'x'}]
    oa = FakeOpenAI(['site:muster-hv.de Heizkosten'], [])
    rec = serper.run_search_serper(db, 'search.gap', 'L1', 'p', search.GAP_FMT, client=oa,
                                   session=FakeSerper(organic), api_key='k')
    assert not any('google.com' in u for u in rec['sources'])
    assert serper._is_redirect('https://www.google.com/url?q=https://a.de') and not serper._is_redirect('https://a.de/goto')


def test_site_queries_capped():
    qs = ['site:a.de x', 'site:a.de y', 'site:a.de z', '"A" Hamburg', 'site:linkedin.com/in "Eva Klein"']
    assert serper._cap_site_queries(qs) == ['site:a.de x', 'site:a.de y', '"A" Hamburg', 'site:linkedin.com/in "Eva Klein"']
