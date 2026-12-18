"""monday.com CRM: separate script, not a pipeline step (PLAN 9).

The pipeline researches every lead; this script compares the results with the monday export:
- match: mark leads sales already has (website/e-mail domain, phone, name + postcode, name + city),
- --merge-file: monday item next to the newly researched details, for writing back into monday,
- --filter-sales: drop companies already in monday from a sales CSV (test sheets: no double calls).
The export stays local (data/crm/, git-ignored); only the match (item id + rule) is stored on the lead.

    python -m lead_scraper.crm data/crm/monday-export.xlsx --batch hamburg --sample pilot1,pilot2
    python -m lead_scraper.crm data/crm/monday-export.xlsx --filter-sales data/exports/sales-hamburg.csv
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
                   (core.jdump({'monday_id': m[0]['id'], 'rule': m[1], 'status': m[0]['status'],
                                'owner': m[0]['owner'], 'name': m[0]['name']}) if m else None, lead['id']))
        if m:
            hits.append({'lead': lead['id'], 'rule': m[1]})
    db.commit()
    rules: dict[str, int] = {}
    for h in hits:
        k = h['rule'].split(' ')[0]
        rules[k] = rules.get(k, 0) + 1
    return {'leads_checked': n, 'matched': len(hits), 'by_rule': rules}


def filter_sales(path, sales_csv) -> tuple[list[list], list[dict]]:
    """Sales CSV rows (header first) without companies already in monday; plus what was removed.
    Matches on the row itself (Website, E-Mail, phones, Firma + PLZ / city), no database needed."""
    import csv
    import re as _re
    idx = index(load_export(path))
    with open(sales_csv, newline='', encoding='utf-8') as f:
        rows_ = list(csv.reader(f))
    head, out, removed = rows_[0], [rows_[0]], []
    col = {h: i for i, h in enumerate(head)}
    get = lambda r, k: r[col[k]] if k in col and col[k] < len(r) else ''
    for r in rows_[1:]:
        hit = None
        for d in {registrable(get(r, 'Website')), _domain_of_email(get(r, 'E-Mail'))} - {''}:
            hit = hit or (idx['domain'].get(d) and (idx['domain'][d], f'domain {d}'))
        for ph in (get(r, 'Telefon direkt'), get(r, 'Telefon Zentrale')):
            pk = core.phone_key(_re.sub(r'\(.*?\)', '', ph))
            hit = hit or (pk and pk in idx['phone'] and (idx['phone'][pk], 'phone'))
        nk = name_key(get(r, 'Firma'))
        pc = (_re.search(r'\b\d{5}\b', get(r, 'Bezirk/PLZ') or get(r, 'Adresse')) or [''])[0]
        if not hit and nk and (nk, pc) in idx['name_pc']:
            hit = (idx['name_pc'][(nk, pc)], 'name + postcode')
        if hit:
            removed.append({'Firma': get(r, 'Firma'), 'monday_id': hit[0]['id'], 'rule': hit[1]})
        else:
            out.append(r)
    return out, removed


# monday column <- new value; monday's current value is shown next to the new one
MERGE_FIELDS = [('Ansprechpartner', 'Ansprechpartner'), ('Funktion', 'Rolle'), ('Telefon', 'Telefon direkt'),
                ('Anzahl Nutzeinheiten', 'Wohnungen'), ('Aktueller Messdienstanbieter', None),
                ('Kündigungsfrist aktueller Messdienst', None)]


def merge_rows(db, path, lead_ids) -> list[list]:
    """One row per researched lead that matches a monday item: monday id + current values, then the
    newly researched details (tier, scores, KPIs, notes, sources), for writing back into monday."""
    from lead_scraper import export
    recs = {str(r.get('Item ID (auto generated)')): r for r in load_export(path)}
    hdr = export.SALES_HEADER
    col = {h: i for i, h in enumerate(hdr)}
    head = ['monday Item ID', 'monday Name', 'monday Status', 'monday Owner', 'Match']
    for mcol, _ in MERGE_FIELDS:
        head += [f'monday: {mcol}', f'neu: {mcol}']
    head += ['neu: Tier', 'neu: Fit', 'neu: Access', 'neu: Segment', 'neu: Zuständigkeit', 'neu: Ablesung',
             'neu: Abrechnung', 'neu: Gesprächsnotizen', 'neu: Fragen', 'neu: Website', 'neu: Quellen']
    out = [head]
    for lid in lead_ids:
        an = export._view(db, lid, None)
        lead = an['lead']
        if not lead.get('crm_match') or lead.get('research_status') == 'not_started':
            continue
        m = json.loads(lead['crm_match'])
        r = recs.get(m['monday_id'], {})
        if not lead.get('website'):
            an['lead'] = lead = {**lead, 'website': export.site_guess(db, lid)}
        row = export.sales_row(an)
        kv = lambda k: export.kpi_cell(an, k)[0]
        new = {'Aktueller Messdienstanbieter': kv(6), 'Kündigungsfrist aktueller Messdienst': kv(7)}
        line = [m['monday_id'], r.get('Name') or m.get('name'), r.get('Status'), r.get('Owner'), m['rule']]
        for mcol, scol in MERGE_FIELDS:
            line += [r.get(mcol) if r.get(mcol) is not None else '', row[col[scol]] if scol else new[mcol]]
        line += [row[col['Tier']], row[col['Fit']], row[col['Access']], row[col['Segment']], row[col['Zuständigkeit']],
                 kv(5), kv(8), row[col['Gesprächsnotizen']], row[col['Fragen']], row[col['Website']], row[col['Quellen']]]
        out.append(line)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.crm')
    p.add_argument('export')
    p.add_argument('--batch', default='hamburg')
    p.add_argument('--sample', help='comma-separated sample tags')
    p.add_argument('--filter-sales', metavar='CSV',
                   help='write <CSV stem>-ohne-monday.csv without companies already in monday')
    p.add_argument('--merge-file', action='store_true',
                   help='also write data/exports/monday-merge-<batch>.csv (monday items + new details)')
    a = p.parse_args(argv)
    if a.filter_sales:
        import csv
        kept, removed = filter_sales(a.export, a.filter_sales)
        out = Path(a.filter_sales).with_name(Path(a.filter_sales).stem + '-ohne-monday.csv')
        with out.open('w', newline='', encoding='utf-8') as f:
            csv.writer(f).writerows(kept)
        print(json.dumps({'kept': len(kept) - 1, 'removed': len(removed),
                          'by_rule': dict(__import__('collections').Counter(x['rule'].split(' ')[0] for x in removed)),
                          'file': str(out)}, indent=2))
        return 0
    db = core.connect()
    samples = a.sample.split(',') if a.sample else None
    print(json.dumps(run(db, a.export, a.batch, samples), indent=2))
    if a.merge_file:
        import csv
        sql, args = 'SELECT id FROM leads WHERE batch=? AND crm_match IS NOT NULL AND excluded IS NULL', [a.batch]
        if samples:
            sql += f" AND sample IN ({','.join('?' * len(samples))})"
            args += samples
        out = core.DATA / 'exports' / f'monday-merge-{core.safe_tag(a.batch)}.csv'
        out.parent.mkdir(parents=True, exist_ok=True)
        rows_ = merge_rows(db, a.export, [r['id'] for r in core.rows(db, sql, args)])
        with out.open('w', newline='', encoding='utf-8') as f:
            csv.writer(f).writerows(rows_)
        print(f'merge file: {out} ({len(rows_) - 1} rows)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
