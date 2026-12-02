"""monday.com CRM export: find leads that sales already has (PLAN 9, matching rules only).

Match order: website/e-mail domain, then phone, then name + postcode, then exact name. The export
stays local (data/crm/, git-ignored); only the match (monday item id + rule) is stored on the lead.

    python -m lead_scraper.crm data/crm/monday-export.xlsx --batch hamburg --sample pilot1,pilot2
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from lead_scraper import core
from lead_scraper.discovery import FREEMAIL, PLATFORMS, name_key, registrable

HEADER_ROW_MARK = 'Name'


def load_export(path: Path | str) -> list[dict]:
    """Rows of the 'leads' sheet as dicts (the header row is the one starting with 'Name')."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb['leads'] if 'leads' in wb.sheetnames else wb.worksheets[0]
    header, out = None, []
    for r in ws.iter_rows(values_only=True):
        if header is None:
            if r and r[0] == HEADER_ROW_MARK:
                header = [str(h) if h is not None else '' for h in r]
            continue
        if not r or not r[0]:
            continue
        out.append({h: v for h, v in zip(header, r)})
    return out


def _domain_of_email(e) -> str:
    e = str(e or '').strip().lower()
    if '@' not in e:
        return ''
    d = registrable(e.rsplit('@', 1)[1])
    return '' if d in FREEMAIL or d in PLATFORMS else d


def index(records: list[dict]) -> dict:
    idx = {'domain': {}, 'phone': {}, 'name_pc': {}, 'name': {}}
    for r in records:
        item = {'id': str(r.get('Item ID (auto generated)') or ''), 'name': r.get('Name'),
                'status': r.get('Status'), 'owner': r.get('Owner'), 'city': str(r.get('Stadt') or '')}
        d = _domain_of_email(r.get('E-Mail'))
        if d:
            idx['domain'].setdefault(d, item)
        p = core.phone_key(str(r.get('Telefon') or ''))
        if p:
            idx['phone'].setdefault(p, item)
        nk = name_key(r.get('Name'))
        if nk:
            idx['name'].setdefault(nk, item)
            pc = str(r.get('PLZ') or '').strip()[:5]
            if pc:
                idx['name_pc'].setdefault((nk, pc), item)
    return idx


def _same_city(a: str | None, b: str | None) -> bool:
    from lead_scraper.discovery import fold
    a, b = fold(a), fold(b)
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def match_lead(db, lead: dict, idx: dict) -> tuple[dict, str] | None:
    from lead_scraper.export import site_guess
    doms = {registrable(lead.get('website') or site_guess(db, lead['id'])), _domain_of_email(lead.get('general_email'))}
    doms |= {_domain_of_email(c['email']) for c in core.rows(db, 'SELECT email FROM contacts WHERE lead_id=?', (lead['id'],))}
    for d in doms - {''}:
        if d in idx['domain']:
            return idx['domain'][d], f'domain {d}'
    phones = {core.phone_key(lead.get('main_phone'))}
    phones |= {core.phone_key(c['phone']) for c in core.rows(db, 'SELECT phone FROM contacts WHERE lead_id=?', (lead['id'],))}
    for p in phones - {''}:
        if p in idx['phone']:
            return idx['phone'][p], 'phone'
    nk = name_key(lead.get('name'))
    pc = (lead.get('postcode') or '')[:5]
    if nk and (nk, pc) in idx['name_pc']:
        return idx['name_pc'][(nk, pc)], 'name + postcode'
    # name alone only within the same city (many firms share a family name)
    if nk and nk in idx['name'] and _same_city(idx['name'][nk]['city'], lead.get('city')):
        return idx['name'][nk], 'name + city'
    return None


def run(db, path, batch: str, samples: list[str] | None = None) -> dict:
    idx = index(load_export(path))
    sql, args = 'SELECT * FROM leads WHERE batch=?', [batch]
    if samples:
        sql += f" AND sample IN ({','.join('?' * len(samples))})"
        args += samples
    hits, n = [], 0
    for lead in core.rows(db, sql, args):
        n += 1
        m = match_lead(db, lead, idx)
        db.execute('UPDATE leads SET crm_match=? WHERE id=?',
                   (core.jdump({'monday_id': m[0]['id'], 'rule': m[1], 'status': m[0]['status']}) if m else None,
                    lead['id']))
        if m:
            hits.append({'lead': lead['id'], 'rule': m[1]})
    db.commit()
    rules: dict[str, int] = {}
    for h in hits:
        k = h['rule'].split(' ')[0]
        rules[k] = rules.get(k, 0) + 1
    return {'leads_checked': n, 'matched': len(hits), 'by_rule': rules}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.crm')
    p.add_argument('export')
    p.add_argument('--batch', default='hamburg')
    p.add_argument('--sample', help='comma-separated sample tags')
    a = p.parse_args(argv)
    print(json.dumps(run(core.connect(), a.export, a.batch, a.sample.split(',') if a.sample else None), indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
