"""Offline tests for lead_scraper.notes (PLAN 2.5). Hand-built toy facts only."""
from datetime import date

import pytest

from lead_scraper import core, notes, score
from test_score import TODAY, Fx


@pytest.fixture
def fx(tmp_path):
    f = Fx(tmp_path / 'n.sqlite')
    f.lead()
    return f


def lines(text):
    return text.split('\n') if text else []


def test_meter_point_with_source_label(fx):
    fx.page('P1', kind='tenant', page_date='2026-03-15')
    fx.meter('not_remote_readable', page='P1')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert lines(text)[0] == ('• Zähler werden vor Ort abgelesen (Mieterinfo, 03/2026): Fernablesepflicht ab '
                              '01.01.2027, Mieter dürfen Heizkosten um 3 % kürzen')
    assert 'seit 01.01.2027' in notes.call_notes(fx.db, 'L1', date(2027, 2, 1))


def test_max_five_points_priority_and_questions_last(fx):
    fx.page('P1', kind='tenant', page_date='2026-03-15')
    fx.page('P2', kind='about', page_date='2025')
    fx.meter('not_remote_readable', page='P1')
    fx.billing('external_provider', 'ista', page='P2', block='b1')
    fx.units(2400, qualifier='approx', page='P2', block='b2')
    fx.provider('Techem', page='P2', block='b3')
    fx.assoc('VDIV', page='P2', block='b4')
    fx.fact(9, {'reviews_read': 5, 'metering_reviews': 3, 'themes': ['late_bill', 'free text'], 'latest': '2026-04-01'},
            page=None)
    text = notes.call_notes(fx.db, 'L1', TODAY)
    ls = lines(text)
    assert len(ls) == 5 and all(l.startswith('• ') for l in ls)
    assert ls[-1] == '• Fragen: Vertragsende, Objektbetreuer'
    assert ls[0].startswith('• Zähler werden vor Ort abgelesen')
    assert ls[1] == '• Abrechnung durch ista (Über uns, 2025)'
    assert ls[2] == '• 3 von 5 Google-Bewertungen: verspätete Heizkostenabrechnung (Google, 04/2026)'
    assert ls[3] == '• ca. 2.400 Wohnungen (Über uns, 2025): Key Account'
    assert 'free text' not in text and 'VDIV' not in text      # lower priority dropped


def test_five_points_without_questions(fx):
    fx.meter('retrofit_planned')
    fx.contract('end_date', '2027-06-30', 'Techem')
    fx.billing('mixed')
    fx.units(300, qualifier='at_least')
    fx.assoc('VDIV Nord')                                        # no note point any more
    fx.fact(9, {'reviews_read': 5, 'metering_reviews': 3, 'themes': ['late_bill'], 'latest': '2026-04-01'}, page=None)
    fx.contact('Eva Klein', 'building_manager', phone='040 777', phone_type='direct_dial')
    ls = lines(notes.call_notes(fx.db, 'L1', TODAY))
    assert len(ls) == 5 and not any('Fragen' in l for l in ls)
    assert '• Vertrag mit Techem endet 06/2027 (Website)' in ls
    assert '• Abrechnung teils intern, teils extern (Website)' in ls
    assert '• mind. 300 Wohnungen (Website)' in ls
    assert not any('VDIV' in l for l in ls)                      # own sales column (Verband)


def test_no_indirect_historical_rejected_facts(fx):
    fx.meter('not_remote_readable', status='found_indirect')
    fx.contract('switch_intent', historical=1)
    fx.billing('external_provider', 'ista', status='rejected')
    fx.provider('Techem', status='found_indirect')
    fx.assoc('VDIV', status='not_published')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    # historical (older than 5 years): shown for verification, the KPI stays a question
    assert lines(text) == ['• Historisch (Website), bitte prüfen: Wechsel des Messdienstes war angekündigt',
                           '• Fragen: Vertragsende, Abrechnung, Objektbetreuer']


def test_historical_shown_only_without_current_fact(fx):
    fx.meter('not_remote_readable', historical=1, status='not_published', evidence_date='2019-03-01')
    fx.billing('external_provider', 'Techem', historical=1, status='not_published', evidence_date='2018-05-01')
    fx.billing('in_house', quote='Heizkostenabrechnung erstellen wir selbst')
    ls = lines(notes.call_notes(fx.db, 'L1', TODAY))
    assert '• Historisch (Website, 03/2019), bitte prüfen: Zähler wurden vor Ort abgelesen' in ls
    assert not any('Techem' in l for l in ls)               # billing has a current fact: no historical point
    assert fx.an()['fit'] == 10                             # historical meter fact never scores


def test_empty_when_nothing(fx):
    fx.meter('not_remote_readable', status='found_indirect')
    fx.contract('switch_intent', status='found_indirect')
    fx.billing('in_house', status='found_indirect')
    fx.contact('Eva Klein', 'building_manager', mgmt_type=None)
    assert notes.call_notes(fx.db, 'L1', TODAY) == ''


def test_past_contract_not_a_point(fx):
    fx.contract('end_date', '2025', 'ista')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert 'endet' not in text and 'Vertrag verlängert?' in text


def test_contract_phrases(fx):
    fx.contract('switch_intent')
    assert '• Wechsel des Messdienstes angekündigt (Website)' in notes.call_notes(fx.db, 'L1', TODAY)


def test_billing_and_provider_phrases(fx):
    fx.billing('in_house', quote='Wir erstellen die Heizkostenabrechnung selbst.')
    fx.provider('Brunata-Metrona')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert '• Heizkostenabrechnung in Eigenregie (Website)' in text
    assert '• Messdienst: Brunata-Metrona (Website)' in text


def test_billing_in_house_wording_follows_quote(fx):
    fx.billing('in_house', quote='Erstellung der Betriebskostenabrechnung')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert '• Betriebskostenabrechnung in Eigenregie (Website)' in text and 'Heizkosten' not in text


def test_erp_point_after_billing(fx):
    fx.billing('external_provider', 'ista')
    fx.fact(11, {'erp': 'Wodis'})
    ls = lines(notes.call_notes(fx.db, 'L1', TODAY))
    assert ls[:2] == ['• Abrechnung durch ista (Website)', '• Verwaltungssoftware: Wodis (Website)']


def test_provider_not_repeated_when_billing_names_it(fx):
    fx.billing('external_provider', 'ista')
    fx.provider('ista')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert text.count('ista') == 1


def test_portfolio_only_company_scope(fx):
    fx.units(40000, scope='group')
    assert 'Wohnungen' not in notes.call_notes(fx.db, 'L1', TODAY)


def test_contact_owner_is_manager(fx):
    fx.seg('WEG')
    fx.page('T', kind='team', page_date='2026-09-01')
    fx.contact('Max Muster', 'CEO_owner', same_as_owner=1, phone='0171 5555555', phone_type='mobile', page='T')
    assert '• Inhaber ist zugleich Verwalter (Team, 09/2026)' in notes.call_notes(fx.db, 'L1', TODAY)


def test_contact_specifics_other_type(fx):
    fx.seg('WEG')
    fx.seg('rental')
    fx.page('T', kind='team', page_date='2026-09-01')
    fx.contact('Eva Klein', 'building_manager', mgmt_type='WEG', phone='040 7777777', phone_type='direct_dial',
               page='T')                                                   # overall best: in the contact columns
    fx.contact('Jan Ost', 'building_manager', mgmt_type='rental', responsibility='Altona/Ottensen', page='T')
    fx.contact('Uwe Rand', 'staff', mgmt_type='rental', page='T')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert '• Jan Ost (Objektbetreuer) zuständig für Miete: Altona/Ottensen (Team, 09/2026)' in text
    assert 'Eva Klein' not in text and 'Uwe Rand' not in text and 'Inhaber' not in text


def test_stored_in_scores(fx):
    fx.meter('remote_readable')
    score.score_lead(fx.db, 'L1', TODAY)
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert text.startswith('• Zähler bereits fernablesbar (Website)')
    row = core.rows(fx.db, 'SELECT call_notes FROM scores WHERE lead_id = ?', ('L1',))[0]
    assert row['call_notes'] == text


def test_only_fixed_phrases(fx):
    """Every bullet must match a PHRASES template (no free text)."""
    import re
    fx.meter('not_remote_readable')
    fx.contract('tender')
    fx.billing('external_provider')
    fx.units(80)
    fx.provider('in_house')
    fx.assoc('VDIV')
    regs = [re.compile('^' + re.sub(r'\\\{\w+\\\}', '.*?', re.escape(p)) + '$') for p in notes.PHRASES.values()]
    ls = lines(notes.call_notes(fx.db, 'L1', TODAY))
    assert len(ls) == 5
    for l in ls:
        assert any(r.match(l.removeprefix('• ')) for r in regs), l


# ---------------------------------------------------------------- context points (7 Dec 2026)
def test_vc_owner_first_with_third_party_source(fx):
    fx.seg(); fx.page('P1', kind='tenant', page_date='2026-03-15'); fx.meter('not_remote_readable', page='P1')
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena', 'date': '2026-02', 'source_type': 'news',
                 'publisher': 'KPMG Law'}, page=None)
    first = lines(notes.call_notes(fx.db, 'L1', TODAY))[0]
    assert first == '• Gehört zu Buena seit 02/2026 (Quelle: KPMG Law, 02/2026): Ausschreibung wahrscheinlich'


def test_broker_sister_and_reverse_link(fx):
    import json
    fx.db.execute("UPDATE leads SET broker='name', broker_relation='broker_sister_pm', broker_link=? WHERE id='L1'",
                  (json.dumps({'sister': {'lead_id': 'L2', 'name': 'Schmidt Hausverwaltung GmbH', 'source': 'own_site'}}),))
    fx.lead('L2', name='Schmidt Hausverwaltung GmbH')
    fx.db.execute("UPDATE leads SET broker_link=? WHERE id='L2'",
                  (json.dumps({'broker_of': {'lead_id': 'L1', 'name': 'Schmidt Immobilienmakler', 'url': 'https://s.de'}}),))
    assert '• Makler; Schwesterfirma Schmidt Hausverwaltung GmbH (Lead, Website)' in notes.call_notes(fx.db, 'L1', TODAY)
    assert '• Schwesterfirma des Maklers Schmidt Immobilienmakler (Website)' in notes.call_notes(fx.db, 'L2', TODAY)


def test_cities_digital_event_group(fx):
    fx.db.execute("UPDATE leads SET city='Köln' WHERE id='L1'")
    fx.page('P1', kind='about', page_date='2026-01-10')
    fx.fact(13, {'city': 'Bonn', 'source_type': 'own_site'}, page='P1', block='b1')
    fx.fact(13, {'city': 'Düsseldorf', 'source_type': 'own_site'}, page='P1', block='b2')
    fx.fact(12, {'digital': True, 'kind': 'wording', 'term': 'Digitalisierung', 'source_type': 'own_site'}, page='P1', block='b3')
    fx.fact(12, {'digital': True, 'kind': 'tool', 'term': 'casavi', 'source_type': 'own_site'}, page='P1', block='b4')
    fx.fact(15, {'event': 'new_managing_director', 'date': '2025-03', 'source_type': 'register',
                 'publisher': 'handelsregister.de'}, page=None)
    fx.fact(14, {'ownership': 'group', 'owner': 'meravis Immobiliengruppe', 'source_type': 'own_site'}, page='P1', block='b5')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert 'Aktiv in' not in text and 'Städten' not in text         # own sales column (Städte)
    assert '• Digital: casavi (Über uns, 01/2026)' in text
    assert 'Neuer Geschäftsführer' not in text and 'Teil der' not in text   # own sales columns


def test_old_static_page_point(fx):
    fx.page('P1', kind='services', page_date='2017-05-16')
    fx.fact(2, {'segment': 'WEG'}, page='P1')
    fx.db.execute("UPDATE facts SET reason='static page last changed 2017-05-16 (older than 5 years): verify'")
    fx.page('P2', kind='tenant', page_date='2026-03-15'); fx.meter('not_remote_readable', page='P2')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert lines(text)[1] == '• Seite über 5 Jahre nicht geändert (Leistungen, 05/2017), bitte prüfen: Segment'
    assert score.analyse(fx.db, 'L1', TODAY)['segments'] == ['WEG']          # still scored


# ---------------------------------------------------------------- broker notes per state (21 Dec 2026)
def _flag(fx, state, quote='Wir sind Ihr Makler'):
    import json
    fx.db.execute("UPDATE leads SET broker='website', broker_state=?, broker_relation='broker_only', broker_link=? WHERE id='L1'",
                  (state, json.dumps({'flag_evidence': {'quote': quote, 'url': 'https://muster-hv.de/'}})))


def test_note_proven_broker(fx):
    _flag(fx, 'proven')
    assert '• Makler (nur Maklertätigkeit laut Website)' in notes.call_notes(fx.db, 'L1', TODAY)


def test_note_suspect_broker_in_tier_abc(fx):
    fx.seg()
    _flag(fx, 'suspect')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert '• Makler-Hinweis, nicht bestätigt: Website, „Wir sind Ihr Makler“' in text
    assert 'nur Maklertätigkeit' not in text


def test_note_suspect_broker_in_d_non_manager(fx):
    fx.db.execute("UPDATE leads SET name='Schmidt Immobilienmakler' WHERE id='L1'")
    _flag(fx, 'suspect')
    text = notes.call_notes(fx.db, 'L1', TODAY)
    assert '• Kein Verwalter nachgewiesen, Makler-Hinweis unklar' in text
    assert 'nicht bestätigt' not in text
