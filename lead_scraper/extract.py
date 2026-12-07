"""Fact extraction for one lead: pages -> one Structured-Outputs call -> code checks -> DB.

PLAN 5.1 steps 3-6 (extract, check in code, non-target website check, associations), 5.2.

    extract_lead(db, lead_id, page_ids=None, pass_='qualify')     # one lead, synchronous
    extract_many(db, lead_ids, workers=4)                           # pilot default (sync, threaded calls)
    build_batch_requests(db, lead_ids) -> Path                      # Batch API input (.jsonl + .meta.json)
    ingest_batch_results(db, results_path)                          # Batch API output -> DB

Model calls run in worker threads; every DB read/write stays on the caller's thread.
"""
from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from . import core
from . import checks
from .checks import Ctx, Page, check_output
from .core import EXTRACT_MODEL, ident, jdump, log_usage, norm, now, rows
from .prompts import FIELD_GUIDE, text_format

TOKEN_BUDGET = int(os.environ.get('LS_EXTRACT_TOKENS', 20000))
CHARS_PER_TOKEN = 3.5                      # German web text, conservative
EFFORT = os.environ.get('LS_EXTRACT_EFFORT', 'low')
DEEP_EFFORT = os.environ.get('LS_DEEP_EFFORT', EFFORT)          # deep pass may reason longer
# deep pass: pages longer than this get their own call (full budget); shorter ones are bundled
DEEP_SPLIT = os.environ.get('LS_DEEP_SPLIT', '0') == '1'
LONG_PAGE_CHARS = 12000
BUNDLE_CHARS, BUNDLE_PAGES = 30000, 3
MAX_OUTPUT_TOKENS = 12000
PRIORITY = ('impressum', 'ansprechpartner', 'team', 'kontakt', 'services', 'tenant', 'pdf',
            'about', 'home', 'other')
FIRST_CAP = {k: 12000 for k in PRIORITY[:7]}      # chars per page in the first allocation round
OTHER_CAP = 4000
BATCH_DIR = core.DATA / 'batches'


# ------------------------------------------------------------------ input building
@dataclass
class Prepared:
    lead: dict
    pass_: str
    ctx: Ctx
    input_text: str
    page_ids: list[str]
    full_scope: bool                       # all pages of the lead were offered (not a subset)

    @property
    def lead_id(self) -> str:
        return self.lead['id']


def _blocks(page: dict) -> list[dict]:
    try:
        bl = json.loads(page.get('blocks_json') or '[]')
    except json.JSONDecodeError:
        return []
    return [b for b in bl if isinstance(b, dict) and b.get('id') and (b.get('text') or '').strip()]


def _prio(page: dict) -> tuple:
    kind = page.get('kind') or 'other'
    return (PRIORITY.index(kind) if kind in PRIORITY else len(PRIORITY), len(page.get('url') or ''))


def load_pages(db, lead_id: str, page_ids=None) -> list[dict]:
    pages = rows(db, 'SELECT * FROM pages WHERE lead_id=?', (lead_id,))
    if page_ids is not None:
        want = set(page_ids)
        pages = [p for p in pages if p['id'] in want]
    # kind='search' pages are full pages fetched from search-result URLs (the snippets themselves are
    # never stored), so they are valid evidence (PLAN 6 row 16).
    pages = [p for p in pages if _blocks(p)]
    return sorted(pages, key=_prio)


def _allocate(pages: list[dict], budget: int) -> list[int]:
    """Chars per page: priority kinds first (capped), then leftovers in priority order."""
    sizes = [sum(len(norm(b['text'])) + len(b['id']) + 8 for b in _blocks(p)) for p in pages]
    give = [0] * len(pages)
    left = budget
    for i, p in enumerate(pages):
        g = min(sizes[i], FIRST_CAP.get(p.get('kind'), OTHER_CAP), left)
        give[i], left = g, left - g
    # leftovers shared evenly, so one long page cannot take everything (it used to go first-come)
    while left > 0:
        want = [i for i in range(len(pages)) if sizes[i] > give[i]]
        if not want:
            break
        share = max(left // len(want), 1)
        for i in want:
            g = min(sizes[i] - give[i], share, left)
            give[i], left = give[i] + g, left - g
    return give


# ------------------------------------------------------------------ long pages: KPI sections first
# Long pages (magazine PDFs, annual reports) do not fit the budget. Instead of their first N chars,
# the model gets the page head, then each block that matches a KPI keyword plus the blocks after
# it (the section), strongest matches first, then the rest in document order. Output keeps
# document order; skipped stretches are marked "[…]".
# metering words as pages actually write them ("fernauslesbare Technik", "Fernauslesung",
# "Verbrauchsausstattung", "Umrüstung auf Funk"); 'funk' but not 'Funktion'
METER_WORDS = (r'fernaus?les|fernables|\bfunk(?!tion)|lorawan|smart.?meter|unterjährig|\buvi\b|'
               r'verbrauchsinformation|verbrauchsausstattung|wärmemengen|umrüst|nachrüst|eichfrist|gerätemiete')
BILLING_WORDS = r'heizkosten|betriebskosten|nebenkosten|hausgeld|warmwasser'
KPI_STRONG_RE = re.compile('|'.join([
    checks.METER_READING_WORDS, METER_WORDS, BILLING_WORDS,
    r'ausschreibung|messdienstleist|verwaltungssoftware|wohnungswirtschaftliche software',
    *checks.PROVIDERS, *checks.ERP_SYSTEMS]), re.I)
KPI_WEAK_RE = re.compile('|'.join([
    r'\bwohnungen\b|wohneinheiten|wohnungsbestand|verwalte|bewirtschafte|objektbetreu|bestandsbetreu|'
    r'hauswart|hausmeister|ansprechpartner|durchwahl|weg-verwaltung|wohnungseigentum|mietverwaltung|'
    r'sondereigentum|abrechnung|mitglied|verband',
    *checks.ASSOCIATIONS]), re.I)
HEAD_CHARS = 1500           # page head kept for identity / date
SECTION_AFTER = 2           # blocks kept after a matching block


def kpi_score(text: str) -> int:
    text = text.replace('\u00ad', '')                 # soft hyphens split keywords ("Be\u00adtriebskosten")
    return 3 * len(set(m.group(0).lower() for m in KPI_STRONG_RE.finditer(text))) + \
        len(set(m.group(0).lower() for m in KPI_WEAK_RE.finditer(text)))


def select_blocks(lines: list[str], room: int) -> list[int]:
    """Indices (document order) of the lines to send when they do not all fit in `room` chars."""
    lens = [len(x) + 1 for x in lines]
    if sum(lens) <= room:
        return list(range(len(lines)))
    chosen, used = set(), 0

    def take(j: int) -> bool:
        nonlocal used
        if j in chosen:
            return True
        if used + lens[j] > room:
            return False
        chosen.add(j)
        used += lens[j]
        return True

    for j in range(len(lines)):                       # head
        if used + lens[j] > HEAD_CHARS or not take(j):
            break
    scores = [kpi_score(x) for x in lines]
    for i in sorted((i for i, sc in enumerate(scores) if sc), key=lambda i: (-scores[i], i)):
        if i > 0 and lens[i - 1] < 200:               # a short line just before is usually the heading
            take(i - 1)
        for j in range(i, min(i + 1 + SECTION_AFTER, len(lines))):
            if not take(j):
                break
    for j in range(len(lines)):                        # fill in document order
        take(j)
    return sorted(chosen)


def build_input(lead: dict, pages: list[dict], refs: list[str] | None = None,
                token_budget: int = TOKEN_BUDGET) -> tuple[str, dict[str, Page]]:
    budget = int(token_budget * CHARS_PER_TOKEN) - len(FIELD_GUIDE) - 400
    give = _allocate(pages, max(budget, 2000))
    out = [f"Firma: {lead.get('name')} | Website: {lead.get('website') or '-'} | "
           f"Zentrale: {lead.get('main_phone') or '-'} | Ort: {lead.get('city') or '-'}"]
    ctx_pages: dict[str, Page] = {}
    for i, p in enumerate(pages):
        ref = refs[i] if refs else f'p{i + 1}'
        blocks = _blocks(p)
        ctx_pages[ref] = Page(ref, p['id'], p['url'], p.get('kind'), p.get('page_date'),
                              {b['id']: b['text'] for b in blocks}, [b['id'] for b in blocks],
                              date_source=p.get('page_date_source'))
        if give[i] <= 0:
            continue
        out.append(f"\n=== {ref} | {p.get('kind') or 'other'} | {p['url']}"
                   f"{' | Stand ' + p['page_date'] if p.get('page_date') else ''} ===")
        lines = [f"[{ref}:{b['id']}] {norm(b['text'])}" for b in blocks]
        if sum(len(x) + 1 for x in lines) > give[i] and give[i] >= 2 * HEAD_CHARS:
            keep, last = select_blocks(lines, give[i]), -1
            for j in keep:
                if j != last + 1:
                    out.append('[…]')
                out.append(lines[j])
                last = j
            if last != len(lines) - 1:
                out.append('[... gekürzt]')
            continue
        used = 0
        for line in lines:
            room = give[i] - used
            if len(line) > room:
                if room < 60:
                    out.append('[... gekürzt]')
                    break
                line = line[:room].rsplit(' ', 1)[0] + ' …'
            out.append(line)
            used += len(line) + 1
    return '\n'.join(out), ctx_pages


KNOWN_CONTACTS_MAX = 150
# Deep pass: only contacts relevant for the call (7 Dec 2026). Other staff (HR, cleaning, reception,
# trainees) are worth 15 Access points at most and are already recorded by the qualify pass.
DEEP_ROLES = ('building_manager', 'billing_staff', 'head_of_department', 'CEO_owner')
DEEP_CONTACT_RULE = ('\n\n=== Kontakte in diesem Durchgang ===\n'
                     'Gib in "contacts" nur building_manager, billing_staff, head_of_department und CEO_owner aus. '
                     'Keine Personen mit role staff (Personal/HR, Reinigung, Empfang, Azubis, Hausmeister usw.).')


def known_contacts_text(db, lead_id: str, pass_: str, page_ids) -> str:
    """Contacts already stored for the lead, so a deep call returns only new people or new details.
    Team pages with 80+ people otherwise fill the output budget (7 Dec 2026). Contacts this same
    call would replace (same pass, same pages) are left out, so a re-run still returns them."""
    ph = ','.join('?' * len(page_ids)) or "''"
    known = rows(db, f"SELECT person, role, phone, email FROM contacts WHERE lead_id=? AND person IS NOT NULL "
                     f"AND role IN ({','.join('?' * len(DEEP_ROLES))}) "
                     f"AND NOT (id LIKE ? AND page_id IN ({ph})) ORDER BY person",
                 (lead_id, *DEEP_ROLES, f'{pass_}:%', *page_ids))
    best: dict[str, dict] = {}
    for c in known:
        k = norm(c['person']).casefold()
        b = best.setdefault(k, {'person': c['person'], 'role': c['role'], 'phone': None, 'email': None})
        b['phone'] = b['phone'] or c['phone']
        b['email'] = b['email'] or c['email']
    if not best:
        return ''
    lines = [f"- {b['person']} | {b['role'] or '-'} | Tel {'ja' if b['phone'] else 'nein'} | "
             f"E-Mail {'ja' if b['email'] else 'nein'}" for b in list(best.values())[:KNOWN_CONTACTS_MAX]]
    return ('\n\n=== Bereits erfasste Kontakte (nicht erneut ausgeben) ===\n'
            'Gib in "contacts" nur Personen aus, die hier fehlen, oder eine hier gelistete Person, wenn die '
            'Seiten eine fehlende Durchwahl/E-Mail oder eine andere Rolle zeigen.\n' + '\n'.join(lines))


def prepare(db, lead_id: str, page_ids=None, pass_: str = 'qualify', today: date | None = None,
            refs_map: dict[str, str] | None = None) -> Prepared:
    lead = rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))
    if not lead:
        raise KeyError(f'unknown lead {lead_id}')
    if refs_map:                       # batch ingest: rebuild with the refs used at request time
        by_id = {p['id']: p for p in load_pages(db, lead_id, list(refs_map.values()))}
        pairs = [(r, by_id[pid]) for r, pid in refs_map.items() if pid in by_id]
        text, ctx_pages = build_input(lead[0], [p for _, p in pairs], [r for r, _ in pairs])
        pages = [p for _, p in pairs]
    else:
        pages = load_pages(db, lead_id, page_ids)
        text, ctx_pages = build_input(lead[0], pages)
    if pass_ == 'deep':
        text += DEEP_CONTACT_RULE
        if page_ids is not None:
            text += known_contacts_text(db, lead_id, pass_, [p['id'] for p in pages])
    ctx = Ctx(lead=lead[0], pages=ctx_pages, today=today or date.today())
    return Prepared(lead[0], pass_, ctx, text, [p['id'] for p in pages], page_ids is None)


def request_body(prep: Prepared) -> dict:
    body = {'model': EXTRACT_MODEL, 'instructions': FIELD_GUIDE, 'input': prep.input_text,
            'text': text_format(), 'max_output_tokens': MAX_OUTPUT_TOKENS, 'store': False}
    effort = DEEP_EFFORT if prep.pass_ == 'deep' else EFFORT
    if effort:
        body['reasoning'] = {'effort': effort}
    return body


# ------------------------------------------------------------------ model call
class ExtractError(RuntimeError):
    pass


def _parse_output(text: str, status: str | None, detail=None) -> dict:
    if status and status != 'completed':
        raise ExtractError(f'response {status}: {detail}')
    if not text:
        raise ExtractError('empty output (refusal?)')
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ExtractError(f'invalid JSON: {e}') from e


def call_model(client, body: dict) -> tuple[dict, object]:
    resp = core.create_response(client, **body)
    detail = getattr(resp, 'incomplete_details', None) or getattr(resp, 'error', None)
    return _parse_output(resp.output_text, getattr(resp, 'status', None), detail), resp.usage


def response_json_output(body: dict) -> tuple[dict, object]:
    """Parse a Responses API body (dict, as in Batch API results)."""
    texts = [c.get('text') or '' for o in body.get('output') or [] if o.get('type') == 'message'
             for c in o.get('content') or [] if c.get('type') == 'output_text']
    u = body.get('usage') or {}
    usage = SimpleNamespace(input_tokens=u.get('input_tokens', 0), output_tokens=u.get('output_tokens', 0))
    return _parse_output(''.join(texts), body.get('status'), body.get('incomplete_details') or body.get('error')), usage


# ------------------------------------------------------------------ writing
def _status_rank(s: str | None) -> int:
    return {'not_started': 0, 'qualify_done': 1, 'deep_done': 2}.get(s or 'not_started', 0)


def apply(db, prep: Prepared, output: dict) -> dict:
    """Run checks and write facts, contacts and lead updates. Idempotent per (lead, pass)."""
    accepted, rejected = check_output(output, prep.ctx)
    if prep.pass_ == 'deep':
        accepted = [a for a in accepted if a['type'] != 'contact' or a['role'] in DEEP_ROLES]
    lead_id, pass_, t = prep.lead_id, prep.pass_, now()
    facts = [a for a in accepted if a['type'] == 'fact']
    contacts = [a for a in accepted if a['type'] == 'contact']
    website = [a for a in accepted if a['type'] == 'website']
    caretaker = [a for a in accepted if a['type'] == 'caretaker']

    if prep.full_scope:
        db.execute('DELETE FROM facts WHERE lead_id=? AND pass=?', (lead_id, pass_))
        db.execute('DELETE FROM contacts WHERE lead_id=? AND id LIKE ?', (lead_id, f'{pass_}:%'))
    else:
        # a subset of pages (deep pass: topic pages, then search pages, then one call per long page)
        # replaces only what came from those pages; earlier calls of the same pass stay
        ph = ','.join('?' * len(prep.page_ids))
        urls = [pg.url for pg in prep.ctx.pages.values()]
        db.execute(f'DELETE FROM facts WHERE lead_id=? AND pass=? AND (page_id IN ({ph}) OR '
                   f"(page_id IS NULL AND url IN ({','.join('?' * len(urls)) or 'NULL'})))",
                   (lead_id, pass_, *prep.page_ids, *urls))
        db.execute(f'DELETE FROM contacts WHERE lead_id=? AND id LIKE ? AND page_id IN ({ph})',
                   (lead_id, f'{pass_}:%', *prep.page_ids))

    def put_fact(kpi, value, status, src, reason):
        fid = ident(lead_id, pass_, kpi, src.get('page_id'), src.get('block_id'), src.get('quote'),
                    jdump(value), status, reason)
        db.execute('INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,'
                   'quote,evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (fid, lead_id, kpi, jdump(value), status, src.get('page_id'), src.get('url'),
                    src.get('block_id'), src.get('quote'), src.get('evidence_date'),
                    src.get('historical', 0), reason, pass_, t))

    for f in facts:
        put_fact(f['kpi'], f['value'], f['status'], f, f['reason'])
    notes = []
    for c in contacts:
        cid = f"{pass_}:{ident(lead_id, c['person'], c['role'], c['mgmt_type'], c['responsibility'], c['page_id'])}"
        db.execute('INSERT OR REPLACE INTO contacts(id,lead_id,person,role,role_text,mgmt_type,responsibility,'
                   'phone,phone_type,email,same_as_owner,page_id,url,block_id,quote,status,created_at) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (cid, lead_id, c['person'], c['role'], c['role_text'], c['mgmt_type'], c['responsibility'],
                    c['phone'], c['phone_type'], c['email'], c['same_as_owner'], c['page_id'], c['url'],
                    c['block_id'], c['quote'], 'found', t))
        notes += c['notes']
        # personal-number audit: a number the model tied to the person but code dropped
        m = c['model']
        if m.get('phone') and not c['phone']:
            why = next((n for n in c['notes'] if 'phone' in n), 'phone dropped')
            put_fact(3, {'phone': m.get('phone'), 'phone_type': m.get('phone_type'), 'person': c['person']},
                     'rejected', c, why)
    for r in rejected:
        if r['type'] == 'fact':
            value = r['value'] or {k: v for k, v in (r.get('model') or {}).items()
                                   if k not in ('ref', 'quote', 'kpi') and v is not None}
            put_fact(r['kpi'] if isinstance(r['kpi'], int) else 0, value, 'rejected', r, r['reason'])
        elif r['type'] == 'contact':
            m = r.get('model') or {}
            put_fact(4, {k: m.get(k) for k in ('person', 'role', 'role_text', 'mgmt_type', 'responsibility',
                                                'phone', 'phone_type', 'email')}, 'rejected', r, r['reason'])

    # lead updates: non-target website check, caretaker role, research status
    lead = rows(db, 'SELECT excluded, exclusion_evidence, caretaker_check, research_status, broker, broker_link '
                    'FROM leads WHERE id=?', (lead_id,))[0]
    upd: dict = {'updated_at': t}
    website_broker = [w for w in website if w['verdict'] == 'broker_only']
    website = [w for w in website if w['verdict'] != 'broker_only']
    if website_broker:            # brokers are kept and flagged, always tier C (PLAN 4.3, 7 Dec 2026)
        w = website_broker[0]
        link = json.loads(lead['broker_link'] or '{}')
        link['flag_evidence'] = {'quote': w['quote'], 'url': w['url']}
        upd['broker'] = lead['broker'] or 'website'
        upd['broker_link'] = jdump(link)
    if website:
        w = website[0]
        upd['excluded'] = w['verdict']
        upd['exclusion_evidence'] = f'website_check: "{w["quote"]}" ({w["url"]})'
    elif prep.full_scope and pass_ == 'qualify' and (lead['exclusion_evidence'] or '').startswith('website_check:'):
        upd['excluded'] = upd['exclusion_evidence'] = None      # re-run no longer supports the exclusion
    if caretaker:
        upd['caretaker_check'] = caretaker[0]['role']
    elif any(r['type'] == 'caretaker' for r in rejected) and lead['caretaker_check'] is None \
            and (output.get('website_check') or {}).get('caretaker_firm'):
        upd['caretaker_check'] = 'flag'
    target = 'deep_done' if pass_ == 'deep' else 'qualify_done'
    if _status_rank(target) >= _status_rank(lead['research_status']):
        upd['research_status'] = target
    db.execute(f"UPDATE leads SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), lead_id))

    summary = {
        'lead_id': lead_id, 'pass': pass_, 'pages': len(prep.page_ids),
        'facts_found': sum(f['status'] == 'found' for f in facts),
        'facts_indirect': sum(f['status'] == 'found_indirect' for f in facts),
        'facts_historical': sum(f['historical'] for f in facts),
        'contacts': len(contacts), 'personal_numbers': sum(bool(c['phone']) for c in contacts),
        'rejected': [{'type': r['type'], 'kpi': r.get('kpi'), 'reason': r['reason']} for r in rejected],
        'contact_notes': sorted(set(notes)),
        'excluded': upd.get('excluded', lead['excluded']), 'caretaker_check': upd.get('caretaker_check'),
    }
    db.execute('INSERT OR REPLACE INTO runs(id,step,started_at,finished_at,report_json) VALUES(?,?,?,?,?)',
               (ident('extract', lead_id, pass_), f'extract_{pass_}', t, now(), jdump(summary)))
    db.commit()
    summary['accepted'], summary['rejected_items'] = accepted, rejected
    return summary


def _no_pages(db, prep: Prepared) -> dict:
    return apply(db, prep, {'facts': [], 'contacts': [], 'website_check': None})


# ------------------------------------------------------------------ public API
def extract_lead(db, lead_id: str, page_ids=None, pass_: str = 'qualify', client=None,
                 today: date | None = None, overflowed: bool = False) -> dict:
    """overflowed: the caller already got max_output_tokens for this exact request (extract_many), so
    go straight to the split / double-budget path instead of repeating the failing call."""
    prep = prepare(db, lead_id, page_ids, pass_, today)
    if not prep.page_ids:
        return _no_pages(db, prep)
    client = client or core.openai_client()
    body = request_body(prep)
    try:
        if overflowed:
            raise ExtractError('max_output_tokens')
        output, usage = call_model(client, body)
    except ExtractError as e:
        if 'max_output_tokens' not in str(e):
            raise
        # Too many facts for one answer (seen 7 Dec 2026 with the 3-round search): a deep call over
        # several pages is split in half; otherwise one retry with twice the output budget.
        if pass_ == 'deep' and len(prep.page_ids) > 1:
            half = len(prep.page_ids) // 2
            parts = [extract_lead(db, lead_id, page_ids=g, pass_=pass_, client=client, today=today)
                     for g in (prep.page_ids[:half], prep.page_ids[half:])]
            return merge_summaries(parts)
        output, usage = call_model(client, {**body, 'max_output_tokens': 2 * body['max_output_tokens']})
    log_usage(db, f'extract_{pass_}', lead_id, EXTRACT_MODEL, usage)
    return apply(db, prep, output)


def merge_summaries(parts: list[dict]) -> dict:
    """One summary for a call that was split: counts added, lists joined, the rest from the last part."""
    out = dict(parts[-1])
    for k, v in parts[0].items():
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, int):
            out[k] = sum(x.get(k) or 0 for x in parts)
        elif isinstance(v, list):
            out[k] = [i for x in parts for i in x.get(k) or []]
    out['contact_notes'] = sorted({n for x in parts for n in x.get('contact_notes') or []})
    return out


def page_groups(db, lead_id: str, page_ids) -> list[list[str]]:
    """Deep-pass call groups: each long page alone, short pages bundled (<= BUNDLE_PAGES, BUNDLE_CHARS)."""
    groups, cur, size = [], [], 0
    for p in load_pages(db, lead_id, page_ids):
        n = sum(len(norm(b['text'])) for b in _blocks(p))
        if n > LONG_PAGE_CHARS:
            groups.append([p['id']])
            continue
        if cur and (len(cur) >= BUNDLE_PAGES or size + n > BUNDLE_CHARS):
            groups.append(cur)
            cur, size = [], 0
        cur.append(p['id'])
        size += n
    if cur:
        groups.append(cur)
    return groups


def extract_lead_deep(db, lead_id: str, page_ids, client=None, today: date | None = None,
                      split: bool | None = None) -> list[dict]:
    """Deep-pass extraction of the given pages: one call, or (DEEP_SPLIT) one call per page group."""
    split = DEEP_SPLIT if split is None else split
    groups = page_groups(db, lead_id, page_ids) if split else [list(page_ids)]
    return [extract_lead(db, lead_id, page_ids=g, pass_='deep', client=client, today=today) for g in groups if g]


class Skipped(Exception):
    """A guard (budget, failure rate) stopped the step before this lead's call started."""


def _guarded_call(client, body, guard):
    if guard is not None and not guard.can_start():
        raise Skipped(guard.reason)
    try:
        out = call_model(client, body)
    except Exception as e:
        if guard is not None and not _overflow(e):     # an overflow is retried by extract_many: counted there
            guard.record(False)
        raise
    if guard is not None:
        guard.record(True)
    return out


def _overflow(e: Exception) -> bool:
    return isinstance(e, ExtractError) and 'max_output_tokens' in str(e)


def extract_many(db, lead_ids, workers: int = 4, pass_: str = 'qualify', client=None,
                 today: date | None = None, guard=None) -> list[dict]:
    """Synchronous path (pilot default): calls run in threads, DB work on this thread.
    guard (core.Guard): leads whose call has not started when it trips come back as {'skipped': reason}."""
    preps, results = [], []
    for lid in lead_ids:
        try:
            p = prepare(db, lid, None, pass_, today)
        except KeyError as e:
            results.append({'lead_id': lid, 'error': str(e)})
            continue
        if p.page_ids:
            preps.append(p)
        else:
            results.append(_no_pages(db, p))
    if not preps:
        return results
    client = client or core.openai_client()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(_guarded_call, client, request_body(p), guard): p for p in preps}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                output, usage = fut.result()
            except Skipped as e:
                results.append({'lead_id': p.lead_id, 'skipped': str(e)})
                continue
            except Exception as e:                      # one lead's failure never stops the batch
                if _overflow(e):
                    # answer too long for one call: one lead = one call here, so hand it to extract_lead's
                    # split / double-budget path (7 Dec 2026); runs on this thread (DB writes)
                    try:
                        results.append(extract_lead(db, p.lead_id, pass_=pass_, client=client, today=today,
                                                    overflowed=True))
                        ok = True
                    except Exception as e2:
                        results.append({'lead_id': p.lead_id, 'error': f'{type(e2).__name__}: {e2}'[:300]})
                        ok = False
                    if guard is not None:
                        guard.record(ok)
                    continue
                results.append({'lead_id': p.lead_id, 'error': f'{type(e).__name__}: {e}'[:300]})
                continue
            log_usage(db, f'extract_{pass_}', p.lead_id, EXTRACT_MODEL, usage)
            try:
                results.append(apply(db, p, output))
            except Exception as e:                      # a bad answer for one lead never stops the batch
                results.append({'lead_id': p.lead_id, 'error': f'{type(e).__name__}: {e}'[:300]})
    return results


def build_batch_requests(db, lead_ids, pass_: str = 'qualify', path: Path | str | None = None) -> Path:
    """Write a Batch API .jsonl (POST /v1/responses) and a .meta.json with the page refs used."""
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    path = Path(path) if path else BATCH_DIR / f"extract-{pass_}-{re.sub(r'[^0-9]', '', now())}.jsonl"
    meta = {}
    with open(path, 'w', encoding='utf-8') as fh:
        for lid in lead_ids:
            prep = prepare(db, lid, None, pass_)
            if not prep.page_ids:
                _no_pages(db, prep)
                continue
            cid = f'{lid}|{pass_}'
            meta[cid] = {'lead_id': lid, 'pass': pass_,
                         'refs': {ref: pg.id for ref, pg in prep.ctx.pages.items()}}
            fh.write(json.dumps({'custom_id': cid, 'method': 'POST', 'url': '/v1/responses',
                                 'body': request_body(prep)}, ensure_ascii=False) + '\n')
    path.with_suffix('.meta.json').write_text(json.dumps(meta, ensure_ascii=False))
    return path


def ingest_batch_results(db, results_path: Path | str, meta_path: Path | str | None = None,
                         today: date | None = None) -> list[dict]:
    """Apply a Batch API output file. meta defaults to the newest *.meta.json naming the ids."""
    results_path = Path(results_path)
    metas: dict = {}
    cands = [Path(meta_path)] if meta_path else sorted(BATCH_DIR.glob('*.meta.json')) + \
        sorted(results_path.parent.glob('*.meta.json'))
    for m in cands:
        if m.exists():
            metas.update(json.loads(m.read_text()))
    out = []
    for line in results_path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        cid = rec.get('custom_id', '')
        lead_id, _, pass_ = cid.partition('|')
        info = metas.get(cid)
        resp = rec.get('response') or {}
        if rec.get('error') or resp.get('status_code') != 200 or not info:
            out.append({'lead_id': lead_id, 'error': str(rec.get('error') or resp.get('status_code')
                                                         or 'no meta for custom_id')[:300]})
            continue
        try:
            output, usage = response_json_output(resp.get('body') or {})
        except ExtractError as e:
            out.append({'lead_id': lead_id, 'error': str(e)[:300]})
            continue
        log_usage(db, f'extract_{pass_}_batch', lead_id, (resp.get('body') or {}).get('model', EXTRACT_MODEL), usage)
        prep = prepare(db, lead_id, None, pass_ or 'qualify', today, refs_map=info['refs'])
        out.append(apply(db, prep, output))
    return out
