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


def _contact(db, cid, person):
    db.execute("INSERT INTO contacts(id,lead_id,person,status) VALUES(?,?,?,'found')", (cid, 'L', person))
    db.commit()


def _ch(db, kind=None):
    return {(r['kind'], r['value']): r for r in core.rows(db, 'SELECT * FROM channels')
            if kind is None or r['kind'] == kind}


def test_delseit_impressum_phone_is_office_fax_same_number_still_phone(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Hausverwaltungen Dr. Wolfgang Delseit Emmastr. 3 50937 Köln',
                            'Telefon: (0221-4758013) · Telefax: (0221-4758013) · E-Mail:'])
    _contact(db, 'c1', 'Dr. Wolfgang Delseit')
    r = channels.scan_lead(db, 'L')
    ph = _ch(db, 'phone')
    assert list(ph) == [('phone', '0221-4758013')] and ph[('phone', '0221-4758013')]['label'] == 'office'
    assert r['main_phone'] is True
    assert db.execute("select main_phone from leads").fetchone()[0] == '0221-4758013'


def test_fax_only_number_is_skipped(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Telefon: 0221 4758013', 'Fax: 0221 4758099'])
    channels.scan_lead(db, 'L')
    assert [v for _, v in _ch(db, 'phone')] == ['0221 4758013']


def test_obfuscated_and_generic_email_office_third_party_skipped(tmp_path):
    db = _db(tmp_path)
    _page(db, 'kontakt', ['Hausverwaltungen Dr. Wolfgang Delseit 50937 Köln',
                          'E-Mail: info (at) delseit (dot) de', 'Mail: verwaltung[at]delseit.de',
                          'Aufsicht: poststelle@bfdi.bund.de', 'Webdesign: hallo@agentur.de'])
    channels.scan_lead(db, 'L')
    em = _ch(db, 'email')
    assert set(v for _, v in em) == {'info@delseit.de', 'verwaltung@delseit.de'}
    assert all(r['label'] == 'office' for r in em.values())
    assert db.execute("select general_email from leads").fetchone()[0] == 'info@delseit.de'


def test_person_email_direct_linked_and_fills_contact(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Dr. Wolfgang Delseit')
    _contact(db, 'c2', 'Yannick Steffen Delseit')
    _page(db, 'team', ['Team', 'w.delseit@delseit.de', 'delseit@delseit.de', 'xyz.abc@delseit.de'])
    channels.scan_lead(db, 'L')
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
    channels.scan_lead(db, 'L')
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
    channels.scan_lead(db, 'L')
    assert _ch(db, 'phone')[('phone', '0221 5551234')]['label'] == 'office'


def test_mobile_linked_or_unclear(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Anna Becker')
    _page(db, 'team', ['Anna Becker, Mobil: 0171 1234567', 'Notfall', 'Notfall Mobil: 0172 7654321'])
    channels.scan_lead(db, 'L')
    ph = _ch(db, 'phone')
    assert ph[('phone', '0171 1234567')]['label'] == 'mobile' and ph[('phone', '0171 1234567')]['contact_id'] == 'c1'
    assert ph[('phone', '0172 7654321')]['label'] == 'unclear'
    assert db.execute("select phone_type from contacts where id='c1'").fetchone()[0] == 'mobile'


def test_idempotent_rerun(tmp_path):
    db = _db(tmp_path)
    _page(db, 'impressum', ['Telefon: 0221 4758013', 'E-Mail: info@delseit.de'])
    channels.scan_lead(db, 'L')
    channels.scan_lead(db, 'L', 'deep_rule')
    assert db.execute('select count(*) from channels').fetchone()[0] == 2
    assert {r['source'] for r in core.rows(db, 'select source from channels')} == {'deep_rule'}


def test_third_party_page_ignored(tmp_path):
    db = _db(tmp_path)
    _page(db, 'search', ['Telefon: 0221 1112223'], url='https://branchenbuch.de/delseit')
    channels.scan_lead(db, 'L')
    assert db.execute('select count(*) from channels').fetchone()[0] == 0


def _unclear_setup(tmp_path):
    db = _db(tmp_path)
    _contact(db, 'c1', 'Anna Becker')
    _page(db, 'team', ['Team', 'Zuständig für Mieter', 'Mobil: 0171 1234567'])
    channels.scan_lead(db, 'L')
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
    r = channels.scan_lead(db, 'L')
    assert r['main_phone'] and r['general_email']
    assert db.execute('select main_phone, general_email from leads').fetchone()[:] == ('0221 4758013', 'info@delseit.de')


def test_email_with_name_in_same_block_is_direct_even_without_contact(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de',
                       'Silke Böckelmann – Empfang · silke.boeckelmann@paeschke.de',
                       'Milan-Kristoffer · Otte · Head of Asset Management · MiOtte@paeschke.de',
                       'Anna Berger · xyz.abc@paeschke.de'], url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L')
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
    channels.scan_lead(db, 'L')
    assert _ch(db, 'email')[('email', 'fschauf@paeschke.de')]['contact_id'] == 'c9'


def test_role_and_branch_locals_are_office(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _page(db, 'kontakt', ['Hausverwaltungen Dr. Wolfgang Delseit 50937 Köln', 'datenschutz@paeschke.de',
                          'rhein-main@paeschke.de', 'koeln@paeschke.de', 'niederlassung-nord@paeschke.de',
                          'service@paeschke.de', 'ab@paeschke.de'], url='https://paeschke.de/kontakt/')
    channels.scan_lead(db, 'L')
    em = {v: r['label'] for (_, v), r in _ch(db, 'email').items()}
    assert em['ab@paeschke.de'] == 'unclear'
    assert {v: l for v, l in em.items() if v != 'ab@paeschke.de'} == {
        v: 'office' for v in ('datenschutz@paeschke.de', 'rhein-main@paeschke.de', 'koeln@paeschke.de',
                              'niederlassung-nord@paeschke.de', 'service@paeschke.de')}


def test_phone_glued_to_email_is_stripped(tmp_path):
    db = _db(tmp_path, website='https://terhuerne-properties.com')
    _page(db, 'impressum', ['Terhürne Properties 50937 Köln · +49 211 91309730office@terhuerne-properties.com'],
          url='https://terhuerne-properties.com/impressum/')
    channels.scan_lead(db, 'L')
    em = _ch(db, 'email')
    assert list(em) == [('email', 'office@terhuerne-properties.com')]
    assert em[('email', 'office@terhuerne-properties.com')]['label'] == 'office'


def test_direct_email_without_contact_creates_staff_contact_idempotent(tmp_path):
    db = _db(tmp_path, website='https://paeschke.de')
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de',
                       'Milan-Kristoffer · Otte · Head of Asset Management · MiOtte@paeschke.de'],
          url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L')
    channels.scan_lead(db, 'L', 'deep_rule')
    cs = {r['person']: r for r in core.rows(db, 'select * from contacts')}
    assert len(cs) == 2
    f = cs['Frank Schauf']
    assert f['id'].startswith('channels:') and f['role'] == 'staff' and f['role_text'] == 'Projektleitung'
    assert f['email'] == 'frank.schauf@paeschke.de' and f['status'] == 'found' and f['url'] == 'https://paeschke.de/team/'
    assert cs['Milan-Kristoffer Otte']['role_text'] == 'Head of Asset Management'
    ch = _ch(db, 'email')[('email', 'frank.schauf@paeschke.de')]
    assert ch['contact_id'] == f['id'] and ch['label'] == 'direct'


def test_created_contact_does_not_break_export(tmp_path):
    from lead_scraper import export
    db = _db(tmp_path, website='https://paeschke.de')
    db.execute("UPDATE leads SET research_status='qualify_done'")
    _page(db, 'team', ['Frank Schauf – Projektleitung · frank.schauf@paeschke.de'], url='https://paeschke.de/team/')
    channels.scan_lead(db, 'L')
    sales = export.sales_rows(db, 'k')
    leads, contacts, _ = export.full_rows(db, 'k')
    assert any(r[2] == 'Frank Schauf' and r[-1].startswith('frank.schauf@') for r in contacts[1:])
