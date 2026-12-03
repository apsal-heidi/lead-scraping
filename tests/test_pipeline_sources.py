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
