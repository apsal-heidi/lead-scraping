"""Role text cleanup and the code-only repair of stored contacts (PLAN 2.4, Access by decision power).

`clean_role` applies the role rules to a (role, role_text) pair, for new extractions (checks.py) and for
stored rows (`python -m lead_scraper.roles repair`):
  - bare Impressum labels ("Vertreten durch", "Inh.", "Verantwortlich ...") are not a role text,
  - qualifications only (Dipl.-Ing., Immobilienkauffrau (IHK), Architekt ...) are not a role,
  - a company name is not a role,
  - a person whose surname is in the company name and who has no other role is the owner-manager,
  - non-target departments (HR, communication/PR/marketing, IT/digital) never count as decision makers.
`find_title` looks for a printed title right after / below a name (stored quote, block, next blocks).
Nothing here calls a model.
"""
from __future__ import annotations

import argparse
import json
import re
import sys

from . import core
from .channels import ROLE_WORDS, find_name, fold, role_after_name, role_from_title

DECISION = ('CEO_owner', 'head_of_department', 'building_manager')

# ---------------------------------------------------------------- wording match (checks, a)
STEMS = ('geschaeftsfuehr', 'geschaeftsleit', 'inhab', 'vorstand', 'prokur', 'leit', 'verwalt', 'betreu',
         'abrechn', 'buchhalt', 'gesellschaft', 'direktor', 'bestand', 'objekt')
_SMALL = {'der', 'die', 'das', 'und', 'fuer', 'von', 'vom', 'zur', 'zum', 'den', 'des', 'bei', 'mit', 'für'}


def _words(s: str) -> list[str]:
    return re.findall(r'[a-z0-9]+', fold(s))


def _stem(w: str) -> str:
    for s in STEMS:
        if w.startswith(s):
            return s
    return w[:max(5, len(w) - 3)]


def close_wording(role_text: str, text: str) -> str | None:
    """The word(s) of `text` that match `role_text` by stem (casefold, umlaut-fold, Geschäftsführer ~
    Geschäftsführung, Leiter ~ Leitung ...), or None. Every significant word of role_text must find a stem."""
    want = [w for w in _words(role_text) if len(w) >= 4 and w not in _SMALL]
    if not want:
        return None
    have = _words(text)
    for w in want:
        if not any(h.startswith(_stem(w)) for h in have):
            return None
    return role_text


def printed_form(role_text: str, text: str) -> str:
    """For a one-word role text matched by stem: the word as printed in `text` (display as on the page)."""
    toks = role_text.split()
    if len(toks) != 1:
        return role_text
    st = _stem(_words(role_text)[0]) if _words(role_text) else ''
    for raw in re.findall(r'[\wäöüÄÖÜß.\-]+', text):
        if fold(raw).startswith(st):
            return raw.strip('.-')
    return role_text


# ---------------------------------------------------------------- rule data
NON_TARGET = re.compile(r'personal|human resources|\bhr\b|talent|recruit|kommunikation|communication|\bpr\b|presse|'
                        r'\bpress\b|marketing|social media|\bit\b|digital|\bedv\b|informationstechn|öffentlichkeits|'
                        r'oeffentlichkeits', re.I)
CEO_TITLE = re.compile(r'gesch[aä]ftsf|gesch[aä]ftsleit|inhaber|managing director|\bceo\b|gesellschafter', re.I)
_LABEL = re.compile(
    r'^(?:(?P<vt>vertreten\s+durch|vertretungsberechtigt(?:e[rn]?)?)'
    r'|(?P<vw>redaktionell\s+verantwortlich(?:e[rn]?)?|verantwortlich(?:e[rn]?)?|v\.?\s?i\.?\s?s\.?\s?d\.?\s?p\.?)'
    r'|(?P<inh>inh\.))(?=\W|$)[\s:,\-–]*(?:(?:den|die|der|ist|sind)\b\s*)?', re.I)
_LABEL_TAIL = re.compile(r'^(?:für|fuer|gemäß|gemaess|nach|i\.?\s?s\.?\s?d)\b', re.I)
COMPANY_WORD = re.compile(r'\b(?:gmbh|mbh|kg|ag|se|ohg|gbr|ug|e\.?\s?v\.?|gruppe|group|holding|co\.?|und co)\b', re.I)
TITLE_WORD = re.compile(r'gesch[aä]fts[fl]|inhaber|vorstand|vorsitz|leit(?:er|ung)|prokur|director|head of|manager|ceo|'
                        r'verwalter|sachbearbeit|referent|assistenz|buchhalt', re.I)
QUAL = re.compile(r'(?<![^\W\d_])(?:' + r'dipl\.?(?:\s?-\s?|\s)?(?:ing|kfm|kffr|bw|jur|inf|oec|ök|oek|\w*wirt\w*|\w*ökonom\w*)[a-zäöü]*\.?|zertifiziert\w*|geprüft\w*|staatlich\w*|ö\.?\s?b\.?\s?u\.?\s?v\.?|'
                  r'immobilienkauf(?:frau|mann)\w*|immobilienfachwirt\w*|immobilienwirt\w*|immobiliensachverständig\w*|'
                  r'architekt\w*|\w*ingenieur\w*|betriebswirt\w*|volkswirt\w*|jurist\w*|kauffrau|kaufmann|'
                  r'\(?\bihk\b\)?|\(?\bfh\b\)?|\(?\btu\b\)?|m\.?\s?a\.?|b\.?\s?a\.?|m\.?\s?sc\.?|b\.?\s?sc\.?|mba|'
                  r'dr\.?|prof\.?|ing\.?|bsc|msc|\(?\bmrics\b\)?|\(?\bcepi\b\)?|und|der|die|zur|zum|für' + r')(?![^\W\d_])', re.I)
# words that are surnames AND place / generic words: no owner inference from them
_GENERIC = {'haus', 'hausverwaltung', 'verwaltung', 'immobilien', 'immobilie', 'wohnen', 'wohn', 'wohnungs', 'stadt',
            'bau', 'park', 'hof', 'nord', 'sued', 'west', 'ost', 'mitte', 'neu', 'alt', 'gross', 'klein', 'hansa',
            'berlin', 'hamburg', 'bremen', 'koeln', 'duesseldorf', 'muenchen', 'frankfurt', 'essen', 'bonn',
            'hannover', 'stuttgart', 'leipzig', 'dresden', 'kiel', 'luebeck', 'hilden', 'langenfeld', 'monheim',
            'ratingen', 'neuss', 'mettmann', 'solingen', 'wuppertal', 'dortmund', 'bochum', 'altona', 'rhein',
            'elbe', 'alster', 'mark', 'lange', 'kurz', 'bremer', 'berliner', 'hamburger', 'kaiser', 'koenig',
            'fuerst', 'immo', 'invest', 'consult', 'capital', 'real', 'estate', 'wall', 'berg', 'tal', 'stein',
            'holz', 'wald', 'feld', 'burg', 'brunnen', 'sonne', 'mond', 'stern', 'rose', 'linde', 'eiche'}


def _surname_parts(person: str) -> list[str]:
    n = re.sub(r'\b(?:herr|frau|dr|prof|dipl|ing|mba)\b\.?', ' ', person or '', flags=re.I)
    toks = re.findall(r"[\wäöüÄÖÜß'-]+", n)
    if len(toks) < 2:
        return []
    return [p for p in re.split(r'-', fold(toks[-1])) if len(p) >= 2]


def _given_names(person: str) -> set[str]:
    n = re.sub(r'\b(?:herr|frau|dr|prof|dipl|ing|mba|med)\b\.?', ' ', person or '', flags=re.I)
    toks = re.findall(r"[\wäöüÄÖÜß'-]+", n)
    return {fold(t) for t in toks[:-1]}


_NOT_FIRST = _GENERIC | {'dr', 'prof', 'gebrueder', 'wohnungsunternehmen', 'familie', 'gmbh', 'mbh', 'ag', 'kg', 'co', 'und',
                         'der', 'die', 'das', 'von', 'van', 'zu', 'hv', 'im', 'ing', 'dipl', 'herr', 'frau', 'gesellschaft',
                         'liegenschaften', 'grundbesitz', 'wohnungsbau'}
_NOT_FIRST_END = ('verwaltung', 'immobilien', 'unternehmen', 'gesellschaft', 'service', 'management', 'makler', 'wohnen',
                  'gruppe', 'group', 'invest', 'consult', 'verwaltungen', 'bau', 'haus', 'immobilie')


def _is_first_name(tok: str) -> bool:
    t = tok.strip(',;()')
    f = fold(t)
    return (len(t) >= 2 and t[0].isupper() and t.replace('-', '').isalpha() and f not in _NOT_FIRST
            and not f.endswith(_NOT_FIRST_END))


def surname_in_company(person: str, company: str, city: str = '') -> bool:
    """The surname is a whole word of the company name. If a first name stands right before it ('Axel Schneider
    Immobilien'), only a person with that first name qualifies (other Schneiders are family or staff)."""
    parts = _surname_parts(person)
    cty = set(_words(city or ''))
    toks = [t for t in (company or '').split() if t.strip(',;()')]
    given = _given_names(person)
    for k, t in enumerate(toks):
        for w in _words(t):
            if w not in parts or w in _GENERIC or w in cty:
                continue
            if k > 0 and _is_first_name(toks[k - 1]):
                if fold(toks[k - 1].strip(',;()')) in given:
                    return True
                continue
            return True
    return False


def _qualification_only(text: str) -> bool:
    rest = QUAL.sub(' ', text)
    return not [w for w in re.findall(r'[^\W\d_]{2,}', rest)]


def _cap(s: str) -> str:
    s = s.strip(' ,;:-–.')
    return s[:1].upper() + s[1:] if s else s


def clean_role(person: str, role: str, role_text: str | None, company: str = '', city: str = '') -> tuple[str, str, list[str]]:
    """(role, role_text, notes) after the Fix-4 / Fix-3 rules. role_text '' = no printed designation."""
    notes: list[str] = []
    text = (role_text or '').strip()
    owner_text = 'Inhaber (Name im Firmennamen)'
    # (a) Impressum labels
    kind, raw = None, text
    for _ in range(3):
        m = _LABEL.match(text)
        if not m:
            break
        kind = kind or ('vt' if m.group('vt') else 'vw' if m.group('vw') else 'inh')
        text = text[m.end():].strip()
        if _LABEL_TAIL.match(text):
            text = ''
    if kind and text and not ROLE_WORDS.search(text):       # 'Verantwortliche Stelle': the label is all there is
        text = ''
    if kind and text:
        notes.append(f'Impressum label removed from {raw!r}')
    if text and re.fullmatch(r'inhaber(?:in)?\s*/\s*in', text, re.I):
        text = 'Inhaber'
    if kind and not text:
        if kind == 'vt':
            return 'CEO_owner', 'Geschäftsführung (Impressum)', [f'bare Impressum label {raw!r}: CEO_owner']
        if kind == 'inh':
            return 'CEO_owner', 'Inhaber', [f'bare Impressum label {raw!r}: CEO_owner']
        notes.append(f'bare content-responsibility label {raw!r} removed')
    if text:
        text = _cap(text) if kind else text
    # (d) a company name is not a role
    own = bool(text) and any(p in set(_words(text)) for p in _surname_parts(person))
    if own and not TITLE_WORD.search(text):
        # The text is the person's own name or an office label with it ('Immobilienbüro Thorsten Boensch'): no
        # designation. An extraction role stays (the model saw the page); staff gets the surname rule below.
        resid = re.sub(r'\b(?:herr\w*|frau|dr|prof|med|dipl)\b\.?', ' ', text, flags=re.I)
        for tok in re.findall(r"[\wäöüÄÖÜß'-]+", person):
            resid = re.sub(re.escape(tok), ' ', resid, flags=re.I)
        if not re.search(r'[^\W\d_]{2,}', resid) or OFFICE_LABEL.search(resid) or _qualification_only(resid):
            notes.append(f'{text!r} is the person\'s name or an office label, not a role')
            if role != 'staff' and not surname_in_company(person, company, city):
                return role, '', notes
            text = ''
    if text and COMPANY_WORD.search(text) and not TITLE_WORD.search(text):
        notes.append(f'company name {text!r} is not a role')
        text = ''
    # (b) qualifications only
    if text and _qualification_only(text):
        notes.append(f'qualification {text!r} is not a role')
        text = ''
    # (c) surname in the company name and no other role: owner-manager
    if not text and surname_in_company(person, company, city):
        return 'CEO_owner', owner_text, notes + ['surname in the company name, no other role: CEO_owner']
    if not text:
        if role != 'staff' and not notes:
            return role, '', notes                  # nothing removed: a kept extraction role (idempotent)
        if role != 'staff':
            notes.append(f'role {role} -> staff: no role text left')
        return 'staff', '', notes
    # Fix 3a: non-target departments
    if role in (*DECISION, 'billing_staff') and NON_TARGET.search(text) and not CEO_TITLE.search(text):
        notes.append(f'role {role} -> staff: non-target department ({text!r})')
        role = 'staff'
    return role, text, notes


# ---------------------------------------------------------------- printed title near a name
def _name_parts(person: str) -> tuple[str, str] | None:
    n = re.sub(r'\b(?:herr|frau|dr|prof|dipl|ing|mba)\b\.?', ' ', person or '', flags=re.I)
    toks = re.findall(r"[\wäöüÄÖÜß'-]+", n)
    return (toks[0], toks[-1]) if len(toks) >= 2 else None


OFFICE_LABEL = re.compile(r'immo|büro|buero|service|verwaltung|kanzlei|makler', re.I)
_SEP_RX = r'[\s·|–—,;:•/]+'
_NOT_TITLE = re.compile(r'zeit|teamplayer|presseanfrage|öffnung|oeffnung', re.I)


def _looks_like_person(t: str) -> bool:
    """'Marvin Sas Ausbildung ...': two capitalised words that are no designation = a name, not a title."""
    w = t.split()
    if re.search(r'manager|officer|director|head|\bvp\b|sales|operations|\|', t, re.I):
        return False
    return len(w) >= 2 and all(x[:1].isupper() and x.isalpha() and not ROLE_WORDS.search(x) for x in w[:2])


def _title_block(text: str) -> str | None:
    """A block that is only a designation ('Geschäftsführung', 'Leiterin Buchhaltung')."""
    t = (text or '').strip(' .')
    if not t or len(t) > 45 or len(t.split()) > 5 or _NOT_TITLE.search(t) or _looks_like_person(t) or re.search(r'\d|@|www|http', t) or not t[0].isupper() or not ROLE_WORDS.search(t):
        return None
    return t


_BEFORE_TITLE = re.compile(r'gesch[aä]ftsf[üu]hrende[rn]?\s+gesellschafter\w*|gesch[aä]ftsf[üu]hr\w*|inhaber\w*|vorstand\w*', re.I)


def title_before(person: str, quote: str) -> str | None:
    """A leading title in the quote itself: 'Geschäftsführer · Robin Dümpert · E-Mail ...' or 'Unsere geschäftsführenden
    Gesellschafter, Dennis Weyerstall und Peter Weyerstall' (names within ~60 characters after the title)."""
    parts = _name_parts(person)
    if not parts or not quote:
        return None
    m = find_name(quote, *parts)
    if not m:
        return None
    pre = quote[:m.start()]
    hits = [h for h in _BEFORE_TITLE.finditer(pre) if not re.search(r'\(\s*$', pre[:h.start()])]   # '(geschäftsführend)' belongs to the name before it
    if not hits or m.start() - hits[-1].end() > 60:
        return None
    t = hits[-1].group(0)
    return t[:1].upper() + t[1:]


_LABEL_BEFORE = re.compile(r'(vertreten\s+durch|vertretungsberechtigt\w*)[\s:,\-–]*(?:(?:den|die|der|ist|sind)\s+)?$', re.I)


def label_before(person: str, quote: str) -> str | None:
    """An Impressum representation label right before the name ('Vertreten durch: Tim Friedrichs'); clean_role
    turns the bare label into CEO_owner 'Geschäftsführung (Impressum)'."""
    parts = _name_parts(person)
    if not parts or not quote:
        return None
    m = find_name(quote, *parts)
    hit = _LABEL_BEFORE.search(quote[max(0, m.start() - 45):m.start()]) if m else None
    return hit.group(1) if hit else None


def find_title(person: str, quote: str, blocks: list[str], below: list[str]) -> str | None:
    """Title printed right after the name in the quote or one of `blocks`, else the first of the `below`
    blocks (next blocks of the same card) that is a bare designation."""
    parts = _name_parts(person)
    if not parts:
        return None
    for text in [quote, *blocks]:
        if text:
            t = role_after_name(text, *parts)
            if t and len(t.split()) <= 6 and not _NOT_TITLE.search(t) and not _looks_like_person(t):
                return t
    t = title_before(person, quote)
    if t:
        return t
    t = label_before(person, quote)
    if t:
        return t
    for b in below:
        t = _title_block(b)
        if t:
            return t
        if role_after_name(b, *parts):                    # another card starts with this name
            break
    return None


def card_below(order: list[str], blocks: dict[str, str], block_id: str, others: list[tuple[str, str]], n: int = 3) -> list[str]:
    """Next blocks of the same card: stop at a block naming another contact or long running text."""
    if block_id not in order:
        return []
    i = order.index(block_id)
    out = []
    for b in order[i + 1:i + 1 + n]:
        txt = blocks[b]
        words = set(_words(txt))
        if len(txt.split()) > 60 or any(f in words and l in words for f, l in others):
            break
        out.append(txt)
    return out


# ---------------------------------------------------------------- repair command
def _before_values(path) -> dict:
    """contact id -> (role, role_text) as stored before the first repair (first log line per contact)."""
    import ast
    out = {}
    try:
        for line in open(path, encoding='utf-8'):
            f = line.rstrip('\n').split('\t')
            if len(f) >= 5 and f[1] not in out:
                try:
                    out[f[1]] = (f[3].split('->')[0], ast.literal_eval(f[4].split('->')[0]))
                except (ValueError, SyntaxError):
                    pass
    except OSError:
        pass
    return out


OWNER_TEXT = 'Inhaber (Name im Firmennamen)'


def repair(db, dry_run: bool = False, log=print, log_path=None) -> dict:
    leads = {r['id']: r for r in core.rows(db, 'SELECT id, name, city FROM leads')}
    before = _before_values(log_path or core.DATA / 'role_repair.tsv')
    pages: dict[str, dict] = {}
    contacts = core.rows(db, "SELECT * FROM contacts ORDER BY lead_id, id")
    by_lead: dict[str, list[dict]] = {}
    for c in contacts:
        by_lead.setdefault(c['lead_id'], []).append(c)

    def page(pid):
        if pid not in pages:
            r = core.rows(db, 'SELECT blocks_json FROM pages WHERE id=?', (pid,))
            try:
                bl = json.loads(r[0]['blocks_json'] or '[]') if r else []
            except json.JSONDecodeError:
                bl = []
            bl = [b for b in bl if isinstance(b, dict) and b.get('id') and (b.get('text') or '').strip()]
            pages[pid] = {'order': [b['id'] for b in bl], 'blocks': {b['id']: b['text'] for b in bl}}
        return pages[pid]

    stats = {'contacts': 0, 'leads': set(), 'title_found': 0, 'role_changed': 0, 'text_changed': 0, 'changes': []}
    for c in contacts:
        if not (c['person'] or '').strip():
            continue
        lead = leads.get(c['lead_id']) or {}
        role, text = c['role'] or 'staff', (c['role_text'] or '').strip()
        found, nquote = None, c['quote']
        if not text and c['quote'] is not None:
            others = [p for p in (_name_parts(o['person']) for o in by_lead[c['lead_id']] if o['id'] != c['id']) if p]
            others = [(fold(f), fold(l)) for f, l in others]
            pg = page(c['page_id']) if c['page_id'] else {'order': [], 'blocks': {}}
            blk = pg['blocks'].get(c['block_id'] or '', '')
            below = card_below(pg['order'], pg['blocks'], c['block_id'], others) if blk else []
            found = find_title(c['person'], c['quote'], [blk] if blk else [], below)
            if found and c['role'] not in (None, 'staff') and role_from_title(found) == 'staff':
                found = None                        # an extraction role is not overridden by a non-title
            if found:
                text, role = found, role_from_title(found)
                if found not in (c['quote'] or '') and found not in blk:        # title printed below the name
                    for i, b in enumerate(below):
                        if found in b:
                            nquote = ' · '.join([c['quote'], *below[:i + 1]])
                            break
                stats['title_found'] += 1
        reverted = False
        if text == OWNER_TEXT and not surname_in_company(c['person'], lead.get('name') or '', lead.get('city') or ''):
            role, text = before.get(c['id'], ('staff', None))                # promotion no longer qualifies: undo it
            text = (text or '').strip()
            reverted = True
        nrole, ntext, notes = clean_role(c['person'], role, text, lead.get('name') or '', lead.get('city') or '')
        if ntext == (c['role_text'] or '').strip() and nrole == c['role'] and nquote == c['quote']:
            continue
        stats['contacts'] += 1
        stats['leads'].add(c['lead_id'])
        stats['role_changed'] += nrole != c['role']
        stats['text_changed'] += ntext != (c['role_text'] or '').strip()
        stats['changes'].append({'id': c['id'], 'lead_id': c['lead_id'], 'person': c['person'],
                                 'role': (c['role'], nrole), 'role_text': (c['role_text'], ntext or None)})
        log(f"{c['lead_id']}\t{c['id']}\t{c['person']}\t{c['role']}->{nrole}\t{c['role_text']!r}->{ntext!r}"
            + (f"\ttitle from page: {found!r}" if found else '') + ('\treverted owner promotion' if reverted else '') + ('\t' + '; '.join(notes) if notes else ''))
        if not dry_run:
            # commit inside the lock: an open write transaction must never wait for write_lock (11 Dec 2026 deadlock:
            # this loop held the SQLite write lock across rows while a Deep thread held write_lock and waited for SQLite)
            if db.in_transaction:
                db.commit()
            with core.write_lock:
                db.execute('UPDATE contacts SET role=?, role_text=?, quote=? WHERE id=?',
                           (nrole, ntext or None, nquote, c['id']))
                db.commit()
    return stats


# ---------------------------------------------------------------- one row per person (16 Dec 2026)
_PERSON_TITLES = {'dr', 'prof', 'dipl', 'ing', 'herr', 'frau', 'mag', 'mba', 'med', 'jur', 'rer', 'nat'}
_PERSONAL = ('mobile', 'direct_dial')
_FILL = ('role_text', 'mgmt_type', 'responsibility', 'email', 'email_guess')


def person_key(person: str | None) -> tuple[str, str] | None:
    """(first, last) of a name, lower case, ascii folded, titles dropped; None for one-word names or when first / last
    token has fewer than 2 letters (such rows are never merged)."""
    toks = []
    for t in re.split(r'[^a-z\-]+', fold(person or '')):
        t = t.strip('-')
        if t and t not in _PERSON_TITLES:
            toks.append(t)
    if len(toks) < 2 or len(toks[0]) < 2 or len(toks[-1]) < 2:
        return None
    return toks[0], toks[-1]


def _empty(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _http(v) -> bool:
    return isinstance(v, str) and v.startswith('http')


def _merge_group(rows_: list[dict]) -> list[list[dict]]:
    """Rows of one person -> sub-groups to merge (one per distinct non-null mgmt_type; NULL rows join the sub-group
    of the best-ranked row), each sorted best first (survivor = first)."""
    from . import score

    def order(c):
        filled = sum(not _empty(c.get(k)) for k in ('phone', 'email', 'role_text', 'mgmt_type'))
        return (*score.hierarchy_rank(c), c.get('phone_type') not in _PERSONAL, not _http(c.get('linkedin')), -filled, c.get('created_at') or '', c['id'])
    rows_ = sorted(rows_, key=order)
    types = []
    for c in rows_:
        if not _empty(c['mgmt_type']) and c['mgmt_type'] not in types:
            types.append(c['mgmt_type'])
    if len(types) <= 1:
        return [rows_]
    groups = {t: [c for c in rows_ if c['mgmt_type'] == t] for t in types}
    best = min(types, key=lambda t: order(groups[t][0]))
    groups[best] += [c for c in rows_ if _empty(c['mgmt_type'])]
    return [sorted(g, key=order) for g in groups.values()]


def dedupe_contacts(db, lead_ids=None, commit: bool = True, snapshot: list | None = None) -> dict:
    """One contacts row per person and lead: same normalised name (person_key) = same person. The survivor is the row
    with the highest hierarchy (score.hierarchy_rank; tie: LinkedIn http, most filled fields, earliest); its empty
    phone / e-mail / role text / mgmt type / responsibility / LinkedIn are filled from the others, its role, quote, url and
    page stay. Rows with different non-null mgmt_type (the Miete / WEG split) stay apart. channels.contact_id of a deleted
    row points to the survivor (channels is the only table that references contacts.id; scores.access_by_type is rebuilt
    by score_lead). Idempotent. lead_ids None = all non-excluded leads. snapshot: list that receives, per merged group,
    the full rows before the change and the repointed channel ids (for a roll-back)."""
    if lead_ids is None:
        lead_ids = [r[0] for r in db.execute('SELECT id FROM leads WHERE excluded IS NULL')]
    lead_ids = list(lead_ids)
    st = {'leads': set(), 'persons_merged': 0, 'rows_deleted': 0, 'channels_repointed': 0, 'survivors_changed': 0}
    for n in range(0, len(lead_ids), 400):
        part = lead_ids[n:n + 400]
        q = ','.join('?' * len(part))
        by: dict = {}
        for r in core.rows(db, f"SELECT * FROM contacts WHERE lead_id IN ({q}) AND COALESCE(status,'found')='found' "
                               "AND person IS NOT NULL AND person!='' ORDER BY lead_id, id", part):
            k = person_key(r['person'])
            if k:
                by.setdefault((r['lead_id'], k), []).append(r)
        with core.write_lock:
            for (lead_id, _k), grp in by.items():
                if len(grp) < 2:
                    continue
                for sub in _merge_group(grp):
                    if len(sub) < 2:
                        continue
                    sv, others = sub[0], sub[1:]
                    upd = {}
                    for f in _FILL:
                        if _empty(sv[f]):
                            v = next((o[f] for o in others if not _empty(o[f])), None)
                            if v is not None:
                                upd[f] = v
                    if sv['phone_type'] not in _PERSONAL or _empty(sv['phone']):
                        # a personal number (mobile / direct dial) of another row beats an empty or office-type one:
                        # merging must not turn a Durchwahl into a plain number (Access would drop)
                        o = next((o for o in others if o['phone_type'] in _PERSONAL and not _empty(o['phone'])), None)
                        if o is None and _empty(sv['phone']):
                            o = next((o for o in others if not _empty(o['phone'])), None)
                        if o:
                            upd['phone'], upd['phone_type'] = o['phone'], o['phone_type']
                    if not _http(sv['linkedin']):
                        v = next((o['linkedin'] for o in others if _http(o['linkedin'])), None)
                        if v:
                            upd['linkedin'] = v
                            upd['linkedin_unsure'] = next((o.get('linkedin_unsure') for o in others if o['linkedin'] == v), None)
                        elif sv['linkedin'] is None and any(o['linkedin'] is not None for o in others):
                            upd['linkedin'] = ''
                    oids = [o['id'] for o in others]
                    ph = ','.join('?' * len(oids))
                    chans = [r[0] for r in db.execute(f'SELECT id FROM channels WHERE contact_id IN ({ph})', oids)]
                    if snapshot is not None:
                        snapshot.append({'lead_id': lead_id, 'survivor_before': dict(sv), 'deleted': [dict(o) for o in others],
                                         'channels_repointed': chans, 'survivor_update': upd})
                    if upd:
                        db.execute(f"UPDATE contacts SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), sv['id']))
                        st['survivors_changed'] += 1
                    if chans:
                        db.execute(f'UPDATE channels SET contact_id=? WHERE contact_id IN ({ph})', (sv['id'], *oids))
                    db.execute(f'DELETE FROM contacts WHERE id IN ({ph})', oids)
                    st['leads'].add(lead_id)
                    st['persons_merged'] += 1
                    st['rows_deleted'] += len(oids)
                    st['channels_repointed'] += len(chans)
            if commit:
                db.commit()
    return st


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Code-only repair of contact roles (no model calls). Idempotent.')
    ap.add_argument('command', choices=['repair'])
    ap.add_argument('--dry-run', action='store_true', help='log the changes, write nothing')
    ap.add_argument('--log', default=str(core.DATA / 'role_repair.tsv'), help='append the change log here')
    a = ap.parse_args(argv)
    db = core.connect()
    db.execute('PRAGMA busy_timeout=60000')
    lines: list[str] = []
    st = repair(db, a.dry_run, log=lambda s: (lines.append(s), print(s)))
    if lines and not a.dry_run:
        with open(a.log, 'a', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
    print(f"{'DRY RUN: ' if a.dry_run else ''}contacts changed: {st['contacts']}, leads: {len(st['leads'])}, "
          f"titles found on page: {st['title_found']}, roles changed: {st['role_changed']}, texts changed: {st['text_changed']}",
          file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
