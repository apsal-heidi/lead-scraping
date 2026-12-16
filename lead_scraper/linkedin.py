"""LinkedIn profile URLs for contacts, PLAN 5.1 step 7c.

1. Public links first, for every named contact (no API cost): linkedin.com/in/ links on the lead's
   own crawled pages (raw HTML in the fetch cache) and in the search traces we already paid for
   (gap search sources). Accepted when first and last name are in the URL slug.
2. Explicit search only for senior people (CEO / owner / Vorstand / head of department) still
   without a link. Never for other staff. MODE 'lead' (default) = one call for all of a lead's senior
   people; 'person' = one call per person (LS_LINKEDIN_MODE). Model: LS_LINKEDIN_MODEL (gpt-6-luna).
 LinkedIn itself is never fetched (its terms forbid automated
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

import json
import os
import re
import threading
import unicodedata
from urllib.parse import unquote

from lead_scraper import core, search
from lead_scraper.discovery import GENERIC_TOKENS, fold, name_stem

SENIOR_ROLES = ('CEO_owner', 'head_of_department')
MAX_PER_LEAD = 3
# Decided 7 Dec 2026 (33-lead test): one call per lead with gpt-6-luna found 30 profiles vs 26 for one
# mini call per person, at $0.013 vs $0.072 per lead.
MODE = os.environ.get('LS_LINKEDIN_MODE', 'lead')        # 'lead' | 'person'
MODEL = os.environ.get('LS_LINKEDIN_MODEL', 'gpt-6-luna')
LINK_RX = re.compile(r'https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+', re.I)
LINK_RX_B = re.compile(LINK_RX.pattern.encode(), re.I)       # raw HTML bodies are bytes
PROFILE_RX = re.compile(r'^https?://([a-z]{2,3}\.)?(www\.)?linkedin\.com/in/[^/?#]+/?$', re.I)

LINKEDIN_FMT = search._schema('linkedin_search', {
    'url': {'type': 'string'},
    'name_on_profile': {'type': 'string'},
    'company_on_profile': {'type': 'string'},
})
LINKEDIN_LEAD_FMT = search._schema('linkedin_lead_search', {
    'person': {'type': 'string'},
    'url': {'type': 'string'},
    'name_on_profile': {'type': 'string'},
    'company_on_profile': {'type': 'string'},
})


def prompt(person: str, role: str | None, company: str, city: str | None) -> str:
    return (f'Find the LinkedIn profile (linkedin.com/in/...) of {person}'
            f'{", " + role if role else ""} at {company}{" in " + city if city else ""}. '
            'Return only profiles of this exact person at this company: url, the name as shown on the '
            'profile, and the company as shown. If none is found, return an empty list.')


def lead_prompt(people: list[tuple[str, str | None]], company: str, city: str | None) -> str:
    who = '; '.join(f'{p}{" (" + r + ")" if r else ""}' for p, r in people)
    return (f'Find the LinkedIn profiles (linkedin.com/in/...) of these people at {company}'
            f'{" in " + city if city else ""}: {who}. Return only profiles of these exact people at this '
            'company: person (as written above), url, the name as shown on the profile, and the company as '
            'shown. Leave out people you cannot find.')


def _tokens(s: str | None) -> list[str]:
    s = unicodedata.normalize('NFKD', fold(s))
    return [t for t in re.split(r'[^a-z]+', s) if len(t) >= 3 and t not in {'dr', 'herr', 'frau', 'prof', 'dipl'}]


def name_ok(person: str, profile_name: str, url: str) -> bool:
    """First and last name of the person (titles dropped) in the profile name or URL slug."""
    toks = _tokens(person)
    hay = ' '.join(_tokens(profile_name)) + ' ' + ' '.join(_tokens(url.rsplit('/in/', 1)[-1]))
    return len(toks) >= 2 and all(t in hay for t in toks)      # first + last name, never surname alone


STATE_TOKENS = {'baden', 'wuerttemberg', 'bayern', 'berlin', 'brandenburg', 'bremen', 'hessen', 'mecklenburg',
                'vorpommern', 'niedersachsen', 'nordrhein', 'rheinland', 'pfalz', 'saarland', 'sachsen', 'anhalt',
                'schleswig', 'holstein', 'thueringen', 'deutschland', 'germany'}


def match_tokens(lead: dict) -> set[str]:
    """Distinctive firm tokens of a lead: non-generic words (>=4 letters) of its name, plus the words of its website
    domain label (roeder-hausverwaltungen-gmbh.de -> roeder); never the lead's own city or a state name."""
    skip = set(STATE_TOKENS)
    for t in re.sub(r'[^a-z0-9]+', ' ', fold(lead.get('city'))).split():
        skip.add(t)
    out = set()
    texts = [lead.get('name') or '']
    dom = core.domain(lead.get('website'))
    if dom:
        texts.append(dom.rsplit('.', 1)[0].replace('-', ' ').replace('.', ' '))
    for text in texts:
        for t in re.sub(r'[^a-z0-9]+', ' ', fold(text)).split():
            if len(t) >= 4 and not t.isdigit() and t not in GENERIC_TOKENS and t not in skip:
                out.add(t)
    return out


def company_ok(company: str, profile_company: str, lead: dict | None = None) -> bool:
    """Existing rule (first distinctive word of the lead name in the profile company); with `lead` also any other
    distinctive name/website token. An empty profile company stays rejected."""
    pc = ' '.join(_tokens(profile_company))
    if not pc:
        return False
    stem = name_stem(company)
    if lead is None:
        return bool(stem) and stem in pc
    if stem and stem in pc and stem not in fold(lead.get('city')).split() and stem not in STATE_TOKENS:
        return True
    words = pc.split()
    return any(w.startswith(t) for t in match_tokens(lead) for w in words)


def find_profile(db, lead: dict, contact: dict, *, client=None) -> str | None:
    rec = search.run_search(db, 'search.linkedin', lead['id'],
                            prompt(contact['person'], contact.get('role_text'), lead['name'], lead.get('city')),
                            LINKEDIN_FMT, city=lead.get('city'), client=client, model=MODEL)
    seen = search._seen(rec)
    for it in rec.get('items') or []:
        url = search.clean_url(it.get('url') or '').rstrip('/')
        if not PROFILE_RX.match(url + '/'):
            continue
        if not search._seen_match(url, seen):
            continue
        if name_ok(contact['person'], it.get('name_on_profile') or '', url) and \
                company_ok(lead['name'], it.get('company_on_profile') or '', lead):
            return url
    return None


def _accept(contact: dict, lead: dict, it: dict, seen: set) -> str | None:
    url = search.clean_url(it.get('url') or '').rstrip('/')
    if not PROFILE_RX.match(url + '/') or not search._seen_match(url, seen):
        return None
    if name_ok(contact['person'], it.get('name_on_profile') or '', url) and \
            company_ok(lead['name'], it.get('company_on_profile') or '', lead):
        return url
    return None


def find_profiles_lead(db, lead: dict, contacts: list[dict], *, client=None) -> dict[str, str | None]:
    """One search call for all given (senior) contacts of a lead. Returns {person: url or None}."""
    people = [(c['person'], c.get('role_text')) for c in contacts]
    rec = search.run_search(db, 'search.linkedin', lead['id'], lead_prompt(people, lead['name'], lead.get('city')),
                            LINKEDIN_LEAD_FMT, city=lead.get('city'), client=client, model=MODEL)
    seen = search._seen(rec)
    out = {}
    for c in contacts:
        out[c['person']] = next((u for it in rec.get('items') or [] if (u := _accept(c, lead, it, seen))), None)
    return out


def page_links(db, lead_id: str) -> set[str]:
    """linkedin.com/in/ links in the raw HTML of the lead's crawled pages (fetch cache, no network)."""
    from lead_scraper import crawl
    f = crawl.Fetcher()
    out = set()
    for r in core.rows(db, 'SELECT url FROM pages WHERE lead_id=?', (lead_id,)):
        res = f._cache_get(r['url'])
        if res and res.body:
            body = res.body if isinstance(res.body, bytes) else res.body.encode()
            out |= {m.decode('utf-8', 'ignore') for m in LINK_RX_B.findall(body)}
    return out


_TRACE_INDEX: dict[str, set[str]] = {}
_TRACE_FILES: set[str] = set()
_TRACE_LOCK = threading.Lock()


def trace_links(lead_id: str) -> set[str]:
    """linkedin.com/in/ links in the lead's cached search traces (sources, citations, opened pages).
    The cache is indexed once per process; later calls read only files written since."""
    with _TRACE_LOCK:
        # os.listdir + a set difference: ~20 ms for 49k cache files; Path.glob took 1.5 s per call, once per Deep lead,
        # under this lock, so all Deep workers queued here (12 Dec 2026)
        try:
            names = {n for n in os.listdir(search.SEARCH_CACHE) if n.endswith('.json')}
        except OSError:
            names = set()
        for name in sorted(names - _TRACE_FILES):
            path = search.SEARCH_CACHE / name
            try:
                rec = json.loads(path.read_text())
            except (OSError, ValueError):
                continue                           # half-written: picked up on a later call
            _TRACE_FILES.add(path.name)
            if not rec.get('lead_id') or rec.get('step') == 'search.linkedin' or 'sources' not in rec:
                continue
            links = {u for u in search._seen(rec) if LINK_RX.match(u)}
            if links:
                _TRACE_INDEX.setdefault(rec['lead_id'], set()).update(links)
        return set(_TRACE_INDEX.get(lead_id, ()))


POST_RX = re.compile(r'https?://(?:([a-z]{2,3})\.)?(?:www\.)?linkedin\.com/(?:posts|pulse)/([a-z0-9\-%]+?)(?:_|-activity-|/)', re.I)
POST_RX_B = re.compile(POST_RX.pattern.encode(), re.I)
_HEXID = re.compile(r'-(?=[0-9a-f]*\d)[0-9a-f]{6,}$')
_POST_INDEX: dict[str, dict[str, str]] = {}                  # lead_id -> {post url: citation title}
_POST_FILES: set[str] = set()
_COMPANY_INDEX: dict[str, set[str]] = {}                    # lead_id -> linkedin.com/company/<slug> urls seen in its traces
COMPANY_RX = re.compile(r'https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/company/[^/?#]+', re.I)


def _post_slug(url: str) -> tuple[str, str] | None:
    """(host prefix, author slug) of a linkedin.com/posts|pulse url when the slug is a person's (id suffix)."""
    m = POST_RX.match(url or '')
    if not m:
        return None
    slug = m.group(2).lower()
    return ((m.group(1) or 'www').lower(), slug) if _HEXID.search(slug) else None


def trace_posts(lead_id: str) -> dict[str, str]:
    """{linkedin post/pulse url: page title (citation title, may be '')} in the lead's cached search traces
    (all steps, including search.linkedin; no network)."""
    with _TRACE_LOCK:
        try:
            names = {n for n in os.listdir(search.SEARCH_CACHE) if n.endswith('.json')}
        except OSError:
            names = set()
        for name in sorted(names - _POST_FILES):
            try:
                text = (search.SEARCH_CACHE / name).read_text()
            except OSError:
                continue
            if 'linkedin.com/' not in text:
                _POST_FILES.add(name)
                continue
            try:
                rec = json.loads(text)
            except ValueError:
                continue
            _POST_FILES.add(name)
            if not rec.get('lead_id'):
                continue
            titles = {c.get('url'): c.get('title') or '' for c in rec.get('citations') or [] if isinstance(c, dict)}
            for u in list(rec.get('sources') or []) + list(rec.get('opened') or []) + list(titles):
                if isinstance(u, str) and COMPANY_RX.match(u):
                    _COMPANY_INDEX.setdefault(rec['lead_id'], set()).add(u)
                if isinstance(u, str) and POST_RX.match(u):
                    d = _POST_INDEX.setdefault(rec['lead_id'], {})
                    d[u] = d.get(u) or titles.get(u, '')
        return dict(_POST_INDEX.get(lead_id, {}))


def page_posts(db, lead_id: str) -> set[str]:
    """linkedin.com/posts|pulse links in the raw HTML of the lead's own crawled pages."""
    from lead_scraper import crawl
    f = crawl.Fetcher()
    out = set()
    for r in core.rows(db, 'SELECT url FROM pages WHERE lead_id=?', (lead_id,)):
        res = f._cache_get(r['url'])
        if res and res.body:
            body = res.body if isinstance(res.body, bytes) else res.body.encode()
            out |= {m.group(0).decode('utf-8', 'ignore') for m in POST_RX_B.finditer(body)}
    return out


def post_candidates(db, lead: dict, people: list[str], posts: dict[str, str] | None = None,
                    own: set[str] | None = None, companies: set[str] | None = None) -> list[tuple[str, str, str]]:
    """[(person, candidate profile url, tie)] from post/pulse urls whose author slug carries first AND last name.
    tie = why the post belongs to the firm: 'own' (post linked on the firm's own pages), 'title' (post url/title names a
    distinctive firm token or the website domain), 'company' (the same traces list the firm's LinkedIn company page,
    slug with a firm token), or '' = unverified."""
    if posts is None:
        posts = trace_posts(lead['id'])
    if own is None:
        own = page_posts(db, lead['id'])
    if companies is None:
        trace_posts(lead['id'])
        companies = set(_COMPANY_INDEX.get(lead['id'], ()))
    toks = match_tokens(lead)
    dom = core.domain(lead.get('website'))
    ctext = re.sub(r'[^a-z0-9]+', ' ', fold(' '.join(unquote(re.sub(r'^.*/company/', '', c)) for c in companies)))
    out = []
    for person in people:
        found = {}
        for u, title in list(posts.items()) + [(u, '') for u in own]:
            ps = _post_slug(u)
            if not ps or not name_ok(person, '', ps[1]):
                continue
            rest = re.split(r'/(?:posts|pulse)/', u, 1)[-1]
            rest = rest.split('_', 1)[1] if '_' in rest else ''           # post title words; the author slug itself ties nothing
            hay = re.sub(r'[^a-z0-9]+', ' ', fold(unquote(rest) + ' ' + title))
            ptoks = set(_tokens(person))                      # the person's own name ties nothing to the firm
            tie = ('own' if u in own else 'title' if any(t in hay for t in toks - ptoks) or (bool(dom) and dom in fold(title))
                   else 'company' if any(t in ctext for t in toks - ptoks) else '')
            cand = f'https://{ps[0]}.linkedin.com/in/{ps[1]}'
            found[cand] = found.get(cand) or tie
        if len(found) == 1:                                 # ambiguous slugs are never taken
            (cand, tie), = found.items()
            out.append((person, cand, tie))
    return out


# ties written automatically; 'company' (only ~78% precise in the hand-check) stays computed but needs opt-in
AUTO_TIES = ('own', 'title')


def match_public(db, lead: dict, links: set[str] | None = None) -> int:
    """Set LinkedIn URLs from public links for every named contact (all roles) still without one.
    A link is used only when exactly one link carries the contact's first and last name."""
    if links is None:
        links = page_links(db, lead['id']) | trace_links(lead['id'])
    links = {search.clean_url(u).rstrip('/') for u in links if PROFILE_RX.match(search.clean_url(u).rstrip('/') + '/')}
    n = 0
    cs = core.rows(db, "SELECT DISTINCT person FROM contacts WHERE lead_id=? AND COALESCE(status,'found')='found' "
                       "AND person IS NOT NULL AND person<>'' AND COALESCE(linkedin,'')=''", (lead['id'],))
    for c in cs:
        hits = [u for u in links if name_ok(c['person'], '', u)]
        if not hits:                                        # profile slug from a post/pulse url, tied to the firm
            hits = [u for _, u, tied in post_candidates(db, lead, [c['person']]) if tied in AUTO_TIES]
        if len(hits) == 1:
            db.execute('UPDATE contacts SET linkedin=? WHERE lead_id=? AND person=?', (hits[0], lead['id'], c['person']))
            n += 1
    db.commit()
    return n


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


def run(db, pairs: list[tuple[dict, dict]], *, client=None, mode: str | None = None) -> dict:
    """Explicit search for the given (lead, senior contact) pairs. linkedin = URL, or '' when searched and
    not found. Contacts that already have a value (public link or earlier search) are skipped."""
    mode = mode or MODE
    looked = found = 0
    todo: dict[str, tuple[dict, list[dict]]] = {}
    for lead, c in pairs:
        cur = core.rows(db, 'SELECT linkedin FROM contacts WHERE lead_id=? AND person=? LIMIT 1',
                        (lead['id'], c['person'])) if db is not None else []
        val = cur[0]['linkedin'] if cur else c.get('linkedin')
        if val is not None or not is_senior(c):   # already looked up / matched; never search non-senior staff
            continue
        todo.setdefault(lead['id'], (lead, []))[1].append(c)
    if not todo:
        return {'looked_up': 0, 'found': 0}
    client = client or core.openai_client()
    for lead, cs in todo.values():
        if mode == 'lead':
            res = find_profiles_lead(db, lead, cs, client=client)
        else:
            res = {c['person']: find_profile(db, lead, c, client=client) for c in cs}
        for c in cs:
            url = res.get(c['person'])
            db.execute('UPDATE contacts SET linkedin=? WHERE lead_id=? AND person=?', (url or '', lead['id'], c['person']))
            looked += 1
            found += bool(url)
        db.commit()
    return {'looked_up': looked, 'found': found}
