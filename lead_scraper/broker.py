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
Brokers stay tier C whatever the relation (score.forced_c). The deep pass search adds a sister
firm from the web for brokers still `broker_only` (7b, lighter search for forced tier C).
"""
from __future__ import annotations

import json
import re

from .core import domain, ident, jdump, norm, now, phone_key, rows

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
                              'city': lead.get('city'), 'evidence': sister['evidence'], 'url': sister['url']}
        db.execute('UPDATE leads SET broker_link=? WHERE id=?', (jdump(blink), sister['lead_id']))
    db.execute('UPDATE leads SET broker_relation=?, broker_link=?, updated_at=? WHERE id=?',
               (relation, jdump(link), now(), lead_id))
    if commit:
        db.commit()
    return {'lead_id': lead_id, 'relation': relation, 'sister': sister and sister['name']}


def run(db, lead_ids) -> dict:
    res = [run_lead(db, i, commit=False) for i in lead_ids]
    db.commit()
    res = [r for r in res if r['relation']]
    return {'brokers': len(res), **{k: sum(r['relation'] == k for r in res)
                                    for k in ('broker_pm_arm', 'broker_sister_pm', 'broker_only')}}
