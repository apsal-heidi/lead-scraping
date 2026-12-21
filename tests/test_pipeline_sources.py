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
    monkeypatch.setattr(extract, 'extract_lead_deep', lambda db, lid, ids, **kw: read.append(list(ids)))
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead: 0)
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs: {'found': 0})
    r = pipeline.deep_lead(lead)
    assert r['search_rounds'] == 2                                    # round 2 found nothing: no round 3
    assert fetched == ['https://other.de/a']
    assert read[0] == [pid['news']]                                   # 7a topic pages
    assert read[1] == [pid['team'], core.ident('L1', 'https://other.de/a')]   # news skipped, team re-read



def _deep_setup(tmp_path, monkeypatch, broker=None, missing=(5, 1), state=None):
    from lead_scraper import core, crawl, extract, linkedin, pipeline, search
    dbp = tmp_path / 'd.sqlite'
    db = core.connect(dbp)
    db.execute("INSERT INTO leads(id,name,website,broker,broker_state) VALUES('L1','Muster','https://muster.de',?,?)",
               (broker, state))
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


def test_light_round_for_suspects_only(tmp_path, monkeypatch):
    pipeline, lead, asked = _deep_setup(tmp_path, monkeypatch, broker='website', missing=(5, 1, 2, 8), state='suspect')
    assert pipeline.deep_lead(lead)['forced_c'] == 'broker'
    assert asked == [(1, [5, 8, 14, 16])]


def test_no_light_round_for_proven_broker(tmp_path, monkeypatch):
    pipeline, lead, asked = _deep_setup(tmp_path, monkeypatch, broker='website', missing=(5, 1, 2, 8), state='proven')
    assert pipeline.deep_lead(lead)['forced_c'] is None          # proven is tier D: the pool never selects it, no light round


def test_broker_after_deep_sets_state_and_rescores(tmp_path):
    from lead_scraper import core, pipeline
    from test_score import Fx
    f = Fx(tmp_path / 'ad.sqlite')
    f.lead('L1', name='Schmidt Immobilienmakler', broker='name', broker_state='proven')
    f.lead('L2', name='Muster Hausverwaltung')
    f.seg(lead='L1')                                      # Deep found a segment: a proven broker becomes a suspect
    f.db.commit()
    assert pipeline.broker_after_deep(f.db, ['L1', 'L2'])['brokers'] == 1
    row = core.rows(f.db, "SELECT l.broker_state, s.tier FROM leads l JOIN scores s ON s.lead_id=l.id WHERE l.id='L1'")[0]
    assert row['broker_state'] == 'suspect' and row['tier'] == 'C'
    assert f.db.execute("SELECT count(*) FROM scores WHERE lead_id='L2'").fetchone()[0] == 0
    assert pipeline.broker_after_deep(f.db, ['L2']) == {'brokers': 0}


def test_deep_pool_takes_former_d_suspect_with_fresh_tier_c(tmp_path):
    from lead_scraper import pipeline, score
    f = _prio_db(tmp_path)
    # S1: suspect, segment found, stored tier D (stale, scored with the flag); P1: proven, stored D; S2: suspect, still non-manager
    for lid, name, seg, st in (('s1', 'Iota Makler', True, 'suspect'), ('p1', 'Kappa Makler', True, 'proven'),
                               ('s2', 'Lambda Makler', False, 'suspect')):
        f.lead(lid, name=name, research_status='qualify_done', broker='website', batch='hamburg')
        f.db.execute('UPDATE leads SET broker_state=? WHERE id=?', (st, lid))
        if seg:
            f.seg(lead=lid)
        f.db.execute("INSERT INTO scores(lead_id, tier, fit, access) VALUES(?, 'D', 0, 0)", (lid,))
    f.db.commit()
    ids = [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg')]
    assert 's1' in ids and 'p1' not in ids and 's2' not in ids
    pr = [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg', order='priority')]
    assert 's1' in pr and 'p1' not in pr and 's2' not in pr
    assert f.db.execute("SELECT tier FROM scores WHERE lead_id='s1'").fetchone()[0] == 'D'     # nothing written


# ---------------------------------------------------------------- priority deep run (8 Dec 2026)
def _prio_db(tmp_path):
    from lead_scraper import core, score
    from test_score import Fx
    f = Fx(tmp_path / 'p.sqlite')
    # id, name, status, segment, broker, fit-giving meter
    spec = [('d1', 'Schmidt Elektro', 'qualify_done', False, None),     # D non-manager
            ('c1', 'Alpha Verwaltung', 'qualify_done', False, None),    # C
            ('c2', 'Beta Verwaltung', 'deep_done', False, None),        # C
            ('b1', 'Gamma Verwaltung', 'qualify_done', True, None),     # B (segment, fit 15 via billing)
            ('a1', 'Delta Verwaltung', 'deep_done', True, None),        # A
            ('a2', 'Eta Verwaltung', 'qualify_done', True, None),       # A, fit higher than a1
            ('k1', 'Zeta Makler', 'qualify_done', True, 'name'),        # broker D
            ('n1', 'Neu Verwaltung', 'not_started', False, None),
            ('x1', 'Theta Verwaltung', 'qualify_done', False, None)]
    for lid, name, st, seg, br in spec:
        f.lead(lid, name=name, research_status=st, broker=br, batch='hamburg')
        if seg:
            f.seg(lead=lid)
    f.db.execute("UPDATE leads SET broker_state='proven' WHERE id='k1'")       # proven broker: tier D
    f.fact(5, {'setup': 'not_remote_readable'}, lead='a1')
    f.fact(5, {'setup': 'not_remote_readable'}, lead='a2')
    f.billing('external_provider', lead='a2')
    f.billing('external_provider', lead='b1')
    f.db.execute("UPDATE leads SET excluded='duplicate' WHERE id='x1'")
    f.db.commit()
    return f


def test_deep_pool_default_and_rerun(tmp_path):
    from lead_scraper import pipeline
    f = _prio_db(tmp_path)
    ids = lambda **k: [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg', **k)]
    assert ids() == ['a2', 'b1', 'c1', 'd1', 'k1']                                     # id order, unchanged behaviour
    assert sorted(ids(rerun=True)) == ['a1', 'a2', 'b1', 'c1', 'c2', 'd1', 'k1']   # not not_started / excluded


def test_deep_pool_priority_order(tmp_path):
    from lead_scraper import pipeline, score
    f = _prio_db(tmp_path)
    out = [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg', order='priority', rerun=True)]
    tiers = [score.analyse(f.db, i)['tier'] for i in out]
    assert tiers == sorted(tiers) and 'D' not in tiers
    assert out[:2] == ['a2', 'a1']                                    # same tier: higher fit first
    assert out == ['a2', 'a1', 'b1', 'c1', 'c2']                      # tier D (d1, k1) is never researched; id order in C
    assert [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg', order='priority')] == ['a2', 'b1', 'c1']
    assert len(pipeline.deep_pool(f.db, 'hamburg', order='priority', rerun=True, limit=3)) == 3
    # no scores row written by the ordering
    assert f.db.execute('SELECT count(*) FROM scores').fetchone()[0] == 0


def test_deep_pool_uses_stored_scores_and_estimate(tmp_path):
    from lead_scraper import core, pipeline
    f = _prio_db(tmp_path)
    f.db.execute("INSERT INTO scores(lead_id, tier, fit, access) VALUES('d1','A',99,0)")
    f.db.commit()
    assert pipeline.deep_pool(f.db, 'hamburg', order='priority')[0]['id'] == 'd1'
    est = pipeline.estimate_cost(f.db, 'hamburg', 'deep', order='priority', rerun=True)
    assert est['leads'] == 6 and est['estimate_usd'] == round(6 * core.DEEP_USD, 2)      # k1 is tier D


def test_deep_pool_skips_scored_tier_d_without_order(tmp_path):
    from lead_scraper import pipeline
    f = _prio_db(tmp_path)
    f.db.execute("INSERT INTO scores(lead_id, tier, fit, access) VALUES('c1','D',0,0)")
    f.db.commit()
    assert [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg')] == ['a2', 'b1', 'd1', 'k1']      # d1/k1 unscored: still in
    assert [l['id'] for l in pipeline.deep_pool(f.db, 'hamburg', limit=2)] == ['a2', 'b1']


def test_step_deep_priority_rerun_runs_in_order(tmp_path, monkeypatch):
    from lead_scraper import pipeline
    f = _prio_db(tmp_path)
    seen = []
    monkeypatch.setattr(pipeline, 'deep_lead', lambda lead: seen.append(lead['id']) or {'id': lead['id']})
    r = pipeline.step_deep(f.db, 'hamburg', limit=4, workers=2, order='priority', rerun=True)
    assert r['deep_done'] == 4 and sorted(seen) == sorted(['a2', 'a1', 'b1', 'c1'])


def test_deep_lead_rerun_is_idempotent(tmp_path, monkeypatch):
    """A second deep_lead on a deep_done lead must not duplicate pages, facts, contacts or channels."""
    import json
    from lead_scraper import core, crawl, extract, linkedin, pipeline, search
    dbp = tmp_path / 'r.sqlite'
    db = core.connect(dbp)
    db.execute("INSERT INTO leads(id,name,website,research_status) VALUES('L1','Muster Verwaltung','https://muster.de','qualify_done')")
    db.commit()
    connect = core.connect
    monkeypatch.setattr(core, 'connect', lambda *a, **k: connect(dbp))
    url = 'https://muster.de/team'
    blocks = [{'id': 'b0', 'text': 'Anna Schulz, Objektbetreuerin, Durchwahl 040 1234567-22'}]
    pid = core.ident('L1', url)

    def topic(db, lead):
        db.execute('INSERT OR REPLACE INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                   (pid, 'L1', url, 'team', json.dumps(blocks)))
        db.commit()
        return {'page_ids': [pid]}
    monkeypatch.setattr(crawl, 'topic_crawl', topic)

    def fake_extract(db, lid, ids, **kw):                 # same write pattern as extract_lead: replace by page, deterministic ids
        db.execute("DELETE FROM facts WHERE lead_id=? AND pass='deep' AND page_id IN (%s)" % ','.join('?' * len(ids)), (lid, *ids))
        db.execute("DELETE FROM contacts WHERE lead_id=? AND id LIKE 'deep:%'", (lid,))
        db.execute("INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,pass) "
                   "VALUES(?,?,?,?,?,?,?,?,?,'deep')", (core.ident(lid, 'f', ids[0]), lid, 1, '{"number": 900}', 'found', pid, url, 'b0', 'x'))
        db.execute("INSERT OR REPLACE INTO contacts(id,lead_id,person,role,page_id,url,status) VALUES(?,?,?,?,?,?,'found')",
                   ('deep:' + core.ident(lid, 'Anna Schulz'), lid, 'Anna Schulz', 'building_manager', pid, url))
        db.commit()
    monkeypatch.setattr(extract, 'extract_lead_deep', fake_extract)
    monkeypatch.setattr(pipeline, 'missing_kpis', lambda db, lid: [5])
    monkeypatch.setattr(search, 'gap_urls', lambda *a, **k: [])
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead: 0)
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs: {'found': 0})
    lead = dict(core.rows(db, "SELECT * FROM leads WHERE id='L1'")[0])

    def snapshot():
        d = core.connect(dbp)
        return {t: core.rows(d, f'SELECT * FROM {t} WHERE lead_id=?', ('L1',))
                for t in ('pages', 'facts', 'contacts', 'channels')}
    r1 = pipeline.deep_lead(lead)
    s1 = snapshot()
    n = lambda s: {t: len(v) for t, v in s.items()}
    assert 'error' not in r1
    assert core.rows(db, "SELECT research_status FROM leads WHERE id='L1'")[0]['research_status'] == 'deep_done'
    lead2 = dict(core.rows(core.connect(dbp), "SELECT * FROM leads WHERE id='L1'")[0])
    r2 = pipeline.deep_lead(lead2)
    assert 'error' not in r2
    assert n(snapshot()) == n(s1)
    assert core.rows(core.connect(dbp), "SELECT research_status FROM leads WHERE id='L1'")[0]['research_status'] == 'deep_done'


def test_deep_rounds_models_unfetched_links_and_stop_after_round_2(tmp_path, monkeypatch):
    """8 Dec 2026: round 1 = luna over new pages + unsent qualify blocks (+ unfetched own-site links),
    round 2 = mini over qualify pages in full + all new pages; no round 3 (LS_GAP_ROUNDS=2)."""
    import json
    from lead_scraper import core, crawl, extract, linkedin, pipeline, search
    dbp = tmp_path / 'd.sqlite'
    db = core.connect(dbp)
    db.execute("INSERT INTO leads(id,name,website) VALUES('L1','Muster','https://muster.de')")
    qid = core.ident('L1', 'https://muster.de/team')
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (qid, 'L1', 'https://muster.de/team', 'team', json.dumps([{'id': 'b0', 'text': 'x'}])))
    db.execute("INSERT INTO page_reads(page_id,pass,block_ids) VALUES(?,?,?)", (qid, 'qualify', '["b0"]'))
    db.execute("INSERT INTO site_links(lead_id,url,kind,anchor,fetched) VALUES('L1','https://muster.de/aktuelles/abrechnung','news','Abrechnung',0)")
    db.commit()
    lead = dict(core.rows(db, "SELECT * FROM leads WHERE id='L1'")[0])
    connect = core.connect
    monkeypatch.setattr(core, 'connect', lambda *a, **k: connect(dbp))
    monkeypatch.setattr(crawl, 'topic_crawl', lambda db, lead: {'page_ids': []})
    monkeypatch.setattr(crawl, 'topic_score', lambda url, text='', today_year=None: (5, 'news'))
    monkeypatch.setattr(pipeline, 'missing_kpis', lambda db, lid: [5])
    rounds = []
    urls = {1: ['https://other.de/a'], 2: ['https://other.de/b'], 3: ['https://other.de/c']}
    monkeypatch.setattr(search, 'gap_urls', lambda db, lead, todo, **k: rounds.append(k['round_']) or urls[k['round_']])
    fetched = []

    def fake_fetch(db, lead, us, kind='search'):
        fetched.extend(us)
        for u in us:
            db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                       (core.ident('L1', u), 'L1', u, kind, '[]'))
        db.commit()
    monkeypatch.setattr(crawl, 'fetch_urls', fake_fetch)
    calls = []
    monkeypatch.setattr(extract, 'extract_lead_deep', lambda db, lid, ids, **kw: calls.append((list(ids), kw)))
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead: 0)
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs: {'found': 0})
    r = pipeline.deep_lead(lead)
    assert 'error' not in r and rounds == [1, 2] and r['search_rounds'] == 2
    link = core.ident('L1', 'https://muster.de/aktuelles/abrechnung')
    a, b = core.ident('L1', 'https://other.de/a'), core.ident('L1', 'https://other.de/b')
    assert 'https://muster.de/aktuelles/abrechnung' in fetched
    ids1, kw1 = calls[0]
    assert kw1 == {'deep_mode': 'unsent', 'model': 'gpt-6-luna'} and {a, link, qid} <= set(ids1)
    ids2, kw2 = calls[1]
    assert kw2['deep_mode'] == 'full' and kw2['model'] == 'gpt-5.4-mini' and kw2['budget_split']
    assert {qid, a, b, link} <= set(ids2)                              # qualify page in full + all new pages
    assert core.rows(connect(dbp), "SELECT fetched FROM site_links")[0]['fetched'] == 1


def test_step_deep_uses_staged_batch_when_enabled(tmp_path, monkeypatch):
    from lead_scraper import batchrun, pipeline
    f = _prio_db(tmp_path)
    monkeypatch.setattr(batchrun, 'USE_BATCH', '1')
    got = {}
    monkeypatch.setattr(pipeline, 'deep_staged', lambda db, todo, **kw: (got.update(ids=[l['id'] for l in todo]) or
                        [{'id': l['id']} for l in todo], {'topic_crawl': 1.0}))
    monkeypatch.setattr(pipeline, 'deep_lead', lambda lead: (_ for _ in ()).throw(AssertionError('sync path')))
    r = pipeline.step_deep(f.db, 'hamburg', limit=3, workers=2, order='priority', rerun=True)
    assert r['deep_done'] == 3 and r['stages_seconds'] == {'topic_crawl': 1.0} and len(got['ids']) == 3
    est = pipeline.estimate_cost(f.db, 'hamburg', 'deep', order='priority', rerun=True)
    assert est['batch'] and est['usd_per_lead'] < core.DEEP_USD
