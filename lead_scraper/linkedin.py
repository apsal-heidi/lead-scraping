"""LinkedIn profile URLs for senior contacts (CEO / owner / Vorstand / head of department), PLAN 5.1 step 8b.

One OpenAI web-search call per person. LinkedIn itself is never fetched (its terms forbid automated
access); only profile URLs that appear in the search results are used. Code accepts a URL only if:
- it is a personal profile URL (linkedin.com/in/<slug>),
- it appears in the search trace (sources / citations), not only in the model's answer,
- the person's name is in the result's name or the URL slug, and
- the company is named in the result (first distinctive word of the company name).

Runs inside the deep pass (pipeline.deep_lead, up to MAX_PER_LEAD senior people per lead); the
`linkedin` pipeline step backfills leads researched before that:

    python -m lead_scraper.pipeline linkedin --batch hamburg --sample pilot1,pilot2
"""
from __future__ import annotations

import re
import unicodedata

from lead_scraper import core, search
from lead_scraper.discovery import fold, name_stem

SENIOR_ROLES = ('CEO_owner', 'head_of_department')
MAX_PER_LEAD = 3
PROFILE_RX = re.compile(r'^https?://([a-z]{2,3}\.)?(www\.)?linkedin\.com/in/[^/?#]+/?$', re.I)

LINKEDIN_FMT = search._schema('linkedin_search', {
    'url': {'type': 'string'},
    'name_on_profile': {'type': 'string'},
    'company_on_profile': {'type': 'string'},
})


def prompt(person: str, role: str | None, company: str, city: str | None) -> str:
    return (f'Find the LinkedIn profile (linkedin.com/in/...) of {person}'
            f'{", " + role if role else ""} at {company}{" in " + city if city else ""}. '
            'Return only profiles of this exact person at this company: url, the name as shown on the '
            'profile, and the company as shown. If none is found, return an empty list.')


def _tokens(s: str | None) -> list[str]:
    s = unicodedata.normalize('NFKD', fold(s))
    return [t for t in re.split(r'[^a-z]+', s) if len(t) >= 3 and t not in {'dr', 'herr', 'frau', 'prof', 'dipl'}]


def name_ok(person: str, profile_name: str, url: str) -> bool:
    """First and last name of the person (titles dropped) in the profile name or URL slug."""
    toks = _tokens(person)
    hay = ' '.join(_tokens(profile_name)) + ' ' + ' '.join(_tokens(url.rsplit('/in/', 1)[-1]))
    return len(toks) >= 2 and all(t in hay for t in toks)      # first + last name, never surname alone


def company_ok(company: str, profile_company: str) -> bool:
    stem = name_stem(company)
    return bool(stem) and stem in ' '.join(_tokens(profile_company))


def find_profile(db, lead: dict, contact: dict, *, client=None) -> str | None:
    rec = search.run_search(db, 'search.linkedin', lead['id'],
                            prompt(contact['person'], contact.get('role_text'), lead['name'], lead.get('city')),
                            LINKEDIN_FMT, city=lead.get('city'), client=client,
                            meta={'person': contact['person'], 'company': lead['name'], 'city': lead.get('city')})
    seen = search._seen(rec)
    for it in rec.get('items') or []:
        url = search.clean_url(it.get('url') or '').rstrip('/')
        if not PROFILE_RX.match(url + '/'):
            continue
        if not search._seen_match(url, seen):
            continue
        if name_ok(contact['person'], it.get('name_on_profile') or '', url) and \
                company_ok(lead['name'], it.get('company_on_profile') or ''):
            return url
    return None


def is_senior(c: dict) -> bool:
    return c.get('role') in SENIOR_ROLES or bool(c.get('same_as_owner'))


def senior_contacts(db, lead_id: str, k: int = MAX_PER_LEAD) -> list[dict]:
    """Up to k named senior people of a lead, CEO/owner/Vorstand first, not yet looked up first."""
    cs = core.rows(db, "SELECT * FROM contacts WHERE lead_id=? AND COALESCE(status,'found')='found' "
                       "AND person IS NOT NULL AND person<>'' ORDER BY id", (lead_id,))
    seen, out = set(), []
    for c in sorted((c for c in cs if is_senior(c)),
                    key=lambda c: (c.get('role') != 'CEO_owner', c.get('linkedin') is not None)):
        key = fold(c['person'])
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out[:k]


def run(db, pairs: list[tuple[dict, dict]], *, client=None) -> dict:
    """Look up the given (lead, contact) pairs. linkedin = URL, or '' when searched and not found."""
    looked = found = 0
    client = client or core.openai_client()
    for lead, c in pairs:
        if c.get('linkedin') is not None:          # already looked up
            continue
        url = find_profile(db, lead, c, client=client)
        db.execute('UPDATE contacts SET linkedin=? WHERE lead_id=? AND person=?', (url or '', lead['id'], c['person']))
        db.commit()
        looked += 1
        found += bool(url)
    return {'looked_up': looked, 'found': found}
