"""Context KPIs from the crawled pages, code only, no model call (PLAN 5.1 step 6c; added 7 Dec 2026).

- KPI 12 Digitalisation affinity: tools (portal, app, casavi ...), processes (online owners' meeting,
  e-invoice ...), marketing wording (Digitalisierung, Innovation). Flag and call note, 0 Fit points.
- KPI 13 Cities active: office addresses outside the lead's own city on Impressum, contact,
  home and Standorte pages. Field and call note, 0 points, not a size proxy.
- KPI 14 Ownership: parent wording ("Ein Unternehmen der ...", "Teil der ... Gruppe") and the
  VC/PE acquirer list (PLAN 4.2). `vc_pe_owned` forces tier C (score.forced_c).

Facts are written with pass='context' and replaced on every run. Web search adds third-party
evidence for the same KPIs in the deep pass (7b/7d).
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from .core import ident, jdump, norm, now, rows

PASS = 'context'

# ---------------------------------------------------------------- acquirer list (PLAN 4.2)
# VC- or PE-funded acquirers of Hausverwaltungen. They usually buy metering by tender (7 Dec 2026).
# Every entry carries its source (mistake 17). Aliases are exact: "Theo" alone is a first name
# ("Wohnungsunternehmen Theo Urbach", a receptionist called Theo), so only "hallo theo" counts.
ACQUIRERS = [
    {'name': 'Buena', 'funding': 'vc', 'alias': r'\bbuena\b(?!\s*vista)',
     'source': 'https://www.buena.com/en/succession',
     'firms': [
         {'name': 'Krasemann Hausverwaltung', 'match': r'\bkrasemann\b',
          'source': 'https://kpmg-law.de/en/kpmg-law-advises-on-the-sale-of-krasemann-hausverwaltung-to-buena/'},
         {'name': 'Verwaltung Runkel', 'match': r'\brunkel\b',
          'source': 'https://buena.com/en/nachfolge/verwaltung-runkel'},
     ]},
    {'name': 'hallo theo', 'funding': 'vc', 'alias': r'\bhallo\s*theo\b',
     'source': 'https://proptechconnect.com/german-proptech-hallo-theo-raises-e10m-for-its-property-management-solution/',
     'firms': []},
    {'name': 'Erste Hausverwaltung (Odevo)', 'funding': 'pe', 'alias': r'\berste\s+hausverwaltung\b|\bodevo\b',
     'source': 'https://freshfields.com/en/our-thinking/news/news-search/2024/12/market-entry-in-germany-freshfields-advises-odevo-on-its-acquisition-of-erste-hausverwaltung',
     'since': '2024-12', 'firms': []},
    {'name': 'COTINGA Group', 'funding': 'pe', 'alias': r'\bcotinga\b',
     'source': 'https://cotinga.com/',
     'firms': [{'name': n, 'match': rx, 'source': 'https://cotinga.com/'} for n, rx in [
         ('Friesecke', r'\bfriesecke\b'), ('Heye', r'\bheye\b'), ('Janus REO', r'\bjanus\s+reo\b'),
         ('Renkes', r'\brenkes\b'), ('Stennmanns', r'\bstennmanns\b'), ('PASS', r'\bpass\s+(?:immobilien|hausverwaltung|gmbh)'),
         ('Frohling', r'\bfrohling\b')]]},
]

# Parent wording: "Ein Unternehmen der X", "Teil der X Gruppe", "Tochter(gesellschaft) der X",
# "gehört zur X". Not "persönlich haftende Gesellschafterin" (the GmbH of a GmbH & Co. KG).
PARENT_RX = re.compile(
    r'(?:ein unternehmen der|ein unternehmen von|(?:ist|als) (?:ein )?teil der|teil von|'
    r'tochter(?:gesellschaft|unternehmen)? (?:der|des|von)|mitglied der|gehört zur|gehört zu)\s+'
    r'(?P<owner>[A-ZÄÖÜ0-9][\w&.\-–]*(?:\s+[A-ZÄÖÜ0-9&][\w&.\-–]*){0,5})', re.I)
GROUP_WORD = re.compile(r'gruppe|group|holding|unternehmensgruppe|firmengruppe|\bgmbh\b|\bag\b|finanzholding|konzern', re.I)
PARENT_PAGES = ('impressum', 'about', 'home', 'kontakt')

# ---------------------------------------------------------------- digitalisation (KPI 12)
DIGITAL = {
    'tool': re.compile(
        r'casavi|facilioo|allthings|(?:eigentümer|mieter|kunden|online|service)-?portal\w*|'
        r'(?:mieter|eigentümer|kunden)-?apps?\b|\bapps?\b.{0,30}(?:mieter|eigentümer|vermieter|hausverwaltung)|'
        r'mobile (?:hausverwaltung|verwaltung)', re.I),
    'process': re.compile(
        r'(?:online|digitale|virtuelle|hybride?)[\s-]*(?:eigentümer)?versammlung\w*|'
        r'digitale (?:rechnungs|beleg)\w*|papierlos\w*|\be-rechnung\w*|digitale (?:akte|verwaltung|kommunikation)\w*|'
        r'elektronische (?:akte|belegprüfung)|online-?abstimmung\w*|digitale[nr]? (?:schaden|mängel)\w*meldung', re.I),
    'wording': re.compile(r'digitalisier\w*|innovati\w*|\bdigital(?:e[nrs]?)?\b|proptech|zukunftsorientiert\w*', re.I),
}
SKIP_PAGE = re.compile(r'datenschutz|privacy|cookie|agb|nutzungsbedingungen', re.I)
SKIP_BLOCK = re.compile(r'cookie|datenschutz|google analytics|einwilligung', re.I)
MAX_DIGITAL = 6                       # evidence kept per lead (tools and processes first)

# ---------------------------------------------------------------- offices (KPI 13)
CITY_RX = re.compile(r'\b(?P<plz>\d{5})\s+(?P<city>(?:Bad |Sankt |St\. )?[A-ZÄÖÜ][a-zäöüß]+'
                     r'(?:-[A-ZÄÖÜ][a-zäöüß]+|\s(?:an der|am|im|in der|bei|ob der|a\.\s?d\.)\s[A-ZÄÖÜ][a-zäöüß]+)?)')
OFFICE_WORD = re.compile(r'büro|niederlassung|standort|geschäftsstelle|filiale|zweigstelle|kundencenter|'
                         r'servicebüro|vertretung|office|tel\.?|telefon', re.I)
OFFICE_URL = re.compile(r'standort|niederlassung|filiale|buero|büro|kontakt|impressum|offices|locations', re.I)
OFFICE_PAGES = ('impressum', 'kontakt', 'home', 'about', 'ansprechpartner')
NOT_OFFICE = re.compile(r'amtsgericht|registergericht|aufsichtsbehörde|kammer|verbraucherschlichtung|'
                        r'schlichtungsstelle|finanzamt|datenschutz|einwillig|investors|bank|iban|bafin|versicher|haftpflicht|'
                        r'webdesign|umsetzung|realisation|konzeption|gestaltung|hosting|programmierung|'
                        r'baujahr|wohnfläche|bürofläche|gewerbeimmobilie|kaltmiete|zimmer|m²|exposé|zu verkaufen', re.I)


def _blocks(page):
    return json.loads(page.get('blocks_json') or '[]')


def _city_key(city: str | None) -> str:
    return norm(city or '').casefold().replace('ß', 'ss')


def _fact(lead_id, kpi, value, page, block, quote, status='found', reason=None):
    return {'id': ident(lead_id, PASS, kpi, page['id'], block['id'], jdump(value)), 'lead_id': lead_id, 'kpi': kpi,
            'value': value, 'status': status, 'page_id': page['id'], 'url': page['url'], 'block_id': block['id'],
            'quote': quote, 'reason': reason, 'evidence_date': page.get('page_date')}


def _snip(text: str, m: re.Match, width: int = 160) -> str:
    a, b = max(0, m.start() - width // 2), min(len(text), m.end() + width // 2)
    return norm(text[a:b])


# ---------------------------------------------------------------- signals
def digital_facts(lead: dict, pages: list[dict]) -> list[dict]:
    found, seen = [], set()
    for kind in ('tool', 'process', 'wording'):
        for p in pages:
            if p.get('kind') == 'search' or SKIP_PAGE.search(p['url']):
                continue
            for b in _blocks(p):
                t = b['text']
                if SKIP_BLOCK.search(t):
                    continue
                for m in DIGITAL[kind].finditer(t):
                    term = norm(m.group(0)).casefold()
                    if term in seen:
                        continue
                    seen.add(term)
                    found.append(_fact(lead['id'], 12, {'digital': True, 'kind': kind, 'term': norm(m.group(0)),
                                                        'source_type': 'own_site'}, p, b, _snip(t, m)))
    return found[:MAX_DIGITAL]


def office_facts(lead: dict, pages: list[dict]) -> list[dict]:
    home = _city_key(lead.get('city'))
    out, seen = [], set()
    for p in pages:
        if p.get('kind') == 'search' or not (p.get('kind') in OFFICE_PAGES or OFFICE_URL.search(p['url'])):
            continue
        standort_page = bool(re.search(r'standort|niederlassung|filiale|offices|locations', p['url'], re.I))
        for b in _blocks(p):
            t = b['text']
            if NOT_OFFICE.search(t) or not (standort_page or OFFICE_WORD.search(t)):
                continue
            for m in CITY_RX.finditer(t):
                c = _city_key(m.group('city'))
                if not c or c == home or c.startswith((home + ' ', home + '-')) or c in seen:
                    continue
                seen.add(c)
                out.append(_fact(lead['id'], 13, {'city': m.group('city'), 'postcode': m.group('plz'),
                                                  'source_type': 'own_site'}, p, b, _snip(t, m)))
    return out


LEGAL_FORM = re.compile(r'\b(?:GmbH|mbH|e\.\s?K\.|eG|AG|KG|UG|OHG|GbR|SE)\b|Sitz|Anschrift|Geschäftssitz|Hauptsitz|Verantwortlich', re.I)
HQ_SKIP = re.compile(r'gehostet|hosting|host(?:ed|er)|ionos|strato|prüfungsverband|verband|digital|agentur|design|'
                     r'entwicklung|technische umsetzung|datenschutzbeauftragt|streitbeilegung|schlichtung', re.I)
HQ_BRANCH = re.compile(r'niederlassung|filiale|zweigstelle|\boffice\b|büro|standort', re.I)
STREET_RX = re.compile(r'([A-ZÄÖÜ][\wäöüß.\- ]{2,40}?\s\d+\s?[a-z]?)\s*[,·|\n]?\s*$')


ENTITY_FORM = re.compile(r'(?:GmbH\s*&\s*Co\.?\s*(?:KG|OHG)|GmbH|mbH|\bAG|\bSE|\beG|\be\.\s?K\.|\bKG|\bUG(?:\s*\(haftungsbeschränkt\))?'
                         r'|\bOHG|\bGbR|\bAöR)(?=[\s,.;:·|]|$)', re.I)
ENTITY_LEAD = re.compile(r'^(?:impressum|angaben\s+gemäß\s+§\s*5\s*(?:tmg|ddg)|angaben\s+gem\.?\s+§\s*5|anbieter|'
                         r'verantwortlich|betreiber|firma|sitz|inhaber)\W*', re.I)


def entity_name(text: str, before: int | None = None) -> str | None:
    """Company name with legal form from an Impressum block (the part before the address), trimmed; None if absent."""
    t = text[:before] if before is not None else text
    m = ENTITY_FORM.search(t)
    if not m:
        return None
    pre = re.split(r'[·|\n]|\s[–-]\s|:\s', t[:m.end()])[-1]
    pre = re.split(r'\bc/o\b', pre, flags=re.I)[-1]          # 'Name c/o Firma GmbH' -> the company
    pre = re.sub(r'\s+', ' ', pre).strip(' ,;·|')
    for _ in range(3):
        pre = ENTITY_LEAD.sub('', pre).strip()
    pre = ' '.join(pre.split(' ')[-7:])
    return pre if len(pre) >= 4 else None


GENERIC_WORDS = {'immobilien', 'immobilie', 'immobilienverwaltung', 'immobilienverwaltungen', 'verwaltung',
                 'hausverwaltung', 'hausverwaltungen', 'gmbh', 'mbh', 'gesellschaft', 'management', 'property',
                 'properties', 'real', 'estate', 'deutschland', 'germany', 'holding', 'gruppe', 'group', 'und',
                 'co', 'kg', 'ag', 'se', 'eg', 'ek', 'ohg', 'gbr', 'ug', 'haftungsbeschrankt', 'inh', 'inhaber',
                 'der', 'die', 'das', 'von', 'zu', 'the', 'service', 'services', 'wohnungsbau', 'wohnungen',
                 'wohnen', 'verwalter', 'verwalten', 'unternehmen', 'unternehmensgruppe', 'gmbhco', 'e', 'k',
                 'hausverwalter', 'bestandsverwaltung', 'objektverwaltung', 'wohnungsverwaltung', 'partner',
                 'beteiligung', 'beteiligungen', 'verwaltungsgesellschaft', 'konzern', 'sondereigentumsverwaltung',
                 'weg', 'weg-verwaltung', 'asset', 'facility', 'invest', 'immo', 'international', 'europe'}
CITY_WORDS = {'hamburg', 'koln', 'koeln', 'dusseldorf', 'duesseldorf', 'essen', 'frankfurt', 'berlin', 'munchen',
              'muenchen', 'stuttgart', 'bonn', 'dortmund', 'bochum', 'duisburg', 'leipzig', 'dresden', 'hannover',
              'bremen', 'nurnberg', 'nuernberg', 'wuppertal', 'bielefeld', 'munster', 'muenster', 'mainz',
              'wiesbaden', 'kiel', 'lubeck', 'luebeck', 'rostock', 'mannheim', 'karlsruhe', 'oberhausen', 'neuss',
              'krefeld', 'leverkusen', 'aachen', 'gelsenkirchen', 'mulheim', 'bergisch', 'gladbach', 'am', 'main',
              'rhein', 'ruhr', 'nord', 'sud', 'west', 'ost'}
HOLDING_WORDS = {'holding', 'gruppe', 'group', 'beteiligung', 'beteiligungen', 'konzern', 'verwaltungsgesellschaft'}


def _fold_tokens(text: str) -> list[str]:
    t = (text or '').lower().replace('ß', 'ss')
    t = unicodedata.normalize('NFKD', t)
    t = ''.join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r'\be\.\s?k\.', 'ek', t)
    return [x for x in re.split(r'[^a-z0-9]+', t) if x]


def same_entity(entity: str | None, lead_name: str | None, lead_city: str | None = None) -> bool:
    """True when the Impressum entity is the lead's own company, False when it is a parent / holding.
    Unknown or sole-trader entities (e.K., Inhaber, GbR) count as the same: the seat is the person's own."""
    if not entity or not norm(lead_name):
        return True
    if re.search(r'\be\.\s?K\.|\bGbR\b|\binh\.|\binhaber', entity, re.I):
        return True
    skip = GENERIC_WORDS | CITY_WORDS | set(_fold_tokens(lead_city))
    et_all, lt_all = _fold_tokens(entity), _fold_tokens(lead_name)
    et = [x for x in et_all if x not in skip and not x.isdigit()]
    lt = [x for x in lt_all if x not in skip and not x.isdigit()]
    if not et or not lt:
        return True
    lead_holding = any(t.startswith(h) for t in lt_all for h in HOLDING_WORDS)
    if (set(et_all) & HOLDING_WORDS) and not lead_holding:
        return False

    def close(a, b):
        return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))
    if any(close(a, b) for a in et for b in lt):
        return True
    ent_words = [x for x in et_all if x not in {'gmbh', 'mbh', 'ag', 'se', 'kg', 'co', 'eg', 'ug', 'ohg', 'und'}]

    def spells(tok: str, words: list[str], used: int = 0) -> bool:
        """tok = concatenated 1-4 letter prefixes of consecutive entity words (jll, ha+ra+bau), at least two words."""
        if not tok:
            return used >= 2
        if not words:
            return False
        return any(tok.startswith(words[0][:n]) and spells(tok[n:], words[1:], used + 1)
                   for n in range(1, min(4, len(words[0])) + 1))
    return any(len(a) >= 2 and spells(a, ent_words) for a in lt)


def entity_relation(entity: str | None, lead_name: str | None, lead_city: str | None, entity_city: str | None) -> str:
    """'same' (own company: its seat may be an office city), 'parent' (shown as Muttergesellschaft) or 'ignore'
    (another entity in the lead's own city without a holding word: noise, not a parent, not a seat)."""
    if same_entity(entity, lead_name, lead_city):
        return 'same'
    holding = bool(set(_fold_tokens(entity)) & HOLDING_WORDS)
    a, b = _city_key(entity_city), _city_key(lead_city)
    same_city = bool(a and b and (a == b or a.startswith(b + '-') or b.startswith(a + '-')))
    return 'parent' if holding or not same_city else 'ignore'


def hq_fact(lead: dict, pages: list[dict]) -> dict | None:
    """Headquarters = legal seat from the Impressum (code only): first postcode + city in a block naming the
    company or a legal form / "Sitz" wording, else the first match outside NOT_OFFICE blocks.
    Returns {'postcode','city','url','quote'} or None."""
    imp = [p for p in pages if p.get('kind') == 'impressum'] or [p for p in pages if 'impressum' in p['url'].lower()]
    name = _city_key(lead.get('name'))
    first = name.split(' ')[0] if name else ''
    fallback = None
    for p in imp:
        for b in _blocks(p):
            t = b['text']
            if NOT_OFFICE.search(t) or HQ_SKIP.search(t):
                continue
            if HQ_BRANCH.search(t) and not re.search(r'sitz', t, re.I):
                continue
            m = CITY_RX.search(t)
            if not m:
                continue
            hit = {'postcode': m.group('plz'), 'city': m.group('city'), 'url': p['url'], 'quote': _snip(t, m, 200)}
            ent = entity_name(t, m.start())
            if ent:
                hit['entity'] = ent
            sm = STREET_RX.search(t[:m.start()])
            if sm:
                hit['street'] = norm(sm.group(1))
            if LEGAL_FORM.search(t) or (len(first) >= 4 and first in _city_key(t)):
                return hit
            fallback = fallback or hit
    return fallback


def _acquirer_in(text: str):
    for a in ACQUIRERS:
        m = re.search(a['alias'], text, re.I)
        if m:
            return a, m
    return None, None


def ownership_facts(lead: dict, pages: list[dict]) -> list[dict]:
    out = []
    name = lead.get('name') or ''
    # the lead is an acquirer itself
    a, _ = _acquirer_in(name)
    if a:
        out.append({**_lead_fact(lead, a, a['source'], f'Lead ist {a["name"]}'), 'status': 'found'})
    # a firm named by an acquirer: exact name; 'found' only when the lead's own pages name the acquirer
    own_text = ' '.join(b['text'] for p in pages if p.get('kind') != 'search' for b in _blocks(p))
    for a in ACQUIRERS:
        for f in a['firms']:
            if re.search(f['match'], name, re.I):
                confirmed = bool(re.search(a['alias'], own_text, re.I))
                out.append({**_lead_fact(lead, a, f['source'], f'{a["name"]} nennt {f["name"]}'),
                            'status': 'found' if confirmed else 'found_indirect',
                            'reason': None if confirmed else 'name match with the acquirer list only; city not confirmed'})
    # parent wording on own pages
    for p in pages:
        if p.get('kind') not in PARENT_PAGES:
            continue
        for b in _blocks(p):
            t = b['text']
            for m in PARENT_RX.finditer(t):
                owner = re.split(r'\.\s|,|\s(?:und|mit|die|der|das|sowie|in|aus)\s', m.group('owner'))[0].strip(' .,;:–-')
                cut = re.match(r'(.*?(?:gruppe|group|holding|gmbh|ag|konzern|eg|e\.\s?v)\b\.?)', owner, re.I)
                owner = cut.group(1) if cut and ' ' in cut.group(1).strip() else owner   # 'Unternehmensgruppe X': keep X
                acq, _ = _acquirer_in(owner)
                if acq:
                    v = {'ownership': 'vc_pe_owned', 'owner': acq['name'], 'funding': acq['funding'],
                         'source_type': 'own_site', 'acquirer_source': acq['source']}
                elif GROUP_WORD.search(owner):
                    v = {'ownership': 'group', 'owner': owner[:80], 'source_type': 'own_site'}
                else:
                    continue
                out.append(_fact(lead['id'], 14, v, p, b, _snip(t, m, 200)))
    return out


def _lead_fact(lead, a, source, quote):
    v = {'ownership': 'vc_pe_owned', 'owner': a['name'], 'funding': a['funding'], 'since': a.get('since'),
         'source_type': 'acquirer_site', 'acquirer_source': source}
    return {'id': ident(lead['id'], PASS, 14, source, quote), 'lead_id': lead['id'], 'kpi': 14, 'value': v,
            'page_id': None, 'url': source, 'block_id': None, 'quote': quote, 'reason': None, 'evidence_date': None}


# ---------------------------------------------------------------- write
def run_lead(db, lead_id: str, commit: bool = True) -> dict:
    lead = rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))[0]
    pages = rows(db, 'SELECT id, url, kind, page_date, blocks_json FROM pages WHERE lead_id=?', (lead_id,))
    facts = digital_facts(lead, pages) + office_facts(lead, pages) + ownership_facts(lead, pages)
    db.execute('DELETE FROM facts WHERE lead_id=? AND pass=?', (lead_id, PASS))
    t = now()
    for f in facts:
        db.execute('INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,'
                   'evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (f['id'], lead_id, f['kpi'], jdump(f['value']), f['status'], f['page_id'], f['url'],
                    f['block_id'], f['quote'], f['evidence_date'], 0, f['reason'], PASS, t))
    if commit:
        db.commit()
    own = [f['value']['ownership'] for f in facts if f['kpi'] == 14 and f['status'] == 'found']
    return {'lead_id': lead_id, 'digital': sum(f['kpi'] == 12 for f in facts),
            'offices': sorted({f['value']['city'] for f in facts if f['kpi'] == 13}),
            'ownership': 'vc_pe_owned' if 'vc_pe_owned' in own else ('group' if own else None)}


def run(db, lead_ids) -> dict:
    res = [run_lead(db, i, commit=False) for i in lead_ids]
    db.commit()
    return {'leads': len(res), 'digital': sum(1 for r in res if r['digital']),
            'multi_city': sum(1 for r in res if r['offices']),
            'group': sum(1 for r in res if r['ownership'] == 'group'),
            'vc_pe_owned': sum(1 for r in res if r['ownership'] == 'vc_pe_owned')}


# ---------------------------------------------------------------- Germany-wide Overture offices (KPI 13)
OVERTURE_PASS = 'office_overture'
MAX_OVERTURE_CITIES = 10


def overture_offices(db, lead_ids, index: dict | None = None, path=None) -> dict:
    """KPI 13 facts for other cities where Overture lists a place on the lead's website domain.

    `index` is discovery.germany_domain_index(); a missing extract file skips quietly. Platform and
    freemail hosts never match (domain_keys). The lead's own city and cities that already carry a
    KPI 13 fact from another pass are skipped; at most MAX_OVERTURE_CITIES cities per lead. Own facts
    (pass office_overture) are replaced on every run.
    """
    from . import discovery as d
    if index is None:
        p = path or d.GERMANY_PARQUET
        try:
            if not Path(p).exists():
                return {'leads': 0, 'offices': 0, 'skipped': 'no Germany extract'}
            index = d.germany_domain_index(p)
        except Exception as e:                           # unreadable extract: skip quietly, report
            return {'leads': 0, 'offices': 0, 'skipped': f'extract unreadable: {e}'}
    t, n_leads, n_off = now(), 0, 0
    for lid in lead_ids:
        lead = next(iter(rows(db, 'SELECT * FROM leads WHERE id=?', (lid,))), None)
        db.execute('DELETE FROM facts WHERE lead_id=? AND pass=?', (lid, OVERTURE_PASS))
        if not lead:
            continue
        have = {_city_key(lead.get('city'))} | {
            _city_key(json.loads(r['value_json']).get('city'))
            for r in rows(db, 'SELECT value_json FROM facts WHERE lead_id=? AND kpi=13 '
                              "AND status IN ('found','found_indirect')", (lid,))}
        found = 0
        for dom in sorted(d.domain_keys(lead.get('website'), None)):
            for e in sorted(index.get(dom, ()), key=lambda e: (str(e.get('city')), str(e.get('id')))):
                c = _city_key(e.get('city'))
                if not c or c in have or any(c.startswith(h + '-') or c.startswith(h + ' ') for h in have if h):
                    continue
                if found >= MAX_OVERTURE_CITIES:
                    break
                have.add(c)
                found += 1
                where = ' '.join(x for x in (e.get('postcode'), e.get('city')) if x)
                quote = ', '.join(x for x in (e.get('name'), e.get('street'), where) if x)
                value = {'city': norm(e['city']), 'postcode': e.get('postcode'), 'source_type': 'registry',
                         'publisher': 'Overture Maps Foundation', 'overture_id': e.get('id'), 'domain': dom,
                         'release': d.RELEASE}
                db.execute('INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,'
                           'evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (ident(lid, OVERTURE_PASS, 13, e.get('id')), lid, 13, jdump(value), 'found', None,
                            lead.get('website') or f"overture:{e.get('id')}", None, quote, d.RELEASE, 0,
                            f'Overture place {e.get("id")} on domain {dom} (release {d.RELEASE})', OVERTURE_PASS, t))
        n_leads += bool(found)
        n_off += found
    db.commit()
    return {'leads': n_leads, 'offices': n_off}
