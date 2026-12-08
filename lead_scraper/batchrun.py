"""OpenAI Batch API for extraction steps (9 Dec 2026 design, 8 Dec 2026 code).

    extract_batch(db, lead_ids, pass_='qualify')    # build -> submit -> poll -> ingest -> sync fallback

Web searches stay synchronous. Jobs are persisted in table batch_jobs, so a crashed run resumes by
ingesting a finished batch instead of submitting again. After LS_BATCH_WAIT_MIN minutes the batch is
cancelled, finished requests are ingested and the rest runs synchronously (threaded), so one run never
waits on a long tail. A request that failed or expired is retried once synchronously.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from . import core, extract

BATCH_MIN_LEADS = int(os.environ.get('LS_BATCH_MIN_LEADS', 20))     # smaller runs stay synchronous
WAIT_MIN = float(os.environ.get('LS_BATCH_WAIT_MIN', 15))
POLL_S = float(os.environ.get('LS_BATCH_POLL_S', 30))
USE_BATCH = os.environ.get('LS_BATCH', 'auto')       # '1' always, '0' never, 'auto' from BATCH_MIN_LEADS
CANCEL_GRACE_S = float(os.environ.get('LS_BATCH_CANCEL_GRACE_S', 120))
DONE = ('completed', 'failed', 'expired', 'cancelled')

DDL = '''CREATE TABLE IF NOT EXISTS batch_jobs (
  id TEXT PRIMARY KEY, step TEXT, round INTEGER, status TEXT, submitted_at TEXT,
  input_path TEXT, output_path TEXT, meta_path TEXT)'''


def use_batch(n_leads: int) -> bool:
    return USE_BATCH == '1' or (USE_BATCH == 'auto' and n_leads >= BATCH_MIN_LEADS)


def _lines(client, file_id) -> list[dict]:
    if not file_id:
        return []
    return [json.loads(x) for x in client.files.content(file_id).text.splitlines() if x.strip()]


def submit(db, client, input_path: Path, step: str, round_: int = 0) -> str:
    db.execute(DDL)
    old = db.execute("SELECT id FROM batch_jobs WHERE input_path=? AND status NOT IN ('ingested','cancelled','failed','expired')",
                     (str(input_path),)).fetchone()
    if old:                                   # resume: this exact input is already out
        return old[0]
    with open(input_path, 'rb') as f:
        up = client.files.create(file=f, purpose='batch')
    b = client.batches.create(input_file_id=up.id, endpoint='/v1/responses', completion_window='24h')
    db.execute('INSERT OR REPLACE INTO batch_jobs(id,step,round,status,submitted_at,input_path) VALUES(?,?,?,?,?,?)',
               (b.id, step, round_, getattr(b, 'status', 'validating'), core.now(), str(input_path)))
    db.commit()
    return b.id


def wait(db, client, batch_id: str, wait_min: float = WAIT_MIN, poll_s: float = POLL_S,
         sleep=time.sleep, clock=time.monotonic) -> tuple[list[dict], bool]:
    """Poll until done. Returns (result lines, complete). Past wait_min the batch is cancelled and the
    lines finished so far are returned with complete=False."""
    t0, cancelled = clock(), False
    while True:
        b = client.batches.retrieve(batch_id)
        status = b.status
        if status in DONE:
            break
        if not cancelled and clock() - t0 > wait_min * 60:
            client.batches.cancel(batch_id)
            cancelled, t_cancel = True, clock()
        elif cancelled and clock() - t_cancel > CANCEL_GRACE_S:
            # 'cancelling' can last many minutes (seen 8 Dec 2026: 10 min): do not wait for it; run all of
            # this batch's requests synchronously (finished ones are lost, but the wait is bounded)
            return [], False
        sleep(poll_s if not cancelled else min(poll_s, 5))
    lines = _lines(client, getattr(b, 'output_file_id', None)) + _lines(client, getattr(b, 'error_file_id', None))
    db.execute('UPDATE batch_jobs SET status=? WHERE id=?', (status, batch_id))
    db.commit()
    return lines, status == 'completed' and not cancelled


def extract_batch(db, lead_ids, pass_: str = 'qualify', client=None, guard=None, workers: int = 4,
                  wait_min: float = WAIT_MIN, poll_s: float = POLL_S, sleep=time.sleep, clock=time.monotonic,
                  today=None) -> list[dict]:
    """Extraction for many leads through the Batch API; same result list as extract.extract_many."""
    client = client or core.openai_client()
    db.execute(DDL)
    key = hashlib.sha1(','.join(sorted(lead_ids)).encode()).hexdigest()[:12]      # same leads, same file: resumable
    path = extract.build_batch_requests(db, lead_ids, pass_, path=extract.BATCH_DIR / f'extract-{pass_}-{key}.jsonl')
    meta_path = path.with_suffix('.meta.json')
    metas = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    sent = {m['lead_id'] for m in metas.values()}
    results = []
    todo_sync: list[str] = []
    if sent:
        job = submit(db, client, path, f'extract_{pass_}')
        db.execute('UPDATE batch_jobs SET meta_path=? WHERE id=?', (str(meta_path), job))
        db.commit()
        lines, _complete = wait(db, client, job, wait_min, poll_s, sleep, clock)
        out_path = path.with_suffix('.out.jsonl')
        out_path.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines), encoding='utf-8')
        db.execute('UPDATE batch_jobs SET output_path=? WHERE id=?', (str(out_path), job))
        db.commit()
        ing = extract.ingest_batch_results(db, out_path, meta_path, today=today) if lines else []
        got = {r['lead_id'] for r in ing if not r.get('error')}
        results += [r for r in ing if not r.get('error')]
        db.execute("UPDATE batch_jobs SET status='ingested' WHERE id=?", (job,))
        db.commit()
        # unfinished (cancelled / expired / not returned) or failed per request: synchronous, once
        todo_sync = [l for l in sent if l not in got]
    if todo_sync:
        results += extract.extract_many(db, todo_sync, workers=workers, pass_=pass_, client=client,
                                        today=today, guard=guard)
    return results


# ------------------------------------------------------------------ staged Deep: one batch per stage over all leads
def _sync_pool(db, tasks, fn, workers: int):
    """Run fn(conn, task) for each task in threads, each with its own connection. Returns [(task, result|Exception)]."""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    path = next((r[2] for r in db.execute('PRAGMA database_list') if r[1] == 'main'), '')

    def work(t):
        if not path:
            return fn(db, t)
        conn = sqlite3.connect(path, timeout=120)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=120000')
        try:
            return fn(conn, t)
        finally:
            conn.close()

    def safe(t):
        try:
            return t, work(t)
        except Exception as e:  # noqa: BLE001 - one request must not stop the stage
            return t, e
    with ThreadPoolExecutor(max_workers=1 if not path else max(1, workers)) as ex:
        return list(ex.map(safe, tasks))


def extract_stage(db, jobs: list[dict], stage: str, run_key: str, client=None, workers: int = 4,
                  wait_min: float = WAIT_MIN, poll_s: float = POLL_S, sleep=time.sleep, clock=time.monotonic,
                  today=None) -> dict:
    """Deep extraction of many leads in ONE batch. jobs: [{'lead_id', 'ids', 'kw'}] with kw as for
    extract.extract_lead_deep (deep_mode, model, budget_split). Unfinished, failed or expired requests are
    run synchronously once. Returns {'errors': {lead_id: msg}, 'requests', 'batch_ok', 'sync', 'seconds'}."""
    client = client or core.openai_client()
    db.execute(DDL)
    t0 = clock()
    reqs, meta = [], {}
    for j in jobs:
        kw, lid = j['kw'], j['lead_id']
        groups = extract.budget_groups(db, lid, j['ids']) if kw.get('budget_split') else [list(j['ids'])]
        for k, g in enumerate(groups):
            if not g:
                continue
            prep = extract.prepare(db, lid, g, 'deep', today, deep_mode=kw.get('deep_mode'), model=kw.get('model'))
            if not prep.page_ids:
                continue
            cid = f'{lid}|deep|{stage}|{k}'
            meta[cid] = {'lead_id': lid, 'page_ids': g, 'deep_mode': kw.get('deep_mode'), 'model': kw.get('model')}
            reqs.append({'custom_id': cid, 'method': 'POST', 'url': '/v1/responses', 'body': extract.request_body(prep)})
    out = {'errors': {}, 'requests': len(reqs), 'batch_ok': 0, 'sync': 0, 'seconds': 0.0}
    if not reqs:
        return out
    extract.BATCH_DIR.mkdir(parents=True, exist_ok=True)
    path = extract.BATCH_DIR / f'deep-{run_key}-{stage}.jsonl'
    path.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in reqs) + '\n', encoding='utf-8')
    path.with_suffix('.meta.json').write_text(json.dumps(meta, ensure_ascii=False))
    job = submit(db, client, path, f'extract_deep_{stage}')
    lines, _ = wait(db, client, job, wait_min, poll_s, sleep, clock)
    done = set()
    for rec in lines:
        cid, info = rec.get('custom_id', ''), meta.get(rec.get('custom_id', ''))
        resp = rec.get('response') or {}
        if rec.get('error') or resp.get('status_code') != 200 or not info:
            continue
        try:
            output, usage = extract.response_json_output(resp.get('body') or {})
            prep = extract.prepare(db, info['lead_id'], info['page_ids'], 'deep', today,
                                   deep_mode=info['deep_mode'], model=info['model'])
            core.log_usage(db, 'extract_deep_batch', info['lead_id'],
                           (resp.get('body') or {}).get('model') or info['model'], usage)
            extract.apply(db, prep, output)
        except Exception:  # noqa: BLE001 - this request goes to the synchronous retry
            continue
        done.add(cid)
    db.execute("UPDATE batch_jobs SET status='ingested' WHERE id=?", (job,))
    db.commit()
    out['batch_ok'] = len(done)
    redo = [c for c in meta if c not in done]
    out['sync'] = len(redo)

    def run_sync(conn, cid):
        i = meta[cid]
        return extract.extract_lead(conn, i['lead_id'], page_ids=i['page_ids'], pass_='deep', client=client,
                                    today=today, deep_mode=i['deep_mode'], model=i['model'])
    for cid, r in _sync_pool(db, redo, run_sync, workers):
        if isinstance(r, Exception):
            out['errors'][meta[cid]['lead_id']] = f'{type(r).__name__}: {r}'[:300]
    out['seconds'] = round(clock() - t0, 1)
    return out
