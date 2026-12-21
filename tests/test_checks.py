"""Offline tests for lead_scraper.checks (quote location, slicing and the PLAN section 6 rules)."""
from datetime import date

from lead_scraper.checks import (NONTARGET_TERMS, Ctx, Page, canon_erp, check_contact, check_fact, check_output, dates_in, locate,
                                 numbers_in, slice_unit, unit_words)

TODAY = date(2026, 12, 2)


def page(ref='p1', kind='services', url='https://x.de/leistungen', page_date=None, **blocks):
    return Page(ref, 'pid-' + ref, url, kind, page_date, dict(blocks), list(blocks))


def ctx(*pages, main_phone='040 123456-0', caretaker=None):
    return Ctx(lead={'id': 'L1', 'main_phone': main_phone, 'caretaker_check': caretaker},
               pages={p.ref: p for p in pages}, today=TODAY)


def fact(kpi, ref, quote, **kw):
    base = dict(kpi=kpi, ref=ref, quote=quote, number=None, qualifier=None, unit_type=None, scope=None,
                geography=None, segment=None, setup=None, building_group=None, provider=None, signal=None,
                date=None, billing=None, association=None)
    base.update(kw)
    return base


def contact(person, ref, quote, **kw):
    base = dict(person=person, role='building_manager', role_text=None, mgmt_type=None, responsibility=None,
                phone=None, phone_type=None, email=None, owner_is_manager=False, ref=ref, quote=quote)
    base.update(kw)
    return base


# ------------------------------------------------------------------ location and slicing
def test_locate_normalises_whitespace_quotes_and_case():
    block = 'Wir sind „Ihr Partner“ in\n  Hamburg – seit 1990.'
    s, e, m = locate(block, '"ihr partner" in Hamburg - seit 1990')
    assert m == 'exact' and block[s:e].startswith('Ihr Partner') and block[s:e].endswith('1990')


def test_locate_fuzzy_needs_high_overlap():
    block = 'Unsere Hausverwaltung betreut seit vielen Jahren zahlreiche Wohnanlagen in Altona und Eimsbüttel.'
    assert locate(block, 'Unsere Hausverwaltung betreut seit vielen Jahren zahlreiche Wohnanlagen in Altona, Eimsbüttel')[2] == 'fuzzy'
    assert locate(block, 'Unsere Hausverwaltung betreut seit 1990 zahlreiche Wohnanlagen in Altona und Eimsbüttel') is None
    assert locate(block, 'Hausverwaltung betreut seit Jahren Wohnanlagen in Wandsbek und Harburg') is None
    assert locate(block, 'Wir verwalten 4.000 Wohnungen in ganz Hamburg und Umgebung seit Jahren') is None
    assert locate(block, 'betreut seit 1990 ...') is None   # ellipses never match


def test_slice_sentence_keeps_abbreviations_and_numbers():
    block = ('Die Firma wurde 1990 gegründet. Wir verwalten ca. 1.200 Wohneinheiten in Hamburg, '
             'z. B. in Altona. Außerdem bieten wir Vermietung an.')
    s, e, _ = locate(block, 'ca. 1.200 Wohneinheiten')
    assert slice_unit(block, s, e) == 'Wir verwalten ca. 1.200 Wohneinheiten in Hamburg, z. B. in Altona.'


def test_slice_list_item_and_table_row():
    block = 'Leistungen:\n• WEG-Verwaltung\n• Mietverwaltung für Zinshäuser\n• Vermietung'
    s, e, _ = locate(block, 'Mietverwaltung')
    assert slice_unit(block, s, e) == 'Mietverwaltung für Zinshäuser'
    row = 'Anna Schmidt | Objektbetreuung Altona | 040 123456-23'
    s, e, _ = locate(row, 'Anna Schmidt')
    assert slice_unit(row, s, e) == 'Anna Schmidt'          # cells split by |
    row2 = 'Anna Schmidt, Objektbetreuung Altona, Tel. 040 123456-23\nBernd Meier, Buchhaltung, Tel. 040 123456-40'
    s, e, _ = locate(row2, 'Anna Schmidt')
    assert slice_unit(row2, s, e) == 'Anna Schmidt, Objektbetreuung Altona, Tel. 040 123456-23'


def test_slice_caps_at_50_words():
    block = ' '.join(f'wort{i}' for i in range(120)) + ' Wir verwalten 500 Wohnungen ' + ' '.join(f'x{i}' for i in range(80))
    s, e, _ = locate(block, 'Wir verwalten 500 Wohnungen')
    out = slice_unit(block, s, e)
    assert 'Wir verwalten 500 Wohnungen' in out and len(out.split()) <= 50


def test_numbers_and_dates():
    assert [n for n, _, _ in numbers_in('ca. 1.200 Wohnungen und 35 Stellplätze')] == [1200, 35]
    d = dates_in('Der Vertrag endet am 30.06.2027.')
    assert {'2027', '2027-06', '2027-06-30'} <= d
    assert '2027-06' in dates_in('Umstellung im Juni 2027')


# ------------------------------------------------------------------ fact rules
def test_quote_not_in_block_rejected():
    c = ctx(page(b1='Wir verwalten 300 Wohnungen.'))
    r = check_fact(fact(1, 'p1:b1', 'Wir verwalten 3.000 Wohnungen', number=3000, qualifier='exact'), c)
    assert r['status'] == 'rejected' and r['reason'] == 'quote not found in block'
    r = check_fact(fact(1, 'p1:b9', 'Wir verwalten 300 Wohnungen', number=300, qualifier='exact'), c)
    assert r['reason'].startswith('unknown block')


def test_portfolio_ok_and_number_must_be_in_quote():
    c = ctx(page(b1='Heute verwalten wir ca. 1.200 Wohneinheiten in Hamburg und Umgebung.'))
    r = check_fact(fact(1, 'p1:b1', 'ca. 1.200 Wohneinheiten', number=1200, qualifier='approx', scope='company',
                        geography='Hamburg'), c)
    assert r['status'] == 'found'
    assert r['value'] == {'number': 1200, 'qualifier': 'approx', 'unit_type': 'residential', 'scope': 'company',
                          'geography': 'Hamburg'}
    assert r['quote'] == 'Heute verwalten wir ca. 1.200 Wohneinheiten in Hamburg und Umgebung.'
    r = check_fact(fact(1, 'p1:b1', 'ca. 1.200 Wohneinheiten', number=1500, qualifier='approx'), c)
    assert r['status'] == 'rejected' and r['reason'] == 'number not in quote'


def test_parking_spaces_and_commercial_rejected():
    c = ctx(page(b1='Wir betreuen 1.200 Wohnungen und 300 Stellplätze.', b2='Wir verwalten 80 Gewerbeeinheiten.',
                 b3='Wir verwalten 120 Objekte in Hamburg.'))
    ok = check_fact(fact(1, 'p1:b1', 'Wir betreuen 1.200 Wohnungen', number=1200, qualifier='exact'), c)
    assert ok['status'] == 'found'
    r = check_fact(fact(1, 'p1:b1', '300 Stellplätze', number=300, qualifier='exact'), c)
    assert r['reason'] == 'parking spaces/garages are not flats'
    r = check_fact(fact(1, 'p1:b2', 'Wir verwalten 80 Gewerbeeinheiten', number=80, qualifier='exact'), c)
    assert r['reason'] == 'commercial units only'
    r = check_fact(fact(1, 'p1:b3', 'Wir verwalten 120 Objekte', number=120, qualifier='exact'), c)
    assert r['reason'] == 'buildings/objects are not flats'


def test_mixed_units_and_group_scope():
    c = ctx(page(b1='Die Unternehmensgruppe verwaltet über 5.000 Wohn- und Gewerbeeinheiten.',
                 b2='Bundesweit verwalten wir an unseren Standorten 9.000 Einheiten.'))
    r = check_fact(fact(1, 'p1:b1', 'über 5.000 Wohn- und Gewerbeeinheiten', number=5000, qualifier='at_least',
                        scope='company'), c)
    assert r['status'] == 'found' and r['value']['unit_type'] == 'mixed' and r['value']['scope'] == 'group'
    r = check_fact(fact(1, 'p1:b2', '9.000 Einheiten', number=9000, qualifier='exact', scope='company'), c)
    assert r['value']['scope'] == 'region' and r['value']['unit_type'] == 'unspecified'


def test_smoke_detectors_are_never_meters():
    c = ctx(page(b1='Die jährliche Wartung der Rauchwarnmelder erfolgt durch die Firma Techem.',
                 b2='Ablesung der Heizkostenverteiler und Wartung der Rauchwarnmelder durch Techem.'))
    r = check_fact(fact(6, 'p1:b1', 'Wartung der Rauchwarnmelder erfolgt durch die Firma Techem', provider='Techem'), c)
    assert r['status'] == 'rejected' and 'Rauchwarnmelder' in r['reason']
    r = check_fact(fact(6, 'p1:b2', 'Ablesung der Heizkostenverteiler und Wartung der Rauchwarnmelder durch Techem',
                        provider='Techem'), c)
    assert r['status'] == 'found' and r['value'] == {'provider': 'Techem'}


def test_provider_in_privacy_notice_or_example_list_is_indirect():
    priv = page('p2', kind='other', url='https://x.de/datenschutz',
                b1='Empfänger Ihrer Daten sind Messdienstleister wie die Techem GmbH.')
    ex = page('p3', b1='Die Heizkostenabrechnung erstellen Messdienste, z. B. ista oder Techem.')
    c = ctx(priv, ex)
    r = check_fact(fact(6, 'p2:b1', 'Messdienstleister wie die Techem GmbH', provider='Techem GmbH'), c)
    assert r['status'] == 'found_indirect' and 'privacy' in r['reason'] and r['value']['provider'] == 'Techem'
    r = check_fact(fact(6, 'p3:b1', 'Messdienste, z. B. ista oder Techem', provider='ista'), c)
    assert r['status'] == 'found_indirect' and 'example' in r['reason']


def test_billing_and_same_quote_provider_note():
    c = ctx(page(b1='Die Heizkostenabrechnung erfolgt durch Techem.'))
    out = {'facts': [fact(8, 'p1:b1', 'Heizkostenabrechnung erfolgt durch Techem', billing='external_provider',
                          provider='Techem'),
                     fact(6, 'p1:b1', 'Heizkostenabrechnung erfolgt durch Techem', provider='Techem')],
           'contacts': [], 'website_check': None}
    acc, rej = check_output(out, c)
    assert not rej
    b = next(a for a in acc if a['kpi'] == 8)
    p = next(a for a in acc if a['kpi'] == 6)
    assert b['value'] == {'billing': 'external_provider', 'provider': 'Techem'} and b['status'] == 'found'
    assert 'billing scores' in p['reason']


def test_old_page_is_historical_not_published():
    c = ctx(page(page_date='2020-05-01', b1='Der Ableser kommt am 12.03.2020, bitte ermöglichen Sie den Zutritt.'))
    r = check_fact(fact(5, 'p1:b1', 'Der Ableser kommt am 12.03.2020', setup='not_remote_readable'), c)
    assert r['status'] == 'not_published' and r['historical'] == 1 and r['value']['setup'] == 'not_remote_readable'
    c2 = ctx(page(page_date='2023-03-01', b1='Der Ableser kommt am 12.03.2023, bitte ermöglichen Sie den Zutritt.'))
    r = check_fact(fact(5, 'p1:b1', 'Der Ableser kommt am 12.03.2023', setup='not_remote_readable'), c2)   # 3.7 years: current
    assert r['status'] == 'found' and r['historical'] == 0


def test_meter_setup_needs_supporting_wording():
    c = ctx(page(b1='Die Ablesung erfolgt per Funk, Sie müssen nicht zu Hause sein.'))
    r = check_fact(fact(5, 'p1:b1', 'Die Ablesung erfolgt per Funk', setup='not_remote_readable'), c)
    assert r['status'] == 'rejected'
    r = check_fact(fact(5, 'p1:b1', 'Die Ablesung erfolgt per Funk', setup='remote_readable'), c)
    assert r['status'] == 'found'


def test_contract_date_must_be_in_quote():
    c = ctx(page(b1='Der Vertrag mit ista endet zum 31.12.2027.'))
    r = check_fact(fact(7, 'p1:b1', 'Der Vertrag mit ista endet zum 31.12.2027', signal='end_date', date='2027-12-31',
                        provider='ista'), c)
    assert r['status'] == 'found' and r['value'] == {'signal': 'end_date', 'date': '2027-12-31', 'provider': 'ista'}
    r = check_fact(fact(7, 'p1:b1', 'Der Vertrag mit ista endet zum 31.12.2027', signal='end_date', date='2028'), c)
    assert r['reason'] == 'date not in quote'


def test_association_and_enum_validity():
    c = ctx(page(b1='Wir sind Mitglied im VDIV Hamburg und bei Haus & Grund.', b2='Logo: VNW Verband'))
    r = check_fact(fact(10, 'p1:b1', 'Mitglied im VDIV Hamburg', association='VDIV Hamburg'), c)
    assert r['status'] == 'found' and r['value'] == {'association': 'VDIV Hamburg'}
    r = check_fact(fact(10, 'p1:b1', 'bei Haus & Grund', association='Haus und Grund'), c)
    assert r['value'] == {'association': 'Haus & Grund'}
    r = check_fact(fact(10, 'p1:b2', 'Logo: VNW Verband', association='BBU'), c)
    assert r['reason'] == 'association not in quote'
    r = check_fact(fact(2, 'p1:b1', 'Mitglied im VDIV Hamburg', segment='commercial'), c)
    assert r['reason'] == 'invalid segment'


def test_segment_needs_wording():
    c = ctx(page(b1='WEG-Verwaltung und Mietverwaltung aus einer Hand.'))
    assert check_fact(fact(2, 'p1:b1', 'WEG-Verwaltung und Mietverwaltung', segment='WEG'), c)['status'] == 'found'
    assert check_fact(fact(2, 'p1:b1', 'WEG-Verwaltung und Mietverwaltung', segment='rental'), c)['status'] == 'found'
    assert check_fact(fact(2, 'p1:b1', 'WEG-Verwaltung und Mietverwaltung', segment='own_stock'), c)['status'] == 'rejected'


# ------------------------------------------------------------------ contacts
def team_page():
    return page('p1', kind='team', url='https://x.de/team',
                b0='Objektbetreuung Altona',
                b1='Frau Anna Schmidt, Objektbetreuerin für Altona und Ottensen, Tel. 040 123456-23, a.schmidt@x.de',
                b2='Herr Bernd Meier, Buchhaltung',
                b3='Zentrale: 040 123456-0, Frau Clara Vogel',
                b4='Telefon: 040 99887766')


def test_personal_number_rule():
    c = ctx(team_page())
    r = check_contact(contact('Anna Schmidt', 'p1:b1', 'Frau Anna Schmidt, Objektbetreuerin für Altona',
                              role_text='Objektbetreuerin', responsibility='Altona und Ottensen',
                              phone='040 123456-23', phone_type='direct_dial', email='a.schmidt@x.de'), c)
    # a second office number next to the name is kept but not confirmed as personal (no wording)
    assert r['reason'] is None and r['phone'] == '040 123456-23' and r['phone_type'] == 'other'
    assert 'not confirmed as a personal line' in ' '.join(r['notes'])
    assert r['email'] == 'a.schmidt@x.de' and r['responsibility'] == 'Altona und Ottensen'
    # the page calls it Durchwahl -> personal line; mobile numbers are always personal
    c2 = ctx(page('p1', kind='team', url='https://x.de/team',
                  b0='Frau Anna Schmidt, Objektbetreuerin, Durchwahl 040 123456-23',
                  b1='Herr Tim Ott, Verwalter, Tel. 0171 2345678'))
    r = check_contact(contact('Anna Schmidt', 'p1:b0', 'Frau Anna Schmidt, Objektbetreuerin, Durchwahl 040 123456-23',
                              role_text='Objektbetreuerin', phone='040 123456-23'), c2)
    assert r['phone_type'] == 'direct_dial'
    r = check_contact(contact('Tim Ott', 'p1:b1', 'Herr Tim Ott, Verwalter, Tel. 0171 2345678',
                              role_text='Verwalter', phone='0171 2345678', phone_type='other'), c2)
    assert r['phone_type'] == 'mobile'
    # main line is never personal
    r = check_contact(contact('Clara Vogel', 'p1:b3', 'Zentrale: 040 123456-0, Frau Clara Vogel', role='staff',
                              phone='040 123456-0'), c)
    assert r['phone'] is None and 'phone is the office main line' in r['notes']
    # number printed elsewhere (other block, past another person's card) is not tied to the person
    c.names = ['Anna Schmidt', 'Bernd Meier', 'Clara Vogel']
    r = check_contact(contact('Bernd Meier', 'p1:b2', 'Herr Bernd Meier, Buchhaltung', role='billing_staff',
                              role_text='Buchhaltung', phone='040 99887766'), c)
    assert r['phone'] is None and 'phone not in the same quote as the name' in r['notes']


def test_person_name_must_be_in_quote_and_role_downgrade():
    c = ctx(team_page())
    r = check_contact(contact('Dieter Kurz', 'p1:b2', 'Herr Bernd Meier, Buchhaltung'), c)
    assert r['reason'] == 'person name not in quote'
    r = check_contact(contact('Bernd Meier', 'p1:b2', 'Herr Bernd Meier, Buchhaltung', role='building_manager',
                              role_text='Verwalter'), c)
    assert r['reason'] is None and r['role'] == 'billing_staff' and r['role_text'] == 'Buchhaltung'   # printed title read
    c3 = ctx(page('p1', kind='team', url='https://x.de/team', b0='Herr Bernd Meier'))
    r = check_contact(contact('Bernd Meier', 'p1:b0', 'Herr Bernd Meier', role='building_manager',
                              role_text='Verwalter'), c3)                      # model role text nowhere near: staff
    assert r['reason'] is None and r['role'] == 'staff' and r['role_text'] is None
    # role text from the heading block just above is accepted
    r = check_contact(contact('Anna Schmidt', 'p1:b1', 'Frau Anna Schmidt', role_text='Objektbetreuung Altona'), c)
    assert r['role'] == 'building_manager' and r['role_text'] == 'Objektbetreuung Altona'


def test_owner_is_manager_and_shared_phone():
    imp = page('p1', kind='impressum', url='https://x.de/impressum',
               b1='Geschäftsführer: Max Muster',
               b2='Inhaber und Verwalter: Max Muster, mobil 0171 2345678')
    team = page('p2', kind='team', url='https://x.de/team',
                b1='Max Muster, Verwalter WEG, Tel. 040 555-1',
                b2='Eva Klein, Verwalterin Miete, Tel. 040 555-1')
    c = ctx(imp, team)
    out = {'facts': [], 'website_check': None, 'contacts': [
        contact('Max Muster', 'p1:b1', 'Geschäftsführer: Max Muster', role='CEO_owner', role_text='Geschäftsführer'),
        contact('Max Muster', 'p1:b2', 'Inhaber und Verwalter: Max Muster, mobil 0171 2345678', role='CEO_owner',
                role_text='Inhaber und Verwalter', phone='0171 2345678', owner_is_manager=True),
        contact('Max Muster', 'p2:b1', 'Max Muster, Verwalter WEG, Tel. 040 555-1', role_text='Verwalter WEG',
                mgmt_type='WEG', phone='040 555-1'),
        contact('Eva Klein', 'p2:b2', 'Eva Klein, Verwalterin Miete, Tel. 040 555-1', role_text='Verwalterin Miete',
                mgmt_type='rental', phone='040 555-1'),
    ]}
    acc, rej = check_output(out, c)
    cs = [a for a in acc if a['type'] == 'contact']
    assert all(x['same_as_owner'] == 1 for x in cs if x['person'] == 'Max Muster')
    mobile = next(x for x in cs if x['phone'] == '0171 2345678')
    assert mobile['phone_type'] == 'mobile'
    shared = [x for x in cs if x['block_id'] in ('b1', 'b2') and x['page_id'] == 'pid-p2']
    assert all(x['phone'] is None for x in shared)
    eva = next(x for x in cs if x['person'] == 'Eva Klein')
    assert eva['mgmt_type'] == 'rental' and eva['same_as_owner'] == 0


# ------------------------------------------------------------------ website check
def wc(services='residential_management', ref=None, quote=None, **kw):
    base = dict(services=services, ref=ref, quote=quote, caretaker_firm=False, caretaker_role=None,
                caretaker_ref=None, caretaker_quote=None)
    base.update(kw)
    return base


def test_broker_only_exclusion_and_residential_guard():
    p = page(b1='Wir sind Ihr Makler für den Verkauf und die Vermietung von Immobilien.',
             b2='Zusätzlich bieten wir WEG-Verwaltung an.')
    c = ctx(p)
    acc, rej = check_output({'facts': [], 'contacts': [],
                             'website_check': wc('broker_only', 'p1:b1', 'Makler für den Verkauf')}, c)
    w = [a for a in acc if a['type'] == 'website']
    assert w and w[0]['verdict'] == 'broker_only' and 'Makler' in w[0]['quote']
    acc, rej = check_output({'facts': [fact(2, 'p1:b2', 'WEG-Verwaltung', segment='WEG')], 'contacts': [],
                             'website_check': wc('broker_only', 'p1:b1', 'Makler für den Verkauf')}, c)
    assert not [a for a in acc if a['type'] == 'website']
    assert any('kept as target' in r['reason'] for r in rej)


def test_website_check_rejects_unsupported_quote():
    c = ctx(page(b1='Wir sind eine Hausverwaltung in Hamburg.'))
    acc, rej = check_output({'facts': [], 'contacts': [],
                             'website_check': wc('cleaning_only', 'p1:b1', 'Hausverwaltung in Hamburg')}, c)
    assert not [a for a in acc if a['type'] == 'website'] and 'no cleaning_only wording' in rej[0]['reason']


def test_caretaker_role():
    c = ctx(page(b1='Hausmeisterservice Nord: wir koordinieren die Ablesetermine mit dem Messdienst.'))
    acc, rej = check_output({'facts': [], 'contacts': [], 'website_check': wc(
        caretaker_firm=True, caretaker_role='meter_access', caretaker_ref='p1:b1',
        caretaker_quote='wir koordinieren die Ablesetermine mit dem Messdienst')}, c)
    assert [a['role'] for a in acc if a['type'] == 'caretaker'] == ['meter_access']


def test_meter_wording_from_neighbouring_sentence_but_smoke_never_widened():
    c = ctx(page(kind='tenant', b1='Der Ableser kommt am 14.01.2026 zwischen 8 und 12 Uhr. Bitte ermöglichen Sie den Zutritt.',
                 b2='Die Ablesung der Heizkostenverteiler ist im Januar. Die Rauchwarnmelder wartet Minol.'))
    r = check_fact(fact(5, 'p1:b1', 'Bitte ermöglichen Sie den Zutritt', setup='not_remote_readable'), c)
    assert r['status'] == 'found' and r['quote'].startswith('Der Ableser kommt')
    r = check_fact(fact(6, 'p1:b2', 'Die Rauchwarnmelder wartet Minol', provider='Minol'), c)
    assert r['status'] == 'rejected' and 'Rauchwarnmelder' in r['reason']


def test_not_property_manager_exclusion():
    p = page(b1='TOMMY HILFIGER Showroom Hamburg: Mode für Damen und Herren.',
             b2='Wir verwalten 300 Mietwohnungen in Hamburg.')
    c = ctx(p)
    acc, _ = check_output({'facts': [], 'contacts': [],
                           'website_check': wc('not_property_manager', 'p1:b1', 'Showroom Hamburg: Mode für Damen und Herren')}, c)
    w = [a for a in acc if a['type'] == 'website']
    assert w and w[0]['verdict'] == 'not_property_manager'
    # a residential segment on the site keeps it as a target
    acc, rej = check_output({'facts': [fact(2, 'p1:b2', 'Wir verwalten 300 Mietwohnungen', segment='rental')],
                             'contacts': [],
                             'website_check': wc('not_property_manager', 'p1:b1', 'Showroom Hamburg: Mode für Damen und Herren')}, c)
    assert not [a for a in acc if a['type'] == 'website']


def test_contact_quote_joined_across_card_blocks():
    p = page('p1', kind='team', url='https://x.de/team', b0='Michelle Temps', b1='Objektbetreuerin WEG',
             b2='Telefon: +49 40 899792-11', b3='mt@x.de', b4='Siegmund Lorenscheit')
    c = ctx(p)
    c.names = ['Michelle Temps', 'Siegmund Lorenscheit']
    r = check_contact(contact('Michelle Temps', 'p1:b0', 'Michelle Temps · Objektbetreuerin WEG · +49 40 899792-11',
                              role_text='Objektbetreuerin WEG', phone='+49 40 899792-11'), c)
    assert r['reason'] is None and r['role'] == 'building_manager'
    assert r['phone'] == '+49 40 899792-11' and 'Lorenscheit' not in r['quote']


def test_website_exclusion_guards():
    own = page('p1', kind='home', url='https://x.de/', b0='Diese Domain ist bereits bei IONOS registriert.',
               b1='Ihr Allrounder für Bau, Garten & Montage')
    search_pg = page('p2', kind='search', url='https://dir.de/x', b0='Immobilienmakler / Tonndorf')
    c = ctx(own, search_pg)
    c.lead.update(category='real_estate_agent', name='X Immobilien')
    _, rej = check_output({'facts': [], 'contacts': [], 'website_check': wc('not_property_manager', 'p1:b0',
                          'Diese Domain ist bereits bei IONOS registriert')}, c)
    assert 'parked' in rej[0]['reason']
    _, rej = check_output({'facts': [], 'contacts': [], 'website_check': wc('broker_only', 'p2:b0',
                          'Immobilienmakler / Tonndorf')}, c)
    assert 'own site' in rej[0]['reason']
    c.lead.update(category='property_management', name='Kalamo')
    acc, rej = check_output({'facts': [], 'contacts': [], 'website_check': wc('not_property_manager', 'p1:b1',
                             'Ihr Allrounder für Bau, Garten & Montage')}, c)
    assert not [a for a in acc if a['type'] == 'website'] and 'category or name' in rej[0]['reason']


def test_erp_job_ad_found_and_guards():
    c = ctx(page(b1='Sie haben Kenntnisse in Domus 4000 und Erfahrung in der WEG-Verwaltung.',
                 b2='Gute Kenntnisse einer Hausverwaltungssoftware, z. B. Karthago oder iX-Haus.',
                 b3='Wir arbeiten mit Outlook und Teams.',
                 b4='Die Domus Immobilien GmbH verwaltet Wohnungen.'))
    r = check_fact(fact(11, 'p1:b1', 'Sie haben Kenntnisse in Domus 4000', erp='Domus 4000'), c)
    assert r['status'] == 'found' and r['value'] == {'erp': 'Domus'}
    r = check_fact(fact(11, 'p1:b2', 'Hausverwaltungssoftware, z. B. Karthago oder iX-Haus', erp='Karthago'), c)
    assert r['status'] == 'found_indirect'
    r = check_fact(fact(11, 'p1:b3', 'Wir arbeiten mit Outlook und Teams', erp='Outlook'), c)
    assert r['status'] == 'rejected' and 'known list' in r['reason']
    r = check_fact(fact(11, 'p1:b4', 'Die Domus Immobilien GmbH verwaltet Wohnungen', erp='Domus'), c)
    assert r['status'] == 'rejected'


def test_erp_in_company_name_rejected():
    c = ctx(page(b1='Wir arbeiten mit der Software Karthago.'))
    c.lead['name'] = 'Karthago Hausverwaltung'
    r = check_fact(fact(11, 'p1:b1', 'Wir arbeiten mit der Software Karthago', erp='Karthago'), c)
    assert r['status'] == 'rejected' and 'company name' in r['reason']


def test_spot_check_rules_provider_association():
    c = ctx(page(b1='Wir statten einen Teil des Bestands mit dem Heizungsoptimierungssystem von Green Fusion aus.',
                 b2='Wir erstellen rechtssichere Heizkostenabrechnungen und haben die Effizienz der Anbieter im Blick.',
                 b3='Schulungen, die unter anderem vom VDIV angeboten werden, sichern unsere Standards.',
                 b4='Wir sind Mitglied im VDIV Nord.'))
    r = check_fact(fact(6, 'p1:b1', 'Heizungsoptimierungssystem von Green Fusion', provider='Green Fusion'), c)
    assert r['status'] == 'found_indirect'
    r = check_fact(fact(6, 'p1:b2', 'Wir erstellen rechtssichere Heizkostenabrechnungen', provider='in_house'), c)
    assert r['status'] == 'rejected'
    r = check_fact(fact(10, 'p1:b3', 'Schulungen, die unter anderem vom VDIV angeboten werden', association='VDIV'), c)
    assert r['status'] == 'rejected'
    r = check_fact(fact(10, 'p1:b4', 'Wir sind Mitglied im VDIV Nord', association='VDIV'), c)
    assert r['status'] == 'found'


def test_trainee_is_staff_and_personal_line_needs_label():
    c = ctx(page(kind='team', b1='Hannah Muster · Auszubildende Verwaltung · Tel. 040 123456-19',
                 b2='Jan Probe · Objektbetreuer · Durchwahl 040 123456-22'))
    r = check_contact(contact('Hannah Muster', 'p1:b1', 'Hannah Muster · Auszubildende Verwaltung · Tel. 040 123456-19',
                              role='building_manager', role_text='Auszubildende Verwaltung', phone='040 123456-19'), c)
    assert r['role'] == 'staff' and r['phone_type'] == 'other'
    r = check_contact(contact('Jan Probe', 'p1:b2', 'Jan Probe · Objektbetreuer · Durchwahl 040 123456-22',
                              role='building_manager', role_text='Objektbetreuer', phone='040 123456-22'), c)
    assert r['role'] == 'building_manager' and r['phone_type'] == 'direct_dial'


def test_locate_across_pdf_line_break_hyphens():
    block = 'einem von den 22 Mit­ gliedern, denen Anja Thiele vom Ver­ mietungsteam hilft. Die fluwog ist ein Wohnungsunter- nehmen in Hamburg.'
    assert locate(block, 'einem von den 22 Mitgliedern, denen Anja Thiele vom Vermietungsteam hilft')
    assert locate(block, 'Die fluwog ist ein Wohnungsunternehmen in Hamburg.')
    assert locate('die neuen Techem- Zähler', 'die neuen Techem- Zähler')     # capital after hyphen: unchanged
    s, e, _ = locate(block, 'Wohnungsunternehmen in Hamburg')
    assert block[s:e] == 'Wohnungsunter- nehmen in Hamburg'                           # offsets map to the page text


def test_fuzzy_accepts_small_inflection_but_not_wrong_numbers():
    block = 'Wir planen, rund 2.200 Wohneinheiten mit lokal erzeugtem Strom zu versorgen.'
    s, e, m = locate(block, 'rund 2.200 Wohneinheiten mit lokal erzeugtem Strom versorgt')
    assert m == 'fuzzy' and '2.200 Wohneinheiten' in block[s:e]
    assert locate(block, 'rund 3.200 Wohneinheiten mit lokal erzeugtem Strom versorgt') is None


def test_erp_impower_and_alco_known():
    assert canon_erp('Impower') == 'Impower' and canon_erp('ALCO') == 'Alco'
    assert canon_erp('casavi') is None                      # tenant portal, not an ERP


# ------------------------------------------------------------------ role text (hidden decision makers, Impressum labels)
def _role(person, role, text, quote, *blocks, company='Muster Hausverwaltung'):
    c = ctx(page('p1', kind='team', url='https://x.de/team', b0=quote, **{f'b{i + 1}': b for i, b in enumerate(blocks)}))
    c.lead['name'] = company
    c.lead['city'] = 'Hamburg'
    return check_contact(contact(person, 'p1:b0', quote, role=role, role_text=text), c)


def test_role_text_in_the_quote_itself_and_in_the_next_block():
    r = _role('Andreas Bute', 'CEO_owner', 'Geschäftsführer', 'Andreas Bute · Geschäftsführung · a.bute@x.de')
    assert r['role'] == 'CEO_owner' and r['role_text'] == 'Geschäftsführung'          # close wording, page spelling
    r = _role('Tjark Harms', 'CEO_owner', 'Geschäftsführer', 'Tjark Harms', 'Geschäftsführer', 'Tel. 040 1234')
    assert r['role'] == 'CEO_owner' and r['role_text'] == 'Geschäftsführer' and 'Geschäftsführer' in r['quote']
    # no model role text at all: the printed title below the name is read by code
    r = _role('Tjark Harms', 'staff', None, 'Tjark Harms', 'Geschäftsführer')
    assert r['role'] == 'CEO_owner' and r['role_text'] == 'Geschäftsführer'
    # the title below belongs to the next person: not taken
    c = ctx(page('p1', kind='team', url='https://x.de/team', b0='Tjark Harms', b1='Anna Meier', b2='Geschäftsführerin'))
    c.names = ['Tjark Harms', 'Anna Meier']
    r = check_contact(contact('Tjark Harms', 'p1:b0', 'Tjark Harms', role='CEO_owner', role_text='Geschäftsführer'), c)
    assert r['role'] == 'staff' and r['role_text'] is None


def test_impressum_labels_are_not_roles():
    from lead_scraper.roles import clean_role
    assert clean_role('Tim Friedrichs', 'CEO_owner', 'Vertreten durch', 'Friedrichs Hausverwaltung')[:2] == \
        ('CEO_owner', 'Geschäftsführung (Impressum)')
    assert clean_role('Max Mann', 'CEO_owner', 'Vertretungsberechtigter Vorstand', 'X AG')[:2] == ('CEO_owner', 'Vorstand')
    assert clean_role('Max Mann', 'CEO_owner', 'vertretungsberechtigt: Geschäftsführer', 'X GmbH')[:2] == ('CEO_owner', 'Geschäftsführer')
    assert clean_role('Max Mann', 'CEO_owner', 'Inh.', 'X GmbH')[:2] == ('CEO_owner', 'Inhaber')
    assert clean_role('Max Mann', 'CEO_owner', 'Inhaber/in', 'X GmbH')[:2] == ('CEO_owner', 'Inhaber')
    # "Verantwortlich" alone: owner only when the surname is in the company name
    assert clean_role('Julia Piepke', 'CEO_owner', 'Verantwortlicher', 'Hausverwaltung Piepke')[0] == 'CEO_owner'
    assert clean_role('Max Mann', 'CEO_owner', 'Redaktionell verantwortlich gemäß § 18 MStV', 'X GmbH')[:2] == ('staff', '')


def test_qualifications_and_company_names_are_not_roles():
    from lead_scraper.roles import clean_role
    for t in ('zertifizierten Immobilienkauffrau', 'Dipl.-Ing. Architekt', 'Immobilienkauffrau (IHK)', 'M.A.', 'B.Sc.'):
        assert clean_role('Dajana Kischkat', 'building_manager', t, 'Haus&Haus Immobilien GmbH')[:2] == ('staff', ''), t
    assert clean_role('Max Mann', 'building_manager', 'Immobilienkaufmann, Verwaltung', 'X')[1] != ''
    assert clean_role('Anna Weg', 'CEO_owner', 'Kiefer & Zehner Gruppe', 'Hausverwaltung Berger GmbH')[:2] == ('staff', '')
    # surname in the company name, no other role: owner-manager
    assert clean_role('Philipp Kiefer', 'CEO_owner', 'Kiefer & Zehner Gruppe', 'Kiefer & Zehner Liegenschaften AG')[0] == 'CEO_owner'
    assert clean_role('Guido Madsack', 'staff', None, 'Madsack Hausverwaltung & Grundbesitz GmbH')[0] == 'CEO_owner'
    # common words that are surnames and place names do not make an owner
    assert clean_role('Tom Hamburg', 'staff', None, 'Hausverwaltung Hamburg GmbH')[0] == 'staff'
    assert clean_role('Tom Berger', 'staff', None, 'Hausverwaltung Hamburg GmbH', 'Hamburg')[0] == 'staff'


def test_non_target_departments_are_staff():
    from lead_scraper.roles import clean_role
    for t in ('Talent Acquisition Manager', 'Head of Communication', 'Leitung Abteilung Kommunikation', 'Head of HR',
              'Leiter IT', 'Leiterin Personal', 'Leitung Marketing und Social Media'):
        assert clean_role('A B', 'head_of_department', t, 'X GmbH')[0] == 'staff', t
    assert clean_role('A B', 'head_of_department', 'Leiter Hausverwaltung', 'X GmbH')[0] == 'head_of_department'
    assert clean_role('A B', 'CEO_owner', 'Geschäftsführer', 'X GmbH')[0] == 'CEO_owner'


def test_repair_is_code_only_and_idempotent(tmp_path):
    import sqlite3
    from lead_scraper import core, roles
    db = sqlite3.connect(tmp_path / 'r.sqlite')
    db.row_factory = sqlite3.Row
    db.executescript("""CREATE TABLE leads(id TEXT, name TEXT, city TEXT);
        CREATE TABLE pages(id TEXT, blocks_json TEXT);
        CREATE TABLE contacts(id TEXT, lead_id TEXT, person TEXT, role TEXT, role_text TEXT, page_id TEXT,
                              block_id TEXT, quote TEXT);""")
    db.execute("INSERT INTO leads VALUES('L','Pott & Harms Immobilien GmbH','Hamburg')")
    db.execute("INSERT INTO pages VALUES('P', ?)", ('[{"id":"b0","text":"Tjark Harms"},{"id":"b1","text":"Geschäftsführer"}]',))
    db.execute("INSERT INTO contacts VALUES('c1','L','Tjark Harms','staff',NULL,'P','b0','Tjark Harms')")
    db.execute("INSERT INTO contacts VALUES('c2','L','Max Mann','CEO_owner','Vertreten durch',NULL,NULL,'x')")
    db.commit()
    st = roles.repair(db, log=lambda s: None)
    assert st['contacts'] == 2 and st['leads'] == {'L'}
    got = {r['id']: (r['role'], r['role_text']) for r in db.execute('SELECT * FROM contacts')}
    assert got['c1'] == ('CEO_owner', 'Geschäftsführer') and got['c2'] == ('CEO_owner', 'Geschäftsführung (Impressum)')
    assert roles.repair(db, log=lambda s: None)['contacts'] == 0


def test_surname_rule_respects_a_first_name_in_the_company_name():
    from lead_scraper.roles import clean_role
    co = 'Axel Schneider Immobilien'
    assert clean_role('Axel Schneider', 'staff', None, co)[:2] == ('CEO_owner', 'Inhaber (Name im Firmennamen)')
    assert clean_role('Philipp Schneider', 'staff', None, co)[:2] == ('staff', '')          # family / staff
    assert clean_role('Philipp Schneider', 'billing_staff', 'Buchhaltung', co)[:2] == ('billing_staff', 'Buchhaltung')
    assert clean_role('Tobias Urbach', 'staff', None, 'Wohnungsunternehmen Theo Urbach')[0] == 'staff'
    assert clean_role('Theo Urbach', 'staff', None, 'Wohnungsunternehmen Theo Urbach')[0] == 'CEO_owner'
    assert clean_role('Bianca Werner', 'staff', None, 'Rheinland Immobilienverwaltung Bianca Werner')[0] == 'CEO_owner'
    # surname only in the company name: every person with it, as before
    assert clean_role('Philipp Elfenthal', 'staff', None, 'Hausverwaltung Elfenthal')[0] == 'CEO_owner'
    assert clean_role('Anna Dücker', 'staff', None, 'Dr. Dücker Hausverwaltung')[0] == 'CEO_owner'
    assert clean_role('Philipp Kiefer', 'staff', None, 'Kiefer & Zehner Liegenschaften AG')[0] == 'CEO_owner'
    assert clean_role('Max Zehner', 'staff', None, 'Kiefer & Zehner Liegenschaften AG')[0] == 'CEO_owner'
    # qualification + own name is cleaned; the surname rule keeps the owner (Eu in "Eu + Werth")
    assert clean_role('Thomas Eu', 'CEO_owner', 'Dipl.-Ing. Architekt Thomas Eu', 'Eu + Werth Immobilienbewertung')[0] == 'CEO_owner'
    assert clean_role('Thomas Eu', 'CEO_owner', 'Dipl.-Ing. Architekt Thomas Eu', 'Eu + Werth Immobilienbewertung')[1] != 'Dipl.-Ing. Architekt Thomas Eu'


# ------------------------------------------------------------------ live write path (check_contact), not roles.repair
def test_live_path_impressum_label_before_name_and_no_model_text():
    r = _role('Tim Friedrichs', 'CEO_owner', 'Vertreten durch', 'Vertreten durch: Tim Friedrichs', company='Friedrichs Hausverwaltung')
    assert r['role'] == 'CEO_owner' and r['role_text'] == 'Geschäftsführung (Impressum)'
    r = _role('Tim Friedrichs', 'CEO_owner', None, 'Vertreten durch: Tim Friedrichs', company='Friedrichs Hausverwaltung')
    assert r['role'] == 'CEO_owner' and r['role_text'] == 'Geschäftsführung (Impressum)'
    r = _role('Tim Berger', 'CEO_owner', None, 'Vertreten durch: Tim Berger', company='Friedrichs Hausverwaltung')
    assert r['role'] == 'CEO_owner' and 'Vertreten' not in (r['role_text'] or '').replace('(Impressum)', '')


def test_live_path_non_target_and_qualifications_and_company_names():
    r = _role('Anna Berg', 'head_of_department', 'Talent Acquisition Manager', 'Anna Berg · Talent Acquisition Manager · 040 111 222-33')
    assert r['role'] == 'staff'
    r = _role('Anna Berg', 'staff', None, 'Anna Berg · Head of Communication')           # title read by code
    assert r['role'] == 'staff'
    r = _role('Dajana Kischkat', 'building_manager', 'Dipl.-Ing. Architekt', 'Dajana Kischkat · Dipl.-Ing. Architekt')
    assert r['role'] == 'staff' and not r['role_text']
    r = _role('Anna Weg', 'CEO_owner', 'Kiefer & Zehner Gruppe', 'Anna Weg · Kiefer & Zehner Gruppe', company='Berger Hausverwaltung')
    assert r['role'] == 'staff' and not r['role_text']


def test_live_path_model_staff_with_decision_title_is_upgraded():
    r = _role('Tjark Harms', 'staff', 'Geschäftsführer', 'Tjark Harms · Geschäftsführer')
    assert r['role'] == 'CEO_owner'
    r = _role('Karl Haus', 'staff', 'Hausmeister', 'Karl Haus · Hausmeister')
    assert r['role'] == 'staff'


# ------------------------------------------------------------------ KPI 1 at extraction time
def _kpi1(quote, number, qualifier='exact', scope='company', url='https://x.de/ueber-uns', **kw):
    c = ctx(page(url=url, b1=quote))
    return check_fact(fact(1, 'p1:b1', quote, number=number, qualifier=qualifier, scope=scope, **kw), c)


def test_kpi1_company_total_accepted_and_scaled_numbers():
    r = _kpi1('Wir verwalten rund 2.400 Wohnungen in Hamburg.', 2400, 'approx')
    assert r['status'] == 'found' and r['value']['number'] == 2400
    r = _kpi1('Covivio besitzt rund 41 Tsd Wohnungen in Deutschland.', 41, 'approx')
    assert r['status'] == 'found' and r['value']['number'] == 41000
    r = _kpi1('Wir bewirtschaften 41 Tsd Wohnungen.', 41000, 'approx')
    assert r['value']['number'] == 41000
    r = _kpi1('Wir verwalten 1,2 Mio Wohnungen.', 1200000, 'exact')
    assert r['value']['number'] == 1_200_000
    r = _kpi1('Wir verwalten 5,000 Wohnungen.', 5000)
    assert r['value']['number'] == 5000
    r = _kpi1('Wir verwalten 5.000 Wohnungen.', 5000)
    assert r['value']['number'] == 5000
    assert _kpi1('Wir verwalten 5.000 Wohnungen.', 500)['status'] == 'rejected'          # number not in the quote


def test_kpi1_references_thresholds_networks_rejected():
    for q, n in (('Referenzen: 3 Immobilien im Agnes-Viertel mit über 40 Einheiten', 40),
                 ('Wir übernehmen Verwaltungen ab etwa 30 Einheiten.', 30),
                 ('Unser Wärmenetz versorgt 800 Wohnungen.', 800)):
        r = _kpi1(q, n, 'at_least')
        assert r['status'] == 'rejected' and 'not a company-wide portfolio' in r['reason'], q
    r = _kpi1('Wir haben 120 Wohnungen realisiert.', 120)
    assert r['status'] == 'rejected'
    r = _kpi1('Referenzobjekt mit 200 Wohnungen', 200, url='https://x.de/referenzen/objekt')
    assert r['status'] == 'rejected'


def test_title_in_parentheses_misspelt_compound_and_other_surname_holder():
    r = _role('Natascha Krymalowski', 'staff', None, 'Natascha Krymalowski (Geschäftsführung) · Gertrudenstr. 30-36 · 50667 Köln')
    assert r['role'] == 'CEO_owner' and r['role_text'] == 'Geschäftsführung'
    r = _role('Andreas Engelhardt', 'staff', None, 'Andreas Engelhardt Vorstandvorsitzender der GWG AG seit dem 01.10.2014')
    assert r['role'] == 'CEO_owner' and r['role_text'].startswith('Vorstand')
    q = 'Vorstand · Lars Dedert (geschäftsführend), Maximilian Rech · Claudia Perschke · Melanie Dedert · Silke Kurtz'
    r = _role('Melanie Dedert', 'staff', None, q)
    assert r['role'] == 'staff' and not r['role_text']
    r = _role('Lars Dedert', 'staff', None, q)
    assert r['role'] == 'CEO_owner'


def _gate_ctx(quote):
    c = ctx(page('p1', kind='team', url='https://x.de/team', b0=quote))
    c.lead['name'] = 'Muster Hausverwaltung'
    c.lead['postcode'] = '20095'
    return c


def test_contact_phone_gate_cases():
    def run(phone):
        q = f'Anna Berg · Objektbetreuerin · Durchwahl {phone}'
        return check_contact(contact('Anna Berg', 'p1:b0', q, role_text='Objektbetreuerin', phone=phone), _gate_ctx(q))
    assert run('+4949 211 123456')['phone'].startswith('+49 211')
    assert run('+49 (0) 211 123456')['phone'] == '+49 211 123456'
    d = run('12.03.2024')
    assert d['phone'] is None and d['role'] == 'building_manager' and any('no valid number' in n for n in d['notes'])
    assert run('123456')['phone'] is None


def test_repair_never_waits_for_write_lock_inside_a_transaction(tmp_path, monkeypatch):
    """Lock order: an open SQLite write transaction must not wait for core.write_lock (two-batch deadlock)."""
    import sqlite3
    import threading
    from lead_scraper import core, roles
    db = sqlite3.connect(tmp_path / 'r.sqlite')
    db.row_factory = sqlite3.Row
    db.executescript("""CREATE TABLE leads(id TEXT, name TEXT, city TEXT);
        CREATE TABLE pages(id TEXT, blocks_json TEXT);
        CREATE TABLE contacts(id TEXT, lead_id TEXT, person TEXT, role TEXT, role_text TEXT, page_id TEXT,
                              block_id TEXT, quote TEXT);""")
    db.execute("INSERT INTO leads VALUES('L','Muster Verwaltung GmbH','Musterstadt')")
    for i in range(3):
        db.execute(f"INSERT INTO contacts VALUES('c{i}','L','Erika Muster{i}','CEO_owner','Vertreten durch',NULL,NULL,'x')")
    db.commit()
    inner, bad = threading.RLock(), []

    class CheckedLock:
        def __enter__(self):
            bad.append(db.in_transaction)
            return inner.__enter__()

        def __exit__(self, *a):
            return inner.__exit__(*a)
    monkeypatch.setattr(core, 'write_lock', CheckedLock())
    assert roles.repair(db, log=lambda s: None)['contacts'] == 3
    assert bad and not any(bad) and not db.in_transaction


def test_kpi_patterns_are_lowercase_so_case_free_matching_is_exact():
    """kpi_score matches the KPI patterns without re.I on lowercased text: valid only while the patterns hold no
    uppercase literal or uppercase escape (\\D, \\W, \\S, \\B would change meaning when lowercased)."""
    import re
    from lead_scraper import extract
    for rx in (extract.KPI_STRONG_RE, extract.KPI_WEAK_RE):
        assert not re.findall(r'\\[A-Z]', rx.pattern)
        assert not any(c.isupper() for c in re.sub(r'\\.', '', rx.pattern))
    assert extract.kpi_score('HEIZKOSTEN und Betriebskosten, 120 Wohnungen') == \
        extract.kpi_score('heizkosten und betriebskosten, 120 wohnungen') > 0


def test_broker_only_needs_strong_words():
    import re
    rx = re.compile(NONTARGET_TERMS['broker_only'], re.I)
    assert not rx.search('Verkauf und Vermietung') and not rx.search('Kauf, Vermietung und Beratung')
    assert rx.search('Immobilienmakler') and rx.search('Wir sind Ihr Makler') and rx.search('Immobilienvermittlung')
    assert rx.search('Verkauf von Eigentumswohnungen')
    p = page(b1='Verkauf und Vermietung von Wohnungen.')
    acc, rej = check_output({'facts': [], 'contacts': [],
                             'website_check': wc('broker_only', 'p1:b1', 'Verkauf und Vermietung')}, ctx(p))
    assert not [a for a in acc if a['type'] == 'website'] and any('no broker_only wording' in r['reason'] for r in rej)
