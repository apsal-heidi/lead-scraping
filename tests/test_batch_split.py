"""Batch splitting, shared deadline and token-limit resubmit in lead_scraper.batchrun (fake client, no network)."""
import json
from types import SimpleNamespace

import pytest

from lead_scraper import batchrun, core, extract


@pytest.fixture
def db(tmp_path):
    d = core.connect(tmp_path / 't.sqlite')
    yield d
    d.close()


def test_split_by_count_and_order():
    items = [json.dumps({'custom_id': str(i)}) for i in range(7)]
    parts = batchrun.split_parts(items, max_req=3, max_mb=10)
    assert [len(p) for p in parts] == [3, 3, 1] and [x for p in parts for x in p] == items


def test_split_by_size_and_dicts():
    items = [{'custom_id': str(i), 'x': 'a' * 1000} for i in range(5)]
    n = len(json.dumps(items[0]).encode()) + 1
    parts = batchrun.split_parts(items, max_req=100, max_mb=(2 * n + 10) / 1024 / 1024)
    assert [len(p) for p in parts] == [2, 2, 1] and parts[0][0] is items[0]


def test_oversized_single_request_gets_own_part():
    items = ['a' * 10, 'b' * 5000, 'c' * 10, 'd' * 10]
    parts = batchrun.split_parts(items, max_req=100, max_mb=1000 / 1024 / 1024)
    assert parts == [['a' * 10], ['b' * 5000], ['c' * 10, 'd' * 10]]
    assert batchrun.split_parts([]) == []


def test_multibyte_counts_utf8_bytes():
    parts = batchrun.split_parts(['ä' * 10, 'ä' * 10], max_req=100, max_mb=25 / 1024 / 1024)   # 21 bytes each
    assert len(parts) == 2


class Fake:
    """files + batches. behave[first custom_id of a file] = 'hang' | 'tokfail_once' | 'tokfail'."""

    def __init__(self, behave=None):
        self.files = self.batches = self
        self.behave, self.uploads, self.inputs, self.cancelled, self.seen = behave or {}, [], {}, [], {}
        self.out = {}

    def create(self, file=None, purpose=None, input_file_id=None, endpoint=None, completion_window=None):
        if file is not None:
            self.uploads.append(file.read().decode())
            return SimpleNamespace(id=f'file{len(self.uploads)}')
        bid = f'batch{len(self.inputs) + 1}'
        self.inputs[bid] = self.uploads[int(input_file_id[4:]) - 1]
        return SimpleNamespace(id=bid, status='validating')

    def _cids(self, bid):
        return [json.loads(x)['custom_id'] for x in self.inputs[bid].splitlines()]

    def retrieve(self, bid):
        cids = self._cids(bid)
        mode = self.behave.get(cids[0])
        self.seen[bid] = self.seen.get(bid, 0) + 1
        if bid in self.cancelled:
            return SimpleNamespace(id=bid, status='cancelling')
        if mode == 'hang':
            return SimpleNamespace(id=bid, status='in_progress')
        first_try = not any(self._cids(b) == cids for b in self.inputs if b < bid)
        if mode == 'tokfail' or (mode == 'tokfail_once' and first_try):
            return SimpleNamespace(id=bid, status='failed', output_file_id=None, error_file_id=None,
                                   errors=SimpleNamespace(data=[SimpleNamespace(code='token_limit_exceeded')]))
        body = {'status': 'completed', 'model': 'm', 'usage': {}}
        self.out[bid] = '\n'.join(json.dumps({'custom_id': c, 'response': {'status_code': 200, 'body': body}}) for c in cids)
        return SimpleNamespace(id=bid, status='completed', output_file_id=f'o-{bid}', error_file_id=None)

    def cancel(self, bid):
        self.cancelled.append(bid)

    def content(self, fid):
        return SimpleNamespace(text=self.out[fid[2:]])


class Sync:
    def __init__(self):
        self.responses, self.calls = self, []


def _stage(db, monkeypatch, tmp_path, client, n=6, max_req=2, sync_calls=None, **kw):
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'b')
    monkeypatch.setattr(batchrun, 'MAX_REQ', max_req)
    monkeypatch.setattr(batchrun, 'KEEP_FILES', True)       # these tests inspect the files (cleanup: test_inflight.py)
    monkeypatch.setattr(extract, 'prepare', lambda *a, **k: SimpleNamespace(page_ids=[1]))
    monkeypatch.setattr(extract, 'request_body', lambda prep: {'model': 'm'})
    monkeypatch.setattr(extract, 'response_json_output', lambda body: ({}, {}))
    monkeypatch.setattr(extract, 'apply', lambda db, prep, output: {})
    monkeypatch.setattr(core, 'log_usage', lambda *a, **k: None)
    sync = [] if sync_calls is None else sync_calls
    monkeypatch.setattr(extract, 'extract_lead', lambda conn, lid, **k: sync.append(lid))
    jobs = [{'lead_id': f'L{i}', 'ids': ['p'], 'kw': {'deep_mode': 'full', 'model': 'm'}} for i in range(n)]
    clock = iter(range(0, 10_000_000, kw.pop('step', 1)))
    return batchrun.extract_stage(db, jobs, 'topic', 'rk', client=client, poll_s=0, sleep=lambda s: None,
                                  clock=lambda: next(clock), **kw), sync


def test_stage_split_all_ingested_no_sync(db, monkeypatch, tmp_path):
    c = Fake()
    out, sync = _stage(db, monkeypatch, tmp_path, c)
    assert out['batches'] == 3 and len(c.inputs) == 3 and out['batch_ok'] == 6 and out['sync'] == 0 and not sync
    assert sorted(p.name for p in (tmp_path / 'b').glob('*.jsonl')) == [f'deep-rk-topic-p{i}.jsonl' for i in (1, 2, 3)]
    assert {r['status'] for r in core.rows(db, 'SELECT status FROM batch_jobs')} == {'ingested'}
    assert len(core.rows(db, 'SELECT * FROM batch_jobs')) == 3


def test_stage_single_part_keeps_old_name(db, monkeypatch, tmp_path):
    out, _ = _stage(db, monkeypatch, tmp_path, Fake(), n=3, max_req=100)
    assert out['batches'] == 1 and [p.name for p in (tmp_path / 'b').glob('*.jsonl')] == ['deep-rk-topic.jsonl']
    assert core.rows(db, 'SELECT input_path FROM batch_jobs')[0]['input_path'].endswith('deep-rk-topic.jsonl')


def test_hanging_part_cancelled_at_shared_deadline_only_its_requests_sync(db, monkeypatch, tmp_path):
    c = Fake({'L2|deep|topic|0': 'hang'})                      # part 2 = L2, L3
    out, sync = _stage(db, monkeypatch, tmp_path, c, wait_min=1, step=40)
    assert c.cancelled == ['batch2'] and sorted(sync) == ['L2', 'L3']
    assert out['batch_ok'] == 4 and out['sync'] == 2 and out['batches'] == 3


def test_token_limit_part_resubmitted_once_then_ingested(db, monkeypatch, tmp_path):
    c = Fake({'L2|deep|topic|0': 'tokfail_once'})
    out, sync = _stage(db, monkeypatch, tmp_path, c, wait_min=60)
    assert len(c.inputs) == 4 and c.inputs['batch2'] == c.inputs['batch4'] and not sync
    assert out['batch_ok'] == 6
    st = {r['id']: r['status'] for r in core.rows(db, 'SELECT id,status FROM batch_jobs')}
    assert st['batch2'] == 'failed' and st['batch4'] == 'ingested'


def test_token_limit_twice_falls_back_to_sync(db, monkeypatch, tmp_path):
    c = Fake({'L2|deep|topic|0': 'tokfail'})
    out, sync = _stage(db, monkeypatch, tmp_path, c)
    assert len(c.inputs) == 4 and sorted(sync) == ['L2', 'L3'] and out['batch_ok'] == 4


def test_extract_batch_split_and_resume_names(db, monkeypatch, tmp_path):
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'b')
    monkeypatch.setattr(batchrun, 'KEEP_FILES', True)
    ids = ['A', 'B', 'C']

    def build(db_, lead_ids, pass_, path=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps({'custom_id': f'{i}|{pass_}', 'body': {}}) + '\n' for i in lead_ids))
        path.with_suffix('.meta.json').write_text(json.dumps({f'{i}|{pass_}': {'lead_id': i} for i in lead_ids}))
        return path
    monkeypatch.setattr(extract, 'build_batch_requests', build)
    monkeypatch.setattr(extract, 'ingest_batch_results',
                        lambda db_, out, meta, today=None: [{'lead_id': json.loads(x)['custom_id'].split('|')[0]}
                                                            for x in out.read_text().splitlines()])
    monkeypatch.setattr(extract, 'extract_many', lambda *a, **k: [])
    c = Fake()
    res = batchrun.extract_batch(db, ids, client=c, poll_s=0, sleep=lambda s: None)
    assert [r['lead_id'] for r in res] == ['A', 'B', 'C'] and len(c.inputs) == 1       # one part: old name
    assert core.rows(db, 'SELECT input_path FROM batch_jobs')[0]['input_path'].endswith('.jsonl') and '-p1' not in \
        core.rows(db, 'SELECT input_path FROM batch_jobs')[0]['input_path']
    monkeypatch.setattr(batchrun, 'MAX_REQ', 2)
    db.execute('DELETE FROM batch_jobs')
    c2 = Fake()
    res = batchrun.extract_batch(db, ids, client=c2, poll_s=0, sleep=lambda s: None)
    assert sorted(r['lead_id'] for r in res) == ['A', 'B', 'C'] and len(c2.inputs) == 2
    names = sorted(p.name for p in (tmp_path / 'b').glob('*-p*.meta.json'))
    assert len(names) == 2 and sum(len(json.loads(p.read_text())) for p in (tmp_path / 'b').glob('*-p*.meta.json')) == 3


# ------------------------------------------------------------------ M8 / S7
def test_split_by_estimated_tokens():
    items = ['a' * 399 for _ in range(5)]          # 400 bytes each = 100 tokens
    parts = batchrun.split_parts(items, max_req=100, max_mb=10, max_tokens=250)
    assert [len(p) for p in parts] == [2, 2, 1]
    assert batchrun.MAX_TOKENS == 8_000_000


class Flaky:
    """Fake whose calls fail transiently once, then work (with_retry must absorb it)."""

    def __init__(self, inner, monkeypatch):
        self.files = self.batches = self
        self.inner, self.fails = inner, {}
        monkeypatch.setattr(core.time, 'sleep', lambda s: None)

    def _go(self, name, *a, **k):
        self.fails[name] = self.fails.get(name, 0) + 1
        if self.fails[name] == 1:
            e = ConnectionError('reset')
            raise e
        return getattr(self.inner, name)(*a, **k)

    def create(self, *a, **k):
        return self._go('create', *a, **k)

    def retrieve(self, *a, **k):
        return self._go('retrieve', *a, **k)

    def content(self, *a, **k):
        return self._go('content', *a, **k)

    def cancel(self, *a, **k):
        return self._go('cancel', *a, **k)


def test_openai_calls_are_retried(db, monkeypatch, tmp_path):
    f = tmp_path / 'in.jsonl'
    f.write_text(json.dumps({'custom_id': 'A|qualify'}) + '\n')
    inner = Fake()
    c = Flaky(inner, monkeypatch)
    # create is called twice (file, batch); the first call of each name fails once
    bid = batchrun.submit(db, c, f, 'extract_qualify')
    assert bid == 'batch1'
    lines, ok = batchrun.wait(db, c, bid, poll_s=0, sleep=lambda s: None)
    assert ok and lines[0]['custom_id'] == 'A|qualify'


def test_submit_resumes_by_content_hash_and_path(db, tmp_path):
    a, b = tmp_path / 'a.jsonl', tmp_path / 'b.jsonl'
    a.write_text(json.dumps({'custom_id': 'A|qualify'}) + '\n')
    b.write_text(a.read_text())                       # other file name, same content
    c = Fake({'A|qualify': 'hang'})
    j1 = batchrun.submit(db, c, a, 'extract_qualify')
    assert batchrun.submit(db, c, a, 'extract_qualify') == j1 and batchrun.submit(db, c, b, 'extract_qualify') == j1
    assert len(c.inputs) == 1
    assert batchrun.submit(db, c, b, 'other_step') != j1


def test_drain_open_job_of_other_lead_set_is_ingested_not_orphaned(db, monkeypatch, tmp_path):
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'b')
    (tmp_path / 'b').mkdir()
    old = tmp_path / 'b' / 'extract-qualify-OLD.jsonl'
    old.write_text(json.dumps({'custom_id': 'X|qualify'}) + '\n')
    meta = old.with_suffix('.meta.json')
    meta.write_text('{}')
    c = Fake()
    j = batchrun.submit(db, c, old, 'extract_qualify')
    db.execute('UPDATE batch_jobs SET meta_path=? WHERE id=?', (str(meta), j))
    seen = []
    monkeypatch.setattr(extract, 'ingest_batch_results', lambda db_, out, m, today=None, **kw: seen.append(kw) or [])
    got = batchrun.drain_open(db, c, 'extract_qualify', keep_stem='extract-qualify-NEW', poll_s=0, sleep=lambda s: None)
    assert got == [j] and seen == [{}]
    assert db.execute('SELECT status, usage_logged FROM batch_jobs WHERE id=?', (j,)).fetchone()[:] == ('ingested', 1)


def test_reingest_does_not_double_log_usage(db, monkeypatch, tmp_path):
    out = tmp_path / 'p.jsonl'
    out.write_text('')
    batchrun.ensure_table(db)
    db.execute("INSERT INTO batch_jobs(id,step,status,input_path,usage_logged) VALUES('J','s','completed',?,1)", (str(out),))
    seen = []
    monkeypatch.setattr(extract, 'ingest_batch_results', lambda db_, o, m, today=None, **kw: seen.append(kw) or [])
    batchrun._ingest_job(db, 'J', out, tmp_path / 'm.json', [{'custom_id': 'x'}])
    assert seen == [{'skip_usage': True}]


def test_ingest_batch_results_skip_usage(db, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(extract, 'log_usage', lambda *a, **k: calls.append(a))
    monkeypatch.setattr(extract, 'response_json_output', lambda body: ({}, {}))
    monkeypatch.setattr(extract, 'prepare', lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(extract, 'record_reads', lambda *a, **k: None)
    monkeypatch.setattr(extract, 'apply', lambda *a, **k: {'lead_id': 'A'})
    out, meta = tmp_path / 'o.jsonl', tmp_path / 'm.json'
    out.write_text(json.dumps({'custom_id': 'A|qualify', 'response': {'status_code': 200, 'body': {}}}))
    meta.write_text(json.dumps({'A|qualify': {'refs': {}}}))
    extract.ingest_batch_results(db, out, meta, skip_usage=True)
    assert calls == []
    extract.ingest_batch_results(db, out, meta)
    assert len(calls) == 1


def test_reconcile_marks_stale_job(db):
    batchrun.ensure_table(db)
    db.execute("INSERT INTO batch_jobs(id,step,status,input_path) VALUES('batch_old','extract_qualify','validating','x')")
    db.execute("INSERT INTO batch_jobs(id,step,status,input_path) VALUES('batch_run','extract_qualify','in_progress','y')")
    db.commit()

    class R:
        batches = None

        def __init__(self):
            self.batches = self

        def retrieve(self, bid):
            return SimpleNamespace(id=bid, status='expired' if bid == 'batch_old' else 'in_progress')
    res = {r['id']: r for r in batchrun.reconcile(db, R())}
    assert res['batch_old']['stale'] and res['batch_old']['remote'] == 'expired' and not res['batch_run']['stale']
    st = {r['id']: r['status'] for r in core.rows(db, 'SELECT id,status FROM batch_jobs')}
    assert st == {'batch_old': 'expired', 'batch_run': 'in_progress'}
    assert [j['id'] for j in batchrun.open_jobs(db)] == ['batch_run']


def test_stage_new_batch_sends_only_custom_ids_without_result(db, monkeypatch, tmp_path):
    """M8: an old open stage job (L0-L2) is ingested; the new stage batch (L0-L3) contains only L3."""
    c = Fake()
    out, _ = _stage(db, monkeypatch, tmp_path, c, n=3, max_req=100)            # run_key 'rk': L0-L2 done...
    # ...simulate "still open" old job: same content under another run key, status reset to open
    old = tmp_path / 'b' / 'deep-oldkey-topic.jsonl'
    (tmp_path / 'b' / 'deep-rk-topic.jsonl').rename(old)
    (tmp_path / 'b' / 'deep-rk-topic.meta.json').rename(old.with_suffix('.meta.json'))
    db.execute("UPDATE batch_jobs SET status='in_progress', usage_logged=0, input_path=?, meta_path=?, input_hash='x'",
               (str(old), str(old.with_suffix('.meta.json'))))
    db.commit()
    c2 = Fake()
    c2.inputs['batch1'] = c.inputs['batch1']
    c2.uploads = list(c.uploads)
    out2, sync = _stage(db, monkeypatch, tmp_path, c2, n=4, max_req=100)
    new = [x for k, x in c2.inputs.items() if k != 'batch1' or len(c2.inputs) == 1]
    sent = [json.loads(l)['custom_id'] for x in new for l in x.splitlines()]
    assert sent == ['L3|deep|topic|0'] and out2['requests'] == 1 and not sync
