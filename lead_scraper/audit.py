"""Audit gate: code-only checks that reproduce the 8 Dec validation findings on any batch (no model, no network).

    PYTHONPATH=. .venv/bin/python -m lead_scraper.audit --batch hamburg,koeln [--no-report]

Checks (H = hard: the run is flagged / exit code 1 when one finds anything, S = soft: reported only):
  1  H  phones in leads.main_phone / contacts.phone / office channels with a doubled +4949, '+49 0' / '(0)', a date,
        or no area code
  2a S  office-labelled phone channels whose block / page / quote says Datenschutz, authority, Notdienst or another
        business (outside the lead's own switchboard)
  2b H  the same number printed / stored for >= 3 leads with different domains that is on none of their own
        Impressum / Kontakt pages (phone_repair.shared_numbers; group switchboards are kept)
  3a H  the shown Ansprechpartner (score best contact) has an Impressum label, a bare qualification or a company
        name as role text, or a non-target department (HR, communication, IT, marketing) as decision role
  3b S  the shown Ansprechpartner is no decision maker while the lead has a decision maker
  4  S  a named person stored as staff with empty role text whose stored quote / block prints a CEO / head-like title
  6  S  Sales lead with no website and no phone / e-mail anywhere (noinfo.apply should have excluded it)
  5  S  the chosen portfolio's quote reads like a reference / threshold / Wärmenetz, or the number was flagged
        implausible (flagged ones are not scored; reported for the research queue)
Writes data/reports/audit-<batch>-<timestamp>.md and .csv."""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from lead_scraper import channels as ch
from lead_scraper import core, phone_repair, roles, score

HARD = ('1', '2b', '3a')
TITLES = {
    '1': 'Phones: +4949 / +49 0 / date / no area code',
    '2a': 'Office channels from a privacy page / authority / Notdienst / other business',
    '2b': 'Same number on >= 3 unrelated leads',
    '3a': 'Shown contact: Impressum label / qualification / company name / non-target department as role',
    '3b': 'Shown contact is no decision maker, a decision maker exists',
    '4': 'Named person with CEO / head-like title on the page stored as staff without role text',
    '6': 'No website and no phone / e-mail (should be excluded as no_information)',
    '5': 'Portfolio from a reference / threshold / sub-network quote, or flagged implausible',
}
_CEO_LIKE = re.compile(r'gesch[aä]ftsf[üu]hr|gesch[aä]ftsleit|inhaber|vorstand|prokur|\bleiter(?:in)?\b|\bleitung\b|'
                       r'managing director|\bceo\b|head of', re.I)


def _phone_defect(v: str | None, postcode: str | None) -> str:
    """'' when the stored phone is fine, else why not."""
    if not v or not v.strip():
        return ''
    if core.normalize_phone(v, postcode) != v:
        return 'doubled country code (+4949)' if re.match(r'^\+\s*0?49[\s\-]*49', re.sub(r'\(\s*0\s*\)', '', v.strip())) \
            else "trunk 0 after the country code ('+49 0')"
    if core.DATE_RX.search(v):
        return 'date, not a phone'
    if not core.sane_phone(v):
        return 'no area code / too short'
    return ''


def _issue(out: dict, check: str, lead: dict, detail: str, example: str = '') -> None:
    out['issues'][check].append({'check': check, 'lead_id': lead['id'], 'name': lead['name'], 'batch': lead['batch'],
                                 'detail': detail, 'example': example})


def _rows_of(db, sql: str, by_id, chunk: int = 400) -> list[dict]:
    """`sql` (a WHERE clause, selecting rowid AS _rid) restricted to the audited leads in SQL, in table (rowid) order
    like the whole-table scan it replaces."""
    ids = list(by_id)
    out: list[dict] = []
    for n in range(0, len(ids), chunk):
        part = ids[n:n + chunk]
        out += core.rows(db, f"{sql} AND lead_id IN ({','.join('?' * len(part))})", part)
    out.sort(key=lambda r: r['_rid'])
    for r in out:
        del r['_rid']
    return out


def run_audit(db, batch: str | None = None, lead_ids=None, out_dir: Path | str | None = None, write: bool = True,
              tag: str | None = None, index=None) -> dict:
    """index: a phone_repair.SharedIndex already current for the audited leads (a batch step that audits many towns
    builds it once); None = a fresh shared_numbers(db) scan.
    Run all checks over the non-excluded leads of the batch (comma list) or `lead_ids`. Returns
    {'counts': {check: n}, 'hard': n, 'issues': {check: [rows]}, 'summary': one line, 'report': path or None}."""
    bs = [b for b in str(batch or '').split(',') if b]
    sql = 'SELECT * FROM leads WHERE excluded IS NULL' + (f" AND batch IN ({','.join('?' * len(bs))})" if bs else '')
    leads = core.rows(db, sql + ' ORDER BY id', bs)
    if lead_ids is not None:
        keep = set(lead_ids)
        leads = [l for l in leads if l['id'] in keep]
    by_id = {l['id']: l for l in leads}
    out = {'issues': defaultdict(list), 'leads': len(leads)}

    # ---- 1. phones
    for l in leads:
        why = _phone_defect(l['main_phone'], l['postcode'])
        if why:
            _issue(out, '1', l, f'leads.main_phone: {why}', l['main_phone'])
    chan_rows = _rows_of(db, "SELECT rowid AS _rid, * FROM channels WHERE kind='phone'", by_id)
    ctc_rows = _rows_of(db, "SELECT rowid AS _rid, * FROM contacts WHERE phone IS NOT NULL AND phone!=''", by_id)
    for r in ctc_rows:
        why = _phone_defect(r['phone'], by_id[r['lead_id']]['postcode'])
        if why:
            _issue(out, '1', by_id[r['lead_id']], f"contacts.phone ({r['person']}): {why}", r['phone'])
    for r in chan_rows:
        if r['label'] == 'third_party':
            continue
        why = _phone_defect(r['value'], by_id[r['lead_id']]['postcode'])
        if why:
            _issue(out, '1', by_id[r['lead_id']], f"channel {r['label']}: {why}", r['value'])

    # ---- 2a. office channels that read like a third party
    cand_2a: list = []
    for r in chan_rows:
        if r['label'] != 'office':
            continue
        l = by_id[r['lead_id']]
        k = core.phone_key(r['value'])
        main_k = core.phone_key(l['main_phone'])
        if not k or k == main_k or (main_k and ch._near(k, [main_k])):
            continue
        quote = r['quote'] or ''
        path = (r['url'] or '').split('://', 1)[-1].split('/', 1)[-1]
        why = ''
        if ch.PRIVACY_PAGE.search(path):
            why = 'number on a privacy page'
        elif ch.EMERGENCY_PAGE.search(path):
            why = 'number on a Notdienst / Störung page'
        elif ch.THIRD_PARTY_BLOCK.search(phone_repair._block_text(db, r)):
            why = 'block names an authority / data-protection officer / chamber'
        elif ch.EMERGENCY.search(quote):
            why = 'emergency / fault-line wording in the quote'
        elif ch.LOCAL_TRADE.search(quote):
            why = 'another business named in the quote'
        if why:
            cand_2a.append((l, r, why, quote))
    scans: dict[str, dict] = {}
    for l, r, why, quote in cand_2a:       # a fresh rule scan (the live code) decides: stale rows and own numbers on a privacy page drop out
        if l['id'] not in scans:
            scans[l['id']] = {x['key']: x for x in ch.classify_scan(db, l) if x['kind'] == 'phone'}
        fresh = scans[l['id']].get(core.phone_key(r['value']))
        if fresh is None or fresh['label'] == 'third_party':
            _issue(out, '2a', l, f'office channel {r["value"]}: {why}' + (f" (fresh scan: {fresh['reason']})" if fresh else ''), quote[:160])

    # ---- 2b. shared numbers
    shared, _kept = index.shared() if index is not None else phone_repair.shared_numbers(db)
    for k, ls in shared.items():
        for l in ls:
            if l['id'] in by_id:
                _issue(out, '2b', by_id[l['id']], f'number {k} on {len(ls)} unrelated leads', ' | '.join(x['name'] for x in ls[:4]))

    # ---- 3 / 4 / 5 per lead
    contacts_of: dict[str, list[dict]] = defaultdict(list)
    for r in _rows_of(db, "SELECT rowid AS _rid, * FROM contacts WHERE COALESCE(status,'found')='found'", by_id):
        contacts_of[r['lead_id']].append(r)
    pages: dict[str, list] = {}

    def block(c) -> str:
        if not (c['page_id'] and c['block_id'] is not None):
            return ''
        if c['page_id'] not in pages:
            p = core.rows(db, 'SELECT blocks_json FROM pages WHERE id=?', (c['page_id'],))
            try:
                pages[c['page_id']] = json.loads(p[0]['blocks_json'] or '[]') if p else []
            except ValueError:
                pages[c['page_id']] = []
        return next((b.get('text') or '' for b in pages[c['page_id']] if isinstance(b, dict) and b.get('id') == c['block_id']), '')

    for l in leads:
        cs = contacts_of.get(l['id'], [])
        # 4. hidden decision makers
        for c in cs:
            if (c['person'] or '').strip() and (c['role'] or 'staff') == 'staff' and not (c['role_text'] or '').strip():
                title = None
                blk = block(c)
                try:
                    title = roles.find_title(c['person'], c['quote'] or '', [blk] if blk else [], [])
                except Exception:                                   # a changing helper must not break the audit
                    title = None
                if not title:
                    near = re.search(re.escape((c['person'] or '').split()[-1]) + r'.{0,60}', c['quote'] or '', re.S)
                    m = _CEO_LIKE.search(near.group(0)) if near else None
                    title = m.group(0) if m else None
                if title and roles_decision(title):
                    _issue(out, '4', l, f"{c['person']}: stored as staff, page prints {title!r}", (c['quote'] or '')[:160])
        if not cs and not l['research_status'] == 'deep_done':
            continue
        an = score.analyse(db, l['id'])
        bc = an.get('best_contact')
        # 3. the shown Ansprechpartner
        if bc and (bc.get('person') or '').strip():
            text = (bc.get('role_text') or '').strip()
            nrole, ntext, _ = roles.clean_role(bc['person'], bc.get('role') or 'staff', text, l['name'] or '', l['city'] or '')
            why = []
            if text and ntext != text:
                why.append(f'role text {text!r} is a label / qualification / company name')
            if nrole != (bc.get('role') or 'staff') and (bc.get('role') or 'staff') in roles.DECISION:
                why.append(f"role {bc.get('role')} -> {nrole} after the role rules")
            if text and roles.NON_TARGET.search(text) and not roles.CEO_TITLE.search(text) and not bc.get('same_as_owner'):
                why.append(f'non-target department {text!r}')
            if why:
                _issue(out, '3a', l, f"{bc['person']}: " + '; '.join(why), text)
            elif not score.is_decision(bc) and any(score.is_decision(c) for c in an.get('contacts', [])):
                _issue(out, '3b', l, f"{bc['person']} ({bc.get('role')}) shown while a decision maker exists", text)
        # 5. portfolio
        pf = an.get('portfolio')
        if pf:
            q = pf.get('quote') or ''
            around = score._around_number(q, pf['v']['number']) if isinstance(pf['v'].get('number'), (int, float)) else q[:200]
            if score.NOT_PORTFOLIO_RE.search(around) or (score.NOT_PORTFOLIO_URL_RE.search(pf.get('url') or '')
                                                          and not (score.MANAGE_RE.search(q) and score.FIRM_RE.search(q))):
                _issue(out, '5', l, f"Wohnungen {an.get('units')}: quote reads like a reference / threshold / sub-network", around[:160])
        if an.get('portfolio_flag'):
            _issue(out, '5', l, an['portfolio_flag'], 'flagged, not scored')

    # ---- 6. no way to reach the lead (the no_information guard should have caught these)
    from lead_scraper import noinfo
    probe = noinfo.find(db, [l['id'] for l in leads if l['research_status'] in ('qualify_done', 'deep_done')])
    for l in leads:
        if l['id'] in probe:
            _issue(out, '6', l, 'no website, phone or e-mail', '')

    counts = {k: len(out['issues'].get(k, [])) for k in TITLES}
    out['counts'] = counts
    out['hard'] = sum(counts[k] for k in HARD)
    out['issues'] = {k: out['issues'].get(k, []) for k in TITLES}
    out['summary'] = (f"audit {batch or 'all'}: {len(leads)} leads, hard {out['hard']} (" +
                      ', '.join(f'{k}={counts[k]}' for k in HARD) + '), soft ' +
                      ', '.join(f'{k}={counts[k]}' for k in TITLES if k not in HARD))
    out['report'] = write_report(out, batch, out_dir or core.reports_dir(db), tag) if write else None
    return out


def roles_decision(title: str) -> bool:
    return roles.role_from_title(title) in roles.DECISION


def write_report(res: dict, batch: str | None, out_dir=None, tag: str | None = None) -> str:
    d = Path(out_dir) if out_dir else core.DATA / 'reports'
    d.mkdir(parents=True, exist_ok=True)
    stem = f"audit-{core.safe_tag((tag or batch or 'all').replace(',', '+'))}-{core.now().replace(':', '').replace(' ', '_')}"
    lines = [f'# Audit {batch or "all"} ({core.now()})', '', f'Cities/batch: {(tag or batch or "all").replace(",", "+")}', '', res['summary'], '',
             '| check | kind | leads/rows | what |', '|---|---|---|---|']
    for k, t in TITLES.items():
        lines.append(f"| {k} | {'hard' if k in HARD else 'soft'} | {res['counts'][k]} | {t} |")
    for k, t in TITLES.items():
        rows_ = res['issues'][k]
        if not rows_:
            continue
        lines += ['', f'## {k} {t} ({len(rows_)})', '']
        lines += [f"- {r['lead_id']} {r['name']} ({r['batch']}): {r['detail']}" + (f" -- {r['example']}" if r['example'] else '')
                  for r in rows_[:15]]
        if len(rows_) > 15:
            lines.append(f'- ... {len(rows_) - 15} more in the csv')
    (d / f'{stem}.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    with (d / f'{stem}.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['check', 'hard', 'lead_id', 'name', 'batch', 'detail', 'example'])
        for k in TITLES:
            for r in res['issues'][k]:
                w.writerow([k, k in HARD, r['lead_id'], r['name'], r['batch'], r['detail'], r['example']])
    return str(d / f'{stem}.md')


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--batch', help='batch or comma list (default: all leads)')
    ap.add_argument('--db', default=str(core.DB_PATH))
    ap.add_argument('--no-report', action='store_true', help='print the summary only, write no files')
    a = ap.parse_args(argv)
    res = run_audit(core.connect(a.db), a.batch, write=not a.no_report)
    print(res['summary'])
    if res['report']:
        print('report:', res['report'], file=sys.stderr)
    if res['hard']:
        print(f"AUDIT FAILED: {res['hard']} hard findings", file=sys.stderr)
    return 1 if res['hard'] else 0


if __name__ == '__main__':
    sys.exit(main())
