"""Offline tests for lead_scraper.export (PLAN 5.3, M3b). Hand-built toy facts only."""
import csv

import pytest

from lead_scraper import export, score
from test_score import TODAY, Fx

SALES_COLS = list(export.SALES_HEADER)
assert SALES_COLS[:4] == ['Tier', 'Firma', 'Rechtsform', 'Adresse'] and SALES_COLS[-5] == 'Angerufen am'


@pytest.fixture
def fx(tmp_path):
    f = Fx(tmp_path / 'e.sqlite')
    # L1: tier A, big, building manager with direct dial
    f.lead('L1', name='Alster Verwaltung')
    f.seg('WEG', lead='L1')
    f.fact(5, {'setup': 'not_remote_readable', 'building_group': None}, lead='L1', url='https://a.de/aushang')
    f.fact(1, {'number': 2400, 'qualifier': 'approx', 'unit_type': 'residential', 'scope': 'company',
               'geography': None}, lead='L1', url='https://a.de/ueber-uns')
    f.fact(10, {'association': 'VDIV'}, lead='L1', url='https://a.de/verband')
    f.fact(8, {'billing': 'external_provider', 'provider': 'ista'}, lead='L1', url='https://a.de/leistungen')
    f.fact(6, {'provider': 'ista'}, lead='L1', status='rejected', url='https://a.de/x')
    f.contact('Anna Schulz', 'building_manager', lead='L1', mgmt_type='WEG', phone='040 1234567-22',
              phone_type='direct_dial', responsibility='Altona', role_text='Objektbetreuerin')
    # L2: tier B, unknown size
    f.lead('L2', name='Binnen Immobilien')
    f.seg('rental', lead='L2')
    f.fact(8, {'billing': 'external_provider', 'provider': None}, lead='L2')
    f.contact('Max Muster', 'CEO_owner', lead='L2')
    # L3: tier B, same fit and access as L2 but known size (sorts first within B)
    f.lead('L3', name='Chaussee Wohnen')
    f.seg('rental', lead='L3')
    f.fact(8, {'billing': 'external_provider', 'provider': None}, lead='L3')
    f.fact(1, {'number': 0, 'qualifier': 'exact', 'unit_type': 'residential', 'scope': 'group',
               'geography': None}, lead='L3')
    f.fact(1, {'number': 60, 'qualifier': 'at_least', 'unit_type': 'residential', 'scope': 'company',
               'geography': None}, lead='L3')
    f.contact('Max Muster', 'CEO_owner', lead='L3')
    # L4: tier C, no segment; L5 excluded
    f.lead('L4', name='Deich Hausverwaltung', main_phone=None, general_email=None)
    f.lead('L5', name='Makler XY', excluded='broker')
    score.score_all(f.db, TODAY)
    return f


def test_sales_header_and_order(fx):
    data = export.sales_rows(fx.db, 'b1', today=TODAY)
    assert data[0] == SALES_COLS
    assert [r[1] for r in data[1:]] == ['Alster Verwaltung', 'Chaussee Wohnen', 'Binnen Immobilien', 'Deich Hausverwaltung']
    assert all(len(r) == len(SALES_COLS) for r in data)


def test_sales_row_content(fx):
    row = dict(zip(SALES_COLS, export.sales_rows(fx.db, 'b1', today=TODAY)[1]))
    assert row['Tier'] == 'A' and row['Segment'] == 'WEG' and row['Wohnungen'] == 'ca. 2.400'
    assert row['Adresse'].endswith('22765 Hamburg')
    assert row['Ansprechpartner'] == 'Anna Schulz' and row['Rolle'] == 'Objektbetreuerin'
    assert row['Verwaltungsart'] == 'WEG' and row['Zuständigkeit'] == 'Altona'
    assert row['Telefon direkt'] == '040 1234567-22' and row['Telefon Zentrale'] == '040 1234567'
    assert row['E-Mail Zentrale'] == 'info@muster-hv.de'
    assert row['Verband'] == 'VDIV' and row['Weitere Städte'] == '' and row['E-Mail (geraten)'] == ''
    assert row['Gesprächsnotizen'].startswith('• Zähler werden vor Ort abgelesen')
    assert row['Fragen'] == 'Vertragsende'
    assert row['Fit'] == 35 + 15 + 10 + 5 and row['Access'] == 85
    srcs = row['Quellen'].split('\n')
    assert len(srcs) == 3 and srcs[0] == 'https://a.de/aushang' and 'https://a.de/x' not in srcs
    assert all(row[c] == '' for c in SALES_COLS[SALES_COLS.index('Angerufen am'):])


def test_sales_unknown_size_and_no_contact(fx):
    rows = {r[1]: dict(zip(SALES_COLS, r)) for r in export.sales_rows(fx.db, 'b1', today=TODAY)[1:]}
    assert rows['Binnen Immobilien']['Wohnungen'] == ''
    assert rows['Chaussee Wohnen']['Wohnungen'] == 'mind. 60'
    assert rows['Binnen Immobilien']['Telefon direkt'] == ''          # no personal number
    d = rows['Deich Hausverwaltung']
    assert d['Tier'] == 'C' and d['Ansprechpartner'] == '' and d['Access'] == 0


def test_sales_lead_filter(fx):
    data = export.sales_rows(fx.db, 'b1', lead_ids=['L3'], today=TODAY)
    assert [r[1] for r in data[1:]] == ['Chaussee Wohnen']


def test_export_files(fx, tmp_path):
    out = tmp_path / 'exports'
    sales = export.export_batch(fx.db, 'b1', out_dir=out, today=TODAY)
    assert sales[0] == SALES_COLS and len(sales) == 5
    for name in ('sales', 'full', 'contacts', 'evidence'):
        assert (out / f'{name}-b1.csv').exists()
    with open(out / 'sales-b1.csv', encoding='utf-8') as fh:
        back = list(csv.reader(fh))
    assert back[0] == SALES_COLS and back[1][1] == 'Alster Verwaltung'
    assert back[1][SALES_COLS.index('Gesprächsnotizen')].count('\n') >= 1                       # multi-line cell survives CSV


def test_full_view(fx):
    leads, contacts, evidence = export.full_rows(fx.db, 'b1', TODAY)
    h = leads[0]
    for col in ('Tier', 'Fit breakdown', 'Contact WEG', 'Access label Miete', 'Building manager found',
                'Call notes', 'Research gaps', 'Research status', 'Checked', 'caretaker_check',
                '5 meter_setup', '5 status', '5 evidence', '3 status', '10 association'):
        assert col in h
    row = dict(zip(h, leads[1]))
    assert row['lead_id'] == 'L1' and row['5 status'] == 'found' and row['5 meter_setup'] == 'not_remote_readable'
    assert row['7 status'] == 'not_published' and row['6 status'] == 'not_published'   # rejected only
    assert row['1 portfolio_size'] == 'ca. 2.400 (company, residential)'
    assert row['3 personal_number'] == '040 1234567-22 (direct_dial)'
    assert row['Access label WEG'] == 'WEG: Objektbetreuer, zuständig Altona, Durchwahl'
    assert row['Fit breakdown'] == 'Ablesung vor Ort +35; Abrechnung extern +15; 1.000+ Wohnungen +10; VDIV +5'
    assert len({len(r) for r in leads}) == 1
    assert [c[0] for c in contacts[1:]].count('L1') == 1 and contacts[1][1] == 'WEG'
    assert all(e[3] != 'rejected' for e in evidence[1:])
    assert {e[0] for e in evidence[1:]} == {'L1', 'L2', 'L3'}


def test_trim_quote():
    q = ' '.join(f'w{i}' for i in range(40)) + ' 2.400 Wohnungen ' + ' '.join(f'x{i}' for i in range(40))
    t = export.trim_quote(q, ['2.400'])
    assert '2.400' in t and len(t.replace('… ', '').replace(' …', '').split()) == 20
    assert export.trim_quote('kurz und gut', ['x']) == 'kurz und gut'


# ---------------------------------------------------------------- sales-test pick
def _tiered(tmp_path, n_a, n_b, n_c):
    f = Fx(tmp_path / 's.sqlite')
    for t, n in (('A', n_a), ('B', n_b), ('C', n_c)):
        for i in range(n):
            lid = f'{t}{i:02d}'
            f.lead(lid, name=f'{lid} Verwaltung')
            if t in 'AB':
                f.seg(lead=lid)
                f.fact(5, {'setup': 'not_remote_readable' if t == 'A' else 'retrofit_planned'}, lead=lid)
            if i % 2 == 0:
                f.contact(f'Person {lid}', 'building_manager', lead=lid, phone='040 9999999', phone_type='direct_dial')
    score.score_all(f.db, TODAY)
    return f


def test_select_test_leads_shares(tmp_path):
    f = _tiered(tmp_path, 10, 10, 10)
    picked = export.select_test_leads(f.db, 'b1', n=10, today=TODAY)
    assert len(picked) == 10 and len(set(picked)) == 10
    assert [p[0] for p in picked] == list('AAAAAABBBC')
    assert all(int(p[1:]) % 2 == 0 for p in picked[:5])           # named contact + phone first (5 of 10 have one)
    assert picked == export.select_test_leads(f.db, 'b1', n=10, today=TODAY)


def test_select_test_leads_shortfall(tmp_path):
    f = _tiered(tmp_path, 2, 10, 1)
    picked = export.select_test_leads(f.db, 'b1', n=10, today=TODAY)
    assert len(picked) == 10
    assert sum(p[0] == 'A' for p in picked) == 2 and sum(p[0] == 'C' for p in picked) == 1
    assert sum(p[0] == 'B' for p in picked) == 7


def test_select_test_leads_small_pool(tmp_path):
    f = _tiered(tmp_path, 1, 1, 1)
    assert sorted(export.select_test_leads(f.db, 'b1', n=40, today=TODAY)) == ['A00', 'B00', 'C00']


def test_other_contacts_column():
    an = {'lead': {'main_phone': '040 123456-0'},
          'best_contact': {'person': 'Anna Schulz'},
          'contact_access': {'c1': 100, 'c2': 80, 'c3': 60, 'c4': 15, 'c5': 50},
          'contacts': [
              {'id': 'c1', 'person': 'Anna Schulz', 'role': 'building_manager', 'role_text': 'Objektbetreuerin'},
              {'id': 'c2', 'person': 'Ben Ott', 'role': 'building_manager', 'role_text': 'WEG-Verwalter',
               'responsibility': 'Barmbek', 'phone': '0171 222', 'phone_type': 'mobile'},
              {'id': 'c3', 'person': 'Cem Kaya', 'role': 'billing_staff', 'role_text': 'Betriebskostenabrechnung',
               'phone': '040 123456-9', 'phone_type': 'other'},
              {'id': 'c4', 'person': 'Dora Lenz', 'role': 'staff', 'role_text': None},
              {'id': 'c5', 'person': 'Eva Mai', 'role': 'head_of_department', 'role_text': 'Leiterin Mietverwaltung'},
              {'id': 'c6', 'person': 'Finn Voss', 'role': 'billing_staff', 'role_text': 'Buchhaltung'},
              {'id': 'c7', 'person': 'Gia Roth', 'role': 'staff', 'role_text': None},
          ]}
    an['contact_access'].update({'c6': 40, 'c7': 10})
    lines = export.other_contacts(an).split('\n')
    # decision makers (Ben has a direct line) are listed in the contact columns, the staff are skipped there and stay here
    ranked = [c['person'] for c in export.ranked_contacts(an)]
    assert ranked[:3] == ['Eva Mai', 'Anna Schulz', 'Ben Ott'] and len(ranked) == 7
    assert [c['person'] for c in export.listed_contacts(an)] == ranked[:3]
    assert [l.split(' – ')[0] for l in lines] == ranked[3:6]


def test_full_view_context_columns(fx):
    import json
    fx.db.execute("UPDATE leads SET broker='website', broker_state='proven', broker_relation='broker_sister_pm', broker_link=? WHERE id='L1'",
                  (json.dumps({'sister': {'lead_id': 'S1', 'name': 'Schmidt HV GmbH', 'website': 'https://s-hv.de',
                                          'city': 'Hamburg'}}),))
    fx.fact(14, {'ownership': 'vc_pe_owned', 'owner': 'Buena', 'source_type': 'news', 'publisher': 'KPMG Law'},
            page=None, url='https://kpmg-law.de/x')
    fx.fact(12, {'digital': True, 'kind': 'tool', 'term': 'casavi', 'source_type': 'own_site'})
    fx.db.execute("UPDATE contacts SET email_guess=? WHERE lead_id='L1'",
                  (json.dumps({'address': 'max.m@hv.de', 'confidence': 'high', 'pattern': 'first.last'}),))
    score.score_lead(fx.db, 'L1', TODAY)                    # the score step runs before the export
    leads, contacts, evidence = export.full_rows(fx.db, 'b1', TODAY)
    row = dict(zip(leads[0], leads[1 + [r[leads[0].index('lead_id')] for r in leads[1:]].index('L1')]))
    assert row['Tier'] == 'D' and row['Forced tier'] == 'broker'        # broker wins over VC/PE
    assert row['Broker relation'] == 'broker_sister_pm: Schmidt HV GmbH | https://s-hv.de | Hamburg | Lead S1'
    assert row['Owner'].startswith('vc_pe_owned: Buena (Quelle: KPMG Law') and 'kpmg-law.de/x' in row['Owner']
    assert row['Digital'] == 'yes: casavi'
    assert row['E-Mail (geraten)'] == 'max.m@hv.de (geraten, hoch; Muster: first.last)'
    assert any(e[1] == '14 ownership' and e[2] == 'vc_pe_owned: Buena [news, KPMG Law]' for e in evidence)
    gi = contacts[0].index('E-Mail (geraten)')
    assert any(c[0] == 'L1' and c[gi].startswith('max.m@hv.de (geraten') for c in contacts[1:])


def _cell(an, col):
    return dict(zip(SALES_COLS, export.sales_row(an)))[col]


def _an(fx, **context):
    an = export._view(fx.db, 'L1', TODAY)
    an['context'] = {**(an.get('context') or {}), **context}
    return an


def test_sales_weitere_staedte_excludes_hq_city(fx):
    W = 'Weitere Städte'
    assert _cell(_an(fx, other_cities=[]), W) == ''
    assert _cell(_an(fx, other_cities=['Lübeck', 'Elmshorn']), W) == '2: Lübeck, Elmshorn'
    hq = {'postcode': '50667', 'city': 'Köln', 'url': 'https://x.de/impressum', 'quote': 'q'}
    assert _cell(_an(fx, hq=hq, other_cities=['Hamburg']), 'Adresse').endswith('22765 Hamburg')     # always the discovery address
    assert _cell(_an(fx, hq=hq, other_cities=['Köln']), W) == '1: Köln'
    assert _cell(_an(fx, hq=None, other_cities=[]), 'Adresse').endswith(' '.join(
        x for x in (fx_lead(fx, 'postcode'), fx_lead(fx, 'city')) if x))


def fx_lead(fx, col):
    return (export._view(fx.db, 'L1', TODAY)['lead'].get(col) or '').strip()


def test_sales_owner_and_events(fx):
    own = {'v': {'ownership': 'vc_pe_owned', 'owner': 'Cotinga', 'source_type': 'own_site'}, 'url': 'https://x.de'}
    cell = _cell(_an(fx, owner=own, parent=None), 'Muttergesellschaft / Gruppe')
    assert cell.startswith('VC/PE-Eigentümer: Cotinga (') and 'https://' not in cell
    grp = {'v': {'ownership': 'group', 'owner': 'meravis', 'source_type': 'own_site'}, 'url': 'https://x.de'}
    assert _cell(_an(fx, owner=grp, parent=None), 'Muttergesellschaft / Gruppe').startswith('Gruppe: meravis (')
    assert _cell(_an(fx, owner=None, parent=None), 'Muttergesellschaft / Gruppe') == ''
    ev = lambda e, d: {'v': {'event': e, 'date': d, 'source_type': 'register', 'publisher': 'handelsregister.de'},
                       'url': 'https://h.de'}
    cell = _cell(_an(fx, events=[ev('merger', '2025-03'), ev('new_managing_director', '2024-08')]), 'Ereignisse')
    assert cell.split('\n') == ['Fusion 03/2025 (Quelle: handelsregister.de, 03/2025)',
                                 'Neuer GF 08/2024 (Quelle: handelsregister.de, 08/2024)']
    assert _cell(_an(fx, events=[]), 'Ereignisse') == ''


def test_sales_verband_join(fx):
    fx.fact(10, {'association': 'BFW'}, lead='L1', url='https://a.de/bfw')
    fx.fact(10, {'association': 'VDIV'}, lead='L1', url='https://a.de/v2')
    fx.fact(10, {'association': 'GdW'}, lead='L1', status='rejected')
    assert _cell(_an(fx), 'Verband') == 'VDIV; BFW'


def test_sales_contact_columns(fx):
    an = _an(fx)
    c = an['best_contact']
    c['email_guess'] = '{"address": "a.schulz@muster-hv.de", "confidence": "high", "pattern": "first.last"}'   # old rows
    c['linkedin'] = 'https://linkedin.com/in/anna'
    an['channels'] = [{'kind': 'email', 'label': 'direct', 'value': 'anna@muster-hv.de', 'contact_id': c['id']},
                      {'kind': 'email', 'label': 'direct', 'value': 'other@muster-hv.de', 'contact_id': 'X'}]
    assert _cell(an, 'E-Mail (geraten)') == 'a.schulz@muster-hv.de (geraten, hoch; Muster: first.last)'
    assert _cell(an, 'E-Mail direkt') == 'anna@muster-hv.de (direkt)'
    assert _cell(an, 'LinkedIn') == 'https://linkedin.com/in/anna'
    assert _cell(an, 'Verwaltungsart') == 'WEG' and _cell(an, 'Zuständigkeit') == 'Altona'
    c.update(mgmt_type=None, responsibility=None)
    assert _cell(an, 'Verwaltungsart') == 'alle' and _cell(an, 'Zuständigkeit') == ''


def test_events_dedup_same_type_same_year(fx):
    ev = lambda e, d: {'v': {'event': e, 'date': d, 'source_type': 'register', 'publisher': 'h.de'}, 'url': 'https://h.de'}
    cell = _cell(_an(fx, events=[ev('merger', '2024-08'), ev('merger', '2024-06'), ev('merger', '2024'),
                                 ev('merger', '2023-05'), ev('new_managing_director', '2024-08')]), 'Ereignisse')
    assert cell.split('\n') == ['Fusion 08/2024 (Quelle: h.de, 08/2024)', 'Fusion 05/2023 (Quelle: h.de, 05/2023)',
                                'Neuer GF 08/2024 (Quelle: h.de, 08/2024)']
    assert _cell(_an(fx, events=[ev('merger', None), ev('merger', None)]), 'Ereignisse').count('\n') == 0


def test_other_contacts_ceo_before_caretaker():
    an = {'lead': {'main_phone': '040 1'}, 'best_contact': {'person': 'Best'},
          'contact_access': {'c1': 45, 'c2': 100},
          'contacts': [
              {'id': 'c1', 'person': 'Chef Egon', 'role': 'CEO_owner', 'role_text': 'Geschäftsführer'},
              {'id': 'c2', 'person': 'Hans Wart', 'role': 'building_manager', 'role_text': 'Hauswart',
               'phone': '0171 1', 'phone_type': 'mobile'}]}
    assert [c['person'] for c in export.ranked_contacts(an)] == ['Chef Egon', 'Hans Wart']     # caretaker last, though Access 100


def test_muttergesellschaft_column(fx):
    P = 'Muttergesellschaft / Gruppe'
    parent = {'name': 'MVGM Holding Deutschland GmbH', 'city': 'Frankfurt am Main', 'postcode': '60313', 'url': 'u'}
    assert _cell(_an(fx, parent=parent, owner=None), P) == 'MVGM Holding Deutschland GmbH, Frankfurt am Main'
    grp = {'v': {'ownership': 'group', 'owner': 'meravis', 'source_type': 'own_site'}, 'url': 'https://x.de'}
    same = {'v': {'ownership': 'group', 'owner': 'MVGM Holding', 'source_type': 'own_site'}, 'url': 'https://x.de'}
    ind = {'v': {'ownership': 'independent', 'owner': 'Fam. X', 'source_type': 'own_site'}, 'url': 'https://x.de'}
    assert _cell(_an(fx, parent=None, owner=grp), P).startswith('Gruppe: meravis (')
    assert _cell(_an(fx, parent=parent, owner=same), P) == 'MVGM Holding Deutschland GmbH, Frankfurt am Main'
    both = _cell(_an(fx, parent=parent, owner=grp), P).split('\n')
    assert both[0] == 'MVGM Holding Deutschland GmbH, Frankfurt am Main' and both[1].startswith('Gruppe: meravis (')
    assert _cell(_an(fx, parent=None, owner=ind), P).startswith('Unabhängig: Fam. X')
    assert _cell(_an(fx, parent=None, owner=None), P) == ''


def test_kpi_columns_mappings(fx):
    fx.lead('K1', name='Kpi Verwaltung')
    r = _kpi_row(fx, 'K1')
    assert [r[c] for c in ('Ablesung', 'Abrechnung', 'Messdienst', 'Vertragsende', 'Software')] == [''] * 5
    fx.meter('remote_readable', lead='K1')
    fx.billing('external_provider', provider='Techem', lead='K1')
    fx.contract('end_date', '2027-06-30', lead='K1')
    fx.erp('Aareon Wodis', lead='K1')
    r = _kpi_row(fx, 'K1')
    assert (r['Ablesung'], r['Abrechnung'], r['Messdienst'], r['Vertragsende'], r['Software']) == (
        'fernablesbar', 'extern', 'Techem', '06/2027', 'Aareon Wodis')


@pytest.mark.parametrize('setup,exp', [('not_remote_readable', 'vor Ort'), ('remote_readable', 'fernablesbar'),
                                       ('retrofit_planned', 'Umrüstung geplant')])
def test_kpi_meter_values(fx, setup, exp):
    fx.lead('K1', name='Kpi')
    fx.meter(setup, lead='K1')
    assert _kpi_row(fx, 'K1')['Ablesung'] == exp


def test_kpi_meter_conflict_takes_on_site(fx):
    fx.lead('K1', name='Kpi')
    fx.meter('remote_readable', lead='K1')
    fx.meter('not_remote_readable', lead='K1')
    assert _kpi_row(fx, 'K1')['Ablesung'] == 'vor Ort'


@pytest.mark.parametrize('b,exp', [('in_house', 'intern'), ('external_provider', 'extern'), ('mixed', 'gemischt')])
def test_kpi_billing_values(fx, b, exp):
    fx.lead('K1', name='Kpi')
    fx.billing(b, lead='K1')
    assert _kpi_row(fx, 'K1')['Abrechnung'] == exp


def test_kpi_billing_disagreement_is_mixed(fx):
    fx.lead('K1', name='Kpi')
    fx.billing('in_house', lead='K1')
    fx.billing('external_provider', provider='ista', lead='K1')
    r = _kpi_row(fx, 'K1')
    assert r['Abrechnung'] == 'gemischt' and r['Messdienst'] == 'ista'


def test_kpi_provider_prefers_kpi6_and_skips_in_house(fx):
    fx.lead('K1', name='Kpi')
    fx.billing('external_provider', provider='ista', lead='K1')
    fx.provider('Brunata-Metrona', lead='K1')
    assert _kpi_row(fx, 'K1')['Messdienst'] == 'Brunata-Metrona'
    fx.lead('K2', name='Kpi2')
    fx.provider('intern', lead='K2')
    assert _kpi_row(fx, 'K2')['Messdienst'] == ''


@pytest.mark.parametrize('sig,d,exp', [('end_date', '2027-06-30', '06/2027'), ('end_date', '2027', '2027'),
                                       ('switch_intent', None, 'Wechsel angekündigt'),
                                       ('tender', None, 'Ausschreibung'),
                                       ('end_date', '2020-01-01', '')])      # expired -> empty
def test_kpi_contract_values(fx, sig, d, exp):
    fx.lead('K1', name='Kpi')
    fx.contract(sig, d, lead='K1')
    assert _kpi_row(fx, 'K1')['Vertragsende'] == exp


def test_kpi_historical_facts_stay_empty(fx):
    fx.lead('K1', name='Kpi')
    fx.meter('not_remote_readable', lead='K1', historical=1)
    fx.billing('in_house', lead='K1', historical=1)
    fx.erp('Wodis', lead='K1', historical=1)
    r = _kpi_row(fx, 'K1')
    assert (r['Ablesung'], r['Abrechnung'], r['Software']) == ('', '', '')


def test_kpi_columns_sit_after_wohnungen():
    h = export.SALES_HEADER
    i = h.index('Wohnungen')
    assert h[i + 1:i + 6] == ['Ablesung', 'Abrechnung', 'Messdienst', 'Vertragsende', 'Software']
    assert 'Muttergesellschaft / Gruppe' in h and 'Eigentümer / Gruppe' not in h


def _kpi_row(fx, lead):
    return dict(zip(SALES_COLS, export.sales_row(export._view(fx.db, lead, TODAY))))


# ---------------------------------------------------------------- final export per Bundesland (M12 + R1)
def _final_fx(fx):
    from lead_scraper import geo
    geo.ensure(fx.db)
    fx.db.execute("INSERT INTO municipalities(ags,name,slug,state,county_ags,county,population,wave,batch_no,ord) "
                  "VALUES('02000000','Hamburg','b1','Hamburg','02000','Hamburg',1800000,1,1,1)")
    fx.lead('X1', name='Duplikat GmbH', excluded='duplicate of L1', cluster_id='L1')
    fx.lead('X2', name='Büro Nord', excluded='office of L1', cluster_id='L1')
    fx.lead('X3', name='Zweig GmbH', excluded='branch_of', cluster_id='L2', exclusion_evidence='branch of lead L2 (Binnen)')
    fx.lead('X4', name='Leer GmbH', excluded='no_information', exclusion_evidence='no website, phone or e-mail')
    fx.lead('Y1', name='Woanders Verwaltung', batch='nirgends', state='Bayern')
    fx.lead('Y2', name='Irgendwo', batch='nirgends', state=None, excluded='closed')
    fx.db.commit()


def test_state_partition_and_excluded_labels(fx):
    _final_fx(fx)
    parts = export.partition(fx.db)
    assert set(parts) == {'Hamburg', 'Bayern', 'Unbekannt'} and len(parts['Hamburg']['ids']) == 4
    names = {r[0]: r[1] for r in fx.db.execute('SELECT id,name FROM leads')}
    rows_ = export.excluded_rows(parts['Hamburg']['excluded'], names, export.state_map(fx.db))
    by = {r[11]: r for r in rows_[1:]}
    assert by['X1'][6] == 'Dublette von Alster Verwaltung' and by['X1'][7] == 'duplicate of' and by['X1'][10] == 'L1'
    assert by['X2'][6] == 'Büro / Niederlassung von Alster Verwaltung'
    assert by['X3'][6] == 'Zweigstelle von Binnen Immobilien'
    assert by['X4'][6].startswith('Keine Information') and by['X4'][8] == 'no website, phone or e-mail'


def test_final_export_writes_all_leads_and_tiers_per_state(fx, tmp_path):
    import openpyxl
    _final_fx(fx)
    out = tmp_path / 'final'
    logs = []
    rep = export.final_export(fx.db, out, today=TODAY, monday=None, log=logs.append)
    assert rep['states']['Hamburg']['leads'] == 4 and rep['states']['Bayern']['leads'] == 1
    nx = rep['states']['Hamburg']['excluded']
    assert nx >= 4 and rep['totals']['leads'] == 5
    assert sum(rep['states']['Hamburg']['tiers'].values()) == 4 and (out / 'counts.csv').exists()
    wb = openpyxl.load_workbook(out / 'hamburg.xlsx')
    assert wb.sheetnames == ['Sales', 'Contacts', 'Evidence', 'Full', 'Excluded', 'Erklärung']
    assert wb['Sales'].max_row == 5 and wb['Excluded'].max_row == nx + 1
    sales = [c.value for c in wb['Sales'][1]]
    assert sales[:5] == ['Tier', 'Firma', 'Rechtsform', 'monday', 'Adresse'] and 'Alle Kontakte' in sales
    assert wb['Contacts']['B1'].value == 'Firma'
    for tab in ('sales', 'contacts', 'evidence', 'full', 'excluded', 'erklaerung'):
        assert (out / f'hamburg-{tab}.csv').exists()
    assert (out / 'unbekannt.xlsx').exists() and any('Hamburg' in l for l in logs)


def test_final_export_dry_run_writes_nothing_and_states_filter(fx, tmp_path):
    _final_fx(fx)
    out = tmp_path / 'final'
    rep = export.final_export(fx.db, out, states=['hamburg'], dry_run=True, log=lambda *a: None)
    assert not out.exists() and rep['states']['Hamburg']['cells_estimated'] > 0 and 'Bayern' not in rep['states']


def test_sheets_limits_warn():
    from lead_scraper import xlsx
    assert xlsx.sheet_limits({'T': [['a'], ['x' * 60000]]}) and not xlsx.sheet_limits({'T': [['a'], ['b']]})
    big = {'T': [['c'] * 1000] * 10_001}
    assert any('10,000,000' in w for w in xlsx.sheet_limits(big))


def _ranked_an(contacts, guesses=None, channels=None):
    cs = [{'id': f'c{i}', 'person': p, 'role': r, 'role_text': t, **(guesses or {}).get(p, {})}
          for i, (p, r, t) in enumerate(contacts)]
    return {'lead': {'main_phone': '040 1'}, 'best_contact': cs[0], 'contact_access': {}, 'contacts': cs,
            'channels': channels or []}


def test_ranked_contacts_hierarchy_order():
    an = _ranked_an([('Bea Bill', 'billing_staff', 'Abrechnung'), ('Hanna Hauswart', 'staff', 'Hauswart'),
                     ('Bo Bau', 'building_manager', 'Objektbetreuer'), ('Dora Dep', 'head_of_department', 'Leiterin Verwaltung'),
                     ('Vera Vorstand', 'CEO_owner', 'Vorstand'), ('Gero Geschaeftsf', 'CEO_owner', 'Geschäftsführer'),
                     ('Ida Inhaber', 'CEO_owner', 'Inhaberin'), ('Pia Prokura', 'CEO_owner', 'Prokuristin')])
    assert [c['person'] for c in export.ranked_contacts(an)] == [
        'Ida Inhaber', 'Gero Geschaeftsf', 'Vera Vorstand', 'Pia Prokura', 'Dora Dep', 'Bo Bau', 'Bea Bill', 'Hanna Hauswart']


def test_sales_contact_columns_aligned_capped_guess_only_in_guess_column(fx):
    ids = {}
    for p, r, t in [('Gero Geschaeftsf', 'CEO_owner', 'Geschäftsführer'), ('Dora Dep', 'head_of_department', 'Leiterin'),
                    ('Bo Bau', 'building_manager', 'Objektbetreuer'), ('Bea Bill', 'billing_staff', 'Abrechnung'),
                    ('Bert Betreuer', 'building_manager', 'Objektbetreuer')]:
        ids[p] = fx.contact(p, r, role_text=t)
    fx.db.execute('UPDATE contacts SET email_guess=? WHERE id=?',
                  ('{"address": "g.geschaeftsf@muster-hv.de", "confidence": "single", "examples": 1}', ids['Gero Geschaeftsf']))
    fx.db.execute('UPDATE contacts SET email_guess=? WHERE id=?',
                  ('{"address": "d.dep@muster-hv.de", "confidence": "multi", "examples": 3}', ids['Dora Dep']))
    anna = fx.db.execute("SELECT id FROM contacts WHERE person='Anna Schulz'").fetchone()[0]   # fixture contact, building manager
    fx.chan(anna, 'anna.schulz@muster-hv.de')
    an = export._view(fx.db, 'L1', TODAY)
    row = dict(zip(SALES_COLS, export.sales_row(an)))
    order = [c['person'] for c in export.ranked_contacts(an)]
    assert len(order) == 6 and order[:2] == ['Gero Geschaeftsf', 'Dora Dep'] and 'Bert Betreuer' in order   # hierarchy order
    cols = {k: row[k].split('\n') for k in ('Ansprechpartner', 'Rolle', 'Verwaltungsart', 'Zuständigkeit', 'Telefon direkt',
                                            'E-Mail direkt', 'E-Mail (geraten)')}
    assert cols['Ansprechpartner'] == order[:5]                                  # 5-person cap
    assert all(len(v) == 5 for v in cols.values())                               # lines aligned across columns
    assert cols['Rolle'][:2] == ['Geschäftsführer', 'Leiterin']
    i_gero, i_anna = 0, order.index('Anna Schulz')
    assert cols['E-Mail (geraten)'][i_gero] == 'g.geschaeftsf@muster-hv.de (geraten, 1 Beispiel)'
    assert cols['E-Mail (geraten)'][1] == 'd.dep@muster-hv.de (geraten)' and cols['E-Mail (geraten)'][2] == export.NO_VALUE
    assert cols['E-Mail direkt'][i_anna] == 'anna.schulz@muster-hv.de (direkt)'
    assert cols['E-Mail direkt'][i_gero] == export.NO_VALUE
    assert row['LinkedIn'] == ''                                                  # nobody has one: empty cell
    assert row['Weitere Kontakte'].startswith(order[5])                   # rank 6
    assert 'Ansprechpartner 2' not in row and not any('(geraten' in v for v in row['E-Mail direkt'].split('\n'))


def test_sales_contact_cells_no_contacts_empty(fx):
    fx.db.execute('DELETE FROM contacts')
    row = dict(zip(SALES_COLS, export.sales_row(export._view(fx.db, 'L1', TODAY))))
    assert all(row[k] == '' for k in ('Ansprechpartner', 'Rolle', 'Verwaltungsart', 'Zuständigkeit', 'Telefon direkt',
                                      'E-Mail direkt', 'E-Mail (geraten)', 'LinkedIn'))


def test_email_guess_text_labels():
    assert export.email_guess_text('{"address": "a@b.de", "confidence": "single", "examples": 1}') == 'a@b.de (geraten, 1 Beispiel)'
    assert export.email_guess_text('{"address": "a@b.de", "confidence": "multi", "examples": 2}') == 'a@b.de (geraten)'
    assert export.email_guess_text('{"address": "a@b.de", "confidence": "single", "examples": 1, "basis": "rule", "rule_classes": ["hyphen"]}') \
        == 'a@b.de (geraten, 1 Beispiel, Bindestrich-Regel)'
    assert export.email_guess_text('{"address": "a@b.de", "confidence": "multi", "basis": "rule", "rule_classes": ["umlaut", "sz"]}') \
        == 'a@b.de (geraten, Umlaut-Regel, ß-Regel)'
    assert export.email_guess_text('{"address": "a@b.de", "confidence": "multi", "basis": "rule", "rule_classes": ["hyphen"], "unsure": true, "alt_address": "a@c.de"}') \
        == 'a@b.de (geraten, Bindestrich-Regel unsicher; Alternative: a@c.de)'
    assert export.email_guess_text('{"address": "a@b.de", "confidence": "multi", "basis": "domain", "rule_classes": []}') == 'a@b.de (geraten)'
    assert export.email_guess_text(None) == ''


def test_email_guess_text_no_example_fallback():
    base = '{"address": "a@b.de", "confidence": "fallback", "basis": "rule", "no_example": true, "unsure": true, "rule_classes": %s}'
    assert export.email_guess_text(base % '[]') == 'a@b.de (geraten, unsicher, kein Beispiel)'
    assert export.email_guess_text(base % '["umlaut"]') == 'a@b.de (geraten, unsicher, kein Beispiel, Umlaut-Regel)'


def test_linkedin_unsure_label(fx):
    an = _an(fx)
    c = an['best_contact']
    c['linkedin'] = 'https://linkedin.com/in/anna'
    assert export.linkedin_text(c) == 'https://linkedin.com/in/anna'
    c['linkedin_unsure'] = 1
    assert export.linkedin_text(c) == 'https://linkedin.com/in/anna (unsicher)'
    assert _cell(an, 'LinkedIn') == 'https://linkedin.com/in/anna (unsicher)'
    c['linkedin'] = ''
    assert export.linkedin_text(c) == ''


def test_legal_form_text_only_from_name():
    f = export.legal_form_text
    assert f('Muster Hausverwaltung GmbH') == 'GmbH' and f('Muster GmbH & Co. KG') == 'GmbH & Co. KG'
    assert f('Muster UG (haftungsbeschränkt)') == 'UG (haftungsbeschränkt)' and f('Muster Wohnbau eG') == 'eG'
    assert f('Muster Verwaltung mbH / Muster AG') == 'mbH / AG' and f('Muster e.V.') == 'e.V.'
    assert f('Muster Hausverwaltung') == '' and f('Magdeburg Immobilien') == '' and f('') == '' and f(None) == ''


def test_address_and_digital_text():
    an = {'lead': {'street': 'Beispielweg 1', 'postcode': '22765', 'city': 'Hamburg'}}
    assert export.address_text(an) == 'Beispielweg 1, 22765 Hamburg'
    assert export.address_text({'lead': {'street': '', 'postcode': '22765', 'city': 'Hamburg'}}) == '22765 Hamburg'
    mk = lambda t, k: {'v': {'term': t, 'kind': k}}
    cx = {'context': {'digital_all': [mk('Digitalisierung', 'wording'), mk('Mieter-App', 'tool'), mk('Mieter-App', 'tool'),
                                      mk('Eigentümerportal', 'tool'), mk('papierlos', 'process')]}}
    assert export.digital_text(cx) == 'ja: Mieter-App, Eigentümerportal, papierlos'
    assert export.digital_text({'context': {'digital_all': []}}) == '' and export.digital_text({}) == ''


def _direct_an(rows):
    """rows: (person, role, text, direct) -> an with contacts; direct = personal phone."""
    cs = [{'id': f'c{i}', 'person': p, 'role': r, 'role_text': t, 'phone': '0171 5550199' if d else None,
           'phone_type': 'direct_dial' if d else None} for i, (p, r, t, d) in enumerate(rows)]
    return {'lead': {'main_phone': '040 1'}, 'contact_access': {}, 'contacts': cs, 'channels': []}


def test_listed_contacts_staff_only_without_direct_decision_maker():
    names = lambda an: [c['person'] for c in export.listed_contacts(an)]
    # decision maker without direct contact: staff with direct contact follow, staff without are left out
    an = _direct_an([('Gero G', 'CEO_owner', 'Geschäftsführer', False), ('Bea Bill', 'billing_staff', 'Abrechnung', True),
                     ('Sam Staff', 'staff', 'Sachbearbeiter', False)])
    assert names(an) == ['Gero G', 'Bea Bill']
    # a decision maker with direct contact: staff skipped
    an = _direct_an([('Gero G', 'CEO_owner', 'Geschäftsführer', True), ('Bea Bill', 'billing_staff', 'Abrechnung', True)])
    assert names(an) == ['Gero G']
    assert [c['person'] for c in export.other_contacts_list(an)] == ['Bea Bill']
    # no decision maker at all: staff with direct contact alone; staff without: nobody listed
    assert names(_direct_an([('Bea Bill', 'billing_staff', 'Abrechnung', True), ('Sam S', 'staff', 'x', False)])) == ['Bea Bill']
    assert names(_direct_an([('Sam S', 'staff', 'x', False)])) == []
    # a guess or a LinkedIn link is no direct contact
    an = _direct_an([('Bea Bill', 'billing_staff', 'Abrechnung', False)])
    an['contacts'][0].update(email_guess='{"address": "b@x.de"}', linkedin='https://linkedin.com/in/x')
    assert names(an) == []
    # cap of 5 in all
    an = _direct_an([(f'P{i}', 'building_manager', 'Objektbetreuer', False) for i in range(4)]
                    + [(f'S{i}', 'staff', 'x', True) for i in range(4)])
    assert len(names(an)) == 5


def test_context_cells_broker_text_per_state(fx):
    from lead_scraper import score
    fx.seg()
    fx.db.execute("UPDATE leads SET broker='website', broker_state='suspect', broker_relation='broker_only' WHERE id='L1'")
    assert export.context_cells(score.analyse(fx.db, 'L1', TODAY))[5].startswith('Makler-Hinweis, nicht bestätigt (broker_only)')
    fx.db.execute("UPDATE leads SET broker_state='proven' WHERE id='L1'")
    assert export.context_cells(score.analyse(fx.db, 'L1', TODAY))[5] == 'broker_only'
    fx.db.execute("UPDATE leads SET broker_state='suspect' WHERE id='L1'")
    fx.db.execute("DELETE FROM facts")
    fx.db.execute("UPDATE leads SET name='Muster Makler GmbH' WHERE id='L1'")
    an = score.analyse(fx.db, 'L1', TODAY)
    assert an['tier_d'] == 'non_manager' and export.context_cells(an)[5].startswith('kein Verwalter nachgewiesen, Makler-Hinweis unklar')
