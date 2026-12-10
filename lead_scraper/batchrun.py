"""OpenAI Batch API for extraction steps (9 Dec 2026 design, 8 Dec 2026 code). Optional since 10 Dec 2026: the default is
direct (synchronous) calls; LS_BATCH=1 (always) or LS_BATCH=auto (from LS_BATCH_MIN_LEADS leads) switches to batches.

    extract_batch(db, lead_ids, pass_='qualify')    # build -> submit -> poll -> ingest -> sync fallback

Web searches stay synchronous. Jobs are persisted in table batch_jobs, so a crashed run resumes by
ingesting a finished batch instead of submitting again. After LS_BATCH_WAIT_MIN minutes (default 60, one
shared deadline for all parts) the batches are cancelled, finished requests are ingested and the rest runs
synchronously (threaded), so one run never waits on a long tail. A request that failed or expired is retried
once synchronously.

Big runs are split into several batch files (LS_BATCH_MAX_REQ requests / LS_BATCH_MAX_MB per file, OpenAI
allows 50,000 / 200 MB). A part that fails with token_limit_exceeded (org enqueued-token limit) is resubmitted
once after the other parts are finished, inside the same deadline. LS_BATCH_MAX_TOKENS (default 8,000,000,
estimated as bytes / 4) is a third split criterion: the org's enqueued-token limit applies to all open batches,
and 2,000 requests x ~9.6k tokens would be ~19M tokens per part.

All OpenAI calls go through core.with_retry. A rerun never orphans an in-flight job: jobs are found by input
path or input content hash, and open jobs of the same step from another lead set are waited on and ingested
first. Usage is logged once per job (batch_jobs.usage_logged).
`python -m lead_scraper.batchrun reconcile` refreshes the real status of open jobs from OpenAI.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

from . import core, extract

BATCH_MIN_LEADS = int(os.environ.get('LS_BATCH_MIN_LEADS', 20))     # smaller runs stay synchronous
WAIT_MIN = float(os.environ.get('LS_BATCH_WAIT_MIN', 60))
MAX_REQ = int(os.environ.get('LS_BATCH_MAX_REQ', 2000))          # requests per batch file
MAX_MB = float(os.environ.get('LS_BATCH_MAX_MB', 150))           # bytes per batch file (OpenAI: 200 MB)
MAX_TOKENS = int(os.environ.get('LS_BATCH_MAX_TOKENS', 8_000_000))   # estimated tokens (bytes / 4) per batch file
POLL_S = float(os.environ.get('LS_BATCH_POLL_S', 30))
USE_BATCH = os.environ.get('LS_BATCH', '0')          # '0' never (default: direct calls, full price), '1' always, 'auto' from BATCH_MIN_LEADS
CANCEL_GRACE_S = float(os.environ.get('LS_BATCH_CANCEL_GRACE_S', 120))
DONE = ('completed', 'failed', 'expired', 'cancelled')

DDL = '''CREATE TABLE IF NOT EXISTS batch_jobs (
  id TEXT PRIMARY KEY, step TEXT, round INTEGER, status TEXT, submitted_at TEXT,
  input_path TEXT, output_path TEXT, meta_path TEXT, input_hash TEXT, usage_logged INTEGER DEFAULT 0)'''
OPEN_SQL = "status NOT IN ('ingested','cancelled','failed','expired','abandoned')"
KEEP_FILES = os.environ.get('LS_BATCH_KEEP_FILES', '') == '1'      # keep input / output / meta files after ingest

# Jobs submitted by a runner batch thread in THIS process (LS_INFLIGHT>1): job id -> batch key. drain_open of another batch
# thread must not wait on or ingest them (their own thread does), or both would apply the same results.
_OWNED: dict[str, str] = {}
_OWN_LOCK = threading.Lock()


def _owner() -> str | None:
    return getattr(core.BATCH_CTX, 'key', None)


def _claim(job_id: str) -> None:
    key = _owner()
    if key:
        with _OWN_LOCK:
            _OWNED[job_id] = key


def _release(job_id: str) -> None:
    with _OWN_LOCK:
        _OWNED.pop(job_id, None)


def _foreign(job_id: str) -> bool:
    with _OWN_LOCK:
        o = _OWNED.get(job_id)
    return o is not None and o != _owner()


def cleanup_job_files(db, job_id: str) -> None:
    """After a job is ingested: delete its input, output and meta files (data/batches held 183 MB). Nothing needs them any
    more: resume only ever reads the meta of an OPEN job (drain_open), and an ingested job is not open; leads that were
    ingested are no longer selected, so a rerun rebuilds the files for what is still missing. LS_BATCH_KEEP_FILES=1 keeps them."""
    if KEEP_FILES:
        return
    r = db.execute('SELECT input_path, output_path, meta_path FROM batch_jobs WHERE id=?', (job_id,)).fetchone()
    for p in (r or ()):
        if p:
            try:
                Path(p).unlink(missing_ok=True)
            except OSError:
                pass


def ensure_table(db) -> None:
    db.execute(DDL)
    cols = {r[1] for r in db.execute('PRAGMA table_info(batch_jobs)')}
    for c, t in (('input_hash', 'TEXT'), ('usage_logged', 'INTEGER DEFAULT 0')):
        if c not in cols:
            db.execute(f'ALTER TABLE batch_jobs ADD COLUMN {c} {t}')


def _file_hash(path) -> str:
    return hashlib.sha1(Path(path).read_bytes()).hexdigest()


def use_batch(n_leads: int) -> bool:
    return USE_BATCH == '1' or (USE_BATCH == 'auto' and n_leads >= BATCH_MIN_LEADS)


def _lines(client, file_id) -> list[dict]:
    if not file_id:
        return []
    text = core.with_retry(client.files.content, file_id).text
    return [json.loads(x) for x in text.splitlines() if x.strip()]


def _upload(client, input_path):
    def go():
        with open(input_path, 'rb') as f:
            return client.files.create(file=f, purpose='batch')
    return core.with_retry(go)


def open_jobs(db, step: str | None = None) -> list[dict]:
    ensure_table(db)
    q = f'SELECT * FROM batch_jobs WHERE {OPEN_SQL}' + (' AND step=?' if step else '') + ' ORDER BY submitted_at'
    return [dict(r) for r in db.execute(q, (step,) if step else ())]


def submit(db, client, input_path: Path, step: str, round_: int = 0) -> str:
    ensure_table(db)
    ihash = _file_hash(input_path)
    old = db.execute(f"SELECT id FROM batch_jobs WHERE {OPEN_SQL} AND step=? AND (input_path=? OR input_hash=?)",
                     (step, str(input_path), ihash)).fetchone()
    if old:                                   # resume: this exact input (same path or same content) is already out
        return old[0]
    up = _upload(client, input_path)
    b = core.with_retry(client.batches.create, input_file_id=up.id, endpoint='/v1/responses', completion_window='24h')
    db.execute('INSERT OR REPLACE INTO batch_jobs(id,step,round,status,submitted_at,input_path,input_hash,usage_logged) '
               'VALUES(?,?,?,?,?,?,?,0)',
               (b.id, step, round_, getattr(b, 'status', 'validating'), core.now(), str(input_path), ihash))
    db.commit()
    _claim(b.id)
    return b.id


def split_parts(items, max_req: int | None = None, max_mb: float | None = None,
                max_tokens: int | None = None) -> list[list]:
    """Split request lines (JSONL strings or dicts) into ordered parts of <= max_req requests, <= max_mb
    bytes (UTF-8, incl. newline) and <= max_tokens estimated tokens (bytes / 4; LS_BATCH_MAX_TOKENS, the
    org's enqueued-token limit). A single request over a limit gets a part of its own."""
    max_req, limit = max_req or MAX_REQ, int((max_mb or MAX_MB) * 1024 * 1024)
    tok_limit = (max_tokens or MAX_TOKENS) * 4          # in bytes
    parts, cur, size = [], [], 0
    for it in items:
        n = len((it if isinstance(it, str) else json.dumps(it, ensure_ascii=False)).encode('utf-8')) + 1
        if cur and (len(cur) >= max_req or size + n > limit or size + n > tok_limit):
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
            b = core.with_retry(client.batches.retrieve, bid)
            if final is not None:
                final[bid] = b
            if b.status in DONE:
                lines = _lines(client, getattr(b, 'output_file_id', None)) + _lines(client, getattr(b, 'error_file_id', None))
                db.execute('UPDATE batch_jobs SET status=? WHERE id=?', (b.status, bid))
                db.commit()
                res[bid] = (lines, b.status == 'completed' and bid not in cancelled)
                pending.remove(bid)
            elif bid not in cancelled and now - t0 > wait_min * 60:
                core.with_retry(client.batches.cancel, bid)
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


def _ingest_job(db, job: str, out_base: Path, meta_path: Path, lines: list[dict], today=None) -> list[dict]:
    """Write the job's output lines, apply them, mark the job ingested. Usage is logged once per job: if the
    job's usage_logged flag is set (an earlier ingest crashed before the status update) it is not logged again."""
    out_path = out_base.with_suffix('.out.jsonl')
    out_path.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines), encoding='utf-8')
    db.execute('UPDATE batch_jobs SET output_path=? WHERE id=?', (str(out_path), job))
    db.commit()
    row = db.execute('SELECT usage_logged FROM batch_jobs WHERE id=?', (job,)).fetchone()
    kw = {'skip_usage': True} if row and row[0] else {}
    ing = extract.ingest_batch_results(db, out_path, meta_path, today=today, **kw) if lines else []
    db.execute("UPDATE batch_jobs SET usage_logged=1, status='ingested' WHERE id=?", (job,))
    db.commit()
    cleanup_job_files(db, job)
    _release(job)
    return ing


def drain_open(db, client, step: str, keep_stem: str | None = None, wait_min: float = WAIT_MIN, poll_s: float = POLL_S,
               sleep=time.sleep, clock=time.monotonic, today=None, ingest=True, collect: list | None = None) -> list[str]:
    """Before submitting: open jobs of the same step that are not part of this run (input file name does not
    start with keep_stem) are waited on (shared deadline) and, when their meta file exists, ingested; so a rerun
    with a slightly different lead set neither orphans nor double-pays them. Returns the job ids handled.
    ingest: True (qualify results), False (just close the jobs) or a callable (job, lines, meta_path) -> result
    dicts. collect: the result dicts of ingested jobs are appended (callers then send only what is still missing)."""
    jobs = [j for j in open_jobs(db, step) if not (keep_stem and Path(j['input_path'] or '').name.startswith(keep_stem))
            and not _foreign(j['id'])]
    if not jobs:
        return []
    res = wait_many(db, client, [j['id'] for j in jobs], wait_min, poll_s, sleep, clock)
    for j in jobs:
        lines, complete = res[j['id']]
        mp = Path(j['meta_path']) if j.get('meta_path') else None
        if ingest and lines and mp and mp.exists():
            ing = ingest(j, lines, mp) if callable(ingest) else _ingest_job(db, j['id'], Path(j['input_path']), mp, lines, today)
            if collect is not None:
                collect.extend(ing or [])
        else:   # cannot ingest (no meta, or nothing came back): close it so it is not waited on again
            db.execute("UPDATE batch_jobs SET status='abandoned' WHERE id=? AND status NOT IN ('failed','expired','cancelled')",
                       (j['id'],))
            db.commit()
            _release(j['id'])
    return [j['id'] for j in jobs]


def reconcile(db, client=None, apply: bool = True) -> list[dict]:
    """Real status of every open batch_job from OpenAI. A local 'validating'/'in_progress' that OpenAI reports
    as finished (completed/failed/expired/cancelled) is updated; 'completed' stays open until ingested.
    Returns [{id, step, local, remote, stale, error}]."""
    client = client or core.openai_client()
    out = []
    for j in open_jobs(db):
        rec = {'id': j['id'], 'step': j['step'], 'local': j['status'], 'remote': None, 'stale': False, 'error': None}
        try:
            b = core.with_retry(client.batches.retrieve, j['id'])
            rec['remote'] = b.status
            rec['stale'] = b.status != j['status']
            if apply and rec['stale']:
                db.execute('UPDATE batch_jobs SET status=? WHERE id=?', (b.status, j['id']))
        except Exception as e:  # noqa: BLE001 - report, change nothing
            rec['error'] = f'{type(e).__name__}: {e}'[:200]
        out.append(rec)
    db.commit()
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog='python -m lead_scraper.batchrun')
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('reconcile', help='refresh the real status of open batch_jobs from OpenAI')
    r.add_argument('--dry-run', action='store_true', help='report only, change nothing')
    a = ap.parse_args(argv)
    if a.cmd == 'reconcile':
        db = core.connect()
        res = reconcile(db, apply=not a.dry_run)
        for x in res:
            print(f"{x['id']}  {x['step']}  local={x['local']}  remote={x['remote']}  "
                  f"{'STALE' if x['stale'] else ''}{' ERROR ' + x['error'] if x['error'] else ''}")
        print(f'{len(res)} open job(s), {sum(x["stale"] for x in res)} stale')
    return 0


def extract_batch(db, lead_ids, pass_: str = 'qualify', client=None, guard=None, workers: int = 4,
                  wait_min: float = WAIT_MIN, poll_s: float = POLL_S, sleep=time.sleep, clock=time.monotonic,
                  today=None) -> list[dict]:
    """Extraction for many leads through the Batch API; same result list as extract.extract_many."""
    client = client or core.openai_client()
    ensure_table(db)
    lead_ids = list(lead_ids)
    key = hashlib.sha1(','.join(sorted(lead_ids)).encode()).hexdigest()[:12]      # same leads, same file: resumable
    results = []
    old: list[dict] = []
    drain_open(db, client, f'extract_{pass_}', keep_stem=f'extract-{pass_}-{key}', wait_min=wait_min, poll_s=poll_s,
               sleep=sleep, clock=clock, today=today, collect=old)      # an in-flight job of another lead set is not orphaned
    have = {r['lead_id'] for r in old if not r.get('error') and r.get('lead_id') in set(lead_ids)}
    if have:                                    # drained results are final: send only the leads still missing (M8)
        results += [r for r in old if not r.get('error') and r.get('lead_id') in have]
        lead_ids = [l for l in lead_ids if l not in have]
        if not lead_ids:
            return results
        key = hashlib.sha1(','.join(sorted(lead_ids)).encode()).hexdigest()[:12]
    path = extract.build_batch_requests(db, lead_ids, pass_, path=extract.BATCH_DIR / f'extract-{pass_}-{key}.jsonl')
    meta_path = path.with_suffix('.meta.json')
    metas = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    sent = {m['lead_id'] for m in metas.values()}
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
            ing = _ingest_job(db, job, pp, parts[pp], lines, today)
            got |= {r['lead_id'] for r in ing if not r.get('error')}
            results += [r for r in ing if not r.get('error')]
        if path not in parts and not KEEP_FILES:      # split run: the combined request / meta file is not needed any more
            path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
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


def _apply_stage_lines(db, lines: list[dict], meta: dict, job: str, today=None) -> set[str]:
    """Apply the Deep results of one batch job (usage logged once per job); returns the custom_ids that worked."""
    skip = bool((db.execute('SELECT usage_logged FROM batch_jobs WHERE id=?', (job,)).fetchone() or (0,))[0])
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
            if not skip:
                core.log_usage(db, 'extract_deep_batch', info['lead_id'],
                               (resp.get('body') or {}).get('model') or info['model'], usage)
            extract.apply(db, prep, output)
        except Exception:  # noqa: BLE001 - this request goes to the synchronous retry
            continue
        done.add(cid)
    db.execute("UPDATE batch_jobs SET usage_logged=1, status='ingested' WHERE id=?", (job,))
    db.commit()
    cleanup_job_files(db, job)
    _release(job)
    return done


def extract_stage(db, jobs: list[dict], stage: str, run_key: str, client=None, workers: int = 4,
                  wait_min: float = WAIT_MIN, poll_s: float = POLL_S, sleep=time.sleep, clock=time.monotonic,
                  today=None) -> dict:
    """Deep extraction of many leads in ONE batch. jobs: [{'lead_id', 'ids', 'kw'}] with kw as for
    extract.extract_lead_deep (deep_mode, model, budget_split). Unfinished, failed or expired requests are
    run synchronously once. Returns {'errors': {lead_id: msg}, 'requests', 'batch_ok', 'sync', 'seconds', 'batches'}."""
    client = client or core.openai_client()
    ensure_table(db)
    t0 = clock()
    def ingest_old(job, lines, meta_path):          # an old job of this stage: its results count (M8)
        old_meta = json.loads(Path(meta_path).read_text())
        return [{'custom_id': c} for c in _apply_stage_lines(db, lines, old_meta, job['id'], today)]
    old: list[dict] = []
    drain_open(db, client, f'extract_deep_{stage}', keep_stem=f'deep-{run_key}-{stage}', wait_min=wait_min,
               poll_s=poll_s, sleep=sleep, clock=clock, today=today, ingest=ingest_old, collect=old)
    have = {r['custom_id'] for r in old}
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
            if cid in have:                 # already has a result from an old batch: never sent twice
                continue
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
    ran = run_parts(db, client, list(parts), f'extract_deep_{stage}', wait_min, poll_s, sleep, clock,
                    {pp: pp.with_suffix('.meta.json') for pp in parts})
    done = set()
    for job, lines in ran.values():
        done |= _apply_stage_lines(db, lines, meta, job, today)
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


if __name__ == '__main__':
    raise SystemExit(main())
