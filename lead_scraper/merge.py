"""Merge duplicates and link groups (PLAN 4.3 step 1, 5.1 step 6e, 8c; 10 Dec 2026). Code only, no model, no web.

1. Register numbers (HRB, HRA, GnR, PR, VR + court) are read from the stored Impressum pages (also kontakt / home blocks
   that mention Registergericht / Handelsregister) into the table `registry`. A number is the lead's OWN only when
   the company name printed nearest before it matches the lead's name (distinctive tokens, legal form ignored); the
   others are related entities (general_partner / parent / other).
2. Automatic merge (same legal entity): same type + number + court as both leads' own number, or the same website
   domain (never a platform host) plus the same street address or the same managing director. The lead with more
   found facts + contacts survives (tie: research_status further, then older) and takes over contacts, facts, channels;
   the loser keeps its address as a KPI 13 office on the survivor and is marked excluded='duplicate of <id>' with the
   evidence. Nothing is deleted.
3. Group link (no merge): a lead whose Impressum names another active lead's company as parent / general partner, or
   prints another lead's own register number under another name -> KPI 14 group fact with the quote.
4. Review list (data/reports/duplicate-review.json, written like sitelink.add_duplicates): same domain only, same main
   phone only, very similar name in the same city, same number + type with a missing court.
Idempotent; every change is appended to data/reports/merge.log."""
from __future__ import annotations

import contextvars
import difflib
import html
import json
import functools
import re
from collections import defaultdict

from lead_scraper import core
from lead_scraper.discovery import fold, is_platform_domain, registrable
from lead_scraper.sitelink import _key_tokens, _tokens, add_duplicates, duplicate_file, own_site_host

PASS_OFFICE = 'merge'
PASS_GROUP = 'merge_group'
DUP_PREFIX = 'duplicate of '
SINGLE_KPIS = {1, 5, 6, 7, 8, 9}        # one value per lead: a loser's value is moved only when the survivor has none
STATUS_RANK = {'deep_done': 2, 'qualify_done': 1}

REG_RX = re.compile(r'\b(HRB|HRA|GnR|GenR|PR|VR)\b\s*[:.\-]?\s*(?:Nr\.?|Nummer)?\s*[:.]?\s*'
                    r'(\d{1,3}(?:[ .]\d{3})+(?!\d)|\d{2,7}(?!\d))(?:\s?([A-Z])(?![\w]))?')
CITY = r"[A-ZÄÖÜ][a-zäöüß]+(?:-[A-ZÄÖÜa-zäöüß]+)?(?:\s(?:am|an der|im|in der|i\.\s?d\.)\s[A-ZÄÖÜ][a-zäöüß]+)?"
COURT_RXS = [re.compile(p) for p in (
    rf'(?:Amtsgericht|AG)(?![A-Za-zäöüß])\s*[:,]?\s*({CITY})',
    rf'Registergericht\s*[:,]?\s*(?:Amtsgericht\s+|AG\s+)?({CITY})',
    rf'Handelsregister(?:\s*(?:beim|des|bei dem)\s*(?:Amtsgericht\s+)?|\s*[:,]?\s*(?:Amtsgericht\s+)?)({CITY})',
    rf'(?:Registereintrag|Eintragung|eingetragen)[^.\n]{{0,60}}?(?:beim|bei dem|im)\s+(?:Handelsregister\s+)?(?:Amtsgericht\s+)?({CITY})',
)]
NOT_COURT = {'Handelsregister', 'Registernummer', 'Registergericht', 'Amtsgericht', 'Sitz', 'Registereintrag', 'Eintrag',
             'Handelsregisternummer', 'Aktenzeichen', 'Nummer', 'Gericht', 'Umsatzsteuer', 'Steuernummer', 'Geschäftsführer',
             'Vertreten', 'Stammkapital', 'Gesellschaft', 'Firmensitz', 'Registernr', 'Register', 'Hrb', 'Hra', 'Telefon',
             'Telefax', 'Tel', 'Fax', 'Mail', 'Kontakt', 'Impressum', 'USt', 'Ust', 'Datenschutz', 'Angaben'}
GP_RX = re.compile(r'pers[öo]nlich\s+haftende|Komplement[äa]r', re.I)
PARENT_RX = re.compile(r'ein Unternehmen der|ein Unternehmen von|Tochter|Muttergesellschaft|\bGruppe\b|\bGroup\b|Konzern|'
                       r'Teil der|Teil von|Holding', re.I)
LEGAL_RX = re.compile(r'\b(?:GmbH(?:\s*&\s*Co\.?\s*KG)?|mbH(?:\s*&\s*Co\.?\s*KG)?|AG|KGaA|KG|OHG|UG(?:\s*\(haftungsbeschr[äa]nkt\))?|'
                      r'eG|e\.\s?G\.|e\.\s?K\.|e\.\s?Kfm\.|e\.\s?V\.|GbR|SE|PartG(?:\s*mbB)?)(?![\w])')
NAME_STOP = {'impressum', 'angaben', 'name', 'firma', 'herausgeber', 'anbieter', 'diensteanbieter', 'verantwortlich', 'betreiber',
             'copyright', 'gemäß', 'tmg', 'ddg', 'menu', 'open', 'handelsregister', 'registergericht', 'sitz', 'der', 'die',
             'das', 'durch', 'vertreten', 'telefon', 'kontakt', 'internet', 'mail', 'e-mail', 'ist', 'von', 'bei', 'beim',
             'ein', 'unternehmen', 'tochter', 'sowie', 'sind', 'und'}
RELEVANT_KINDS = ('impressum', 'kontakt', 'home', 'about')
SCAN_TABLE = '''CREATE TABLE IF NOT EXISTS registry_scan (lead_id TEXT PRIMARY KEY, sig TEXT)'''
REG_TABLE = '''CREATE TABLE IF NOT EXISTS registry (
  id TEXT PRIMARY KEY, lead_id TEXT NOT NULL, reg_type TEXT NOT NULL, reg_no TEXT NOT NULL, court TEXT, entity_name TEXT,
  role TEXT NOT NULL, page_id TEXT, block_id TEXT, quote TEXT, created_at TEXT)'''


BLOCK_TABLE = '''CREATE TABLE IF NOT EXISTS merge_block (lead_a TEXT NOT NULL, lead_b TEXT NOT NULL, reason TEXT, created_at TEXT,
  PRIMARY KEY (lead_a, lead_b))'''
MOVES_TABLE = '''CREATE TABLE IF NOT EXISTS merge_moves (loser TEXT NOT NULL, survivor TEXT NOT NULL, kind TEXT NOT NULL,
  row_id TEXT NOT NULL, created_at TEXT)'''
POSSIBLE_TABLE = '''CREATE TABLE IF NOT EXISTS possible_duplicates (lead_id TEXT NOT NULL, other_id TEXT NOT NULL, rule TEXT, key TEXT,
  created_at TEXT, PRIMARY KEY (lead_id, other_id))'''
DIRECTION_WORDS = {'nord', 'sued', 'ost', 'west', 'nordost', 'nordwest', 'suedost', 'suedwest', 'mitte', 'zentrum', 'altstadt',
                   'nordrhein', 'innenstadt', 'city', 'stadt', 'land', 'umland', 'region', 'rheinland'}
PLACE_STOP = {'am', 'an', 'der', 'im', 'in', 'bei', 'b', 'i', 'd', 'ob', 'unter', 'auf', 'die', 'den', 'dem', 'vor', 'zu'}


def ensure_tables(db) -> None:
    db.execute(BLOCK_TABLE)
    db.execute(MOVES_TABLE)
    db.execute(POSSIBLE_TABLE)
    db.execute(SCAN_TABLE)
    db.execute(REG_TABLE)
    db.execute('CREATE INDEX IF NOT EXISTS registry_lead ON registry(lead_id)')
    db.execute('CREATE INDEX IF NOT EXISTS registry_no ON registry(reg_type, reg_no)')


# ------------------------------------------------------------------ parsing
def court_key(court: str | None) -> str:
    """Normalised court: 'Amtsgericht Köln' / 'AG Köln' / 'Köln' -> 'koeln'; Hamburg-Altona -> 'hamburg'."""
    c = re.sub(r'^(?:amtsgericht|ag)\s+', '', fold(court).strip())
    c = re.sub(r'^hamburg-.*$', 'hamburg', c)
    return re.sub(r'[^a-z]+', '', c)


def reg_key(r: dict) -> tuple:
    return (r['reg_type'], re.sub(r'[^0-9A-Za-z]', '', r['reg_no']).upper(), court_key(r.get('court')))


def _norm_type(t: str) -> str:
    return 'GnR' if t.lower() in ('gnr', 'genr') else t.upper()


def find_court(text: str, start: int, end: int) -> str | None:
    """Court nearest to the number match [start, end) inside `text` (already cut at the neighbouring numbers)."""
    best = None
    for rx in COURT_RXS:
        for m in rx.finditer(text):
            c = m.group(1).strip()
            if c.split()[0] in NOT_COURT or len(c) < 3 or c.startswith(('Amtsgericht', 'Registergericht', 'Handelsregister')):
                continue
            d = min(abs(m.start(1) - end), abs(start - m.end(1)))
            if best is None or d < best[0]:
                best = (d, c)
    return best[1] if best else None


def _name_before(text: str, pos: int) -> tuple[str | None, int]:
    """Company name (ending in a legal form) printed nearest before `pos` within ~500 characters and 4 lines.
    -> (name, start offset)."""
    lo = max(0, pos - 500)
    seg = text[lo:pos]
    lines = seg.split('\n')[-5:]
    seg = '\n'.join(lines)
    off = pos - len(seg)
    best = None
    for m in LEGAL_RX.finditer(seg):
        before = seg[:m.start()]
        line_start = before.rfind('\n') + 1
        words = before[line_start:].split()
        taken: list[str] = []
        for w in reversed(words):
            if w.endswith((':', ',', ';')) or len(taken) >= 7:
                break
            if w.lower().strip('.,:;()') in NAME_STOP and not (w in ('&', 'und')):
                break
            if not (re.match(r'[A-ZÄÖÜ0-9&(+\-–]', w) or w.lower() in ('und', '&', 'für', 'de', 'van', 'von', 'der', 'am', 'im')):
                break
            taken.append(w)
        name = ' '.join(reversed(taken) if taken else []).strip(' -–,')
        if not name:
            continue
        full = (name + ' ' + m.group(0)).strip()
        best = (full, off + line_start + before[line_start:].rfind(name) if name in before[line_start:] else off + m.start())
    return best if best else (None, pos)


def _legal_sig(name: str | None) -> str:
    f = fold(name)
    return 'kg' if re.search(r'\bk\.?\s?g\b|\bohg\b|\bgbr\b', f) else ('ag' if re.search(r'\bag\b|\bse\b', f) else
                                                                        ('eg' if re.search(r'\be\.?\s?g\b|genossen', f) else 'gmbh'))


GROUPISH = re.compile(r'holding|gruppe|group|konzern', re.I)


def name_match(a: str | None, b: str | None) -> bool:
    """The two firm names mean the same company: distinctive tokens of one contained in the other (legal form, city and
    generic real-estate words ignored); a holding / group name never matches a plain firm name."""
    ka, kb = set(_key_tokens(a)), set(_key_tokens(b))
    if bool(GROUPISH.search(a or '')) != bool(GROUPISH.search(b or '')):
        return False
    if ka and kb:
        return ka <= kb or kb <= ka
    ta, tb = set(_tokens(a)), set(_tokens(b))
    return bool(ta) and ta == tb


def extract_page(text_blocks: list[dict], lead_name: str, lead_form: str | None = None) -> list[dict]:
    """Register numbers on one page. text_blocks: [{'id','text'}]. -> list of dicts (reg_type, reg_no, court,
    entity_name, role, block_id, quote) in print order."""
    parts, spans, pos = [], [], 0
    for b in text_blocks:
        if not isinstance(b, dict):
            continue
        t = (b.get('text') or '').replace(' · ', '\n').replace('·', '\n')
        parts.append(t)
        spans.append((pos, pos + len(t), b.get('id')))
        pos += len(t) + 1
    text = '\n'.join(parts)
    if not re.search(r'Registergericht|Handelsregister|Genossenschaftsregister|Vereinsregister|Amtsgericht|\bAG\b|HR[AB]\b', text):
        return []
    ms = list(REG_RX.finditer(text))
    out = []
    for i, m in enumerate(ms):
        lo = ms[i - 1].end() if i else 0
        hi = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        win_lo, win_hi = max(lo, m.start() - 220), min(hi, m.end() + 160)
        court = find_court(text[win_lo:win_hi], m.start() - win_lo, m.end() - win_lo)
        no = re.sub(r'[ .]', '', m.group(2)) + (m.group(3) or '')
        name, npos = _name_before(text, m.start())
        ctx = text[max(lo, (npos if name else m.start()) - 120):m.start()]
        ctx_near = ''
        if name is None:
            ent, role = None, 'own'
        else:
            gp = bool(GP_RX.search(ctx)) or bool(GP_RX.search(ctx_near))
            same = name_match(name, lead_name)
            if same and gp and _legal_sig(name) != _legal_sig(lead_name):
                same = False
            if same and not gp:
                ent, role = name, 'own'
            elif gp:
                ent, role = name, 'general_partner'
            elif PARENT_RX.search(ctx) or PARENT_RX.search(name):
                ent, role = name, 'parent'
            else:
                ent, role = name, 'other'
        blk = next((s[2] for s in spans if s[0] <= m.start() <= s[1]), None)
        out.append({'reg_type': _norm_type(m.group(1)), 'reg_no': no, 'court': court, 'entity_name': ent,
                    'role': role, 'block_id': blk,
                    'quote': ' '.join(text[max(0, min(m.start(), npos if name else m.start()) - 20):m.end() + 100].split())[:300]})
    return out


def scan_lead(db, lead: dict, force: bool = False) -> int:
    """(Re)read the lead's stored pages into `registry`. Skipped when pages and name are unchanged. -> rows written."""
    ph = ','.join('?' * len(RELEVANT_KINDS))
    pages = core.rows(db, f'SELECT id, kind, content_hash, blocks_json FROM pages WHERE lead_id=? AND kind IN ({ph})',
                      (lead['id'], *RELEVANT_KINDS))
    sig = core.digest(json.dumps([lead['name'], sorted((p['id'], p['content_hash'] or len(p['blocks_json'] or '')) for p in pages)]))
    old = db.execute('SELECT sig FROM registry_scan WHERE lead_id=?', (lead['id'],)).fetchone()
    if old and old[0] == sig and not force:
        return 0
    db.execute('DELETE FROM registry WHERE lead_id=?', (lead['id'],))
    n, seen = 0, set()
    ts = core.now()
    for p in pages:
        try:
            blocks = json.loads(p['blocks_json'] or '[]')
        except ValueError:
            continue
        if p['kind'] != 'impressum' and not any(re.search(r'Registergericht|Handelsregister', (b.get('text') or ''))
                                                for b in blocks if isinstance(b, dict)):
            continue
        for r in extract_page(blocks, lead['name'], lead.get('legal_form')):
            k = (r['reg_type'], r['reg_no'], court_key(r['court']), fold(r['entity_name']))
            if k in seen:
                continue
            seen.add(k)
            db.execute('INSERT OR REPLACE INTO registry(id,lead_id,reg_type,reg_no,court,entity_name,role,page_id,block_id,quote,'
                       'created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (core.ident(lead['id'], p['id'], *k), lead['id'], r['reg_type'], r['reg_no'], r['court'], r['entity_name'],
                        r['role'], p['id'], r['block_id'], r['quote'], ts))
            n += 1
    db.execute('INSERT OR REPLACE INTO registry_scan(lead_id, sig) VALUES(?,?)', (lead['id'], sig))
    return n


def scan_all(db, leads: list[dict] | None = None) -> dict:
    ensure_tables(db)
    leads = leads if leads is not None else core.rows(db, 'SELECT id, name, legal_form FROM leads')
    pages = {r['lead_id'] for r in core.rows(db, f"SELECT DISTINCT lead_id FROM pages WHERE kind IN "
                                                 f"({','.join('?' * len(RELEVANT_KINDS))})", RELEVANT_KINDS)}
    rows = 0
    for l in leads:
        if l['id'] in pages:
            rows += scan_lead(db, l)
    db.commit()
    return {'registry_rows': db.execute('SELECT COUNT(*) FROM registry').fetchone()[0]}

# ------------------------------------------------------------------ doubtful pairs (10 Dec 2026)
# "When doubtful, skip the merge and note it in the call notes." A pair that matches on domain + address / director is
# DOUBTFUL (no merge, no exclusion; recorded in `possible_duplicates` and shown in both leads' call notes) when
#   1. both legal names carry a legal form and the forms differ (GmbH vs eG vs AG vs GmbH & Co. KG ...), or
#   1b. one name is a holding / group (Holding, Gruppe, Group, Konzern) and the other is not, or the leads sit in different
#      cities and the names differ only by place words (franchise / branch, franchise_suspect), or
#   2. both leads have an own register number (HRB/HRA/GnR/VR/PR) and the sets share none, or
#   3. the names differ substantively. Names are compared after dropping legal forms, a "c/o ..." tail, case, punctuation,
#      '&' / 'und'. Same firm = identical token sets, or both have distinctive tokens (distinctive_tokens: no legal form,
#      generic real-estate word such as Hausverwaltung, common surname, place word) and one set contains the other.
#      No distinctive token on one side (e.g. 'Wohnungsbaugesellschaft mbH') or no overlap = different firm.
# Same firm with another spelling (case, '&' vs 'und', with / without legal form, hyphenation) is not doubtful.
# The register rule (same number + court) is never doubtful. Discovery.dedup has its own, website-based guard.
LEGAL_RX_I = re.compile(LEGAL_RX.pattern, re.I)
_FORM_RXS = (('kg', re.compile(r'\bk\.?\s?g\b|\bkgaa\b|\bohg\b|\bgbr\b|\bco\.?\s*$|&\s*co\b')),
             ('eg', re.compile(r'\be\.?\s?g\b|eingetragene genossenschaft')),
             ('ag', re.compile(r'\bag\b|\bse\b|aktiengesellschaft')),
             ('gmbh', re.compile(r'gmbh|\bmbh\b|gesellschaft mit beschr')),
             ('ug', re.compile(r'\bug\b')),
             ('ek', re.compile(r'\be\.?\s?k\b')))


def legal_form(name: str | None) -> str | None:
    f = fold(html.unescape(name or ''))
    f = re.split(r'\bc/o\b', f, maxsplit=1)[0]
    for k, rx in _FORM_RXS:
        if rx.search(f):
            return k
    return None


def name_tokens(name: str | None) -> list[str]:
    s = re.split(r'\bc/o\b', html.unescape(name or ''), maxsplit=1, flags=re.I)[0]
    return [w for w in _words(LEGAL_RX_I.sub(' ', s)) if w not in ('und', 'u', 'co')]


def own_registers(db) -> dict[str, set[tuple]]:
    out: dict[str, set[tuple]] = defaultdict(set)
    for r in core.rows(db, "SELECT lead_id, reg_type, reg_no, court FROM registry WHERE role='own'"):
        out[r['lead_id']].add((_norm_type(r['reg_type']), str(r['reg_no']).replace(' ', '')))
    return out


def doubtful_pair(db, a: dict, b: dict, regs: dict | None = None, pw_base: set[str] | None = None) -> str | None:
    """-> German reason when merging a and b is doubtful (see the block comment above), else None."""
    fa, fb = legal_form(a.get('name')), legal_form(b.get('name'))
    if fa and fb and fa != fb:
        return f'verschiedene Rechtsformen ({fa}/{fb})'
    if bool(GROUPISH.search(a.get('name') or '')) != bool(GROUPISH.search(b.get('name') or '')):
        return 'Holding / Gruppe und Einzelfirma'
    if franchise_suspect(db, a, b):
        return 'Filiale oder Franchise (andere Stadt)'
    if regs is not None:
        ra, rb = regs.get(a['id']), regs.get(b['id'])
        if ra and rb and not (ra & rb):
            return 'verschiedene Registernummern'
    ta, tb = name_tokens(a.get('name')), name_tokens(b.get('name'))
    if ta and set(ta) == set(tb):
        return None
    pw = set(pw_base) if pw_base is not None else place_words(db)
    for l in (a, b):
        pw.update(_words(l.get('city')))
    da = distinctive_tokens(pw, LEGAL_RX_I.sub(' ', a.get('name') or ''))
    dbm = distinctive_tokens(pw, LEGAL_RX_I.sub(' ', b.get('name') or ''))
    if da and dbm and (da <= dbm or dbm <= da):
        return None
    return 'Firmennamen unterscheiden sich'


def record_possible(db, a: str, b: str, rule: str, key: str = '', commit: bool = True) -> None:
    """Remember a doubtful pair (both directions, so each lead's call notes can name the other)."""
    ensure_tables(db)
    ts = core.now()
    for x, y in ((a, b), (b, a)):
        db.execute('INSERT OR REPLACE INTO possible_duplicates(lead_id, other_id, rule, key, created_at) VALUES(?,?,?,?,?)', (x, y, rule, key, ts))
    if commit:
        db.commit()


RULE_DE = {'domain+address': 'gleiche Domain + Adresse', 'domain+director': 'gleiche Domain + Geschäftsführer',
           'discovery:domain': 'gleiche Domain', 'discovery:phone': 'gleiche Telefonnummer',
           'discovery:name': 'gleicher Name + PLZ', 'register': 'gleiche Registernummer'}


def possible_duplicates_for(db, lead_id: str) -> list[dict]:
    """Active other leads recorded as possible duplicates of `lead_id`: [{id, name, rule, key}] (read only; [] without table)."""
    try:
        return core.rows(db, 'SELECT p.other_id AS id, l.name AS name, p.rule AS rule, p.key AS key FROM possible_duplicates p '
                             'JOIN leads l ON l.id = p.other_id WHERE p.lead_id = ? AND l.excluded IS NULL ORDER BY p.other_id', (lead_id,))
    except Exception:  # noqa: BLE001 - table absent
        return []



# ------------------------------------------------------------------ matching
def _street_key(l: dict) -> str:
    s = fold(l.get('street')).replace('strasse', 'str').replace('str.', 'str')
    s = re.sub(r'[^a-z0-9]+', '', s)
    return s if re.search(r'\d', s) and len(s) >= 5 else ''


def _facts_n(db, lead_id: str) -> int:
    return db.execute("SELECT (SELECT COUNT(*) FROM facts WHERE lead_id=? AND status IN ('found','found_indirect')) + "
                      "(SELECT COUNT(*) FROM contacts WHERE lead_id=? AND COALESCE(status,'found')='found')",
                      (lead_id, lead_id)).fetchone()[0]


def _rank(db, l: dict, rowid: int):
    """Higher wins: more found facts + contacts, research further, older (smaller rowid)."""
    return (_facts_n(db, l['id']), STATUS_RANK.get(l.get('research_status') or '', 0), -rowid)


def _ceo_names(db) -> dict[str, set[str]]:
    out: dict[str, set[str]] = defaultdict(set)
    for r in core.rows(db, "SELECT lead_id, person FROM contacts WHERE role='CEO_owner' AND COALESCE(status,'found')='found' "
                           "AND TRIM(COALESCE(person,''))!=''"):
        toks = [t for t in re.sub(r'[^a-z ]+', ' ', fold(r['person'])).split() if t not in ('dr', 'prof', 'dipl', 'ing', 'herr', 'frau')]
        if len(toks) >= 2:
            out[r['lead_id']].add(' '.join(toks))
    return out


def _lead_domain(l: dict) -> str:
    w = l.get('website')
    if not w or not own_site_host(w):
        return ''
    d = registrable(w)
    return '' if (not d or is_platform_domain(d)) else d


def _pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def blocked_pairs(db) -> set[frozenset]:
    ensure_tables(db)
    return {frozenset((r[0], r[1])) for r in db.execute('SELECT lead_a, lead_b FROM merge_block')}


def _words(s: str | None) -> list[str]:
    return list(_words_t(s)) if s is None or len(s) <= 300 else _words_raw(s)


@functools.lru_cache(maxsize=400_000)
def _words_t(s: str | None) -> tuple[str, ...]:
    return tuple(_words_raw(s))


def _words_raw(s: str | None) -> list[str]:
    return [w for w in re.sub(r'[^a-z0-9]+', ' ', fold(s)).split() if w]


def place_words(db, *leads: dict) -> set[str]:
    """Folded place tokens: the leads' cities, all municipality names (if the table exists), direction words."""
    out = set(DIRECTION_WORDS)
    for l in leads:
        out.update(_words(l.get('city')))
    try:
        for (n,) in db.execute('SELECT name FROM municipalities'):
            out.update(_words(n))
    except Exception:  # noqa: BLE001 - table absent
        pass
    return out - PLACE_STOP


def _core_words(name: str | None, pw: set[str]) -> tuple[list[str], list[str]]:
    """-> (all words, words that are not place words). A hyphenated compound containing a place word ('Hamburg-Eimsbüttel')
    is place words as a whole (districts are not in any table)."""
    f = fold(LEGAL_RX.sub(' ', name or ''))
    rest, allw = [], []
    for grp in re.sub(r'[^a-z0-9\-]+', ' ', f).split():
        parts = [x for x in grp.split('-') if x]
        allw += parts
        if not any(x in pw for x in parts):
            rest += parts
    return allw, rest


def franchise_suspect(db, a: dict, b: dict) -> str | None:
    """Same register number but probably different businesses (franchise / branch): the leads sit in different cities AND
    the names differ only by place words, or differ at all while both have a registrable website domain and the domains differ."""
    if core.norm(a.get('city')).casefold() == core.norm(b.get('city')).casefold():
        return None
    pw = place_words(db, a, b)
    wa, ra = _core_words(a.get('name'), pw)
    wb, rb = _core_words(b.get('name'), pw)
    if wa != wb and ra == rb:
        return 'names differ only by place words'
    da, dbm = _lead_domain(a), _lead_domain(b)
    if wa != wb and da and dbm and da != dbm:
        return f'different website domains ({da}, {dbm})'
    return None


# Batches (leads.batch slugs) that another runner thread still has in flight (LS_INFLIGHT>1): pairs and links that touch a
# lead of such a batch are skipped now and picked up by a later merge (the last batch / the runner's final pass). The runner
# sets this per batch thread (a ContextVar starts empty in every new thread); plan()/run() also take frozen_batches=.
FROZEN: contextvars.ContextVar = contextvars.ContextVar('merge_frozen_batches', default=frozenset())


def plan(db, batch: str | None = None, frozen_batches=None) -> dict:
    """Decide without writing. -> {'merges': [{loser, survivor, rule, key, evidence}], 'groups': [...], 'review': [...],
    'counts': {...}}. `batch` (comma list) limits which leads may be the LOSER or the linking lead; matches are searched in
    all active leads."""
    ensure_tables(db)
    bs = {b for b in str(batch or '').split(',') if b}
    frozen = set(FROZEN.get() if frozen_batches is None else frozen_batches)
    skipped = [0]
    scan_all(db)
    leads = {l['id']: l for l in core.rows(db, 'SELECT rowid AS rid, * FROM leads WHERE excluded IS NULL')}
    rid = {i: l['rid'] for i, l in leads.items()}
    reg = [r for r in core.rows(db, 'SELECT * FROM registry') if r['lead_id'] in leads]
    own = defaultdict(list)                                   # (type, no, court_key) -> [registry rows], own + court
    own_nocourt = defaultdict(list)
    for r in reg:
        if r['role'] == 'own':
            (own if court_key(r['court']) else own_nocourt)[reg_key(r)[:3] if court_key(r['court']) else reg_key(r)[:2]].append(r)
    pairs: dict[tuple, dict] = {}                              # frozenset ids -> {rule, key, evidence}
    blocked = blocked_pairs(db)
    regs, pw_base = own_registers(db), place_words(db)
    doubtful: dict[frozenset, dict] = {}                       # skipped pairs -> {ids, rule, key, why}

    def touches_frozen(*ids) -> bool:
        return bool(frozen) and any(leads[i]['batch'] in frozen for i in ids if i in leads)

    def add(a: str, b: str, rule: str, key: str, ev: str, check: bool = False):
        if frozenset((a, b)) in blocked:
            return
        if check:
            why = doubtful_pair(db, leads[a], leads[b], regs, pw_base)
            if why:
                doubtful.setdefault(frozenset((a, b)), {'ids': tuple(sorted((a, b))), 'rule': rule, 'key': key, 'why': why})
                return
        if touches_frozen(a, b):
            skipped[0] += 1
            return
        pairs.setdefault(frozenset((a, b)), {'rule': rule, 'key': key, 'evidence': ev, 'ids': (a, b)})

    review: list[dict] = []
    for k, rs in own.items():
        by_lead = {}
        for r in rs:
            by_lead.setdefault(r['lead_id'], r)
        ids = sorted(by_lead)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                ra, rb = by_lead[a], by_lead[b]
                if frozenset((a, b)) in blocked:
                    continue
                fr = franchise_suspect(db, leads[a], leads[b])
                if fr and (name_match(leads[a]['name'], leads[b]['name']) or (ra['entity_name'] and rb['entity_name'])):
                    review.append({'ids': [a, b], 'reason': f'possible franchise/branch, same register number {k[0]} {ra["reg_no"]} '
                                   f'{ra["court"] or k[2]} ({fr})', 'stem': f'{k[0]} {ra["reg_no"]}'})
                elif name_match(leads[a]['name'], leads[b]['name']) or (ra['entity_name'] and rb['entity_name']):
                    add(a, b, 'register', f'{k[0]} {ra["reg_no"]} {ra["court"] or k[2]}', f'{ra["quote"]} || {rb["quote"]}')
                else:       # a number printed without the company name on one side: not enough for an automatic merge
                    review.append({'ids': [a, b], 'reason': f'possible duplicate: same register number {k[0]} {ra["reg_no"]} {ra["court"]} '
                                   '(number printed without a firm name on one Impressum, names differ)', 'stem': f'{k[0]} {ra["reg_no"]}'})
    # domain + street / managing director
    ceo = _ceo_names(db)
    by_dom = defaultdict(list)
    for i, l in leads.items():
        d = _lead_domain(l)
        if d:
            by_dom[d].append(i)
    for d, ids in by_dom.items():
        ids = sorted(ids)
        for x, a in enumerate(ids):
            for b in ids[x + 1:]:
                la, lb = leads[a], leads[b]
                sa, sb = _street_key(la), _street_key(lb)
                if sa and sa == sb and (la.get('postcode') == lb.get('postcode') or core.norm(la.get('city')).casefold() == core.norm(lb.get('city')).casefold()):
                    add(a, b, 'domain+address', f'{d} | {la.get("street")}, {la.get("postcode")} {la.get("city")}', f'website {d}', check=True)
                elif ceo.get(a, set()) & ceo.get(b, set()):
                    add(a, b, 'domain+director', f'{d} | {sorted(ceo[a] & ceo[b])[0]}', f'website {d}', check=True)
                else:
                    review.append({'ids': [a, b], 'reason': f'possible duplicate: shared website domain {d}', 'stem': d})
    # review: register number with a missing court
    for k, rs in own_nocourt.items():
        pool = rs + [r for kk, v in own.items() if kk[:2] == k[:2] for r in v]
        ids = sorted({r['lead_id'] for r in pool})
        for x, a in enumerate(ids):
            for b in ids[x + 1:]:
                if frozenset((a, b)) not in pairs:
                    review.append({'ids': [a, b], 'reason': f'possible duplicate: same register number {k[0]} {k[1]}, court missing on a page',
                                   'stem': f'{k[0]} {k[1]}'})
    # review: same main phone only (2-3 leads), very similar name in the same city
    byp = defaultdict(list)
    byc = defaultdict(list)
    for i, l in leads.items():
        p = core.phone_key(l.get('main_phone'))
        if p:
            byp[p].append(i)
        if l.get('city'):
            byc[core.norm(l['city']).casefold()].append(i)
    for p, ids in byp.items():
        if 2 <= len(ids) <= 3:
            ids = sorted(ids)
            for x, a in enumerate(ids):
                for b in ids[x + 1:]:
                    review.append({'ids': [a, b], 'reason': 'possible duplicate: same main phone', 'stem': p})
    for c, ids in byc.items():
        buckets = defaultdict(list)
        for i in sorted(ids):
            toks = _tokens(leads[i]['name'])
            if toks:
                buckets[toks[0][:4]].append((i, ' '.join(toks)))
        for items in buckets.values():
            for x, (a, ka) in enumerate(items):
                for b, kb in items[x + 1:]:
                    if ka == kb or (min(len(ka), len(kb)) >= 8 and difflib.SequenceMatcher(None, ka, kb).ratio() >= 0.92):
                        review.append({'ids': [a, b], 'reason': 'possible duplicate: very similar name in the same city', 'stem': ka})
    # group-union of the automatic pairs -> one survivor per group
    parent = {}

    def find(i):
        parent.setdefault(i, i)
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for p in pairs.values():
        a, b = p['ids']
        parent[find(a)] = find(b)
    groups = defaultdict(list)
    for i in list(parent):
        groups[find(i)].append(i)
    merges = []
    for members in groups.values():
        surv = max(members, key=lambda i: _rank(db, leads[i], rid[i]))
        for m in sorted(members):
            if m == surv:
                continue
            if frozenset((m, surv)) in blocked:
                continue
            p = pairs.get(frozenset((m, surv))) or next(v for k, v in pairs.items() if m in k)
            why = doubtful_pair(db, leads[m], leads[surv], regs, pw_base) if p['rule'] != 'register' else None
            if why:                                   # chain member that is not the survivor's firm: skip, note it
                doubtful.setdefault(frozenset((m, surv)), {'ids': tuple(sorted((m, surv))), 'rule': p['rule'], 'key': p['key'], 'why': why})
                continue
            merges.append({'loser': m, 'survivor': surv, 'rule': p['rule'], 'key': p['key'], 'evidence': p['evidence']})
    merged_ids = {m['loser'] for m in merges} | {m['survivor'] for m in merges}
    in_group = {frozenset((m['loser'], m['survivor'])) for m in merges}
    # group links (name-only candidates go to the review list)
    group_review: list[dict] = []
    links = [x for x in group_links(db, leads, reg, own, {frozenset(k) for k in pairs}, group_review)
             if frozenset((x['lead'], x['target'])) not in blocked]
    linked = {frozenset((x['lead'], x['target'])) for x in links}
    review = review + [x for x in group_review if frozenset(x['ids']) not in linked]
    if frozen:
        n0 = len(links)
        links = [x for x in links if not touches_frozen(x['lead'], x['target'])]
        skipped[0] += n0 - len(links)
        review = [x for x in review if not touches_frozen(*x['ids'])]
    # review pairs already handled / duplicates
    seen_pair, rv = set(), []
    for r in review:
        k = frozenset(r['ids'])
        if k in blocked or k in pairs or k in in_group or k in seen_pair:
            continue
        seen_pair.add(k)
        rv.append(r)
    if bs:
        merges = [m for m in merges if leads[m['loser']]['batch'] in bs]
        links = [x for x in links if leads[x['lead']]['batch'] in bs]
    dbt = [x for x in doubtful.values() if not touches_frozen(*x['ids'])]
    return {'merges': merges, 'groups': links, 'review': rv, 'doubtful': dbt,
            'counts': {'frozen_skipped': skipped[0], 'registry_rows': len(reg), 'leads_with_own_number': len({r['lead_id'] for r in reg if r['role'] == 'own'}),
                       'merges': len(merges), 'group_links': len(links), 'review': len(rv), 'doubtful': len(dbt)}}


GENERIC_WORDS = {
    'verwaltung', 'verwaltungs', 'verwaltungsgesellschaft', 'verwalter', 'beteiligung', 'beteiligungs', 'beteiligungsgesellschaft',
    'grundstuck', 'grundstucks', 'grundstuecks', 'grundstueck', 'grundbesitz', 'immobilie', 'immobilien', 'immobiliengesellschaft',
    'hausverwaltung', 'hausverwaltungen', 'management', 'manager', 'anlage', 'anlagen', 'projektentwicklung', 'projekt', 'projekte',
    'entwicklung', 'company', 'gruppe', 'group', 'holding', 'wohnen', 'wohnung', 'wohnungen', 'wohnbau', 'zeit', 'medien', 'bau',
    'hausbau', 'real', 'estate', 'vermogen', 'vermoegen', 'invest', 'investment', 'service', 'services', 'geschaftsfuhrung',
    'geschaeftsfuehrung', 'geschaftsfuhrungs', 'geschaeftsfuehrungs', 'gesellschafterin', 'gesellschaft', 'franchise', 'pro', 'und',
    'von', 'fur', 'fuer', 'mit', 'der', 'die', 'das', 'gmbh', 'ohg', 'co', 'kg', 'mbh', 'ag', 'ug', 'eg', 'treuhand', 'makler',
    'hausmeister', 'wohnungsbau', 'wohnungsbaugesellschaft', 'wohnungsgenossenschaft', 'genossenschaft', 'bauverein', 'baugesellschaft',
    'haus', 'hausbesitz', 'haeuser', 'hauser', 'objekt', 'objekte', 'consulting', 'beratung', 'gesellschaften', 'dienstleistungen',
    'immo', 'liegenschaften', 'liegenschaft', 'vermietung', 'vermittlung', 'finanz', 'capital', 'partner', 'international',
    'deutschland', 'deutsche', 'zentrale', 'betreuung', 'komplementar', 'komplementaer', 'verwaltungsgmbh',
}
COMMON_SURNAMES = set('''muller mueller schmidt schneider fischer weber meyer meier maier wagner becker schulz schultz hoffmann hofmann
schumacher hermanns hermann schafer schaefer koch bauer richter klein wolf schroder schroeder neumann schwarz zimmermann braun kruger
krueger hartmann lange schmitt werner schmitz krause lehmann schmid schulze kohler koehler herrmann konig koenig
walter mayer huber kaiser fuchs peters lang scholz moller moeller weiss jung hahn schubert vogel friedrich keller gunther guenther
frank berger winkler roth beck lorenz baumann franke albrecht schuster simon ludwig bohm boehm winter kraus martin schumann kramer
vogt stein jager jaeger otto sommer gross seidel heinrich brandt haas schreiber graf schulte dietrich ziegler kuhn kuehn
pohl engel horn busch bergmann thomas voigt sauer arnold wolff pfeiffer rudolf albert gunnar axel'''.split())


GENERIC_STEM_RX = re.compile(r'verwalt|immobili|grundst[uü]e?c?k|gesellschaft|beteilig|wohn|vermoegen|vermogen|management|entwicklung|'
                             r'projekt|holding|gruppe|bau|haus|geschaefts?f|geschaftsf|invest|anlage|service|real|estate|aufbau')
PLACE_ALIASES = {'colonia', 'cologne', 'koeln', 'rhein', 'ruhr', 'hansestadt', 'hanseatische', 'hanseatisch'}


def distinctive_tokens(pw: set[str], name: str | None) -> set[str]:
    """Distinctive folded tokens of a firm name: legal forms, generic real-estate / company words, common surnames, place
    words and tokens under 3 characters removed."""
    out = set()
    for w in _words(LEGAL_RX.sub(' ', name or '')):
        if len(w) < 3 or w in GENERIC_WORDS or w in COMMON_SURNAMES or w in pw or w in PLACE_ALIASES or w.isdigit():
            continue
        if (w.endswith('er') and w[:-2] in pw) or len(GENERIC_STEM_RX.sub('', w)) < 3:   # 'Hamburger'; generic compounds
            continue
        out.add(w)
    return out


def _same_location(a: dict, b: dict) -> bool:
    da, dbm = _lead_domain(a), _lead_domain(b)
    if da and da == dbm:
        return True
    ca, cb = _words(a.get('city')), _words(b.get('city'))
    return bool(ca) and ca == cb


def _group_name_match(pw: set[str], entity: str, target: dict, lead: dict, memo: dict | None = None) -> tuple[bool, bool]:
    """-> (automatic link ok, review candidate). Automatic: the distinctive tokens of the shorter name all occur in the
    other (at least one), AND location: same domain, or same city. Stricter on thin evidence: a single token (or acronym
    only) matched by city alone needs identical distinctive token sets; acronym-only names need the domain. A holding /
    group name never links automatically to a plain firm name."""
    if not entity or entity[0].islower():                       # truncated fragment
        return False, False
    if memo is None:
        ea, ta = distinctive_tokens(pw, entity), distinctive_tokens(pw, target['name'])
    else:                           # group_links: pw is fixed for the call, a name's tokens are computed once
        ea = memo[entity] if entity in memo else memo.setdefault(entity, distinctive_tokens(pw, entity))
        tn = target['name']
        ta = memo[tn] if tn in memo else memo.setdefault(tn, distinctive_tokens(pw, tn))
    loose = bool(_key_tokens(entity) and _key_tokens(target['name']) and name_match(entity, target['name']))
    if not ea or not ta or not (ea <= ta or ta <= ea):
        return False, loose
    da, dt = _lead_domain(lead), _lead_domain(target)
    same_dom = bool(da) and da == dt
    ca, ct = _words(lead.get('city')), _words(target.get('city'))
    same_city = bool(ca) and ca == ct
    short = ea if len(ea) <= len(ta) else ta
    ok = same_dom or (same_city and (len(short) >= 2 or ea == ta) and not all(len(t) <= 4 for t in short))
    if ok and bool(GROUPISH.search(entity)) != bool(GROUPISH.search(target['name'])):
        ok = False
    return ok, loose or same_dom or same_city


def group_links(db, leads: dict, reg: list[dict], own: dict, pair_keys: set, review: list | None = None) -> list[dict]:
    """KPI 14 links: a lead prints another active lead's register number (automatic), or names it as parent / general
    partner: automatic only when the distinctive name tokens match AND domain or city agree; otherwise a loose name match
    is appended to `review` ('possible group link (name only)')."""
    by_no = {}
    for k, rs in own.items():
        for r in rs:
            by_no.setdefault(k, r['lead_id'])
    pw = place_words(db)
    memo: dict = {}                 # name -> distinctive tokens
    index = None
    out, seen = [], set()
    for r in reg:
        if r['role'] == 'own' or r['lead_id'] not in leads:
            continue
        target, via = None, None
        if court_key(r['court']) and (r['reg_type'], re.sub(r'[^0-9A-Za-z]', '', r['reg_no']).upper(), court_key(r['court'])) in by_no:
            target = by_no[(r['reg_type'], re.sub(r'[^0-9A-Za-z]', '', r['reg_no']).upper(), court_key(r['court']))]
            via = f'register number {r["reg_type"]} {r["reg_no"]} {r["court"]}'
        if not target and r['role'] in ('general_partner', 'parent') and r['entity_name']:
            if index is None:       # name token -> positions in `leads` order, built once on first use
                ids, index = list(leads), defaultdict(list)
                for pos, i in enumerate(ids):
                    nm = leads[i]['name']
                    for t in set(_key_tokens(nm)) | (memo[nm] if nm in memo else memo.setdefault(nm, distinctive_tokens(pw, nm))):
                        index[t].append(pos)
            ent = r['entity_name']
            toks = set(_key_tokens(ent)) | (memo[ent] if ent in memo else memo.setdefault(ent, distinctive_tokens(pw, ent)))
            # a pair can only be ok / loose when the two names share a key or distinctive token (both tests need a
            # non-empty subset relation); candidates stay in `leads` order, so the first match wins as before
            for pos in sorted({p for t in toks for p in index.get(t, ())}):
                i = ids[pos]
                l = leads[i]
                if i == r['lead_id'] or (r['role'] == 'general_partner' and _legal_sig(l['name']) == 'kg'):
                    continue
                ok, loose = _group_name_match(pw, r['entity_name'], l, leads[r['lead_id']], memo)
                if ok:
                    target, via = i, f'{r["role"]} named in the Impressum'
                    break
                if loose and review is not None and frozenset((i, r['lead_id'])) not in pair_keys:
                    review.append({'ids': [r['lead_id'], i], 'stem': f'group {r["entity_name"]}',
                                   'reason': f'possible group link (name only): {r["entity_name"]} ~ {l["name"]}'})
        if not target or target == r['lead_id'] or frozenset((target, r['lead_id'])) in pair_keys:
            continue
        if (r['lead_id'], target) in seen:
            continue
        seen.add((r['lead_id'], target))
        out.append({'lead': r['lead_id'], 'target': target, 'relation': r['role'], 'via': via, 'quote': r['quote'],
                    'entity': r['entity_name'], 'page_id': r['page_id'], 'block_id': r['block_id']})
    return out


# ------------------------------------------------------------------ apply
def _log(db, lines: list[str]) -> None:
    if not lines:
        return
    f = core.reports_dir(db) / 'merge.log'
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open('a') as fh:
        fh.write(f'# {core.now()}\n' + '\n'.join(lines) + '\n')


def _same_place(a: dict, b: dict) -> bool:
    return _street_key(a) == _street_key(b) and (a.get('postcode') or '') == (b.get('postcode') or '')


def apply_merge(db, m: dict) -> dict:
    """Merge loser into survivor (see module doc). Re-runnable: the loser is excluded and never selected again."""
    from lead_scraper import sitelink
    lo = core.rows(db, 'SELECT * FROM leads WHERE id=?', (m['loser'],))[0]
    su = core.rows(db, 'SELECT * FROM leads WHERE id=?', (m['survivor'],))[0]
    ts = core.now()
    ensure_tables(db)
    c_before = {r[0] for r in db.execute('SELECT id FROM contacts WHERE lead_id=?', (lo['id'],))}
    contacts = sitelink._move_contacts(db, lo['id'], su['id'])
    moved_ids = [('contact', str(i)) for i in sorted(c_before) if db.execute('SELECT 1 FROM contacts WHERE id=? AND lead_id=?', (i, su['id'])).fetchone()]
    have = {(r['kpi'], r['value_json']) for r in core.rows(db, "SELECT kpi, value_json FROM facts WHERE lead_id=? AND status IN ('found','found_indirect')", (su['id'],))}
    have_kpi = {k for k, _ in have}
    moved_f = 0
    for f in core.rows(db, "SELECT * FROM facts WHERE lead_id=? AND status IN ('found','found_indirect') ORDER BY id", (lo['id'],)):
        if (f['kpi'], f['value_json']) in have or (f['kpi'] in SINGLE_KPIS and f['kpi'] in have_kpi):
            continue
        db.execute('UPDATE facts SET lead_id=? WHERE id=?', (su['id'], f['id']))
        have.add((f['kpi'], f['value_json']))
        have_kpi.add(f['kpi'])
        moved_ids.append(('fact', str(f['id'])))
        moved_f += 1
    have_ch = {(r['kind'], r['value'].lower()) for r in core.rows(db, 'SELECT kind, value FROM channels WHERE lead_id=?', (su['id'],))}
    moved_c = 0
    for c in core.rows(db, 'SELECT * FROM channels WHERE lead_id=?', (lo['id'],)):
        if (c['kind'], c['value'].lower()) not in have_ch:
            db.execute('UPDATE channels SET lead_id=? WHERE id=?', (su['id'], c['id']))
            have_ch.add((c['kind'], c['value'].lower()))
            moved_ids.append(('channel', str(c['id'])))
            moved_c += 1
    fill = {k: lo[k] for k in ('website', 'main_phone', 'general_email') if not (su.get(k) or '').strip() and (lo.get(k) or '').strip()}
    sids = []
    for src in (su, lo):
        try:
            sids += [x for x in json.loads(src.get('source_ids') or '[]') if x not in sids]
        except ValueError:
            pass
    office = None
    if not _same_place(lo, su) and (lo.get('street') or lo.get('city')):
        value = {'city': lo.get('city'), 'postcode': lo.get('postcode'), 'street': lo.get('street'), 'source_type': 'registry',
                 'publisher': 'Overture Maps Foundation' if (lo.get('source') or 'overture') == 'overture' else lo.get('source'),
                 'office_lead_id': lo['id'], 'match': m['rule'], 'match_key': m['key'], 'source_ids': json.loads(lo.get('source_ids') or '[]')}
        listing = ', '.join(x for x in (lo['name'], lo.get('street'), ' '.join(x for x in (lo.get('postcode'), lo.get('city')) if x)) if x)
        db.execute("INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,evidence_date,historical,"
                   "reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (core.ident(su['id'], PASS_OFFICE, 13, lo['id']), su['id'], 13, core.jdump(value), 'found', None,
                    su.get('website') or f'lead:{lo["id"]}', None, f'{listing} (same legal entity: {m["rule"]} {m["key"]})', None, 0,
                    f'merged duplicate {lo["id"]} ({m["rule"]})', PASS_OFFICE, ts))
        office = value
    for kind, rid_ in moved_ids:
        db.execute('INSERT INTO merge_moves(loser, survivor, kind, row_id, created_at) VALUES(?,?,?,?,?)', (lo['id'], su['id'], kind, rid_, ts))
    sets = ['source_ids=?', 'updated_at=?'] + [f'{k}=?' for k in fill]
    db.execute(f"UPDATE leads SET {', '.join(sets)} WHERE id=?", [core.jdump(sids) if sids else su.get('source_ids'), ts, *fill.values(), su['id']])
    db.execute('UPDATE leads SET excluded=?, exclusion_evidence=?, cluster_id=?, updated_at=? WHERE id=?',
               (DUP_PREFIX + su['id'], f'{m["rule"]}: {m["key"]} (same legal entity as {su["id"]} {su["name"]}; merged {ts[:10]})',
                su['id'], ts, lo['id']))
    # the survivor's score must reflect the moved facts / contacts
    if db.execute('SELECT 1 FROM scores WHERE lead_id=?', (su['id'],)).fetchone():
        from lead_scraper import score
        try:
            score.score_lead(db, su['id'], commit=False)
        except Exception:  # noqa: BLE001 - the next score step recomputes it anyway
            pass
    db.commit()
    return {'loser': lo['id'], 'survivor': su['id'], 'rule': m['rule'], 'key': m['key'], 'contacts_moved': contacts,
            'facts_moved': moved_f, 'channels_moved': moved_c, 'office': bool(office), 'filled': sorted(fill)}


def apply_group(db, g: dict, leads: dict) -> bool:
    """Store the KPI 14 group fact on the linking lead. -> True when new."""
    t = leads[g['target']]
    fid = core.ident(g['lead'], PASS_GROUP, 14, g['target'])
    new = db.execute('SELECT 1 FROM facts WHERE id=?', (fid,)).fetchone() is None
    page = db.execute('SELECT url FROM pages WHERE id=?', (g['page_id'],)).fetchone()
    value = {'ownership': 'group', 'owner': t['name'], 'source_type': 'own_site', 'linked_lead_id': t['id'], 'relation': g['relation']}
    db.execute("INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,evidence_date,historical,"
               "reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (fid, g['lead'], 14, core.jdump(value), 'found', g['page_id'], page[0] if page else None, g['block_id'], g['quote'],
                None, 0, f'group link to lead {t["id"]} ({g["via"]})', PASS_GROUP, core.now()))
    return new


def add_review(db, items: list[dict], leads: dict) -> int:
    f = duplicate_file(db)
    cur = json.loads(f.read_text()) if f.exists() else []
    seen = {tuple(sorted(x['lead_ids'])) for x in cur}
    n = 0
    for it in items:
        ids = sorted(it['ids'])
        if tuple(ids) in seen:
            continue
        seen.add(tuple(ids))
        cur.append({'stem': it['stem'], 'reason': it['reason'], 'lead_ids': ids,
                    'leads': [{'id': x, 'name': leads[x]['name'], 'domains': [d for d in [_lead_domain(leads[x])] if d]} for x in ids],
                    'evidence_url': None, 'found': core.now()[:10]})
        n += 1
    if n:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
    return n


def run(db, batch: str | None = None, dry_run: bool = False, rules: set[str] | None = None, extras: bool = True,
        frozen_batches=None) -> dict:
    """Plan and (unless dry_run) apply. `rules` limits the automatic merges to those rules (e.g. {'register'}); the rest
    stay as proposals; extras=False skips group facts and review list. -> {'counts', 'merges': applied or proposed, 'groups', 'review_added', 'plan'}."""
    p = plan(db, batch, frozen_batches)
    merges = [m for m in p['merges'] if rules is None or m['rule'] in rules]
    out = {'counts': p['counts'], 'merges': merges, 'groups': p['groups'], 'review_added': 0, 'applied': [], 'new_groups': 0,
           'doubtful': p['doubtful'],
           'by_rule': {k: sum(1 for m in p['merges'] if m['rule'] == k) for k in {m['rule'] for m in p['merges']}}}
    if dry_run:
        out['review'] = p['review']
        return out
    leads = {l['id']: l for l in core.rows(db, 'SELECT * FROM leads')}
    lines = []
    order = []
    for m in merges:                                         # a survivor that is itself a loser (chains) is handled last
        order.append(m)
    for m in order:
        if db.execute('SELECT excluded FROM leads WHERE id=?', (m['loser'],)).fetchone()[0] is not None:
            continue
        r = apply_merge(db, m)
        out['applied'].append(r)
        lines.append(f'merge {r["loser"]} ({leads[r["loser"]]["name"]}) -> {r["survivor"]} ({leads[r["survivor"]]["name"]}) '
                     f'rule={r["rule"]} key={r["key"]} contacts={r["contacts_moved"]} facts={r["facts_moved"]} channels={r["channels_moved"]}')
    for g in (p['groups'] if extras else []):
        if apply_group(db, g, leads):
            out['new_groups'] += 1
            lines.append(f'group {g["lead"]} ({leads[g["lead"]]["name"]}) -> {g["target"]} ({leads[g["target"]]["name"]}) {g["via"]}')
    db.commit()
    new_doubt = record_doubtful(db, p['doubtful'], leads)
    if new_doubt:
        lines += [f'possible duplicate (not merged) {x["ids"][0]} {x["ids"][1]} rule={x["rule"]} why={x["why"]}' for x in new_doubt]
    out['doubtful_new'] = len(new_doubt)
    out['review_added'] = add_review(db, p['review'], leads) if extras else 0
    if out['review_added']:
        lines.append(f'review list: +{out["review_added"]} entries')
    _log(db, lines)
    return out


def record_doubtful(db, items: list[dict], leads: dict | None = None) -> list[dict]:
    """Store doubtful pairs and re-score both leads so the call notes show them. -> the pairs that were new."""
    ensure_tables(db)
    new = []
    for x in items:
        a, b = x['ids']
        if db.execute('SELECT 1 FROM possible_duplicates WHERE lead_id=? AND other_id=?', (a, b)).fetchone():
            continue
        record_possible(db, a, b, x['rule'], x['key'], commit=False)
        new.append(x)
    db.commit()
    rescore(db, {i for x in new for i in x['ids']})
    return new


def rescore(db, ids) -> int:
    """score.score_lead for every given lead that already has a scores row (call notes are rebuilt there)."""
    from lead_scraper import score
    n = 0
    for i in sorted(ids):
        if db.execute('SELECT 1 FROM scores WHERE lead_id=?', (i,)).fetchone():
            try:
                score.score_lead(db, i, commit=False)
                n += 1
            except Exception:  # noqa: BLE001 - the next score step recomputes it
                pass
    db.commit()
    return n


def block(db, a: str, b: str, reason: str = '', log: bool = True) -> None:
    """Never propose merging / linking this (unordered) pair again."""
    ensure_tables(db)
    x, y = _pair(a, b)
    db.execute('INSERT OR REPLACE INTO merge_block(lead_a, lead_b, reason, created_at) VALUES(?,?,?,?)', (x, y, reason, core.now()))
    db.commit()
    if log:
        _log(db, [f'block {x} {y} reason={reason}'])


def unmerge(db, loser_id: str, reason: str = 'unmerged by hand') -> dict:
    """Undo apply_merge for `loser_id`: loser active again, KPI 13 office fact removed from the survivor, recorded moves
    (merge_moves) moved back, pair blocked, both re-scored. Merges made before merge_moves existed cannot be moved back."""
    ensure_tables(db)
    lo = db.execute('SELECT excluded FROM leads WHERE id=?', (loser_id,)).fetchone()
    if lo is None or not (lo[0] or '').startswith(DUP_PREFIX):
        raise ValueError(f'{loser_id} is not a merged duplicate')
    sid = lo[0][len(DUP_PREFIX):]
    moves = db.execute('SELECT kind, row_id FROM merge_moves WHERE loser=? AND survivor=?', (loser_id, sid)).fetchall()
    back = {'contact': 0, 'fact': 0, 'channel': 0}
    tbl = {'contact': 'contacts', 'fact': 'facts', 'channel': 'channels'}
    for kind, rid_ in moves:
        if kind in tbl:
            back[kind] += db.execute(f'UPDATE {tbl[kind]} SET lead_id=? WHERE id=? AND lead_id=?', (loser_id, rid_, sid)).rowcount
    db.execute('DELETE FROM merge_moves WHERE loser=? AND survivor=?', (loser_id, sid))
    office = db.execute('DELETE FROM facts WHERE id=?', (core.ident(sid, PASS_OFFICE, 13, loser_id),)).rowcount
    db.execute('UPDATE leads SET excluded=NULL, exclusion_evidence=NULL, cluster_id=NULL, updated_at=? WHERE id=?', (core.now(), loser_id))
    block(db, loser_id, sid, reason, log=False)
    rescored = []
    from lead_scraper import score
    for i in (sid, loser_id):
        if db.execute('SELECT 1 FROM scores WHERE lead_id=?', (i,)).fetchone():
            try:
                score.score_lead(db, i, commit=False)
                rescored.append(i)
            except Exception:  # noqa: BLE001
                pass
    db.commit()
    out = {'loser': loser_id, 'survivor': sid, 'moved_back': back, 'moves_recorded': len(moves), 'office_fact_deleted': office,
           'rescored': rescored}
    note = '' if moves else ' (no moves recorded: contacts/facts/channels moved by an older merge cannot be moved back automatically)'
    _log(db, [f'unmerge {loser_id} from {sid} moved_back={back} office_fact_deleted={office} rescored={len(rescored)} blocked '
              f'reason={reason}{note}'])
    return out


def duplicate_ids(db) -> set[str]:
    return {r['id'] for r in core.rows(db, "SELECT id FROM leads WHERE excluded LIKE 'duplicate of %'")}


# ------------------------------------------------------------------ merge point 1: Stage 1 dedup against all leads
def match_existing(db, batch: str, only_ids=None) -> list[dict]:
    """Stage 1 dedup against ALL leads already in the database (PLAN 4.3 step 1, merge point 1): an unresearched,
    non-excluded lead of `batch` that clusters (domain, phone, name + postcode) with an active lead of ANOTHER batch in
    the same city becomes excluded='duplicate of <existing id>' (other cities are the cross-city office rule,
    discovery.apply_cross_city). The existing lead is never changed. only_ids limits the candidates."""
    from lead_scraper import discovery
    mine = core.rows(db, "SELECT * FROM leads WHERE batch=? AND excluded IS NULL AND research_status='not_started'", (batch,))
    if only_ids is not None:
        mine = [r for r in mine if r['id'] in only_ids]
    if not mine:
        return []
    mine_ids = {r['id'] for r in mine}
    # light columns (every key dedup links on) for all other active leads, full rows only for the candidates that can link
    others = core.rows(db, "SELECT id, name, website, general_email, main_phone, postcode FROM leads "
                           "WHERE batch!=? AND excluded IS NULL AND COALESCE(cluster_id, id)=id ORDER BY rowid", (batch,))
    cand = {r['id'] for r in discovery.dedup_candidates(mine, others)}       # only rows that can link to `mine` (proof there)
    others = [r for r in others if r['id'] in cand]
    full = {}
    ids_ = [r['id'] for r in others]
    for i in range(0, len(ids_), 500):
        part = ids_[i:i + 500]
        for r in core.rows(db, f"SELECT * FROM leads WHERE id IN ({','.join('?' * len(part))})", part):
            full[r['id']] = r
    others = [full[i] for i in ids_]
    res = discovery.dedup(mine + others)
    by_id = {r['id']: r for r in mine + others}
    out, ts = [], core.now()
    members = defaultdict(list)
    for i, rep in res.cluster.items():
        members[rep].append(i)
    for rep, ids in members.items():
        existing = [i for i in ids if i not in mine_ids]
        if not existing:
            continue
        main = by_id[existing[0]]
        for i in ids:
            r = by_id.get(i)
            if i not in mine_ids or core.norm(r.get('city')).casefold() != core.norm(main.get('city')).casefold():
                continue
            db.execute('UPDATE leads SET excluded=?, cluster_id=?, updated_at=? WHERE id=? AND excluded IS NULL',
                       (DUP_PREFIX + main['id'], main['id'], ts, i))
            out.append({'duplicate': i, 'main': main['id'], 'city': r.get('city')})
    db.commit()
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog='python -m lead_scraper.merge')
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('block', help='never propose merging this pair again')
    b.add_argument('id_a')
    b.add_argument('id_b')
    b.add_argument('--reason', default='')
    u = sub.add_parser('unmerge', help='undo the merge of a duplicate (loser) and block the pair')
    u.add_argument('loser_id')
    u.add_argument('--reason', default='unmerged by hand')
    a = ap.parse_args(argv)
    db = core.connect()
    if a.cmd == 'block':
        block(db, a.id_a, a.id_b, a.reason)
        print(f'blocked {a.id_a} {a.id_b}')
    else:
        print(json.dumps(unmerge(db, a.loser_id, a.reason), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
