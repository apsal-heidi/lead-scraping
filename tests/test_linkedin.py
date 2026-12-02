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
