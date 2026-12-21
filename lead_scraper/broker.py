"""Broker relation (PLAN 5.1 step 6b, flag B; added 7 Dec 2026). Code only, no model call.

For every lead flagged `broker` (by name, name classifier or website check):
- `broker_pm_arm`: the broker manages property itself (a residential segment or a building
  manager was extracted from its pages).
- `broker_sister_pm`: a sister management firm, from relation wording on the broker's own pages
  ("Schwesterunternehmen X Hausverwaltung GmbH") or another lead with the same domain, phone,
  street address, or owner/managing director in the same city. Linked both ways; the sister
  firm is its own lead and scored normally. A sister named on the page but not in the database
  is added as a lead (source `broker_sister`).
- `broker_only`: neither.
The flag is a candidate only. `classify_state` (21 Dec 2026, rule R9, PLAN 2.4) sets `broker_state`:
`proven` (clear proof: tier D, all KPIs kept) or `suspect` (scored like any lead, light Deep round
first). The deep pass search adds a sister firm from the web for brokers still `broker_only`.
A lead with `broker` set and `broker_state` NULL counts as suspect until classified.
"""
from __future__ import annotations

import json
import re

from .core import domain, ident, jdump, norm, now, phone_key, rows

RULE = 'R9'
OWN_KINDS = ('home', 'services', 'about', 'tenant', 'team', 'kontakt', 'ansprechpartner')
SKIP_KINDS = ('search', 'news', 'job', 'privacy', 'pdf')
TEXT_MIN = 1500                 # characters of own-page text: below this the pages were not really read
# Management wording (not "Verwaltung" in general): WEG-/Haus-/Miet-/Immobilien-/Sondereigentumsverwaltung, §34c Abs.1 Nr.4
E34 = re.compile(r'wohnimmobilienverwalter|verwalter\s+von\s+wohnungseigentum|34\s*c\s*(?:abs\.?\s*1\s*)?(?:satz\s*1\s*)?nr\.?\s*4|'
                 r'wohnungseigentumsverwalter', re.I)
TERM = re.compile(r'\b(?:WEG|Haus|Miet|Sondereigentums?|Wohnungseigentums?|Immobilien)[\s-]?[Vv]erwaltung(?!s-?\w*\s*(?:GmbH|UG|AG|KG))|'
                  r'Hausverwalter|\bWEG-Verwalt\w+|Mietverwalt\w+|Sondereigentumsverwalt\w+|'
                  r'Verwaltung von (?:Wohn|Mehrfamilien|Eigentum)\w*', re.I)
# Boilerplate and referral wording: not a management arm.
EXC = re.compile(
    r'kreisverwaltung|stadtverwaltung|datenverwaltung|verwaltung der inserate|verwaltung(?:s)?[- ]?gmbh|'
    r'mietverwaltung f(?:ü|u)r verk(?:ä|a)ufer|vermitteln\s+(?:wir\s+)?kontakte|'
    r'arbeiten?\s+(?:wir\s+)?(?:eng\s+)?mit\b.{0,60}zusammen|kooperation|partner(?:unternehmen)?\b|empfehlen|'
    r'vermitteln wir (?:sie )?(?:an|zu)|schwester|tochter|cookie|datenschutz|kundenverwaltung|benutzerverwaltung|'
    r'passwortverwaltung|vermögensverwaltung|verwaltungsrecht|verwaltungsgericht|bauverwaltung|gemeindeverwaltung|'
    r'zeitverwaltung|an (?:eine|die|unsere)n? (?:hausverwaltung|verwaltung)|zur hausverwaltung|ihre?r? hausverwaltung|'
    r'ihre verwaltung|der hausverwaltung|kontaktieren sie (?:ihre|die)|hausverwaltung (?:ihres|des)', re.I)
JOBS = re.compile(r'stellenangebot|bewerb|karriere|wir suchen|m/w/d|\(w/m/d\)', re.I)
STRONG_QUOTE = re.compile(r'makler|vermittl|verkauf von|immobilienverkauf|vermarktung', re.I)
WEAK_QUOTE = re.compile(r'verkauf|vermietung|kauf|immobilien', re.I)
MGMT_CODES = ('kpi1', 'kpi2', 'kpi8', 'building_manager', 'cat_pm', 'name_mgmt', 'mgmt_term')

GENERIC_HOSTS = re.compile(r'facebook|instagram|immobilienscout|immowelt|jimdo|wix|google|t-online|gmx|web\.de|ebay')
RELATION = re.compile(r'schwester\w*|partnerunternehmen|partnerfirma|tochter\w*|verbundene[snr]? unternehmen|'
                      r'unsere hausverwaltung|die verwaltung (?:übernimmt|erfolgt durch)|verwaltet durch|'
                      r'für die verwaltung', re.I)
# Name words start with a capital (no re.I: it would let "übernimmt unser" into the name).
MGMT_FIRM = re.compile(
    r'(?P<name>(?:[A-ZÄÖÜ0-9][\w&.\-]*\s){0,4}(?:[A-ZÄÖÜ][\w&.\-]*)?(?i:hausverwaltung|immobilienverwaltung|'
    r'verwaltungs\w*|weg-verwaltung|mietverwaltung|property management|objektverwaltung)'
    r'(?:\s[A-ZÄÖÜ0-9&][\w&.\-]*){0,3}?\s'
    r'(?:GmbH(?: & Co\. KG)?|UG(?: \(haftungsbeschränkt\))?|KG|AG|e\.\s?K\.|GbR|OHG))')
NEAR = 120                     # relation word and firm name within this many characters


def _person_key(name: str | None) -> str:
    n = re.sub(r'\b(dr|prof|dipl|ing|kfm|mba|ll\.?m)\b\.?', ' ', norm(name).casefold())
    return ' '.join(re.sub(r'[^a-zäöüß ]', ' ', n).split())


def _street_key(street, postcode) -> str:
    s = re.sub(r'str(\.|aße|asse)\b', 'str', norm(street).casefold())
    return f"{re.sub(r'[^a-z0-9äöüß]', '', s)}|{postcode}" if street and postcode else ''


def _has_pm_arm(db, lead_id: str):
    seg = rows(db, "SELECT kpi, quote, url FROM facts WHERE lead_id=? AND kpi=2 AND status='found' LIMIT 1", (lead_id,))
    if seg:
        return {'evidence': seg[0]['quote'], 'url': seg[0]['url'], 'kind': 'segment'}
    bm = rows(db, "SELECT person, quote, url FROM contacts WHERE lead_id=? AND role='building_manager' LIMIT 1", (lead_id,))
    if bm:
        return {'evidence': bm[0]['quote'], 'url': bm[0]['url'], 'kind': 'building_manager'}
    return None


def named_sisters(lead: dict, pages: list[dict]) -> list[dict]:
    """Management firms named next to relation wording on the broker's own pages."""
    from .checks import _name_tokens
    from .discovery import fold
    own = norm(lead.get('name')).casefold()
    toks = _name_tokens(lead.get('name'))
    out, seen = [], set()
    for p in pages:
        blocks = json.loads(p.get('blocks_json') or '[]')
        if p.get('kind') == 'search':          # another site: only if it names this broker
            text = ' ' + re.sub(r'[^a-z0-9]+', ' ', fold(' '.join(b['text'] for b in blocks))) + ' '
            if not toks or not all(f' {t} ' in text for t in toks[:2]):
                continue
        for b in blocks:
            t = b['text']
            rels = [m.start() for m in RELATION.finditer(t)]
            if not rels:
                continue
            for m in MGMT_FIRM.finditer(t):
                name = norm(m.group('name')).strip(' ,.;:')
                name = re.sub(r'^(?:(?:unser\w*|ihre?|die|der|das|dem|den|partner\w*|schwester\w*|tochter\w*|'
                              r'verbundene\w*)\s+)+', '', name, flags=re.I)
                k = name.casefold()
                if k in seen or k == own or own and own in k and len(k) - len(own) < 4:
                    continue
                if min(abs(m.start() - r) for r in rels) > NEAR:
                    continue
                seen.add(k)
                a, z = max(0, m.start() - 100), min(len(t), m.end() + 60)
                out.append({'name': name, 'quote': norm(t[a:z]), 'url': p['url'], 'page_id': p['id']})
    return out


def matching_leads(db, lead: dict) -> list[tuple[dict, str]]:
    """Other non-broker leads sharing domain, phone, street address or owner (same city)."""
    others = rows(db, 'SELECT id, name, website, main_phone, street, postcode, city, broker FROM leads '
                      "WHERE id != ? AND excluded IS NULL AND (broker IS NULL OR broker = '')", (lead['id'],))
    dom = domain(lead.get('website'))
    dom = '' if GENERIC_HOSTS.search(dom) else dom
    ph = phone_key(lead.get('main_phone'))
    st = _street_key(lead.get('street'), lead.get('postcode'))
    owners = {_person_key(r['person']) for r in rows(
        db, "SELECT person FROM contacts WHERE lead_id=? AND role='CEO_owner'", (lead['id'],))} - {''}
    out = []
    for o in others:
        why = None
        if dom and domain(o['website']) == dom:
            why = f'gleiche Domain {dom}'
        elif ph and phone_key(o['main_phone']) == ph:
            why = f"gleiche Telefonnummer {lead.get('main_phone')}"
        elif st and _street_key(o['street'], o['postcode']) == st:
            why = f"gleiche Adresse {lead.get('street')}, {lead.get('postcode')}"
        elif owners and norm(o['city']).casefold() == norm(lead.get('city')).casefold():
            theirs = {_person_key(r['person']) for r in rows(
                db, "SELECT person FROM contacts WHERE lead_id=? AND role='CEO_owner'", (o['id'],))}
            same = owners & theirs
            if same:
                why = f'gleiche/r Inhaber/GF ({sorted(same)[0].title()})'
        if why:
            out.append((o, why))
    return out


def _find_lead_by_name(db, name: str):
    k = norm(name).casefold()
    for r in rows(db, 'SELECT id, name, website, city FROM leads WHERE excluded IS NULL'):
        if norm(r['name']).casefold() == k:
            return r
    return None


def run_lead(db, lead_id: str, commit: bool = True) -> dict:
    lead = rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))[0]
    if not lead.get('broker'):
        return {'lead_id': lead_id, 'relation': None}
    link = json.loads(lead.get('broker_link') or '{}')
    link.pop('sister', None)
    arm = _has_pm_arm(db, lead_id)
    sister = None
    pages = rows(db, 'SELECT id, url, kind, blocks_json FROM pages WHERE lead_id=?', (lead_id,))
    named = named_sisters(lead, pages)
    if named:
        n = named[0]
        found = _find_lead_by_name(db, n['name'])
        if not found:                                  # not yet a lead: added, researched like any other
            sid = ident('broker_sister', lead_id, n['name'])
            db.execute('INSERT OR IGNORE INTO leads(id,name,city,state,source,batch,wave,sample,updated_at) '
                       'VALUES(?,?,?,?,?,?,?,?,?)',
                       (sid, n['name'], lead.get('city'), lead.get('state'), 'broker_sister', lead.get('batch'),
                        lead.get('wave'), lead.get('sample'), now()))
            found = {'id': sid, 'name': n['name'], 'website': None, 'city': lead.get('city')}
        sister = {'lead_id': found['id'], 'name': found['name'], 'website': found.get('website'),
                  'city': found.get('city'), 'evidence': n['quote'], 'url': n['url'], 'source': 'own_site'}
    else:
        m = matching_leads(db, lead)
        if m:
            o, why = m[0]
            sister = {'lead_id': o['id'], 'name': o['name'], 'website': o['website'], 'city': o['city'],
                      'evidence': why, 'url': None, 'source': 'match'}
    relation = 'broker_pm_arm' if arm else 'broker_sister_pm' if sister else 'broker_only'
    if arm:
        link['pm_arm'] = arm
    if sister:
        link['sister'] = sister
        back = rows(db, 'SELECT broker_link FROM leads WHERE id=?', (sister['lead_id'],))
        blink = json.loads((back[0]['broker_link'] if back else None) or '{}')
        blink['broker_of'] = {'lead_id': lead_id, 'name': lead['name'], 'website': lead.get('website'),
                              'city': lead.get('city'), 'evidence': sister['evidence'], 'url': sister['url'],
                              'source': sister['source']}
        db.execute('UPDATE leads SET broker_link=? WHERE id=?', (jdump(blink), sister['lead_id']))
    db.execute('UPDATE leads SET broker_relation=?, broker_link=?, updated_at=? WHERE id=?',
               (relation, jdump(link), now(), lead_id))
    st = classify_state(db, lead_id, commit=False)
    if commit:
        db.commit()
    return {'lead_id': lead_id, 'relation': relation, 'sister': sister and sister['name'], 'state': st['state']}


def run(db, lead_ids) -> dict:
    res = [run_lead(db, i, commit=False) for i in lead_ids]
    db.commit()
    res = [r for r in res if r['relation']]
    return {'brokers': len(res), **{k: sum(r['relation'] == k for r in res)
                                    for k in ('broker_pm_arm', 'broker_sister_pm', 'broker_only')},
            'proven': sum(r['state'] == 'proven' for r in res), 'suspect': sum(r['state'] == 'suspect' for r in res)}


def own_page_term(db, lead_id: str) -> bool:
    """Sister rule (b): a non-boilerplate management term on the lead's OWN pages (OWN_KINDS only; impressum,
    privacy, news, job, search and pdf pages never count; blocks with referral/boilerplate or job wording are skipped)."""
    for p in rows(db, 'SELECT kind, blocks_json FROM pages WHERE lead_id=?', (lead_id,)):
        if p['kind'] not in OWN_KINDS:
            continue
        for b in json.loads(p['blocks_json'] or '[]'):
            t = b['text']
            if TERM.search(t) and not EXC.search(t) and not JOBS.search(t):
                return True
    return False


def evaluate_state(db, lead_id: str) -> dict:
    """Broker state by rule R9 (PLAN 2.4), code only. `proven` needs: no management evidence (KPI 1/2/8 found, building
    manager contact, category property_management/housing_cooperative, management term in the name or non-boilerplate
    management term on own pages), own-page text >= TEXT_MIN, and a strong broker word in the name or the flag quote,
    or a weak quote with no "Verwaltung" wording on the own pages. Everything else flagged is `suspect`. Recomputed on every
    call, so proven falls back to suspect when evidence appears later. Not a broker: state stays NULL.
    Read-only (works on a read-only connection); classify_state writes the result."""
    from .discovery import BROKER_RX, MGMT_TERM_RX, fold
    lead = rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))[0]
    if not lead.get('broker'):
        return {'lead_id': lead_id, 'state': None, 'codes': []}
    codes = []
    for r in rows(db, "SELECT DISTINCT kpi FROM facts WHERE lead_id=? AND kpi IN (1,2,8) "
                      "AND status IN ('found','found_indirect')", (lead_id,)):
        codes.append(f"kpi{r['kpi']}")
    if rows(db, "SELECT 1 FROM contacts WHERE lead_id=? AND role='building_manager' LIMIT 1", (lead_id,)):
        codes.append('building_manager')
    if lead.get('category') in ('property_management', 'housing_cooperative'):
        codes.append('cat_pm')
    name = fold(lead.get('name'))
    if MGMT_TERM_RX.search(name):
        codes.append('name_mgmt')
    try:
        quote = (json.loads(lead.get('broker_link') or '{}').get('flag_evidence') or {}).get('quote') or ''
    except (TypeError, ValueError):
        quote = ''
    verw = term = text_len = 0
    for p in rows(db, 'SELECT kind, blocks_json FROM pages WHERE lead_id=?', (lead_id,)):
        kind = p['kind']
        if kind in SKIP_KINDS:
            continue
        for b in json.loads(p['blocks_json'] or '[]'):
            t = b['text']
            text_len += len(t)
            if kind == 'impressum' and E34.search(t):
                term += 1
            if kind in OWN_KINDS and not EXC.search(t) and not JOBS.search(t):
                if re.search(r'verwalt', t, re.I):
                    verw += 1
                if TERM.search(t):
                    term += 1
    if term:
        codes.append('mgmt_term')
    mgmt = bool(codes)
    name_strong = bool(BROKER_RX.search(name))
    quote_strong = bool(STRONG_QUOTE.search(quote))
    weak_ok = bool(WEAK_QUOTE.search(quote)) and not verw and not re.search(r'verwalt', quote, re.I)
    text_ok = text_len >= TEXT_MIN
    proven = not mgmt and text_ok and (name_strong or quote_strong or weak_ok)
    if proven:
        codes = [c for c, ok in (('name_strong', name_strong), ('quote_strong', quote_strong),
                                 ('quote_weak_noverw', weak_ok and not quote_strong)) if ok]
    else:
        if not text_ok:
            codes.append('thin_pages')
        if not (name_strong or quote_strong or weak_ok):
            codes.append('no_strong_word')
    return {'lead_id': lead_id, 'state': 'proven' if proven else 'suspect', 'codes': codes}


def classify_state(db, lead_id: str, commit: bool = True) -> dict:
    """evaluate_state plus write of `broker_state` and `broker_evidence` (JSON: rule R9, date, codes)."""
    res = evaluate_state(db, lead_id)
    state, codes = res['state'], res['codes']
    if state is None:
        return res
    db.execute('UPDATE leads SET broker_state=?, broker_evidence=?, updated_at=? WHERE id=?',
               (state, jdump({'rule': RULE, 'date': now()[:10], 'codes': codes}), now(), lead_id))
    if commit:
        db.commit()
    return res
