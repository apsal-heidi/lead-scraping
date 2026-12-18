"""Manual fact verification: sample ~100 Sales-tab facts, serve a local checking UI, report accuracy.

  python -m lead_scraper.verify sample [--n 100] [--seed 7]   -> data/verify/facts.json
  python -m lead_scraper.verify serve [--port 8765]           -> http://127.0.0.1:8765 (local only)
  python -m lead_scraper.verify report                        -> data/reports/verify-<ts>.md

No network, no model calls. One fact = one non-empty Sales cell of one lead plus its evidence (url, quote, stored page).
All contact data stays under data/ (git-ignored).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import random
import re
import threading
from collections import Counter, defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote as urlquote

from . import export
from .core import DATA, norm, phone_key
from .export import SALES_HEADER
from .score import _personal_phone, fact_date

VERIFY_DIR = DATA / 'verify'
REPORTS = DATA / 'reports'
UI = Path(__file__).parent / 'verify_ui' / 'index.html'
BATCH = 'hamburg,koeln,duesseldorf,hilden,langenfeld'
RUN_LABEL = 'Köln, Düsseldorf, Hamburg, Hilden, Langenfeld'
CITY_LABEL = {'hamburg': 'Hamburg', 'koeln': 'Köln', 'duesseldorf': 'Düsseldorf', 'hilden': 'Hilden', 'langenfeld': 'Langenfeld'}
VERDICTS = ('correct', 'partial', 'incorrect', 'cant_check')
SCORE = {'correct': 1.0, 'partial': 0.5, 'incorrect': 0.0}
MIN_PER_TYPE, MIN_PER_CITY, MAX_PER_LEAD, MIN_EXTRA = 5, 3, 2, 3     # extras are not Sales columns: min 3

# key, label, kpi, group, hint
TYPES = [
    ('wohnungen', 'Wohnungen', 1, 'kpi', 'Does the page state this number of units, for this company (not a reference or a threshold)?'),
    ('segment', 'Segment', 2, 'kpi', 'Does the firm manage this kind of property (WEG / rental / own stock) according to the page?'),
    ('ablesung', 'Ablesung', 5, 'kpi', 'Does the page say how meters are read (on site / remote readable / retrofit planned)?'),
    ('abrechnung', 'Abrechnung', 8, 'kpi', 'Does the page say who does the utility billing (external provider / in house)?'),
    ('messdienst', 'Messdienst', 6, 'kpi', 'Is this metering/billing provider named on the page as this firm\'s provider?'),
    ('vertragsende', 'Vertragsende', 7, 'kpi', 'Does the page show a contract end, switch intent or tender, and is it still current?'),
    ('software', 'Software', 11, 'kpi', 'Does the firm use this software (ERP) according to the page?'),
    ('verband', 'Verband', 10, 'kpi', 'Is the firm a member of this association?'),
    ('gruppe', 'Muttergesellschaft / Gruppe', 14, 'kpi', 'Is the named parent / owner really the parent or owner of this firm?'),
    ('ereignisse', 'Ereignisse', 15, 'kpi', 'Did this takeover / merger / change happen as stated, at about that date?'),
    ('staedte', 'Weitere Städte', 13, 'kpi', 'Does the firm have an office in these other cities?'),
    ('bezirk', 'Adresse', None, 'kpi', 'Is the postcode and city the real office address of this firm?'),
    ('ansprechpartner', 'Ansprechpartner', None, 'contact', 'Does this person work at this firm, with this role, type of management and area?'),
    ('telefon_direkt', 'Telefon direkt', None, 'contact', 'Is this number the personal direct line or mobile of this person?'),
    ('email_direkt', 'E-Mail direkt', None, 'contact', 'Is this e-mail address this person\'s own published address?'),
    ('telefon_zentrale', 'Telefon Zentrale', None, 'contact', 'Is this number a real office / switchboard number of the firm?'),
    ('email_zentrale', 'E-Mail Zentrale', None, 'contact', 'Is this a real general e-mail address of the firm?'),
    ('weitere_kontakte', 'Weitere Kontakte', None, 'contact', 'Does this person work at this firm with the given role and area (and number)?'),
    ('digital', 'Digital', 12, 'extra', 'Does the page show this digital tool or process at this firm?'),
    ('mieterbeschwerden', 'Mieterbeschwerden', 9, 'extra', 'Do the reviews really mention these metering/billing complaints about this firm?'),
    ('broker', 'Makler-Beziehung', None, 'extra', 'Is the firm a broker, or a sister of a broker, as stated?'),
]
TYPE_KEYS = [t[0] for t in TYPES]
EXTRAS = {t[0] for t in TYPES if t[3] == 'extra'}
TYPE_LABEL = {t[0]: t[1] for t in TYPES}
HEADER = {h: i for i, h in enumerate(SALES_HEADER)}


# ---------------------------------------------------------------- sources
def url_highlight(url: str, quote: str | None) -> str:
    """url + '#:~:text=' + the first <=8 words of the quote, percent-encoded; plain url for PDFs / no quote."""
    url = norm(url)
    words = norm(quote).split()
    if not url or not words or urlparse_path(url).lower().endswith('.pdf'):
        return url
    text = ' '.join(words[:8]).strip(' „“”"\'‚‘’«»…–-,.;:')
    if not text:
        return url
    return url.split('#')[0] + '#:~:text=' + urlquote(text, safe='').replace('-', '%2D')


def urlparse_path(url: str) -> str:
    return url.split('#')[0].split('?')[0]


def _page(db, cache: dict, lead_id: str, page_id, url):
    key = page_id or (lead_id, url)
    if key not in cache:
        r = (export.rows(db, 'SELECT * FROM pages WHERE id=?', (page_id,)) if page_id else []) \
            or export.rows(db, 'SELECT * FROM pages WHERE lead_id=? AND url=? ORDER BY fetched_at DESC LIMIT 1', (lead_id, url))
        p = r[0] if r else None
        if p:
            try:
                p['blocks'] = json.loads(p.get('blocks_json') or '[]')
            except (TypeError, ValueError):
                p['blocks'] = []
        cache[key] = p
    return cache[key]


def stored_text(blocks: list[dict], block_id, quote, width: int = 1200) -> str:
    """Up to `width` chars of the stored page text around the quote's block."""
    parts, pos, centre = [], 0, 0
    for b in blocks:
        t = norm(b.get('text'))
        if b.get('id') == block_id:
            centre = pos + len(t) // 2
        parts.append(t)
        pos += len(t) + 1
    text = '\n'.join(parts)
    if not block_id and quote:
        i = text.find(norm(quote)[:40])
        centre = i if i >= 0 else 0
    start = max(0, min(centre - width // 2, len(text) - width))
    return text[start:start + width]


def source(db, cache: dict, lead_id: str, rec: dict | None, date=None) -> dict | None:
    """One evidence link from a fact / contact / channel row (or an {'url','quote'} dict)."""
    url = norm((rec or {}).get('url'))
    if not url:
        return None
    p = _page(db, cache, lead_id, rec.get('page_id'), url)
    blocks = (p or {}).get('blocks') or []
    first = norm(blocks[0].get('text'))[:90] if blocks else ''
    q = rec.get('quote') or ''
    return {'url': url, 'url_highlight': url_highlight(url, q), 'quote': q,
            'evidence_date': date or rec.get('evidence_date') or rec.get('page_date') or '',
            'date_read': (p or {}).get('fetched_at') or rec.get('fetched_at') or '',
            'page_title': first, 'stored_text': stored_text(blocks, rec.get('block_id'), q)}


# ---------------------------------------------------------------- population (one candidate = one Sales cell)
def _latest(facts):
    return max(facts, key=lambda f: (fact_date(f), f['id']), default=None)


def _kpi_sources(an: dict) -> dict[str, list[dict]]:
    """The facts behind each KPI cell of the Sales row (same selection as export.kpi_cells / kpi_cell)."""
    valid, out = an['valid'], {}
    if an['portfolio']:
        out['wohnungen'] = [an['portfolio']]
    elif an.get('portfolio_other'):
        out['wohnungen'] = [_latest(an['portfolio_other'])]
    out['segment'] = [x for x in (_latest([f for f in valid.get(2, []) if f['v'].get('segment') == s]) for s in an['segments']) if x]
    setups = {f['v'].get('setup') for f in valid.get(5, [])} & set(export.METER_RANK)
    if setups:
        s = next(x for x in export.METER_RANK if x in setups)
        out['ablesung'] = [_latest([f for f in valid[5] if f['v'].get('setup') == s])]
    bills = {f['v'].get('billing') for f in valid.get(8, [])} & set(export.BILLING_DE)
    out['abrechnung'] = [_latest([f for f in valid[8] if f['v'].get('billing') == b]) for b in sorted(bills)]
    ext = [f for f in valid.get(6, []) if norm(f['v'].get('provider')) and not export.is_in_house(f['v']['provider'])]
    if not ext:
        ext = [f for f in valid.get(8, []) if f['v'].get('billing') == 'external_provider'
               and norm(f['v'].get('provider')) and not export.is_in_house(f['v']['provider'])]
    out['messdienst'] = [_latest(ext)] if ext else []
    best = max(valid.get(7, []), key=lambda f: (f['_contract'][0], fact_date(f)), default=None)
    out['vertragsende'] = [best] if best else []
    erp = _latest([f for f in valid.get(11, []) if norm(f['v'].get('erp'))])
    out['software'] = [erp] if erp else []
    assoc = {}
    for f in valid.get(10, []):
        a = norm(f['v'].get('association'))
        if a and (a not in assoc or fact_date(f) > fact_date(assoc[a])):
            assoc[a] = f
    out['verband'] = list(assoc.values())
    cx = an.get('context') or {}
    out['gruppe'] = [cx['owner']] if cx.get('owner') else []
    seen, ev = set(), []
    for f in cx.get('events') or []:
        key = (f['v'].get('event'), norm(f['v'].get('date'))[:4])
        if key not in seen and len(ev) < 3:
            seen.add(key)
            ev.append(f)
    out['ereignisse'] = ev
    others = {c.casefold() for c in cx.get('other_cities') or []}
    cities = {}
    for f in valid.get(13, []):
        c = norm(f['v'].get('city')).casefold()
        if c in others and c not in cities:
            cities[c] = f
    out['staedte'] = list(cities.values())
    out['digital'] = cx.get('digital_all') or []
    out['mieterbeschwerden'] = [_latest(valid.get(9, []))] if valid.get(9) else []
    return out


def _kpi_text(key: str, kpi: int, f: dict) -> str:
    return export.fact_value_text(kpi, f['v'])


def _fact_detail(f: dict) -> dict:
    d = {'status': f.get('status'), 'historical': bool(f.get('historical')), 'pass': f.get('pass'), 'page_kind': f.get('page_kind')}
    v = f.get('v') or {}
    d.update({k: v[k] for k in ('source_type', 'publisher', 'signal', 'scope', 'qualifier', 'unit_type', 'billing', 'setup') if v.get(k)})
    return {k: x for k, x in d.items() if x not in (None, '', False) or k == 'historical'}


def lead_candidates(db, an: dict, cache: dict) -> list[dict]:
    """All checkable facts of one lead, with shown text and evidence (empty cells and cells without a URL are skipped)."""
    lead, s = an['lead'], an['score']
    c = (export.listed_contacts(an) or [None])[0]          # first listed person of the Sales tab
    row = export.sales_row(an)
    cell = lambda h: row[HEADER[h]]
    base = {'lead_id': lead['id'], 'firma': lead['name'], 'website': lead.get('website') or '', 'tier': s['tier'],
            'city': CITY_LABEL.get(lead.get('batch'), lead.get('city') or '?'), 'segment': cell('Segment')}
    out = []

    def add(key, shown, srcs, detail=None, other=None):
        srcs = [x for x in srcs if x]
        shown = (shown or '').strip()
        if shown and srcs:
            out.append({**base, 'type': key, 'label': TYPE_LABEL[key], 'shown': shown, 'detail': detail or {},
                        'sources': srcs[:3], 'other_values': other or []})

    def S(rec, date=None):
        return source(db, cache, lead['id'], rec, date)

    # KPI cells
    kcols = {'wohnungen': 'Wohnungen', 'segment': 'Segment', 'ablesung': 'Ablesung', 'abrechnung': 'Abrechnung',
             'messdienst': 'Messdienst', 'vertragsende': 'Vertragsende', 'software': 'Software', 'verband': 'Verband',
             'gruppe': 'Muttergesellschaft / Gruppe', 'ereignisse': 'Ereignisse', 'staedte': 'Weitere Städte'}
    ksrc = _kpi_sources(an)
    kpi_of = {t[0]: t[2] for t in TYPES}
    for key, col in kcols.items():
        facts, kpi = [f for f in ksrc.get(key, []) if f], kpi_of[key]
        srcs = [S(f, fact_date(f)) for f in facts]
        detail = _fact_detail(facts[0]) if facts else {}
        other = []
        if kpi in (1, 2, 5, 6, 7, 8, 10, 11):
            used = {id(f) for f in facts}
            other = [{'value': export.fact_value_text(kpi, f['v']), 'url': f.get('url') or '', 'date': fact_date(f)}
                     for f in an['valid'].get(kpi, []) if id(f) not in used][:5]
        if key == 'gruppe' and (an.get('context') or {}).get('parent'):
            p = an['context']['parent']
            hq = an.get('hq') or {}
            srcs.insert(0, S({'url': p.get('url'), 'quote': hq.get('quote')}))
            detail['parent_entity'] = f"{p.get('name')}, {p.get('city')}"
        add(key, cell(col), srcs, detail, other)
    # address: the discovery address; checked against the Impressum (or the firm's own site)
    hq = an.get('hq') or {}
    src = S({'url': hq.get('url'), 'quote': hq.get('quote')}) if hq.get('url') else S({'url': lead.get('website')})
    add('bezirk', cell('Adresse'), [src], {'source_kind': 'impressum' if hq.get('url') else 'website',
                                              'street': lead.get('street') or '', 'discovery_source': lead.get('source')})
    # contacts
    if c:
        det = {'role': c.get('role'), 'role_text': c.get('role_text'), 'phone_type': c.get('phone_type'),
               'responsibility': c.get('responsibility'), 'mgmt_type': c.get('mgmt_type'), 'status': c.get('status')}
        shown = ' | '.join(x for x in (cell('Ansprechpartner'), cell('Rolle'), cell('Verwaltungsart'), cell('Zuständigkeit')) if x)
        add('ansprechpartner', shown if cell('Ansprechpartner') else '', [S(c, c.get('page_date'))], det)
        if cell('Telefon direkt'):
            add('telefon_direkt', cell('Telefon direkt'), [S(c, c.get('page_date'))], det)
        chans = [x for x in an.get('channels') or [] if x['kind'] == 'email' and x['label'] == 'direct' and x['contact_id'] == c['id']]
        add('email_direkt', cell('E-Mail direkt'), [S(x) for x in chans], {'person': c.get('person'), 'role_text': c.get('role_text')})
    main_p, main_e = lead.get('main_phone') or '', lead.get('general_email') or ''
    cs = an.get('channels') or []
    psrc = [x for x in cs if x['kind'] == 'phone' and x['label'] == 'office' and phone_key(x['value']) == phone_key(main_p)] \
        + export.office_values(an, 'phone', main_p)
    if c and phone_key(c.get('phone')) and not _personal_phone(c, lead) and phone_key(c['phone']) != phone_key(main_p):
        psrc.append(c)                                              # "(bei Name angegeben)" line
    add('telefon_zentrale', cell('Telefon Zentrale'), [S(x) for x in psrc], {'main_phone': main_p})
    esrc = [x for x in cs if x['kind'] == 'email' and x['label'] == 'office' and x['value'].lower() == main_e.lower()] \
        + export.office_values(an, 'email', main_e)
    add('email_zentrale', cell('E-Mail Zentrale'), [S(x) for x in esrc], {'general_email': main_e})
    oc = export.other_contacts_list(an)
    for oc_c, line in zip(oc, export.other_contacts(an).split('\n')):
        add('weitere_kontakte', line, [S(oc_c, oc_c.get('page_date'))],
            {'role': oc_c.get('role'), 'role_text': oc_c.get('role_text'), 'phone_type': oc_c.get('phone_type'),
             'responsibility': oc_c.get('responsibility'), 'historical': bool(oc_c.get('historical'))})
    # extras (not Sales columns)
    for key in ('digital', 'mieterbeschwerden'):
        fs = [f for f in ksrc.get(key, []) if f]
        if fs:
            add(key, '; '.join(dict.fromkeys(export.fact_value_text(kpi_of[key], f['v']) for f in fs)),
                [S(f, fact_date(f)) for f in fs], _fact_detail(fs[0]))
    cx = an.get('context') or {}
    if cx.get('broker') or (cx.get('broker_link') or {}).get('broker_of'):
        txt = export.context_cells(an)[5]
        add('broker', txt, [S({'url': lead.get('website')})], {'broker_relation': lead.get('broker_relation')})
    return out


def build_population(db, lead_ids: list[str] | None = None) -> list[dict]:
    """Candidate facts of the current Sales leads (ids from data/sheet_build/sales_ids.json, else recomputed)."""
    if lead_ids is None:
        f = DATA / 'sheet_build' / 'sales_ids.json'
        lead_ids = json.loads(f.read_text()) if f.exists() else _sales_ids(db)
    cache, out = {}, []
    for lid in lead_ids:
        an = export._view(db, lid, None)
        out += lead_candidates(db, an, cache)
    return out


def _sales_ids(db) -> list[str]:
    from . import pipeline
    pipeline.SAMPLE = 'm4b-deep'
    try:
        sample_ids = pipeline._ids(db, BATCH)
    finally:
        pipeline.SAMPLE = None
    ab = pipeline.top_tier_leads(db, BATCH, None, ['A', 'B'], 10000)
    union = list(dict.fromkeys(sample_ids + ab))
    return pipeline.top_tier_leads(db, BATCH, union, ['A', 'B', 'C', 'D'], 10000)


# ---------------------------------------------------------------- stratified sampling
def _alloc(counts: dict[str, int], n: int) -> dict[str, int]:
    """Quota per type: min(5, candidates) first, rest proportional to candidates (largest remainder), capped."""
    q = {t: min(MIN_EXTRA if t in EXTRAS else MIN_PER_TYPE, c) for t, c in counts.items()}
    rest = n - sum(q.values())
    while rest > 0:
        room = {t: counts[t] - q[t] for t in counts if counts[t] > q[t]}
        if not room:
            break
        tot = sum(counts[t] for t in room)
        share = {t: rest * counts[t] / tot for t in room}
        add = {t: min(room[t], int(share[t])) for t in room}
        if not sum(add.values()):                       # only remainders left: biggest first
            for t in sorted(room, key=lambda t: (-(share[t] - int(share[t])), t))[:rest]:
                add[t] = 1
        for t, a in add.items():
            q[t] += a
        rest = n - sum(q.values())
    return q


def sample_facts(pop: list[dict], n: int = 100, seed: int = 7) -> list[dict]:
    """Pick n facts: per-type quotas, every A lead >=1 fact, tiers and cities proportional (city >=3), <=2 per lead."""
    rnd = random.Random(seed)
    pop = sorted(pop, key=lambda f: (f['lead_id'], f['type'], f['shown']))
    n = min(n, len(pop))
    leads = {f['lead_id']: f for f in pop}
    tier_n, city_n = Counter(f['tier'] for f in leads.values()), Counter(f['city'] for f in leads.values())
    tgt_tier = {t: max(1, n * c / len(leads)) for t, c in tier_n.items()}
    tgt_city = {t: max(MIN_PER_CITY, n * c / len(leads)) for t, c in city_n.items()}
    quota = _alloc(Counter(f['type'] for f in pop), n)
    by_type = defaultdict(list)
    for f in pop:
        by_type[f['type']].append(f)
    chosen, n_t, n_c, n_l, n_y = [], Counter(), Counter(), Counter(), Counter()

    def take(f):
        chosen.append(f)
        n_t[f['tier']] += 1; n_c[f['city']] += 1; n_l[f['lead_id']] += 1; n_y[f['type']] += 1

    def need(f):    # how much this fact's tier + city still lack, relative to the target
        return (tgt_tier[f['tier']] - n_t[f['tier']]) / tgt_tier[f['tier']] + (tgt_city[f['city']] - n_c[f['city']]) / tgt_city[f['city']]

    def free(f):
        return f not in chosen and n_l[f['lead_id']] < MAX_PER_LEAD

    def best(cands):
        cands = [f for f in cands if free(f)]
        return min(cands, key=lambda f: (n_l[f['lead_id']], -need(f), rnd.random())) if cands else None

    for lid in sorted(l for l, f in leads.items() if f['tier'] == 'A'):       # every A lead contributes
        mine = [f for f in pop if f['lead_id'] == lid and n_y[f['type']] < quota[f['type']]] or [f for f in pop if f['lead_id'] == lid]
        mine.sort(key=lambda f: (n_y[f['type']] - quota[f['type']], rnd.random()))
        take(mine[0])
    for t in sorted(by_type, key=lambda t: (len(by_type[t]), t)):             # rare types first
        while n_y[t] < quota[t]:
            f = best(by_type[t])
            if not f:
                break
            take(f)
    while len(chosen) < n:                                                     # slots of exhausted types
        f = best(pop)
        if not f:
            break
        take(f)
    for city in sorted(city_n):                                                # city minimum: swap in from the fullest city
        while n_c[city] < min(MIN_PER_CITY, sum(1 for f in pop if f['city'] == city)):
            swap = None
            for old in sorted(chosen, key=lambda f: (-n_c[f['city']], rnd.random())):
                if n_c[old['city']] <= MIN_PER_CITY or old['tier'] == 'A' and n_l[old['lead_id']] == 1:
                    continue
                cand = [f for f in by_type[old['type']] if f['city'] == city and free(f)]
                if cand:
                    swap = (old, best(cand))
                    break
            if not swap:
                break
            old, new = swap
            chosen.remove(old)
            n_t[old['tier']] -= 1; n_c[old['city']] -= 1; n_l[old['lead_id']] -= 1; n_y[old['type']] -= 1
            take(new)
    order = {t: i for i, t in enumerate(TYPE_KEYS)}
    chosen.sort(key=lambda f: (f['tier'], f['firma'], f['lead_id'], order.get(f['type'], 99)))
    return chosen


def coverage(facts: list[dict], axis: str) -> dict[str, dict[str, int]]:
    out: dict[str, Counter] = defaultdict(Counter)
    for f in facts:
        out[f['type']][f[axis]] += 1
    return {t: dict(c) for t, c in out.items()}


def coverage_text(facts: list[dict]) -> str:
    lines = []
    for axis in ('tier', 'city'):
        cov = coverage(facts, axis)
        cols = sorted({k for c in cov.values() for k in c})
        lines.append(f"\ntype x {axis}\n" + f"{'type':<18}" + ''.join(f'{c:>12}' for c in cols) + f"{'total':>8}")
        for t in TYPE_KEYS:
            if t in cov:
                lines.append(f'{t:<18}' + ''.join(f'{cov[t].get(c, 0):>12}' for c in cols) + f'{sum(cov[t].values()):>8}')
        lines.append(f"{'TOTAL':<18}" + ''.join(f'{sum(c.get(k, 0) for c in cov.values()):>12}' for k in cols) + f'{len(facts):>8}')
    return '\n'.join(lines)


def _strata(facts):
    return {'by_type': dict(Counter(f['type'] for f in facts)), 'by_tier': dict(Counter(f['tier'] for f in facts)),
            'by_city': dict(Counter(f['city'] for f in facts))}


def make_doc(pop: list[dict], chosen: list[dict], n: int, seed: int) -> dict:
    facts = [{'id': f'F{i:03d}', **f} for i, f in enumerate(chosen, 1)]
    types = [{'key': k, 'label': lab, 'kpi': kpi, 'group': g, 'hint': h} for k, lab, kpi, g, h in TYPES]
    pop_leads = {f['lead_id']: f for f in pop}
    meta = {'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'run': RUN_LABEL,
            'n_leads': len({f['lead_id'] for f in chosen}), 'n_facts': len(facts), 'seed': seed, 'n_requested': n,
            'population': {**_strata(pop), 'n_leads': len(pop_leads), 'leads_by_tier': dict(Counter(f['tier'] for f in pop_leads.values())),
                           'leads_by_city': dict(Counter(f['city'] for f in pop_leads.values()))},
            'sample': {**_strata(chosen), 'type_x_tier': coverage(chosen, 'tier'), 'type_x_city': coverage(chosen, 'city')},
            'types': types}
    return {'meta': meta, 'facts': facts}


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, path)


def cmd_sample(n: int, seed: int, out: Path | None = None) -> dict:
    from .core import connect
    pop = build_population(connect())
    doc = make_doc(pop, sample_facts(pop, n, seed), n, seed)
    _write_json(out or VERIFY_DIR / 'facts.json', doc)
    m = doc['meta']
    print(f"population: {m['population']['n_leads']} leads, {len(pop)} candidate facts; sample: {m['n_facts']} facts of {m['n_leads']} leads")
    print('candidates per type:', m['population']['by_type'])
    print(coverage_text(doc['facts']))
    return doc


# ---------------------------------------------------------------- server
def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def export_csv(facts: list[dict], verdicts: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['id', 'firma', 'tier', 'city', 'type', 'shown', 'url', 'verdict', 'note', 'correct_value'])
    for f in facts:
        v = verdicts.get(f['id']) or {}
        w.writerow([f['id'], f['firma'], f['tier'], f['city'], f['type'], f['shown'],
                    (f['sources'][0]['url'] if f['sources'] else ''), v.get('verdict', ''), v.get('note', ''), v.get('correct_value', '')])
    return buf.getvalue()


def make_handler(vdir: Path):
    lock = threading.Lock()
    facts_p, verd_p = vdir / 'facts.json', vdir / 'verdicts.json'

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype='application/json; charset=utf-8'):
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode())

        def do_GET(self):
            path = self.path.split('?')[0]
            if path in ('/', '/index.html'):
                html = UI.read_bytes() if UI.exists() else b'<!doctype html><meta charset=utf-8><title>Verify</title><p>UI missing: lead_scraper/verify_ui/index.html'
                self._send(200, html, 'text/html; charset=utf-8')
            elif path == '/api/facts':
                if facts_p.exists():
                    self._send(200, facts_p.read_bytes())
                else:
                    self._json({'error': 'no facts.json; run: python -m lead_scraper.verify sample'}, 404)
            elif path == '/api/verdicts':
                self._json(_read_json(verd_p, {}))
            elif path == '/api/export.csv':
                self._send(200, export_csv(_read_json(facts_p, {}).get('facts', []), _read_json(verd_p, {})).encode('utf-8'),
                           'text/csv; charset=utf-8')
            else:
                self._json({'error': 'not found'}, 404)

        def do_POST(self):
            if self.path.split('?')[0] != '/api/verdict':
                return self._json({'error': 'not found'}, 404)
            try:
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
                assert isinstance(body, dict)
            except (ValueError, AssertionError):
                return self._json({'error': 'invalid JSON'}, 400)
            ids = {f['id'] for f in _read_json(facts_p, {}).get('facts', [])}
            fid, verdict = body.get('id'), body.get('verdict')
            if fid not in ids:
                return self._json({'error': 'unknown fact id'}, 400)
            if verdict is not None and verdict not in VERDICTS:
                return self._json({'error': f'verdict must be one of {", ".join(VERDICTS)} or null'}, 400)
            with lock:
                data = _read_json(verd_p, {})
                if verdict is None:
                    data.pop(fid, None)
                else:
                    data[fid] = {'verdict': verdict, 'note': str(body.get('note') or ''),
                                 'correct_value': str(body.get('correct_value') or ''),
                                 'ts': datetime.now(timezone.utc).isoformat(timespec='seconds')}
                _write_json(verd_p, data)
            self._json(data)
    return H


def make_server(vdir: Path = VERIFY_DIR, port: int = 8765) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(('127.0.0.1', port), make_handler(vdir))     # local only, never 0.0.0.0


def cmd_serve(port: int) -> None:
    srv = make_server(VERIFY_DIR, port)
    print(f'Verification dashboard: http://127.0.0.1:{srv.server_address[1]}  (Ctrl+C to stop)')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------- report
def accuracy(facts: list[dict], verdicts: dict, axis: str) -> dict[str, dict]:
    """Per axis value: n checked (cant_check excluded), score sum, accuracy (correct 1, partial .5, incorrect 0)."""
    acc: dict[str, dict] = defaultdict(lambda: {'n': 0, 'score': 0.0, 'cant_check': 0, 'open': 0})
    for f in facts:
        v = (verdicts.get(f['id']) or {}).get('verdict')
        a = acc[f[axis]]
        if v in SCORE:
            a['n'] += 1
            a['score'] += SCORE[v]
        elif v == 'cant_check':
            a['cant_check'] += 1
        else:
            a['open'] += 1
    for a in acc.values():
        a['accuracy'] = a['score'] / a['n'] if a['n'] else None
    return dict(acc)


def report_text(facts: list[dict], verdicts: dict) -> str:
    lines = [f'# Fact verification report {datetime.now().strftime("%Y-%m-%d %H:%M")}', '']
    allv = [(verdicts.get(f['id']) or {}).get('verdict') for f in facts]
    c = Counter(allv)
    done = sum(c[k] for k in SCORE)
    tot = sum(SCORE[k] * c[k] for k in SCORE)
    lines += [f'{len(facts)} facts: correct {c["correct"]}, partial {c["partial"]}, incorrect {c["incorrect"]}, '
              f'cant_check {c["cant_check"]}, open {c[None]}.',
              f'Overall accuracy (correct=1, partial=0.5, incorrect=0; cant_check excluded): '
              + (f'{tot / done:.0%} of {done}' if done else 'n/a'), '']
    for axis in ('type', 'tier', 'city'):
        lines += [f'## By {axis}', '', f'| {axis} | checked | accuracy | cant_check | open |', '|---|---|---|---|---|']
        acc = accuracy(facts, verdicts, axis)
        keys = [k for k in TYPE_KEYS if k in acc] if axis == 'type' else sorted(acc)
        for k in keys:
            a = acc[k]
            lines.append(f"| {k} | {a['n']} | {'n/a' if a['accuracy'] is None else format(a['accuracy'], '.0%')} | {a['cant_check']} | {a['open']} |")
        lines.append('')
    bad = [(f, verdicts[f['id']]) for f in facts if (verdicts.get(f['id']) or {}).get('verdict') in ('incorrect', 'partial')]
    if bad:
        lines += ['## Wrong or partial facts', '']
        for f, v in bad:
            lines.append(f"- {f['id']} {f['firma']} / {f['type']}: shown `{f['shown'][:80]}` -> {v['verdict']}"
                         + (f"; note: {v['note']}" if v.get('note') else '') + (f"; correct: {v['correct_value']}" if v.get('correct_value') else ''))
    return '\n'.join(lines) + '\n'


def cmd_report() -> Path:
    facts = _read_json(VERIFY_DIR / 'facts.json', {}).get('facts', [])
    text = report_text(facts, _read_json(VERIFY_DIR / 'verdicts.json', {}))
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f'verify-{datetime.now().strftime("%Y%m%d-%H%M%S")}.md'
    path.write_text(text, encoding='utf-8')
    print(text)
    print('written', path)
    return path


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog='lead_scraper.verify')
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('sample')
    s.add_argument('--n', type=int, default=100)
    s.add_argument('--seed', type=int, default=7)
    v = sub.add_parser('serve')
    v.add_argument('--port', type=int, default=8765)
    sub.add_parser('report')
    a = ap.parse_args(argv)
    if a.cmd == 'sample':
        cmd_sample(a.n, a.seed)
    elif a.cmd == 'serve':
        cmd_serve(a.port)
    else:
        cmd_report()


if __name__ == '__main__':
    main()
