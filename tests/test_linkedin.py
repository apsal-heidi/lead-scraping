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


def test_match_public_posts_only_auto_ties(tmp_path, monkeypatch):
    db = _db(tmp_path)
    lead = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'city': 'Hamburg'}
    cand = lambda tie: (lambda db, lead, people, *a, **k: [(p, 'https://de.linkedin.com/in/ben-klein-42', tie) for p in people if p == 'Ben Klein'])
    monkeypatch.setattr(linkedin, 'post_candidates', cand('company'))
    assert linkedin.match_public(db, lead, set()) == 0
    monkeypatch.setattr(linkedin, 'post_candidates', cand('title'))
    assert linkedin.match_public(db, lead, set()) == 1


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


def _trace(lead_id, *urls, step='search.contacts'):
    return {'lead_id': lead_id, 'step': step, 'sources': list(urls), 'opened': [], 'citations': []}


def test_trace_links_incremental_index_without_path_glob(tmp_path, monkeypatch):
    import json
    cache = tmp_path / 'search'
    cache.mkdir()
    monkeypatch.setattr(linkedin.search, 'SEARCH_CACHE', cache)
    monkeypatch.setattr(linkedin, '_TRACE_INDEX', {})
    monkeypatch.setattr(linkedin, '_TRACE_FILES', set())

    def no_glob(self, *a, **k):
        raise AssertionError('Path.glob on the search cache')
    monkeypatch.setattr(type(cache), 'glob', no_glob)

    max_url = 'https://www.linkedin.com/in/max-muster'
    (cache / 'a.json').write_text(json.dumps(_trace('L1', max_url, 'https://example.com/team')))
    (cache / 'b.json').write_text(json.dumps(_trace('L2', 'https://de.linkedin.com/in/erika-beispiel')))
    (cache / 'skip.json').write_text(json.dumps(_trace('L1', 'https://www.linkedin.com/in/other-person', step='search.linkedin')))
    (cache / 'note.txt').write_text('not json')
    assert linkedin.trace_links('L1') == {max_url}
    assert linkedin.trace_links('L2') == {'https://de.linkedin.com/in/erika-beispiel'}
    assert linkedin.trace_links('L3') == set()

    new_url = 'https://www.linkedin.com/in/max-muster-2'                  # added after the first call
    (cache / 'c.json').write_text(json.dumps(_trace('L1', new_url)))
    (cache / 'half.json').write_text('{"lead_id": "L1", "sour')            # half-written
    assert linkedin.trace_links('L1') == {max_url, new_url}
    assert 'half.json' not in linkedin._TRACE_FILES and 'c.json' in linkedin._TRACE_FILES

    late_url = 'https://www.linkedin.com/in/max-muster-3'
    (cache / 'half.json').write_text(json.dumps(_trace('L1', late_url)))   # finished later: retried
    assert linkedin.trace_links('L1') == {max_url, new_url, late_url}


def test_trace_links_missing_cache_dir_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(linkedin.search, 'SEARCH_CACHE', tmp_path / 'nope')
    monkeypatch.setattr(linkedin, '_TRACE_INDEX', {})
    monkeypatch.setattr(linkedin, '_TRACE_FILES', set())
    assert linkedin.trace_links('L1') == set()


def test_company_ok_loose_tokens():
    lead = {'name': 'Hausverwaltung Dortmund | WEG & Miete | Mustermann', 'city': 'Dortmund',
            'website': 'https://www.mustermann-hausverwaltungen-gmbh.de'}
    assert not linkedin.company_ok(lead['name'], 'Mustermann Hausverwaltungen GmbH')          # old rule: city token
    assert linkedin.company_ok(lead['name'], 'Mustermann Hausverwaltungen GmbH', lead)
    assert not linkedin.company_ok(lead['name'], 'Dortmund Immobilien AG', lead)             # city token never counts
    assert not linkedin.company_ok(lead['name'], '', lead)                                   # empty stays rejected
    assert linkedin.company_ok('Immo X', 'Roeder GmbH', {'name': 'Immo X', 'city': 'Y', 'website': 'https://roeder-hv.de'})
    assert linkedin.match_tokens({'name': 'Hausverwaltung Dortmund', 'city': 'Dortmund', 'website': 'https://röder-hv.de'}) == {'roeder'}


def test_post_candidates_need_firm_tie():
    lead = {'id': 'L1', 'name': 'Alphabau Hausverwaltungen GmbH', 'city': 'Dortmund', 'website': 'alphabau-hv.de'}
    base = 'https://de.linkedin.com/posts/max-peter-mustermann-2ab025216_'
    tied = {base + 'neues-aus-der-alphabau-hausverwaltung-activity-1-x': ''}
    r = linkedin.post_candidates(None, lead, ['Max Mustermann'], tied, set())
    assert r == [('Max Mustermann', 'https://de.linkedin.com/in/max-peter-mustermann-2ab025216', 'title')]
    untied = {base + 'happy-friday-activity-1-x': 'Max Mustermann on LinkedIn'}
    assert linkedin.post_candidates(None, lead, ['Max Mustermann'], untied, set())[0][2] == ''
    assert linkedin.post_candidates(None, lead, ['Max Mustermann'], {}, {base + 'x-activity-1'})[0][2] == 'own'
    # company page slug (no id) and a different person are ignored
    assert not linkedin.post_candidates(None, lead, ['Max Mustermann'], {'https://de.linkedin.com/posts/mustermann-gruppe_x-activity-1': ''}, set())
    assert not linkedin.post_candidates(None, lead, ['Eva Meier'], tied, set())
    comp = {'https://de.linkedin.com/company/alphabau-hausverwaltungen-gmbh'}
    assert linkedin.post_candidates(None, lead, ['Max Mustermann'], untied, set(), comp)[0][2] == 'company'
    assert linkedin.post_candidates(None, lead, ['Max Mustermann'], untied, set(), {'https://de.linkedin.com/company/other-gmbh'})[0][2] == ''


def _short_db(tmp_path, texts):
    import json, sqlite3
    db = sqlite3.connect(':memory:')
    db.execute('create table pages (id text, lead_id text, url text, kind text, blocks_json text)')
    db.execute('insert into pages values (?,?,?,?,?)', ('p', 'L1', 'u', 'impressum', json.dumps([{'id': 'b0', 'text': t} for t in texts])))
    return db


def test_short_acronym_paths():
    # (a) literal token of the lead name
    lead = {'id': 'L1', 'name': 'BKM Immobilien', 'city': 'Dortmund', 'website': None}
    assert linkedin.short_paths(lead) == {'bkm': 'a'}
    assert linkedin.company_ok(lead['name'], 'BKM | Geschaeftsfuehrer', lead)
    # (b) website domain stem / stem followed by a generic word
    lead = {'id': 'L1', 'name': 'Muster Verwaltung', 'city': 'Dortmund', 'website': 'https://www.hwg-immobilien.de'}
    assert linkedin.short_paths(lead).get('hwg') == 'b'
    lead2 = dict(lead, website='https://hwgimmobilien.de')
    assert linkedin.short_paths(lead2).get('hwg') == 'b'
    assert linkedin.company_ok(lead['name'], 'HWG', lead)
    # (c) token of the Impressum company name
    lead = {'id': 'L1', 'name': 'Muster Verwaltung', 'city': 'Dortmund', 'website': 'https://muster.de'}
    db = _short_db(None, ['Impressum · Angaben gemäß § 5 TMG: KSA Hausverwaltung GmbH · Weg 1'])
    assert linkedin.short_paths(lead, db).get('ksa') == 'c'
    assert linkedin.company_ok(lead['name'], 'KSA', lead, db)
    assert not linkedin.company_ok(lead['name'], 'KSA', lead)                                  # no pages -> no path c
    # (d) initials of the first >=3 words
    lead = {'id': 'L1', 'name': 'Berliner Kunst Messe GmbH', 'city': 'Dortmund', 'website': None}
    assert linkedin.short_paths(lead) == {'bkm': 'd'}
    assert linkedin.company_ok(lead['name'], 'BKM Gruppe', lead)


def test_short_acronym_rejections():
    lead = {'id': 'L1', 'name': 'Berliner Kunst Messe GmbH', 'city': 'Dortmund', 'website': 'https://bkm-messe.de'}
    assert not linkedin.company_ok(lead['name'], 'XYZ Beratung', lead)                         # made-up acronym
    assert not linkedin.company_ok(lead['name'], 'Vonovia SE', lead)
    stop = {'id': 'L1', 'name': 'WEG Verwaltung Muster', 'city': 'Dortmund', 'website': 'https://hv-muster.de'}
    assert 'weg' not in linkedin.short_tokens(stop) and 'hv' not in linkedin.short_tokens(stop)
    assert not linkedin.company_ok(stop['name'], 'WEG Service', stop)
    assert not linkedin.company_ok(stop['name'], 'IT Services', stop)
    # substring of a longer word never counts
    assert not linkedin.company_ok(lead['name'], 'Bkmann Consulting', lead)
    # city initials never count (Hamburg Immobilien Hausverwaltung -> HIH is fine, but HH for Hamburg is not)
    city = {'id': 'L1', 'name': 'Hanse Haus Verwaltung', 'city': 'Hamburg Harburg', 'website': None}
    assert 'hh' not in linkedin.short_tokens(city)


def test_verify_candidates_outcomes(tmp_path, monkeypatch):
    db = _db(tmp_path)
    lead = {'id': 'L1', 'name': 'Nordlicht Hausverwaltung GmbH', 'city': 'Hamburg'}
    cands = [('Anna Muster', 'https://de.linkedin.com/in/anna-muster-1'), ('Ben Klein', 'https://www.linkedin.com/in/ben-klein-2'),
             ('Carla Weiss', 'https://www.linkedin.com/in/carla-weiss-3'), ('Dirk Nord', 'https://www.linkedin.com/in/dirk-nord-4')]
    items = [{'person': 'Anna Muster', 'url': 'https://www.linkedin.com/in/anna-muster-1', 'name_on_profile': 'Anna Muster',
              'company_on_profile': 'Geschäftsführerin, Nordlicht Hausverwaltung'},
             {'person': 'Ben Klein', 'url': 'https://www.linkedin.com/in/ben-klein-2', 'name_on_profile': 'Ben Klein',
              'company_on_profile': 'Beispiel Podcast'},
             {'person': 'Carla Weiss', 'url': 'https://www.linkedin.com/in/carla-weiss-3', 'name_on_profile': 'Carla Weiss',
              'company_on_profile': 'Selbstständig'}]
    rec = {'items': items, 'sources': [i['url'] for i in items], 'opened': [], 'citations': []}
    monkeypatch.setattr(linkedin.search, 'run_search', lambda *a, **k: rec)
    out = linkedin.verify_candidates_lead(db, lead, cands)
    assert out == {cands[0][1]: 'verified', cands[1][1]: 'contradicted', cands[2][1]: 'inconclusive'}   # 4th candidate not asked
    rec['sources'] = []                                       # profile not in the search trace: nothing is verified
    assert set(linkedin.verify_candidates_lead(db, lead, cands[:2]).values()) == {'inconclusive'}


def test_verify_budget_cap(tmp_path, monkeypatch):
    import pytest
    db = _db(tmp_path)
    db.execute("INSERT INTO usage(at, step, lead_id, model, input_tokens, output_tokens, cost_usd) "
               "VALUES('t', 'search.linkedin_verify', 'L1', 'm', 1, 1, 8.0)")
    db.commit()
    called = []
    monkeypatch.setattr(linkedin.search, 'run_search', lambda *a, **k: called.append(1))
    with pytest.raises(linkedin.VerifyBudgetExceeded):
        linkedin.verify_candidates_lead(db, {'id': 'L1', 'name': 'Muster', 'city': None}, [('Anna Muster', 'https://www.linkedin.com/in/a-1')])
    assert not called


def test_unsure_column_migration_and_link_runs(tmp_path):
    from lead_scraper import core, xlsx
    db = core.connect(tmp_path / 'm.sqlite')
    assert 'linkedin_unsure' in {r[1] for r in db.execute('PRAGMA table_info(contacts)')}
    db.close()
    assert 'linkedin_unsure' in {r[1] for r in core.connect(tmp_path / 'm.sqlite').execute('PRAGMA table_info(contacts)')}   # idempotent
    assert xlsx.link_runs('https://www.linkedin.com/in/anna-1 (unsicher)') == ('https://www.linkedin.com/in/anna-1', ' (unsicher)')
    assert xlsx.link_runs('https://www.linkedin.com/in/anna-1') == ('https://www.linkedin.com/in/anna-1', '')
    assert xlsx.link_runs('–') == (None, '–')


def test_company_match_strict():
    lead = {'id': 'L1', 'name': 'Walter Hausverwaltung', 'city': 'Hamburg', 'website': 'https://walter-tools.com'}
    f = linkedin.company_match_strict
    assert f(lead, 'Anna Muster', 'Walter Hausverwaltung GmbH', None, set()) == 'ok'
    assert f(lead, 'Anna Muster', 'Walter Tools', None, set()) == 'weak'                 # other business, same surname word
    assert f(lead, 'Anna Muster', 'Vonovia SE', None, set()) == 'none'
    lang = {'id': 'L2', 'name': 'Immobilienbuero Philip Lang', 'city': 'Kiel', 'website': None}
    assert f(lang, 'Philip Lang', 'Voelkel und Lang Sachverstaendige', None, set()) == 'weak'   # person's own surname never verifies
    dom = {'id': 'L3', 'name': 'Feldtange Immobilienverwaltung', 'city': 'Kiel', 'website': 'https://merz.com'}
    assert f(dom, 'Jesko Giessen', 'Merz Group', None, set()) == 'weak'                  # website label alone is not enough


def test_company_ok_alnum_and_containment():
    ok = linkedin.company_ok
    L = lambda n, w=None: {'id': 'x', 'name': n, 'city': 'Kiel', 'website': w}
    l = L('zz7 Immobilien- und Hausverwaltung', 'https://zz7.de')
    assert ok(l['name'], 'Zz7 Immobilien- Und Hausverwaltung GmbH', l, person='Max Muster')
    assert linkedin.alnum_or_contain_path(l, 'Zz7 Immobilien- Und Hausverwaltung GmbH') == 'a'
    l = L('Hausverwaltung Nord')
    assert ok(l['name'], 'Hausverwaltung Nord GmbH', l, person='Max Muster')
    assert linkedin.alnum_or_contain_path(l, 'Hausverwaltung Nord GmbH') == 'b'
    assert not ok(l['name'], 'Hausverwaltung Sued', l, person='Max Muster')
    l = L('Nord Immobilien')
    assert not ok(l['name'], 'Nordsee Marketing', l, person='Max Muster')
    l = L('Hausverwaltung Muster')
    assert linkedin.alnum_or_contain_path(l, 'Hausverwaltung Muster', 'Max Muster') is None
    assert linkedin.alnum_or_contain_path(L('ABC Hausverwaltung'), 'ABC Hausverwaltung GmbH') == 'a'
