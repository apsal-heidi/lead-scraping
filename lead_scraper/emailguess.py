"""Guessed e-mail for the best Access contact (PLAN 5.1 step 8b; added 7 Dec 2026). Code only.

Purpose: the second round of contact, after the first call, so sales can show they already have
the address. Never used for cold outreach, never written to `email`, never evidence, never part
of Access, no call-note point.

- Pattern from the published personal addresses of other contacts on the same domain:
  a guess only when at least 2 other staff addresses agree and none contradicts (user, 7 Dec 2026:
  one example is as good as nothing); no guess when the firm's addresses use mixed patterns.
- Names: titles dropped; umlauts written the way the firm's own addresses write them.
- The domain must have an MX record. Mail servers are never probed; no test mail is sent.
- Stored in contacts.email_guess (JSON: address, confidence, pattern, examples).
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
MIN_EXAMPLES = 2      # personal addresses of other staff that must agree before any guess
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


def domain_pattern(contacts: list[dict], domain: str) -> dict | None:
    """Pattern of the firm's published personal addresses on `domain`."""
    seen = {}
    for c in contacts:
        e = (c.get('email') or '').lower()
        if not e.endswith('@' + domain):
            continue
        m = match_pattern(c.get('person'), e)
        if m:
            seen[e] = m                                    # one vote per address
    if not seen:
        return None
    pats = Counter(p for p, _ in seen.values())
    if len(pats) > 1:
        # 'last' and 'first' collide with other patterns only by accident of short names; any
        # disagreement means mixed patterns: no guess
        return None
    pattern, n = pats.most_common(1)[0]
    if n < MIN_EXAMPLES:                                   # one address is no pattern (user, 7 Dec 2026)
        return None
    styles = Counter(s for _, s in seen.values())
    return {'pattern': pattern, 'style': styles.most_common(1)[0][0], 'confidence': 'high' if n >= 2 else 'low',
            'examples': sorted(seen)[:3]}


def guess(person: str, domain: str, pat: dict) -> str | None:
    parts = name_parts(person)
    if not parts:
        return None
    f, l = (ascii_part(p, pat['style']) for p in parts)
    if not f or not l:
        return None
    return f"{PATTERNS[pat['pattern']](f, l)}@{domain}"


def run_lead(db, lead_id: str, access_by_type: dict, commit: bool = True, mx=has_mx) -> list[dict]:
    """Guess for the best Access contact of each management type that has no published e-mail."""
    contacts = rows(db, "SELECT id, person, email FROM contacts WHERE lead_id=? AND status='found'", (lead_id,))
    by_id = {c['id']: c for c in contacts}
    db.execute('UPDATE contacts SET email_guess=NULL WHERE lead_id=?', (lead_id,))
    out = []
    domains = Counter(d for d in ((c['email'] or '').lower().split('@')[-1] for c in contacts if c.get('email'))
                      if d and not FREEMAIL.match(d))
    published = {name_parts(c['person']) for c in contacts if personal_email(c.get('email'))} - {None}
    for t, e in (access_by_type or {}).items():
        c = by_id.get(e.get('contact_id'))
        if not c or personal_email(c.get('email')) or name_parts(c['person']) in published:
            continue
        for domain, _ in domains.most_common():
            pat = domain_pattern([x for x in contacts if x['id'] != c['id']], domain)
            if not pat:
                continue
            addr = guess(c['person'], domain, pat)
            if addr and mx(domain):
                g = {'address': addr, 'confidence': pat['confidence'], 'pattern': pat['pattern'],
                     'examples': pat['examples'], 'type': t}
                db.execute('UPDATE contacts SET email_guess=? WHERE id=?', (jdump(g), c['id']))
                out.append({'contact_id': c['id'], **g})
            break
    if commit:
        db.commit()
    return out
