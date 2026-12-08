"""Measurement only: one Deep round-1 search per lead through the OpenAI Batch API.

python -m lead_scraper.batchtest prepare --n 20 | submit | poll
Nothing is written to pages/facts. Output: data/batch/{requests.jsonl,state.json,results.json}.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

from lead_scraper import core, extract, search

BATCH_DIR = core.DATA / 'batch'
STEP = 'batchtest'
BATCHES = ('duesseldorf', 'koeln', 'hilden', 'langenfeld')
HALF = 0.5


def build_body(db, lead: dict) -> dict | None:
    """The request body search.run_search sends for round 1 of the Deep step (None: nothing to ask)."""
    from lead_scraper import pipeline          # imported late: pipeline is heavy
    rd = search.GAP_ROUNDS[0]
    todo = pipeline.missing_kpis(db, lead['id']) + pipeline.context_missing(db, lead, 1)
    missing = [k for k in dict.fromkeys(int(k) for k in todo) if k in search.KPI_HINTS]
    if not missing:
        return None
    prompt = search.gap_prompt(lead, missing, rd['max_urls'], 1, None, None)
    return {'model': rd['model'], 'instructions': search.INSTRUCTIONS, 'input': prompt,
            'tools': [search._tool(lead.get('city'))], 'include': ['web_search_call.action.sources'],
            'text': {'format': search.GAP_FMT}, 'reasoning': {'effort': search.REASONING_EFFORT},
            'max_output_tokens': search.MAX_OUTPUT_TOKENS,
            'max_tool_calls': search.STEP_CAPS.get(rd['step'], search.MAX_TOOL_CALLS), 'store': False}


def jsonl_line(lead_id: str, body: dict) -> str:
    return json.dumps({'custom_id': lead_id, 'method': 'POST', 'url': '/v1/responses', 'body': body},
                      ensure_ascii=False)


def pick_leads(db, n: int) -> list[dict]:
    q = ("SELECT l.* FROM leads l LEFT JOIN scores s ON s.lead_id=l.id WHERE l.excluded IS NULL "
         "AND l.research_status='qualify_done' AND COALESCE(l.broker,'')='' AND l.batch IN (%s) "
         "ORDER BY s.tier, s.fit DESC LIMIT ?" % ','.join('?' * len(BATCHES)))
    return [dict(r) for r in core.rows(db, q, (*BATCHES, n * 3))]


def prepare(n: int) -> None:
    db = core.connect()
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    lines, ids = [], []
    for lead in pick_leads(db, n):
        body = build_body(db, lead)
        if body and len(lines) < n:
            lines.append(jsonl_line(lead['id'], body))
            ids.append(lead['id'])
    (BATCH_DIR / 'requests.jsonl').write_text('\n'.join(lines) + '\n')
    print(f'{len(lines)} requests -> {BATCH_DIR / "requests.jsonl"}')


def _state() -> dict:
    return json.loads((BATCH_DIR / 'state.json').read_text())


def submit() -> None:
    client = core.openai_client()
    with open(BATCH_DIR / 'requests.jsonl', 'rb') as f:
        up = client.files.create(file=f, purpose='batch')
    b = client.batches.create(input_file_id=up.id, endpoint='/v1/responses', completion_window='24h')
    st = {'batch_id': b.id, 'file_id': up.id, 'submitted_at': time.time(),
          'submitted_iso': datetime.now(timezone.utc).isoformat()}
    (BATCH_DIR / 'state.json').write_text(json.dumps(st, indent=1))
    print('submitted', b.id, b.status)


def parse_output_line(line: dict) -> dict:
    """One output JSONL line -> {lead_id, ok, error, urls, web_search_calls, input_tokens, output_tokens}."""
    out = {'lead_id': line.get('custom_id'), 'ok': False, 'error': None, 'urls': 0, 'web_search_calls': 0,
           'input_tokens': 0, 'output_tokens': 0, 'items': []}
    resp = line.get('response') or {}
    if line.get('error') or resp.get('status_code', 200) != 200:
        out['error'] = json.dumps(line.get('error') or (resp.get('body') or {}).get('error')
                                  or resp, ensure_ascii=False)[:600]
        return out
    body = resp.get('body') or {}
    p = search.parse_response(body)
    items = (p['parsed'] or {}).get('results') if isinstance(p['parsed'], dict) else None
    u = body.get('usage') or {}
    out.update(ok=items is not None, items=items or [], urls=len(items or []),
               web_search_calls=p['web_search_calls'], input_tokens=u.get('input_tokens') or 0,
               output_tokens=u.get('output_tokens') or 0, status=body.get('status'),
               sources=len(p['sources']))
    if items is None:
        out['error'] = f'unparsed output (status {body.get("status")})'
    return out


def batch_cost(model: str, inp: int, out: int, calls: int) -> float:
    """Tokens at 50% of PRICES; web search call fee at full price."""
    return core.cost_usd(model, inp, out, 0) * HALF + calls * core.SEARCH_CALL_USD


def poll() -> None:
    client = core.openai_client()
    st = _state()
    b = client.batches.retrieve(st['batch_id'])
    elapsed = time.time() - st['submitted_at']
    print(f'status={b.status} counts={b.request_counts} elapsed={elapsed / 60:.1f} min')
    if b.status in ('failed', 'expired', 'cancelled'):
        print('errors:', getattr(b, 'errors', None))
    if b.status != 'completed':
        return
    lines = []
    if b.output_file_id:
        lines += [json.loads(x) for x in client.files.content(b.output_file_id).text.splitlines() if x.strip()]
    if b.error_file_id:
        lines += [json.loads(x) for x in client.files.content(b.error_file_id).text.splitlines() if x.strip()]
    res = [parse_output_line(x) for x in lines]
    model = search.GAP_ROUNDS[0]['model']
    db = core.connect()
    tot_in = tot_out = tot_calls = 0
    for r in res:
        print(f"{r['lead_id']}: urls={r['urls']} web_search_calls={r['web_search_calls']} "
              f"tokens={r['input_tokens']}/{r['output_tokens']} error={r['error']}")
        tot_in += r['input_tokens']; tot_out += r['output_tokens']; tot_calls += r['web_search_calls']
        if r['input_tokens'] or r['output_tokens']:
            c = batch_cost(model, r['input_tokens'], r['output_tokens'], r['web_search_calls'])
            with core.write_lock:
                db.execute('INSERT INTO usage(at,step,lead_id,model,input_tokens,output_tokens,cost_usd,tool_calls) '
                           'VALUES(?,?,?,?,?,?,?,?)', (core.now(), STEP, r['lead_id'], model, r['input_tokens'],
                                                      r['output_tokens'], c, r['web_search_calls']))
                db.commit()
    done = getattr(b, 'completed_at', None)
    turnaround = (done - st['submitted_at']) if done else elapsed
    cost = batch_cost(model, tot_in, tot_out, tot_calls)
    summary = {'turnaround_min': round(turnaround / 60, 1), 'ok': sum(r['ok'] for r in res),
               'failed': sum(not r['ok'] for r in res), 'tokens_in': tot_in, 'tokens_out': tot_out,
               'web_search_calls': tot_calls, 'cost_usd_batch': round(cost, 4)}
    print(summary)
    (BATCH_DIR / 'results.json').write_text(json.dumps({'summary': summary, 'results': res},
                                                       ensure_ascii=False, indent=1))


# ------------------------------------------------------------------ extraction through batch
EXTRACT_STEP = 'batchtest_extract'
EXTRACT_BATCHES = ('koeln', 'duesseldorf', 'hilden', 'langenfeld')
DEEP_KINDS = ('search', 'job', 'news')          # pages the Deep pass adds (search-result pages, job ads, news)
SETS = ('qualify', 'deep')


def pick_deep_leads(db, n: int) -> list[dict]:
    q = ("SELECT l.* FROM leads l JOIN scores s ON s.lead_id=l.id WHERE l.excluded IS NULL "
         "AND l.research_status='deep_done' AND s.tier IS NOT NULL AND s.tier!='D' AND l.batch IN (%s) "
         "ORDER BY s.tier, s.fit DESC LIMIT ?" % ','.join('?' * len(EXTRACT_BATCHES)))
    return [dict(r) for r in core.rows(db, q, (*EXTRACT_BATCHES, n))]


def page_ids_for(db, lead_id: str, set_: str) -> list[str]:
    """Qualify = every page that is not a Deep-only kind; deep = the Deep-only kinds (approximation of
    the page set deep_lead passes to extract_lead_deep, which is not stored separately)."""
    ids = []
    for p in extract.load_pages(db, lead_id):
        if (p['kind'] in DEEP_KINDS) == (set_ == 'deep'):
            ids.append(p['id'])
    return ids


def extract_custom_id(lead_id: str, set_: str) -> str:
    return f'{lead_id}:{set_}'


def build_extract_requests(db, leads: list[dict]) -> tuple[list[str], dict]:
    lines, meta = [], {}
    for lead in leads:
        for set_ in SETS:
            ids = page_ids_for(db, lead['id'], set_)
            if not ids:
                continue
            prep = extract.prepare(db, lead['id'], ids, set_)
            if not prep.page_ids:
                continue
            body = extract.request_body(prep)
            cid = extract_custom_id(lead['id'], set_)
            lines.append(jsonl_line(cid, body))
            meta[cid] = {'lead_id': lead['id'], 'set': set_, 'pages': len(prep.page_ids)}
    return lines, meta


def stored_counts(db, lead_id: str, set_: str) -> dict:
    f = core.rows(db, 'SELECT COUNT(*) c FROM facts WHERE lead_id=? AND pass=?', (lead_id, set_))[0]['c']
    c = core.rows(db, 'SELECT COUNT(*) c FROM contacts WHERE lead_id=?', (lead_id,))[0]['c']
    return {'facts': f, 'contacts_all_passes': c}


def prepare_extract(n: int) -> None:
    db = core.connect()
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    lines, meta = build_extract_requests(db, pick_deep_leads(db, n))
    (BATCH_DIR / 'extract_requests.jsonl').write_text('\n'.join(lines) + '\n')
    for cid, m in meta.items():
        m['stored'] = stored_counts(db, m['lead_id'], m['set'])
    (BATCH_DIR / 'extract_meta.json').write_text(json.dumps(meta, indent=1))
    print(f'{len(lines)} requests ({sum(m["set"] == "qualify" for m in meta.values())} qualify, '
          f'{sum(m["set"] == "deep" for m in meta.values())} deep)')


def submit_extract() -> None:
    client = core.openai_client()
    with open(BATCH_DIR / 'extract_requests.jsonl', 'rb') as f:
        up = client.files.create(file=f, purpose='batch')
    b = client.batches.create(input_file_id=up.id, endpoint='/v1/responses', completion_window='24h')
    st = {'batch_id': b.id, 'file_id': up.id, 'submitted_at': time.time(), 'history': []}
    (BATCH_DIR / 'extract_state.json').write_text(json.dumps(st, indent=1))
    print('submitted', b.id, b.status)


def parse_extract_line(line: dict) -> dict:
    """One output line -> {custom_id, ok, error, facts, contacts, input_tokens, output_tokens, model, done_at}."""
    out = {'custom_id': line.get('custom_id'), 'ok': False, 'error': None, 'facts': 0, 'contacts': 0,
           'input_tokens': 0, 'output_tokens': 0, 'model': None, 'done_at': None}
    resp = line.get('response') or {}
    if line.get('error') or resp.get('status_code') != 200:
        out['error'] = json.dumps(line.get('error') or (resp.get('body') or {}).get('error') or resp,
                                  ensure_ascii=False)[:600]
        return out
    body = resp.get('body') or {}
    out['model'], out['done_at'] = body.get('model'), body.get('completed_at')
    try:
        output, usage = extract.response_json_output(body)
    except extract.ExtractError as e:
        out['error'] = str(e)[:300]
        u = body.get('usage') or {}
        out['input_tokens'], out['output_tokens'] = u.get('input_tokens') or 0, u.get('output_tokens') or 0
        return out
    out['input_tokens'], out['output_tokens'] = usage.input_tokens, usage.output_tokens
    if not isinstance(output, dict) or not {'facts', 'contacts'} <= set(output):
        out['error'] = f'schema: keys {sorted(output) if isinstance(output, dict) else type(output)}'
        return out
    out.update(ok=True, facts=len(output['facts']), contacts=len(output['contacts']))
    return out


def percentile_times(done: list[float], start: float) -> dict:
    """Minutes from submit until the first / 50% / 90% / 100% of requests finished."""
    d = sorted(t - start for t in done if t)
    if not d:
        return {}
    pick = lambda q: d[min(len(d) - 1, max(0, int(-(-q * len(d) // 1)) - 1))]   # noqa: E731
    return {k: round(v / 60, 1) for k, v in {'first': d[0], 'p50': pick(.5), 'p90': pick(.9), 'p100': d[-1]}.items()}


def poll_extract() -> None:
    client = core.openai_client()
    path = BATCH_DIR / 'extract_state.json'
    st = json.loads(path.read_text())
    b = client.batches.retrieve(st['batch_id'])
    elapsed = time.time() - st['submitted_at']
    rc = b.request_counts
    st['history'].append({'min': round(elapsed / 60, 1), 'completed': rc.completed, 'failed': rc.failed})
    path.write_text(json.dumps(st, indent=1))
    print(f'status={b.status} counts={rc} elapsed={elapsed / 60:.1f} min')
    if b.status in ('failed', 'expired', 'cancelled'):
        print('errors:', getattr(b, 'errors', None))
    if b.status != 'completed':
        return
    lines = []
    for fid in (b.output_file_id, b.error_file_id):
        if fid:
            lines += [json.loads(x) for x in client.files.content(fid).text.splitlines() if x.strip()]
    meta = json.loads((BATCH_DIR / 'extract_meta.json').read_text())
    res = [parse_extract_line(x) for x in lines]
    db = core.connect()
    report = {}
    for set_ in SETS:
        rs = [r for r in res if r['custom_id'].endswith(':' + set_)]
        full = sync = 0.0
        for r in rs:
            model = r['model'] or core.EXTRACT_MODEL
            full += core.cost_usd(model, r['input_tokens'], r['output_tokens'])
            if r['input_tokens'] or r['output_tokens']:
                with core.write_lock:
                    db.execute('INSERT INTO usage(at,step,lead_id,model,input_tokens,output_tokens,cost_usd,tool_calls) '
                               'VALUES(?,?,?,?,?,?,?,0)', (core.now(), EXTRACT_STEP, r['custom_id'], model,
                                                           r['input_tokens'], r['output_tokens'],
                                                           core.cost_usd(model, r['input_tokens'], r['output_tokens']) * HALF))
                    db.commit()
        stored_f = sum(meta[r['custom_id']]['stored']['facts'] for r in rs if r['custom_id'] in meta)
        report[set_] = {
            'requests': len(rs), 'ok': sum(r['ok'] for r in rs), 'failed': sum(not r['ok'] for r in rs),
            'tokens_in': sum(r['input_tokens'] for r in rs), 'tokens_out': sum(r['output_tokens'] for r in rs),
            'cost_batch_usd': round(full * HALF, 4), 'cost_sync_usd': round(full, 4),
            'facts_batch': sum(r['facts'] for r in rs), 'facts_stored_same_pass': stored_f,
            'contacts_batch': sum(r['contacts'] for r in rs),
            'finish_minutes': percentile_times([r['done_at'] for r in rs], st['submitted_at']),
            'errors': [f"{r['custom_id']}: {r['error']}" for r in rs if r['error']]}
    total = (getattr(b, 'completed_at', None) or time.time()) - st['submitted_at']
    report['turnaround_min'] = round(total / 60, 1)
    report['history'] = st['history']
    print(json.dumps({k: v for k, v in report.items() if k != 'history'}, indent=1, ensure_ascii=False))
    (BATCH_DIR / 'extract_results.json').write_text(json.dumps({'report': report, 'results': res},
                                                               ensure_ascii=False, indent=1))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog='batchtest')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('prepare').add_argument('--n', type=int, default=20)
    sub.add_parser('submit')
    sub.add_parser('poll')
    sub.add_parser('prepare-extract').add_argument('--n', type=int, default=20)
    sub.add_parser('submit-extract')
    sub.add_parser('poll-extract')
    a = ap.parse_args(argv)
    {'prepare': lambda: prepare(a.n), 'submit': submit, 'poll': poll,
     'prepare-extract': lambda: prepare_extract(a.n), 'submit-extract': submit_extract,
     'poll-extract': poll_extract}[a.cmd]()


if __name__ == '__main__':
    main()
