"""Offline tests: multi-batch pipeline steps, sample_m4b, export n across batches."""
import json

from lead_scraper import core, export, pipeline
from test_score import TODAY, Fx


def _fx(tmp_path, sizes=None):
    f = Fx(tmp_path / 'm.sqlite')
    for b, n in (sizes or {'koeln': 30, 'duesseldorf': 20, 'hilden': 6, 'langenfeld': 4}).items():
        for i in range(n):
            f.lead(f'{b}{i:02d}', name=f'{b} Verwaltung {chr(97 + i // 26)}{chr(97 + i % 26)}x', batch=b)
            f.db.execute('UPDATE leads SET city=? WHERE id=?', (b.title(), f'{b}{i:02d}'))
    f.db.commit()
    return f


def _office(f, lid, city):
    f.fact(13, {'city': city}, lead=lid)


def test_leads_multi_batch(tmp_path):
    f = _fx(tmp_path, {'koeln': 2, 'hilden': 2, 'x': 1})
    assert len(pipeline._leads(f.db, 'koeln')) == 2
    assert len(pipeline._leads(f.db, 'koeln,hilden')) == 4
    assert pipeline._tag('koeln,duesseldorf,hilden,langenfeld') == 'm4b' and pipeline._tag('koeln,hilden') == 'koeln+hilden'
    assert len(export._leads(f.db, 'koeln,hilden')) == 4


def test_sample_m4b_multi_first_cap_split_brokers_idempotent(tmp_path):
    f = _fx(tmp_path)
    for i in range(5):                                  # multi-city firms; k00 has 3 other cities
        _office(f, f'koeln{i:02d}', 'Hilden')
    _office(f, 'koeln00', 'Langenfeld')
    _office(f, 'koeln00', 'Duesseldorf')
    _office(f, 'koeln01', 'Koeln')                      # same city: not multi
    f.fact(13, {'city': 'Bonn'}, lead='hilden00', status='rejected')   # not found: not multi
    f.db.execute("UPDATE leads SET broker='name' WHERE id='koeln04'")  # broker with offices: excluded
    f.db.execute("UPDATE leads SET research_status='not_started' WHERE id='koeln03'")
    f.db.commit()
    r = pipeline.step_sample_m4b(f.db, 'koeln,duesseldorf,hilden,langenfeld', 't', size=20, multi_cap=3)
    tagged = {x['id']: x['batch'] for x in core.rows(f.db, "SELECT id, batch FROM leads WHERE sample='t'")}
    assert r['size'] == len(tagged) == 20 and r['multi_city'] == 3
    assert 'koeln00' in tagged and 'koeln04' not in tagged and 'koeln03' not in tagged
    assert sum(1 for i in ('koeln00', 'koeln01', 'koeln02') if i in tagged) == 3   # most cities first, capped
    per = r['per_batch']
    assert sum(per.values()) == 20 and all(v >= 1 for v in per.values())
    assert per['koeln'] > per['duesseldorf'] > per['hilden'] >= per['langenfeld']
    r2 = pipeline.step_sample_m4b(f.db, 'koeln,duesseldorf,hilden,langenfeld', 't', size=20, multi_cap=3)
    assert {x['id'] for x in core.rows(f.db, "SELECT id FROM leads WHERE sample='t'")} == set(tagged)
    assert r2['size'] == 20 and r2['multi_city'] == 3


def test_sample_m4b_small_pool(tmp_path):
    f = _fx(tmp_path, {'koeln': 3, 'hilden': 1})
    r = pipeline.step_sample_m4b(f.db, 'koeln,hilden', 't', size=50)
    assert r['size'] == 4


def test_export_all_sample_leads_across_batches(tmp_path, monkeypatch):
    f = _fx(tmp_path, {'koeln': 5, 'hilden': 5})
    ids = [f'koeln{i:02d}' for i in range(3)] + [f'hilden{i:02d}' for i in range(3)]
    f.db.executemany('UPDATE leads SET sample=? WHERE id=?', [('s', i) for i in ids])
    f.db.commit()
    for i in ids:                                       # distinct websites: no company dedup
        f.db.execute('UPDATE leads SET website=? WHERE id=?', (f'https://{i}.de', i))
    f.db.commit()
    monkeypatch.setattr(pipeline, 'SAMPLE', 's')
    monkeypatch.setattr(export, 'EXPORTS', tmp_path / 'out')
    r = pipeline.step_export(f.db, 'koeln,hilden', n=250, tiers=['A', 'B', 'C'])
    assert (r['sales_rows'], r['tag']) == (6, 'koeln+hilden-s') and r['audit']['hard'] == 0
    full = (tmp_path / 'out' / 'full-koeln+hilden-s.csv').read_text().splitlines()
    assert len(full) == 7
