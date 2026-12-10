import json
import threading

from lead_scraper import context, core, linkedin, pipeline

N = 4


def _setup(tmp_path):
    path = tmp_path / 'l.sqlite'
    db = core.connect(path)
    for i in range(N * 6):
        lid = f'L{i}'
        db.execute("INSERT INTO leads(id,name,website,postcode,batch,research_status) VALUES(?,?,?,'50937','k','qualify_done')",
                   (lid, f'Firma {i} GmbH', f'https://f{i}.de'))
        db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                   (f'p{i}', lid, f'https://f{i}.de/impressum', 'impressum',
                    json.dumps([{'id': 'b0', 'text': f'Telefon: 0221 47580{i:02d} E-Mail: info@f{i}.de'}])))
    db.commit()
    db.close()
    return path


def _run(tmp_path, monkeypatch, run_lead_commit):
    path = _setup(tmp_path)
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead, links=None: 0)
    monkeypatch.setattr(linkedin, 'senior_contacts', lambda db, lid, k=3: [])
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs, **kw: {'found': 0})
    orig = context.run_lead
    monkeypatch.setattr(context, 'run_lead', lambda db, lid, commit=True: orig(db, lid, commit=run_lead_commit))
    errors: list[str] = []
    st = {'miss': 0, 'forced': 0, 'topic': [], 'new': [], 'rounds': 0}

    def worker(k):
        db = core.connect(path)
        db.execute('PRAGMA busy_timeout=1500')
        try:
            for i in range(k, N * 6, N):
                lead = dict(db.execute('SELECT * FROM leads WHERE id=?', (f'L{i}',)).fetchone())
                try:
                    pipeline._deep_finish(db, lead, st)
                except Exception as e:  # noqa: BLE001
                    errors.append(f'{type(e).__name__}: {e}')
                    db.rollback()
        finally:
            db.close()

    ts = [threading.Thread(target=worker, args=(k,)) for k in range(N)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    db = core.connect(path)
    done = db.execute("SELECT COUNT(*) FROM leads WHERE research_status='deep_done'").fetchone()[0]
    return errors, done


def test_deep_finish_four_threads_no_database_locked(tmp_path, monkeypatch):
    errors, done = _run(tmp_path, monkeypatch, True)
    assert errors == [] and done == N * 6


def test_no_write_transaction_open_when_scan_lead_runs(tmp_path, monkeypatch):
    path = _setup(tmp_path)
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead, links=None: 0)
    monkeypatch.setattr(linkedin, 'senior_contacts', lambda db, lid, k=3: [])
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs, **kw: {'found': 0})
    from lead_scraper import channels
    seen = []
    orig = channels.scan_lead

    def spy(db, lid, *a, **kw):
        seen.append(db.in_transaction)
        return orig(db, lid, *a, **kw)
    monkeypatch.setattr(channels, 'scan_lead', spy)
    db = core.connect(path)
    lead = dict(db.execute('SELECT * FROM leads WHERE id="L0"').fetchone())
    st = {'miss': 0, 'forced': 0, 'topic': [], 'new': [], 'rounds': 0}
    pipeline._deep_finish(db, lead, st)
    assert seen == [False]
