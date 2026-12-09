"""OpenAI Batch API for extraction steps (9 Dec 2026 design, 8 Dec 2026 code).

    extract_batch(db, lead_ids, pass_='qualify')    # build -> submit -> poll -> ingest -> sync fallback

Web searches stay synchronous. Jobs are persisted in table batch_jobs, so a crashed run resumes by
ingesting a finished batch instead of submitting again. After LS_BATCH_WAIT_MIN minutes (default 60, one
shared deadline for all parts) the batches are cancelled, finished requests are ingested and the rest runs
synchronously (threaded), so one run never waits on a long tail. A request that failed or expired is retried
once synchronously.

Big runs are split into several batch files (LS_BATCH_MAX_REQ requests / LS_BATCH_MAX_MB per file, OpenAI
allows 50,000 / 200 MB). A part that fails with token_limit_exceeded (org enqueued-token limit) is resubmitted
once after the other parts are finished, inside the same deadline.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from . import core, extract

BATCH_MIN_LEADS = int(os.environ.get('LS_BATCH_MIN_LEADS', 20))     # smaller runs stay synchronous
WAIT_MIN = float(os.environ.get('LS_BATCH_WAIT_MIN', 60))
MAX_REQ = int(os.environ.get('LS_BATCH_MAX_REQ', 2000))          # requests per batch file
MAX_MB = float(os.environ.get('LS_BATCH_MAX_MB', 150))           # bytes per batch file (OpenAI: 200 MB)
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


def split_parts(items, max_req: int | None = None, max_mb: float | None = None) -> list[list]:
    """Split request lines (JSONL strings or dicts) into ordered parts of <= max_req requests and <= max_mb
    bytes (UTF-8, incl. newline). A single request over the size limit gets a part of its own."""
    max_req, limit = max_req or MAX_REQ, int((max_mb or MAX_MB) * 1024 * 1024)
    parts, cur, size = [], [], 0
    for it in items:
        n = len((it if isinstance(it, str) else json.dumps(it, ensure_ascii=False)).encode('utf-8')) + 1
        if cur and (len(cur) >= max_req or size + n > limit):
            parts.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += n
    return parts + [cur] if cur else parts


def _line_str(it) -> str:
    return it if isinstance(it, str) else json.dumps(it, ensure_ascii=False)


def _token_limited(b) -> bool:
    """Batch failed on the org's enqueued-token limit (errors.data[*].code == token_limit_exceeded)."""
    data = getattr(getattr(b, 'errors', None), 'data', None) or []
    return any((getattr(e, 'code', None) or (e.get('code') if isinstance(e, dict) else None)) == 'token_limit_exceeded'
               for e in data)


def wait_many(db, client, ids, wait_min: float = WAIT_MIN, poll_s: float = POLL_S, sleep=time.sleep,
              clock=time.monotonic, t0: float | None = None, final: dict | None = None) -> dict[str, tuple[list[dict], bool]]:
    """Poll all batches with ONE shared deadline (t0 + wait_min). Past it every unfinished batch is cancelled;
    one stuck in 'cancelling' longer than CANCEL_GRACE_S returns ([], False). Returns {id: (lines, complete)};
    final (optional) is filled with the last batch object per id."""
    t0 = clock() if t0 is None else t0
    pending, cancelled, res = list(dict.fromkeys(ids)), {}, {}
    while pending:
        now = clock()
        for bid in list(pending):
            b = client.batches.retrieve(bid)
            if final is not None:
                final[bid] = b
            if b.status in DONE:
                lines = _lines(client, getattr(b, 'output_file_id', None)) + _lines(client, getattr(b, 'error_file_id', None))
                db.execute('UPDATE batch_jobs SET status=? WHERE id=?', (b.status, bid))
                db.commit()
                res[bid] = (lines, b.status == 'completed' and bid not in cancelled)
                pending.remove(bid)
            elif bid not in cancelled and now - t0 > wait_min * 60:
                client.batches.cancel(bid)
                cancelled[bid] = now
            elif bid in cancelled and now - cancelled[bid] > CANCEL_GRACE_S:
                # 'cancelling' can last many minutes (seen 8 Dec 2026: 10 min): do not wait for it; run all of
                # this batch's requests synchronously (finished ones are lost, but the wait is bounded)
                res[bid] = ([], False)
                pending.remove(bid)
        if pending:
            sleep(poll_s if not cancelled else min(poll_s, 5))
    return res


def wait(db, client, batch_id: str, wait_min: float = WAIT_MIN, poll_s: float = POLL_S,
         sleep=time.sleep, clock=time.monotonic) -> tuple[list[dict], bool]:
    """Poll until done. Returns (result lines, complete). Past wait_min the batch is cancelled and the
    lines finished so far are returned with complete=False."""
    return wait_many(db, client, [batch_id], wait_min, poll_s, sleep, clock)[batch_id]


def run_parts(db, client, paths: list[Path], step: str, wait_min: float, poll_s: float, sleep, clock,
              meta_paths: dict | None = None) -> dict[Path, tuple[str, list[dict]]]:
    """Submit every part file, wait on all with one shared deadline, resubmit a part once if it hit the
    token limit. Returns {path: (batch_id, lines)}; lines are what came back (maybe empty)."""
    t0, jobs, out = clock(), {}, {}
    for p in paths:
        jobs[p] = submit(db, client, p, step)
        if meta_paths:
            db.execute('UPDATE batch_jobs SET meta_path=? WHERE id=?', (str(meta_paths[p]), jobs[p]))
    db.commit()
    final: dict = {}
    res = wait_many(db, client, list(jobs.values()), wait_min, poll_s, sleep, clock, t0, final)
    for p, j in jobs.items():
        out[p] = (j, res[j][0])
    again = [p for p, j in jobs.items() if _token_limited(final.get(j)) and getattr(final[j], 'status', '') == 'failed']
    if again and clock() - t0 <= wait_min * 60:         # the old rows are 'failed' now, so submit() sends anew
        jobs2 = {p: submit(db, client, p, step) for p in again}
        for p in again:
            if meta_paths:
                db.execute('UPDATE batch_jobs SET meta_path=? WHERE id=?', (str(meta_paths[p]), jobs2[p]))
        db.commit()
        res2 = wait_many(db, client, list(jobs2.values()), wait_min, poll_s, sleep, clock, t0)
        for p, j in jobs2.items():
            out[p] = (j, res2[j][0])
    return out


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
        raw = path.read_text(encoding='utf-8').splitlines()
        chunks = split_parts([x for x in raw if x.strip()])
        parts = {path: meta_path}                   # one part: same file names as before (resume)
        if len(chunks) > 1:
            parts = {}
            for n, ch in enumerate(chunks, 1):
                pp = path.with_name(f'{path.stem}-p{n}.jsonl')
                pp.write_text('\n'.join(ch) + '\n', encoding='utf-8')
                mp = pp.with_suffix('.meta.json')
                cids = {json.loads(x)['custom_id'] for x in ch}
                mp.write_text(json.dumps({c: m for c, m in metas.items() if c in cids}, ensure_ascii=False))
                parts[pp] = mp
        done = run_parts(db, client, list(parts), f'extract_{pass_}', wait_min, poll_s, sleep, clock, parts)
        got = set()
        for pp, (job, lines) in done.items():
            out_path = pp.with_suffix('.out.jsonl')
            out_path.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines), encoding='utf-8')
            db.execute('UPDATE batch_jobs SET output_path=? WHERE id=?', (str(out_path), job))
            db.commit()
            ing = extract.ingest_batch_results(db, out_path, parts[pp], today=today) if lines else []
            got |= {r['lead_id'] for r in ing if not r.get('error')}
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
    run synchronously once. Returns {'errors': {lead_id: msg}, 'requests', 'batch_ok', 'sync', 'seconds', 'batches'}."""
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
    out = {'errors': {}, 'requests': len(reqs), 'batch_ok': 0, 'sync': 0, 'seconds': 0.0, 'batches': 0}
    if not reqs:
        return out
    extract.BATCH_DIR.mkdir(parents=True, exist_ok=True)
    chunks = split_parts([json.dumps(r, ensure_ascii=False) for r in reqs])
    parts = {}
    for n, ch in enumerate(chunks, 1):
        pp = extract.BATCH_DIR / f"deep-{run_key}-{stage}{f'-p{n}' if len(chunks) > 1 else ''}.jsonl"
        pp.write_text('\n'.join(ch) + '\n', encoding='utf-8')
        cids = {json.loads(x)['custom_id'] for x in ch}
        pp.with_suffix('.meta.json').write_text(json.dumps({c: m for c, m in meta.items() if c in cids}, ensure_ascii=False))
        parts[pp] = None
    out['batches'] = len(parts)
    ran = run_parts(db, client, list(parts), f'extract_deep_{stage}', wait_min, poll_s, sleep, clock)
    lines = [x for _, ls in ran.values() for x in ls]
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
    for job, _ in ran.values():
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
