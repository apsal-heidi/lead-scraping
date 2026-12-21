"""Sheet views as CSV (PLAN 5.3) and the sales-test lead pick (PLAN M3b).

- sales view: only what a salesperson needs, German headers, plus empty feedback columns.
- full view: every Leads column (scores, per-type contacts, base fields, KPI value/status/link),
  plus the Contacts and Evidence tabs.
SQLite is the master copy; these rows are rebuilt from it with no network or model calls.
"""
from __future__ import annotations

import csv
import json
import re
from datetime import date
from pathlib import Path

from .core import DATA, KPI_NAMES, SEGMENTS, domain, norm, phone_key, rows, safe_tag
from .roles import clean_role
from .score import (ROLE_LABEL, _closeness, hierarchy_key, is_decision, TIER_ORDER, TYPE_LABEL, _personal_phone, is_in_house, analyse, context_source, fact_date,
                    fmt_int, fmt_month, score_lead, units_text)

EXPORTS = DATA / 'exports'

SALES_HEADER = [
    # first view: who and where, then the people (one per line, line i of each column is person i), then the central
    # numbers; the monday column (after Rechtsform) and 'Alle Kontakte' (after Weitere Kontakte) are inserted by state_tables
    'Tier', 'Firma', 'Rechtsform', 'Adresse',
    'Ansprechpartner', 'Rolle', 'Telefon direkt', 'E-Mail direkt', 'E-Mail (geraten)', 'LinkedIn',
    'Telefon Zentrale', 'E-Mail Zentrale',
    'Website', 'Segment', 'Wohnungen', 'Ablesung', 'Abrechnung', 'Messdienst', 'Vertragsende', 'Software', 'Digital',
    'Verwaltungsart', 'Zuständigkeit', 'Weitere Städte', 'Weitere Kontakte',
    'Muttergesellschaft / Gruppe', 'Ereignisse', 'Verband', 'Fit', 'Access', 'Quellen',
    'Gesprächsnotizen', 'Fragen',
    # feedback, filled in by sales
    'Angerufen am', 'Richtige Person erreicht? (ja/nein)', 'Lead wie beschrieben? (ja/nein)',
    'Demo gebucht? (ja/nein)', 'Notizen',
]
FEEDBACK_COLS = 5
SALES_RANKS = 5        # people listed (one per line) in the Sales contact columns; Weitere Kontakte = the named people not listed
NO_VALUE = '–'         # line of a person without a value in a column (keeps the lines aligned)
OWNERSHIP_DE = {'independent': 'Unabhängig', 'group': 'Gruppe', 'vc_pe_owned': 'VC/PE-Eigentümer'}
EVENT_DE = {'takeover': 'Übernahme', 'merger': 'Fusion', 'shareholder_change': 'Gesellschafterwechsel',
            'new_managing_director': 'Neuer GF', 'renaming': 'Umfirmierung', 'seat_change': 'Sitzverlegung',
            'other': 'Rechtliche Änderung'}
METER_DE = {'not_remote_readable': 'vor Ort', 'remote_readable': 'fernablesbar',
            'retrofit_planned': 'Umrüstung geplant'}
METER_RANK = ('not_remote_readable', 'retrofit_planned', 'remote_readable')     # as the Fit points rank them
BILLING_DE = {'external_provider': 'extern', 'in_house': 'intern', 'mixed': 'gemischt'}
SEGMENT_DE = {'WEG': 'WEG', 'rental': 'Miete', 'own_stock': 'Eigenbestand'}
SOURCE_KPI_ORDER = (5, 7, 8, 11, 1, 6, 9, 10, 2)

TYPE_COLS = [(t, TYPE_LABEL[t]) for t in SEGMENTS]
# context KPIs 12-15 and flags (PLAN 5.3, 7 Dec 2026): fields only, 0 Fit points
CONTEXT_COLS = ['Telefon Zentrale', 'Telefon Zentrale Quelle', 'E-Mail Zentrale', 'E-Mail Zentrale Quelle',
                'Forced tier', 'Broker relation', 'Digital', 'Cities active', 'Owner', 'Legal history',
                'E-Mail (geraten)']
BASE_COLS = ['lead_id', 'name', 'legal_form', 'street', 'postcode', 'city', 'state', 'website',
             'main_phone', 'general_email', 'source_ids', 'discovery_sources', 'cluster_id', 'wave',
             'batch', 'last_researched']
FULL_HEADER = (
    ['Tier', 'Fit', 'Fit breakdown', 'Access']
    + [h for _, lab in TYPE_COLS for h in (f'Contact {lab}', f'Access {lab}', f'Access label {lab}')]
    + ['Building manager found', 'Call notes', 'Research gaps', 'Research status', 'Checked',
       'caretaker_check']
    + CONTEXT_COLS
    + BASE_COLS
    + [h for k in range(1, 12) for h in (f'{k} {KPI_NAMES[k]}', f'{k} status', f'{k} evidence')]
)
CONTACTS_HEADER = ['lead_id', 'management type', 'person', 'role', 'role text', 'responsibility',
                   'personal number', 'phone type', 'Access', 'E-Mail (geraten)', 'LinkedIn', 'evidence link',
                   'E-Mail direkt']
EVIDENCE_HEADER = ['lead_id', 'KPI', 'value', 'status', 'quote', 'url', 'date read', 'historical']


# ---------------------------------------------------------------- shared per-lead view
def _leads(db, batch: str | None, lead_ids=None) -> list[dict]:
    sql, args = 'SELECT * FROM leads WHERE excluded IS NULL', []
    if batch is not None:
        bs = [b for b in str(batch).split(',') if b]     # one batch or a comma list
        sql += f" AND batch IN ({','.join('?' * len(bs))})"
        args.extend(bs)
    out = rows(db, sql + ' ORDER BY id', args)
    if lead_ids is not None:
        keep = set(lead_ids)
        out = [r for r in out if r['id'] in keep]
    return out


def _view(db, lead_id: str, today: date | None) -> dict:
    """analyse() plus the stored scores row (scored now if missing)."""
    sc = rows(db, 'SELECT * FROM scores WHERE lead_id = ?', (lead_id,))
    if not sc or sc[0].get('tier') is None:
        score_lead(db, lead_id, today)
        sc = rows(db, 'SELECT * FROM scores WHERE lead_id = ?', (lead_id,))
    an = analyse(db, lead_id, today)
    an['score'] = sc[0]
    an['channels'] = rows(db, 'SELECT c.*, p.kind AS page_kind FROM channels c LEFT JOIN pages p ON p.id=c.page_id '
                          "WHERE c.lead_id=? AND c.status='confirmed' ORDER BY c.url, c.id", (lead_id,))
    return an


def _sort_key(an: dict):
    s, units = an['score'], an['units']
    return (TIER_ORDER.get(s['tier'], 9), -(s['fit'] or 0), -(s['access'] or 0),
            (0, -units) if units is not None else (1, 0), an['lead']['name'] or '', an['lead']['id'])


def _source_urls(an: dict, limit: int = 3) -> list[str]:
    urls: list[str] = []
    cands = [an['scored'].get(k) for k in SOURCE_KPI_ORDER]
    for k in SOURCE_KPI_ORDER:
        cands += sorted(an['valid'].get(k, []), key=fact_date, reverse=True)
    cands.append(an['best_contact'])
    for f in cands:
        u = norm((f or {}).get('url'))
        if u and u not in urls:
            urls.append(u)
    return urls[:limit]


def _role_text(c: dict) -> str:
    """Designation as shown: Impressum labels, bare qualifications and company names are cleaned away."""
    role, text, _ = clean_role(c.get('person') or '', c.get('role') or 'staff', c.get('role_text'))
    return text or ROLE_LABEL.get(role if c.get('role') else '', 'Mitarbeiter')


# ---------------------------------------------------------------- sales view
def _office_phones(lead: dict, c: dict | None) -> str:
    """Main line, plus a number printed next to the contact that is not confirmed as personal."""
    main = lead.get('main_phone') or ''
    if c and phone_key(c.get('phone')) and not _personal_phone(c, lead) \
            and phone_key(c.get('phone')) != phone_key(main):
        extra = f"{norm(c['phone'])} (bei {norm(c.get('person'))} angegeben)"
        return f'{main}\n{extra}' if main else extra
    return main


MAX_OFFICE_PHONES, MAX_OFFICE_EMAILS = 3, 2
GENERIC_MAIL = re.compile(r'^(?:info|kontakt|contact|office|mail|post|zentrale|empfang|verwaltung|hausverwaltung)\d*$')


def office_values(an: dict, kind: str, main: str = '', cap: int | None = None) -> list[dict]:
    """The office channels shown besides the lead's own main value (which always comes first): at most cap-1
    (3 phones / 2 e-mails in all). Ranked: Impressum/Kontakt/home pages, then the main number's switchboard
    root (phones) or a role address (e-mails), then how many blocks show it. An extension of another shown
    number (same digits plus up to 4 more) is dropped in favour of the base number."""
    cap = cap or (MAX_OFFICE_PHONES if kind == 'phone' else MAX_OFFICE_EMAILS)
    keyf = (lambda v: phone_key(v)) if kind == 'phone' else (lambda v: (v or '').lower())
    main_k = keyf(main)
    root = main_k[:max(6, len(main_k) - 3)] if kind == 'phone' and main_k else ''
    cands = {}
    for c in an.get('channels') or []:
        if c['kind'] != kind or c['label'] != 'office':
            continue
        k = keyf(c['value'])
        if k and k != main_k and (k not in cands or c.get('seen', 1) > cands[k].get('seen', 1)):
            cands[k] = c
    if kind == 'phone':
        bases = set(cands) | ({main_k} if main_k else set())
        cands = {k: c for k, c in cands.items()
                 if not any(b != k and k.startswith(b) and len(k) - len(b) <= 4 for b in bases)}

    def rank(item):
        k, c = item
        top = (c.get('page_kind') or '') in ('impressum', 'kontakt', 'home')
        near = bool(root and k.startswith(root)) if kind == 'phone' else bool(GENERIC_MAIL.match(k.split('@')[0]))
        return (not top, not near, -(c.get('seen') or 1), c.get('url') or '', k)
    ranked = [c for _, c in sorted(cands.items(), key=rank)]
    return ranked[:max(0, cap - (1 if main_k else 0))]


MAX_OTHER_CONTACTS = 3


def ranked_contacts(an: dict) -> list[dict]:
    """Named people of the lead, one row per person, most senior first (score.hierarchy_key: owner / GF / board titles,
    other CEO_owner, head of department, building manager, billing, other staff, caretakers; then Access)."""
    acc = an.get('contact_access') or {}
    seen, out = set(), []
    for c in sorted((c for c in an.get('contacts') or [] if norm(c.get('person'))), key=lambda c: hierarchy_key(c, acc)):
        k = norm(c['person']).lower()
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def has_direct(an: dict, c: dict) -> bool:
    """A personal phone (mobile / Durchwahl) or a published personal e-mail. Guesses, LinkedIn and central numbers never count."""
    return bool(_personal_phone(c, an['lead']) or _direct_email(an, c))


def listed_contacts(an: dict) -> list[dict]:
    """People of the Ansprechpartner block (max SALES_RANKS): named decision makers first, by hierarchy. Staff (everyone
    else with a name) follow only when NO decision maker has a direct contact, and only those with a direct contact."""
    ranked = ranked_contacts(an)
    dms = [c for c in ranked if is_decision(c)]
    if any(has_direct(an, c) for c in dms):
        return dms[:SALES_RANKS]
    staff = [c for c in ranked if not is_decision(c) and has_direct(an, c)]
    return (dms + staff)[:SALES_RANKS]


def other_contacts_list(an: dict, k: int = MAX_OTHER_CONTACTS) -> list[dict]:
    """The contacts shown in Weitere Kontakte: up to k named people not listed under Ansprechpartner, by hierarchy."""
    shown = {c['id'] for c in listed_contacts(an)}
    return [c for c in ranked_contacts(an) if c['id'] not in shown][:k]


def other_contacts(an: dict, k: int = MAX_OTHER_CONTACTS) -> str:
    """Up to k more named contacts after the ranked three, most senior first, one per line:
    'Name – designation (as on the page) – area – number'. A number printed next to the person but not
    confirmed as personal is shown with '(bei Name angegeben)', as in Telefon Zentrale."""
    lines = []
    for c in other_contacts_list(an, k):
        parts = [norm(c['person']), _role_text(c)]
        resp = norm(c.get('responsibility'))
        if resp:
            parts.append(resp)
        if _personal_phone(c, an['lead']):
            parts.append(norm(c['phone']))
        elif phone_key(c.get('phone')) and phone_key(c.get('phone')) != phone_key(an['lead'].get('main_phone')):
            parts.append(f"{norm(c['phone'])} (bei Name angegeben)")     # not confirmed as personal line
        if c.get('linkedin'):
            parts.append(linkedin_text(c))                                # senior contacts only (step 8b)
        lines.append(' – '.join(parts))
    return '\n'.join(lines)


UNSURE_LABEL = ' (unsicher)'


def linkedin_text(c: dict) -> str:
    """LinkedIn cell text of a contact: '<url>' or '<url> (unsicher)' (link from indirect evidence, below 80% sure).
    URL first, then the label, so a line is split into link and plain text at the first space."""
    v = c.get('linkedin') or ''
    return v + UNSURE_LABEL if v.startswith('http') and c.get('linkedin_unsure') else v


def _zentrale_lines(lead: dict, c: dict | None, an: dict) -> list[str]:
    base = [x for x in _office_phones(lead, c).split('\n') if x]
    others = [x['value'] for x in office_values(an, 'phone', lead.get('main_phone') or '')]
    return (base + others)[:MAX_OFFICE_PHONES]


def _direct_email(an: dict, c: dict) -> str:
    """Published personal e-mail(s) of a contact ('a@b.de (direkt)'), never a guess. Shared by Contacts CSV and sales view."""
    return '; '.join(f"{x['value']} (direkt)" for x in an.get('channels') or []
                     if x['kind'] == 'email' and x['label'] == 'direct' and x['contact_id'] == c['id'])


def _cities_text(an: dict) -> str:
    cities = list(dict.fromkeys((an.get('context') or {}).get('other_cities') or []))
    return f"{len(cities)}: {', '.join(cities)}" if cities else ''


def _bezirk_text(an: dict) -> str:
    lead = an['lead']                     # always the discovery address; the Impressum seat only feeds Weitere Städte / Muttergesellschaft
    return ' '.join(x for x in (norm(lead.get('postcode')), norm(lead.get('city'))) if x)


def _owner_text(an: dict) -> str:
    f = (an.get('context') or {}).get('owner')
    if not f:
        return ''
    v = f['v']
    label = OWNERSHIP_DE.get(v.get('ownership'), v.get('ownership') or '')
    return f"{label}: {v.get('owner') or ''} ({context_source(f)})"


def _parent_text(an: dict) -> str:
    """One cell for parent and owner: the other legal entity named in the Impressum ("Name, City"), plus the
    KPI 14 owner ("Gruppe: X (Quelle)") when it names a different company; else the owner alone."""
    cx = an.get('context') or {}
    owner = _owner_text(an)
    if not cx.get('parent'):
        return owner
    name = norm(cx['parent'].get('name'))
    parent = ', '.join(x for x in (name, norm(cx['parent'].get('city'))) if x)
    f = cx.get('owner')
    oname = norm(f['v'].get('owner')) if f else ''
    fold = lambda x: re.sub(r'[^a-z0-9]', '', x.casefold())
    same = oname and (fold(oname) in fold(name) or fold(name) in fold(oname))
    return parent + (f'\n{owner}' if owner and not same else '')


def _events_text(an: dict) -> str:
    out, seen = [], set()
    for f in (an.get('context') or {}).get('events') or []:
        v = f['v']
        key = (v.get('event'), norm(v.get('date'))[:4])     # same type in the same year is one event
        if key in seen:
            continue
        seen.add(key)
        if len(out) >= 3:
            break
        label = EVENT_DE.get(v.get('event'), 'Rechtliche Änderung')
        out.append(f"{label} {fmt_month(v.get('date'))} ({context_source(f)})".replace('  ', ' '))
    return '\n'.join(out)


def _association_text(an: dict) -> str:
    return '; '.join(dict.fromkeys(norm(f['v'].get('association')) for f in an['valid'].get(10, [])
                                   if norm(f['v'].get('association'))))


def _latest(facts: list[dict]):
    return max(facts, key=lambda f: (fact_date(f), f['id']), default=None)


def kpi_cells(an: dict) -> list[str]:
    """Filterable KPI columns: one short value each, from valid current facts only (historical -> empty)."""
    valid = an['valid']
    setups = {f['v'].get('setup') for f in valid.get(5, [])} & set(METER_RANK)
    meter = METER_DE[next(x for x in METER_RANK if x in setups)] if setups else ''
    bills = {f['v'].get('billing') for f in valid.get(8, [])} & set(BILLING_DE)
    billing = BILLING_DE['mixed' if len(bills) > 1 else next(iter(bills))] if bills else ''
    ext = [f for f in valid.get(6, []) if norm(f['v'].get('provider')) and not is_in_house(f['v']['provider'])]
    if not ext:
        ext = [f for f in valid.get(8, []) if f['v'].get('billing') == 'external_provider'
               and norm(f['v'].get('provider')) and not is_in_house(f['v']['provider'])]
    f = _latest(ext)
    provider = norm(f['v']['provider']) if f else ''
    best = max(valid.get(7, []), key=lambda f: (f['_contract'][0], fact_date(f)), default=None)
    end = ''
    if best:
        v = best['v']
        end = ('Wechsel angekündigt' if v.get('signal') == 'switch_intent'
               else fmt_month(v.get('date')) if v.get('signal') == 'end_date' else 'Ausschreibung')
    f = _latest([f for f in valid.get(11, []) if norm(f['v'].get('erp'))])
    return [meter, billing, provider, end, norm(f['v']['erp']) if f else '']


def contact_cells(an: dict, ranked: list[dict]) -> dict:
    """The 8 Sales cells of the listed people ({column: text}; one line per person, line i = person i in every column):
    Ansprechpartner, Rolle, Verwaltungsart, Zuständigkeit, Telefon direkt, E-Mail direkt (published personal address
    only), E-Mail (geraten) (the only place a guess appears), LinkedIn. A person without a value gets '–'; a column
    where nobody has a value stays empty."""
    def vart(c):
        t = c.get('mgmt_type')
        return TYPE_LABEL.get(t, t) if t else 'alle'
    cols = {'Ansprechpartner': [norm(c.get('person')) for c in ranked],
            'Rolle': [_role_text(c) for c in ranked],
            'Verwaltungsart': [vart(c) for c in ranked],
            'Zuständigkeit': [norm(c.get('responsibility')) for c in ranked],
            'Telefon direkt': [norm(c.get('phone')) if _personal_phone(c, an['lead']) else '' for c in ranked],
            'E-Mail direkt': [_direct_email(an, c) for c in ranked],          # published personal e-mail only, never a guess
            'E-Mail (geraten)': [email_guess_text(c.get('email_guess')) for c in ranked],   # always labelled as a guess
            'LinkedIn': [linkedin_text(c) for c in ranked]}
    return {h: '\n'.join(v or NO_VALUE for v in col) if any(col) else '' for h, col in cols.items()}


LEGAL_FORM_RX = re.compile(
    r'(?<![\w.])(?:gGmbH|GmbH\s*&\s*Co\.?\s*KG|GmbH|UG\s*\(haftungsbeschr[äa]nkt\)|mbH|AG|KG|OHG|GbR|eG|e\.\s?V\.|eV|SE|Stiftung|KöR|AöR)(?![\w])')


def legal_form_text(name: str | None) -> str:
    """Legal form literally present in the firm name (several joined with ' / ' in order); empty otherwise. Never inferred."""
    out = [re.sub(r'\s+', ' ', m.group(0)) for m in LEGAL_FORM_RX.finditer(name or '')]
    return ' / '.join(dict.fromkeys(out))


def digital_text(an: dict, k: int = 3) -> str:
    """'ja: Mieter-App, ...' from the digital signals (KPI 12; tools and processes before wording), empty when none."""
    dig = (an.get('context') or {}).get('digital_all') or []
    order = {'tool': 0, 'process': 1}
    dig = sorted(dig, key=lambda f: order.get((f.get('v') or {}).get('kind'), 2))
    terms = list(dict.fromkeys(norm(f['v'].get('term')) for f in dig if norm(f['v'].get('term'))))
    return 'ja: ' + ', '.join(terms[:k]) if terms else ''


def address_text(an: dict) -> str:
    """'<Straße>, <PLZ> <Ort>' of the discovery address; no street -> '<PLZ> <Ort>'."""
    lead = an['lead']
    place = ' '.join(x for x in (norm(lead.get('postcode')), norm(lead.get('city'))) if x)
    return ', '.join(x for x in (norm(lead.get('street')), place) if x)


def sales_row(an: dict) -> list:
    lead, s = an['lead'], an['score']
    ranked = listed_contacts(an)
    c = (ranked_contacts(an) or [None])[0]
    gaps = (s.get('research_gaps') or '').removeprefix('Fragen: ')
    meter, billing, provider, end, erp = kpi_cells(an)
    v = {
        'Tier': s['tier'], 'Firma': lead['name'], 'Rechtsform': legal_form_text(lead['name']), 'Adresse': address_text(an),
        **contact_cells(an, ranked),
        'Telefon Zentrale': '\n'.join(_zentrale_lines(lead, c, an)),
        'E-Mail Zentrale': '\n'.join([x for x in [lead.get('general_email') or ''] if x]
                                     + [x['value'] for x in office_values(an, 'email', lead.get('general_email') or '')]),
        'Website': lead.get('website') or '',
        'Segment': ', '.join(SEGMENT_DE[x] for x in an['segments']),
        'Wohnungen': units_text(an['portfolio']['v']) if an['portfolio'] else '',
        'Ablesung': meter, 'Abrechnung': billing, 'Messdienst': provider, 'Vertragsende': end, 'Software': erp,
        'Digital': digital_text(an),
        'Weitere Städte': _cities_text(an), 'Weitere Kontakte': other_contacts(an),
        'Gesprächsnotizen': '\n'.join(l for l in (s.get('call_notes') or '').splitlines() if not l.lstrip('• ').startswith('Fragen:')),
        'Fragen': gaps, 'Muttergesellschaft / Gruppe': _parent_text(an), 'Ereignisse': _events_text(an),
        'Verband': _association_text(an), 'Fit': s['fit'], 'Access': s['access'],
        'Quellen': '\n'.join(_source_urls(an)),
    }
    return [v.get(h, '') for h in SALES_HEADER]


def site_guess(db, lead_id: str) -> str:
    """Website for a lead without one: the most common non-directory host among its fetched pages."""
    from collections import Counter
    from .search import DIRECTORY_HOSTS
    hosts = Counter()
    for r in rows(db, 'SELECT url FROM pages WHERE lead_id=?', (lead_id,)):
        h = domain(r['url'])
        if h and not any(d in h for d in DIRECTORY_HOSTS):
            hosts[h] += 1
    return f'https://{hosts.most_common(1)[0][0]}' if hosts else ''


def sales_rows(db, batch: str | None = None, lead_ids=None, today: date | None = None) -> list[list]:
    views = sorted((_view(db, r['id'], today) for r in _leads(db, batch, lead_ids)), key=_sort_key)
    return sales_from_views(db, views)


def sales_from_views(db, views: list[dict]) -> list[list]:
    for an in views:
        if not an['lead'].get('website'):
            an['lead'] = {**an['lead'], 'website': site_guess(db, an['lead']['id'])}
    return [list(SALES_HEADER)] + [sales_row(an) for an in views]


# ---------------------------------------------------------------- full view
def kpi_cell(an: dict, kpi: int) -> tuple[str, str, str]:
    """(value text, status, evidence link) for one KPI on the Leads tab."""
    status = an['status'][kpi]
    if kpi in (3, 4):
        c = an['best_contact']
        if not c:
            return '', status, ''
        if kpi == 3:
            if not _personal_phone(c, an['lead']):
                return '', status, ''
            return f"{norm(c['phone'])} ({c.get('phone_type') or 'other'})", status, c.get('url') or ''
        parts = [norm(c.get('person')), c.get('role') or '', norm(c.get('role_text')),
                 c.get('mgmt_type') or 'all', norm(c.get('responsibility'))]
        return ' | '.join(p for p in parts if p), status, c.get('url') or ''
    facts = an['valid'].get(kpi) or []
    suffix = ''
    if not facts and status == 'found_indirect':
        facts = [f for f in an['by_kpi'].get(kpi, []) if f['status'] == 'found_indirect' and not f.get('historical')]
        suffix = ' (indirect)'
    if not facts:
        return '', status, ''
    if kpi == 1:
        # chosen company-wide number, else a region/group number (shown with its scope); references, thresholds
        # and implausible numbers are not shown (PLAN 2.4)
        shown = [an['portfolio']] if an['portfolio'] else sorted(an.get('portfolio_other') or [], key=fact_date, reverse=True)
        if not shown:
            return '', 'not_published', ''
        facts = shown[:1]
    main = an['scored'].get(kpi) or sorted(facts, key=fact_date, reverse=True)[0]
    seen, vals = set(), []
    for f in [main] + [x for x in facts if x is not main]:
        t = fact_value_text(kpi, f['v'])
        if t and t not in seen:
            seen.add(t)
            vals.append(t)
    return '; '.join(vals) + suffix, status, main.get('url') or ''


def fact_value_text(kpi: int, v: dict) -> str:
    if kpi == 1:
        n = units_text(v)
        extra = ', '.join(x for x in (v.get('scope'), v.get('unit_type'), v.get('geography')) if x)
        return f'{n} ({extra})' if extra and n else n
    if kpi == 2:
        return v.get('segment') or ''
    if kpi == 5:
        g = v.get('building_group')
        return (v.get('setup') or '') + (f' ({g})' if g else '')
    if kpi == 6:
        return v.get('provider') or ''
    if kpi == 7:
        return ' '.join(str(x) for x in (v.get('signal'), v.get('date'), f"({v['provider']})" if v.get('provider') else None) if x)
    if kpi == 8:
        return (v.get('billing') or '') + (f" ({v['provider']})" if v.get('provider') else '')
    if kpi == 9:
        themes = ', '.join(v.get('themes') or [])
        return f"{v.get('metering_reviews', 0)}/{v.get('reviews_read', 0)} metering" + (f'; {themes}' if themes else '')
    if kpi == 10:
        return v.get('association') or ''
    if kpi == 11:
        return v.get('erp') or ''
    src = f" [{v['source_type']}{', ' + v['publisher'] if v.get('publisher') else ''}]" \
        if v.get('source_type') not in (None, 'own_site') else ''
    if kpi == 12:
        return f"{v.get('kind')}: {v.get('term') or ''}{src}"
    if kpi == 13:
        return f"{v.get('city') or ''}{src}"
    if kpi == 14:
        return f"{v.get('ownership')}: {v.get('owner') or ''}{src}"
    if kpi == 15:
        return f"{v.get('event')} {v.get('date') or ''}{src}".strip()
    return json.dumps(v, ensure_ascii=False)


def email_guess_text(raw) -> str:
    """'max.muster@hv.de (geraten)' (2+ examples) or '... (geraten, 1 Beispiel)'; no example for umlaut / ss / hyphen on the
    domain: global rule, appended '..., Umlaut-Regel' / 'ß-Regel' / 'Bindestrich-Regel [unsicher; Alternative: x]'; older rows: '(geraten, hoch; Muster: x)'.
    Always labelled as a guess (5.1 step 8b); only ever shown in the E-Mail (geraten) cells."""
    try:
        g = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        g = None
    if not g:
        return ''
    if g.get('confidence') in ('single', 'multi', 'fallback'):    # 15 Dec 2026: 1 example vs 2 or more; fallback = no example
        tags = (['1 Beispiel'] if g['confidence'] == 'single' else ['unsicher', 'kein Beispiel'] if g['confidence'] == 'fallback' else [])
        rules = [{'umlaut': 'Umlaut-Regel', 'sz': 'ß-Regel', 'hyphen': 'Bindestrich-Regel'}.get(x, x)
                 for x in g.get('rule_classes') or []]
        if rules and g.get('unsure') and g['confidence'] != 'fallback':
            rules[-1 if 'Bindestrich-Regel' not in rules else rules.index('Bindestrich-Regel')] += ' unsicher'
        label = ', '.join(['geraten'] + tags + rules)
        alt = f"; Alternative: {g['alt_address']}" if g.get('alt_address') else ''
        return f"{g['address']} ({label}{alt})"
    conf = {'high': 'hoch', 'low': 'niedrig'}.get(g.get('confidence'), g.get('confidence') or '')
    return f"{g['address']} (geraten, {conf}; Muster: {g.get('pattern')})"


def context_cells(an: dict) -> list:
    cx, link = an.get('context') or {}, (an.get('context') or {}).get('broker_link') or {}
    broker = ''
    if cx.get('broker'):
        sis = link.get('sister') or {}
        broker = cx.get('broker_relation') or 'broker'
        if (cx.get('broker_state') or 'suspect') == 'suspect':       # flag without clear proof (21 Dec 2026)
            broker = ('kein Verwalter nachgewiesen, Makler-Hinweis unklar' if an.get('tier_d') == 'non_manager'
                      else 'Makler-Hinweis, nicht bestätigt') + f' ({broker})'
        if sis:
            broker += ': ' + ' | '.join(x for x in (sis.get('name'), sis.get('website'), sis.get('city'),
                                                    sis.get('lead_id') and f"Lead {sis['lead_id']}") if x)
    elif link.get('broker_of'):
        b = link['broker_of']
        broker = 'sister of broker: ' + ' | '.join(x for x in (b.get('name'), b.get('website'), b.get('city'),
                                                               f"Lead {b['lead_id']}") if x)
    dig = cx.get('digital_all') or []
    owner = cx.get('owner')
    own = ''
    if owner:
        v = owner['v']
        own = f"{v.get('ownership')}: {v.get('owner')} ({context_source(owner)}; {owner.get('url') or ''})"
    events = '\n'.join(f"{f['v'].get('event')} {f['v'].get('date') or ''} ({context_source(f)}; {f.get('url') or ''})"
                       for f in (cx.get('events') or [])[:3])
    cities = cx.get('cities') or []
    best = an.get('best_contact') or {}
    lead = an['lead']
    off_p = office_values(an, 'phone', lead.get('main_phone') or '')
    off_e = office_values(an, 'email', lead.get('general_email') or '')
    first_url = lambda xs: (xs[0]['url'] if xs else '')
    return ['\n'.join(x for x in [lead.get('main_phone') or ''] + [c['value'] for c in off_p] if x),
            first_url([c for c in an.get('channels') or [] if c['kind'] == 'phone' and c['label'] == 'office'
                       and phone_key(c['value']) == phone_key(lead.get('main_phone'))] or off_p),
            '\n'.join(x for x in [lead.get('general_email') or ''] + [c['value'] for c in off_e] if x),
            first_url([c for c in an.get('channels') or [] if c['kind'] == 'email' and c['label'] == 'office'
                       and c['value'].lower() == (lead.get('general_email') or '').lower()] or off_e),
            an.get('forced_c') or an.get('tier_d') or '', broker,
            ('yes: ' + ', '.join(dict.fromkeys(f['v'].get('term') or '' for f in dig))) if dig else 'no',
            f"{len(cities)}: {', '.join(cities)}" if cities else '', own, events,
            email_guess_text(best.get('email_guess'))]


def full_row(an: dict) -> list:
    lead, s = an['lead'], an['score']
    out = [s['tier'], s['fit'], s.get('fit_breakdown') or '', s['access']]
    for t, _ in TYPE_COLS:
        e = an['access_by_type'].get(t)
        c = e['_contact'] if e else None
        out += [norm(c.get('person')) if c else '', e['access'] if e else '', e['label'] if e else '']
    out += ['yes' if s.get('building_manager_found') else 'no', s.get('call_notes') or '',
            s.get('research_gaps') or '', lead.get('research_status') or '', s.get('checked') or 'not_checked',
            lead.get('caretaker_check') or '']
    out += context_cells(an)
    base = {**lead, 'lead_id': lead['id'], 'discovery_sources': lead.get('source'),
            'last_researched': s.get('scored_at') or lead.get('updated_at')}
    out += [base.get(k) if base.get(k) is not None else '' for k in BASE_COLS]
    for k in range(1, 12):
        out += list(kpi_cell(an, k))
    return out


def trim_quote(quote: str, needles=(), max_words: int = 20) -> str:
    """Up to `max_words` words of the quote, centred on the value (PLAN 2.2)."""
    words = norm(quote).split()
    if len(words) <= max_words:
        return ' '.join(words)
    needles = [n.lower() for n in needles if n]
    idx = next((i for i, w in enumerate(words) if any(n in w.lower() for n in needles)), 0)
    start = max(0, min(idx - max_words // 2, len(words) - max_words))
    return ('… ' if start else '') + ' '.join(words[start:start + max_words]) + \
        (' …' if start + max_words < len(words) else '')


def _needles(kpi: int, v: dict) -> list[str]:
    out = []
    if isinstance(v.get('number'), (int, float)):
        out += [str(int(v['number'])), fmt_int(v['number'])]
    for k in ('provider', 'association', 'erp'):
        if v.get(k):
            out.append(str(v[k]))
    if v.get('date'):
        out.append(str(v['date'])[:4])
    return out


def full_rows(db, batch: str | None = None, today: date | None = None, lead_ids=None):
    """-> (leads rows, contacts rows, evidence rows), each header first."""
    views = sorted((_view(db, r['id'], today) for r in _leads(db, batch, lead_ids)), key=_sort_key)
    return full_from_views(views)


def full_from_views(views: list[dict]):
    leads = [list(FULL_HEADER)] + [full_row(an) for an in views]
    contacts, evidence = [list(CONTACTS_HEADER)], [list(EVIDENCE_HEADER)]
    for an in views:
        lid = an['lead']['id']
        for c in an['contacts']:
            if not norm(c.get('person')):
                continue
            personal = _personal_phone(c, an['lead'])
            contacts.append([lid, c.get('mgmt_type') or 'all', norm(c['person']), c.get('role') or '',
                             norm(c.get('role_text')), norm(c.get('responsibility')),
                             norm(c.get('phone')) if personal else '',
                             (c.get('phone_type') or '') if personal else '',
                             an['contact_access'].get(c['id'], ''), email_guess_text(c.get('email_guess')),
                             linkedin_text(c), c.get('url') or '',
                             _direct_email(an, c)])
        for f in an['facts']:
            if f['status'] == 'rejected':          # kept in the DB, removed from the sheet (PLAN 2.2)
                continue
            evidence.append([lid, f"{f['kpi']} {KPI_NAMES.get(int(f['kpi']), '')}",
                             fact_value_text(int(f['kpi']), f['v']), f['status'],
                             trim_quote(f.get('quote') or '', _needles(int(f['kpi']), f['v'])),
                             f.get('url') or '', f.get('fetched_at') or f.get('created_at') or '',
                             'yes' if f.get('historical') else
                             'verify (static page >5 years)' if 'older than 5 years): verify' in (f.get('reason') or '') else 'no'])
    return leads, contacts, evidence


# ---------------------------------------------------------------- files
def _write_csv(path: Path, data: list[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        csv.writer(fh).writerows(data)


def export_batch(db, batch: str | None = None, out_dir: Path | str | None = None,
                 sales_lead_ids=None, today: date | None = None, lead_ids=None,
                 tag: str | None = None) -> list[list]:
    """Write sales-, full-, contacts- and evidence-<batch>.csv; return the sales rows (header first).

    `sales_lead_ids` limits the sales view (e.g. to `select_test_leads`); the full view always
    holds every non-excluded lead of the batch (or of `lead_ids`, e.g. one research sample).
    """
    out = Path(out_dir) if out_dir else EXPORTS
    tag = safe_tag(tag or (batch if batch is not None else 'all'))
    sales = sales_rows(db, batch, sales_lead_ids, today)
    leads, contacts, evidence = full_rows(db, batch, today, lead_ids)
    _write_csv(out / f'sales-{tag}.csv', sales)
    _write_csv(out / f'full-{tag}.csv', leads)
    _write_csv(out / f'contacts-{tag}.csv', contacts)
    _write_csv(out / f'evidence-{tag}.csv', evidence)
    return sales


# ---------------------------------------------------------------- sales-test pick (M3b)
TEST_SHARE = (('A', 0.6), ('B', 0.3), ('C', 0.1))   # tier D is never part of the test mix


def select_test_leads(db, batch: str | None, n: int = 40, today: date | None = None, lead_ids=None) -> list[str]:
    """Pick `n` sales-test leads: ~60% A, ~30% B, ~10% C as control when available.

    Shortfalls in one tier are filled from B, then A, then C. Within a tier, confirmed residential
    managers (segment or building manager found) come first, then leads with a named contact and a
    phone, then by Fit, Access and id, so the pick is deterministic.
    """
    pools: dict[str, list] = {'A': [], 'B': [], 'C': []}
    for r in _leads(db, batch, lead_ids):
        an = _view(db, r['id'], today)
        c, lead = an['best_contact'], an['lead']
        named = bool(c and norm(c.get('person')))
        personal = bool(named and _personal_phone(c, lead))
        phone = personal or bool(norm(lead.get('main_phone')) or (c and norm(c.get('phone'))))
        # a confirmed residential manager first (segment found on the site, or a building manager named)
        confirmed = bool(an['segments']) or bool(an['score'].get('building_manager_found'))
        key = (-confirmed, -(named and phone), -personal, -named, -phone, -(an['score']['fit'] or 0),
               -(an['score']['access'] or 0), lead['id'])
        if an['score']['tier'] in pools:
            pools[an['score']['tier']].append((key, lead['id']))
    for t in pools:
        pools[t] = [lid for _, lid in sorted(pools[t])]

    quota = {t: int(round(n * share)) for t, share in TEST_SHARE}
    quota['B'] = n - quota['A'] - quota['C']
    picked = {t: pools[t][:quota[t]] for t in quota}
    short = n - sum(len(v) for v in picked.values())
    for t in ('B', 'A', 'C'):
        if short <= 0:
            break
        extra = pools[t][len(picked[t]):len(picked[t]) + short]
        picked[t] += extra
        short -= len(extra)
    return picked['A'] + picked['B'] + picked['C']


# ---------------------------------------------------------------- final export, one file set per Bundesland (M12 + R1)
BUNDESLAENDER = ('Baden-Württemberg', 'Bayern', 'Berlin', 'Brandenburg', 'Bremen', 'Hamburg', 'Hessen',
                 'Mecklenburg-Vorpommern', 'Niedersachsen', 'Nordrhein-Westfalen', 'Rheinland-Pfalz', 'Saarland',
                 'Sachsen', 'Sachsen-Anhalt', 'Schleswig-Holstein', 'Thüringen')
UNKNOWN_STATE = 'Unbekannt'
TIERS = ('A', 'B', 'C', 'D')
EXCLUDED_HEADER = ['Firma', 'Bezirk/PLZ', 'Bundesland', 'Website', 'Telefon', 'E-Mail', 'Grund', 'Grund (Code)',
                   'Details', 'Gehört zu Firma', 'Gehört zu Lead-ID', 'lead_id']
REASON_DE = {
    'no_information': 'Keine Information: keine Website, kein Telefon, keine E-Mail',
    'closed': 'Dauerhaft geschlossen',
    'broker': 'Makler', 'broker_name': 'Makler (nach Firmenname)', 'broker_only': 'Nur Maklertätigkeit (laut Website)',
    'not_property_manager': 'Keine Hausverwaltung (laut Website)',
    'not_property_manager_name': 'Keine Hausverwaltung (nach Firmenname)',
    'commercial_only': 'Nur Gewerbeverwaltung', 'cleaning': 'Reinigungs- / Gebäudedienst',
    'metering_service': 'Messdienstleister',
}
REF_PREFIX = (('duplicate of ', 'Dublette von'), ('office of ', 'Büro / Niederlassung von'), ('branch of ', 'Zweigstelle von'))


def state_map(db) -> dict[str, str]:
    """leads.batch (city slug) -> Bundesland from the municipalities table."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='municipalities'").fetchone():
        return {}
    return {r[0]: r[1] for r in db.execute('SELECT slug, state FROM municipalities') if r[1]}


def lead_state(lead: dict, smap: dict[str, str]) -> str:
    """Bundesland: municipality of the lead's batch, else the lead's own address state, else 'Unbekannt'."""
    st = smap.get(lead.get('batch') or '')
    if st:
        return st
    own = norm(lead.get('state')).casefold()
    return next((b for b in BUNDESLAENDER if b.casefold() == own), UNKNOWN_STATE)


def exclusion_parts(code: str, cluster_id: str | None) -> tuple[str, str | None]:
    """(label prefix or full label, referenced lead id) for an excluded value."""
    code = code or ''
    for pre, label in REF_PREFIX:
        if code.startswith(pre):
            return label, code[len(pre):].strip() or cluster_id
    if code == 'branch_of':
        return 'Zweigstelle von', cluster_id
    return REASON_DE.get(code, code), None


def reason_code(code: str) -> str:
    """'duplicate of <id>' -> 'duplicate of' (for counting and the Code column)."""
    return code.split(' of ')[0] + ' of' if ' of ' in (code or '') else (code or '')


def excluded_rows(leads: list[dict], names: dict[str, str], smap: dict[str, str]) -> list[list]:
    out = []
    for l in leads:
        label, ref = exclusion_parts(l['excluded'], l.get('cluster_id'))
        refname = names.get(ref or '', '')
        text = f"{label} {refname or ref}".strip() if ref else label
        out.append([l['name'], ' '.join(x for x in (norm(l.get('postcode')), norm(l.get('city'))) if x),
                    lead_state(l, smap), l.get('website') or '', norm(l.get('main_phone')), norm(l.get('general_email')),
                    text, reason_code(l['excluded']),
                    l.get('exclusion_evidence') or '', refname, ref or '', l['id']])
    out.sort(key=lambda r: (r[7], r[0] or '', r[11]))
    return [list(EXCLUDED_HEADER)] + out


def state_slug(state: str) -> str:
    from lead_scraper.geo import slugify
    return slugify(state)


def partition(db) -> dict[str, dict]:
    """{state: {'ids': non-excluded lead ids, 'excluded': [lead rows]}} over all leads."""
    smap = state_map(db)
    out: dict[str, dict] = {}
    for l in rows(db, 'SELECT id, name, batch, state, postcode, city, website, main_phone, general_email, excluded, '
                      'exclusion_evidence, cluster_id FROM leads'):
        p = out.setdefault(lead_state(l, smap), {'ids': [], 'excluded': []})
        (p['excluded'] if l['excluded'] else p['ids']).append(l if l['excluded'] else l['id'])
    return out


def _monday_index(path):
    from lead_scraper import crm
    p = Path(path) if path else None
    if not p or not p.exists():
        return None
    return crm.index(crm.load_export(p))


def monday_cell(db, lead: dict, idx) -> str:
    from lead_scraper import crm
    m = crm.match_lead(db, lead, idx) if idx else None
    if not m:
        return ''
    item = m[0]
    head = ' – '.join(x for x in (item['status'], item['owner']) if x)
    return f"{head}\nmonday: {item['name']}"


def state_tables(db, ids: list[str], excluded: list[dict], names: dict, smap: dict, today=None, monday_idx=None):
    """Tabs of one Bundesland -> ({tab: rows}, {tab: {(row, col0): 'Contacts!A5:O9'}}). Layout as the sheet build of
    10 Dec 2026: monday column after Firma, Firma in Contacts (grouped by lead in Sales order), 'Alle Kontakte' link."""
    views = sorted((_view(db, i, today) for i in ids), key=_sort_key)
    sales = sales_from_views(db, views)
    leads, contacts, evidence = full_from_views(views)
    order = {an['lead']['id']: n for n, an in enumerate(views)}
    firm = {an['lead']['id']: an['lead']['name'] or '' for an in views}
    body = sorted(contacts[1:], key=lambda r: order.get(r[0], 10 ** 6))
    contacts = [contacts[0][:1] + ['Firma'] + contacts[0][1:]] + [r[:1] + [firm.get(r[0], '')] + r[1:] for r in body]
    first, count = {}, {}
    for i, r in enumerate(contacts[1:], 2):
        first.setdefault(r[0], i)
        count[r[0]] = count.get(r[0], 0) + 1
    k = SALES_HEADER.index('Weitere Kontakte') + 2          # +1 for the monday column; the link column follows Weitere Kontakte
    mi = SALES_HEADER.index('Rechtsform') + 1
    new = [sales[0][:mi] + ['monday'] + sales[0][mi:]]
    new[0].insert(k, 'Alle Kontakte')
    links = {}
    for n, (r, an) in enumerate(zip(sales[1:], views), 2):
        lid = an['lead']['id']
        row = r[:mi] + [monday_cell(db, an['lead'], monday_idx)] + r[mi:]
        c = count.get(lid, 0)
        row.insert(k, f'Alle {c} Kontakte →' if c else '')
        if c:
            links[(n, k)] = f'Contacts!A{first[lid]}:{get_col(len(contacts[0]))}{first[lid] + c - 1}'
        new.append(row)
    tabs = {'Sales': new, 'Contacts': contacts, 'Evidence': evidence, 'Full': leads,
            'Excluded': excluded_rows(excluded, names, smap)}
    return tabs, {'Sales': links}


def get_col(n: int) -> str:
    from openpyxl.utils import get_column_letter
    return get_column_letter(n)


def csv_sales(tabs: dict) -> list[list]:
    """CSV flavour of the Sales tab: the link column holds plain text."""
    return tabs['Sales']


def _stored_tiers(db) -> dict[str, str]:
    return {r[0]: r[1] for r in db.execute('SELECT lead_id, tier FROM scores')}


def estimate_cells(db, ids: list[str], n_excluded: int) -> int:
    """Cells of a state workbook, estimated from the table sizes (no lead is analysed)."""
    q = set(ids)
    contacts = sum(1 for r in db.execute("SELECT lead_id FROM contacts WHERE person IS NOT NULL AND person!=''") if r[0] in q)
    facts = sum(1 for r in db.execute("SELECT lead_id FROM facts WHERE status!='rejected'") if r[0] in q)
    n = len(ids)
    return (n * (len(SALES_HEADER) + 2) + n * len(FULL_HEADER) + contacts * (len(CONTACTS_HEADER) + 1)
            + facts * len(EVIDENCE_HEADER) + n_excluded * len(EXCLUDED_HEADER))


def final_export(db, out_dir: Path | str | None = None, states: list[str] | None = None, today: date | None = None,
                 dry_run: bool = False, monday: Path | str | None = 'data/crm/monday-export.xlsx',
                 sample: int | None = None, log=print) -> dict:
    """One file set per Bundesland: <slug>.xlsx (Sales, Contacts, Evidence, Full, Excluded, Erklärung) and one CSV per
    tab; counts per state and tier (counts.csv / counts.json). All leads, all tiers; `sample` = the old test mix of that
    many leads per state. dry_run: plan, counts and size estimate only, nothing written, nothing scored."""
    from lead_scraper import xlsx
    out = Path(out_dir) if out_dir else EXPORTS / f'final-{(today or date.today()).isoformat()}'
    parts = partition(db)
    wanted = [s for s in BUNDESLAENDER + (UNKNOWN_STATE,) if (not states or s in states or state_slug(s) in states)]
    smap = state_map(db)
    names = {r[0]: r[1] for r in db.execute('SELECT id, name FROM leads')}
    stored = _stored_tiers(db)
    monday_idx = None if dry_run else _monday_index(monday)
    report: dict = {'out_dir': str(out), 'dry_run': dry_run, 'states': {}, 'files': [], 'warnings': []}
    for st in wanted:
        p = parts.get(st, {'ids': [], 'excluded': []})
        if not p['ids'] and not p['excluded']:
            if st != UNKNOWN_STATE:
                report['states'][st] = {'leads': 0, 'excluded': 0, 'tiers': {}, 'excluded_by_reason': {}}
            continue
        ids = p['ids']
        if sample:
            ids = select_test_leads(db, None, n=sample, lead_ids=ids)
        slug = state_slug(st)
        reasons: dict[str, int] = {}
        for l in p['excluded']:
            reasons[reason_code(l['excluded'])] = reasons.get(reason_code(l['excluded']), 0) + 1
        info = {'leads': len(ids), 'excluded': len(p['excluded']), 'excluded_by_reason': reasons,
                'files': [f'{slug}.xlsx'] + [f'{slug}-{t}.csv' for t in ('sales', 'contacts', 'evidence', 'full', 'excluded', 'erklaerung')]}
        if dry_run:
            info['tiers'] = {}
            for i in ids:
                t = stored.get(i) or 'ohne Score'
                info['tiers'][t] = info['tiers'].get(t, 0) + 1
            info['cells_estimated'] = estimate_cells(db, ids, len(p['excluded']))
            if info['cells_estimated'] > xlsx.SHEETS_MAX_CELLS:
                report['warnings'].append(f'{st}: ~{info["cells_estimated"]:,} cells exceed the Google Sheets limit of {xlsx.SHEETS_MAX_CELLS:,}')
        else:
            tabs, links = state_tables(db, ids, p['excluded'], names, smap, today, monday_idx)
            info['tiers'] = {}
            for r in tabs['Sales'][1:]:
                info['tiers'][r[0]] = info['tiers'].get(r[0], 0) + 1
            warns = xlsx.write_workbook(out / f'{slug}.xlsx', tabs, links)
            from lead_scraper.erklaerung import ROWS as ER
            for tab, data in {**tabs, 'erklaerung': [['Bereich', 'Spalte / Begriff', 'Bedeutung', 'Werte / Beispiel']] + [list(x) for x in ER]}.items():
                _write_csv(out / f'{slug}-{tab.lower()}.csv', data)
            info['warnings'] = [f'{st}: {w}' for w in warns]
            report['warnings'] += info['warnings']
        report['states'][st] = info
        report['files'] += [str(out / f) for f in info['files']]
    total = {t: sum(s['tiers'].get(t, 0) for s in report['states'].values()) for t in TIERS}
    report['totals'] = {'leads': sum(s['leads'] for s in report['states'].values()),
                        'excluded': sum(s['excluded'] for s in report['states'].values()), 'tiers': total}
    log(f"{'DRY RUN  ' if dry_run else ''}final export -> {out}")
    log(f"{'Bundesland':<26}{'Leads':>8}{'A':>6}{'B':>6}{'C':>6}{'D':>7}{'Excl.':>8}")
    for st, s in report['states'].items():
        t = s['tiers']
        log(f"{st:<26}{s['leads']:>8}{t.get('A', 0):>6}{t.get('B', 0):>6}{t.get('C', 0):>6}{t.get('D', 0):>7}{s['excluded']:>8}"
            + (f"  (+{t['ohne Score']} ohne Score)" if t.get('ohne Score') else ''))
    tt = report['totals']
    log(f"{'TOTAL':<26}{tt['leads']:>8}{tt['tiers']['A']:>6}{tt['tiers']['B']:>6}{tt['tiers']['C']:>6}{tt['tiers']['D']:>7}{tt['excluded']:>8}")
    for st, s in report['states'].items():
        if s['leads'] or s['excluded']:
            log(f"  {st}: {', '.join(s['files'])}" + (f"  ~{s['cells_estimated']:,} cells" if 'cells_estimated' in s else ''))
            log(f"    excluded: " + ', '.join(f'{k} {v}' for k, v in sorted(s['excluded_by_reason'].items(), key=lambda x: -x[1])))
    for w in report['warnings']:
        log(f'WARNING {w}')
    if not dry_run:
        out.mkdir(parents=True, exist_ok=True)
        with open(out / 'counts.csv', 'w', newline='', encoding='utf-8') as fh:
            w = csv.writer(fh)
            w.writerow(['Bundesland', 'Leads', 'A', 'B', 'C', 'D', 'Ausgeschlossen'])
            for st, s in report['states'].items():
                w.writerow([st, s['leads'], *(s['tiers'].get(t, 0) for t in TIERS), s['excluded']])
        (out / 'counts.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    return report


def main(argv=None) -> int:
    import argparse
    from lead_scraper import core
    ap = argparse.ArgumentParser(prog='python -m lead_scraper.export')
    sub = ap.add_subparsers(dest='cmd', required=True)
    f = sub.add_parser('final', help='one xlsx + CSVs per Bundesland, all leads and tiers (run after the whole run)')
    f.add_argument('--out', help='default data/exports/final-<date>/')
    f.add_argument('--states', help='comma list of Bundesländer (names or slugs); default all 16')
    f.add_argument('--sample', type=int, help='only the A/B/C test mix of this many leads per state (e.g. 40)')
    f.add_argument('--monday', default='data/crm/monday-export.xlsx', help='monday export for the monday column (skipped if missing)')
    f.add_argument('--dry-run', action='store_true', help='print file list, counts and size estimate; write nothing')
    a = ap.parse_args(argv)
    db = core.connect()
    final_export(db, a.out, [s.strip() for s in a.states.split(',')] if a.states else None, dry_run=a.dry_run,
                 monday=a.monday, sample=a.sample)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
