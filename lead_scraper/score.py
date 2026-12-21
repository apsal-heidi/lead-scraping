"""Fit, Access, tier and research gaps (PLAN 2.2, 2.4).

Pure logic over the database: no network, no model calls. `analyse()` builds one in-memory view
of a lead (valid facts, KPI statuses, Fit parts, Access per management type, research gaps) that
`score_lead`, `notes.call_notes` and `export` all reuse, so the three never disagree.
"""
from __future__ import annotations

import calendar
import json
import re
from datetime import date

from .context import _city_key, entity_relation, hq_fact
from .core import SEGMENTS, jdump, norm, now, phone_key, rows
from .roles import CEO_TITLE, NON_TARGET

# ---------------------------------------------------------------- labels (German, for sales)
TYPE_LABEL = {'WEG': 'WEG', 'rental': 'Miete', 'own_stock': 'Eigenbestand', 'unbekannt': 'Allgemein'}
# Access = decision power (max 60) + channel (max 40) = max 100. An owner who is also the manager counts as CEO_owner.
ROLE_POINTS = {'CEO_owner': 60, 'head_of_department': 50, 'building_manager': 45, 'billing_staff': 30,
               'staff': 10}
OTHER_STAFF_POINTS = 10
CARETAKER_POINTS = 10
DECISION_ROLES = ('CEO_owner', 'head_of_department', 'building_manager', 'billing_staff')
CHANNEL_DIRECT = 40       # personal phone or published personal e-mail
CHANNEL_OFFICE = 10       # office line / general e-mail / any phone or e-mail next to the name
# Caretakers are not property managers (Objektbetreuer/Hausverwalter/Hausbewirtschafter do not match).
CARETAKER_RE = re.compile(r'hauswart|hausmeister|hausbetreu(?:er|ung)|haustechnik(?:er)?|platzwart|concierge'
                          r'|technische[rn]?\s+hausbetreuung', re.I)
ROLE_LABEL = {'building_manager': 'Objektbetreuer', 'billing_staff': 'Abrechnung',
              'head_of_department': 'Abteilungsleiter', 'CEO_owner': 'Inhaber/GF',
              'staff': 'Mitarbeiter'}
PHONE_LABEL = {'mobile': 'Mobilnummer', 'direct_dial': 'Durchwahl', 'other': 'Direktnummer'}
PAGE_KIND_LABEL = {'impressum': 'Impressum', 'ansprechpartner': 'Ansprechpartner', 'team': 'Team',
                   'kontakt': 'Kontakt', 'about': 'Über uns', 'services': 'Leistungen',
                   'tenant': 'Mieterinfo', 'pdf': 'PDF', 'home': 'Startseite', 'other': 'Website',
                   'search': 'Web', 'job': 'Stellenanzeige', 'news': 'News'}
PASS_LABEL = {'directory': 'Verbandsverzeichnis', 'review': 'Google', 'manual': 'manuell',
              'office_match': 'Firmenverzeichnis', 'office_overture': 'Overture Maps'}
GAP_LABEL = {5: 'Ablesung', 7: 'Vertragsende', 8: 'Abrechnung'}
GAP_CONTRACT_RENEWED = 'Vertrag verlängert?'
GAP_BUILDING_MANAGER = 'Objektbetreuer'
KPI_LABEL = {1: 'Wohnungen', 5: 'Ablesung', 6: 'Messdienst', 7: 'Vertragsende', 8: 'Abrechnung',
             9: 'Mieterbeschwerden', 10: 'Verband', 11: 'ERP'}

METER_POINTS = {'not_remote_readable': 35, 'retrofit_planned': 20, 'remote_readable': 0}
METER_FIT_LABEL = {'not_remote_readable': 'Ablesung vor Ort', 'retrofit_planned': 'Umrüstung geplant',
                   'remote_readable': 'fernablesbar (bekannt)'}
BILLING_POINTS = {'external_provider': 15, 'mixed': 12, 'in_house': 10}
BILLING_FIT_LABEL = {'external_provider': 'Abrechnung extern', 'mixed': 'Abrechnung gemischt',
                     'in_house': 'Abrechnung intern'}
ERP_POINTS = 5                       # KPI 8b, under billing method
TENANT_POINTS = 5                    # KPI 9, recent metering complaints in reviews (decided 3 Dec 2026)
IN_HOUSE = {'in_house', 'in-house', 'inhouse', 'intern', 'eigenregie'}
TIER_ORDER = {'A': 0, 'B': 1, 'C': 2, 'D': 3}
TIERS = tuple(TIER_ORDER)
MANAGER_CATEGORIES = ('property_management', 'housing_cooperative')


# ---------------------------------------------------------------- small helpers
def _iso(s) -> str:
    """Normalise a date-ish string to a sortable 'YYYY[-MM[-DD]]' prefix, '' if none."""
    m = re.match(r'\s*(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?', str(s or ''))
    if not m:
        return ''
    return '-'.join(p for p in m.groups() if p)


def end_date(s) -> date | None:
    """Contract end: 'YYYY' -> 31 Dec, 'YYYY-MM' -> last day of month, 'YYYY-MM-DD' as is."""
    iso = _iso(s)
    if not iso:
        return None
    parts = [int(p) for p in iso.split('-')]
    try:
        if len(parts) == 1:
            return date(parts[0], 12, 31)
        if len(parts) == 2:
            return date(parts[0], parts[1], calendar.monthrange(parts[0], parts[1])[1])
        return date(*parts)
    except ValueError:
        return None


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def fmt_int(n: int) -> str:
    return f'{int(n):,}'.replace(',', '.')


def fmt_month(s) -> str:
    """'2027-06-30' -> '06/2027', '2027' -> '2027'."""
    iso = _iso(s)
    if not iso:
        return ''
    p = iso.split('-')
    return f'{p[1]}/{p[0]}' if len(p) >= 2 else p[0]


QUALIFIER_DE = {'approx': 'ca. ', 'at_least': 'mind. ', 'exact': ''}


def units_text(v: dict) -> str:
    n = v.get('number')
    if not isinstance(n, (int, float)):
        return ''
    return QUALIFIER_DE.get(v.get('qualifier') or 'exact', '') + fmt_int(n)


def is_valid(f: dict) -> bool:
    """Scores and call notes use `found`, direct, current facts only (PLAN 2.2)."""
    return f.get('status') == 'found' and not f.get('historical')


def quote_key(f: dict) -> tuple:
    """Identity of the quote behind a fact: same page and block = same quote (PLAN 2.2)."""
    if f.get('page_id') and f.get('block_id'):
        return ('pb', f['page_id'], f['block_id'])
    if f.get('quote'):
        return ('q', f.get('url') or '', norm(f['quote']))
    return ('id', f.get('id'))


def fact_date(f: dict) -> str:
    for k in ('evidence_date', 'page_date', 'fetched_at', 'created_at'):
        iso = _iso(f.get(k))
        if iso:
            return iso
    return ''


def source_label(item: dict) -> str:
    """Short source label for sales: page kind + date, e.g. 'Mieterinfo, 03/2026'."""
    kind = item.get('page_kind')
    label = PAGE_KIND_LABEL.get(kind) if kind else None
    if not label:
        label = PASS_LABEL.get(item.get('pass') or '', 'Website')
    d = _iso(item.get('evidence_date')) or _iso(item.get('page_date'))
    return f'{label}, {fmt_month(d)}' if d else label


def is_in_house(provider) -> bool:
    return norm(str(provider or '')).lower() in IN_HOUSE


# ---------------------------------------------------------------- loading
def _load_facts(db, lead_id: str) -> list[dict]:
    out = rows(db, '''SELECT f.*, p.kind AS page_kind, p.page_date AS page_date, p.fetched_at AS fetched_at
                      FROM facts f LEFT JOIN pages p ON p.id = f.page_id
                      WHERE f.lead_id = ? ORDER BY f.id''', (lead_id,))
    for f in out:
        try:
            f['v'] = json.loads(f.get('value_json') or '{}') or {}
        except (TypeError, ValueError):
            f['v'] = {}
        if not isinstance(f['v'], dict):
            f['v'] = {}
    return out


def _load_contacts(db, lead_id: str) -> list[dict]:
    got = rows(db, '''SELECT c.*, p.kind AS page_kind, p.page_date AS page_date, p.fetched_at AS fetched_at
                       FROM contacts c LEFT JOIN pages p ON p.id = c.page_id
                       WHERE c.lead_id = ? AND COALESCE(c.status, 'found') = 'found'
                         AND c.role IN ('building_manager', 'billing_staff', 'head_of_department', 'CEO_owner')
                       ORDER BY c.id''', (lead_id,))     # role 'staff' stays in the DB, never on the sheet / in Access
    return [c for c in got if _role(c) != 'staff']       # HR / communication / IT heads count as staff too


# ---------------------------------------------------------------- contract evaluation
def contract_eval(f: dict, today: date):
    """-> (points, fit label) for a valid KPI 7 fact, 'past' for an expired end date, None if unusable."""
    v = f['v']
    sig = v.get('signal')
    if sig == 'switch_intent':
        return 25, 'Wechselabsicht'
    d = end_date(v.get('date'))
    if sig in ('end_date', 'tender') and d is not None:
        if d < today:
            return (2, 'Ausschreibung') if sig == 'tender' else 'past'
        if d < add_months(today, 12):
            return 25, 'Vertragsende < 12 Mon.'
        if d < add_months(today, 24):
            return 15, 'Vertragsende 12–24 Mon.'
        return 5, 'Vertragsende ≥ 24 Mon.'
    if sig == 'tender':
        return 2, 'Ausschreibung'
    return None


# ---------------------------------------------------------------- portfolio (KPI 1)
WHOLE_GEO_RE = re.compile(r'deutschlandweit|bundesweit|insgesamt|gesamt|in ganz |ganz deutschland|überregional', re.I)
MANAGE_RE = re.compile(r'verwalt|bewirtschaft|betreu|management', re.I)
# Text around the number that describes a reference, one building/quarter, a service threshold or a sub-network.
NOT_PORTFOLIO_RE = re.compile(
    r'referenz|-viertel|\bviertel\b|im quartier|wärmenetz|fernwärme|glasfaser|angeschlossen|wohnprojekt|wohnanlage'
    r'|auf einem [^.]*grundstück|entstanden|erstellt|realisiert|bauvorhaben|\bab (?:einer |einem )?(?:weg-?)?(?:mindest\w*|größe|etwa|ca\.?|circa|rund)?'
    r'\s*\d[\d.]* (?:einheiten|wohnungen|we)\b|mindest(?:größe|bestand|anzahl)|ab einer \w*-?\s*mindest'
    r'|\b(?:[1-9]|zwei|drei|vier|fünf) (?:\w+ ){0,2}(?:immobilien|häuser|gebäude|objekte)\b', re.I)
NOT_PORTFOLIO_URL_RE = re.compile(r'referenz', re.I)
FIRM_RE = re.compile(r'\b(?:wir|uns|unser\w*|derzeit|aktuell|insgesamt)\b', re.I)
PARENT_RE = re.compile(r'teil (?:des|der|von)|konzern|tochter', re.I)   # a group number of a parent says nothing
PLAUS_MIN_UNITS = 50          # below this a firm with >=3 named contacts or a housing-company form is implausible
PLAUS_MIN_CONTACTS = 3
RECENT_MONTHS = 24            # candidates within this window of the newest one count as "recent"
SPREAD = 3                    # recent candidates differing by more than this: the larger one wins
GAP_RATIO = 10                # another company-wide candidate this much larger makes a small number implausible
HOUSING_FORM_RE = re.compile(r'genossenschaft|\beg\b|wohnungsbau|wohnungsgesellschaft|wohnungsunternehmen|baugenossen', re.I)


def _around_number(quote: str, n) -> str:
    """The part of the quote around the number (long quotes carry several statements)."""
    n = int(n)
    for form in (fmt_int(n), str(n), f'{n // 1000}.{n % 1000:03d}' if n >= 1000 else ''):
        i = quote.find(form) if form else -1
        if i >= 0:
            return quote[max(0, i - 110):i + len(form) + 90]
    return quote[:200]


def portfolio_kind(f: dict, lead: dict) -> str:
    """'company' (valid whole-company number), 'excluded' (reference/building/threshold/sub-network) or 'other'
    (region/group number that is not the company's total)."""
    v = f['v']
    if not isinstance(v.get('number'), (int, float)) or v['number'] <= 0:
        return 'excluded'
    quote, geo = norm(f.get('quote')), norm(v.get('geography'))
    firm_wide = MANAGE_RE.search(quote) and FIRM_RE.search(quote)       # "betreuen wir über 5.000 Einheiten"
    if NOT_PORTFOLIO_RE.search(_around_number(quote, v['number'])) \
            or (NOT_PORTFOLIO_URL_RE.search(f.get('url') or '') and not firm_wide) \
            or re.search(r'viertel|quartier|straße|str\.', geo, re.I):
        return 'excluded'
    if v.get('scope') == 'company':
        return 'company'
    if v.get('scope') == 'region' and MANAGE_RE.search(quote):      # group scope = another entity: never a candidate
        city = _city_key(lead.get('city'))
        if not geo or WHOLE_GEO_RE.search(geo) or (city and city in _city_key(geo) and WHOLE_GEO_RE.search(quote)):
            return 'company'
    return 'other'


def choose_portfolio(facts: list[dict], lead: dict, contacts: list[dict]) -> dict:
    """Portfolio size (KPI 1) for Fit, Wohnungen and call notes (PLAN 2.4).

    1. Candidates: valid facts with scope company, plus region facts about managing/operating (verwalten,
       betreuen, bewirtschaften) whose geography is the whole firm (none, deutschlandweit, bundesweit, insgesamt,
       the firm's own city + 'insgesamt'). Group facts describe another entity and never count. References, single buildings or quarters,
       service thresholds ("ab 30 Einheiten") and sub-networks ("Wärmenetz") are excluded even if tagged company.
    2. Choice: newest candidate; but if the candidates within 24 months of the newest differ by more than 3x,
       the largest of them wins (a small recent number is usually one project, not the firm).
    3. Plausibility: the choice is not used (no Wohnungen, no Fit points) and a research gap is added when it is
       under 50 units for a firm with >=3 named contacts or a housing-company form (eG, Wohnungsbau ...), or when
       another company-wide or group number is >=10x larger."""
    kinds = {id(f): portfolio_kind(f, lead) for f in facts}
    cands = sorted((f for f in facts if kinds[id(f)] == 'company'), key=lambda f: (fact_date(f), f['id']), reverse=True)
    other = [f for f in facts if kinds[id(f)] == 'other']
    out = {'portfolio_candidates': cands, 'portfolio_other': other, 'portfolio': None, 'units': None,
           'portfolio_flag': None}
    if not cands:
        return out
    chosen = cands[0]
    newest = fact_date(chosen)
    if newest:
        d0 = end_date(newest)
        recent = [f for f in cands if not fact_date(f) or d0 is None
                  or end_date(fact_date(f)) >= add_months(d0, -RECENT_MONTHS)]
    else:
        recent = cands
    big = max(recent, key=lambda f: (f['v']['number'], fact_date(f)))
    if big['v']['number'] > SPREAD * min(f['v']['number'] for f in recent):
        chosen = big
    n = chosen['v']['number']
    named = len({norm(c.get('person')).casefold() for c in contacts if norm(c.get('person'))})
    # company-wide candidates and group numbers: a chosen number 10x below them is probably one office or arm
    larger = max((f['v']['number'] for f in cands + [x for x in facts if x['v'].get('scope') == 'group'
                                                      and kinds[id(x)] != 'excluded'
                                                      and not PARENT_RE.search(norm(x.get('quote')))]), default=0)
    reason = None
    if n < PLAUS_MIN_UNITS and named >= PLAUS_MIN_CONTACTS:
        reason = f'bei {named} benannten Kontakten'
    elif n < PLAUS_MIN_UNITS and HOUSING_FORM_RE.search(f"{lead.get('legal_form') or ''} {lead.get('name') or ''}"):
        reason = 'bei Wohnungsunternehmen/Genossenschaft'
    elif larger >= GAP_RATIO * n:
        reason = f'bei weiterer Angabe von {fmt_int(larger)} (Konzern/Gesamt)'
    if reason:
        out['portfolio_flag'] = f"Wohnungen unplausibel: {units_text(chosen['v'])} {reason}"
        out['portfolio_flagged'] = chosen
        out['portfolio_candidates'] = []
        return out
    out['portfolio_candidates'] = [chosen] + [f for f in cands if f is not chosen]
    out['portfolio'] = chosen
    out['units'] = int(n)
    return out


# ---------------------------------------------------------------- analysis
def analyse(db, lead_id: str, today: date | None = None) -> dict:
    today = today or date.today()
    lead = rows(db, 'SELECT * FROM leads WHERE id = ?', (lead_id,))
    if not lead:
        raise KeyError(f'unknown lead {lead_id}')
    lead = lead[0]
    facts = _load_facts(db, lead_id)
    by_kpi: dict[int, list[dict]] = {}
    for f in facts:
        by_kpi.setdefault(int(f['kpi']), []).append(f)
    valid = {k: [f for f in fs if is_valid(f)] for k, fs in by_kpi.items()}

    # KPI 7: drop expired end dates and unusable values from the valid set.
    contract_valid, contract_past = [], False
    for f in valid.get(7, []):
        ev = contract_eval(f, today)
        if ev == 'past':
            contract_past = True
        elif ev is not None:
            f['_contract'] = ev
            contract_valid.append(f)
    valid[7] = contract_valid

    an = {'lead': lead, 'today': today, 'facts': facts, 'by_kpi': by_kpi, 'valid': valid,
          'contract_past_only': contract_past and not contract_valid}

    # Segment gate (KPI 2)
    segs = {f['v'].get('segment') for f in valid.get(2, [])}
    an['segments'] = [s for s in SEGMENTS if s in segs]

    # Portfolio: company-wide number, see choose_portfolio (PLAN 2.4)
    contacts = _load_contacts(db, lead_id)
    an.update(choose_portfolio(valid.get(1, []), lead, contacts))

    _fit(an)
    chans = rows(db, "SELECT * FROM channels WHERE lead_id=? AND kind='email' AND label='direct' "
                     "AND status='confirmed'", (lead_id,))
    _access(an, contacts, chans)
    an['status'] = {k: kpi_status(an, k) for k in range(1, 12)}
    _gaps(an)
    an['dir_member'] = bool(rows(db, "SELECT 1 FROM facts WHERE lead_id=? AND pass='directory' LIMIT 1", (lead_id,)))
    an['sister_codes'] = [] if an['segments'] else sister_codes(db, lead, contacts)   # only matters without a segment
    _tier(an)
    an['hq'] = hq_fact(lead, rows(db, "SELECT id, url, kind, page_date, blocks_json FROM pages WHERE lead_id = ? "
                                  "AND (kind = 'impressum' OR url LIKE '%impressum%')", (lead_id,)))
    an['context'] = context_summary(an)
    from .merge import possible_duplicates_for      # lazy: merge imports discovery
    an['possible_duplicates'] = possible_duplicates_for(db, lead_id)
    return an


def _fit(an: dict) -> None:
    valid = an['valid']
    used: dict[tuple, str] = {}            # quote key -> KPI label that scored it
    parts: list[tuple[str, int]] = []
    scored: dict[int, dict] = {}

    def pick(cands, points_of):
        """Best candidate whose quote has not scored yet; -> (fact, points, blocked_by)."""
        cands = sorted(cands, key=lambda f: (points_of(f), fact_date(f)), reverse=True)
        blocked = None
        for f in cands:
            if quote_key(f) in used and points_of(f) > 0:
                blocked = blocked or (f, used[quote_key(f)])
                continue
            return f, points_of(f), None
        return (blocked[0], 0, blocked[1]) if blocked else (None, 0, None)

    def take(kpi, f, pts):
        scored[kpi] = f
        if pts > 0:
            used[quote_key(f)] = KPI_LABEL[kpi]

    # 1. Meter reading
    meter = [f for f in valid.get(5, []) if f['v'].get('setup') in METER_POINTS]
    f, pts, blocked = pick(meter, lambda f: METER_POINTS[f['v']['setup']])
    if f is not None and not blocked:
        take(5, f, pts)
        parts.append((f"{METER_FIT_LABEL[f['v']['setup']]} {'+' + str(pts) if pts else '0'}", pts))

    # 2. Contract end: best signal only
    f, pts, blocked = pick(valid.get(7, []), lambda f: f['_contract'][0])
    if f is not None and not blocked:
        take(7, f, pts)
        parts.append((f"{f['_contract'][1]} +{pts}", pts))
    elif blocked:
        parts.append((f"{f['_contract'][1]} 0 (gleiches Zitat wie {blocked})", 0))

    # 3. Billing method
    billing = [f for f in valid.get(8, []) if f['v'].get('billing') in BILLING_POINTS]
    f, pts, blocked = pick(billing, lambda f: BILLING_POINTS[f['v']['billing']])
    if f is not None and not blocked:
        take(8, f, pts)
        parts.append((f"{BILLING_FIT_LABEL[f['v']['billing']]} +{pts}", pts))
    elif blocked:
        parts.append((f"{BILLING_FIT_LABEL[f['v']['billing']]} 0 (gleiches Zitat wie {blocked})", 0))

    # 3b. ERP named (part of the billing setup): scores once, even from the billing quote
    erp = sorted((f for f in valid.get(11, []) if f['v'].get('erp')), key=fact_date, reverse=True)
    if erp:
        scored[11] = erp[0]
        parts.append((f"ERP {erp[0]['v']['erp']} +{ERP_POINTS}", ERP_POINTS))

    # 4. Portfolio band (company scope; most recent first)
    def band(f):
        n = f['v']['number']
        return 10 if n >= 1000 else 7 if n >= 100 else 3 if n > 0 else 0
    cands = an['portfolio_candidates']
    chosen = next((f for f in cands if quote_key(f) not in used), None)
    if chosen is not None and band(chosen):
        pts = band(chosen)
        take(1, chosen, pts)
        lab = {10: '1.000+ Wohnungen', 7: '100–999 Wohnungen', 3: 'unter 100 Wohnungen'}[pts]
        parts.append((f'{lab} +{pts}', pts))
    elif chosen is None and cands:
        parts.append((f'Wohnungen 0 (gleiches Zitat wie {used[quote_key(cands[0])]})', 0))

    # 4. Meter provider: external, direct, and not from a quote that already scored
    providers = [f for f in valid.get(6, []) if f['v'].get('provider')]
    external = [f for f in providers if not is_in_house(f['v']['provider'])]
    f, pts, blocked = pick(external, lambda f: 5)
    if f is not None and not blocked:
        take(6, f, 5)
        parts.append((f"Messdienst {f['v']['provider']} +5", 5))
    elif blocked:
        parts.append((f"Messdienst {f['v']['provider']} 0 (gleiches Zitat wie {blocked})", 0))
    elif providers:
        parts.append(('Messdienst intern 0', 0))

    # 4. Tenant concerns: recent metering/billing complaints in reviews (reviews.py, last 2 years)
    tenant = [f for f in valid.get(9, []) if (f['v'].get('metering_reviews') or 0) >= 1]
    if tenant:
        scored[9] = tenant[0]
        parts.append((f'Mieterbeschwerden +{TENANT_POINTS}', TENANT_POINTS))

    # 4. Association: scored once, VDIV 5 else any other 2
    assoc = [f for f in valid.get(10, []) if f['v'].get('association')]
    def assoc_pts(f):
        return 5 if 'VDIV' in str(f['v']['association']).upper() else 2
    f, pts, blocked = pick(assoc, assoc_pts)
    if f is not None and not blocked:
        take(10, f, pts)
        name = 'VDIV' if pts == 5 else str(f['v']['association'])
        parts.append((f'{name} +{pts}', pts))

    an['fit'] = min(100, sum(p for _, p in parts))
    an['fit_parts'] = parts
    an['fit_breakdown'] = '; '.join(lab for lab, _ in parts)
    an['scored'] = scored
    an['meter_in_person'] = any(f['v'].get('setup') == 'not_remote_readable' for f in valid.get(5, []))
    an['contract_hot'] = any(f['_contract'][0] == 25 for f in valid.get(7, []))


# ---------------------------------------------------------------- access
def is_caretaker(c: dict) -> bool:
    """Hauswart/Hausmeister/Haustechniker etc. by designation, whatever role the extraction gave."""
    return c.get('role') != 'CEO_owner' and bool(CARETAKER_RE.search(c.get('role_text') or ''))


def _role(c: dict) -> str:
    """The role that counts: HR / communication / PR / marketing / IT heads are staff, never decision makers."""
    role = c.get('role') or ''
    if role in DECISION_ROLES and not c.get('same_as_owner'):
        t = c.get('role_text') or ''
        if NON_TARGET.search(t) and not CEO_TITLE.search(t):
            return 'staff'
    return role


def is_decision(c: dict) -> bool:
    """Decision maker for ranking: CEO/owner, head of department, building manager (also an owner who manages).
    Billing staff, caretakers and other staff are not; they rank below every decision maker."""
    return bool(norm(c.get('person'))) and _closeness(c) >= ROLE_POINTS['building_manager']


# Hierarchy for the Sales tab ranks and the e-mail guess cap (user, 15 Dec 2026): owner / founder / managing
# director / board titles first (in this order), then other CEO_owner titles, head of department, building
# manager, billing staff, other staff, caretakers.
TOP_TITLES = tuple(re.compile(p, re.I) for p in (
    r'inhaber', r'gr[uü]nder|gruender', r'gesch[aä]ftsf[uü]hrer|geschaeftsfuehrer|managing director|\bceo\b',
    r'vorstandsvorsitz', r'vorstand', r'gesch[aä]ftsf[uü]hrung|geschaeftsfuehrung'))
_GROUP = {'CEO_owner': 1, 'head_of_department': 2, 'building_manager': 3, 'billing_staff': 4}
CARETAKER_GROUP = 6


def hierarchy_rank(c: dict) -> tuple[int, int]:
    """(group, title index): group 0 = top owner/GF/board titles, 1 other CEO_owner, 2 head of department,
    3 building manager, 4 billing staff, 5 other staff, 6 caretaker."""
    if is_caretaker(c):
        return CARETAKER_GROUP, 0
    role = _role(c)
    if c.get('same_as_owner') and role not in ('CEO_owner', 'head_of_department'):
        role = 'CEO_owner'
    group = _GROUP.get(role, 5)
    if group == 1:
        text = c.get('role_text') or ''
        for i, rx in enumerate(TOP_TITLES):
            if rx.search(text):
                return 0, i
    return group, 0


def hierarchy_key(c: dict, acc: dict | None = None) -> tuple:
    g, i = hierarchy_rank(c)
    return g, i, -(acc or {}).get(c.get('id'), 0), bool(c.get('historical')), c.get('id') or ''


def _closeness(c: dict) -> int:
    if not norm(c.get('person')):
        return 0
    if is_caretaker(c):
        return CARETAKER_POINTS
    if c.get('same_as_owner'):
        return ROLE_POINTS['CEO_owner']
    return ROLE_POINTS.get(_role(c), OTHER_STAFF_POINTS)


def _personal_phone(c: dict, lead: dict) -> bool:
    """KPI 3: a number tied to the person, not the main line, and confirmed personal
    (mobile, or the page calls it Durchwahl/direkt). Other numbers next to a name are office lines."""
    pk = phone_key(c.get('phone'))
    return bool(pk) and pk != phone_key(lead.get('main_phone')) and c.get('phone_type') in ('mobile', 'direct_dial')


def _direct_email(c: dict, channels: list[dict]) -> bool:
    """A published personal e-mail of this person (channel row 'direct', confirmed). A guessed address never counts."""
    return any(x.get('kind') == 'email' and x.get('label') == 'direct' and x.get('contact_id') == c['id']
               and (x.get('status') or 'confirmed') == 'confirmed' for x in channels)


def _role_label(c: dict) -> str:
    if is_caretaker(c):
        return 'Hauswart/Hausmeister'
    lab = ROLE_LABEL.get(_role(c), 'Mitarbeiter')
    if c.get('same_as_owner') and c.get('role') != 'building_manager':
        lab = 'Inhaber/GF (zugleich Verwalter)' if c.get('role') in (None, '', 'CEO_owner') else f'{lab} (zugleich Verwalter)'
    return lab


def _access(an: dict, contacts: list[dict], channels: list[dict] | None = None) -> None:
    channels = channels or []
    lead = an['lead']
    named = [c for c in contacts if norm(c.get('person'))]
    types = list(an['segments'])
    for c in named:
        t = c.get('mgmt_type')
        if t in SEGMENTS and t not in types:
            types.append(t)
    types = [t for t in SEGMENTS if t in types] or ['unbekannt']
    office = bool(phone_key(lead.get('main_phone')) or norm(lead.get('general_email')))

    def entry_for(c, t):
        close = _closeness(c)
        personal = _personal_phone(c, lead)
        if personal:
            chan, chan_lab = CHANNEL_DIRECT, PHONE_LABEL.get(c.get('phone_type') or '', 'Direktnummer')
        elif _direct_email(c, channels):
            personal, chan, chan_lab = True, CHANNEL_DIRECT, 'E-Mail direkt'
        elif office or phone_key(c.get('phone')) or norm(c.get('email')):
            chan = CHANNEL_OFFICE
            chan_lab = 'Zentrale' if (phone_key(lead.get('main_phone')) or phone_key(c.get('phone'))) else 'E-Mail allgemein'
        else:
            chan, chan_lab = 0, 'kein Kontaktweg'
        resp = norm(c.get('responsibility'))
        label = f'{TYPE_LABEL[t]}: {_role_label(c)}' + (f', zuständig {resp}' if resp else '') + f', {chan_lab}'
        date_ = _iso(c.get('page_date')) or _iso(c.get('fetched_at')) or _iso(c.get('created_at'))
        return {'contact_id': c['id'], 'access': close + chan, 'closeness': close, 'channel': chan,
                'label': label, 'personal': personal,
                '_key': (is_decision(c), close + chan, bool(resp), personal, date_),   # decision makers always first
                '_contact': c}

    def empty_entry(t):
        chan = CHANNEL_OFFICE if office else 0
        lab = 'Zentrale' if phone_key(lead.get('main_phone')) else 'E-Mail allgemein' if office else 'kein Kontaktweg'
        return {'contact_id': None, 'access': chan, 'closeness': 0, 'channel': chan,
                'label': f'{TYPE_LABEL[t]}: keine Person, {lab}', 'personal': False,
                '_key': (False, chan, False, False, ''), '_contact': None}

    by_type: dict[str, dict] = {}
    contact_access: dict[str, int] = {}
    for t in types:
        cands = [entry_for(c, t) for c in named if c.get('mgmt_type') in (None, '', t)]
        for e in cands:
            contact_access[e['contact_id']] = max(contact_access.get(e['contact_id'], 0), e['access'])
        cands.sort(key=lambda e: e['contact_id'])
        cands.sort(key=lambda e: e['_key'], reverse=True)      # stable: ties keep id order
        by_type[t] = cands[0] if cands else empty_entry(t)

    best_type = max(types, key=lambda t: by_type[t]['_key'])  # max() keeps the first on ties
    best = by_type[best_type]
    an['types'] = types
    an['access_by_type'] = by_type
    an['contact_access'] = contact_access
    an['best_type'] = best_type
    an['best'] = best
    an['best_contact'] = best['_contact']
    an['access'] = best['access']
    an['access_label'] = best['label']
    bc = best['_contact']
    an['building_manager_found'] = bool(bc and not is_caretaker(bc)
                                        and (_role(bc) == 'building_manager' or bc.get('same_as_owner')))
    an['contacts'] = contacts


# ---------------------------------------------------------------- statuses, gaps, tier
def kpi_status(an: dict, kpi: int) -> str:
    """Cell status per KPI (PLAN 2.2). KPIs 3 and 4 live on the contacts table."""
    started = (an['lead'].get('research_status') or 'not_started') != 'not_started'
    if kpi in (3, 4):
        named = [c for c in an['contacts'] if norm(c.get('person'))]
        if kpi == 4 and named:
            return 'found'
        if kpi == 3 and any(_personal_phone(c, an['lead']) for c in named):
            return 'found'
        return 'not_published' if started else 'not_researched'
    if an['valid'].get(kpi):
        return 'found'
    facts = an['by_kpi'].get(kpi, [])
    if any(f['status'] == 'found_indirect' and not f.get('historical') for f in facts):
        return 'found_indirect'
    if any(f['status'] in ('found', 'found_indirect', 'not_published', 'rejected') or f.get('historical')
           for f in facts):
        return 'not_published'
    if facts or not started:
        return 'not_researched'
    return 'not_published'


def _gaps(an: dict) -> None:
    gaps = []
    for kpi in (5, 7, 8):
        if an['status'][kpi] in ('not_published', 'not_researched'):
            gaps.append(GAP_CONTRACT_RENEWED if kpi == 7 and an['contract_past_only'] else GAP_LABEL[kpi])
    if not an['building_manager_found']:
        gaps.append(GAP_BUILDING_MANAGER)
    if an.get('portfolio_flag'):
        gaps.append(an['portfolio_flag'])
    an['gaps'] = gaps
    an['research_gaps'] = ('Fragen: ' + ', '.join(gaps)) if gaps else ''


def context_source(f: dict) -> str:
    """Source label for context facts; third-party sources are always named (PLAN 2.2)."""
    v = f.get('v') or {}
    st = v.get('source_type')
    if st in (None, 'own_site'):
        return source_label(f)
    d = fmt_month(v.get('date') or f.get('evidence_date') or f.get('page_date'))
    if st == 'acquirer_site':
        who = f"{v.get('owner')}-Website" if v.get('owner') else 'Käufer-Website'
    else:
        who = norm(v.get('publisher')) or st
    return f"Quelle: {who}{', ' + d if d else ''}"


def context_summary(an: dict) -> dict:
    """Context KPIs 12-15 and the broker relation for the sheet and the call notes (0 Fit points)."""
    valid, lead = an['valid'], an['lead']
    dig = sorted(valid.get(12, []), key=lambda f: ('tool', 'process', 'wording').index(f['v'].get('kind') or 'wording'))
    cities = [lead.get('city')] if lead.get('city') else []
    for f in valid.get(13, []):
        c = norm(f['v'].get('city'))
        if c and c.casefold() not in {x.casefold() for x in cities}:
            cities.append(c)
    hq, parent = an.get('hq'), None
    rel = entity_relation(hq.get('entity'), lead.get('name'), lead.get('city'), hq.get('city')) if hq else None
    if rel == 'parent':
        # the Impressum names another legal entity (parent/holding): shown as Muttergesellschaft, not as an office
        parent = {'name': hq['entity'], 'postcode': hq.get('postcode'), 'city': hq.get('city'), 'url': hq.get('url')}
    elif rel == 'same' and norm(hq.get('city')) and hq['city'].casefold() not in {x.casefold() for x in cities}:
        cities.append(hq['city'])                  # same company, seat in another city
    own_key = _city_key(lead.get('city'))
    other, seen = [], set()
    for c in cities:
        k = _city_key(c)
        if k != own_key and not k.startswith(own_key + '-') and not own_key.startswith(k + '-') and k not in seen:
            seen.add(k)
            other.append(c)
    own = valid.get(14, [])
    vc = [f for f in own if f['v'].get('ownership') == 'vc_pe_owned']
    owner = (vc or own or [None])[0]
    events = sorted(valid.get(15, []), key=lambda f: str(f['v'].get('date') or ''), reverse=True)
    link = {}
    try:
        link = json.loads(lead.get('broker_link') or '{}')
    except (TypeError, ValueError):
        pass
    return {'digital': dig[0] if dig else None, 'digital_all': dig, 'cities': cities, 'hq': hq if rel == 'same' else None, 'parent': parent,
            'other_cities': other, 'owner': owner,
            'events': events, 'broker': lead.get('broker'), 'broker_state': broker_state(lead), 'broker_relation': lead.get('broker_relation'),
            'broker_link': link}


def sister_codes(db, lead: dict, contacts: list[dict] | None = None) -> list[str]:
    """Sister rule (21 Dec 2026): evidence codes that make the linked sister of a broker a likely manager.
    Only a lead whose broker_link has `broker_of` is looked at (else []). Codes: 'own_site' (firm named next to relation
    wording on the broker's own page), 'own_term' (non-boilerplate management term on the sister's own pages),
    'building_manager' (contact with that role). Address-, phone-, domain- and owner-only matches give no code.
    Cheap: the contact list is reused; the pages are read only for a `match` sister without a code so far."""
    try:
        link = json.loads(lead.get('broker_link') or '{}')
    except (TypeError, ValueError):
        return []
    bo = link.get('broker_of') if isinstance(link, dict) else None
    if not bo:
        return []
    codes = []
    if (bo.get('source') or ('own_site' if bo.get('url') else 'match')) == 'own_site':   # older links carry no source: a page url means own_site
        codes.append('own_site')
    if contacts is None:
        contacts = _load_contacts(db, lead['id'])
    if any(_role(c) == 'building_manager' for c in contacts):
        codes.append('building_manager')
    from .broker import own_page_term
    if own_page_term(db, lead['id']):
        codes.append('own_term')
    return codes


def likely_manager(lead: dict, dir_member: bool, sister: bool = False) -> bool:
    """Looks like a property manager: category, association member, management term in the name,
    name classifier (same rule as pipeline._likely_split), or sister of a broker with management evidence (`sister`,
    from sister_codes)."""
    from .discovery import MGMT_TERM_RX, fold
    return bool(sister or lead.get('category') in MANAGER_CATEGORIES or dir_member
                or MGMT_TERM_RX.search(fold(lead.get('name') or '')) or lead.get('name_label') == 'property_manager')


def forced_c(an: dict) -> str | None:
    """Reason a lead is always tier C (PLAN 2.4, 7 Dec 2026): leads owned by a VC- or
    private-equity-funded acquirer (they buy metering by tender). Brokers are tier D (8 Dec 2026)."""
    if any(f['v'].get('ownership') == 'vc_pe_owned' for f in an['valid'].get(14, [])):
        return 'vc_pe_owned'
    return None


def broker_state(lead: dict) -> str | None:
    """None (not a broker) | 'proven' | 'suspect'. A lead with the broker flag but no state yet counts as suspect
    until broker.classify_state has run (21 Dec 2026): only clear proof sends a broker to tier D."""
    if not lead.get('broker'):
        return None
    return 'proven' if lead.get('broker_state') == 'proven' else 'suspect'


def tier_d_reason(an: dict) -> str | None:
    """Tier D (8 Dec 2026; changed 21 Dec 2026): brokers with clear proof (state `proven`), and leads that are not
    property managers (do not look like one and no segment found). A suspect broker is scored like any lead.
    A VC/PE-owned lead stays C unless it is a proven broker (broker wins)."""
    if broker_state(an['lead']) == 'proven':
        return 'broker'
    if not an['segments'] and not likely_manager(an['lead'], an.get('dir_member', False), bool(an.get('sister_codes'))):
        return 'non_manager'
    return None


def _tier(an: dict) -> None:
    seg = bool(an['segments'])
    proven = broker_state(an['lead']) == 'proven'
    an['broker_state'] = broker_state(an['lead'])
    an['forced_c'] = None if proven else forced_c(an)          # a proven broker that is also VC/PE-owned stays tier D
    an['tier_d'] = None if an['forced_c'] else tier_d_reason(an)
    if an['forced_c']:
        an['tier'] = 'C'
    elif an['tier_d']:
        an['tier'] = 'D'
    elif seg and (an['meter_in_person'] or an['contract_hot']):
        an['tier'] = 'A'
    elif seg and an['fit'] >= 15:
        an['tier'] = 'B'
    else:
        an['tier'] = 'C'


# ---------------------------------------------------------------- public API
def access_by_type_json(an: dict) -> dict:
    return {t: {'contact_id': e['contact_id'], 'access': e['access'], 'label': e['label'],
                'closeness': e['closeness'], 'channel': e['channel']}
            for t, e in an['access_by_type'].items()}


def score_lead(db, lead_id: str, today: date | None = None, commit: bool = True) -> dict:
    """Compute Fit, Access, tier, research gaps and call notes for one lead; upsert `scores`."""
    from .notes import build_notes
    an = analyse(db, lead_id, today)
    notes = build_notes(an)
    out = {'lead_id': lead_id, 'tier': an['tier'], 'fit': an['fit'], 'fit_breakdown': an['fit_breakdown'],
           'access': an['access'], 'access_label': an['access_label'],
           'access_by_type': access_by_type_json(an),
           'building_manager_found': int(an['building_manager_found']),
           'research_gaps': an['research_gaps'], 'call_notes': notes}
    db.execute('''INSERT INTO scores(lead_id, tier, fit, fit_breakdown, access, access_label, access_by_type,
                                     building_manager_found, research_gaps, call_notes, scored_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(lead_id) DO UPDATE SET tier=excluded.tier, fit=excluded.fit,
                    fit_breakdown=excluded.fit_breakdown, access=excluded.access,
                    access_label=excluded.access_label, access_by_type=excluded.access_by_type,
                    building_manager_found=excluded.building_manager_found,
                    research_gaps=excluded.research_gaps, call_notes=excluded.call_notes,
                    scored_at=excluded.scored_at''',
               (lead_id, out['tier'], out['fit'], out['fit_breakdown'], out['access'], out['access_label'],
                jdump(out['access_by_type']), out['building_manager_found'], out['research_gaps'],
                notes, now()))
    if commit:
        db.commit()
    return out


def score_all(db, today: date | None = None, batch: str | None = None, sample: str | None = None) -> dict:
    """Score every non-excluded lead (optionally one batch / research sample). Returns counts per tier."""
    sql, args = 'SELECT id FROM leads WHERE excluded IS NULL', ()
    if batch is not None:
        sql, args = sql + ' AND batch = ?', (batch,)
    if sample is not None:
        sql, args = sql + ' AND sample = ?', (*args, sample)
    counts = {t: 0 for t in TIERS}
    for r in rows(db, sql + ' ORDER BY id', args):
        counts[score_lead(db, r['id'], today, commit=False)['tier']] += 1
    db.commit()
    return counts
