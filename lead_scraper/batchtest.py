"""Measurement only: one Deep round-1 search per lead through the OpenAI Batch API.

python -m lead_scraper.batchtest prepare --n 20 | submit | poll
Nothing is written to pages/facts. Output: data/batch/{requests.jsonl,state.json,results.json}.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

from lead_scraper import core, search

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


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog='batchtest')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('prepare').add_argument('--n', type=int, default=20)
    sub.add_parser('submit')
    sub.add_parser('poll')
    a = ap.parse_args(argv)
    prepare(a.n) if a.cmd == 'prepare' else submit() if a.cmd == 'submit' else poll()


if __name__ == '__main__':
    main()
