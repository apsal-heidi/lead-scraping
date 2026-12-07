from lead_scraper import linkedin


def test_name_and_company_checks():
    assert linkedin.name_ok('Dr. Uwe Heimbürge', 'Uwe Heimbürge', 'https://de.linkedin.com/in/uwe-heimbuerge-123')
    assert linkedin.name_ok('Marcel Sonntag', '', 'https://www.linkedin.com/in/marcel-sonntag')
    assert not linkedin.name_ok('Marcel Sonntag', 'Marcel Meier', 'https://www.linkedin.com/in/marcel-meier')
    assert linkedin.company_ok('Neue Lübecker Norddeutsche Baugenossenschaft', 'NEUE LÜBECKER Norddeutsche Baugenossenschaft eG')
    assert not linkedin.company_ok('Neue Lübecker Norddeutsche Baugenossenschaft', 'Vonovia SE')


def test_profile_url_shape():
    assert linkedin.PROFILE_RX.match('https://de.linkedin.com/in/uwe-heimbuerge/')
    assert not linkedin.PROFILE_RX.match('https://www.linkedin.com/company/neue-luebecker/')
    assert not linkedin.PROFILE_RX.match('https://www.linkedin.com/pub/dir/uwe/heimbuerge/')


class _Rec(dict):
    pass


def test_find_profile_requires_trace(monkeypatch):
    lead = {'id': 'L1', 'name': 'Neue Lübecker Norddeutsche Baugenossenschaft', 'city': 'Hamburg'}
    c = {'person': 'Marcel Sonntag', 'role_text': 'Vorstand'}
    item = {'url': 'https://de.linkedin.com/in/marcel-sonntag-1', 'name_on_profile': 'Marcel Sonntag',
            'company_on_profile': 'NEUE LÜBECKER Norddeutsche Baugenossenschaft eG'}
    rec = {'items': [item], 'sources': [], 'opened': [], 'citations': []}
    monkeypatch.setattr(linkedin.search, 'run_search', lambda *a, **k: rec)
    assert linkedin.find_profile(None, lead, c) is None          # model answer only, not in the search trace
    rec['sources'] = ['https://de.linkedin.com/in/marcel-sonntag-1']
    assert linkedin.find_profile(None, lead, c) == 'https://de.linkedin.com/in/marcel-sonntag-1'


def test_surname_alone_is_not_enough():
    assert not linkedin.name_ok('Herr Schubert', 'Alexander Schubert', 'https://de.linkedin.com/in/alexander-schubert')


def _db(tmp_path):
    from lead_scraper import core
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id, name, city) VALUES('L1', 'Muster Hausverwaltung GmbH', 'Hamburg')")
    for person, role in [('Anna Muster', 'CEO_owner'), ('Ben Klein', 'staff'), ('Carla Weiss', 'staff')]:
        db.execute("INSERT INTO contacts(lead_id, person, role, status) VALUES('L1', ?, ?, 'found')", (person, role))
    db.commit()
    return db


def test_public_links_match_any_role_by_full_name(tmp_path):
    db = _db(tmp_path)
    lead = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'city': 'Hamburg'}
    links = {'https://de.linkedin.com/in/ben-klein-42', 'https://www.linkedin.com/in/klein-xyz',
             'https://www.linkedin.com/company/muster'}
    assert linkedin.match_public(db, lead, links) == 1
    got = {r['person']: r['linkedin'] for r in db.execute('SELECT person, linkedin FROM contacts')}
    assert got['Ben Klein'] == 'https://de.linkedin.com/in/ben-klein-42'      # staff: public link is fine
    assert got['Anna Muster'] is None and got['Carla Weiss'] is None


def test_explicit_search_only_for_senior_people(tmp_path, monkeypatch):
    db = _db(tmp_path)
    lead = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'city': 'Hamburg'}
    asked = []
    monkeypatch.setattr(linkedin, 'find_profile', lambda db, lead, c, client=None: asked.append(c['person']))
    cs = [dict(r) for r in db.execute('SELECT * FROM contacts')]
    linkedin.run(db, [(lead, c) for c in cs], client=object(), mode='person')
    assert asked == ['Anna Muster']


def test_lead_mode_one_call_for_all_senior_people(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.execute("INSERT INTO contacts(lead_id, person, role, status) VALUES('L1', 'Dirk Ost', 'head_of_department', 'found')")
    lead = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'city': 'Hamburg'}
    calls = []
    def fake(db, step, lead_id, prompt, fmt, **k):
        calls.append(prompt)
        return {'items': [{'person': 'Anna Muster', 'url': 'https://de.linkedin.com/in/anna-muster',
                           'name_on_profile': 'Anna Muster', 'company_on_profile': 'Muster Hausverwaltung'}],
                'sources': ['https://de.linkedin.com/in/anna-muster'], 'opened': [], 'citations': []}
    monkeypatch.setattr(linkedin.search, 'run_search', fake)
    r = linkedin.run(db, [(lead, c) for c in linkedin.senior_contacts(db, 'L1')], client=object(), mode='lead')
    assert len(calls) == 1 and 'Anna Muster' in calls[0] and 'Dirk Ost' in calls[0]
    assert r == {'looked_up': 2, 'found': 1}
    got = {r['person']: r['linkedin'] for r in db.execute('SELECT person, linkedin FROM contacts')}
    assert got['Anna Muster'] == 'https://de.linkedin.com/in/anna-muster' and got['Dirk Ost'] == ''


def test_page_links_read_raw_html_bytes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lead_scraper import crawl
    db = _db(tmp_path)
    db.execute("INSERT INTO pages(id, lead_id, url, kind) VALUES('P1', 'L1', 'https://muster.de/team', 'team')")
    db.commit()
    body = b'<a href="https://de.linkedin.com/in/anna-muster-1">LinkedIn</a> <a href="https://linkedin.com/company/x">'
    monkeypatch.setattr(crawl.Fetcher, '_cache_get', lambda self, url, *a, **k: SimpleNamespace(body=body))
    assert linkedin.page_links(db, 'L1') == {'https://de.linkedin.com/in/anna-muster-1'}
