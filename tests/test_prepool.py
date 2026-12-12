"""prepool: pool on vs off gives identical output; every pool failure falls back in-process."""
from __future__ import annotations

import json
from concurrent.futures.process import BrokenProcessPool

import pytest

from lead_scraper import crawl as C
from lead_scraper import extract as E
from lead_scraper import prepool

HTMLS = [
    '<html><head><title>Muster HV</title></head><body><h1>Muster Hausverwaltung</h1>'
    '<p>Ansprechpartner: Erika Muster, Geschäftsführerin</p>'
    '<p>Tel. <a href="tel:+49301234567">030 1234567</a> <a href="mailto:info@muster-hv.example">Mail</a></p>'
    '<a href="/impressum">Impressum</a></body></html>',
    '<html><body><table><tr><td>Name</td><td>Rolle</td></tr><tr><td>Max Beispiel</td><td>Objektbetreuer</td></tr></table>'
    '<dl><dt>Verwaltet</dt><dd>1200 Einheiten</dd></dl><footer>Muster HV, Beispielstr. 1</footer></body></html>',
    '<html><body><div>' + ''.join(f'<p>Absatz {i} der Muster GmbH mit {i * 10} Wohnungen.<br>Zeile</p>' for i in range(300))
    + '</div></body></html>',
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv('LS_PREP_CPUS', '')
    monkeypatch.setenv('LS_PREP_MIN_BYTES', '0')
    prepool.reset()
    yield
    prepool.reset()


def _res(html: str) -> C.FetchResult:
    return C.FetchResult(url='https://muster-hv.example/', final_url='https://muster-hv.example/', status=200,
                         content_type='text/html; charset=utf-8', body=html.encode(), fetched_at='2026-12-12T00:00:00')


def _pages():
    return [{'id': f'pg{i}', 'url': f'https://muster-hv.example/{i}', 'kind': k, 'page_date': None,
             'page_date_source': None,
             'blocks_json': json.dumps([{'id': f'b{j}', 'text': f'Satz {j} Hausverwaltung Muster, 100 Einheiten'}
                                        for j in range(30)])}
            for i, k in enumerate(('home', 'kontakt'))]


def test_build_page_pool_equals_inprocess(monkeypatch):
    monkeypatch.setenv('LS_PREP_PROCS', '0')
    off = [repr(C.build_page(_res(h), 'home', keep_footer=True)) for h in HTMLS]
    monkeypatch.setenv('LS_PREP_PROCS', '2')
    on = [repr(C.build_page(_res(h), 'home', keep_footer=True)) for h in HTMLS]
    assert prepool._pool is not None
    assert on == off


def test_build_input_pool_equals_inprocess(monkeypatch):
    lead = {'id': 'L1', 'name': 'Muster HV', 'website': 'https://muster-hv.example', 'main_phone': None, 'city': 'Berlin'}
    monkeypatch.setenv('LS_PREP_PROCS', '0')
    off = repr(prepool.run(E.build_input, lead, _pages(), None, select=True, size=10 ** 9))
    monkeypatch.setenv('LS_PREP_PROCS', '2')
    on = repr(prepool.run(E.build_input, lead, _pages(), None, select=True, size=10 ** 9))
    assert prepool._pool is not None
    assert on == off


def test_disabled_never_creates_pool(monkeypatch):
    monkeypatch.setenv('LS_PREP_PROCS', '0')
    assert prepool.run(len, [1, 2], size=10 ** 9) == 2
    C.build_page(_res(HTMLS[0]), 'home')
    assert prepool._pool is None


def test_small_input_stays_inprocess(monkeypatch):
    monkeypatch.setenv('LS_PREP_PROCS', '2')
    monkeypatch.setenv('LS_PREP_MIN_BYTES', '1000')
    assert prepool.run(len, [1], size=10) == 1
    assert prepool._pool is None


class _Broken:
    def submit(self, *a, **k):
        raise BrokenProcessPool('boom')

    def shutdown(self, *a, **k):
        pass


def test_broken_pool_falls_back_then_recreates_then_disables(monkeypatch):
    monkeypatch.setenv('LS_PREP_PROCS', '2')
    prepool._pool = _Broken()
    assert prepool.run(len, [1, 2, 3], size=10 ** 9) == 3          # fell back
    assert prepool._pool is None and not prepool._disabled
    assert prepool.run(len, [1], size=10 ** 9) == 1                  # fresh real pool works
    assert prepool._pool is not None
    prepool._pool = _Broken()
    assert prepool.run(len, [1, 2], size=10 ** 9) == 2
    assert prepool._disabled
    assert prepool.run(len, [1], size=10 ** 9) == 1
    assert prepool._pool is None


def _boom(x):
    if x == 'worker-only':
        import multiprocessing
        if multiprocessing.parent_process() is not None:
            raise ValueError('worker failed')
    return x


def test_worker_exception_falls_back(monkeypatch):
    monkeypatch.setenv('LS_PREP_PROCS', '2')
    assert prepool.run(_boom, 'worker-only', size=10 ** 9) == 'worker-only'


def test_unpicklable_falls_back(monkeypatch):
    monkeypatch.setenv('LS_PREP_PROCS', '2')
    assert prepool.run(len, (lambda: 1,) and [lambda: 1], size=10 ** 9) == 1
