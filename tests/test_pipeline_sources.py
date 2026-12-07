"""Offline tests for the Stage 1 fill step (PLAN 4.2 web-search gap fill)."""
from lead_scraper import core, pipeline, search


def test_fill_inserts_trace_seen_candidates(tmp_path, monkeypatch):
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id,name,postcode,city,batch,source) VALUES('O1','Alt HV','22763','Hamburg','hamburg','overture')")
    db.commit()
    cands = [{'name_guess': 'Neu Hausverwaltung', 'url': 'https://www.neu-hv.de/kontakt', 'domain': 'neu-hv.de',
              'postcode': '22763', 'term': 'Hausverwaltung', 'seen': True},
             {'name_guess': 'Nur im Modelltext', 'url': 'https://erfunden.de', 'domain': 'erfunden.de',
              'postcode': '22763', 'term': 'Hausverwaltung', 'seen': False}]
    calls = {}
    def fake(db_, city, pcs, terms, max_calls, stats=None, **kw):
        calls.update(city=city, pcs=list(pcs), max_calls=max_calls)
        stats.update(calls_made=1)
        return cands
    monkeypatch.setattr(search, 'discovery_gap_fill', fake)
    r = pipeline.step_fill(db, 'hamburg', max_calls=5)
    assert calls == {'city': 'Hamburg', 'pcs': ['22763'], 'max_calls': 5}
    assert r['new_leads'] == 1
    new = core.rows(db, "SELECT * FROM leads WHERE source='search'")
    assert [(l['name'], l['website'], l['postcode']) for l in new] == [('Neu Hausverwaltung', 'https://www.neu-hv.de', '22763')]


def test_deep_rounds_skip_or_reuse_pages_already_held(tmp_path, monkeypatch):
    """Search rounds: a URL the lead already has (here with a trailing slash) is never fetched again.
    Read in this deep pass already -> skipped; read only in qualify -> re-read from the stored page."""
    import json
    from lead_scraper import core, crawl, extract, linkedin, pipeline, search
    dbp = tmp_path / 'd.sqlite'
    db = core.connect(dbp)
    db.execute("INSERT INTO leads(id,name,website) VALUES('L1','Muster','https://muster.de')")
    pid = {}
    for kind, url in [('team', 'https://muster.de/team'), ('news', 'https://muster.de/news')]:
        pid[kind] = core.ident('L1', url)
        db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                   (pid[kind], 'L1', url, kind, json.dumps([{'id': 'b0', 'text': 'x'}])))
    db.commit()
    lead = dict(core.rows(db, "SELECT * FROM leads WHERE id='L1'")[0])
    connect = core.connect
    monkeypatch.setattr(core, 'connect', lambda *a, **k: connect(dbp))
    monkeypatch.setattr(crawl, 'topic_crawl', lambda db, lead: {'page_ids': [pid['news']]})
    monkeypatch.setattr(pipeline, 'missing_kpis', lambda db, lid: [5])
    urls = iter([['https://muster.de/team/', 'https://www.muster.de/news/', 'https://other.de/a'], [], []])
    monkeypatch.setattr(search, 'gap_urls', lambda *a, **k: next(urls))
    fetched, read = [], []

    def fake_fetch(db, lead, us, kind='search'):
        fetched.extend(us)
        for u in us:
            db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                       (core.ident('L1', u), 'L1', u, kind, '[]'))
        db.commit()
    monkeypatch.setattr(crawl, 'fetch_urls', fake_fetch)
    monkeypatch.setattr(extract, 'extract_lead_deep', lambda db, lid, ids: read.append(list(ids)))
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead: 0)
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs: {'found': 0})
    r = pipeline.deep_lead(lead)
    assert r['search_rounds'] == 2                                    # round 2 found nothing: no round 3
    assert fetched == ['https://other.de/a']
    assert read[0] == [pid['news']]                                   # 7a topic pages
    assert read[1] == [pid['team'], core.ident('L1', 'https://other.de/a')]   # news skipped, team re-read



def _deep_setup(tmp_path, monkeypatch, broker=None, missing=(5, 1)):
    from lead_scraper import core, crawl, extract, linkedin, pipeline, search
    dbp = tmp_path / 'd.sqlite'
    db = core.connect(dbp)
    db.execute("INSERT INTO leads(id,name,website,broker) VALUES('L1','Muster','https://muster.de',?)", (broker,))
    db.commit()
    connect = core.connect
    monkeypatch.setattr(core, 'connect', lambda *a, **k: connect(dbp))
    monkeypatch.setattr(crawl, 'topic_crawl', lambda db, lead: {'page_ids': []})
    monkeypatch.setattr(pipeline, 'missing_kpis', lambda db, lid: list(missing))
    asked = []
    monkeypatch.setattr(search, 'gap_urls', lambda db, lead, todo, **k: asked.append((k['round_'], list(todo))) or [])
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead: 0)
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs: {'found': 0})
    return pipeline, dict(core.rows(db, "SELECT * FROM leads WHERE id='L1'")[0]), asked


def test_context_kpis_ride_along_in_rounds_that_run(tmp_path, monkeypatch):
    pipeline, lead, asked = _deep_setup(tmp_path, monkeypatch)
    pipeline.deep_lead(lead)
    assert asked[0] == (1, [5, 1, 14, 15, 13, 12])
    assert asked[1] == (2, [5, 1, 14, 15, 13, 12])     # still unfound; no round 3: round 2 brought no pages


def test_later_rounds_skip_found_extras(tmp_path, monkeypatch):
    from lead_scraper import core
    pipeline, lead, asked = _deep_setup(tmp_path, monkeypatch)
    db = core.connect()
    db.execute("INSERT INTO facts(id,lead_id,kpi,value_json,status,pass) VALUES('f','L1',15,'{}','found','deep')")
    db.commit()
    pipeline.deep_lead(lead)
    assert asked[0][1] == [5, 1, 14, 15, 13, 12] and asked[1][1] == [5, 1, 14, 13, 12]


def test_context_alone_never_triggers_a_search(tmp_path, monkeypatch):
    pipeline, lead, asked = _deep_setup(tmp_path, monkeypatch, missing=())
    pipeline.deep_lead(lead)
    assert asked == []


def test_forced_c_broker_gets_one_light_round(tmp_path, monkeypatch):
    pipeline, lead, asked = _deep_setup(tmp_path, monkeypatch, broker='name', missing=(5, 1, 2, 8))
    r = pipeline.deep_lead(lead)
    assert r['forced_c'] == 'broker'
    assert asked == [(1, [5, 8, 14, 16])]
