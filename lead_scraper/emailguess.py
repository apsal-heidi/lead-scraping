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
- Names: titles dropped; umlauts written the way the firm's own addresses write them.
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


UMLAUT_STYLES = {
    'ae': str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss'}),
    'a': str.maketrans({'ä': 'a', 'ö': 'o', 'ü': 'u', 'ß': 'ss'}),
}


def name_parts(person: str | None) -> tuple[str, str] | None:
    """(first, last) lower-case, titles dropped; middle names ignored; None if not two parts."""
    n = TITLES.sub(' ', norm(person))
    n = re.sub(r'[^\wäöüßÄÖÜ\- ]', ' ', n)
    toks = [t for t in n.split() if len(t) > 1]
    if len(toks) < 2:
        return None
    return toks[0].lower(), toks[-1].lower()


def ascii_part(s: str, style: str) -> str:
    s = s.translate(UMLAUT_STYLES[style])
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9\-]', '', s.lower())


def match_pattern(person: str, email: str) -> tuple[str, str] | None:
    """(pattern, umlaut style) that turns the person's name into the local part, or None."""
    parts = name_parts(person)
    if not parts or '@' not in (email or ''):
        return None
    local = email.split('@')[0].lower()
    for style in ('ae', 'a'):
        f, l = (ascii_part(p, style) for p in parts)
        if not f or not l:
            continue
        for name, fn in PATTERNS.items():
            if fn(f, l) == local:
                return name, style
    return None


@lru_cache(maxsize=4096)
def has_mx(domain: str) -> bool:
    try:
        import dns.resolver
        return bool(dns.resolver.resolve(domain, 'MX', lifetime=5))
    except Exception:
        return False


def match_patterns(person: str, email: str) -> dict[str, str]:
    """Every pattern that turns the person's name into the local part -> umlaut style ('ae' preferred)."""
    parts = name_parts(person)
    if not parts or '@' not in (email or ''):
        return {}
    local = email.split('@')[0].lower()
    out: dict[str, str] = {}
    for style in ('ae', 'a'):
        f, l = (ascii_part(p, style) for p in parts)
        if not f or not l:
            continue
        for name, fn in PATTERNS.items():
            if name not in out and fn(f, l) == local:
                out[name] = style
    return out


def derive_pattern(contacts: list[dict], domain: str) -> tuple[dict | None, str]:
    """(pattern, reason). reason when None: generic_only (no personal address on the domain), no_example (personal
    addresses, none of a named person), contradicting (fits no pattern / patterns differ), ambiguous."""
    seen: dict[str, dict] = {}
    personal = bad = False
    for c in contacts:
        e = (c.get('email') or '').lower()
        if not e.endswith('@' + domain) or not personal_email(e):
            continue
        personal = True
        if not name_parts(c.get('person')):
            continue                                       # an address of nobody we can read a name for
        m = match_patterns(c.get('person'), e)
        if m:
            seen[e] = m                                    # one vote per address
        else:
            bad = True
    if not personal:
        return None, 'generic_only'
    if not seen:
        return None, 'no_example'
    if bad:
        return None, 'contradicting'
    common = set.intersection(*(set(m) for m in seen.values()))
    if not common:
        return None, 'contradicting'                       # mixed patterns
    if len(common) > 1:
        return None, 'ambiguous'                           # the names leave several readings
    pattern = next(iter(common))
    if len(seen) < MIN_EXAMPLES:
        return None, 'no_example'
    styles = Counter(m[pattern] for m in seen.values())
    return {'pattern': pattern, 'style': styles.most_common(1)[0][0],
            'confidence': 'multi' if len(seen) >= 2 else 'single', 'examples': len(seen),
            'example_addresses': sorted(seen)[:3]}, ''


def domain_pattern(contacts: list[dict], domain: str) -> dict | None:
    """Pattern of the firm's published personal addresses on `domain`."""
    return derive_pattern(contacts, domain)[0]


def guess(person: str, domain: str, pat: dict) -> str | None:
    parts = name_parts(person)
    if not parts:
        return None
    f, l = (ascii_part(p, pat['style']) for p in parts)
    if not f or not l:
        return None
    return f"{PATTERNS[pat['pattern']](f, l)}@{domain}"


def senior(c: dict) -> bool:
    from .score import _role
    return _role(c) in ('CEO_owner', 'head_of_department') or bool(c.get('same_as_owner'))


def plan_lead(contacts: list[dict], access_by_type: dict | None = None, mx=has_mx) -> tuple[list[dict], list[dict]]:
    """(guesses, skipped) for one lead's contact rows (id, person, role, role_text, same_as_owner, email, mgmt_type).
    skipped: {'contact_id', 'reason'} for senior candidates without a guess; reason one of has_name_published,
    no_full_name, no_domain, generic_only, no_example, contradicting, ambiguous, no_mx, cap."""
    from .score import hierarchy_key
    by_id = {c['id']: c for c in contacts}
    domains = Counter(d for d in ((c['email'] or '').lower().split('@')[-1] for c in contacts if c.get('email'))
                      if d and not FREEMAIL.match(d))
    published = {name_parts(c['person']) for c in contacts if personal_email(c.get('email'))} - {None}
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
        if personal_email(c.get('email')) or key in published:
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
    out = []
    for g in guesses:
        key = g.pop('person_key')
        body = {k: v for k, v in g.items() if k != 'contact_id'}
        for c in contacts:                                         # every row of that person carries the guess
            if c['id'] == g['contact_id'] or (key[0] and name_parts(c['person']) == key and not personal_email(c.get('email'))):
                db.execute('UPDATE contacts SET email_guess=? WHERE id=?', (jdump(body), c['id']))
        out.append(g)
    if commit:
        db.commit()
    return out
