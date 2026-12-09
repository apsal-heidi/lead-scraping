import json
from types import SimpleNamespace

from lxml import html as lhtml

from lead_scraper import channels, core, crawl


def _db(tmp_path, main_phone=None, website='https://delseit.de', name='Hausverwaltungen Dr. Wolfgang Delseit'):
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id,name,website,main_phone,postcode,batch) VALUES('L',?,?,?,'50937','k')",
               (name, website, main_phone))
    db.commit()
    return db


def _page(db, kind, blocks, url=None, pid=None):
    url = url or f'https://delseit.de/{kind}/'
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (pid or core.ident('L', url), 'L', url, kind,
                json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(blocks)])))
    db.commit()


def _contact(db, cid, person, role='building_manager', role_text='Objektbetreuer'):
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,status) VALUES(?,?,?,?,?,'found')",
               (cid, 'L', person, role, role_text))
    db.commit()


def _ch(db, kind=None):
    return {(r['kind'], r['value']): r for r in core.rows(db, 'SELECT * FROM channels')
            if kind is None or r['kind'] == kind}


def test_delseit_impressum_phone_is_office_fax_same_number_still_phone(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Hausverwaltungen Dr. Wolfgang Delseit Emmastr. 3 50937 Köln',
                            'Telefon: (0221-4758013) · Telefax: (0221-4758013) · E-Mail:'])
    _contact(db, 'c1', 'Dr. Wolfgang Delseit')
    r = channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    ph = _ch(db, 'phone')
    assert list(ph) == [('phone', '0221-4758013')] and ph[('phone', '0221-4758013')]['label'] == 'office'
    assert r['main_phone'] is True
    assert db.execute("select main_phone from leads").fetchone()[0] == '0221-4758013'


def test_fax_only_number_is_skipped(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Telefon: 0221 4758013', 'Fax: 0221 4758099'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert [v for _, v in _ch(db, 'phone')] == ['0221 4758013']


def test_obfuscated_and_generic_email_office_third_party_skipped(tmp_path):
    db = _db(tmp_path)
    _page(db, 'kontakt', ['Hausverwaltungen Dr. Wolfgang Delseit 50937 Köln',
                          'E-Mail: info (at) delseit (dot) de', 'Mail: verwaltung[at]delseit.de',
                          'Aufsicht: poststelle@bfdi.bund.de', 'Webdesign: hallo@agentur.de'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    em = _ch(db, 'email')
    assert set(v for _, v in em) == {'info@delseit.de', 'verwaltung@delseit.de'}
    assert all(r['label'] == 'office' for r in em.values())
    assert db.execute("select general_email from leads").fetchone()[0] == 'info@delseit.de'


def test_person_email_direct_linked_and_fills_contact(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Dr. Wolfgang Delseit')
    _contact(db, 'c2', 'Yannick Steffen Delseit')
    _page(db, 'team', ['Team', 'w.delseit@delseit.de', 'delseit@delseit.de', 'xyz.abc@delseit.de'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    em = _ch(db, 'email')
    assert em[('email', 'w.delseit@delseit.de')]['label'] == 'direct'
    assert em[('email', 'w.delseit@delseit.de')]['contact_id'] == 'c1'
    assert em[('email', 'delseit@delseit.de')]['label'] == 'unclear'      # surname not unique
    assert em[('email', 'xyz.abc@delseit.de')]['label'] == 'unclear'
    assert db.execute("select email from contacts where id='c1'").fetchone()[0] == 'w.delseit@delseit.de'


def test_person_phone_direct_and_extension_direct(tmp_path):
    db = _db(tmp_path, main_phone='0221 4758013')
    _contact(db, 'c1', 'Anna Becker')
    _page(db, 'ansprechpartner', ['Ansprechpartner: Frau Anna Becker, Tel. 0221 9988776',
                                  'Telefon: 0221 4758013-23'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    ph = _ch(db, 'phone')
    a = ph[('phone', '0221 9988776')]
    assert a['label'] == 'direct' and a['contact_id'] == 'c1'
    ext = ph[('phone', '0221 4758013-23')]
    assert ext['label'] == 'direct' and ext['reason'] == 'extension of the company number'
    c = db.execute("select phone, phone_type from contacts where id='c1'").fetchone()
    assert (c[0], c[1]) == ('0221 9988776', 'direct_dial')
    assert db.execute("select main_phone from leads").fetchone()[0] == '0221 4758013'   # not overwritten


def test_same_number_next_to_two_people_is_office(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Anna Becker')
    _contact(db, 'c2', 'Karl Meier')
    _page(db, 'team', ['Anna Becker, Tel. 0221 5551234', 'Karl Meier, Tel. 0221 5551234'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert _ch(db, 'phone')[('phone', '0221 5551234')]['label'] == 'office'


def test_mobile_linked_or_unclear(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Anna Becker')
    _page(db, 'team', ['Anna Becker, Mobil: 0171 1234567', 'Wichtig', 'Wichtig Mobil: 0172 7654321'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    ph = _ch(db, 'phone')
    assert ph[('phone', '0171 1234567')]['label'] == 'mobile' and ph[('phone', '0171 1234567')]['contact_id'] == 'c1'
    assert ph[('phone', '0172 7654321')]['label'] == 'unclear'
    assert db.execute("select phone_type from contacts where id='c1'").fetchone()[0] == 'mobile'


def test_idempotent_rerun(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Telefon: 0221 4758013', 'E-Mail: info@delseit.de'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    channels.scan_lead(db, 'L', 'deep_rule')
    assert db.execute('select count(*) from channels').fetchone()[0] == 2
    assert {r['source'] for r in core.rows(db, 'select source from channels')} == {'deep_rule'}


def test_third_party_page_ignored(tmp_path):
    db = _db(tmp_path)
    _page(db, 'search', ['Telefon: 0221 1112223'], url='https://branchenbuch.de/delseit')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert db.execute('select count(*) from channels').fetchone()[0] == 0


def _unclear_setup(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Anna Becker')
    _page(db, 'team', ['Team', 'Zuständig für Mieter', 'Mobil: 0171 1234567'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert _ch(db, 'phone')[('phone', '0171 1234567')]['label'] == 'unclear'   # no person in the block
    return db


def test_unclear_becomes_deep_gap_and_new_page_flips_label(tmp_path, monkeypatch):
    from lead_scraper import search
    db = _unclear_setup(tmp_path)
    hint = channels.gap_hint(db, 'L')
    assert '0171 1234567' in hint
    prompt = search.gap_prompt({'name': 'X', 'website': 'https://delseit.de'}, [search.CHANNEL_KPI], 10, 1,
                               channel_hint=hint)
    assert 'KPI 17' in prompt and '0171 1234567' in prompt
    # the search step finds a team page naming the person next to the number; rules run again
    _page(db, 'team', ['Anna Becker, Assistentin', 'Anna Becker, Mobil: 0171 1234567'], url='https://delseit.de/team-neu/')
    channels.scan_lead(db, 'L', 'deep_rule')
    row = _ch(db, 'phone')[('phone', '0171 1234567')]
    assert row['label'] == 'mobile' and row['contact_id'] == 'c1' and row['source'] == 'deep_rule'
    assert channels.gap_hint(db, 'L') == ''


def test_deep_todo_includes_channel_gap(tmp_path, monkeypatch):
    from lead_scraper import crawl, extract, linkedin, pipeline, search
    db = _unclear_setup(tmp_path)
    db.execute("UPDATE leads SET research_status='qualify_done' WHERE id='L'")
    db.commit()
    seen = []
    monkeypatch.setattr(core, 'connect', lambda *a, **k: db)
    monkeypatch.setattr(db, 'close', lambda: None, raising=False) if False else None
    monkeypatch.setattr(crawl, 'topic_crawl', lambda d, l: {'page_ids': []})
    monkeypatch.setattr(pipeline, 'missing_kpis', lambda d, i: [])
    monkeypatch.setattr(pipeline, 'context_missing', lambda d, l, r=1: [])
    monkeypatch.setattr(pipeline, 'forced_c', lambda d, l: None)
    monkeypatch.setattr(search, 'gap_urls', lambda d, l, todo, **kw: seen.append((todo, kw.get('channel_hint'), kw['round_'])) or [])
    monkeypatch.setattr(linkedin, 'match_public', lambda d, l: 0)
    monkeypatch.setattr(linkedin, 'run', lambda d, x: {'found': 0})
    monkeypatch.setattr(linkedin, 'senior_contacts', lambda d, i: [])
    from lead_scraper import broker, context
    monkeypatch.setattr(context, 'run_lead', lambda *a, **k: None)
    monkeypatch.setattr(broker, 'run_lead', lambda *a, **k: None)
    lead = core.rows(db, "SELECT * FROM leads WHERE id='L'")[0]
    r = pipeline.deep_lead(lead)
    assert 'error' not in r, r
    assert seen and seen[0][0] == [search.CHANNEL_KPI] and '0171 1234567' in seen[0][1] and seen[0][2] == 1
    assert len(seen) == 1                    # round 2 does not run: round 1 brought no pages


def test_cloudflare_email_decode():
    key = 0x2a
    addr = 'info@delseit.de'
    hexs = f'{key:02x}' + ''.join(f'{b ^ key:02x}' for b in addr.encode())
    assert crawl.decode_cfemail(hexs) == addr
    assert crawl.decode_cfemail('zz') is None
    el = lhtml.fromstring(f'<a href="/cdn-cgi/l/email-protection#{hexs}">[email&#160;protected]</a>')
    assert crawl._contact_target(el) == addr
    span = lhtml.fromstring(f'<p>Mail: <span class="__cf_email__" data-cfemail="{hexs}">[email protected]</span></p>')
    out: list[str] = []
    crawl._Blocker.__new__(crawl._Blocker)._inline_into(span, out)
    assert f'({addr})' in ''.join(out)


def test_broker_lead_gets_office_phone_from_impressum(tmp_path):
    db = _db(tmp_path)
    db.execute("UPDATE leads SET broker='name', broker_relation='broker_only' WHERE id='L'")
    _page(db, 'impressum', ['Telefon: 0221 4758013', 'E-Mail: info@delseit.de'])
    r = channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert r['main_phone'] and r['general_email']
    assert db.execute('select main_phone, general_email from leads').fetchone()[:] == ('0221 4758013', 'info@delseit.de')


def test_email_with_name_in_same_block_is_direct_even_without_contact(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de',
                       'Silke Böckelmann – Empfang · silke.boeckelmann@paeschke.de',
                       'Milan-Kristoffer · Otte · Head of Asset Management · MiOtte@paeschke.de',
                       'Anna Berger · xyz.abc@paeschke.de'], url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    em = _ch(db, 'email')
    for v, who in (('frank.schauf@paeschke.de', 'Frank Schauf'), ('silke.boeckelmann@paeschke.de', 'Silke Böckelmann'),
                   ('miotte@paeschke.de', 'Milan-Kristoffer Otte')):
        r = em[('email', v)]
        assert r['label'] == 'direct' and r['contact_id'].startswith('channels:'), v
        assert who.split()[-1] in r['reason'], v
    assert em[('email', 'xyz.abc@paeschke.de')]['label'] == 'unclear'


def test_name_in_block_links_existing_contact(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _contact(db, 'c9', 'Frank Schauf')
    _page(db, 'team', ['Frank Schauf – Projektleitung · fschauf@paeschke.de'], url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert _ch(db, 'email')[('email', 'fschauf@paeschke.de')]['contact_id'] == 'c9'


def test_role_and_branch_locals_are_office(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _page(db, 'kontakt', ['Hausverwaltungen Dr. Wolfgang Delseit 50937 Köln', 'datenschutz@paeschke.de',
                          'rhein-main@paeschke.de', 'koeln@paeschke.de', 'niederlassung-nord@paeschke.de',
                          'service@paeschke.de', 'ab@paeschke.de'], url='https://paeschke.de/kontakt/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    em = {v: r['label'] for (_, v), r in _ch(db, 'email').items()}
    assert em['ab@paeschke.de'] == 'unclear'
    assert {v: l for v, l in em.items() if v != 'ab@paeschke.de'} == {
        v: 'office' for v in ('datenschutz@paeschke.de', 'rhein-main@paeschke.de', 'koeln@paeschke.de',
                              'niederlassung-nord@paeschke.de', 'service@paeschke.de')}


def test_phone_glued_to_email_is_stripped(tmp_path):
    db = _db(tmp_path, website='https://terhuerne-properties.com')
    _page(db, 'impressum', ['Terhürne Properties 50937 Köln · +49 211 91309730office@terhuerne-properties.com'],
          url='https://terhuerne-properties.com/impressum/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    em = _ch(db, 'email')
    assert list(em) == [('email', 'office@terhuerne-properties.com')]
    assert em[('email', 'office@terhuerne-properties.com')]['label'] == 'office'


def test_direct_email_without_contact_creates_contact_with_mapped_role_idempotent(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de',
                       'Milan-Kristoffer · Otte · Head of Asset Management · MiOtte@paeschke.de',
                       'Silke Böckelmann – Empfang · silke.boeckelmann@paeschke.de',
                       'Anna Berger · anna.berger@paeschke.de'],
          url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    cs = {r['person']: r for r in core.rows(db, 'select * from contacts')}
    assert set(cs) == {'Frank Schauf', 'Milan-Kristoffer Otte', 'Silke Böckelmann'}      # no designation: no contact
    f = cs['Frank Schauf']
    assert f['id'].startswith('channels:') and f['role'] == 'head_of_department' and f['role_text'] == 'Projektleitung'
    assert f['email'] == 'frank.schauf@paeschke.de' and f['status'] == 'found' and f['url'] == 'https://paeschke.de/team/'
    assert cs['Milan-Kristoffer Otte']['role'] == 'head_of_department'
    assert cs['Silke Böckelmann']['role'] == 'staff' and cs['Silke Böckelmann']['email'] is None
    st = {v: r['status'] for (_, v), r in _ch(db, 'email').items()}
    assert st['frank.schauf@paeschke.de'] == 'confirmed' and st['silke.boeckelmann@paeschke.de'] == 'pending'
    assert st['anna.berger@paeschke.de'] == 'pending'


def test_role_from_title_table():
    r = channels.role_from_title
    assert r('Geschäftsführerin') == 'CEO_owner' and r('Prokurist') == 'CEO_owner'
    assert r('Objektbetreuer WEG') == 'building_manager' and r('Property Manager') == 'building_manager'
    assert r('Betriebskostenabrechnung') == 'billing_staff' and r('Buchhaltung') == 'billing_staff'
    assert r('Bereichsleiter Technik') == 'head_of_department' and r('Head of Letting') == 'head_of_department'
    for t in ('Empfang', 'Auszubildende', 'Marketing', 'Vertrieb', 'Finanzierungsberatung', 'Assistenz der Bauleitung',
              'Sekretariat', 'Werkstudent', 'Vertriebsleitung'):
        assert r(t) == 'staff', t


def test_direct_channel_needs_contact_with_designation_and_relevant_role(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Anna Becker', role='building_manager', role_text=None)           # no designation
    _contact(db, 'c2', 'Karl Meier', role='staff', role_text='Empfang')                  # not relevant
    _contact(db, 'c3', 'Eva Lang', role='head_of_department', role_text='Leiterin Verwaltung')
    _page(db, 'team', ['Anna Becker, Tel. 0221 1000001', 'Karl Meier, Tel. 0221 1000002', 'Eva Lang, Tel. 0221 1000003'])
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    st = {v: r['status'] for (_, v), r in _ch(db, 'phone').items()}
    assert st == {'0221 1000001': 'pending', '0221 1000002': 'pending', '0221 1000003': 'confirmed'}
    assert db.execute("select phone from contacts where id='c1'").fetchone()[0] is None
    assert db.execute("select phone from contacts where id='c3'").fetchone()[0] == '0221 1000003'
    assert 'Anna Becker' not in channels.gap_hint(db, 'L') and '0221 1000001' in channels.gap_hint(db, 'L')


def test_staff_contacts_off_the_sheet(tmp_path):
    from lead_scraper import export
    db = _db(tmp_path)
    db.execute("UPDATE leads SET research_status='qualify_done'")
    _contact(db, 'c1', 'Karl Meier', role='staff', role_text='Empfang')
    _contact(db, 'c2', 'Eva Lang', role='head_of_department', role_text='Leiterin Verwaltung')
    f, c, _ = export.full_rows(db, 'k')
    assert [r[2] for r in c[1:]] == ['Eva Lang']
    assert 'Karl Meier' not in repr(export.sales_rows(db, 'k'))


def test_created_contact_does_not_break_export(tmp_path):
    from lead_scraper import export
    db = _db(tmp_path, website='https://paeschke.de')
    db.execute("UPDATE leads SET research_status='qualify_done'")
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de'], url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    sales = export.sales_rows(db, 'k')
    leads, contacts, _ = export.full_rows(db, 'k')
    assert any(r[2] == 'Frank Schauf' and r[-1].startswith('frank.schauf@') for r in contacts[1:])


def test_notfallnummern_page_numbers_are_third_party(tmp_path):
    db = _db(tmp_path, main_phone='+492212977279', website='https://cp-immo.de', name='CP Immobilienverwaltung')
    _page(db, 'kontakt', ['CP Immobilienverwaltung 50937 Köln', 'Fon: 0221.2977.279 · Fax: 0221.2977.281'],
          url='https://cp-immo.de/kontakt')
    _page(db, 'tenant', ['Notfallnummern', 'Gerhard Zager GmbH, Leverkusen · Tel: 0214- 62755', 'Tel.: 0221- 555 122',
                         'Tel: 0221 9777675 · www.zierden.info', 'Mobil: 0163- 640 21 49',
                         'Unsere Zentrale: 0221 2977 280'], url='https://cp-immo.de/notfallnummern')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    ph = {r['key'] if 'key' in r else v: r['label'] for (_, v), r in _ch(db, 'phone').items()}
    assert ph['0214- 62755'] == 'third_party' and ph['0221- 555 122'] == 'third_party'
    assert ph['0221 9777675'] == 'third_party' and ph['0163- 640 21 49'] == 'third_party'     # mobile too
    assert ph['0221 2977 280'] == 'office'                                      # same switchboard root
    assert db.execute('select main_phone from leads').fetchone()[0] == '+492212977279'


def _an(channels, main):
    return {'channels': channels, 'lead': {'main_phone': main}}


def _c(kind, value, label='office', page_kind='other', seen=1, url='u'):
    return {'kind': kind, 'value': value, 'label': label, 'page_kind': page_kind, 'seen': seen, 'url': url}


def test_export_cap_ordering_and_extension_dedup():
    from lead_scraper import export
    chs = [_c('phone', '0221 1112200-0', page_kind='impressum'),
           _c('phone', '0221 1112200-23'),                                      # extension of 0221 111-0? no: of main
           _c('phone', '0221 5550000', page_kind='other', seen=5),
           _c('phone', '0221 1112299', page_kind='other'),                  # main root, not Impressum
           _c('phone', '0222 7770000', page_kind='kontakt'),
           _c('phone', '0221 9998888', label='third_party', seen=9),
           _c('phone', '0221 1112200', page_kind='home')]
    main = '0221 1112200'
    out = [x['value'] for x in export.office_values(_an(chs, main), 'phone', main)]
    assert len(out) == 2                                                    # main + 2 = 3 numbers
    assert out[0] == '0222 7770000'                                         # Kontakt page first
    assert out[1] == '0221 1112299'                                         # then the main number's root
    assert '0221 1112200-0' not in out and '0221 1112200-23' not in out             # extensions of main dropped
    mails = [_c('email', 'a@x.de', page_kind='other', seen=3), _c('email', 'info@x.de', page_kind='kontakt'),
             _c('email', 'b@x.de', page_kind='kontakt', seen=2)]
    got = [x['value'] for x in export.office_values(_an(mails, 'main@x.de'), 'email', 'main@x.de')]
    assert got == ['info@x.de']                                             # cap 2 incl. main, role address first


def test_rule_scan_is_pending_changes_nothing_then_deep_confirms(tmp_path):
    from lead_scraper import export
    db = _db(tmp_path, website='https://paeschke.de')
    db.execute("UPDATE leads SET research_status='qualify_done'")
    _page(db, 'impressum', ['Telefon: 0221 4758013', 'E-Mail: info@paeschke.de'], url='https://paeschke.de/impressum/')
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de'], url='https://paeschke.de/team/')
    r = channels.scan_lead(db, 'L')                                   # Qualify / CLI
    assert not r['main_phone'] and not r['general_email']
    assert {x['status'] for x in core.rows(db, 'select status from channels')} == {'pending'}
    assert db.execute('select main_phone, general_email from leads').fetchone()[:] == (None, None)
    assert db.execute('select count(*) from contacts').fetchone()[0] == 0     # no channels: contact yet
    assert channels.gap_hint(db, 'L') != ''                                   # direct e-mail, person not linked
    f, c, _ = export.full_rows(db, 'k')
    assert all(x[-1] == '' for x in c[1:])                                    # nothing in E-Mail direkt
    assert f[1][f[0].index('Telefon Zentrale')] == ''
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)                    # Deep
    assert {x['status'] for x in core.rows(db, 'select status from channels')} == {'confirmed'}
    assert db.execute('select main_phone, general_email from leads').fetchone()[:] == ('0221 4758013', 'info@paeschke.de')
    assert db.execute("select count(*) from contacts where id like 'channels:%'").fetchone()[0] == 1
    f, c, _ = export.full_rows(db, 'k')
    assert any(x[-1].startswith('frank.schauf@') for x in c[1:])


def test_unclear_and_third_party_are_never_confirmed(tmp_path):
    db = _db(tmp_path)
    _page(db, 'team', ['Mobil: 0171 1234567'])                                # mobile, nobody named -> unclear
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    assert [x['status'] for x in core.rows(db, "select status from channels where label='unclear'")] == ['pending']


def test_staff_blocks_on_own_site_are_not_third_party(tmp_path):
    db = _db(tmp_path, main_phone='0201 8123456', website='https://covivio.de', name='Covivio Immobilien GmbH')
    _page(db, 'kontakt', ['Covivio Immobilien 45127 Essen', 'Telefon: 0201 8123456'], url='https://covivio.de/kontakt')
    _page(db, 'search', ['Notdienst und Ansprechpartner', 'Karolina Fasthoff · Telefon: 0208 97064 – 382',
                         'Udo Syckor · Telefon: 030 221 821 – 793', 'Aiman Mohammad · Telefon: 030 221821 – 738',
                         'Malte · Wallschläger · Head of International · Asset Management · Tel: +494032823128'],
          url='https://covivio.de/partner/ansprechpartner')
    _page(db, 'tenant', ['Ausschreibung', 'Dacharbeiten Steildach Mustergasse', 'Anfrage-Nr. 4711 Tel: 0201 7770000 Dachdecker Meier GmbH'],
          url='https://covivio.de/ausschreibungen/dach')
    channels.scan_lead(db, 'L')
    ph = {v: r for (_, v), r in _ch(db, 'phone').items()}
    for v in ('0208 97064 – 382', '030 221 821 – 793', '030 221821 – 738', '+494032823128'):
        k = [x for x in ph if core.phone_key(x) == core.phone_key(v)]
        assert k and ph[k[0]]['label'] != 'third_party', v
    t = [r for r in ph.values() if r['label'] == 'third_party']
    assert len(t) == 1 and 'Dachdecker' in t[0]['quote'] and 'other business' in t[0]['reason']


def test_ensure_contacts_applies_role_rules(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de', name='Paeschke Hausverwaltung GmbH')
    _page(db, 'team', ['Anna Berg – Talent Acquisition Manager · anna.berg@paeschke.de',
                       'Dajana Kischkat – Architekt · dajana.kischkat@paeschke.de',
                       'Lena Meier – Leiterin Hausverwaltung · lena.meier@paeschke.de'],
          url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L', 'deep_rule', confirm=True)
    cs = {r['person']: r for r in core.rows(db, 'select * from contacts')}
    assert cs['Anna Berg']['role'] == 'staff' and cs['Anna Berg']['email'] is None
    assert 'Dajana Kischkat' not in cs                      # a qualification is no designation
    assert cs['Lena Meier']['role'] == 'head_of_department'
