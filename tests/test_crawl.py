"""Offline tests for lead_scraper.crawl (HTTP is mocked; no network)."""
from __future__ import annotations

import json
import threading
import time

import pytest

from lead_scraper import core
from lead_scraper import crawl as C


# ------------------------------------------------------------------ link classification

@pytest.mark.parametrize('url,text,kind', [
    ('https://www.firma.de/impressum', 'Impressum', 'impressum'),
    ('https://www.firma.de/index.php?id=7', 'Impressum', 'impressum'),
    ('https://www.firma.de/kontakt/ansprechpartner/', 'Kontakt', 'ansprechpartner'),
    ('https://www.firma.de/zustaendigkeiten', 'Wer ist zuständig?', 'ansprechpartner'),
    ('https://www.firma.de/wohnen/quartiere/altona', 'Altona', 'ansprechpartner'),
    ('https://www.firma.de/ueber-uns/team', 'Unser Team', 'team'),
    ('https://www.firma.de/ueber-uns/mitarbeiter', 'Mitarbeiter', 'team'),
    ('https://www.firma.de/kontakt', 'Kontakt', 'kontakt'),
    ('https://www.firma.de/ueber-uns', 'Über uns', 'about'),
    ('https://www.firma.de/leistungen/weg-verwaltung', 'WEG-Verwaltung', 'services'),
    ('https://www.firma.de/mietverwaltung', 'Mietverwaltung', 'services'),
    ('https://www.firma.de/fuer-vermieter', 'Für Vermieter', 'services'),
    ('https://www.firma.de/mieterservice', 'Mieterservice', 'tenant'),
    ('https://www.firma.de/faq', 'Häufige Fragen', 'tenant'),
    ('https://www.firma.de/service/downloads', 'Downloads', 'tenant'),
    ('https://www.firma.de/files/Hausordnung_2023.pdf', 'Hausordnung (PDF)', 'pdf'),
    ('https://www.firma.de/files/Mieterzeitung-02-2024.pdf', 'Ausgabe 2/2024', 'pdf'),
    ('https://www.firma.de/files/doc123.pdf', 'Geschäftsbericht 2023', 'pdf'),
    ('https://www.firma.de/files/datenschutz.pdf', 'Datenschutzerklärung', 'skip'),
    ('https://www.firma.de/files/expose_123.pdf', 'Exposé', 'skip'),
    ('https://www.firma.de/files/x.pdf', 'Flyer Weihnachtsfeier', 'pdf'),
    ('https://www.firma.de/files/x7.pdf', 'Anfahrtsskizze', 'other'),
    ('https://www.firma.de/datenschutz', 'Datenschutz', 'skip'),
    ('https://www.firma.de/logo.png', '', 'skip'),
    ('https://www.firma.de/immobilienangebote', 'Angebote kaufen', 'other'),
    ('https://www.firma.de/aktuelles', 'News', 'other'),
    ('https://www.firma.de/', 'Startseite', 'home'),
])
def test_classify_link(url, text, kind):
    assert C.classify_link(url, text, 'https://www.firma.de/') == kind


def test_classify_specific_beats_generic():
    # anchor says Kontakt, path says Impressum -> impressum (more specific)
    assert C.classify_link('https://a.de/kontakt-impressum', 'Kontakt & Impressum') == 'impressum'
    # "Mietverwaltung" must not be read as tenant ("mieter")
    assert C.classify_link('https://a.de/mietverwaltung', '') == 'services'


def test_classify_page_title_upgrade():
    assert C.classify_page_title('Ihre Ansprechpartner | Firma') == 'ansprechpartner'
    assert C.classify_page_title('Willkommen') is None


# ------------------------------------------------------------------ same-domain logic

def test_regdom_and_same_site():
    assert C.regdom('https://www.firma.de/x') == 'firma.de'
    assert C.regdom('mieter.firma.de') == 'firma.de'
    assert C.regdom('http://www.firma.co.uk') == 'firma.co.uk'
    allowed = {'firma.de', 'firma-gruppe.com'}
    assert C.same_site('https://firma.de/impressum', allowed)
    assert C.same_site('https://portal.firma.de/', allowed)
    assert C.same_site('https://www.firma-gruppe.com/team', allowed)
    assert not C.same_site('https://facebook.com/firma', allowed)
    assert not C.same_site('https://firma.de.evil.com/', allowed)


def test_url_key_dedupes_variants():
    assert C._url_key('https://www.a.de/impressum/') == C._url_key('http://a.de/impressum')
    assert C._url_key('https://a.de/index.html') == C._url_key('https://a.de/')
    assert C.normalize_url('HTTPS://A.de:443/x#top') == 'https://a.de/x'


# ------------------------------------------------------------------ blocks

SAMPLE = '''<html><head><title>Ansprechpartner</title><script>var secret = 1;</script>
<style>.x{color:red}</style></head><body>
<nav><ul><li><a href="/">Home</a></li><li><a href="/impressum">Impressum</a></li></ul></nav>
<div id="cookie-banner">Wir nutzen Cookies. <button>OK</button></div>
<ul class="main-menu"><li><a href="/a">A</a></li><li><a href="/b">B</a></li></ul>
<h1>Ihre Ansprechpartner</h1>
<p>Wir verwalten rund 1.200 Wohnungen in Hamburg. Dr. Müller leitet die WEG-Verwaltung seit
   1. Januar 2010.</p>
<div class="card"><h3>Max Mustermann</h3><p>Objektbetreuer Altona</p>
  <p>Tel. <a href="tel:+4940123456">040 123 456</a></p>
  <p><a href="mailto:m.mustermann@firma.de">E-Mail schreiben</a></p></div>
<div class="card"><h3>Erika Muster</h3><p>Buchhaltung<br><a href="tel:+494099999">Anrufen</a></p></div>
<table><tr><th>Name</th><th>Bereich</th></tr>
<tr><td>Hans Meier</td><td>Eimsbüttel, Altona</td><td><a href="tel:040-111">040-111</a></td></tr></table>
<ul><li>WEG-Verwaltung</li><li>Mietverwaltung</li></ul>
<dl><dt>Telefon</dt><dd>040 / 555 66-77</dd><dt>Fax</dt><dd>040 / 555 66-78</dd></dl>
<p><img src="vdiv.png" alt="Mitglied im VDIV Hamburg"><img src="deko.jpg" alt="Hausfassade"></p>
<p>Stand: 03/2024 &copy; 2025 Firma GmbH</p>
<footer>Footer Text <a href="/datenschutz">Datenschutz</a></footer>
</body></html>'''


def _texts(blocks):
    return [b['text'] for b in blocks]


def test_html_blocks_structure_and_order():
    blocks = C.html_to_blocks(SAMPLE)
    t = _texts(blocks)
    assert [b['id'] for b in blocks] == [f'b{i}' for i in range(len(blocks))]
    assert t[0] == 'Ihre Ansprechpartner'
    # whitespace normalised, sentence kept intact (abbreviation "Dr." and ordinal "1." not split)
    assert 'Wir verwalten rund 1.200 Wohnungen in Hamburg. Dr. Müller leitet die WEG-Verwaltung seit 1. Januar 2010.' in t
    # contact card merged into one block so name and phone are in the same quote
    assert 'Max Mustermann · Objektbetreuer Altona · Tel. 040 123 456 · E-Mail schreiben (m.mustermann@firma.de)' in t
    # tel target appended when the link text does not show the number
    assert 'Erika Muster · Buchhaltung · Anrufen (+494099999)' in t
    # table rows: cells joined with " | ", target not repeated when shown
    assert 'Name | Bereich' in t
    assert 'Hans Meier | Eimsbüttel, Altona | 040-111' in t
    assert 'WEG-Verwaltung' in t and 'Mietverwaltung' in t
    assert 'Telefon | 040 / 555 66-77' in t and 'Fax | 040 / 555 66-78' in t
    # association alt text kept, decorative alt dropped
    assert '[Bild: Mitglied im VDIV Hamburg]' in t
    assert not any('Hausfassade' in x for x in t)
    joined = ' '.join(t)
    for gone in ('secret', 'color:red', 'Cookies', 'Home', 'Footer Text'):
        assert gone not in joined
    assert t.index('Ihre Ansprechpartner') < t.index('Name | Bereich') < t.index('[Bild: Mitglied im VDIV Hamburg]')


def test_footer_kept_on_home():
    t = _texts(C.html_to_blocks(SAMPLE, keep_footer=True))
    assert any('Footer Text' in x for x in t)


def test_card_with_two_people_is_not_merged():
    html = '''<body><div><div><h3>A Eins</h3><p><a href="mailto:a@x.de">a@x.de</a></p></div>
    <div><h3>B Zwei</h3><p><a href="mailto:b@x.de">b@x.de</a></p></div></div></body>'''
    t = _texts(C.html_to_blocks(html))
    assert 'A Eins · a@x.de' in t and 'B Zwei · b@x.de' in t


def test_long_paragraph_split_at_sentences():
    sents = [f'Die Verwaltung betreut {i} Wohnungen in allen Stadtteilen von Hamburg und Umgebung seit Jahren.'
             for i in range(12)]
    html = '<body><p>' + ' '.join(sents) + '</p></body>'
    blocks = C.html_to_blocks(html)
    assert len(blocks) > 1
    for b in blocks:
        assert len(b['text'].split()) <= C.MAX_BLOCK_WORDS
        assert b['text'].endswith('Jahren.')     # split only at sentence ends
    assert ' '.join(_texts(blocks)) == ' '.join(sents)


def test_br_lines_kept_in_one_block_and_split_when_long():
    html = '<body><p>Firma GmbH<br>Musterstr. 1<br>20095 Hamburg<br>Tel. 040 123</p></body>'
    assert _texts(C.html_to_blocks(html)) == ['Firma GmbH · Musterstr. 1 · 20095 Hamburg · Tel. 040 123']
    long_lines = '<br>'.join(f'Zeile {i} ' + 'wort ' * 10 for i in range(12))
    blocks = C.html_to_blocks(f'<body><div>{long_lines}</div></body>')
    assert len(blocks) > 1 and all(len(b['text'].split()) <= C.MAX_BLOCK_WORDS for b in blocks)


def test_split_sentences_german_abbrev():
    s = 'Ansprechpartner ist Hr. Meier, z. B. für die Musterstr. am 1. Januar. Er ist Mo. bis Fr. erreichbar. Danke!'
    assert C.split_sentences(s) == ['Ansprechpartner ist Hr. Meier, z. B. für die Musterstr. am 1. Januar.',
                                    'Er ist Mo. bis Fr. erreichbar.', 'Danke!']


def test_decode_latin1_meta_charset():
    body = '<html><head><meta charset="iso-8859-1"></head><body><p>Grüße aus Lübeck</p></body></html>'.encode('latin-1')
    assert _texts(C.html_to_blocks(C.decode_html(body))) == ['Grüße aus Lübeck']


def test_text_to_blocks_pdf_layout():
    text = ('Hausordnung\n\nDie Ruhezeiten gelten von 22 bis 6 Uhr.\nBitte beachten Sie dies.\n\f'
            'Name        Telefon        Bereich\nMeier       040 123        Altona\n')
    t = _texts(C.text_to_blocks(text))
    assert t == ['Hausordnung', 'Die Ruhezeiten gelten von 22 bis 6 Uhr. Bitte beachten Sie dies.',
                 'Name | Telefon | Bereich', 'Meier | 040 123 | Altona']


# ------------------------------------------------------------------ dates

@pytest.mark.parametrize('text,expected', [
    ('Stand: 03/2024', '2024-03'),
    ('Stand 01.02.2023', '2023-02-01'),
    ('Stand: März 2022', '2022-03'),
    ('Seite zuletzt aktualisiert am 5. Mai 2021', '2021-05-05'),
    ('Letzte Aktualisierung: 2020-11-30', '2020-11-30'),
    ('© 2025 Firma GmbH', None),
    ('Copyright 2019 – 2024 Firma', None),
    ('Gegründet 1998. Wir verwalten 500 Einheiten.', None),
    ('Stand: 2019. Später: Stand: 06/2022', '2022-06'),
    ('Stand: 13/2022', None),
])
def test_detect_page_date(text, expected):
    assert C.detect_page_date(text, today_year=2026) == expected


# ------------------------------------------------------------------ mocked HTTP

class FakeResp:
    def __init__(self, url, status=200, body=b'', headers=None):
        self.url, self.status_code, self._body = url, status, body
        self.headers = headers if headers is not None else {'Content-Type': 'text/html; charset=utf-8'}

    def iter_content(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    def close(self):
        pass


class FakeSession:
    """routes: url -> (status, body, headers) | Exception. Records calls."""

    def __init__(self, routes, calls, active=None):
        self.routes, self.calls, self.active = routes, calls, active

    def get(self, url, timeout=None, stream=False, allow_redirects=True):
        self.calls.append(url)
        r = self.routes.get(url)
        if r is None:
            return FakeResp(url, 404, b'not found')
        if isinstance(r, Exception):
            raise r
        status, body, headers = r
        if isinstance(body, str):
            body = body.encode()
        return FakeResp(url, status, body, headers)


def _fetcher(tmp_path, routes, calls=None, renderer=None):
    """Mocked HTTP; the browser fallback is off unless a fake renderer is given (never a real browser)."""
    calls = [] if calls is None else calls
    return C.Fetcher(cache_dir=tmp_path / 'http', session_factory=lambda: FakeSession(routes, calls), delay=0,
                     renderer=renderer, browser=renderer is not None), calls


H = 'https://www.hv-test.de'
HOME = '''<html><body><header><a href="/">Logo</a></header>
<nav><a href="/impressum">Impressum</a> <a href="/team">Unser Team</a> <a href="/kontakt">Kontakt</a>
<a href="/datenschutz">Datenschutz</a> <a href="/leistungen">Leistungen</a></nav>
<h1>Hausverwaltung Test</h1><p>Ihre Hausverwaltung in Hamburg seit 1990.</p>
<p><a href="/ansprechpartner">Ihre Ansprechpartner</a> | <a href="/mieter/faq">FAQ für Mieter</a>
| <a href="/intern/x">Mieterportal</a> | <a href="https://facebook.com/hv">Facebook</a>
| <a href="/files/Hausordnung.pdf">Hausordnung (PDF)</a> | <a href="/aktuelles">Aktuelles</a></p>
<footer><img src="v.png" alt="Mitglied im VDIV"></footer></body></html>'''
PAGE = '<html><body><h1>{t}</h1><p>{t} Inhalt. Stand: 04/2024</p>{extra}</body></html>'


def _routes():
    def page(t, extra=''):
        return (200, PAGE.format(t=t, extra=extra), {'Content-Type': 'text/html'})
    return {
        'http://hv-test.de/': (301, b'', {'Location': f'{H}/', 'Content-Type': 'text/html'}),
        'http://hv-test.de/robots.txt': (404, b'', {'Content-Type': 'text/plain'}),
        f'{H}/robots.txt': (200, b'User-agent: *\nDisallow: /intern/\n', {'Content-Type': 'text/plain'}),
        f'{H}/': (200, HOME, {'Content-Type': 'text/html'}),
        f'{H}/impressum': (301, b'', {'Location': f'{H}/impressum/', 'Content-Type': 'text/html'}),
        f'{H}/impressum/': page('Impressum', '<p>Geschäftsführer: Max Muster, Tel. 040 1234</p>'),
        f'{H}/team': page('Team', '<a href="/team/altona">Team Altona</a><a href="/team/barmbek">Barmbek</a>'),
        f'{H}/team/altona': page('Team Altona', '<p>Frau A <a href="tel:+49401">Tel</a></p>'),
        f'{H}/team/barmbek': page('Team Barmbek'),
        f'{H}/kontakt': page('Kontakt'),
        f'{H}/leistungen': page('Leistungen'),
        f'{H}/ansprechpartner': page('Ansprechpartner'),
        f'{H}/mieter/faq': page('FAQ', '<a href="/files/Heizkosten-Info.pdf">Heizkosten Info</a>'),
        f'{H}/files/Hausordnung.pdf': (404, b'', {'Content-Type': 'text/html'}),
        f'{H}/aktuelles': page('Aktuelles'),
        f'{H}/intern/x': page('Geheim'),
    }


def test_crawl_lead_end_to_end(tmp_path):
    routes = _routes()
    f, calls = _fetcher(tmp_path, routes)
    db = core.connect(tmp_path / 't.sqlite')
    lead = {'id': 'L1', 'website': 'http://hv-test.de'}
    rep = C.crawl_lead(db, lead, max_pages=10, fetcher=f)

    assert rep['home_url'] == f'{H}/'
    assert not rep['dead_site'] and not rep['js_only']
    assert rep['found']['impressum'] and rep['found']['ansprechpartner'] and rep['found']['team']
    kinds = rep['pages']
    assert kinds.get('impressum') == 1 and kinds.get('kontakt') == 1 and kinds.get('services') == 1
    assert kinds.get('tenant') == 1 and kinds.get('team', 0) >= 2     # team + district sub-pages
    # robots respected and recorded; datenschutz / facebook / 'other' pages never fetched
    assert f'{H}/intern/x' not in calls
    assert f'{H}/intern/x' in rep['robots_skipped']
    assert not any('datenschutz' in c or 'facebook' in c or 'aktuelles' in c for c in calls)
    assert {x['url'] for x in rep['failures'] if x['error'] == 'http_404'} == {f'{H}/files/Hausordnung.pdf', f'{H}/files/Heizkosten-Info.pdf'}
    assert rep['pages_total'] <= 10

    rows = core.rows(db, 'SELECT * FROM pages WHERE lead_id=? ORDER BY url', ('L1',))
    urls = {r['url']: r for r in rows}
    imp = urls[f'{H}/impressum/']                                       # stored under the redirect target
    assert imp['kind'] == 'impressum' and imp['id'] == core.ident('L1', f'{H}/impressum/')
    assert imp['page_date'] == '2024-04' and imp['status'] == 200
    blocks = json.loads(imp['blocks_json'])
    assert {'id': 'b2', 'text': 'Geschäftsführer: Max Muster, Tel. 040 1234'} in blocks
    home_blocks = json.loads(urls[f'{H}/']['blocks_json'])
    assert any(b['text'] == '[Bild: Mitglied im VDIV]' for b in home_blocks)  # footer kept on home
    assert rep['blocks_total'] == sum(len(json.loads(r['blocks_json'])) for r in rows)

    # idempotent and cached: second run makes no HTTP calls and does not duplicate rows
    n_calls = len(calls)
    f2, calls2 = _fetcher(tmp_path, routes)
    rep2 = C.crawl_lead(db, lead, max_pages=10, fetcher=f2)
    assert rep2['pages'] == rep['pages']
    assert [c for c in calls2 if not c.endswith('robots.txt')] == []
    assert len(core.rows(db, 'SELECT id FROM pages WHERE lead_id=?', ('L1',))) == len(rows)
    assert n_calls > 0


def test_reserved_slots_survive_small_budget(tmp_path):
    f, _ = _fetcher(tmp_path, _routes())
    db = core.connect(tmp_path / 't.sqlite')
    rep = C.crawl_lead(db, {'id': 'L2', 'website': H}, max_pages=2, fetcher=f)
    assert rep['found']['impressum'] and rep['found']['ansprechpartner']
    assert not rep['found']['team']


def test_impressum_guess_when_not_linked(tmp_path):
    routes = {
        f'{H}/robots.txt': (404, b'', {}),
        f'{H}/': (200, '<body><h1>Willkommen</h1><p>Hausverwaltung.</p></body>', {'Content-Type': 'text/html'}),
        f'{H}/impressum/': (200, PAGE.format(t='Impressum', extra=''), {'Content-Type': 'text/html'}),
    }
    f, _ = _fetcher(tmp_path, routes)
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L3', 'website': H}, fetcher=f)
    assert rep['found']['impressum']
    assert rep['failures'] == []          # missed guesses are not failures


def test_dead_site_and_error_kinds(tmp_path):
    import requests
    dns = requests.exceptions.ConnectionError('Failed to resolve host: [Errno -2] Name or service not known')
    routes = {u: dns for u in ('https://dead.de/', 'http://dead.de/', 'https://www.dead.de/', 'http://www.dead.de/',
                               'https://dead.de/robots.txt', 'http://dead.de/robots.txt',
                               'https://www.dead.de/robots.txt', 'http://www.dead.de/robots.txt')}
    f, _ = _fetcher(tmp_path, routes)
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L4', 'website': 'dead.de'}, fetcher=f)
    assert rep['dead_site'] and rep['failure_counts'] == {'dns': 1} and rep['pages_total'] == 0

    tls = requests.exceptions.SSLError('CERTIFICATE_VERIFY_FAILED')
    f2, _ = _fetcher(tmp_path, {'https://tls.de/x': tls, 'https://tls.de/robots.txt': tls})
    assert f2.fetch('https://tls.de/x').error == 'tls'
    to = requests.exceptions.ReadTimeout('read timed out')
    calls = []
    f3, _ = _fetcher(tmp_path, {'https://slow.de/robots.txt': (404, b'', {}), 'https://slow.de/': to}, calls)
    assert f3.fetch('https://slow.de/').error == 'timeout'
    assert calls.count('https://slow.de/') == 2          # retried once


def test_js_only_detected(tmp_path):
    spa = '<html><body><div id="root"></div><script src="a.js"></script><script src="b.js"></script></body></html>'
    routes = {f'{H}/robots.txt': (404, b'', {}), f'{H}/': (200, spa, {'Content-Type': 'text/html'})}
    f, _ = _fetcher(tmp_path, routes)
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L5', 'website': H}, fetcher=f)
    assert rep['js_only'] and not rep['dead_site']


def test_robots_5xx_disallows_and_size_cap(tmp_path):
    f, calls = _fetcher(tmp_path, {'https://r.de/robots.txt': (503, b'', {}), 'https://r.de/': (200, 'x', {})})
    assert f.fetch('https://r.de/').error == 'robots_unavailable'
    assert 'https://r.de/' not in calls
    big = b'%PDF-' + b'0' * 2000
    f2, _ = _fetcher(tmp_path, {'https://b.de/robots.txt': (404, b'', {}),
                                'https://b.de/x.pdf': (200, big, {'Content-Type': 'application/pdf'})})
    assert f2.fetch('https://b.de/x.pdf', max_bytes=1000).error == 'too_large'


def test_fetch_urls_other_domain(tmp_path):
    routes = {'https://news.example.org/robots.txt': (404, b'', {}),
              'https://news.example.org/artikel': (200, PAGE.format(t='Artikel', extra=''), {'Content-Type': 'text/html'}),
              'https://dir.example.net/robots.txt': (200, b'User-agent: *\nDisallow: /\n', {}),
              'https://dir.example.net/firma': (200, 'x', {'Content-Type': 'text/html'})}
    f, calls = _fetcher(tmp_path, routes)
    db = core.connect(tmp_path / 't.sqlite')
    rep = C.fetch_urls(db, {'id': 'L6', 'website': H}, ['https://news.example.org/artikel', 'https://dir.example.net/firma'],
                       fetcher=f)
    assert rep['pages_total'] == 1 and rep['failure_counts'] == {'robots': 1}
    assert 'https://dir.example.net/firma' not in calls
    row = core.rows(db, 'SELECT kind, page_date FROM pages WHERE lead_id=?', ('L6',))
    assert row == [{'kind': 'search', 'page_date': '2024-04'}]


def test_host_throttle_serialises_same_host():
    th = C.HostThrottle(default_delay=0.05)
    active, peak, lock = [0], [0], threading.Lock()

    def hit():
        with th.lock('a.de'):
            th.wait('a.de')
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.01)
            with lock:
                active[0] -= 1
            th.done('a.de')
    ts = [threading.Thread(target=hit) for _ in range(4)]
    t0 = time.monotonic()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert peak[0] == 1 and time.monotonic() - t0 >= 0.15


def test_crawl_many_writes_from_main_thread(tmp_path):
    routes = _routes()
    routes.update({'https://other.de/robots.txt': (404, b'', {}),
                   'https://other.de/': (200, '<body><h1>Other</h1><p><a href="/impressum">Impressum</a></p></body>',
                                         {'Content-Type': 'text/html'}),
                   'https://other.de/impressum': (200, PAGE.format(t='Impressum', extra=''), {'Content-Type': 'text/html'})})
    f, _ = _fetcher(tmp_path, routes)
    db = core.connect(tmp_path / 't.sqlite')
    leads = [{'id': 'A', 'website': H}, {'id': 'B', 'website': 'https://other.de'}, {'id': 'C', 'website': None}]
    reps = C.crawl_many(db, leads, workers=3, fetcher=f)
    by = {r['lead_id']: r for r in reps}
    assert by['A']['found']['impressum'] and by['B']['found']['impressum'] and by['C']['no_website']
    assert db.execute("SELECT COUNT(*) FROM runs WHERE step='crawl'").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(DISTINCT lead_id) FROM pages").fetchone()[0] == 2


# ------------------------------------------------------------------ regressions from the smoke test

@pytest.mark.parametrize('url,text,kind', [
    ('https://a.de/aktuelles/1349-umbau-der-geschaeftsstelle.html', 'Umbau der Geschäftsstelle', 'other'),
    ('https://a.de/bve-aktuell/2026_04/ein-abend-im-quartier/', 'Quartier', 'other'),
    ('https://a.de/karriere/mitarbeiterstimmen', 'Mitarbeiterstimmen', 'other'),
    ('https://a.de/immobilienfinanzierung',
     'Immobilienfinanzierung HASPA Der Kauf einer Immobilie ist ein bedeutender Schritt und Verwaltung', 'other'),
    ('https://a.de/immobilien/hausverwaltung', 'Hausverwaltung', 'services'),
    ('https://a.de/unsere-wohnanlagen', 'Unsere Wohnanlagen', 'ansprechpartner'),
])
def test_classify_news_and_teasers(url, text, kind):
    assert C.classify_link(url, text) == kind


def test_card_h3_name_h4_role_and_source_newlines():
    html = '''<body><div class="teaser"><div class="top"><span>Wohnen Bestand</span></div>
      <div><h3>Roland Muster</h3></div><div><h4>Immobilienberater</h4></div>
      <div class="phone">
         Tel.: +49 40 350802-521   </div><a href="/x">Kontaktanfrage</a></div>
      <div><p><span>Thomas Beispiel</span>
         Instandhaltung
            - Außenanlagen
         <a href="mailto:t@x.de">t@x.de</a> | T: <a href="tel:+494021110063">040 21 11 00-63</a></p></div>
      <a href="#main">Zum Hauptinhalt springen</a></body>'''
    t = _texts(C.html_to_blocks(html))
    assert 'Wohnen Bestand · Roland Muster · Immobilienberater · Tel.: +49 40 350802-521 · Kontaktanfrage' in t
    assert 'Thomas Beispiel Instandhaltung - Außenanlagen t@x.de | T: 040 21 11 00-63' in t   # newlines are just spaces
    assert not any('springen' in x for x in t)


def test_zero_width_chars_removed():
    assert _texts(C.html_to_blocks('<body><p>Haus­verwaltung​ GmbH</p></body>')) == ['Hausverwaltung GmbH']


def test_blocked_home_is_not_dead(tmp_path):
    f, _ = _fetcher(tmp_path, {f'{H}/robots.txt': (404, b'', {}), f'{H}/': (401, b'no', {}),
                               'http://www.hv-test.de/robots.txt': (404, b'', {}), 'http://www.hv-test.de/': (401, b'', {}),
                               'https://hv-test.de/robots.txt': (404, b'', {}), 'https://hv-test.de/': (401, b'', {}),
                               'http://hv-test.de/robots.txt': (404, b'', {}), 'http://hv-test.de/': (401, b'', {})})
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L7', 'website': H}, fetcher=f)
    assert rep['blocked'] and not rep['dead_site']


def test_duplicate_content_and_login_redirect(tmp_path):
    same = PAGE.format(t='Ansprechpartner', extra='<p>Frau X, Tel. 040 1</p>')
    routes = {f'{H}/robots.txt': (404, b'', {}),
              f'{H}/': (200, '<body><a href="/kontakt/ansprechpartner">Ansprechpartner</a>'
                             '<a href="/ueber-uns/ansprechpartner">Ihre Ansprechpartner</a>'
                             '<a href="/mieter/downloads">Downloads</a></body>', {'Content-Type': 'text/html'}),
              f'{H}/kontakt/ansprechpartner': (200, same, {'Content-Type': 'text/html'}),
              f'{H}/ueber-uns/ansprechpartner': (200, same, {'Content-Type': 'text/html'}),
              f'{H}/mieter/downloads': (302, b'', {'Location': f'{H}/login?redir=downloads'}),
              f'{H}/login?redir=downloads': (200, PAGE.format(t='Login', extra=''), {'Content-Type': 'text/html'})}
    f, _ = _fetcher(tmp_path, routes)
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L8', 'website': H}, fetcher=f)
    assert rep['pages'].get('ansprechpartner') == 1
    assert rep['failure_counts'].get('login_redirect') == 1 and 'tenant' not in rep['pages']


def test_multi_column_detection():
    two_col = '\n'.join(['Der Vorstand hat beschlossen, dass      Die Heizkostenabrechnung erfolgt durch'] * 12)
    table = '\n'.join(['Meier      040 123      Altona'] * 12)
    assert C.multi_column(two_col) and not C.multi_column(table)


def _tiny_pdf(text: str) -> bytes:
    stream = f'BT /F1 12 Tf 72 720 Td ({text}) Tj ET'.encode()
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R '
            b'/Resources << /Font << /F1 5 0 R >> >> >>',
            b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream',
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    out, offs = bytearray(b'%PDF-1.4\n'), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b'%d 0 obj\n' % i + o + b'\nendobj\n'
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs) + 1)
    for o in offs:
        out += b'%010d 00000 n \n' % o
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objs) + 1, xref)
    return bytes(out)


@pytest.mark.skipif(not C.shutil.which('pdftotext'), reason='pdftotext not installed')
def test_pdf_page_via_pdftotext(tmp_path):
    pdf = _tiny_pdf('Hausordnung Stand: 05/2023 Ruhezeiten von 22 bis 6 Uhr.')
    routes = {f'{H}/robots.txt': (404, b'', {}),
              f'{H}/files/Hausordnung.pdf': (200, pdf, {'Content-Type': 'application/pdf'})}
    f, _ = _fetcher(tmp_path, routes)
    db = core.connect(tmp_path / 't.sqlite')
    rep = C.fetch_urls(db, {'id': 'L9'}, [f'{H}/files/Hausordnung.pdf'], kind='pdf', fetcher=f)
    assert rep['pages_total'] == 1
    row = core.rows(db, 'SELECT page_date, blocks_json FROM pages WHERE lead_id=?', ('L9',))[0]
    assert row['page_date'] == '2023-05'
    assert json.loads(row['blocks_json'])[0]['text'] == 'Hausordnung Stand: 05/2023 Ruhezeiten von 22 bis 6 Uhr.'


def test_team_grid_three_cards_and_contact_table():
    card = """<div class="col"><div class="card"><img src="{img}.jpg" alt="{name}">
      <div class="name"><strong>{name}</strong></div><div class="role">{role}</div>
      <div>Tel. 040 123 45-0</div><div>Durchwahl {dw}</div>
      <div>E-Mail: <a href="mailto:{mail}">{mail}</a></div></div></div>"""
    people = [('Anna Alpha', 'Objektbetreuerin WEG Altona', '-23', 'a.alpha@hv.de'),
              ('Bernd Beta', 'Hausverwalter Mietverwaltung', '-24', 'b.beta@hv.de'),
              ('Carla Gamma', 'Buchhaltung / Heizkostenabrechnung', '-25', 'c.gamma@hv.de')]
    grid = ''.join(card.format(img=i, name=n, role=r, dw=d, mail=m) for i, (n, r, d, m) in enumerate(people))
    table = """<table><thead><tr><th>Name</th><th>Zuständigkeit</th><th>Telefon</th><th>E-Mail</th></tr></thead>
      <tbody><tr><td>Dirk Delta</td><td>Wohnanlagen Barmbek, Winterhude</td>
      <td><a href="tel:+4940123450">040 12345-0</a><br>Durchwahl -31</td><td><a href="mailto:d@hv.de">d@hv.de</a></td></tr>
      <tr><td>Eva Epsilon</td><td>Eimsbüttel</td><td>040 12345-32</td><td>e@hv.de</td></tr></tbody></table>"""
    t = _texts(C.html_to_blocks(f'<body><h2>Unser Team</h2><div class="row">{grid}</div>{table}</body>'))
    assert t[0] == 'Unser Team'
    for n, r, d, m in people:
        assert f'{n} · {r} · Tel. 040 123 45-0 · Durchwahl {d} · E-Mail: {m}' in t
    assert 'Name | Zuständigkeit | Telefon | E-Mail' in t
    assert 'Dirk Delta | Wohnanlagen Barmbek, Winterhude | 040 12345-0 Durchwahl -31 | d@hv.de' in t
    assert 'Eva Epsilon | Eimsbüttel | 040 12345-32 | e@hv.de' in t
    # no block mixes two people
    for b in t:
        assert sum(n.split()[0] in b for n in ('Anna', 'Bernd', 'Carla', 'Dirk', 'Eva')) <= 1


def test_long_card_kept_whole_up_to_cap():
    bio = ' '.join(['Zuständig für die Wohnanlagen in Altona und Ottensen.'] * 9)   # ~72 words
    html = f'<body><div><h3>Frank Phi</h3><p>{bio}</p><p>Tel. 040 999 88-7</p></div></body>'
    t = _texts(C.html_to_blocks(html))
    assert len(t) == 1 and t[0].startswith('Frank Phi · ') and t[0].endswith(' · Tel. 040 999 88-7')
    assert C.MAX_BLOCK_WORDS < len(t[0].split()) <= C.CARD_MAX_WORDS


def test_url_date_from_path():
    from lead_scraper.crawl import url_date
    assert url_date('https://x.de/wp-content/uploads/2018/11/SUED_BU_2018_04_web.pdf', 2026) == '2018-11'
    assert url_date('https://x.de/files/Mieterzeitung_2025_03.pdf', 2026) == '2025-03'
    assert url_date('https://x.de/kontakt/', 2026) is None
    assert url_date('https://x.de/a/2099/01/x.pdf', 2026) is None


def test_topic_score_picks_kpi_pages():
    sc = lambda u, t='': C.topic_score(u, t, 2026)
    assert sc('https://x.de/karriere/sachbearbeiter-betriebskostenabrechnung')[1] == 'tenant'
    assert sc('https://x.de/karriere/sachbearbeiter-betriebskostenabrechnung')[0] >= 6
    assert sc('https://x.de/jobs')[1] == 'job'
    assert sc('https://x.de/file/mitgliederzeitung-2026.pdf')[1] == 'pdf'
    assert sc('https://x.de/aktuelles/2026/umstellung-funkzaehler/')[0] >= 5
    assert sc('https://x.de/referenzen')[1] == 'services'
    assert sc('https://x.de/aktuelles/2019/ablesung/') == (0, '')          # older than 2 years
    assert sc('https://x.de/immobilienangebote/expose-123') == (0, '')
    assert sc('https://x.de/datenschutz') == (3, 'privacy')               # names processors (Messdienst, ERP)
    assert sc('https://x.de/datenschutz.pdf') == (0, '')
    assert sc('https://x.de/bild.jpg') == (0, '')
    assert sc('https://x.de/ueber-uns') == (3, 'about')                   # skipped later if already fetched


# ------------------------------------------------------------------ headless-browser fallback (fake renderer)

SPA = '<html><body><div id="root"></div><script src="a.js"></script><script src="b.js"></script></body></html>'
SPA_RENDERED = '''<html><body><div id="root"><h1>Hausverwaltung Test</h1>
<p>Wir verwalten 1.200 Wohnungen in Hamburg und Umgebung seit 1990.</p>
<p><a href="/impressum">Impressum</a> <a href="/team">Unser Team</a></p></div></body></html>'''


class FakeRenderer:
    """renderer(url, allow) stand-in: url -> rendered HTML; records every render and allow() answers."""

    def __init__(self, pages, final=None):
        self.pages, self.final, self.calls, self.allow_seen = pages, final or {}, [], {}

    def __call__(self, url, allow):
        self.calls.append(url)
        for probe in (url, f'{H}/intern/x', 'https://cdn.other.com/frame'):
            self.allow_seen[probe] = allow(probe)
        return self.final.get(url, url), 200, self.pages.get(url, SPA)


def test_js_only_page_is_rendered(tmp_path):
    routes = {f'{H}/robots.txt': (200, b'User-agent: *\nDisallow: /intern/\n', {'Content-Type': 'text/plain'}),
              f'{H}/': (200, SPA, {'Content-Type': 'text/html'}),
              f'{H}/impressum': (200, SPA, {'Content-Type': 'text/html'}),
              f'{H}/team': (200, PAGE.format(t='Team', extra=''), {'Content-Type': 'text/html'})}
    rend = FakeRenderer({f'{H}/': SPA_RENDERED,
                         f'{H}/impressum': PAGE.format(t='Impressum', extra='<p>Geschäftsführer: Max Muster</p>')})
    f, calls = _fetcher(tmp_path, routes, renderer=rend)
    db = core.connect(tmp_path / 't.sqlite')
    rep = C.crawl_lead(db, {'id': 'R1', 'website': H}, fetcher=f)
    assert rend.calls == [f'{H}/', f'{H}/impressum']                  # static /team page never rendered
    assert rep['rendered_pages'] == 2 and not rep['js_only']
    assert rep['found']['impressum'] and rep['found']['team']           # links came from the rendered DOM
    # the browser may load only own-site documents that robots.txt allows
    assert rend.allow_seen == {f'{H}/': True, f'{H}/impressum': True, f'{H}/intern/x': False,
                               'https://cdn.other.com/frame': False}
    home = json.loads(core.rows(db, 'SELECT blocks_json FROM pages WHERE url=?', (f'{H}/',))[0]['blocks_json'])
    assert any('1.200 Wohnungen' in b['text'] for b in home)

    # rendered HTML is cached under its own key: a second run neither fetches nor renders again
    rend2 = FakeRenderer({})
    f2, calls2 = _fetcher(tmp_path, routes, renderer=rend2)
    rep2 = C.crawl_lead(db, {'id': 'R1', 'website': H}, fetcher=f2)
    assert rend2.calls == [] and rep2['rendered_pages'] == 2
    assert [c for c in calls2 if not c.endswith('robots.txt')] == []
    assert f2.fetch(f'{H}/').body == SPA.encode()                       # plain cache entry untouched


def test_normal_pages_never_rendered(tmp_path):
    rend = FakeRenderer({})
    f, _ = _fetcher(tmp_path, _routes(), renderer=rend)
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'R2', 'website': 'http://hv-test.de'}, fetcher=f)
    assert rep['pages_total'] > 5 and rend.calls == [] and rep['rendered_pages'] == 0


def test_thin_script_heavy_home_is_rendered():
    thin = ('<html><body><h1>Willkommen bei der Hausverwaltung Muster in Hamburg und Umgebung</h1>'
            '<p>' + 'Wir verwalten Ihre Immobilie zuverlässig und persönlich. ' * 6 + '</p>'
            '<script src="a.js"></script><script src="b.js"></script><script src="c.js"></script></body></html>')
    res = C.FetchResult(url=f'{H}/', final_url=f'{H}/', status=200, content_type='text/html', body=thin.encode())
    home, _ = C.build_page(res, 'home')
    assert not home.js_only and home.needs_render                       # >= 40 words but < 8 blocks
    other, _ = C.build_page(res, 'kontakt')
    assert not other.needs_render                                       # the thin-page rule is for home only


def test_render_respects_robots_and_off_site(tmp_path):
    routes = {f'{H}/robots.txt': (200, b'User-agent: *\nDisallow: /intern/\n', {'Content-Type': 'text/plain'}),
              f'{H}/intern/x': (200, SPA, {'Content-Type': 'text/html'})}
    rend = FakeRenderer({}, final={f'{H}/app': 'https://evil.example.com/'})
    f, _ = _fetcher(tmp_path, routes, renderer=rend)
    assert f.render(f'{H}/intern/x').error == 'robots' and rend.calls == []     # disallowed: never rendered
    # a js-only page (e.g. from an older plain cache entry) is not rendered once robots disallows it
    res = C.FetchResult(url=f'{H}/intern/x', final_url=f'{H}/intern/x', status=200, content_type='text/html',
                        body=SPA.encode())
    page, _ = C.build_page_render(f, res, 'team')
    assert page.js_only and not page.rendered and rend.calls == []
    # fetch_urls takes the same path and never reaches the browser for a disallowed URL
    rep = C.fetch_urls(core.connect(tmp_path / 't.sqlite'), {'id': 'R3'}, [f'{H}/intern/x'], fetcher=f)
    assert rep['failure_counts'] == {'robots': 1} and rend.calls == []
    # a render that ends on another site is discarded
    assert f.render(f'{H}/app').error == 'off_site' and rend.calls == [f'{H}/app']


def test_render_throttled_per_host(tmp_path):
    routes = {f'{H}/robots.txt': (404, b'', {})}
    active, peak, lock = [0], [0], threading.Lock()

    def slow(url, allow):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return url, 200, SPA_RENDERED

    f, _ = _fetcher(tmp_path, routes, renderer=slow)
    f.throttle.default_delay = 0.05
    ts = [threading.Thread(target=f.render, args=(f'{H}/p{i}',)) for i in range(3)]
    t0 = time.monotonic()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert peak[0] == 1 and time.monotonic() - t0 >= 0.1


def test_browser_off_and_render_errors(tmp_path, monkeypatch):
    routes = {f'{H}/robots.txt': (404, b'', {})}
    monkeypatch.setenv('LS_BROWSER', '0')
    rend = FakeRenderer({})
    f = C.Fetcher(cache_dir=tmp_path / 'http', session_factory=lambda: FakeSession(routes, []), delay=0,
                  renderer=rend)
    assert not f.browser and f.render(f'{H}/').error == 'browser_off' and rend.calls == []

    def boom(url, allow):
        raise RuntimeError('Timeout 15000ms exceeded')
    f2, _ = _fetcher(tmp_path, routes, renderer=boom)
    assert f2.render(f'{H}/x').error == 'render_timeout'
    res = C.FetchResult(url=f'{H}/x', final_url=f'{H}/x', status=200, content_type='text/html', body=SPA.encode())
    page, err = C.build_page_render(f2, res, 'home')
    assert page.js_only and not page.rendered and err is None          # failed render keeps the plain page

    def gone(url, allow):
        raise C.BrowserUnavailable('playwright unavailable')
    f3, _ = _fetcher(tmp_path, routes, renderer=gone)
    assert f3.render(f'{H}/y').error == 'no_browser'


def test_missing_playwright_disables_fallback(monkeypatch):
    monkeypatch.setattr(C, '_default_renderer', None)
    monkeypatch.setattr(C.importlib.util, 'find_spec', lambda name: None)
    assert C.default_renderer() is None
    C.close_browser()                                                   # no browser: nothing to do


def test_control_chars_do_not_break_html_parsing():
    html = '<html><body><main><p>Ablese­termin\x01 im Januar\x0b fuer alle Mieter der Genossenschaft.</p></main></body></html>'
    blocks = C.html_to_blocks(html)
    assert any('Ablesetermin im Januar' in b['text'] for b in blocks)


def test_pdf_columns_decided_per_page(monkeypatch):
    two = '\n'.join(['Die Genossenschaft verwaltet Wohnungen     Für zusätzliche Transparenz sorgt die App'] * 12)
    one = '\n'.join(['Eine lange Zeile ohne zweite Spalte, nur Fließtext für den Bericht.'] * 12)
    assert C.multi_column(two) and not C.multi_column(one)
    assert not C.multi_column('\n'.join([one] * 3 + [two]))   # whole-document ratio stays below 0.3


# ---------------------------------------------------------------- page dates (7 Dec 2026)
def _html_page(kind, head='', body='<p>Text</p>'):
    html = f'<html><head>{head}</head><body>{body}</body></html>'
    res = C.FetchResult(url='https://m.de/x', final_url='https://m.de/x', status=200, content_type='text/html',
                        body=html.encode())
    return C.build_page(res, kind)[0]


def test_meta_and_jsonld_dates_latest_wins_for_dated_content():
    head = ('<meta property="article:published_time" content="2018-03-01T10:00:00+01:00">'
            '<script type="application/ld+json">{"dateModified":"2019-05-02T08:00:00"}</script>')
    assert _html_page('news', head).page_date == '2019-05-02'
    assert _html_page('job', head).page_date == '2019-05-02'


def test_static_pages_cms_date_marked_static_printed_stand_wins():
    head = '<meta property="article:modified_time" content="2017-05-16T10:00:00">'
    pg = _html_page('services', head)
    assert (pg.page_date, pg.page_date_source) == ('2017-05-16', 'cms_static')      # verify, not historical
    pg = _html_page('services', head, '<p>Stand: 03/2019</p>')
    assert (pg.page_date, pg.page_date_source) == ('2019-03', 'printed')
    assert _html_page('news', head).page_date_source == 'cms'


def test_letter_date_in_tenant_notice():
    body = '<p>Köln, den 12.03.2026</p><p>Sehr geehrte Mieter, der Ableser kommt am 20.03.2026.</p>'
    assert _html_page('tenant', body=body).page_date == '2026-03-12'
    assert C.letter_date('Hamburg, 01.02.2019 · Bremen, 05.06.2020') == '2020-06-05'
    assert C.letter_date('Preis 12.03.2026') is None


def test_best_page_date_prefers_printed_date():
    assert C.best_page_date('2020-01', '2024-05-01', None) == '2020-01'
    assert C.best_page_date(None, '2021-01-01', '2024-05-01') == '2024-05-01'
    assert C.best_page_date(None) is None


def test_unfetched_links_stored_and_filtered(tmp_path):
    import json
    from lead_scraper import core, crawl
    db = core.connect(tmp_path / 't.sqlite')
    crawl.store_links(db, 'L1', [{'url': 'https://m.de/a', 'kind': 'news', 'text': 'A'},
                                 {'url': 'https://m.de/b', 'kind': 'tenant', 'text': 'B'}])
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               ('p', 'L1', 'https://www.m.de/a/', 'news', json.dumps([])))
    db.commit()
    assert [l['url'] for l in crawl.unfetched_links(db, 'L1')] == ['https://m.de/b']     # /a is a page now


# ------------------------------------------------------------------ M6 / M7
def _home_routes(status_or_exc):
    r = {}
    for h in ('https://hv-test.de', 'http://hv-test.de', 'https://www.hv-test.de', 'http://www.hv-test.de'):
        r[f'{h}/robots.txt'] = (404, b'', {})
        r[f'{h}/'] = status_or_exc
    return r


@pytest.mark.parametrize('resp,dead', [
    ((404, b'x', {}), True), ((410, b'x', {}), True),
    ((403, b'x', {}), False), ((429, b'x', {}), False), ((503, b'x', {}), False),
])
def test_dead_only_for_404_410_dns(tmp_path, resp, dead):
    f, _ = _fetcher(tmp_path, _home_routes(resp))
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L', 'website': H}, fetcher=f)
    assert rep['dead_site'] is dead and rep['unreachable'] is (not dead)


def test_timeout_and_connection_errors_are_unreachable(tmp_path):
    import requests
    for exc in (requests.exceptions.ReadTimeout('t'), requests.exceptions.ConnectionError('refused')):
        f, _ = _fetcher(tmp_path / type(exc).__name__, _home_routes(exc))
        rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L', 'website': H}, fetcher=f)
        assert not rep['dead_site'] and rep['unreachable']


def test_parked_domain_is_dead(tmp_path):
    body = '<html><head><title>x</title></head><body><h1>This domain is for sale</h1><p>Buy this domain now</p></body></html>'
    f, _ = _fetcher(tmp_path, _home_routes((200, body, {'Content-Type': 'text/html'})))
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L', 'website': H}, fetcher=f)
    assert rep['dead_site'] and rep['parked'] and rep['pages_total'] == 0


def test_robots_blocked_is_not_dead(tmp_path):
    r = _home_routes((200, b'x', {}))
    for h in ('https://hv-test.de', 'http://hv-test.de', 'https://www.hv-test.de', 'http://www.hv-test.de'):
        r[f'{h}/robots.txt'] = (200, b'User-agent: *\nDisallow: /\n', {'Content-Type': 'text/plain'})
    f, _ = _fetcher(tmp_path, r)
    rep = C.crawl_lead(core.connect(tmp_path / 't.sqlite'), {'id': 'L', 'website': H}, fetcher=f)
    assert rep['blocked'] and not rep['dead_site'] and rep['unreachable']


def test_crawl_many_drops_pages_after_each_group(tmp_path):
    import gc
    import weakref
    routes = _routes()
    f, _ = _fetcher(tmp_path, routes)
    refs = []
    orig = C.crawl_lead_pages

    def spy(ld, **kw):
        pages, rep = orig(ld, **kw)
        refs.extend(weakref.ref(p) for p in pages)
        return pages, rep
    leads = [{'id': f'L{i}', 'website': H} for i in range(1)] + [{'id': f'M{i}', 'website': None} for i in range(30)]
    import unittest.mock as m
    with m.patch.object(C, 'crawl_lead_pages', spy):
        db = core.connect(tmp_path / 't.sqlite')
        reps = C.crawl_many(db, leads, workers=2, fetcher=f)
    gc.collect()
    assert len(reps) == 31 and refs and all(r() is None for r in refs)
    assert all('unfetched_links' not in r for r in reps)


# ------------------------------------------------------------------ M7 connection check on demand

class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _monitor(clock, state, **kw):
    """state['up'] switches the probe endpoints; probe calls are counted in state['probes']."""
    def probe(url):
        state['probes'] = state.get('probes', 0) + 1
        if not state['up']:
            raise OSError('down')
        return (204, '') if 'generate_204' in url else (200, 'Microsoft Connect Test') if 'connecttest' in url else (200, '')
    return C.NetMonitor(probe=probe, clock=clock, sleep=lambda s: (clock.sleep(s), state.get('on_sleep', lambda: None)()),
                        urls=list(C.DEFAULT_NET_CHECK_URLS), **kw)


def _net_fetcher(tmp_path, routes, net):
    return C.Fetcher(cache_dir=tmp_path / 'http', session_factory=lambda: FakeSession(routes, []), delay=0,
                     browser=False, net=net)


def test_net_expectations_and_env(monkeypatch):
    assert C._net_expect('http://connectivitycheck.gstatic.com/generate_204', 204, '')
    assert not C._net_expect('http://connectivitycheck.gstatic.com/generate_204', 200, '')
    assert C._net_expect('http://www.msftconnecttest.com/connecttest.txt', 200, 'Microsoft Connect Test')
    assert not C._net_expect('http://www.msftconnecttest.com/connecttest.txt', 200, 'portal')
    assert C._net_expect('https://1.1.1.1/', 301, '') and not C._net_expect('https://1.1.1.1/', 503, '')
    monkeypatch.setenv('LS_NET_CHECK_URLS', 'https://a.test/, https://b.test/')
    assert C.net_check_urls() == ['https://a.test/', 'https://b.test/']
    monkeypatch.delenv('LS_NET_CHECK_URLS')
    assert len(C.net_check_urls()) == 3


def test_online_check_cached_60s_and_one_endpoint_enough():
    clock, st = FakeClock(), {'up': True}
    n = _monitor(clock, st)
    assert n.ensure_online() == 'online' and st['probes'] == 1
    assert n.ensure_online() == 'online' and st['probes'] == 1       # cached
    clock.t += 61
    assert n.ensure_online() == 'online' and st['probes'] == 2


def test_dns_error_is_confirmed_before_dead_and_no_start_check(tmp_path):
    import requests
    clock, st = FakeClock(), {'up': True}
    n = _monitor(clock, st)
    routes = {u: requests.exceptions.ConnectionError('Name or service not known')
              for h in ('https://hv-test.de', 'http://hv-test.de', 'https://www.hv-test.de', 'http://www.hv-test.de')
              for u in (h + '/', h + '/robots.txt')}
    f = _net_fetcher(tmp_path, routes, n)
    db = core.connect(tmp_path / 't.sqlite')
    rep = C.crawl_many(db, [{'id': 'A', 'website': H}], fetcher=f)
    assert rep[0]['dead_site'] and st['probes'] == 1          # one check (cached), none at the start


def test_offline_pauses_then_requeues_not_dead(tmp_path):
    import requests
    clock, st = FakeClock(), {'up': False}
    st['on_sleep'] = lambda: st.update(up=clock.t >= 180)      # back after 3 minutes
    n = _monitor(clock, st)
    routes = _routes()
    down = requests.exceptions.ConnectionError('Name or service not known')
    real = dict(routes)
    state = {'broken': True}

    class Sess(FakeSession):
        def get(self, url, **kw):
            if state['broken'] and not st['up']:
                raise down
            return super().get(url, **kw)
    f = C.Fetcher(cache_dir=tmp_path / 'http', session_factory=lambda: Sess(real, []), delay=0, browser=False, net=n)
    db = core.connect(tmp_path / 't.sqlite')
    reps = C.crawl_many(db, [{'id': 'A', 'website': H}], fetcher=f)
    assert not reps[0]['dead_site'] and reps[0]['found']['impressum'] and clock.t >= 180
    assert n.offline_events == 1


def test_failure_streak_triggers_check_and_resumes(tmp_path):
    import requests
    clock, st = FakeClock(), {'up': True}
    n = _monitor(clock, st)
    down = requests.exceptions.ConnectionError('refused')

    class Sess(FakeSession):
        def get(self, url, **kw):
            if 'bad' in url:
                raise down
            return super().get(url, **kw)
    f = C.Fetcher(cache_dir=tmp_path / 'http', session_factory=lambda: Sess({}, []), delay=0, browser=False, net=n)
    import unittest.mock as m
    with m.patch.object(C.time, 'sleep', lambda s: None):
        for i in range(C.NET_STREAK - 1):
            f._raw_get(f'https://bad{i}.test/', 1000)
        assert st.get('probes', 0) == 0                        # 9 failures: no check yet
        f._raw_get('https://bad99.test/', 1000)
    assert st['probes'] == 1                                   # 10th triggers one check, connection fine


def test_streak_window_over_half_of_40():
    clock, st = FakeClock(), {'up': True}
    n = _monitor(clock, st)
    tripped = False
    for i in range(40):
        tripped = n.record(i % 3 == 2) or tripped          # 2 of 3 fail, never 10 in a row
    assert tripped


def test_offline_too_long_stops_cleanly(tmp_path):
    import requests
    clock, st = FakeClock(), {'up': False}
    n = _monitor(clock, st, max_min=30)
    down = requests.exceptions.ConnectionError('Name or service not known')

    class Sess(FakeSession):
        def get(self, url, **kw):
            raise down
    f = C.Fetcher(cache_dir=tmp_path / 'http', session_factory=lambda: Sess({}, []), delay=0, browser=False, net=n)
    db = core.connect(tmp_path / 't.sqlite')
    with pytest.raises(C.OfflineTimeout, match='resume'):
        C.crawl_many(db, [{'id': 'A', 'website': H}, {'id': 'B', 'website': 'https://other-test.de'}], workers=2, fetcher=f)
    assert 30 * 60 <= clock.t <= 32 * 60
    assert db.execute('SELECT COUNT(*) FROM pages').fetchone()[0] == 0


# ------------------------------------------------------------------ storage: gzip cache, PDF drop, size cap

def test_cache_written_gzipped_and_plain_still_read(tmp_path):
    import gzip
    f, calls = _fetcher(tmp_path, _routes())
    r = f.fetch(f'{H}/impressum')
    h = core.digest(C.normalize_url(f'{H}/impressum'))
    assert (tmp_path / 'http' / f'{h}.gz').exists() and not (tmp_path / 'http' / h).exists()
    assert gzip.decompress((tmp_path / 'http' / f'{h}.gz').read_bytes()) == r.body
    n = len(calls)
    assert f.fetch(f'{H}/impressum').body == r.body and len(calls) == n       # served from the .gz
    # an old plain file is read as before
    (tmp_path / 'http' / f'{h}.gz').unlink()
    (tmp_path / 'http' / h).write_bytes(b'<html>old plain</html>')
    assert f.fetch(f'{H}/impressum').body == b'<html>old plain</html>'


def test_compress_cache_in_place_and_report(tmp_path):
    f, _ = _fetcher(tmp_path, _routes())
    r = f.fetch(f'{H}/impressum')
    d = tmp_path / 'http'
    h = core.digest(C.normalize_url(f'{H}/impressum'))
    (d / f'{h}.gz').unlink()
    (d / h).write_bytes(r.body * 50)                       # plain, compressible
    rep = C.compress_cache(d)
    assert rep['files'] == 1 and rep['after_mb'] <= rep['before_mb'] and not (d / h).exists() and (d / f'{h}.gz').exists()
    assert f.fetch(f'{H}/impressum').body == r.body * 50
    assert C.compress_cache(d)['files'] == 0               # idempotent


def test_pdf_original_deleted_after_blocks_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'pdf_to_text', lambda body: ('Ein Absatz mit genug Text ueber 500 Einheiten.\n\nNoch einer.', 'pdftotext'))
    routes = {f'{H}/files/a.pdf': (200, b'%PDF-1.4 fake', {'Content-Type': 'application/pdf'})}
    f, calls = _fetcher(tmp_path, routes)
    db = core.connect(tmp_path / 't.sqlite')
    out = C.fetch_urls(db, {'id': 'L'}, [f'{H}/files/a.pdf'], fetcher=f)
    assert db.execute("SELECT COUNT(*) FROM pages WHERE url LIKE '%a.pdf'").fetchone()[0] == 1
    assert not [p for p in (tmp_path / 'http').glob(f'{core.digest(C.normalize_url(f"{H}/files/a.pdf"))}*')]
    f.fetch(f'{H}/files/a.pdf')                            # a later re-read refetches
    assert calls.count(f'{H}/files/a.pdf') == 2


def test_prune_cache_size_oldest_first_http_only(tmp_path):
    import os
    d = tmp_path / 'cache' / 'http'
    d.mkdir(parents=True)
    other = tmp_path / 'cache' / 'search'
    other.mkdir()
    (other / 's.json').write_bytes(b'x' * 3000)
    for i in range(5):
        (d / f'h{i}.gz').write_bytes(b'x' * 1000)
        (d / f'h{i}.json').write_text('{}')
        os.utime(d / f'h{i}.gz', (1000 + i, 1000 + i))
        os.utime(d / f'h{i}.json', (1000 + i, 1000 + i))
    cap_gb = 2500 / 1e9
    rep = C.prune_cache_size(d, cap_gb)
    left = sorted(p.name for p in d.iterdir())
    assert rep['deleted_entries'] == 3 and left == ['h3.gz', 'h3.json', 'h4.gz', 'h4.json']
    assert not (d / 'h0.gz').exists() and (d / 'h4.gz').exists() and (other / 's.json').exists()


def test_crawl_many_prunes_http_cache_to_cap(tmp_path, monkeypatch):
    monkeypatch.setenv('LS_CACHE_MAX_GB', '0.000001')      # 1 kB
    f, _ = _fetcher(tmp_path, _routes())
    C.crawl_many(core.connect(tmp_path / 't.sqlite'), [{'id': 'A', 'website': H}], fetcher=f)
    assert sum(p.stat().st_size for p in (tmp_path / 'http').iterdir()) <= 1000 + 2000


# ------------------------------------------------------------------ M9 no default city, cache CLI

def test_batch_scoped_steps_require_batch(capsys):
    from lead_scraper import pipeline, classify
    for step in ('classify', 'qualify', 'deep', 'score', 'export', 'report', 'merge'):
        with pytest.raises(SystemExit) as e:
            pipeline.main([step])
        assert e.value.code == 2
        assert '--batch is required' in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        classify.main([])
    assert e.value.code == 2


def test_pipeline_cache_compress_and_prune_size(tmp_path, monkeypatch, capsys):
    from lead_scraper import pipeline
    d = tmp_path / 'cache' / 'http'
    d.mkdir(parents=True)
    (d / 'abc').write_bytes(b'hello ' * 1000)
    monkeypatch.setattr(C, 'CACHE_DIR', d)
    monkeypatch.setattr(core, 'DATA', tmp_path)
    monkeypatch.setattr(core, 'connect', lambda *a, **k: core.sqlite3.connect(':memory:'))
    assert pipeline.main(['cache', '--compress', '--prune-size']) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['compress']['files'] == 1 and (d / 'abc.gz').exists() and not (d / 'abc').exists()
    assert out['prune_size']['deleted_entries'] == 0


def test_html_to_blocks_control_characters():
    html = ('<html><body><p>Hallo\x03 Welt Beispiel</p><script>x=1</script>Rest\x03text hier'
            '<!-- c -->mehr\x0b Text</body></html>')
    blocks = C.html_to_blocks(html)
    assert blocks and all('\x03' not in b['text'] for b in blocks)
    assert C.html_to_blocks(html.encode('utf-8'))
