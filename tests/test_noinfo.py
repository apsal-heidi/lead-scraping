import json

from lead_scraper import audit, core, noinfo


def _lead(db, i, name='X', status='qualify_done', **kw):
    cols = {'id': i, 'name': name, 'batch': 'hh', 'research_status': status, **kw}
    db.execute(f"INSERT INTO leads({','.join(cols)}) VALUES({','.join('?' * len(cols))})", list(cols.values()))
    db.commit()


def _page(db, lead, url, text='X Impressum'):
    db.execute("INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,'impressum',?)",
               (lead + url, lead, url, json.dumps([{'id': 'b0', 'text': text}])))


def _chan(db, lead, kind, value, label='office', status='confirmed'):
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,status) VALUES(?,?,?,?,?,?)",
               (lead + value, lead, kind, value, label, status))


def _state(db, i):
    r = core.rows(db, 'SELECT excluded, exclusion_evidence FROM leads WHERE id=?', (i,))[0]
    return r['excluded'], r['exclusion_evidence']


def test_excludes_lead_without_anything_and_is_idempotent(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a')
    r = noinfo.apply(db, 'hh')
    assert r == {'excluded': ['a'], 'lifted': []}
    ex, ev = _state(db, 'a')
    assert ex == 'no_information' and 'no website, phone or e-mail found' in ev
    assert noinfo.apply(db, 'hh') == {'excluded': [], 'lifted': []}


def test_not_yet_qualified_lead_is_kept(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', status='not_started')
    assert noinfo.apply(db, 'hh')['excluded'] == []


def test_lifted_when_website_phone_or_email_appears(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    for i in 'abc':
        _lead(db, i)
    noinfo.apply(db, 'hh')
    db.execute("UPDATE leads SET website='https://a.de' WHERE id='a'")
    db.execute("UPDATE leads SET main_phone='+49 40 123456' WHERE id='b'")
    db.execute("UPDATE leads SET general_email='x@c.de' WHERE id='c'")
    db.commit()
    assert sorted(noinfo.apply(db, 'hh')['lifted']) == ['a', 'b', 'c']
    assert _state(db, 'a') == (None, None)


def test_other_exclusions_untouched(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a', excluded='website_check', exclusion_evidence='quote')
    _lead(db, 'b', excluded='not_property_manager_name', exclusion_evidence='x', website='https://b.de')
    assert noinfo.apply(db, 'hh') == {'excluded': [], 'lifted': []}
    assert _state(db, 'a') == ('website_check', 'quote')
    assert _state(db, 'b') == ('not_property_manager_name', 'x')


def test_own_site_page_counts_directory_page_does_not(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'own', 'Rheinwohnungsbau')
    _lead(db, 'dir')
    _page(db, 'own', 'https://www.rheinwohnungsbau.de/impressum', 'Rheinwohnungsbau GmbH')
    for u in ('https://www.11880.com/x', 'https://www.northdata.de/y', 'https://www.handelsregister.de/z',
              'https://www.dasoertliche.de/a', 'https://www.gelbeseiten.de/b', 'https://www.facebook.com/c',
              'https://de.linkedin.com/d', 'https://www.xing.com/e', 'https://ebz-stellenboerse.de/f',
              'https://de.wikipedia.org/g', 'https://www.vdiv.de/h', 'https://www.immobilienscout24.de/i',
              'https://www.firmenwissen.de/j'):
        _page(db, 'dir', u, 'X Impressum')
    db.commit()
    assert noinfo.apply(db, 'hh')['excluded'] == ['dir']


def test_contact_with_phone_counts_contact_without_does_not(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    for i in 'abc':
        _lead(db, i)
    db.execute("INSERT INTO contacts(id,lead_id,person,phone) VALUES('1','a','P','+49 40 1')")
    db.execute("INSERT INTO contacts(id,lead_id,person,email) VALUES('2','b','P','p@b.de')")
    db.execute("INSERT INTO contacts(id,lead_id,person) VALUES('3','c','P')")
    db.commit()
    assert noinfo.apply(db, 'hh')['excluded'] == ['c']


def test_only_confirmed_non_third_party_channels_count(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    for i in 'abcd':
        _lead(db, i)
    _chan(db, 'a', 'phone', '+49 40 1')                                       # confirmed office
    _chan(db, 'b', 'phone', '+49 40 2', status='pending')
    _chan(db, 'c', 'email', 'c@c.de', label='third_party', status='confirmed')
    _chan(db, 'd', 'email', 'd@d.de', label='unclear', status='pending')
    db.commit()
    assert sorted(noinfo.apply(db, 'hh')['excluded']) == ['b', 'c', 'd']


def test_audit_check_6_flags_leftovers(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    _lead(db, 'a')
    res = audit.run_audit(db, 'hh', write=False)
    assert res['counts']['6'] == 1 and res['hard'] == 0
    noinfo.apply(db, 'hh')
    assert audit.run_audit(db, 'hh', write=False)['counts']['6'] == 0
