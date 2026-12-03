"""Offline tests for lead_scraper.reviews (mocked Places HTTP and OpenAI)."""
import json
from types import SimpleNamespace

import pytest

from lead_scraper import core, reviews


def review(text, when='2026-05-01T10:00:00Z', rating=1, author='Erika Mustermann'):
    return {'name': 'places/P1/reviews/R1', 'rating': rating, 'publishTime': when,
            'relativePublishTimeDescription': 'vor 3 Monaten',
            'text': {'text': text, 'languageCode': 'de'}, 'originalText': {'text': text, 'languageCode': 'de'},
            'authorAttribution': {'displayName': author, 'uri': 'https://maps.google.com/u/1',
                                  'photoUri': 'https://lh3.googleusercontent.com/a'}}


def place(addr='Musterstraße 1, 20095 Hamburg, Deutschland', web='https://www.muster-hv.de/', revs=None, pid='P1'):
    return {'id': pid, 'displayName': {'text': 'Muster HV', 'languageCode': 'de'}, 'formattedAddress': addr,
            'websiteUri': web, 'rating': 2.5, 'userRatingCount': 40, 'reviews': revs or []}


class FakeHTTP:
    def __init__(self, payload, status=200):
        self.payload, self.status, self.calls = payload, status, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({'url': url, 'json': json, 'headers': headers})
        return SimpleNamespace(status_code=self.status, json=lambda: __import__('copy').deepcopy(self.payload))


class FakeOpenAI:
    def __init__(self, labels):
        self.labels, self.calls = labels, []
        self.responses = self

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(output_text=json.dumps({'reviews': self.labels}),
                               usage=SimpleNamespace(input_tokens=300, output_tokens=40))


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(reviews, 'PLACES_CACHE', tmp_path / 'places')
    monkeypatch.setattr(reviews, 'THEMES_CACHE', tmp_path / 'places' / 'themes')
    d = core.connect(tmp_path / 't.sqlite')
    d.execute("INSERT INTO leads(id,name,street,postcode,city,website,source_ids) VALUES "
              "('L1','Muster Hausverwaltung GmbH','Musterstr. 1','20095','Hamburg','muster-hv.de','[]'),"
              "('L2','Zweite Verwaltung KG','Hauptstraße 9','22041','Hamburg',NULL,NULL),"
              "('L3','Dritte HV','Elbchaussee 3','22763','Hamburg',NULL,NULL)")
    d.commit()
    yield d
    d.close()


def leads(db, *ids):
    return core.rows(db, f"SELECT * FROM leads WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids)


# ---------------------------------------------------------------- pure helpers
def test_keyword_filter():
    assert reviews.is_metering('Die Heizkostenabrechnung kam erst nach 2 Jahren')
    assert reviews.is_metering('Der Ableser kam ohne Ankündigung')
    assert reviews.is_metering('Zählerstand wurde nur geschätzt')
    assert reviews.is_metering('Wir sind bei ISTA, alles langsam')
    assert reviews.is_metering('hohe Nachzahlung')
    assert not reviews.is_metering('Sehr freundliche Mitarbeiter, schnelle Reparatur')
    assert not reviews.is_metering('Meine Einschätzung: top')          # Einschätzung is not Schätzung
    assert not reviews.is_metering('Der Erzähler im Treppenhaus')       # Erzähler is not Zähler
    assert not reviews.is_metering('Pistazien und Kalorien')            # brand names need word boundaries


def test_street_key_and_match():
    assert reviews.street_key('Mönckebergstr. 7a') == reviews.street_key('Mönckebergstraße 7') == 'moenckebergstrasse'
    assert reviews.street_key('Hamburger Str. 5') == 'hamburgerstrasse'
    lead = {'postcode': '20095', 'street': 'Musterstr. 1', 'website': None}
    p, how = reviews.match_place(lead, [place(addr='Andere Straße 2, 20095 Hamburg'), place()])
    assert how == 'postcode+street' and p['formattedAddress'].startswith('Musterstraße')
    # same street, different postcode -> no match
    assert reviews.match_place(lead, [place(addr='Musterstraße 1, 22041 Hamburg', web=None)])[0] is None
    # website domain agrees even though the address differs
    p, how = reviews.match_place({'postcode': '1', 'street': 'x', 'website': 'http://muster-hv.de'},
                                 [place(addr='Neue Str. 1, 20099 Hamburg')])
    assert how == 'website'
    # a social-media "website" never matches by domain
    assert reviews.match_place({'website': 'facebook.com/x'}, [place(web='https://facebook.com/x')])[0] is None


def test_strip_names():
    d = {'places': [place(revs=[review('x')])]}
    reviews.strip_names(d)
    assert 'authorAttribution' not in d['places'][0]['reviews'][0]
    assert 'Mustermann' not in json.dumps(d)


def test_excerpt_is_short_and_centred():
    t = ('Erster Satz ohne Bezug. ' + 'wort ' * 60 + 'Heizkostenabrechnung kam spät ' + 'wort ' * 60 + '. Ende.')
    e = reviews.excerpt(t)
    assert 'Heizkostenabrechnung' in e and len(e.split()) <= 42


# ---------------------------------------------------------------- fetch_reviews end-to-end (mocked)
def test_dry_run_counts_only(db):
    http = FakeHTTP({'places': []})
    rep = reviews.fetch_reviews(db, leads(db, 'L1', 'L2', 'L3'), 2, dry_run=True, session=http, api_key='k')
    assert rep['would_send'] == 2 and rep['over_cap'] == 1 and http.calls == []
    assert core.rows(db, 'SELECT * FROM facts') == []


def test_request_cap_enforced(db, tmp_path):
    http = FakeHTTP({'places': [place(revs=[review('nett')])]})
    rep = reviews.fetch_reviews(db, leads(db, 'L1', 'L2', 'L3'), 1, session=http, api_key='k', client=FakeOpenAI([]))
    assert len(http.calls) == 1 and rep['requests_sent'] == 1 and rep['skipped_cap'] == 2
    c = http.calls[0]
    assert c['url'] == reviews.PLACES_URL
    assert c['headers']['X-Goog-FieldMask'] == ('places.id,places.displayName,places.formattedAddress,'
                                                'places.websiteUri,places.rating,places.userRatingCount,places.reviews')
    assert c['json']['textQuery'] == 'Muster Hausverwaltung GmbH, Musterstr. 1, Hamburg'
    assert c['json']['languageCode'] == 'de' and c['json']['regionCode'] == 'DE'
    # second run: L1 comes from cache, cap 0 still sends nothing
    http2 = FakeHTTP({'places': []})
    rep2 = reviews.fetch_reviews(db, leads(db, 'L1'), 0, session=http2, api_key='k', client=FakeOpenAI([]))
    assert http2.calls == [] and rep2['cached'] == 1


def test_full_flow_stores_fact_without_names(db, tmp_path):
    revs = [review('Die Heizkostenabrechnung kommt jedes Jahr zu spät und dann hohe Nachzahlung.',
                   when='2026-03-02T08:00:00Z', author='Hans Geheim'),
            review('Ableser kam nicht zum Ablesetermin, Verbrauch wurde geschätzt.', when='2026-06-10T08:00:00Z',
                   author='Petra Privat'),
            review('Meine Einschätzung: freundlich.', author='Otto Normal', rating=5),
            review('Die Nebenkosten sind halt hoch, ansonsten ok', author='Anna Anonym', rating=4)]
    http = FakeHTTP({'places': [place(addr='Woanders 1, 20000 Hamburg', web=None, pid='WRONG'),
                                place(revs=revs)]})
    oa = FakeOpenAI([{'idx': 0, 'metering': True, 'complaint': True, 'themes': ['late_bill', 'back_payment']},
                     {'idx': 1, 'metering': True, 'complaint': True, 'themes': ['missed_appointment', 'estimated_reading']},
                     {'idx': 2, 'metering': True, 'complaint': False, 'themes': []}])
    rep = reviews.fetch_reviews(db, leads(db, 'L1'), 1, session=http, api_key='k', client=oa)
    assert rep['matched'] == 1 and rep['with_reviews'] == 1 and rep['with_metering_reviews'] == 1
    assert rep['keyword_hits'] == 3 and rep['reviews_read'] == 4
    assert rep['themes'] == {'back_payment': 1, 'estimated_reading': 1, 'late_bill': 1, 'missed_appointment': 1}
    f = core.rows(db, 'SELECT * FROM facts WHERE lead_id=?', ('L1',))
    assert len(f) == 1
    f = f[0]
    v = json.loads(f['value_json'])
    assert v == {'reviews_read': 4, 'metering_reviews': 2,
                 'themes': ['back_payment', 'estimated_reading', 'late_bill', 'missed_appointment'],
                 'latest': '2026-06-10', 'older_complaints': 0}
    assert f['kpi'] == 9 and f['status'] == 'found' and f['pass'] == 'review'
    assert f['url'] == 'https://www.google.com/maps/place/?q=place_id:P1'
    assert 'Ableser' in f['quote'] and f['evidence_date'] == '2026-06-10'
    assert json.loads(core.rows(db, "SELECT source_ids FROM leads WHERE id='L1'")[0]['source_ids']) == \
        [{'source': 'google_places', 'id': 'P1'}]
    # no reviewer names anywhere: DB dump and cache files
    dump = '\n'.join(db.iterdump())
    names = ['Hans Geheim', 'Petra Privat', 'Otto Normal', 'Anna Anonym']
    assert not any(n in dump for n in names)
    for p in (tmp_path / 'places').rglob('*.json'):
        txt = p.read_text()
        assert not any(n in txt for n in names) and 'authorAttribution' not in txt
    # the theme call never saw names either, and got only keyword hits
    sent = oa.calls[0]['input']
    assert not any(n in sent for n in names) and 'Einschätzung' not in sent and oa.calls[0]['model'] == reviews.CLASSIFY_MODEL
    # re-run is idempotent and free (places + themes cached)
    oa2 = FakeOpenAI([])
    reviews.fetch_reviews(db, leads(db, 'L1'), 0, session=FakeHTTP({}), api_key='k', client=oa2)
    assert oa2.calls == [] and len(core.rows(db, 'SELECT * FROM facts')) == 1


def test_not_published_when_no_metering_reviews(db):
    http = FakeHTTP({'places': [place(addr='Hauptstraße 9, 22041 Hamburg', revs=[review('Alles super!', rating=5)])]})
    oa = FakeOpenAI([])
    rep = reviews.fetch_reviews(db, leads(db, 'L2'), 1, session=http, api_key='k', client=oa)
    assert oa.calls == [] and rep['with_metering_reviews'] == 0
    f = core.rows(db, 'SELECT * FROM facts')[0]
    assert f['status'] == 'not_published' and f['quote'] is None
    assert json.loads(f['value_json'])['reviews_read'] == 1


def test_unmatched_place_stores_nothing(db):
    http = FakeHTTP({'places': [place(addr='Irgendwo 5, 80331 München', web='https://fremd.de')]})
    rep = reviews.fetch_reviews(db, leads(db, 'L3'), 1, session=http, api_key='k', client=FakeOpenAI([]))
    assert rep['unmatched'] == 1 and core.rows(db, 'SELECT * FROM facts') == []


def test_http_error_not_cached(db, tmp_path):
    http = FakeHTTP({'error': {'message': 'API key not valid'}}, status=400)
    rep = reviews.fetch_reviews(db, leads(db, 'L1'), 1, session=http, api_key='k', client=FakeOpenAI([]))
    assert rep['errors'][0]['status'] == 400 and not list((tmp_path / 'places').glob('*.json'))


def test_only_recent_complaints_count():
    from datetime import date
    old = review('Heizkostenabrechnung kam zu spät', when='2023-01-10T08:00:00Z')
    new = review('Abrechnung falsch und unverständlich', when='2026-09-01T08:00:00Z')
    assert reviews.is_recent(new, date(2026, 12, 3)) and not reviews.is_recent(old, date(2026, 12, 3))
    assert not reviews.is_recent({'publishTime': None}, date(2026, 12, 3))
