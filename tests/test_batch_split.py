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
