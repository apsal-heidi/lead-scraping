"""Sister rule (21 Dec 2026): the linked sister of a broker is a likely manager only with evidence."""
import json

import pytest

from lead_scraper import pipeline, score
from test_score import Fx

BO = {'lead_id': 'B1', 'name': 'Alpha Makler', 'city': 'Hamburg', 'evidence': 'x'}


@pytest.fixture
def fx(tmp_path):
    return Fx(tmp_path / 's.sqlite')


def sister(fx, lid='S1', url=None, source=None, link=True, name='Beta Objekt GmbH', **kw):
    kw.setdefault('batch', 'hamburg')
    bo = dict(BO, url=url)
    if source:
        bo['source'] = source
    if not url and not source:
        bo['evidence'] = 'gleiche Adresse Weg 1, 22765'
    fx.lead(lid, name=name, research_status='qualify_done', broker_link=json.dumps({'broker_of': bo}) if link else None, **kw)
    return lid


def blocks(fx, lid, kind, text, pid='p1'):
    fx.page(pid, lead=lid, kind=kind)
    fx.db.execute('UPDATE pages SET blocks_json=? WHERE id=?', (json.dumps([{'id': 'b0', 'text': text}]), pid))


def test_own_site_sister_is_likely(fx):
    sister(fx, url='https://alpha.example/impressum')
    an = fx.an('S1')
    assert an['sister_codes'] == ['own_site'] and an['tier'] == 'C' and an['tier_d'] is None
    sister(fx, 'S2', source='own_site')
    assert fx.an('S2')['tier'] == 'C'


def test_match_with_term_on_own_page(fx):
    sister(fx)
    blocks(fx, 'S1', 'services', 'Wir bieten WEG-Verwaltung und Mietverwaltung für Eigentümer in Hamburg.')
    an = fx.an('S1')
    assert an['sister_codes'] == ['own_term'] and an['tier'] == 'C'


def test_match_with_building_manager_contact(fx):
    sister(fx)
    fx.contact('Anna Test', 'building_manager', lead='S1')
    an = fx.an('S1')
    assert 'building_manager' in an['sister_codes'] and an['tier'] == 'C'


def test_match_only_stays_non_manager(fx):
    sister(fx)
    an = fx.an('S1')
    assert an['sister_codes'] == [] and an['tier'] == 'D' and an['tier_d'] == 'non_manager'


@pytest.mark.parametrize('text', ['Bei Hausverwaltung empfehlen wir unsere Partner, Kooperation mit Dritten.',
                                  'Kontaktieren Sie Ihre Hausverwaltung bei Fragen.',
                                  'Unser Schwesterunternehmen übernimmt die Hausverwaltung.'])
def test_boilerplate_referral_only_not_likely(fx, text):
    sister(fx)
    blocks(fx, 'S1', 'about', text)
    assert fx.an('S1')['tier_d'] == 'non_manager'


@pytest.mark.parametrize('kind', ['impressum', 'privacy', 'news', 'job'])
def test_term_on_non_own_pages_not_likely(fx, kind):
    sister(fx)
    blocks(fx, 'S1', kind, 'Wir bieten WEG-Verwaltung und Mietverwaltung an.')
    assert fx.an('S1')['tier_d'] == 'non_manager'


def test_no_link_unchanged(fx):
    sister(fx, link=False)
    blocks(fx, 'S1', 'services', 'Wir bieten WEG-Verwaltung an.')
    an = fx.an('S1')
    assert an['sister_codes'] == [] and an['tier_d'] == 'non_manager'


def test_likely_manager_flag_default_false():
    assert score.likely_manager({'name': 'Beta Objekt GmbH'}, False) is False
    assert score.likely_manager({'name': 'Beta Objekt GmbH'}, False, True) is True


def test_deep_pool_stored_d_sister(fx):
    for lid, ev in (('S1', True), ('S2', False)):
        sister(fx, lid)
        fx.db.execute("INSERT INTO scores(lead_id, tier, fit, access) VALUES(?, 'D', 0, 0)", (lid,))
    blocks(fx, 'S1', 'services', 'Wir bieten WEG-Verwaltung an.')
    fx.db.commit()
    ids = [l['id'] for l in pipeline.deep_pool(fx.db, 'hamburg')]
    assert 'S1' in ids and 'S2' not in ids
    pr = [l['id'] for l in pipeline.deep_pool(fx.db, 'hamburg', order='priority')]
    assert 'S1' in pr and 'S2' not in pr
    assert fx.db.execute("SELECT tier FROM scores WHERE lead_id='S1'").fetchone()[0] == 'D'     # nothing written
