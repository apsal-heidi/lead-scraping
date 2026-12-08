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
            cancelled = True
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
