"""status.json for the public dashboard (GitHub Pages) and the publisher.

PRIVACY: status.json is published on a PUBLIC site. It holds aggregates only: city names, counts, costs, tokens,
times. Never firm names, people, phones, e-mails, firm URLs, lead ids or quotes. `privacy_scan` compares the
generated JSON against the database before every write and before every push and refuses on a hit.

    python -m lead_scraper.status write
    python -m lead_scraper.status publish [--force] [--watch] [--every 600]

Publisher history trick: the Pages repo holds a few "site" commits (dashboard files, one per change of dashboard/)
and exactly ONE "status <ts>" commit on top. Each publish amends that top commit and force-pushes, so history
never grows by thousands of status commits. Only dashboard/* files, status.json and .nojekyll are ever copied
(allowlist), and the scan runs first.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lead_scraper import core, geo, runplan

SCHEMA = 1
PUBLISH_REPO = 'git@github-heidi:apsal-heidi/lead-scraper-dashboard.git'
PUBLISH_EVERY_S = 600
DASHBOARD_DIR = core.ROOT / 'dashboard'
ALLOWED_EXT = {'.html', '.js', '.css', '.json', '.svg', '.png', '.ico', '.txt', '.woff2', '.woff', '.webmanifest'}
MAX_TIMELINE = 2000
BUCKET_S = 900
WAVE_LABELS = {1: 'Cities ≥100k', 2: 'Towns 20k–100k', 3: 'Everything else, by county'}


def _iso(ts: datetime | None = None) -> str:
    return (ts or datetime.now(timezone.utc)).isoformat(timespec='seconds')


def _parse(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


def _safe_word(s: str | None, n: int = 40) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]', '', (s or 'unknown').split(':')[0])[:n] or 'unknown'


# ---------------------------------------------------------------- build
def custom_batches(db) -> list[dict]:
    """Custom batches stored in run_control ('custom:<name>' = comma-joined slugs), e.g. 'rehearsal' and 'w1-r01'.
    Entries whose slugs no longer resolve are skipped."""
    out = []
    for r in core.rows(db, "SELECT key, value FROM run_control WHERE key LIKE 'custom:%' ORDER BY key"):
        name = r['key'][7:]
        try:
            b = runplan.custom_batch(db, name, [x for x in (r['value'] or '').split(',') if x])
        except ValueError:
            continue
        if name == runplan.REMAINDER_KEY:
            b['wave'] = 1
        out.append(b)
    return out


def _in(slugs: list[str]) -> str:
    return ','.join('?' * len(slugs))


def _custom_shown(db, key: str, started: str | None) -> bool:
    """Unscoped view: a custom batch is listed while it is open, or when it finished during the current run."""
    if not started:
        return True
    r = db.execute("SELECT sum(status NOT IN ('done','skipped')) AS open_, max(finished_at) AS fin FROM run_state "
                   "WHERE batch_key=?", (key,)).fetchone()
    if r is None or r[0] is None:
        return True                       # never started
    return bool(r[0]) or (r[1] or '') >= started


def build(db, run_dir: Path | str | None = None, now: datetime | None = None, scope: str | None = None) -> dict:
    """scope = name of a custom batch (e.g. 'rehearsal'): every section then covers only that batch."""
    runplan.ensure(db)
    scope = scope or os.environ.get('LS_STATUS_SCOPE') or None
    now = now or datetime.now(timezone.utc)
    q = lambda sql, a=(): core.rows(db, sql, a)      # noqa: E731
    state = runplan.ctl_get(db, 'state', 'idle') or 'idle'
    started = runplan.ctl_get(db, 'run_started_at') or None
    customs = custom_batches(db)
    sb = next((b for b in customs if b['key'] == scope), None) if scope else None
    scope_slugs = [c['slug'] for c in sb['cities']] if sb else None
    min_pop = runplan.stored_min_pop(db)
    allb = [sb] if sb else runplan.wave_batches(db, None, min_pop)
    # unscoped: custom batches show up under "batches" (status, steps) but not in plan / city counts (their cities are
    # already part of the regular batches)
    # custom batches finished before this run started (rehearsal, tests) are hidden from the unscoped view
    listed = allb if sb else allb + [b for b in customs if _custom_shown(db, b['key'], started)]
    bstat = {b['key']: runplan.batch_status(db, b) for b in listed}
    slug_batch = {c['slug']: b['key'] for b in allb for c in b['cities']}
    lookup = {b['key']: b for b in listed}
    sl = (f' AND l.batch IN ({_in(scope_slugs)})', tuple(scope_slugs)) if sb else ('', ())     # for queries on leads l
    pilot = runplan.pilot_stats(db)

    # ---- plan
    waves = []
    for w, label in ([(0, scope.capitalize())] if sb else [(1, WAVE_LABELS[1]), (2, WAVE_LABELS[2]), (3, WAVE_LABELS[3])]):
        bs = [b for b in allb if b['wave'] == w]
        cs = [c for b in bs for c in b['cities']]
        done_keys = {b['key'] for b in bs if bstat[b['key']] == 'done'}
        done_c = [c for b in bs for c in b['cities'] if c['done'] or b['key'] in done_keys]
        waves.append({'wave': w, 'label': label, 'batches': len(bs), 'batches_done': len(done_keys),
                      'cities': len(cs), 'cities_done': len(done_c), 'population': sum(c['population'] or 0 for c in cs),
                      'population_done': sum(c['population'] or 0 for c in done_c)})
    plan = {'waves': waves, 'batches_total': len(allb), 'batches_done': sum(s == 'done' for s in bstat.values()),
            'steps_order': [s.name for s in runplan.STEPS]}

    # ---- usage window
    since = started or ''
    uw = 'WHERE at>=?' if since else ''
    ua = (since,) if since else ()
    ustep = q(f'SELECT step, sum(cost_usd) usd FROM usage {uw} GROUP BY step', ua)
    umodel = q(f'SELECT model, sum(cost_usd) usd FROM usage {uw} GROUP BY model', ua)
    tot = q(f"SELECT coalesce(sum(cost_usd),0) usd, coalesce(sum(input_tokens),0) tin, coalesce(sum(output_tokens),0) tout, "
            f"coalesce(sum(tool_calls),0) ws, "
            f"coalesce(sum(CASE WHEN step LIKE '%\\_batch' ESCAPE '\\' THEN 1 ELSE 0 END),0) nb, count(*) n FROM usage {uw}", ua)[0]

    # ---- totals
    tiers = {r['tier']: r['n'] for r in q('SELECT s.tier, count(*) n FROM scores s JOIN leads l ON l.id=s.lead_id '
                                           f'WHERE l.excluded IS NULL{sl[0]} GROUP BY 1', sl[1])}
    stat = {r['research_status']: r['n'] for r in q(f'SELECT research_status, count(*) n FROM leads l WHERE excluded IS NULL{sl[0]} GROUP BY 1', sl[1])}
    reasons: dict[str, int] = {}
    for r in q(f'SELECT excluded, count(*) n FROM leads l WHERE excluded IS NOT NULL{sl[0]} GROUP BY 1', sl[1]):
        k = re.sub(r'[^a-z_ ]', '', r['excluded'].split(' of ')[0].lower()).strip().replace(' ', '_') or 'other'
        reasons[k] = reasons.get(k, 0) + r['n']
    n_leads = q(f'SELECT count(*) n FROM leads l WHERE excluded IS NULL{sl[0]}', sl[1])[0]['n']
    n_all = q(f'SELECT count(*) n FROM leads l WHERE 1=1{sl[0]}', sl[1])[0]['n']
    direct = q(f"SELECT count(*) n FROM leads l WHERE l.excluded IS NULL{sl[0]} AND (EXISTS (SELECT 1 FROM channels c WHERE c.lead_id=l.id "
               "AND c.kind='phone' AND c.label IN ('direct','mobile')) OR EXISTS (SELECT 1 FROM contacts k WHERE k.lead_id=l.id "
               "AND k.phone_type IN ('mobile','direct_dial') AND k.phone!=''))", sl[1])[0]['n']
    totals = {'candidates': n_all, 'leads': n_leads, 'excluded': n_all - n_leads,
              'by_tier': {t: tiers.get(t, 0) for t in 'ABCD'},
              'by_status': {'not_started': stat.get('not_started', 0), 'qualify_done': stat.get('qualify_done', 0),
                            'deep_done': stat.get('deep_done', 0),
                            'failed': q(f'SELECT count(DISTINCT f.lead_id) n FROM lead_failures f JOIN leads l ON l.id=f.lead_id WHERE 1=1{sl[0]}', sl[1])[0]['n']},
              'excluded_by_reason': reasons, 'with_direct_contact': direct,
              'with_website': q(f"SELECT count(*) n FROM leads l WHERE excluded IS NULL AND website IS NOT NULL AND website!=''{sl[0]}", sl[1])[0]['n']}

    # ---- batches
    per_city = {r['batch']: r for r in q(f"SELECT l.batch, count(*) n FROM leads l WHERE excluded IS NULL{sl[0]} GROUP BY 1", sl[1])}
    city_tier: dict[str, dict] = {}
    for r in q('SELECT l.batch, s.tier, count(*) n FROM scores s JOIN leads l ON l.id=s.lead_id WHERE l.excluded IS NULL' + sl[0] + ' GROUP BY 1,2', sl[1]):
        city_tier.setdefault(r['batch'], {})[r['tier']] = r['n']
    rs_by_batch: dict[str, list] = {}
    for r in q('SELECT * FROM run_state'):
        rs_by_batch.setdefault(r['batch_key'], []).append(r)
    rank = {'failed': 4, 'running': 3, 'pending': 2, 'done': 0, 'skipped': 0}
    batches = []
    for b in listed:
        rows = [r for r in rs_by_batch.get(b['key'], []) if r['ags'] not in (b.get('skip_ags') or ())]
        steps: dict[str, dict] = {}
        for r in rows:
            s = steps.setdefault(r['step'], {'status': 'done', 'seconds': 0.0, 'count': 0})
            if rank.get(r['status'], 2) > rank.get(s['status'], 0):
                s['status'] = r['status']
            s['seconds'] = round(s['seconds'] + (r['seconds'] or 0), 1)
            try:
                s['count'] = max(s['count'], int(json.loads(r['report_json'] or '{}').get('count', 0)))
            except (ValueError, AttributeError):
                pass
        starts = [r['started_at'] for r in rows if r['started_at']]
        ends = [r['finished_at'] for r in rows if r['finished_at']]
        done = bstat[b['key']] == 'done'
        t0 = runplan.ctl_get(db, f"batch_started:{b['key']}") or (min(starts) if starts else None)
        slugs = [c['slug'] for c in b['cities']]
        cost = 0.0
        if t0:
            cost = runplan.spent_since(db, t0) if not done else float(db.execute(
                'SELECT coalesce(sum(cost_usd),0) FROM usage WHERE at>=? AND at<=?', (t0, max(ends) if ends else _iso(now))).fetchone()[0])
        batches.append({'key': b['key'], 'wave': b['wave'], 'status': bstat[b['key']], 'cities': [c['name'] for c in b['cities']],
                        'population': b['population'], 'started_at': t0, 'finished_at': max(ends) if (done and ends) else None,
                        'seconds': round(sum(r['seconds'] or 0 for r in rows), 1),
                        'leads': sum((per_city.get(s) or {'n': 0})['n'] for s in slugs), 'cost_usd': round(cost, 4),
                        'steps': steps})

    # ---- cities (waves 1-2 always, wave 3 only once it has leads or has been touched)
    cities = []
    for b in allb:
        for c in b['cities']:
            n = (per_city.get(c['slug']) or {'n': 0})['n']
            if c['wave'] == 3 and not n and bstat[b['key']] == 'pending':
                continue
            st = 'done' if (c['done'] or bstat[b['key']] == 'done') else ('pending' if bstat[b['key']] == 'pending' else bstat[b['key']])
            cities.append({'name': c['name'], 'slug': c['slug'], 'state': c['state'], 'population': c['population'],
                           'wave': c['wave'], 'batch': b['key'], 'status': st, 'leads': n,
                           'by_tier': {t: city_tier.get(c['slug'], {}).get(t, 0) for t in 'ABCD'}})

    # ---- timeline: cumulative leads researched, USD, tokens per 15 min
    timeline = _timeline(db, since, now, scope_slugs)

    # ---- rates
    elapsed = 0.0
    st_dt = _parse(started)
    if st_dt:
        elapsed = max((now - st_dt).total_seconds(), 0)
    lph = uph = 0.0
    eta, basis = None, 'no run started'
    if elapsed > 600 and timeline:
        hrs = elapsed / 3600
        uph = round(tot['usd'] / hrs, 2)
        # rate over a rolling window across restarts (11 Dec 2026: the rate since the latest resume was ~1 lead/h while both
        # batches were mid-Qualify, the ETA showed 9 years): leads researched in the last RATE_WINDOW_H hours of activity
        win = (now - timedelta(hours=RATE_WINDOW_H)).isoformat(timespec='seconds')
        first = q('SELECT min(at) a FROM usage WHERE at>=?', (win,))[0]['a']
        wh = max(((now - _parse(first)).total_seconds() / 3600) if first and _parse(first) else hrs, 0.25)
        done_w = q(f"SELECT count(*) n FROM leads l WHERE excluded IS NULL AND research_status!='not_started' "
                   f"AND updated_at>=?{sl[0]}", (win, *sl[1]))[0]['n']
        lph = round(done_w / wh, 1)
        if sb:
            remaining = q(f"SELECT count(*) n FROM leads l WHERE excluded IS NULL AND research_status='not_started'{sl[0]}", sl[1])[0]['n']
            label = 'leads still to research'
        else:
            # current wave only (the next waves are separate budget decisions); open batches at pilot density
            open_w = sorted({b.get('wave') or 0 for b in allb if bstat[b['key']] != 'done'})
            wv = open_w[0] if open_w else None
            remaining = sum(int((c['population'] or 0) * pilot['leads_per_1000_pop'] / 1000) for b in allb
                            if bstat[b['key']] != 'done' and (b.get('wave') or 0) == wv for c in b['cities'] if not c['done'])
            label = f'leads still to research in wave {wv}'
        if lph > 0:
            eta, basis = int(remaining / lph * 3600), (f'{remaining} {label} (pilot density '
                                                        f'{pilot["leads_per_1000_pop"]:.1f} per 1,000 inhabitants) at '
                                                        f'{lph} leads/h (last {RATE_WINDOW_H} h)')
    # ---- stop rules: latest batch that has rules, else the first open one
    rules: list[dict] = []
    cur = json.loads(runplan.ctl_get(db, 'current', '') or '{}') if runplan.ctl_get(db, 'current') else {}
    try:                                                          # batches in flight side by side (LS_INFLIGHT>1); aggregates only
        act_raw = json.loads(runplan.ctl_get(db, 'active', '') or '[]')
    except ValueError:
        act_raw = []
    if not act_raw and cur.get('step'):
        act_raw = [cur]
    active = [{'batch': str(x.get('batch') or ''), 'step': str(x.get('step') or ''), 'step_started_at': x.get('step_started_at')}
              for x in act_raw if isinstance(x, dict) and x.get('batch')]
    key = cur.get('batch') or runplan.ctl_get(db, 'paused_batch') or next((b['key'] for b in listed if bstat[b['key']] not in ('pending', 'done')), None)
    if sb:
        key = scope
    b = lookup.get(key) if key else None
    if key and b is None and runplan.ctl_get(db, f'custom:{key}'):
        try:
            b = runplan.custom_batch(db, key, runplan.ctl_get(db, f'custom:{key}').split(','))
        except ValueError:
            b = None
    if b is None and key:
        b = next((x for x in runplan.wave_batches(db) if x['key'] == key), None)
    if b is not None:
        rules = runplan.evaluate_stop_rules(db, b, runplan.ctl_get(db, f'batch_started:{key}'), pilot)
    # ---- errors
    by_step = {r['step']: r['n'] for r in q(f'SELECT f.step, count(*) n FROM lead_failures f JOIN leads l ON l.id=f.lead_id WHERE 1=1{sl[0]} GROUP BY 1', sl[1])}
    recent = []
    for r in q(f'SELECT f.step, f.error, f.at, l.batch FROM lead_failures f {"JOIN" if sb else "LEFT JOIN"} leads l ON l.id=f.lead_id '
               f'WHERE 1=1{sl[0]} ORDER BY f.at DESC LIMIT 400', sl[1]):
        recent.append((r['at'], slug_batch.get(r['batch'], ''), r['step'], _safe_word(r['error'])))
    agg: dict[tuple, list] = {}
    for t, bk, step, kind in recent:
        a = agg.setdefault((bk, step, kind), [t, 0])
        a[1] += 1
    recent_out = [{'t': v[0], 'batch': k[0], 'step': k[1], 'kind': k[2], 'count': v[1]}
                  for k, v in sorted(agg.items(), key=lambda kv: kv[1][0] or '', reverse=True)[:30]]
    fw, fa = ('AND batch_key=?', (scope,)) if sb else ('', ())
    for r in q(f"SELECT batch_key, step, finished_at FROM run_state WHERE status='failed' {fw} ORDER BY finished_at DESC LIMIT 10", fa):
        by_step[r['step']] = by_step.get(r['step'], 0) + 1
        recent_out.insert(0, {'t': r['finished_at'], 'batch': r['batch_key'], 'step': r['step'], 'kind': 'step_failed', 'count': 1})

    return {
        'schema': SCHEMA, 'generated_at': _iso(now),
        'run': {'id': runplan.ctl_get(db, 'run_id') or '', 'state': state if state in ('idle', 'running', 'paused', 'stopped', 'done', 'failed') else 'idle',
                'message': _public_text(runplan.ctl_get(db, 'message', '') or ''), 'started_at': started,
                'elapsed_s': int(elapsed),
                'current': {'batch': cur.get('batch', ''), 'wave': cur.get('wave'), 'step': cur.get('step', ''),
                            'city': cur.get('city', ''), 'step_started_at': cur.get('step_started_at')} if cur else
                           {'batch': '', 'wave': None, 'step': '', 'city': '', 'step_started_at': None},
                'active': active},
        'plan': plan, 'batches': batches, 'totals': totals,
        'cost': {'usd_total': round(tot['usd'], 4), 'budget_usd': None,
                 'by_step': {(r['step'] or 'unknown'): round(r['usd'] or 0, 4) for r in ustep},
                 'by_model': {(r['model'] or 'unknown'): round(r['usd'] or 0, 4) for r in umodel},
                 'tokens_in': tot['tin'], 'tokens_out': tot['tout'], 'tokens_cached': 0, 'web_searches': tot['ws'],
                 'batch_requests': tot['nb'], 'sync_requests': tot['n'] - tot['nb'],
                 'usd_per_lead': round(tot['usd'] / n_leads, 4) if n_leads else 0.0},
        'rates': {'leads_per_hour': lph, 'usd_per_hour': uph, 'eta_s': eta, 'eta_basis': basis},
        'timeline': timeline, 'stop_rules': rules,
        'errors': {'by_step': by_step, 'recent': recent_out[:30]}, 'cities': cities,
        'last_backup': _last_backup(runplan.ctl_get(db, 'last_backup'))}


def _last_backup(raw: str | None) -> dict | None:
    """{at, ok} of the latest DB backup; nothing else (no file names)."""
    try:
        d = json.loads(raw) if raw else None
    except ValueError:
        return None
    return {'at': str(d.get('at') or ''), 'ok': bool(d.get('ok'))} if isinstance(d, dict) else None


def _public_text(msg: str) -> str:
    """Run messages come from our own code (batch keys, step names, counts); error texts can carry data, so cut them."""
    msg = re.sub(r'(NotImplementedError|Error|Exception)[:].*$', r'\1', msg)
    return msg[:200]


def _timeline(db, since: str, now: datetime, slugs: list[str] | None = None) -> list[dict]:
    where, args = ('WHERE at>=?', (since,)) if since else ('', ())
    use = core.rows(db, f'SELECT at, cost_usd usd, coalesce(input_tokens,0)+coalesce(output_tokens,0) tok FROM usage {where} ORDER BY at', args)
    lw, la = ('AND updated_at>=?', (since,)) if since else ('', ())
    if slugs is not None:
        lw += f' AND batch IN ({_in(slugs)})'
        la = la + tuple(slugs)
    led = core.rows(db, f"SELECT updated_at at FROM leads WHERE excluded IS NULL AND research_status!='not_started' {lw} ORDER BY updated_at", la)
    stamps = [_parse(r['at']) for r in use] + [_parse(r['at']) for r in led]
    stamps = [s for s in stamps if s]
    if not stamps:
        return []
    t0 = min(stamps)
    span = (max(max(stamps), now) - t0).total_seconds()
    step = BUCKET_S
    while span / step > MAX_TIMELINE:
        step += BUCKET_S
    n = int(span // step) + 1
    usd, tok, lds = [0.0] * n, [0] * n, [0] * n
    for r in use:
        d = _parse(r['at'])
        if d:
            i = int((d - t0).total_seconds() // step)
            usd[i] += r['usd'] or 0
            tok[i] += r['tok'] or 0
    for r in led:
        d = _parse(r['at'])
        if d:
            lds[int((d - t0).total_seconds() // step)] += 1
    out, cu, ct, cl = [], 0.0, 0, 0
    for i in range(n):
        cu, ct, cl = cu + usd[i], ct + tok[i], cl + lds[i]
        out.append({'t': _iso(t0 + timedelta(seconds=i * step)), 'leads': cl, 'usd': round(cu, 4), 'tokens': ct})
    return out


# ---------------------------------------------------------------- privacy
RATE_WINDOW_H = 12           # hours of activity the leads/h rate (ETA) is measured over
_ID_RX = re.compile(r'\b[0-9a-f]{20}\b')
_STATIC_ALLOW_MIN_LEN = 5


_OWN_VOCAB: set[str] | None = None


def _own_vocab() -> set[str]:
    """Words of the string literals in this module (the text our own code writes into the dashboard: labels, eta_basis,
    ...). A one-word lead name equal to one of them ("Research", 14 Dec 2026) is no hit. Built from the source, never
    from the generated JSON."""
    global _OWN_VOCAB
    if _OWN_VOCAB is None:
        import ast
        words: set[str] = set()
        tree = ast.parse(Path(__file__).read_text())
        docs = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body \
                    and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                docs.add(id(node.body[0].value))
        for node in ast.walk(tree):
            if id(node) in docs:
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                words.update(re.findall(r'[a-zäöüß0-9]+', node.value.lower()))
        _OWN_VOCAB = words
    return _OWN_VOCAB


def privacy_scan(text: str, db) -> list[str]:
    """Hits of firm data in the JSON text: lead names, contact persons, phones, e-mails, URLs, lead ids.
    Empty list = clean. Names equal to a city / state name are not hits (the JSON legitimately has those).
    Only JSON values are scanned for names, not keys (a lead literally named "Value" hit the key "value", 10 Dec 2026)."""
    try:
        vals: list[str] = []

        def _walk(x):
            if isinstance(x, dict):
                for v in x.values():
                    _walk(v)
            elif isinstance(x, list):
                for v in x:
                    _walk(v)
            elif x is not None and not isinstance(x, bool):
                vals.append(str(x))
        _walk(json.loads(text))
        low = '\n'.join(vals).lower()
    except ValueError:
        low = text.lower()
    hits: list[str] = []
    # the run id (random hex, our own) is not a lead id
    for m in _ID_RX.finditer(re.sub(r'("run": ?\{"id": ?")[0-9a-f]{20}', r'\1', text)):
        hits.append(f'lead-id-like string {m.group(0)[:6]}...')
        break
    if '@' in text:
        hits.append("'@' (e-mail-like)")
    if re.search(r'https?://|www\.', low):
        hits.append('URL')
    allow = {r[0].lower() for r in db.execute('SELECT name FROM municipalities')} | \
            {(r[0] or '').lower() for r in db.execute('SELECT DISTINCT state FROM municipalities')} | \
            {(r[0] or '').lower() for r in db.execute('SELECT DISTINCT county FROM municipalities')}

    # single words of place names ("Kreis Mettmann", "Remseck am Neckar", "Birken-Honigsessen"): a one-word lead name equal
    # to such a word is no hit (11 Dec 2026: leads named "Kreis", "Remseck", "Birken" blocked the publish)
    allow_words = {w for a in allow for w in re.findall(r'[a-zäöüß0-9]+', a)} | _own_vocab()
    # whole place names as word sequences: a lead name that is part of one ("An Der Ruhr" in "Mülheim an der Ruhr",
    # 12 Dec 2026) is no hit either
    place_seq = '|' + '|'.join(' ' + ' '.join(re.findall(r'[a-zäöüß0-9]+', a)) + ' ' for a in allow) + '|'
    words = re.findall(r'[a-zäöüß0-9]+', low)
    wset, norm_text = set(words), ' ' + ' '.join(words) + ' '

    def check(kind: str, values, minlen=_STATIC_ALLOW_MIN_LEN, raw: bool = False):
        """Whole-word match (so 'Frank' does not hit 'Frankfurt'); raw=True: plain substring (e-mails, domains)."""
        n = 0
        for v in values:
            v = (v or '').strip().lower()
            if len(v) < minlen or v in allow:
                continue
            toks = re.findall(r'[a-zäöüß0-9]+', v)
            if not raw and len(toks) == 1 and toks[0] in allow_words:
                continue
            if not raw and toks and ' ' + ' '.join(toks) + ' ' in place_seq:
                continue
            hit = v in low if raw else (bool(toks) and (toks[0] in wset if len(toks) == 1 else
                                                        ' ' + ' '.join(toks) + ' ' in norm_text))
            if hit:
                hits.append(f'{kind}: {v[:3]}... (len {len(v)})')
                n += 1
                if n >= 5:
                    return
    check('lead name', (r[0] for r in db.execute('SELECT name FROM leads')))
    # persons: only full names (2+ tokens); a lone first name also occurs in place names ("Sankt Sebastian", 11 Dec 2026)
    check('person', (r[0] for r in db.execute('SELECT person FROM contacts WHERE person IS NOT NULL')
                     if len(re.findall(r'[a-zäöüß0-9]+', (r[0] or '').lower())) >= 2))
    check('e-mail', (r[0] for r in db.execute("SELECT general_email FROM leads WHERE general_email!=''")), 6, True)
    check('e-mail', (r[0] for r in db.execute("SELECT value FROM channels WHERE kind='email'")), 6, True)
    check('website', (core.domain(r[0]) for r in db.execute("SELECT website FROM leads WHERE website!=''")), 6, True)
    runs = {re.sub(r'\D', '', m) for m in re.findall(r'\+?\d[\d ()./-]{5,}\d', text)}
    if runs:
        phones = [r[0] for r in db.execute("SELECT main_phone FROM leads WHERE main_phone!='' UNION SELECT phone FROM contacts WHERE phone!='' "
                                           "UNION SELECT value FROM channels WHERE kind='phone'")]
        for p in phones:
            k = core.digits(p).lstrip('0')
            if k.startswith('49') and len(k) > 9:
                k = k[2:]
            if len(k) >= 7 and any(k in r for r in runs):
                hits.append(f'phone number {k[:3]}...')
                break
    return hits


def write(db, run_dir: Path | str | None = None, scope: str | None = None) -> dict:
    run_dir = Path(run_dir) if run_dir else runplan.RUN_DIR
    run_dir.mkdir(parents=True, exist_ok=True)
    data = build(db, run_dir, scope=scope)
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    hits = privacy_scan(text, db)
    if hits:
        raise RuntimeError('status.json refused, privacy scan hit: ' + '; '.join(hits))
    (run_dir / 'status.json').write_text(text)
    return data


# ---------------------------------------------------------------- publisher
def allowed_files(dashboard_dir: Path) -> dict[str, Path]:
    """Repo-relative path -> source file for dashboard/*: regular files with an allowed extension, no dotfiles."""
    out: dict[str, Path] = {}
    if dashboard_dir.is_dir():
        for f in sorted(dashboard_dir.rglob('*')):
            rel = f.relative_to(dashboard_dir)
            if f.is_file() and not f.is_symlink() and f.suffix.lower() in ALLOWED_EXT \
                    and not any(p.startswith('.') for p in rel.parts) and rel.as_posix() != 'status.json':
                out[rel.as_posix()] = f
    return out


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, timeout=300)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def _fingerprint(status_text: str, files: dict[str, Path]) -> str:
    j = json.loads(status_text)
    j.pop('generated_at', None)
    h = hashlib.sha256(json.dumps(j, sort_keys=True).encode())
    for rel, f in files.items():
        h.update(rel.encode() + f.read_bytes())
    return h.hexdigest()


def _friendly(err: str, url: str) -> str:
    low = err.lower()
    if 'not found' in low or 'does not exist' in low or 'could not read from remote' in low:
        return f'repository not found or no access: create {url} (empty, public Pages from main) and check the SSH alias'
    return err[:300]


def publish(db, run_dir: Path | str | None = None, throttle_s: float = PUBLISH_EVERY_S, force: bool = False,
            repo_url: str = PUBLISH_REPO, dashboard_dir: Path | str | None = None, now: float | None = None,
            scope: str | None = None) -> dict:
    """Throttled publish; never raises. Returns {'pushed': bool, 'skipped': reason, 'error': text}."""
    run_dir = Path(run_dir) if run_dir else runplan.RUN_DIR
    dashboard_dir = Path(dashboard_dir) if dashboard_dir else DASHBOARD_DIR
    now = time.time() if now is None else now
    sfile = run_dir / 'publish-state.json'
    state = json.loads(sfile.read_text()) if sfile.exists() else {}
    if not force and now - state.get('last_attempt', 0) < throttle_s:
        return {'pushed': False, 'skipped': 'throttled'}
    state['last_attempt'] = now
    run_dir.mkdir(parents=True, exist_ok=True)
    sfile.write_text(json.dumps(state))
    try:
        data = write(db, run_dir, scope=scope)                                  # includes the privacy scan; raises on a hit
        text = (run_dir / 'status.json').read_text()
        files = allowed_files(dashboard_dir)
        fp = _fingerprint(text, files)
        if fp == state.get('fingerprint') and not force:
            return {'pushed': False, 'skipped': 'unchanged'}
        hits = privacy_scan(text, db)                              # second look right before anything leaves
        if hits:
            return {'pushed': False, 'error': 'privacy scan refused the push: ' + '; '.join(hits)}
        repo = run_dir / 'pages-repo'
        if not (repo / '.git').exists():
            r = subprocess.run(['git', 'clone', '-q', repo_url, str(repo)], capture_output=True, text=True, timeout=300)
            if r.returncode:
                return {'pushed': False, 'error': _friendly(r.stderr, repo_url)}
        if not _git(repo, 'config', 'user.name', check=False).stdout.strip():
            _git(repo, 'config', 'user.name', 'lead-scraper status')
            _git(repo, 'config', 'user.email', 'lead-scraper@users.noreply.github.com')
        _git(repo, 'checkout', '-q', '-B', 'main', check=False)
        has_head = _git(repo, 'rev-parse', '--verify', '-q', 'HEAD', check=False).returncode == 0
        head_msg = _git(repo, 'log', '-1', '--format=%s').stdout.strip() if has_head else ''
        if has_head and head_msg.startswith('status '):
            _git(repo, 'reset', '-q', '--soft', 'HEAD~1') if _git(repo, 'rev-parse', '-q', '--verify', 'HEAD~1', check=False).returncode == 0 \
                else _git(repo, 'update-ref', '-d', 'HEAD')          # status commit was the only commit
            _git(repo, 'reset', '-q', check=False)
        ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')
        # working tree = allowlist exactly
        keep = set(files) | {'status.json', '.nojekyll'}
        for f in list(repo.rglob('*')):
            if '.git' in f.relative_to(repo).parts or f.is_dir():
                continue
            if f.relative_to(repo).as_posix() not in keep:
                f.unlink()
        for rel, src in files.items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, repo / rel)
        (repo / '.nojekyll').write_text('')
        (repo / 'status.json').write_text(text)
        _git(repo, 'add', '-A', '--', '.', ':(exclude)status.json')
        _assert_allowed(repo, keep)
        if _git(repo, 'diff', '--cached', '--quiet', check=False).returncode:
            _git(repo, 'commit', '-q', '-m', f'site {ts}')
        _git(repo, 'add', 'status.json')
        _assert_allowed(repo, keep)
        _git(repo, 'commit', '-q', '--allow-empty', '-m', f'status {ts}')
        r = _git(repo, 'push', '-q', '--force', 'origin', 'HEAD:main', check=False)
        if r.returncode:
            return {'pushed': False, 'error': _friendly(r.stderr, repo_url)}
        state.update(fingerprint=fp, last_push=now)
        sfile.write_text(json.dumps(state))
        return {'pushed': True, 'generated_at': data['generated_at']}
    except Exception as e:                                         # noqa: BLE001  publishing must never crash the run
        return {'pushed': False, 'error': f'{type(e).__name__}: {e}'[:300]}


def _assert_allowed(repo: Path, keep: set[str]) -> None:
    names = set(_git(repo, 'diff', '--cached', '--name-only').stdout.split('\n')) - {''}
    bad = names - keep
    if bad:
        _git(repo, 'reset', '-q', check=False)
        raise RuntimeError(f'refusing to publish files outside the allowlist: {sorted(bad)[:3]}')


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.status')
    p.add_argument('cmd', choices=['write', 'publish'])
    p.add_argument('--force', action='store_true')
    p.add_argument('--watch', action='store_true')
    p.add_argument('--every', type=float, default=PUBLISH_EVERY_S)
    p.add_argument('--repo', default=PUBLISH_REPO)
    p.add_argument('--scope', default=None, help='custom batch name (e.g. rehearsal): dashboard covers only that batch; env LS_STATUS_SCOPE')
    a = p.parse_args(argv)
    db = core.connect()
    if a.cmd == 'write':
        d = write(db, scope=a.scope)
        print(f"wrote {runplan.RUN_DIR / 'status.json'} ({len(json.dumps(d)) // 1024} KB)")
        return 0
    while True:
        res = publish(db, throttle_s=a.every, force=a.force, repo_url=a.repo, scope=a.scope)
        print(core.now(), json.dumps(res))
        if not a.watch:
            return 1 if res.get('error') else 0
        a.force = False
        time.sleep(60)


if __name__ == '__main__':
    sys.exit(main())
