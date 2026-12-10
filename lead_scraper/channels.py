"""Company and personal contact channels (phones, e-mails) read from the stored pages by pattern matching.

Every value is labelled (8 Dec 2026):
  office   company line / shared mailbox (Zentrale, Impressum, info@ ...)
  direct   tied to a named person or an extension of the company number
  mobile   mobile number (015x/016x/017x); linked to a person when one is named next to it
  third_party  another company's number (craftsman, utility, emergency list); stored, never shown as Zentrale
  unclear  cannot be told from the page text; the Deep pass searches for pages that settle it

The label is decided by code from the page text. Values that stay unclear become a gap in the Deep web search
(search.gap_urls, pseudo-KPI 17); after the new pages are read the rules run again (scan_lead 'deep_rule').
Results live in the `channels` table (one row per lead + kind + value); leads.main_phone / general_email and
contacts.phone / phone_type / email are filled only when empty.

    python -m lead_scraper.pipeline channels --batch hamburg [--sample TAG] [--dry-run]
"""
from __future__ import annotations

import json
import re
import unicodedata

from lead_scraper import core
from lead_scraper.emailguess import FREEMAIL, GENERIC_LOCAL

LABELS = ('office', 'direct', 'mobile', 'unclear', 'third_party')
OFFICE_KINDS = ('impressum', 'kontakt')          # preferred sources of the company values
PERSON_PAGE_KINDS = ('impressum', 'kontakt', 'ansprechpartner')
LEGAL_WORDS = {'gmbh', 'mbh', 'kg', 'ug', 'ag', 'ohg', 'gbr', 'co', 'und', 'haftungsbeschraenkt', 'eg', 'e.v', 'ev'}
TITLE_WORDS = {'dr', 'prof', 'dipl', 'ing', 'frau', 'herr', 'mag', 'med', 'jur', 'rer', 'nat', 'bsc', 'msc',
               'ba', 'ma', 'rechtsanwalt', 'rechtsanwaeltin', 'ra', 'von', 'van', 'de', 'zu', 'vom'}

# a block that is about somebody else: authority, web agency, photo credit, insurer
THIRD_PARTY_BLOCK = re.compile(
    r'aufsichtsbeh|datenschutzbeauftragte|landesbeauftragte|bundesbeauftragte|schlichtungsstelle|'
    r'verbraucherschlichtung|streitbeilegung|webdesign|web-design|realisierung|programmierung|umsetzung:|'
    r'gestaltung:|design by|hosting|bildnachweis|fotos?:|foto-?credit|haftpflichtversicherung|'
    r'berufsaufsicht|rechtsanwaltskammer|industrie- und handelskammer|\bihk\b|betriebsstätte|'
    r'zuständige aufsicht|aufsichtsbehörde|informationsfreiheit|poststelle|'
    r'beauftragte[rn]?\s+f(?:ü|ue)r\s+(?:den\s+)?datenschutz|handelskammer|berufskammer|architektenkammer|'
    r'ingenieurkammer', re.I)
THIRD_PARTY_DOMAIN = re.compile(r'(?:^|\.)(?:bund\.de|bfdi\.bund\.de|datenschutz[\w-]*\.\w+|ldi\.nrw\.de|'
                                r'hmbbfdi\.de|lda\.bayern\.de|ihk\.de|ec\.europa\.eu|example\.\w+|'
                                r'sentry\.io|wixpress\.com|domain\.\w+|mustermann\.\w+|muster\.\w+)$', re.I)

# --- phones
_LAB = (r'(?P<lab>Telefax|Tele-?fax|Fax|Telefon(?:nummer)?|Tel\.?(?:-?Nr\.?)?|Fon|Phone|Mobil(?:telefon|funk)?|Mobile|'
        r'Handy|Zentrale|Durchwahl|Direktwahl|Direkt|Rufnummer|Cell|[TFM](?=\s*[:.]))')
PHONE_RX = re.compile(
    r'(?<![\w@./-])' + _LAB + r'(?![A-Za-zäöüÄÖÜß])\s*(?:/\s*(?:Tele)?fax\b\.?)?\s*[:.\-–]?\s*'
    r'(?P<open>\(\s*)?(?P<num>(?:\+|00)?\s*\(?\d[\d\s()/.\-–]*\d)', re.I)
TARGET_RX = re.compile(r'\(\s*(\+?\d[\d\s/.\-–]{6,}\d)\s*\)')       # tel: target appended by the crawler
MOBILE_RX = re.compile(r'^01[567]\d')
MAIN_PHONE_NOISE = re.compile(r'^(?:0{4,}|1{6,})')


# a phone number that is really somebody else's / not an office line (see _hit_flags)
LOCAL_TRADE = re.compile(r'schl[uü]sseldienst|sanit[aä]r|elektro|dachdecker|maler|glaser|klempner|installateur|'
                         r'sch[aä]dling|aufzug|fahrstuhl|reinigung|telekom|stadtwerke|rauchwarn|fachunternehmen|'
                         r'restaurant|catering|versicherung|it-partner|webagentur|internetagentur|netdesign', re.I)
EMERGENCY = re.compile(r'notdienst|notf[aä]ll|notruf|st[oö]rung|havarie|bereitschaftsdienst|pannendienst|entst[oö]rung|'
                       r'au[sß]erhalb (?:unserer|der) (?:gesch|b[uü]ro)', re.I)
EMERGENCY_PAGE = re.compile(r'notfall|notdienst|notruf|st[oö]rung|stoerung|havarie', re.I)
PRIVACY_PAGE = re.compile(r'datenschutz|privacy|dsgvo|privatsph', re.I)
_DATE_RX = core.DATE_RX


def clean_phone(raw: str) -> str:
    """Printed number without outer parentheses, the '(0)' of '+49 (0) 221', a trunk 0 after '+49' and a doubled
    '+4949' (see core.normalize_phone)."""
    s = core.normalize_phone(raw) or raw
    s = re.sub(r'\(\s*0\s*\)', ' ', s)
    s = s.strip().strip('()').strip()
    s = re.sub(r'\s+', ' ', s)
    return s.strip(' -–/.')


def pkey(raw: str) -> str:
    return core.phone_key(clean_phone(raw))


def _valid_key(k: str) -> bool:
    return 7 <= len(k) <= 13 and k.startswith('0') and not MAIN_PHONE_NOISE.match(k)


def valid_raw(raw: str) -> bool:
    """A printed number: no date ('01.04.2023') and an area code (starts with 0 or +, '4910469' / '97 42 12' are not)."""
    r = (raw or '').strip().lstrip('( ')
    return bool(r) and not _DATE_RX.search(r) and r[0] in '0+' and _valid_key(pkey(raw))


def sane_phone(raw: str | None) -> bool:
    """Stored value is a phone number at all (see core.sane_phone); valid_raw is the stricter scan test."""
    return core.sane_phone(raw)


def _near(k: str, keys) -> bool:
    """Same switchboard: the keys share all but their last three digits (at least six)."""
    for o in keys:
        n = max(6, min(len(k), len(o)) - 3)
        if o and k[:n] == o[:n]:
            return True
    return False


def _foreign_contact(text: str, site: str) -> bool:
    """The block shows an e-mail address or URL of a domain other than the lead's own."""
    doms = [reg_domain(e.split('@', 1)[1]) for e in find_emails(text)] + [reg_domain(m.group(1).lower()) for m in _URL_RX.finditer(text)]
    return any(d != site for d in doms)


def _hit_flags(text: str, start: int, prev_end: int, prev: str, end: int = 0, named: bool = False) -> tuple[str, str]:
    """('third'|'emergency'|'', why) for the number printed at `start`: the words between the previous number (or up to 100
    characters) and this one, the short block before it, and an authority / DPO address in the same block."""
    seg = text[max(prev_end, start - 100):start]
    if m := LOCAL_TRADE.search(seg):
        return 'trade', f'other business named next to the number ("{m.group(0)}")'
    after = text[end:end + 160] if end else ''
    nxt = PHONE_RX.search(after)
    after = after[:nxt.start()] if nxt else after       # up to the next number: "Tel. 040 345-110 · ... Notdienstzentrale"
    if not named and (m := EMERGENCY.search(prev + ' ' + seg + ' ' + after)):
        return 'emergency', f'emergency / fault line ("{m.group(0)}"), not the switchboard'
    for e in find_emails(text):
        if THIRD_PARTY_DOMAIN.search(e.split('@', 1)[1]):
            return 'third', f'authority / data-protection address in the block ({e})'
    return '', ''


# --- e-mails
_AT = r'\s*[\(\[\{]\s*(?:at|ät|a)\s*[\)\]\}]\s*'
_DOT = r'\s*[\(\[\{]\s*(?:dot|punkt)\s*[\)\]\}]\s*'
EMAIL_RX = re.compile(r'[A-Za-z0-9][A-Za-z0-9._%+\-]*@[A-Za-z0-9][A-Za-z0-9.\-]*\.[A-Za-z]{2,}')
_BARE_AT = re.compile(r'(?<![\w.\-])([\w.\-+]+)\s+at\s+((?:[\w\-]+\.)+[a-z]{2,})\b', re.I)
_BARE_AT_STOP = {'mail', 'email', 'e-mail', 'kontakt', 'uns', 'contact', 'us', 'you', 'ihnen', 'available',
                 'located', 'meet', 'look', 'arrive', 'working', 'work', 'live', 'based', 'here', 'home'}


def deobfuscate(text: str) -> str:
    t = re.sub(_AT, '@', text, flags=re.I)
    t = re.sub(_DOT, '.', t, flags=re.I)

    def bare(m):
        return m.group(0) if m.group(1).lower() in _BARE_AT_STOP else f'{m.group(1)}@{m.group(2)}'
    return _BARE_AT.sub(bare, t)


def fold(s: str | None) -> str:
    s = (s or '').lower().replace('ä', 'ae').replace('ö', 'oe').replace('ü', 'ue').replace('ß', 'ss')
    return unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()


def reg_domain(host: str) -> str:
    parts = [p for p in (host or '').lower().split('.') if p]
    if len(parts) >= 3 and parts[-1] in ('uk', 'at', 'ch') and parts[-2] in ('co', 'com', 'org', 'ac'):
        return '.'.join(parts[-3:])
    return '.'.join(parts[-2:])


def find_emails(text: str) -> list[str]:
    seen, out = set(), []
    for m in EMAIL_RX.findall(deobfuscate(text)):
        e = m.rstrip('.-_').lower()
        # "+49 211 91309730office@x.com": the tail of a phone number glued to the local part
        g = re.match(r'^(?:\d{5,}|0\d)([a-z][^@]{2,})@(.*)$', e)
        if g:
            e = f'{g.group(1)}@{g.group(2)}'
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


# role / function mailboxes and branch names: company addresses (8 Dec 2026)
ROLE_LOCAL = re.compile(r'^(?:datenschutz|dsb|privacy|office|buero|zentrale|service|empfang|mail|post|team|hv|iv|'
                        r'bewerbung|bewerbungen|karriere|jobs|presse|marketing|buchhaltung|rechnung|rechnungen|'
                        r'invoice|support|vertrieb|verkauf|mieterservice|kundenservice|kundenportal|zentrale|'
                        r'geschaeftsstelle|sekretariat|vorstand|geschaeftsfuehrung|anfragen|kundenbetreuung)\d*$')
PLACES = {'berlin', 'hamburg', 'muenchen', 'koeln', 'duesseldorf', 'frankfurt', 'stuttgart', 'dortmund', 'essen',
          'leipzig', 'bremen', 'dresden', 'hannover', 'nuernberg', 'duisburg', 'bochum', 'wuppertal', 'bielefeld',
          'bonn', 'muenster', 'mannheim', 'karlsruhe', 'wiesbaden', 'augsburg', 'aachen', 'kiel', 'luebeck',
          'rostock', 'mainz', 'kassel', 'potsdam', 'hilden', 'langenfeld', 'leverkusen', 'neuss', 'rheinmain',
          'rheinland', 'ruhrgebiet', 'rheinruhr', 'norddeutschland', 'suddeutschland', 'sued', 'nord', 'west', 'ost',
          'nrw', 'bayern', 'hessen', 'sachsen'}


def role_local(local: str, city: str | None = None) -> bool:
    f = fold(local)
    flat = re.sub(r'[^a-z0-9]', '', f)
    return bool(ROLE_LOCAL.match(flat) or 'niederlassung' in flat or flat in PLACES
                or (city and flat == re.sub(r'[^a-z0-9]', '', fold(city))))


# another business named in the block (8 Dec 2026, CP Immobilienverwaltung /notfallnummern)
OTHER_FIRM = re.compile(r'\b(?:GmbH|mbH|KG|AG|OHG|UG|GbR|e\.\s?K\.|SE)\b|sanit[aä]r|heizung|rohr|schl[uü]ssel|elektro|'
                        r'aufzug|fahrstuhl|notdienst|hausmeisterservice|sch[aä]dling|kabel|telekom|netcologne|'
                        r'dachdecker|maler|glaser|reinigung|w[aä]rmepumpe|klempner|installateur|stadtwerke|'
                        r'entw[aä]sserung|kanal|schornstein|feuerwehr|polizei|st[oö]rung', re.I)
SERVICE_PAGE = re.compile(r'notfall|notdienst|notruf|handwerker|dienstleister|(?<!ansprech)partner|st[oö]rung|stoerung|'
                          r'havarie|bereitschaft|lieferanten', re.I)
_URL_RX = re.compile(r'(?:https?://|www\.)([\w.\-]+\.[a-z]{2,})', re.I)


def other_firm_why(text: str, own_tokens: str, site: str) -> str:
    """Why the block names another business ('' = it does not): a URL of another domain, or a legal-form / trade
    word without the lead's own name in the block."""
    f = fold(text)
    toks = [t for t in own_tokens.split() if len(t) >= 4]
    own = any(t in f for t in toks)
    for m in _URL_RX.finditer(text):
        if reg_domain(m.group(1).lower()) != site:
            return f'URL of another domain ({m.group(1).lower()})'
    m = OTHER_FIRM.search(text)
    return f'other business named in the block ("{m.group(0)}")' if m and not own else ''


NAME_STOP = {'telefon', 'tel', 'fax', 'telefax', 'mobil', 'mobile', 'zentrale', 'notdienst', 'mail', 'email', 'kontakt',
             'ansprechpartner', 'ansprechpartnerin', 'herr', 'frau', 'hausverwaltung', 'immobilien', 'verwaltung',
             'service', 'team', 'büro', 'buero', 'telefonnummer', 'durchwahl', 'direkt', 'ihre', 'ihr', 'unser',
             'unsere', 'impressum', 'datenschutz', 'anfrage', 'wir', 'sie', 'der', 'die', 'das', 'und', 'in', 'für'}


def person_block(text: str) -> str:
    """Two capitalised name words next to each other ('Karolina Fasthoff', 'Malte · Wallschläger'), in a block that
    names no other business: a staff member of the lead, so the number is never a third party's."""
    if OTHER_FIRM.search(text):
        return ''
    words = _CAP.findall(EMAIL_RX.sub(' ', text))
    ok = [w for w in words if fold(w) not in NAME_STOP and len(w) >= 3]
    for a, b in zip(words, words[1:]):
        if a in ok and b in ok and not NOT_A_PERSON.search(f'{a} {b}'):
            return f'{a} {b}'
    return ''


def _root(key: str) -> str:
    return key[:max(6, len(key) - 3)] if key else ''


_CAP = re.compile(r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß\-]+")


def name_in_text(local: str, text: str) -> tuple[str, str] | None:
    """(first, last) as printed when two neighbouring capitalised words in the text explain the local part:
    first.last, flast, MiOtte (first-name prefix + surname), milan.otte, otte, mkotte (initials of a double name)."""
    loc = re.sub(r'[^a-z]', '', fold(local))
    if len(loc) < 3:
        return None
    words = _CAP.findall(EMAIL_RX.sub(' ', text))
    hits = set()
    for i, first in enumerate(words):
        for last in words[i + 1:i + 3]:
            f = re.sub(r'[^a-z]', '', fold(first))
            l = re.sub(r'[^a-z]', '', fold(last))
            if len(l) < 3 or len(f) < 2:
                continue
            ini = ''.join(re.sub(r'[^a-z]', '', fold(x))[:1] for x in first.split('-'))
            combos = {l, f + l, l + f, ini + l, l + ini}
            combos |= {f[:k] + l for k in range(1, len(f) + 1)} | {l + f[:k] for k in range(1, len(f) + 1)}
            if loc in combos and (loc != l or i + 1 < len(words)):
                hits.add((first, last))
    return next(iter(hits)) if len(hits) == 1 else None


# --- people
def _name_parts(person: str) -> tuple[str, str, list[str]]:
    toks = [fold(t) for t in re.split(r'[\s,]+', person or '') if t.strip('.')]
    toks = [re.sub(r'[^a-z\-]', '', t) for t in toks]
    toks = [t for t in toks if t and t not in TITLE_WORDS]
    if not toks:
        return '', '', []
    return toks[0], toks[-1], toks


def people(db, lead_id: str) -> list[dict]:
    """Named contacts of the lead, one entry per distinct person (several rows per mgmt type merge)."""
    seen: dict[str, dict] = {}
    for c in core.rows(db, "SELECT id, person, phone, phone_type, email FROM contacts WHERE lead_id=? "
                           "AND status='found' AND person IS NOT NULL AND person!='' ORDER BY id", (lead_id,)):
        first, last, toks = _name_parts(c['person'])
        if not last or len(last) < 3:
            continue
        key = ' '.join(toks)
        if key not in seen:
            seen[key] = {'id': c['id'], 'ids': [c['id']], 'person': c['person'], 'first': first, 'last': last}
        else:
            seen[key]['ids'].append(c['id'])
    return list(seen.values())


def persons_in(text: str, ppl: list[dict]) -> tuple[list[dict], bool]:
    """People named in the text. Full name beats surname; two people sharing a surname with no full name
    shown make the match ambiguous (-> second value True)."""
    f = ' ' + re.sub(r'[^a-z\- ]', ' ', fold(text)) + ' '
    word = lambda w: f' {w} ' in f or f' {w}-' in f or f'-{w} ' in f
    full = [p for p in ppl if word(p['last']) and p['first'] and p['first'] != p['last'] and word(p['first'])]
    if full:
        return full, False
    sur = [p for p in ppl if word(p['last'])]
    return sur, len(sur) > 1


def email_owner(local: str, ppl: list[dict]) -> dict | None:
    """Person an address belongs to: first.last, f.last, flast, last (unique surname), last.first ..."""
    loc = re.sub(r'[^a-z]', '', fold(local))
    if not loc:
        return None
    hits = []
    for p in ppl:
        f, l = p['first'].replace('-', ''), p['last'].replace('-', '')
        combos = {f + l, f[:1] + l, l + f, l + f[:1]}
        if sum(q['last'] == p['last'] for q in ppl) == 1:
            combos.add(l)
        if sum(q['first'] == p['first'] for q in ppl) == 1 and len(f) >= 4:
            combos.add(f)
        if loc in combos and len(loc) >= 3:
            hits.append(p)
    return hits[0] if len(hits) == 1 else None


# --- lead context
def _company_tokens(lead: dict) -> str:
    toks = [t for t in re.split(r'\s+', fold(lead.get('name'))) if t]
    toks = [re.sub(r'[^a-z0-9&\-]', '', t) for t in toks]
    toks = [t for t in toks if t and t not in LEGAL_WORDS]
    return ' '.join(toks)


def is_company_text(text: str, lead: dict, name_key: str) -> bool:
    f = ' '.join(re.sub(r'[^a-z0-9&\- ]', ' ', fold(text)).split())
    if name_key and len(name_key) >= 6 and name_key in f:
        return True
    plz = (lead.get('postcode') or '').strip()
    return bool(plz and re.search(rf'\b{re.escape(plz)}\b', text))


def _pages(db, lead: dict) -> list[dict]:
    site = reg_domain(core.domain(lead.get('website')))
    out = []
    order = {'impressum': 0, 'kontakt': 1, 'ansprechpartner': 2, 'team': 3}
    for p in core.rows(db, 'SELECT id, kind, url, blocks_json FROM pages WHERE lead_id=? AND blocks_json IS NOT NULL ORDER BY url',
                       (lead['id'],)):
        host = reg_domain(core.domain(p['url']))
        if site and host != site:
            continue                            # search hits, directories, third-party pages
        if not site and p['kind'] == 'search':
            continue
        try:
            p['blocks'] = json.loads(p['blocks_json'])
        except ValueError:
            continue
        out.append(p)
    out.sort(key=lambda p: (order.get(p['kind'], 9), p['url']))
    return out


# --- scanning
def _occurrences(db, lead: dict, ppl: list[dict]) -> tuple[list[dict], list[dict]]:
    """Every phone / e-mail printed on the lead's own pages, with the people and company evidence next to it."""
    site = reg_domain(core.domain(lead.get('website')))
    name_key = _company_tokens(lead)
    phones, mails = [], []
    for p in _pages(db, lead):
        blocks = p['blocks']
        for i, b in enumerate(blocks):
            text = b.get('text') or ''
            if not text or THIRD_PARTY_BLOCK.search(text):
                continue
            prev = blocks[i - 1]['text'] if i and len(blocks[i - 1].get('text') or '') <= 120 else ''
            if prev and THIRD_PARTY_BLOCK.search(prev):
                prev = ''
            ppl_here, amb = persons_in(text, ppl)
            ppl_prev, amb_prev = persons_in(prev, ppl) if prev and not ppl_here else ([], False)
            persons, ambiguous = (ppl_here, amb) if ppl_here else (ppl_prev, amb_prev)
            company = is_company_text(text, lead, name_key) or (not ppl_here and bool(prev)
                                                                and is_company_text(prev, lead, name_key))
            service_page = bool(SERVICE_PAGE.search(p['url'].split('://', 1)[-1].split('/', 1)[-1])
                                or SERVICE_PAGE.search(' '.join((x.get('text') or '') for x in blocks[:2])[:200]))
            who_here = bool(ppl_here) or bool(ppl_prev) or bool(person_block(text))
            why3 = other_firm_why(text, name_key, site) or (
                other_firm_why(prev, name_key, site) if prev and not ppl_here else '')
            if who_here or (p['kind'] in OFFICE_KINDS and not service_page and company):
                why3 = ''                               # a named staff member / the company's own header
                service_page = service_page and not who_here
            base = {'service_page': service_page, 'third_block': bool(why3), 'why_third': why3,
                    'page_id': p['id'], 'url': p['url'], 'kind': p['kind'], 'block_id': b.get('id'),
                    'quote': text[:300], 'text': text, 'persons': persons, 'ambiguous': ambiguous, 'company': company,
                    'block_i': i}
            fax_keys, phone_hits = set(), []
            last_end = 0
            for m in PHONE_RX.finditer(text):
                raw_num, begin, last_end0 = m.group('num'), m.start(), last_end
                last_end = m.end()
                if not valid_raw(raw_num):
                    continue                            # a date, or a number without area code
                k = pkey(raw_num)
                lab = m.group('lab').lower()
                if 'fax' in lab or lab in ('f',):
                    fax_keys.add(k)
                else:
                    phone_hits.append((k, clean_phone(raw_num), lab) + _hit_flags(text, begin, last_end0, prev, m.end(), who_here))
            have = {h[0] for h in phone_hits}
            for m in TARGET_RX.finditer(text):          # (tel: target) appended to a link text
                k = pkey(m.group(1))
                if valid_raw(m.group(1)) and k not in have and k not in fax_keys:
                    phone_hits.append((k, clean_phone(m.group(1)), 'tel') + _hit_flags(text, m.start(), 0, prev, m.end(), who_here))
                    have.add(k)
            path = p['url'].split('://', 1)[-1].split('/', 1)[-1]
            for k, val, lab, flag, fwhy in phone_hits:
                phones.append({**base, 'key': k, 'value': val, 'lab': lab, 'flag': flag, 'flag_why': fwhy,
                               'dp': p['kind'] == 'privacy' or bool(PRIVACY_PAGE.search(path)),
                               'pdf': p['kind'] == 'pdf' or path.lower().endswith('.pdf'),
                               'emerg_page': bool(EMERGENCY_PAGE.search(path))})
            for e in find_emails(text):
                dom = reg_domain(e.split('@', 1)[1])
                if THIRD_PARTY_DOMAIN.search(e.split('@', 1)[1]):
                    continue
                own = bool(site) and dom == site
                if not own and not (p['kind'] in PERSON_PAGE_KINDS and company):
                    continue                            # other domain: only the company's own header block
                mails.append({**base, 'key': e, 'value': e, 'own': own})
    return phones, mails


def _rank(rows_: list[dict]) -> list[dict]:
    return sorted(rows_, key=lambda r: (0 if r['kind'] in OFFICE_KINDS else 1, r['url'], r['block_i']))


def classify_scan(db, lead: dict) -> list[dict]:
    """Labelled channel rows for the lead (not yet stored)."""
    ppl = people(db, lead['id'])
    phones, mails = _occurrences(db, lead, ppl)
    main_key = core.phone_key(lead.get('main_phone'))
    out: list[dict] = []
    seen_n = {}
    for o in phones + mails:
        seen_n[o['key']] = seen_n.get(o['key'], 0) + 1

    # --- phones: pass 1 office candidates, pass 2 extensions, pass 3 persons
    by_key: dict[str, list[dict]] = {}
    for o in phones:
        by_key.setdefault(o['key'], []).append(o)
    persons_of = {k: {p['last'] + p['first'] for o in occ for p in o['persons']} for k, occ in by_key.items()}
    office_keys = {main_key} if main_key else set()
    res: dict[str, tuple[str, dict | None, dict, str]] = {}
    # roots of the company's own switchboard: main phone and numbers on its Impressum / Kontakt / home pages
    roots = {_root(main_key)} if main_key else set()
    roots |= {_root(o['key']) for o in phones if o['kind'] in OFFICE_KINDS + ('home',) and not o['third_block']}
    pages_of: dict[str, set] = {}
    for o in phones:
        if not (o['service_page'] or o['dp'] or o['flag']):
            pages_of.setdefault(o['key'], set()).add(o['page_id'])
    roots |= {_root(k) for k, pg in pages_of.items() if len(pg) >= 2 and not all(o['third_block'] for o in by_key[k])}
    roots.discard('')
    site = reg_domain(core.domain(lead.get('website')))
    own_keys = ({main_key} if main_key else set()) | {o['key'] for o in phones if o['kind'] in OFFICE_KINDS + ('home',)
                                                      and not (o['third_block'] or o['flag'] or o['dp'] or o['emerg_page'])}

    def third_why(o: dict, k: str) -> str:
        """Why this occurrence is no office line of the lead ('' = it may be one)."""
        near = _near(k, own_keys)
        if o['flag'] == 'trade' and near:
            return ''                                   # an own staff member's title ("Installateurmeister ...")
        if o['flag']:
            return o['flag_why']
        near = _near(k, own_keys)
        if o['dp'] and not o['company'] and not near:
            return "number on a privacy page outside the company's own switchboard (data-protection officer / authority)"
        if o['emerg_page'] and not near:
            return "number on an emergency / Notdienst page outside the company's own switchboard"
        if o['pdf'] and not o['company'] and not near and not o['persons'] and _foreign_contact(o['text'], site):
            return "number in a PDF next to another business's e-mail / URL, outside the company's own switchboard"
        return ''
    for k, occ in by_key.items():       # third-party and emergency numbers
        if k == main_key or k in own_keys:
            continue
        whys = [third_why(o, k) for o in occ]
        explicit = [(o, w) for o, w in zip(occ, whys) if o['flag'] and w]
        if explicit:                                    # printed once as a fault line / authority number: not an office line
            res[k] = ('third_party', None, explicit[0][0], explicit[0][1])
        elif all(whys):
            res[k] = ('third_party', None, occ[0], whys[0])
    for k, occ in by_key.items():       # numbers that only appear in another company's block / a service list
        if k == main_key or k in res:
            continue
        if all(o['third_block'] or (o['service_page'] and _root(k) not in roots) for o in occ):
            o3 = next((o for o in _rank(occ) if o['third_block']), _rank(occ)[0])
            res[k] = ('third_party', None, o3, o3['why_third'] if o3['third_block'] else
                      f"service-provider page ({o3['url']}), number outside the company's own switchboard root")

    def best(occ):
        return _rank(occ)[0]
    for k, occ in by_key.items():
        if k in res:
            continue
        for o in _rank(occ):
            o_dir = o['lab'] in ('durchwahl', 'direktwahl', 'direkt')
            if k == main_key:
                res[k] = ('office', None, o, 'same number as the main phone')
            elif not MOBILE_RX.match(k) and not o_dir and (o['company'] or not o['persons']):
                res[k] = ('office', None, o, 'company name/address or no person next to the number')
            if k in res:
                break
        if res.get(k, ('',))[0] == 'office':
            office_keys.add(k)
    for k, occ in by_key.items():
        if k in res:
            continue
        o = best(occ)
        persons = {p['last'] + p['first']: p for oo in occ for p in oo['persons']}
        raw = o['value']
        ext = None
        m = re.match(r'^(.*\d)\s*[\-–/ ]\s*(\d{1,4})$', raw)
        if m:
            base_k = core.phone_key(m.group(1))
            if base_k in office_keys and base_k != k:
                ext = base_k
        mobile = bool(MOBILE_RX.match(k))
        if len(persons_of[k]) >= 2 and not mobile:
            res[k] = ('office', None, o, 'same number next to several people')
        elif ext and not mobile:
            who = next(iter(persons.values())) if len(persons) == 1 and not o['ambiguous'] else None
            res[k] = ('direct', who, o, 'extension of the company number')
        elif mobile:
            who = next(iter(persons.values())) if len(persons) == 1 and not o['ambiguous'] else None
            res[k] = ('mobile', who, o, 'mobile prefix') if who else ('unclear', None, o, 'mobile number, no person named')
        elif len(persons) == 1 and not o['ambiguous']:
            res[k] = ('direct', next(iter(persons.values())), o, 'person named next to the number')
        else:
            res[k] = ('unclear', None, o, 'several or ambiguous people next to the number' if persons
                      else 'labelled direct dial, no person named')
    for k, (lab, who, o, why) in res.items():
        val = next((x['value'] for x in by_key[k] if x is o), o['value'])
        out.append({'kind': 'phone', 'key': k, 'value': val, 'label': lab, 'seen': seen_n.get(k, 1),
                    'contact_id': who['id'] if who else None, 'o': o, 'reason': why})

    # --- e-mails
    by_mail: dict[str, list[dict]] = {}
    for o in mails:
        by_mail.setdefault(o['key'], []).append(o)
    for e, occ in by_mail.items():
        o = _rank(occ)[0]
        local = e.split('@', 1)[0]
        owner = email_owner(local, ppl)
        person = None
        nm = None if (owner or GENERIC_LOCAL.match(local) or role_local(local, lead.get('city'))) \
            else name_in_text(local, o['text'])
        if GENERIC_LOCAL.match(local) or role_local(local, lead.get('city')):
            lab, who, why = 'office', None, 'shared role address'
        elif owner:
            lab, who, why = 'direct', owner, 'address matches the name of a contact'
        elif nm:
            full = f'{nm[0]} {nm[1]}'
            who = next((p for p in ppl if p['last'] == _name_parts(full)[1] and p['first'][:1] == _name_parts(full)[0][:1]),
                       None)
            lab, why = 'direct', f'name in the same block: {full}'
            person = nm
        else:
            lab, who, why = 'unclear', None, 'personal-looking address, no matching contact'
        out.append({'kind': 'email', 'key': e, 'value': e, 'label': lab, 'seen': seen_n.get(e, 1),
                    'contact_id': who['id'] if who else None, 'o': o, 'reason': why, 'person': person})
    return out


ROLE_WORDS = re.compile(r'leit|manag|head|referent|assist|sachbearbeit|verwalt|gesch[aä]fts|inhaber|vorstand|director|'
                        r'chief|ceo|cfo|coo|asset|prokur|buchhal|empfang|technik|objekt|bestand|berater|beratung|'
                        r'abrechnung|kaufm|ingenieur|architekt|projekt|vermiet|verkauf|sekret|praktik|azubi|'
                        r'auszubild|partner|lead|officer|specialist|expert|analyst|consultant|koordinat|team', re.I)
NOT_A_PERSON = re.compile(r'grundbesitz|kontakt|personal|bestand|vermiet|verwalt|immobil|gmbh|gruppe|group|wohn|service|team|stadtwerke|projekt|management|'
                          r'\bhaus|\bag\b|\bkg\b|\bmbh\b|hausverwaltung|büro|buero', re.I)
_SEP = r'[\s·|–—,;:•/]+'


ROLE_TABLE = (      # first match wins; designations that are not decision-relevant fall through to staff
    ('staff', r'assistenz|assistent|sekretariat|empfang|auszubild|azubi|werkstudent|praktikant|marketing|vertrieb|'
              r'finanzierung|recruiting|personal|social media|presse|kommunikation|rezeption|sachbearbeit|'
              r'human resources|\bhr\b|talent|communication|\bpr\b|\bit\b|\bedv\b|digital|informationstechn|oeffentlichkeits'),
    ('CEO_owner', r'gesch(?:ae|a)ftsf(?:ue|u)hr|inhaber|vorstand|prokurist|managing director|\bceo\b|co-ceo|chief|gesellschafter'),
    ('head_of_department', r'leiter|leiterin|leitung|head of|bereichsleit|abteilungsleit|prokura|\blead\b|director'),
    ('building_manager', r'objektbetreu|objektverwalt|weg-?verwalt|mietverwalt|hausverwalt|property manag|verwalter|'
                         r'bestandsbetreu|objektmanag|facility manag|hausmeister'),
    ('billing_staff', r'nebenkosten|betriebskosten|heizkosten|buchhalt|abrechnung|accounting|controlling|rechnungswesen'),
)


def role_from_title(title: str | None) -> str:
    """Role of a printed designation; 'staff' (not shown on the sheet) when it is none of the relevant ones."""
    t = fold(title or '')
    for role, rx in ROLE_TABLE:
        if re.search(rx, t, re.I):
            return role
    return 'staff'


def find_name(text: str, first: str, last: str):
    """Match of 'First Last' in text, else of the surname alone unless another first name stands right before it
    ('Lars Dedert' is not 'Melanie Dedert')."""
    m = re.search(re.escape(first) + _SEP + re.escape(last), text)
    if m:
        return m
    for m in re.finditer(re.escape(last), text):
        prev = re.search(r"([^\W\d_][\w'-]*)[\s,]*$", text[:m.start()])
        if prev and prev.group(1)[:1].isupper() and fold(prev.group(1)) != fold(first) \
                and not ROLE_WORDS.search(prev.group(1)) and re.match(r'\s', text[m.start() - 1:m.start()] or 'x'):
            continue
        return m
    return None


_LEAD_TITLE = re.compile(r'^(?:Gesch[aä]ftsf\w+|Vorstand\w*|Inhaber\w*)(?=\W|$)')


def role_after_name(text: str, first: str, last: str) -> str | None:
    """Title printed right after the name ('Frank Schauf – Projektleitung · ...', 'Natascha Krymalowski
    (Geschäftsführung)'), else None."""
    t = EMAIL_RX.sub(' ', text)
    m = find_name(t, first, last)
    if not m:
        return None
    rest = re.sub(r'^' + _SEP, '', t[m.end():])
    par = re.match(r'\(\s*([^()]{3,45}?)\s*\)', rest)
    seg = par.group(1) if par else re.split(r'\s[·|–—•]\s|\n|,\s|\s-\s|[:;]', rest, maxsplit=1)[0].strip(' .')
    if (not seg or len(seg) > 45 or re.search(r'\d|@|www|http', seg)) and (lt := _LEAD_TITLE.match(rest)):
        seg = lt.group(0)                           # 'Vorstandvorsitzender der GWG AG seit dem 01.10.2014'
    if not seg or len(seg) > 45 or re.search(r'\d|@|www|http', seg) or not seg[0].isupper():
        return None
    if not ROLE_WORDS.search(seg):                  # a name or company printed next to the name is not a role
        return None
    return seg


def _ensure_contacts(db, lead_id: str, rows_: list[dict]) -> None:
    """A direct/mobile channel with a person's name AND printed designation but no contacts row gets one (role
    mapped from the designation, 'staff' when not relevant), or is linked to the row with the same normalised name. Idempotent: the id is a hash of lead and name."""
    for r in rows_:
        if r['label'] not in ('direct', 'mobile') or r['contact_id'] or not r.get('person'):
            continue
        first, last = r['person']
        if NOT_A_PERSON.search(f'{first} {last}'):
            continue                                # "Hausverwaltung Hermes" is a company, not a staff member
        key = ' '.join(_name_parts(f'{first} {last}')[2])
        known = {' '.join(_name_parts(c['person'])[2]): c['id'] for c in core.rows(
            db, "SELECT id, person FROM contacts WHERE lead_id=? AND person IS NOT NULL AND person!='' ORDER BY id",
            (lead_id,))}
        if key in known:
            r['contact_id'] = known[key]
            continue
        o = r['o']
        title = role_after_name(o['text'], first, last)
        if not title:
            continue                                # a name without a designation is not useful: no contact
        role = role_from_title(title)
        from . import roles as _roles                   # lazy: roles imports this module
        lead_ = core.rows(db, 'SELECT name, city FROM leads WHERE id=?', (lead_id,))
        role, title, _ = _roles.clean_role(f'{first} {last}', role, title, (lead_ and lead_[0]['name']) or '',
                                           (lead_ and lead_[0]['city']) or '')
        if role == 'staff' and not title:
            continue                                # a qualification / label / company name is no designation
        cid = 'channels:' + core.digest(f'{lead_id}|{key}')[:16]
        phone = r['kind'] == 'phone'
        keep = role in core.RELEVANT_ROLES          # staff rows exist but carry no channel and stay off the sheet
        with core.write_lock:
            db.execute("INSERT OR IGNORE INTO contacts(id,lead_id,person,role,role_text,phone,phone_type,email,page_id,"
                       "url,block_id,quote,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'found',?)",
                       (cid, lead_id, f'{first} {last}', role, title or None,
                        r['value'] if phone and keep else None,
                        ('mobile' if r['label'] == 'mobile' else 'direct_dial') if phone and keep else None,
                        None if phone or not keep else r['value'], o['page_id'], o['url'], o['block_id'], o['quote'], core.now()))
            db.commit()
        r['contact_id'] = cid


def _store(db, lead_id: str, rows_: list[dict], source: str, confirm: bool = False) -> None:
    ts = core.now()
    for r in rows_:
        if r['kind'] == 'phone' and not core.sane_phone(r['value']):
            continue                                    # a date / number without area code is never stored
        cid = core.ident(lead_id, r['kind'], r['key'])
        old = core.rows(db, 'SELECT source, status FROM channels WHERE id=?', (cid,))
        ok = r.get('ok', r['label'] in ('office', 'direct', 'mobile'))
        status = 'confirmed' if ok and (confirm or (old and old[0]['status'] == 'confirmed')) else 'pending'
        o = r['o']
        vals = (r['value'], r['label'], r['contact_id'], o['page_id'], o['url'], o['block_id'], o['quote'],
                source, r['reason'])
        if old and old[0]['source'] == 'llm':
            continue                                    # a resolved label is never downgraded by a rule re-run
        if old:
            db.execute('UPDATE channels SET value=?, label=?, contact_id=?, page_id=?, url=?, block_id=?, quote=?, '
                       'source=?, reason=?, seen=?, status=? WHERE id=?', vals + (r.get('seen', 1), status, cid))
        else:
            db.execute('INSERT INTO channels(id,lead_id,kind,value,label,contact_id,page_id,url,block_id,quote,'
                       'source,reason,created_at,seen,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (cid, lead_id, r['kind']) + vals[:-2] + (source, r['reason'], ts, r.get('seen', 1), status))


def apply_fills(db, lead_id: str) -> dict:
    """leads.main_phone / general_email and contacts.phone / phone_type / email, only where empty."""
    lead = core.rows(db, 'SELECT main_phone, general_email, postcode FROM leads WHERE id=?', (lead_id,))
    done = {'main_phone': False, 'general_email': False, 'contact_fields': 0}
    if not lead:
        return done
    chans = core.rows(db, "SELECT * FROM channels WHERE lead_id=? AND status='confirmed' ORDER BY url, id", (lead_id,))
    pages = {r['id']: r['kind'] for r in core.rows(db, 'SELECT id, kind FROM pages WHERE lead_id=?', (lead_id,))}
    chans.sort(key=lambda r: 0 if pages.get(r['page_id']) in OFFICE_KINDS else 1)
    with core.write_lock:
        if not (lead[0]['main_phone'] or '').strip():
            ph = next(((c, v) for c in chans if c['kind'] == 'phone' and c['label'] == 'office'
                       and (v := core.clean_phone_value(c['value'], lead[0]['postcode']))), None)
            if ph:
                db.execute('UPDATE leads SET main_phone=?, updated_at=? WHERE id=?', (ph[1], core.now(), lead_id))
                done['main_phone'] = True
        if not (lead[0]['general_email'] or '').strip():
            em = next((c for c in chans if c['kind'] == 'email' and c['label'] == 'office'), None)
            if em:
                db.execute('UPDATE leads SET general_email=?, updated_at=? WHERE id=?', (em['value'], core.now(), lead_id))
                done['general_email'] = True
        for c in chans:
            if c['label'] not in ('direct', 'mobile') or not c['contact_id']:
                continue
            ctc = core.rows(db, 'SELECT phone, email FROM contacts WHERE id=?', (c['contact_id'],))
            if not ctc:
                continue
            if c['kind'] == 'phone' and not (ctc[0]['phone'] or '').strip() \
                    and (v := core.clean_phone_value(c['value'], lead[0]['postcode'])):
                db.execute('UPDATE contacts SET phone=?, phone_type=? WHERE id=?',
                           (v, 'mobile' if c['label'] == 'mobile' else 'direct_dial', c['contact_id']))
                done['contact_fields'] += 1
            elif c['kind'] == 'email' and c['label'] == 'direct' and not (ctc[0]['email'] or '').strip():
                db.execute('UPDATE contacts SET email=? WHERE id=?', (c['value'], c['contact_id']))
                done['contact_fields'] += 1
        db.commit()
    return done


def _owner_ok(db, contact_id: str | None) -> bool:
    if not contact_id:
        return False
    c = core.rows(db, 'SELECT person, role, role_text FROM contacts WHERE id=?', (contact_id,))
    return bool(c and (c[0]['person'] or '').strip() and (c[0]['role_text'] or '').strip()
                and c[0]['role'] in core.RELEVANT_ROLES)


def scan_lead(db, lead_id: str, source: str = 'rule', confirm: bool = False) -> dict:
    """Pattern-match all stored pages of the lead into `channels` (status pending). Only with confirm=True (the
    final Deep rescan) do office/direct/mobile channels become confirmed, missing staff contacts get created and the
    empty lead/contact fields get filled; a rule scan at Qualify time or from the CLI changes nothing outside
    the channels table."""
    lead = core.rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))
    if not lead:
        return {'phones': 0, 'emails': 0, 'labels': {}}
    if db.in_transaction:     # never wait for write_lock while holding the SQLite write lock (lock-order inversion)
        db.commit()
    rows_ = classify_scan(db, lead[0])
    if confirm:
        _ensure_contacts(db, lead_id, rows_)
        for r in rows_:                 # office stands alone; direct/mobile need a contact with name, designation, relevant role
            r['ok'] = r['label'] == 'office' or (r['label'] in ('direct', 'mobile') and _owner_ok(db, r['contact_id']))
    with core.write_lock:
        _store(db, lead_id, rows_, source, confirm)
        db.commit()
    fills = apply_fills(db, lead_id) if confirm else {'main_phone': False, 'general_email': False, 'contact_fields': 0}
    labels: dict[str, int] = {}
    for r in rows_:
        labels[r['label']] = labels.get(r['label'], 0) + 1
    return {'phones': sum(r['kind'] == 'phone' for r in rows_), 'emails': sum(r['kind'] == 'email' for r in rows_),
            'labels': labels, **fills}


# --- Deep pass: what stays unclear becomes a gap of the web-search step
def gap_hint(db, lead_id: str, limit: int = 5) -> str:
    """Search hint for values whose person and designation are not known yet ('' when none): unclear ones, and
    pending direct/mobile ones whose contact is missing or has no printed designation (role_text)."""
    todo = core.rows(db, "SELECT c.kind, c.value FROM channels c LEFT JOIN contacts k ON k.id=c.contact_id "
                         "WHERE c.lead_id=? AND c.status='pending' AND (c.label='unclear' OR (c.label IN ('direct','mobile') "
                         "AND (k.id IS NULL OR COALESCE(k.role_text, '')=''))) ORDER BY c.id LIMIT ?", (lead_id, limit))
    if not todo:
        return ''
    vals = '; '.join(f'{"phone" if c["kind"] == "phone" else "e-mail"} "{c["value"]}"' for c in todo)
    return (f'which person (full name AND job title / Funktion) is behind: {vals}. Search each exact value in quotes '
            'together with the company name and look for team, Ansprechpartner, Kontakt and Impressum pages and staff '
            'lists that give the person\'s name next to the title (not LinkedIn); a page that says it is the main '
            'line also settles it')


# --- batch run for the CLI
def run(db, leads: list[dict], dry_run: bool = False) -> dict:
    ids = [l['id'] for l in leads]
    with_pages = [i for i in ids if core.rows(db, 'SELECT 1 FROM pages WHERE lead_id=? LIMIT 1', (i,))]
    if dry_run:
        unclear = core.rows(db, "SELECT COUNT(DISTINCT lead_id) n FROM channels WHERE label='unclear' AND lead_id IN (%s)"
                            % ','.join('?' * len(ids)), ids)[0]['n'] if ids else 0
        return {'leads': len(ids), 'with_pages': len(with_pages), 'leads_with_unclear_stored': unclear}
    for i in with_pages:
        scan_lead(db, i, 'rule')
    counts: dict[str, dict[str, int]] = {'phone': {}, 'email': {}}
    status: dict[str, int] = {}
    if ids:
        marks = ','.join('?' * len(ids))
        for r in core.rows(db, f'SELECT kind, label, COUNT(*) n FROM channels WHERE lead_id IN ({marks}) GROUP BY kind, label', ids):
            counts[r['kind']][r['label']] = r['n']
        for r in core.rows(db, f'SELECT status, COUNT(*) n FROM channels WHERE lead_id IN ({marks}) GROUP BY status', ids):
            status[r['status']] = r['n']
    return {'leads': len(ids), 'scanned': len(with_pages), 'channels': counts, 'by_status': status,
            'note': 'rule scan only: nothing is confirmed, filled or exported before the Deep step'}
