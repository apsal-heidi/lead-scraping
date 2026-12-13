"""Overpass mirrors and the non-fatal OSM step (11 Dec 2026: overpass-api.de answered HTTP 502)."""
from lead_scraper import osm, runplan


def test_fetch_rotates_mirrors(tmp_path, monkeypatch):
    monkeypatch.delenv('LS_OVERPASS_URLS', raising=False)
    seen = []

    def post(query, url=None):
        seen.append(url)
        if len(seen) < 2:
            raise osm.OverpassError('HTTP 502')
        return {'elements': []}
    monkeypatch.setattr(osm, '_post', post)
    osm.fetch((50.0, 6.0, 50.1, 6.1), cache_dir=tmp_path, sleep=lambda s: None)
    assert seen[0] == osm.OVERPASS_URL and seen[1] == osm.OVERPASS_MIRRORS[0]


def test_env_overrides_urls(monkeypatch):
    monkeypatch.setenv('LS_OVERPASS_URLS', 'https://a.example/api, https://b.example/api')
    assert osm.overpass_urls() == ['https://a.example/api', 'https://b.example/api']


def test_osm_step_failure_is_not_fatal(monkeypatch):
    calls = {}

    def boom(db, ags, **k):
        raise osm.OverpassError('Overpass failed after 3 tries: HTTP 502')
    monkeypatch.setattr(osm, 'run_area', boom)
    monkeypatch.setattr(runplan, 'ctl_set', lambda db, k, v: calls.setdefault(k, v))
    monkeypatch.setattr(runplan, '_is_legacy', lambda ctx: False)

    class Ctx:
        db = None
        city = {'wave': 1, 'ags': '11000000', 'slug': 'x'}
    rep = runplan.ad_osm(Ctx())
    assert 'skipped' in rep and 'osm_retry:11000000' in calls


def _w3ctx(ags):
    class Ctx:
        db = None
        city = {'wave': 3, 'ags': ags, 'slug': 'x', 'county_ags': '99999'}
    return Ctx()


def test_osm_wave3_failure_is_not_fatal_and_cools_down(monkeypatch):
    ctl, n = {}, []

    def boom(db, area, **k):
        n.append(area)
        raise osm.OverpassError('Overpass failed after 3 tries: Expecting value')
    monkeypatch.setattr(osm, 'run_area', boom)
    monkeypatch.setattr(runplan, 'ctl_set', lambda db, k, v: ctl.setdefault(k, v))
    monkeypatch.setattr(runplan, 'ctl_get', lambda db, k: ctl.get(k))
    monkeypatch.setattr(runplan, '_is_legacy', lambda ctx: False)
    monkeypatch.setattr(runplan, '_OSM_COUNTY_FAILED', {})
    rep = runplan.ad_osm(_w3ctx('99999001'))
    assert 'skipped' in rep and 'osm_county:99999' not in ctl and 'osm_retry_county:99999' in ctl
    rep2 = runplan.ad_osm(_w3ctx('99999002'))
    assert 'skipped' in rep2 and n == ['99999']
    # cooldown over: queried again
    runplan._OSM_COUNTY_FAILED['99999'] -= runplan.OSM_COUNTY_COOLDOWN + 1
    runplan.ad_osm(_w3ctx('99999003'))
    assert n == ['99999', '99999']


def test_osm_wave3_success_sets_county(monkeypatch):
    ctl = {}
    monkeypatch.setattr(osm, 'run_area', lambda db, area, **k: {'ok': 1})
    monkeypatch.setattr(runplan, 'ctl_set', lambda db, k, v: ctl.setdefault(k, v))
    monkeypatch.setattr(runplan, 'ctl_get', lambda db, k: ctl.get(k))
    monkeypatch.setattr(runplan, '_is_legacy', lambda ctx: False)
    monkeypatch.setattr(runplan, '_OSM_COUNTY_FAILED', {})
    assert runplan.ad_osm(_w3ctx('99999001')) == {'ok': 1}
    assert 'osm_county:99999' in ctl and 'osm_retry_county:99999' not in ctl
