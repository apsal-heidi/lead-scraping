"""Guessed e-mail for senior contacts (PLAN 5.1 step 8b; added 7 Dec 2026, widened 15 Dec 2026). Code only.

Purpose: the second round of contact, after the first call, so sales can show they already have
the address. Never used for cold outreach, never written to `email`, never evidence, never part
of Access, no call-note point.

- Pattern from the published personal addresses of other contacts on the same domain: one address is
  enough (user, 15 Dec 2026; confidence 'single', 2 or more agreeing = 'multi'). A single example must be
  unambiguous: the example person's name must leave exactly one pattern. No guess when personal addresses
  on the domain contradict each other or fit no pattern.
- Targets: every CEO_owner / head_of_department contact with a first and last name and no published personal
  address (cap 5 per lead, by hierarchy), plus the best Access contact per management type (old rule).
- Names: titles dropped; umlauts written the way the firm's own addresses write them (oe/ue/ss or o/u/ss, accents
  folded, apostrophes dropped); hyphenated surnames copy the hyphen style of a hyphenated example, else skipped.
- Role mailboxes (no name token) and mailboxes shared by 2+ persons are neither votes nor vetoes; a pattern with
  >= 3 addresses and <= 20% name-bearing outliers wins.
- The domain must have an MX record. Mail servers are never probed; no test mail is sent.
- Stored in contacts.email_guess (JSON: address, confidence 'multi'|'single', pattern, examples = count,
  example_addresses, type). Never in contacts.email, never a channel, never Access..
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from functools import lru_cache

from .core import jdump, norm, rows

TITLES = re.compile(r'\b(?:herr|frau|dr|prof|dipl|ing|kfm|kffr|mba|b\.?\s?a|m\.?\s?a|ll\.?\s?m|ra|med|rer|nat|pol|'
                    r'jur|oec|habil|h\.?\s?c)\b\.?', re.I)
PATTERNS = {                              # name parts -> local part
    'first.last': lambda f, l: f'{f}.{l}', 'f.last': lambda f, l: f'{f[0]}.{l}', 'last': lambda f, l: l,
    'flast': lambda f, l: f'{f[0]}{l}', 'firstlast': lambda f, l: f'{f}{l}', 'first': lambda f, l: f,
    'first_last': lambda f, l: f'{f}_{l}', 'first-last': lambda f, l: f'{f}-{l}', 'last.first': lambda f, l: f'{l}.{f}',
    'lastf': lambda f, l: f'{l}{f[0]}', 'last.f': lambda f, l: f'{l}.{f[0]}',
}
FREEMAIL = re.compile(r'^(?:gmx\.(?:de|net|at)|web\.de|t-online\.de|gmail\.com|googlemail\.com|yahoo\.\w+|'
                      r'outlook\.\w+|hotmail\.\w+|aol\.\w+|icloud\.com|me\.com|freenet\.de|arcor\.de|posteo\.de|'
                      r'mail\.de|online\.de|live\.\w+|email\.de|vodafone\.de|kabelmail\.de)$')
MIN_EXAMPLES = 1      # personal addresses of other staff that must agree before any guess
MAX_GUESSES = 5       # per lead
# Shared role addresses: a contact with only one of these still gets a guess (7 Dec 2026, M4b run).
GENERIC_LOCAL = re.compile(r'^(?:info|kontakt|contact|office|mail|post|service|verwaltung|hausverwaltung|'
                           r'zentrale|empfang|team|hallo|hello|anfrage|immobilien|vermietung|buero|büro)\d*$')


def personal_email(email: str | None) -> bool:
    return '@' in (email or '') and not GENERIC_LOCAL.match(email.split('@')[0].lower())


EXTRA_FOLD = {'ø': 'o', 'æ': 'ae', 'œ': 'oe', 'ł': 'l', 'đ': 'd', 'ð': 'd', 'þ': 'th'}
UMLAUT_STYLES = {
    'ae': str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss', **EXTRA_FOLD}),
    'a': str.maketrans({'ä': 'a', 'ö': 'o', 'ü': 'u', 'ß': 'ss', **EXTRA_FOLD}),
}


def name_parts(person: str | None) -> tuple[str, str] | None:
    """(first, last) lower-case, titles dropped; middle names ignored; None if not two parts.
    Apostrophes are dropped (O'Brien -> obrien), hyphens kept (Thiele-Lorenzen)."""
    n = TITLES.sub(' ', norm(person))
    n = re.sub(r"['\u2019`\u00b4]", '', n)
    n = re.sub(r'[^\wäöüßÄÖÜ\- ]', ' ', n)
    toks = [t for t in n.split() if len(t) > 1]
    if len(toks) < 2:
        return None
    return toks[0].lower(), toks[-1].lower()


def ascii_part(s: str, style: str, hyphen: bool = True) -> str:
    s = s.lower().translate(UMLAUT_STYLES[style])
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9\-]' if hyphen else r'[^a-z0-9]', '', s.lower())


def match_pattern(person: str, email: str) -> tuple[str, str] | None:
    """(pattern, umlaut style) that turns the person's name into the local part, or None."""
    m = match_patterns(person, email)
    return next(iter(m.items())) if m else None


@lru_cache(maxsize=4096)
def has_mx(domain: str) -> bool:
    try:
        import dns.resolver
        return bool(dns.resolver.resolve(domain, 'MX', lifetime=5))
    except Exception:
        return False


def _match_all(person: str, email: str) -> dict[str, tuple[str, str | None]]:
    """pattern -> (umlaut style, hyphen style). hyphen style 'keep' / 'drop' only where the name has a hyphen that
    the pattern renders (both renderings differ), else None."""
    parts = name_parts(person)
    if not parts or '@' not in (email or ''):
        return {}
    local = email.split('@')[0].lower()
    out: dict[str, tuple[str, str | None]] = {}
    for style in ('ae', 'a'):
        for hy in ('keep', 'drop'):
            f, l = (ascii_part(p, style, hy == 'keep') for p in parts)
            if not f or not l:
                continue
            f2, l2 = (ascii_part(p, style, hy != 'keep') for p in parts)
            for name, fn in PATTERNS.items():
                if name in out or fn(f, l) != local:
                    continue
                differs = fn(f, l) != fn(f2, l2)
                if hy == 'drop' and not differs:
                    continue                                   # same as 'keep'; already tried
                out[name] = (style, hy if differs else None)
    return out


def match_patterns(person: str, email: str) -> dict[str, str]:
    """Every pattern that turns the person's name into the local part -> umlaut style ('ae' preferred)."""
    return {k: v[0] for k, v in _match_all(person, email).items()}


def _name_tokens(person: str | None) -> list[str]:
    parts = name_parts(person)
    toks = set()
    for p in parts or ():
        for style in ('ae', 'a'):
            toks.add(ascii_part(p, style, False))
            toks.update(ascii_part(x, style) for x in p.split('-'))
    return [t for t in toks if t]


def name_bearing(person: str | None, email: str) -> bool:
    """True if the local part carries the person's first or last name (a real personal address, whatever
    the format): a name token of 3+ letters inside it, a short token as a whole segment, or an initial as a
    single-letter segment. Role mailboxes (haustechnik@, ausbildung@) carry none."""
    parts = name_parts(person)
    if not parts:
        return False
    local = email.split('@')[0].lower()
    segs = [x for x in re.split(r'[._\-]', local) if x]
    for t in _name_tokens(person):
        if (len(t) >= 3 and t in local) or t in segs:
            return True
    initials = {ascii_part(p, 'a')[:1] for p in parts}
    return any(len(x) == 1 and x in initials for x in segs)


def shared_mailboxes(contacts: list[dict]) -> set[str]:
    """Addresses that sit on 2+ different persons of the lead (a function mailbox attached to several people)."""
    who: dict[str, set] = {}
    for c in contacts:
        e = (c.get('email') or '').lower()
        if '@' in e:
            who.setdefault(e, set()).add(name_parts(c.get('person')) or norm(c.get('person')).lower())
    return {e for e, w in who.items() if len(w) > 1}


def published_personal(c: dict, shared: set[str]) -> bool:
    """A real personal address of this contact: personal_email, not shared, and for a named person it carries
    a name token (role mailboxes like haustechnik@ do not count as 'published')."""
    e = (c.get('email') or '').lower()
    if not personal_email(e) or e in shared:
        return False
    return not name_parts(c.get('person')) or name_bearing(c.get('person'), e)


def derive_pattern(contacts: list[dict], domain: str) -> tuple[dict | None, str]:
    """(pattern, reason). reason when None: generic_only (no personal address on the domain), no_example (personal
    addresses, none of a named person), contradicting (name-bearing address fits no pattern / patterns differ),
    ambiguous. Role mailboxes (no name token) and shared mailboxes (2+ persons) are neither votes nor vetoes.
    Majority tolerance: a pattern fitting >= 3 addresses with <= 20% of the name-bearing addresses outside it wins."""
    seen: dict[str, dict] = {}
    bad: set[str] = set()
    personal = False
    shared = shared_mailboxes(contacts)
    for c in contacts:
        e = (c.get('email') or '').lower()
        if not e.endswith('@' + domain) or not personal_email(e):
            continue
        personal = True
        if e in shared or not name_parts(c.get('person')):
            continue                                       # shared mailbox / an address of nobody we can read a name for
        m = _match_all(c.get('person'), e)
        if m:
            seen.setdefault(e, {}).update({k: v for k, v in m.items() if k not in seen.get(e, {})})   # one vote per address
        elif name_bearing(c.get('person'), e):
            bad.add(e)                                     # a real personal address in a format we cannot read
    if not personal:
        return None, 'generic_only'
    if not seen:
        return (None, 'contradicting') if bad else (None, 'no_example')
    common = set.intersection(*(set(m) for m in seen.values()))
    fit = seen
    if bad or not common:
        votes = Counter(k for m in seen.values() for k in m)
        top = [k for k, n in votes.items() if n >= 3 and n == max(votes.values())]
        total = len(seen) + len(bad)
        if not top:
            return None, 'contradicting'
        if len(top) > 1:
            return None, 'ambiguous'
        if (total - votes[top[0]]) / total > 0.2:
            return None, 'contradicting'
        fit = {e: m for e, m in seen.items() if top[0] in m}
        common = {top[0]}
    if len(common) > 1:
        return None, 'ambiguous'                           # the names leave several readings
    pattern = next(iter(common))
    if len(fit) < MIN_EXAMPLES:
        return None, 'no_example'
    styles = Counter(m[pattern][0] for m in fit.values())
    hy = Counter(m[pattern][1] for m in fit.values() if m[pattern][1])
    return {'pattern': pattern, 'style': styles.most_common(1)[0][0],
            'hyphen': hy.most_common(1)[0][0] if hy else None,
            'confidence': 'multi' if len(fit) >= 2 else 'single', 'examples': len(fit),
            'example_addresses': sorted(fit)[:3]}, ''


def domain_pattern(contacts: list[dict], domain: str) -> dict | None:
    """Pattern of the firm's published personal addresses on `domain`."""
    return derive_pattern(contacts, domain)[0]


def hyphen_ambiguous(person: str, pat: dict) -> bool:
    """The person's name has a hyphen that the pattern renders, and the domain has no hyphenated example to copy."""
    parts = name_parts(person)
    if not parts or pat.get('hyphen'):
        return False
    f, l = (ascii_part(p, pat['style']) for p in parts)
    f2, l2 = (ascii_part(p, pat['style'], False) for p in parts)
    fn = PATTERNS[pat['pattern']]
    return bool(f and l) and fn(f, l) != fn(f2, l2)


def guess(person: str, domain: str, pat: dict) -> str | None:
    parts = name_parts(person)
    if not parts:
        return None
    keep = pat.get('hyphen') != 'drop'
    f, l = (ascii_part(p, pat['style'], keep) for p in parts)
    if not f or not l:
        return None
    return f"{PATTERNS[pat['pattern']](f, l)}@{domain}"


def senior(c: dict) -> bool:
    from .score import _role
    return _role(c) in ('CEO_owner', 'head_of_department') or bool(c.get('same_as_owner'))


def plan_lead(contacts: list[dict], access_by_type: dict | None = None, mx=has_mx) -> tuple[list[dict], list[dict]]:
    """(guesses, skipped) for one lead's contact rows (id, person, role, role_text, same_as_owner, email, mgmt_type).
    skipped: {'contact_id', 'reason'} for senior candidates without a guess; reason one of has_name_published,
    no_full_name, no_domain, generic_only, no_example, contradicting, ambiguous, ambiguous_hyphen (hyphenated
    surname, no hyphenated example on the domain to copy), no_mx, cap."""
    from .score import hierarchy_key
    by_id = {c['id']: c for c in contacts}
    domains = Counter(d for d in ((c['email'] or '').lower().split('@')[-1] for c in contacts if c.get('email'))
                      if d and not FREEMAIL.match(d))
    shared = shared_mailboxes(contacts)
    published = {name_parts(c['person']) for c in contacts if published_personal(c, shared)} - {None}
    targets: dict = {}                                             # name parts -> (contact, access type)
    for c in sorted((c for c in contacts if senior(c)), key=hierarchy_key):
        targets.setdefault(name_parts(c['person']) or ('', c['id']), (c, None))
    for t, e in (access_by_type or {}).items():                    # old rule: best Access contact per type
        c = by_id.get(e.get('contact_id'))
        if c:
            targets.setdefault(name_parts(c['person']) or ('', c['id']), (c, t))
    out, skipped = [], []
    for key, (c, t) in targets.items():
        sen = senior(c)
        def skip(reason):
            if sen:
                skipped.append({'contact_id': c['id'], 'reason': reason})
        if published_personal(c, shared) or key in published:
            skip('has_name_published')
        elif key[0] == '':
            skip('no_full_name')
        elif len(out) >= MAX_GUESSES:
            skip('cap')
        elif not domains:
            skip('no_domain')
        else:
            reason = 'no_domain'
            for domain, _ in domains.most_common():
                pat, reason = derive_pattern([x for x in contacts if x['id'] != c['id']], domain)
                if not pat:
                    continue
                if hyphen_ambiguous(c['person'], pat):
                    reason = 'ambiguous_hyphen'
                    break
                addr = guess(c['person'], domain, pat)
                if addr and mx(domain):
                    out.append({'contact_id': c['id'], 'address': addr, 'confidence': pat['confidence'],
                                'pattern': pat['pattern'], 'examples': pat['examples'],
                                'example_addresses': pat['example_addresses'], 'type': t or c.get('mgmt_type') or 'all',
                                'person_key': key})
                    reason = ''
                else:
                    reason = 'no_mx'
                break
            if reason:
                skip(reason)
    return out, skipped


def run_lead(db, lead_id: str, access_by_type: dict | None = None, commit: bool = True, mx=has_mx) -> list[dict]:
    """Guess for the senior contacts of the lead (and the best Access contact per type) that have no published e-mail."""
    contacts = rows(db, 'SELECT id, person, role, role_text, same_as_owner, mgmt_type, email FROM contacts '
                        "WHERE lead_id=? AND status='found'", (lead_id,))
    db.execute('UPDATE contacts SET email_guess=NULL WHERE lead_id=?', (lead_id,))
    guesses, _ = plan_lead(contacts, access_by_type, mx)
    shared = shared_mailboxes(contacts)
    out = []
    for g in guesses:
        key = g.pop('person_key')
        body = {k: v for k, v in g.items() if k != 'contact_id'}
        for c in contacts:                                         # every row of that person carries the guess
            if c['id'] == g['contact_id'] or (key[0] and name_parts(c['person']) == key and not published_personal(c, shared)):
                db.execute('UPDATE contacts SET email_guess=? WHERE id=?', (jdump(body), c['id']))
        out.append(g)
    if commit:
        db.commit()
    return out
