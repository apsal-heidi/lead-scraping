"""Offline tests for lead_scraper.score (PLAN 2.2, 2.4). Hand-built toy facts only."""
import itertools
import json
from datetime import date

import pytest

from lead_scraper import core, score

TODAY = date(2026, 12, 2)
_ids = itertools.count()


class Fx:
    """Tiny builder for leads, pages, facts and contacts in a temp SQLite DB."""

    def __init__(self, path):
        self.db = core.connect(path)

    def lead(self, lid='L1', name='Muster Hausverwaltung GmbH', main_phone='040 1234567',
             general_email='info@muster-hv.de', research_status='qualify_done', batch='b1', **kw):
        cols = dict(id=lid, name=name, main_phone=main_phone, general_email=general_email,
                    research_status=research_status, batch=batch, postcode='22765', city='Hamburg',
                    website='https://muster-hv.de', **kw)
        self.db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                        tuple(cols.values()))
        return lid

    def page(self, pid, lead='L1', kind='tenant', page_date=None, url=None):
        self.db.execute('INSERT INTO pages(id, lead_id, url, kind, page_date, fetched_at) VALUES(?,?,?,?,?,?)',
                        (pid, lead, url or f'https://muster-hv.de/{pid}', kind, page_date, '2026-11-20T10:00:00'))
        return pid

    def fact(self, kpi, value, lead='L1', status='found', page=None, block=None, historical=0,
             evidence_date=None, url=None, quote='Zitat'):
        fid = f'F{next(_ids)}'
        self.db.execute('''INSERT INTO facts(id, lead_id, kpi, value_json, status, page_id, url, block_id, quote,
                           evidence_date, historical, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (fid, lead, kpi, json.dumps(value), status, page, url or f'https://muster-hv.de/{fid}',
                         block or f'b{fid}', quote, evidence_date, historical, '2026-11-20'))
        return fid

    def contact(self, person, role, lead='L1', mgmt_type=None, phone=None, phone_type=None,
                responsibility=None, same_as_owner=0, page=None, status='found', role_text=None):
        cid = f'C{next(_ids)}'
        self.db.execute('''INSERT INTO contacts(id, lead_id, person, role, role_text, mgmt_type, responsibility,
                           phone, phone_type, same_as_owner, page_id, url, status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (cid, lead, person, role, role_text, mgmt_type, responsibility, phone, phone_type,
                         same_as_owner, page, f'https://muster-hv.de/team#{cid}', status))
        return cid

    def chan(self, cid, value='anna.schulz@muster-hv.de', kind='email', label='direct', status='confirmed', lead='L1'):
        self.db.execute('''INSERT INTO channels(id, lead_id, kind, value, label, contact_id, status)
                           VALUES(?,?,?,?,?,?,?)''', (f'CH{next(_ids)}', lead, kind, value, label, cid, status))

    # shortcuts
    def seg(self, s='WEG', lead='L1'):
        return self.fact(2, {'segment': s}, lead=lead)

    def meter(self, setup, **kw):
        return self.fact(5, {'setup': setup, 'building_group': None}, **kw)

    def contract(self, signal, d=None, provider=None, **kw):
        return self.fact(7, {'signal': signal, 'date': d, 'provider': provider}, **kw)

    def billing(self, b, provider=None, **kw):
        return self.fact(8, {'billing': b, 'provider': provider}, **kw)

    def units(self, n, qualifier='exact', scope='company', unit_type='residential', geography=None, **kw):
        return self.fact(1, {'number': n, 'qualifier': qualifier, 'unit_type': unit_type, 'scope': scope,
                             'geography': geography}, **kw)

    def provider(self, p, **kw):
        return self.fact(6, {'provider': p}, **kw)

    def assoc(self, a, **kw):
        return self.fact(10, {'association': a}, **kw)

    def erp(self, e, **kw):
        return self.fact(11, {'erp': e}, **kw)

    def an(self, lid='L1', today=TODAY):
        return score.analyse(self.db, lid, today)


@pytest.fixture
def fx(tmp_path):
    f = Fx(tmp_path / 't.sqlite')
    f.lead()
    return f


# ---------------------------------------------------------------- Fit rows
@pytest.mark.parametrize('setup,pts,label', [
    ('not_remote_readable', 35, 'Ablesung vor Ort +35'),
    ('retrofit_planned', 20, 'Umrüstung geplant +20'),
    ('remote_readable', 0, 'fernablesbar (bekannt) 0'),
])
def test_meter_points(fx, setup, pts, label):
    fx.meter(setup)
    an = fx.an()
    assert an['fit'] == pts and an['fit_breakdown'] == label


def test_meter_best_group_wins(fx):
    fx.meter('remote_readable')
    fx.meter('not_remote_readable')
    assert fx.an()['fit'] == 35


@pytest.mark.parametrize('signal,d,pts', [
    ('switch_intent', None, 25),
    ('end_date', '2027-06-30', 25),
    ('end_date', '2027-12-01', 25),     # just under 12 months
    ('end_date', '2027-12-02', 15),     # exactly 12 months
    ('end_date', '2027', 15),           # year-only = 31 Dec 2027
    ('end_date', '2028-06-30', 15),
    ('end_date', '2028-12-02', 5),      # exactly 24 months
    ('end_date', '2030', 5),
    ('tender', None, 2),
    ('end_date', '2026-12-02', 25),     # ends today: not yet past
])
def test_contract_points(fx, signal, d, pts):
    fx.contract(signal, d)
    assert fx.an()['fit'] == pts


def test_contract_best_signal_only(fx):
    fx.contract('tender')
    fx.contract('end_date', '2028-06-30')
    fx.contract('end_date', '2027-03-31')
    an = fx.an()
    assert an['fit'] == 25 and an['fit_breakdown'] == 'Vertragsende < 12 Mon. +25'


@pytest.mark.parametrize('d', ['2026-06-30', '2025', '2026-11'])
def test_contract_past_end_date(fx, d):
    fx.contract('end_date', d)
    an = fx.an()
    assert an['fit'] == 0
    assert an['status'][7] == 'not_published'
    assert 'Vertrag verlängert?' in an['research_gaps'] and 'Vertragsende' not in an['research_gaps']


def test_contract_past_plus_future(fx):
    fx.contract('end_date', '2025')
    fx.contract('end_date', '2029')
    an = fx.an()
    assert an['fit'] == 5 and an['status'][7] == 'found'
    assert 'Vertrag' not in an['research_gaps']


def test_contract_months_counted_from_today(fx):
    fx.contract('end_date', '2027-06-30')
    assert fx.an(today=date(2025, 1, 1))['fit'] == 5
    assert fx.an(today=date(2026, 1, 1))['fit'] == 15


@pytest.mark.parametrize('b,pts,label', [('external_provider', 15, 'Abrechnung extern +15'),
                                         ('mixed', 12, 'Abrechnung gemischt +12'),
                                         ('in_house', 10, 'Abrechnung intern +10')])
def test_billing_points(fx, b, pts, label):
    fx.billing(b)
    an = fx.an()
    assert an['fit'] == pts and an['fit_breakdown'] == label


@pytest.mark.parametrize('n,q,pts', [(2400, 'approx', 10), (1000, 'exact', 10), (999, 'at_least', 7),
                                     (100, 'exact', 7), (99, 'approx', 3), (5, 'exact', 3)])
def test_portfolio_band(fx, n, q, pts):
    fx.units(n, qualifier=q)
    assert fx.an()['fit'] == pts


def test_portfolio_group_and_region_not_scored(fx):
    fx.units(50000, scope='group')
    fx.units(8000, scope='region')
    assert fx.an()['fit'] == 0


def test_portfolio_mixed_unit_type_counts(fx):
    fx.units(300, unit_type='mixed')
    fx.units(300, unit_type='unspecified', lead='L1')
    assert fx.an()['fit'] == 7


def test_portfolio_most_recent_company_number(fx):
    fx.units(1500, evidence_date='2026-05-01')
    fx.units(50, evidence_date='2024-01-01')
    an = fx.an()
    assert an['fit'] == 10 and an['units'] == 1500


def test_provider_direct_external(fx):
    fx.provider('Techem')
    an = fx.an()
    assert an['fit'] == 5 and an['fit_breakdown'] == 'Messdienst Techem +5'


def test_provider_in_house_and_indirect_not_scored(fx):
    fx.provider('in_house')
    fx.provider('ista', status='found_indirect')
    an = fx.an()
    assert an['fit'] == 0 and an['fit_breakdown'] == 'Messdienst intern 0'


def test_one_quote_billing_beats_provider(fx):
    fx.page('P1', kind='services')
    fx.billing('external_provider', 'ista', page='P1', block='b3')
    fx.provider('ista', page='P1', block='b3')
    an = fx.an()
    assert an['fit'] == 15
    assert 'Abrechnung extern +15' in an['fit_breakdown']
    assert 'Messdienst ista 0' in an['fit_breakdown']


def test_provider_other_quote_scores(fx):
    fx.page('P1', kind='services')
    fx.billing('external_provider', 'ista', page='P1', block='b3')
    fx.provider('ista', page='P1', block='b7')
    assert fx.an()['fit'] == 20


def test_one_quote_contract_and_provider(fx):
    fx.page('P1', kind='news')
    fx.contract('end_date', '2027-06-30', 'Techem', page='P1', block='b1')
    fx.provider('Techem', page='P1', block='b1')
    assert fx.an()['fit'] == 25


def test_association_scored_once(fx):
    fx.assoc('VDIV Hamburg')
    fx.assoc('VDIV')
    fx.assoc('BVI')
    an = fx.an()
    assert an['fit'] == 5 and an['fit_breakdown'] == 'VDIV +5'


def test_association_other(fx):
    fx.assoc('Haus & Grund')
    fx.assoc('BVI')
    assert fx.an()['fit'] == 2


def test_tenant_concerns_five(fx):
    fx.fact(9, {'reviews_read': 5, 'metering_reviews': 3, 'themes': ['late_bill'], 'latest': '2026-03-01'})
    an = fx.an()
    assert an['fit'] == 5 and an['fit_breakdown'] == 'Mieterbeschwerden +5'


def test_only_older_complaints_score_nothing(fx):
    fx.fact(9, {'reviews_read': 5, 'metering_reviews': 0, 'themes': [], 'latest': None, 'older_complaints': 2},
            status='not_published')
    assert fx.an()['fit'] == 0


def test_only_found_facts_score(fx):
    fx.meter('not_remote_readable', status='found_indirect')
    fx.meter('not_remote_readable', status='rejected')
    fx.meter('not_remote_readable', historical=1)
    fx.billing('external_provider', status='not_published')
    an = fx.an()
    assert an['fit'] == 0
    assert an['status'][5] == 'found_indirect'
    assert an['status'][8] == 'not_published'


def test_full_breakdown_and_max(fx):
    fx.meter('not_remote_readable')
    fx.contract('switch_intent')
    fx.billing('external_provider')
    fx.units(2400, qualifier='approx')
    fx.provider('Minol')
    fx.assoc('VDIV')
    an = fx.an()
    assert an['fit'] == 95
    assert an['fit_breakdown'] == ('Ablesung vor Ort +35; Wechselabsicht +25; Abrechnung extern +15; '
                                   '1.000+ Wohnungen +10; Messdienst Minol +5; VDIV +5')


def test_fit_cap(fx, monkeypatch):
    monkeypatch.setitem(score.METER_POINTS, 'not_remote_readable', 90)
    fx.meter('not_remote_readable')
    fx.contract('switch_intent')
    assert fx.an()['fit'] == 100


# ---------------------------------------------------------------- tiers
def test_tier_a_meter(fx):
    fx.seg()
    fx.meter('not_remote_readable')
    assert fx.an()['tier'] == 'A'


def test_tier_a_switch(fx):
    fx.seg('own_stock')
    fx.contract('switch_intent')
    assert fx.an()['tier'] == 'A'


def test_tier_a_contract_under_12_months(fx):
    fx.seg('rental')
    fx.contract('end_date', '2027-05')
    assert fx.an()['tier'] == 'A'


def test_tier_no_segment_is_c(fx):
    fx.meter('not_remote_readable')
    fx.contract('switch_intent')
    assert fx.an()['tier'] == 'C'


def test_tier_segment_indirect_is_c(fx):
    fx.fact(2, {'segment': 'WEG'}, status='found_indirect')
    fx.meter('not_remote_readable')
    assert fx.an()['tier'] == 'C'


def test_tier_b_and_c_threshold(fx):
    fx.seg()
    fx.contract('end_date', '2028-06-30')      # 15, not a contract signal for A
    an = fx.an()
    assert an['fit'] == 15 and an['tier'] == 'B'


def test_tier_c_below_15(fx):
    fx.seg()
    fx.billing('in_house')
    fx.assoc('BVI')
    an = fx.an()
    assert an['fit'] == 12 and an['tier'] == 'C'


# ---------------------------------------------------------------- Access
def test_access_no_person_office_line(fx):
    an = fx.an()
    assert an['access'] == 10 and an['access_label'] == 'Allgemein: keine Person, Zentrale'
    assert not an['building_manager_found']


def test_access_nothing(tmp_path):
    f = Fx(tmp_path / 'x.sqlite')
    f.lead(main_phone=None, general_email=None)
    an = f.an()
    assert an['access'] == 0 and an['access_label'] == 'Allgemein: keine Person, kein Kontaktweg'


def test_access_unnamed_contact_ignored(fx):
    fx.contact(None, 'building_manager', phone='040 999', phone_type='direct_dial')
    assert fx.an()['access'] == 10


def test_access_building_manager_direct(fx):
    fx.seg()
    fx.contact('Anna Schulz', 'building_manager', mgmt_type='WEG', phone='040 1234567-22',
               phone_type='direct_dial', responsibility='Altona')
    an = fx.an()
    assert an['access'] == 85 and an['building_manager_found']
    assert an['access_label'] == 'WEG: Objektbetreuer, zuständig Altona, Durchwahl'


def test_access_main_line_is_not_personal(fx):
    fx.seg()
    fx.contact('Anna Schulz', 'building_manager', mgmt_type='WEG', phone='+49 40 1234567')
    an = fx.an()
    assert an['access'] == 55 and an['access_label'] == 'WEG: Objektbetreuer, Zentrale'


@pytest.mark.parametrize('role,pts', [('billing_staff', 30), ('head_of_department', 50), ('CEO_owner', 60)])
def test_access_closeness_roles(fx, role, pts):
    fx.seg()
    fx.contact('Max Muster', role, phone='0171 5555555', phone_type='mobile')
    an = fx.an()
    assert an['access'] == pts + 40 and not an['building_manager_found']


@pytest.mark.parametrize('role', ['staff', None])
def test_staff_contacts_never_count_for_access_or_best_contact(fx, role):
    fx.seg()
    fx.contact('Max Muster', role, phone='0171 5555555', phone_type='mobile')
    an = fx.an()
    assert an['best_contact'] is None and an['access'] <= 10 and an['contacts'] == []


def test_broker_that_is_vc_owned_is_tier_d(fx):
    fx.seg()
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena', 'source_type': 'news'})
    fx.db.execute("UPDATE leads SET broker='name', broker_state='proven' WHERE id=?", ('L1',))
    an = fx.an()
    assert an['tier'] == 'D' and an['tier_d'] == 'broker' and an['forced_c'] is None


def test_access_owner_same_as_manager(fx):
    fx.seg()
    cid = fx.contact('Max Muster', 'CEO_owner', same_as_owner=1)
    an = fx.an()
    assert an['access'] == 70 and an['building_manager_found']          # owner wins: 60 + office 10
    assert an['best']['contact_id'] == cid
    assert an['access_label'] == 'WEG: Inhaber/GF (zugleich Verwalter), Zentrale'


def _acc(fx, role, **kw):
    fx.seg()
    fx.contact('Anna Schulz', role, **kw)
    return fx.an()


def test_access_scale_order(tmp_path):
    def one(role, phone=None, chan=False, **kw):
        f = Fx(tmp_path / f'{next(_ids)}.sqlite')
        f.lead()
        f.seg()
        cid = f.contact('Anna Schulz', role, phone=phone, phone_type='mobile' if phone else None, **kw)
        if chan:
            f.chan(cid)
        return f.an()['access']
    ceo, head = one('CEO_owner', '0171 5555555', ), one('head_of_department', '0171 5555555')
    pm, ceo_office = one('building_manager', '0171 5555555'), one('CEO_owner')
    billing = one('billing_staff', '0171 5555555')
    assert (ceo, head, pm, ceo_office, billing) == (100, 90, 85, 70, 70)
    assert one('building_manager', '0171 5555555', role_text='Hausmeister') == 50


def test_decision_maker_beats_non_decision_even_with_direct_line(fx):
    fx.seg()
    ceo = fx.contact('Chef Muster', 'CEO_owner')                                  # 60 + office 10 = 70
    fx.contact('Bea Billing', 'billing_staff', phone='0171 5555555', phone_type='mobile')   # 30 + 40 = 70
    an = fx.an()
    assert an['access'] == 70 and an['best']['contact_id'] == ceo               # tie in points: decision maker first


def test_decision_maker_ranks_above_higher_scoring_non_decision(fx):
    fx.seg()
    bm = fx.contact('Bernd Verwalter', 'building_manager')                       # 45 + 10 = 55
    fx.contact('Bea Billing', 'billing_staff', phone='0171 5555555', phone_type='mobile')   # 30 + 40 = 70
    an = fx.an()
    assert an['best']['contact_id'] == bm and an['access'] == 55                 # Access number stays points


def test_head_of_weg_with_direct_line_beats_ceo_office_only(fx):
    fx.seg()
    fx.contact('Chef Muster', 'CEO_owner')                                       # 70
    head = fx.contact('Hella Head', 'head_of_department', phone='0171 5555555', phone_type='mobile')   # 90
    an = fx.an()
    assert an['best']['contact_id'] == head and an['access'] == 90


def test_non_decision_never_above_decision_in_other_contacts(fx):
    from lead_scraper.export import other_contacts_list
    fx.seg()
    best = fx.contact('Hella Head', 'head_of_department', phone='0171 5555555', phone_type='mobile')
    ceo = fx.contact('Chef Muster', 'CEO_owner')
    bil = fx.contact('Bea Billing', 'billing_staff', phone='0171 6666666', phone_type='mobile')
    an = fx.an()
    assert an['best']['contact_id'] == best
    from lead_scraper.export import ranked_contacts
    assert [c['id'] for c in ranked_contacts(an)] == [ceo, best, bil]     # by hierarchy, not by Access
    assert [c['id'] for c in other_contacts_list(an)] == [bil]          # staff skipped in Ansprechpartner (decision makers have a direct contact)


@pytest.mark.parametrize('text', ['Talent Acquisition Manager', 'Head of Communication', 'Leitung Abteilung Kommunikation',
                                  'Head of HR', 'Leiter IT-Administration', 'Leitung Marketing'])
def test_non_target_department_is_never_a_decision_maker(fx, text):
    fx.seg()
    fx.contact('Max Muster', 'head_of_department', role_text=text, phone='0171 5555555', phone_type='mobile')
    an = fx.an()
    assert an['best_contact'] is None or an['access'] <= 10


def test_access_direct_email_only_gives_40(fx):
    fx.seg()
    cid = fx.contact('Anna Schulz', 'building_manager')
    fx.chan(cid)
    an = fx.an()
    assert an['access'] == 85 and an['access_label'] == 'WEG: Objektbetreuer, E-Mail direkt'


def test_access_pending_or_foreign_or_office_email_gives_no_bonus(fx):
    fx.seg()
    cid = fx.contact('Anna Schulz', 'building_manager')
    fx.chan(cid, status='pending')
    fx.chan(cid, label='office')
    fx.chan(cid, kind='phone', value='040 1')
    assert fx.an()['best']['contact_id'] == cid and fx.an()['access'] == 55


def test_access_guessed_email_never_counts(fx):
    fx.seg()
    cid = fx.contact('Anna Schulz', 'building_manager')
    fx.db.execute("UPDATE contacts SET email_guess=? WHERE id=?",
                  ('{"address": "anna.schulz@muster-hv.de", "confidence": "high"}', cid))
    assert fx.an()['access'] == 55


def test_building_manager_found_by_role(fx):
    fx.seg()
    fx.contact('Chef Muster', 'CEO_owner', phone='0171 5555555', phone_type='mobile')
    assert not fx.an()['building_manager_found']
    fx.contact('Anna Schulz', 'building_manager')
    assert fx.an()['building_manager_found'] is False                           # best contact is still the CEO (100)


def test_access_per_type_and_null_type(fx):
    fx.seg('WEG')
    fx.seg('rental')
    ceo = fx.contact('Max Muster', 'CEO_owner')                          # NULL type: counts for both
    bm = fx.contact('Eva Klein', 'building_manager', mgmt_type='rental', phone='040 777', phone_type='direct_dial')
    an = fx.an()
    abt = score.access_by_type_json(an)
    assert set(abt) == {'WEG', 'rental'}
    assert abt['WEG']['contact_id'] == ceo and abt['WEG']['access'] == 70
    assert abt['rental']['contact_id'] == bm and abt['rental']['access'] == 85
    assert an['access'] == 85 and an['best_type'] == 'rental'
    assert an['access_label'] == 'Miete: Objektbetreuer, Durchwahl'


def test_access_no_segment_generic_type(fx):
    fx.contact('Max Muster', 'CEO_owner')
    an = fx.an()
    assert an['types'] == ['unbekannt'] and an['access'] == 70
    assert an['access_label'].startswith('Allgemein: Inhaber/GF')


def test_access_typed_contact_adds_type(fx):
    fx.contact('Eva Klein', 'building_manager', mgmt_type='own_stock')
    an = fx.an()
    assert an['types'] == ['own_stock'] and an['access'] == 55


def test_access_type_without_contact(fx):
    fx.seg('WEG')
    fx.seg('own_stock')
    fx.contact('Eva Klein', 'building_manager', mgmt_type='WEG')
    abt = score.access_by_type_json(fx.an())
    assert abt['own_stock'] == {'contact_id': None, 'access': 10, 'closeness': 0, 'channel': 10,
                                'label': 'Eigenbestand: keine Person, Zentrale'}


def test_access_tie_break_responsibility_then_date(fx):
    fx.seg()
    fx.page('Pold', kind='team', page_date='2024-01-01')
    fx.page('Pnew', kind='team', page_date='2026-10-01')
    fx.contact('A Alt', 'building_manager', mgmt_type='WEG', page='Pold')
    new = fx.contact('B Neu', 'building_manager', mgmt_type='WEG', page='Pnew')
    assert fx.an()['best']['contact_id'] == new
    resp = fx.contact('C Zuständig', 'building_manager', mgmt_type='WEG', page='Pold', responsibility='Eimsbüttel')
    assert fx.an()['best']['contact_id'] == resp


def test_access_rejected_contact_ignored(fx):
    fx.contact('Max Muster', 'building_manager', status='rejected')
    assert fx.an()['access'] == 10


# ---------------------------------------------------------------- research gaps
def test_gaps_not_researched(tmp_path):
    f = Fx(tmp_path / 'g.sqlite')
    f.lead(research_status='not_started')
    an = f.an()
    assert an['research_gaps'] == 'Fragen: Ablesung, Vertragsende, Abrechnung, Objektbetreuer'
    assert an['status'][5] == 'not_researched'


def test_gaps_closed(fx):
    fx.meter('remote_readable')
    fx.contract('tender')
    fx.billing('in_house')
    fx.contact('Eva Klein', 'building_manager')
    an = fx.an()
    assert an['research_gaps'] == '' and an['gaps'] == []


def test_gaps_partial(fx):
    fx.meter('not_remote_readable')
    fx.contact('Max Muster', 'CEO_owner')
    assert fx.an()['research_gaps'] == 'Fragen: Vertragsende, Abrechnung, Objektbetreuer'


def test_gaps_rejected_fact_is_open(fx):
    fx.billing('external_provider', status='rejected')
    assert 'Abrechnung' in fx.an()['research_gaps']


# ---------------------------------------------------------------- persistence
def test_score_lead_writes_row_and_keeps_checked(fx):
    fx.seg()
    fx.meter('not_remote_readable')
    out = score.score_lead(fx.db, 'L1', TODAY)
    assert out['tier'] == 'A' and out['fit'] == 35
    fx.db.execute("UPDATE scores SET checked='ok' WHERE lead_id='L1'")
    score.score_lead(fx.db, 'L1', TODAY)
    row = core.rows(fx.db, 'SELECT * FROM scores WHERE lead_id=?', ('L1',))[0]
    assert row['checked'] == 'ok' and row['tier'] == 'A' and row['fit_breakdown'] == 'Ablesung vor Ort +35'
    assert json.loads(row['access_by_type'])['WEG']['access'] == 10
    assert row['call_notes'].startswith('• Zähler werden vor Ort abgelesen')


def test_score_all_counts_and_skips_excluded(fx):
    fx.seg()
    fx.meter('not_remote_readable')
    fx.lead('L2')
    fx.lead('L3', excluded='broker')
    assert score.score_all(fx.db, TODAY) == {'A': 1, 'B': 0, 'C': 1, 'D': 0}
    assert {r['lead_id'] for r in core.rows(fx.db, 'SELECT lead_id FROM scores')} == {'L1', 'L2'}


def test_erp_points_under_billing(fx):
    fx.billing('in_house', page=None, block='b1')
    fx.erp('Domus', block='b1')                     # same quote as billing still scores (KPI 8b)
    fx.erp('Karthago', status='found_indirect')
    an = fx.an()
    assert an['fit'] == 15
    assert an['fit_breakdown'] == 'Abrechnung intern +10; ERP Domus +5'
    assert an['status'][11] == 'found' and 'Abrechnung' not in an['gaps']


def test_erp_alone_is_not_billing(fx):
    fx.erp('iX-Haus')
    an = fx.an()
    assert an['fit'] == 5 and an['status'][8] != 'found'


# ---------------------------------------------------------------- forced tier C (7 Dec 2026)
def test_broker_forced_c_fit_kept(fx):
    fx.seg(); fx.meter('not_remote_readable')
    fx.db.execute("UPDATE leads SET broker='name', broker_state='proven' WHERE id='L1'")
    a = fx.an()
    assert a['tier'] == 'D' and a['tier_d'] == 'broker' and a['forced_c'] is None and a['fit'] >= 35


def test_broker_tier_d_even_with_manager_name_and_any_relation(fx):
    fx.db.execute("UPDATE leads SET broker='name', broker_state='proven', broker_relation='broker_sister_pm' WHERE id='L1'")
    assert fx.an()['tier'] == 'D'


def test_non_manager_without_segment_is_d(fx):
    fx.db.execute("UPDATE leads SET name='Schmidt Elektrotechnik GmbH' WHERE id='L1'")
    a = fx.an()
    assert a['tier'] == 'D' and a['tier_d'] == 'non_manager'


def test_non_manager_with_segment_is_not_d(fx):
    fx.db.execute("UPDATE leads SET name='Schmidt Elektrotechnik GmbH' WHERE id='L1'")
    fx.seg()
    assert fx.an()['tier'] == 'C'


def test_non_manager_signals_keep_c(fx):
    fx.db.execute("UPDATE leads SET name='Schmidt GmbH', category='property_management' WHERE id='L1'")
    assert fx.an()['tier'] == 'C'
    fx.db.execute("UPDATE leads SET category=NULL, name_label='property_manager' WHERE id='L1'")
    assert fx.an()['tier'] == 'C'
    fx.db.execute("UPDATE leads SET name_label=NULL WHERE id='L1'")
    assert fx.an()['tier'] == 'D'
    fx.db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,pass) VALUES('dm','L1',11,'{}','found','directory')")
    assert fx.an()['tier'] == 'C'                       # association member


def test_manager_without_segment_is_c(fx):
    assert fx.an()['tier'] == 'C' and fx.an()['tier_d'] is None


def test_vc_pe_non_manager_stays_c(fx):
    fx.db.execute("UPDATE leads SET name='Schmidt GmbH' WHERE id='L1'")
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena'})
    assert fx.an()['tier'] == 'C'


def test_vc_pe_owned_forced_c(fx):
    fx.seg(); fx.meter('not_remote_readable')
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena'})
    a = fx.an()
    assert a['tier'] == 'C' and a['forced_c'] == 'vc_pe_owned'


def test_group_owner_not_forced(fx):
    fx.seg(); fx.meter('not_remote_readable')
    fx.fact(14, {'ownership': 'group', 'owner': 'Muster Holding'})
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena'}, status='rejected')
    a = fx.an()
    assert a['tier'] == 'A' and a['forced_c'] is None


def _best(db):
    return score.analyse(db, 'L1', TODAY)['best_contact']['person']


@pytest.mark.parametrize('rt,exp', [('Hauswart', True), ('Hausmeister', True), ('Hausbetreuer', True),
                                    ('Haustechniker', True), ('Platzwart', True), ('Concierge', True),
                                    ('Technische Hausbetreuung', True), ('Objektbetreuer', False),
                                    ('Objektverwaltung', False), ('Hausverwalter', False),
                                    ('Hausverwaltung', False), ('Hausbewirtschafter', False), (None, False)])
def test_caretaker_detection(rt, exp):
    assert score.is_caretaker({'role': 'building_manager', 'role_text': rt}) is exp
    assert score.is_caretaker({'role': 'CEO_owner', 'role_text': rt}) is False


def test_caretaker_label_and_points():
    c = {'person': 'Hans', 'role': 'building_manager', 'role_text': 'Hauswart'}
    assert score._closeness(c) == score.CARETAKER_POINTS == 10
    assert score._role_label(c) == 'Hauswart/Hausmeister'
    assert score._role_label({**c, 'role_text': 'Objektbetreuer'}) == 'Objektbetreuer'


def test_caretaker_never_best_contact(tmp_path):
    fx = Fx(tmp_path / 'a.db'); fx.lead()
    fx.contact('Hans Wart', 'building_manager', role_text='Hauswart', phone='0171 5555555', phone_type='mobile')
    fx.contact('Petra Verwalter', 'building_manager', role_text='Objektbetreuerin')
    assert _best(fx.db) == 'Petra Verwalter'
    fx = Fx(tmp_path / 'b.db'); fx.lead()
    fx.contact('Hans Wart', 'building_manager', role_text='Hausmeister', phone='0171 5555555', phone_type='mobile')
    fx.contact('Carla Chef', 'CEO_owner', role_text='Geschäftsführerin')
    assert _best(fx.db) == 'Carla Chef'
    fx = Fx(tmp_path / 'c.db'); fx.lead()
    fx.contact('Hans Wart', 'building_manager', role_text='Hauswart')
    an = score.analyse(fx.db, 'L1', TODAY)
    assert an['building_manager_found'] is False


def test_building_manager_found_for_owner_manager_not_caretaker(fx):
    fx.seg()
    fx.contact('Chef Muster', 'CEO_owner', same_as_owner=1)
    assert fx.an()['building_manager_found'] is True
    fx.db.execute("DELETE FROM contacts")
    fx.contact('Chef Muster', 'CEO_owner')                              # plain owner: still a gap
    assert fx.an()['building_manager_found'] is False


# ---------------------------------------------------------------- portfolio choice and plausibility (PLAN 2.4)
def test_portfolio_reference_project_loses_to_company_wide_number(fx):
    fx.units(40, qualifier='at_least', geography='Agnes-Viertel', evidence_date='2022-09-28',
             quote='Mietverwaltung von 3 wunderschönen Immobilien im Agnes-Viertel mit über 40 Einheiten',
             url='https://muster-hv.de/referenzen/')
    fx.units(5000, qualifier='at_least', scope='region', geography='deutschlandweit', evidence_date='2026-05-15',
             quote='Mitwirkung an der Verwaltung von über 5.000 Einheiten deutschlandweit')
    an = fx.an()
    assert an['units'] == 5000 and an['fit'] == 10 and not an['portfolio_flag']


def test_portfolio_service_threshold_and_subnetwork_are_not_portfolio(fx):
    fx.units(30, qualifier='approx', quote='Ab einer WEG-Mindestgröße von etwa 30 Einheiten können wir helfen.')
    fx.units(4700, quote='An das Wärmenetz sind 4.700 Wohnungen der SAGA angeschlossen.')
    an = fx.an()
    assert an['units'] is None and an['fit'] == 0 and not an['portfolio_flag']


def test_portfolio_not_management_wording_is_not_a_candidate(fx):
    fx.units(471000, scope='region', geography='bundesweit', quote='Dabei bieten wir bundesweit 471.000 Wohnungen.')
    fx.units(300, quote='Wir verwalten 300 Wohnungen.')
    assert fx.an()['units'] == 300


def test_portfolio_recent_candidates_far_apart_prefer_larger(fx):
    fx.units(60, evidence_date='2026-06-01', quote='Wir verwalten 60 Wohnungen in Hamburg.')
    fx.units(2500, evidence_date='2026-03-01', quote='Wir verwalten insgesamt 2.500 Wohnungen.')
    assert fx.an()['units'] == 2500


def test_portfolio_old_large_number_does_not_override_recent(fx):
    fx.units(300, evidence_date='2026-06-01')
    fx.units(2500, evidence_date='2020-03-01', quote='Wir verwalten 2.500 Wohnungen.')
    an = fx.an()
    assert an['units'] == 300 and an['portfolio_flag'] is None      # only 8x apart


def test_portfolio_tiny_number_with_many_contacts_flagged(fx):
    fx.units(30, qualifier='approx', quote='Wir verwalten etwa 30 Wohnungen.')
    for name in ('Anna Schulz', 'Bernd Voss', 'Cem Arslan'):
        fx.contact(name, 'head_of_department')
    an = fx.an()
    assert an['units'] is None and an['portfolio'] is None and an['fit'] == 0
    assert 'Wohnungen unplausibel: ca. 30' in an['research_gaps']


def test_portfolio_tiny_number_genossenschaft_flagged(fx):
    fx.db.execute("UPDATE leads SET legal_form='eG' WHERE id='L1'")
    fx.units(31, quote='Wir verwalten 31 Wohnungen.')
    assert 'Wohnungen unplausibel' in fx.an()['research_gaps']


def test_portfolio_much_larger_candidate_flags_small_old_one(fx):
    fx.units(120, evidence_date='2026-06-01', quote='Wir verwalten 120 Wohnungen.')
    fx.units(5000, evidence_date='2020-01-01', quote='Wir verwalten 5.000 Wohnungen.')
    an = fx.an()
    assert an['units'] is None and 'Wohnungen unplausibel' in an['research_gaps']


def test_portfolio_single_normal_candidate_unchanged(fx):
    fx.units(850, quote='Wir verwalten 850 Wohnungen.')
    an = fx.an()
    assert an['units'] == 850 and an['fit'] == 7 and not an['portfolio_flag']
    assert 'unplausibel' not in an['research_gaps']


# ---------------------------------------------------------------- broker state (21 Dec 2026)
def test_suspect_broker_with_segment_scores_like_any_lead(fx):
    fx.seg()
    fx.billing('external_provider')                  # Fit >= 15 -> B
    fx.db.execute("UPDATE leads SET broker='website', broker_state='suspect' WHERE id='L1'")
    an = fx.an()
    assert an['broker_state'] == 'suspect' and an['tier'] in ('A', 'B') and an['tier_d'] is None
    fx.db.execute("UPDATE leads SET broker_state='proven' WHERE id='L1'")
    an = fx.an()
    assert an['broker_state'] == 'proven' and an['tier'] == 'D' and an['tier_d'] == 'broker'


def test_suspect_broker_with_segment_only_is_c_and_keeps_kpis(fx):
    fx.seg()
    fx.db.execute("UPDATE leads SET broker='name', broker_state='suspect' WHERE id='L1'")
    an = fx.an()
    assert an['tier'] == 'C' and an['segments'] == ['WEG']


def test_broker_flag_without_state_counts_as_suspect(fx):
    fx.seg()
    fx.db.execute("UPDATE leads SET broker='name' WHERE id='L1'")
    an = fx.an()
    assert an['broker_state'] == 'suspect' and an['tier'] != 'D'


def test_suspect_without_segment_and_manager_signal_is_d_non_manager(fx):
    fx.db.execute("UPDATE leads SET name='Schmidt Immobilienmakler', broker='name', broker_state='suspect' WHERE id='L1'")
    an = fx.an()
    assert an['tier'] == 'D' and an['tier_d'] == 'non_manager'


def test_vc_owned_suspect_broker_is_forced_c(fx):
    fx.seg()
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena', 'source_type': 'news'})
    fx.db.execute("UPDATE leads SET broker='name', broker_state='suspect' WHERE id='L1'")
    an = fx.an()
    assert an['tier'] == 'C' and an['forced_c'] == 'vc_pe_owned'


def test_not_a_broker_has_no_state(fx):
    assert fx.an()['broker_state'] is None
