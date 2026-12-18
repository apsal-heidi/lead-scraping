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


PILOT_FMT = search._schema('linkedin_pilot_search', {
    'person': {'type': 'string'},
    'url': {'type': 'string'},
    'name_on_profile': {'type': 'string'},
    'company_on_profile': {'type': 'string'},
    'location_on_profile': {'type': 'string'},
})
_PILOT_OUT = ('Return every LinkedIn profile whose name matches this person: person (as written above), url (the full '
              'linkedin.com/in/<slug> address exactly as it appeared in the search results), name_on_profile, '
              'company_on_profile (current employer or headline company as shown) and location_on_profile (city or region as '
              'shown, empty if not shown). Never guess or construct a url. If nothing is found return an empty list.')


def prompt_exact(lead: dict, people: list[tuple[str, str | None]]) -> str:
    """Pilot variant 1 (16 Dec 2026): exact-name queries, no city; the firm name only as a second query term; related or
    parent firms allowed on the profile; umlaut spelling variants."""
    who = '; '.join(f'{p}{" (" + r + ")" if r else ""}' for p, r in people)
    return (f'Find the LinkedIn profile (linkedin.com/in/...) of {who}, who runs or works for {lead["name"]}. '
            'Run exact-name searches such as "<full name>" LinkedIn, "<full name>" "<company>" and "<full name>" '
            'site:linkedin.com/in, also with ue/oe/ae for umlauts and without titles or middle names. Do not add the city. '
            'The profile may show a related, parent, group or former name of the company: that is fine. ' + _PILOT_OUT)


def prompt_domain(lead: dict, people: list[tuple[str, str | None]]) -> str:
    """Pilot variant 2 (16 Dec 2026): firm website domain and city as context, explicit request for the profile slug."""
    who = '; '.join(f'{p}{" (" + r + ")" if r else ""}' for p, r in people)
    dom = core.domain(lead.get('website'))
    return (f'Find the LinkedIn profile URL (the exact linkedin.com/in/<slug> address) of {who}, a manager or owner of '
            f'{lead["name"]}{" in " + lead["city"] if lead.get("city") else ""}{", website " + dom if dom else ""}. '
            'Search the person\'s name together with the company name' + (f' and with the domain {dom}' if dom else '')
            + ', and look for the profile slug (e.g. linkedin.com/in/first-last-1a2b3c). ' + _PILOT_OUT)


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


SHORT_STOP = {
    'gmbh', 'mbh', 'ug', 'ag', 'kg', 'eg', 'ev', 'ek', 'ohg', 'gbr', 'kgaa', 'se', 'ltd', 'inc', 'llc', 'corp', 'cie',
    'weg', 'hv', 'wev', 'sev', 'it', 'edv', 'pr', 'hr', 'ceo', 'cfo', 'coo', 'cto', 'mba', 'dr', 'prof', 'dipl',
    'hrb', 'hra', 'tmg', 'ihk', 'dsgvo', 'www', 'com', 'net', 'org', 'info', 'mail', 'tel', 'fax', 'team', 'und',
    'der', 'die', 'das', 'den', 'dem', 'des', 'ein', 'fuer', 'von', 'vom', 'zur', 'zum', 'mit', 'the', 'and', 'for',
    'bau', 'haus', 'immo', 'wohn', 'miet', 'hausv', 'ivd', 'rdm', 'vdiv', 'bfw', 'gdw', 'vdm',
    'home', 'life', 'plus', 'best', 'top', 'neu', 'neue', 'alt', 'nord', 'sued', 'west', 'ost', 'bank', 'invest',
    'bremen', 'kiel', 'trier', 'hamm', 'jena', 'gera', 'bonn', 'essen', 'ulm', 'hof', 'fulda', 'celle',
}
_SHORT_SKIP_WORDS = {'und', 'der', 'die', 'das', 'de', 'von', 'vom', 'fuer', 'the', 'of', 'and', 'zu', 'zur', 'in',
                     'an', 'am', 'im', 'gmbh', 'mbh', 'kg', 'ag', 'ug', 'eg', 'ev', 'ek', 'ohg', 'gbr', 'kgaa', 'se',
                     'co', 'e', 'k', 'v', 'ltd', 'inc', 'inh', 'inhaber', 'haftungsbeschraenkt', 'partg', 'mbb'}
_DOM_REST = ('immobilien', 'immo', 'hausverwaltung', 'hausverwaltungen', 'verwaltung', 'verwaltungen', 'hv', 'wohnen',
             'wohnungsbau', 'gruppe', 'group', 'invest', 'real', 'property', 'management', 'makler', 'service')
_IMP_RX = re.compile(r'(?:angaben\s+gem(?:ae|\u00e4)(?:ss|\u00df)[^:]{0,20}:|anbieter:|firma:|verantwortlich[^:]{0,40}:)'
                     r'\s*([^\u00b7|\n]{3,90})|\u00a9\s*(?:\d{4}\s*[-\u2013]?\s*)?(?:\d{4}\s*)?([^\u00b7|\n]{3,70})', re.I)


SHORT_MIN = 3        # 2 would also catch 'EQ Immobilien'; only literal name/domain tokens (a/b) could carry it
_DOTTED = re.compile(r'(?<![a-z])(?:[a-z]\.\s?){2,5}(?![a-z])', re.I)


def _short_words(profile_company: str | None) -> set[str]:
    """Whole-token candidates of a profile company; dotted acronyms (S.K.E.T.) collapse to one token."""
    s = _DOTTED.sub(lambda m: re.sub(r'[^a-z]', '', m.group(0).lower()) + ' ', unicodedata.normalize('NFKD', fold(profile_company)))
    return {t for t in re.split(r'[^a-z]+', s) if SHORT_MIN <= len(t) <= 4}


def _short_ok(t: str, skip: set[str]) -> bool:
    return SHORT_MIN <= len(t) <= 4 and t.isalpha() and t not in SHORT_STOP and t not in skip and t not in GENERIC_TOKENS


def _word_list(text: str | None) -> list[str]:
    return [w for w in re.sub(r'[^a-z0-9]+', ' ', fold(text)).split() if w not in _SHORT_SKIP_WORDS]


def _initials(words: list[str]) -> set[str]:
    return {''.join(w[0] for w in words[:n]) for n in (3, 4) if len(words) >= n and all(w[0].isalpha() for w in words[:n])}


def imprint_names(db, lead_id: str) -> list[str]:
    """Company-name snippets of the lead's stored Impressum/footer texts ('Angaben gemaess ...: <Firma>', '(c) <Firma>')."""
    out = []
    for kind, bj in db.execute("select kind, blocks_json from pages where lead_id=? and kind in "
                               "('impressum','home','kontakt','about','other') limit 40", (lead_id,)):
        try:
            blocks = json.loads(bj or '[]')
        except ValueError:
            continue
        for b in blocks[:80]:
            for m in _IMP_RX.finditer((b.get('text') or '')[:4000]):
                out.append((m.group(1) or m.group(2) or '').strip())
    return out


def short_paths(lead: dict, db=None, imprint: list[str] | None = None) -> dict[str, str]:
    """Short (3-4 letter) firm acronyms that are plausible abbreviations of THIS lead -> validity path:
    a = literal token of the lead name, b = website-domain stem, c = token of an Impressum/footer company name,
    d = initials of the first 3/4 words of the lead name or Impressum company name. The pages table is only read
    when a db is given (or a precomputed `imprint` list)."""
    skip = set(STATE_TOKENS)
    city_words = re.sub(r'[^a-z0-9]+', ' ', fold(lead.get('city'))).split()
    skip.update(city_words)
    skip.update(_initials(city_words) | {w[0] for w in city_words})
    out: dict[str, str] = {}
    name_words = _word_list(lead.get('name'))
    for w in name_words:
        if _short_ok(w, skip):
            out.setdefault(w, 'a')
    dom = core.domain(lead.get('website'))
    if dom:
        label = dom.rsplit('.', 1)[0].split('.')[-1]
        parts = [x for x in re.split(r'[^a-z0-9]+', fold(label)) if x]
        for x in parts[:2]:
            if _short_ok(x, skip):
                out.setdefault(x, 'b')
        joined = ''.join(parts)
        for n in (3, 4):
            t = joined[:n]
            if _short_ok(t, skip) and any(joined[n:].startswith(r) for r in _DOM_REST):
                out.setdefault(t, 'b')
    for t in _initials(name_words):
        if _short_ok(t, skip):
            out.setdefault(t, 'd')
    if imprint is None and db is not None and lead.get('id'):
        imprint = imprint_names(db, lead['id'])
    for txt in imprint or []:
        words = _word_list(txt)
        for w in words:
            if _short_ok(w, skip):
                out.setdefault(w, 'c')
        for t in _initials(words):
            if _short_ok(t, skip):
                out.setdefault(t, 'd')
    return out


def short_tokens(lead: dict, db=None, imprint: list[str] | None = None) -> set[str]:
    return set(short_paths(lead, db, imprint))


_LEGAL_DROP = {'gmbh', 'mbh', 'kg', 'ag', 'ug', 'eg', 'ev', 'co', 'und', 'cokg', 'ek', 'ohg', 'gbr', 'kgaa', 'se', 'e', 'k',
               'v', 'haftungsbeschraenkt', 'inh', 'inhaber'}


def _alnum_words(s: str | None) -> list[str]:
    return [w for w in re.split(r'[^a-z0-9]+', unicodedata.normalize('NFKD', fold(s))) if w]


def alnum_or_contain_path(lead: dict, profile_company: str, person: str | None = None) -> str | None:
    """Additive accept rules for firms with short alphanumeric brand names or only generic words.
    'a' = brand token (3-6 chars with a digit, or an all-caps/camel brand in the lead name) of the lead name / website
    label stands as a whole token in the profile company; 'b' = every non-legal token of the lead name is a whole
    token of the profile company. The person's own name tokens never count."""
    own = set(_tokens(person)) if person else set()
    pcw = set(_alnum_words(profile_company)) - own
    if not pcw or not lead:
        return None
    brand = set()
    raw = lead.get('name') or ''
    for m in re.findall(r'[A-Za-z0-9\u00c0-\u00ff]+', raw):
        w = fold(m)
        if not (3 <= len(w) <= 6) or w in _LEGAL_DROP or w in SHORT_STOP or w in GENERIC_TOKENS or w.isdigit():
            continue
        if any(c.isdigit() for c in w) or (m.isalpha() and (m.isupper() or re.search(r'[a-z][A-Z]', m))):
            brand.add(w)
    dom = core.domain(lead.get('website'))
    if dom:
        for w in re.sub(r'[^a-z0-9]+', ' ', fold(dom.rsplit('.', 1)[0])).split():
            if 3 <= len(w) <= 6 and any(c.isdigit() for c in w) and not w.isdigit():
                brand.add(w)
    if (brand - own) & pcw:
        return 'a'
    lt = [w for w in _alnum_words(raw) if w not in _LEGAL_DROP]
    if (len(lt) >= 2 or (len(lt) == 1 and len(lt[0]) >= 5 and lt[0] not in GENERIC_TOKENS)) \
            and set(lt) <= pcw and set(lt) - own:
        return 'b'
    return None


def company_ok(company: str, profile_company: str, lead: dict | None = None, db=None,
               short: set[str] | dict | None = None, person: str | None = None) -> bool:
    """Existing rule (first distinctive word of the lead name in the profile company); with `lead` also any other
    distinctive name/website token. An empty profile company stays rejected."""
    pc = ' '.join(_tokens(profile_company))
    stem = name_stem(company)
    if lead is None:
        return bool(pc) and bool(stem) and stem in pc
    cands = _short_words(profile_company)                   # whole-token acronym match only, never a substring
    if alnum_or_contain_path(lead, profile_company, person):
        return True
    if not pc and not cands:
        return False
    if pc and stem and stem in pc and stem not in fold(lead.get('city')).split() and stem not in STATE_TOKENS:
        return True
    words = pc.split()
    if any(w.startswith(t) for t in match_tokens(lead) for w in words):
        return True
    if not cands:
        return False
    if cands & match_tokens(lead):                           # dotted acronym (S.K.E.T.) equal to a distinctive token
        return True
    if short is None:
        short = short_tokens(lead, db)
    return bool(cands & set(short))


SECTOR_WORDS = {'immobilien', 'immobilie', 'immo', 'verwaltung', 'verwaltungen', 'hausverwaltung', 'hausverwaltungen',
                'wohnen', 'wohnungsbau', 'makler', 'hausverwalter',
                'wohnungswirtschaft', 'immobilienverwaltung', 'grundbesitz', 'liegenschaften'}
_NAME_LIKE: dict[int, set[str]] = {}


def name_like_words(db) -> set[str]:
    """Tokens that are first/last-name words of >= 3 different contacts: a firm named after a person is ambiguous."""
    k = id(db)
    if k not in _NAME_LIKE:
        cnt: dict[str, set] = {}
        for lid, person in db.execute("select lead_id, person from contacts where person is not null and person<>''"):
            for t in set(_tokens(person)):
                cnt.setdefault(t, set()).add(lid)
        _NAME_LIKE.clear()
        _NAME_LIKE[k] = {t for t, v in cnt.items() if len(v) >= 3}
    return _NAME_LIKE[k]


def company_match_strict(lead: dict, person: str, profile_company: str, db=None, name_like: set[str] | None = None) -> str:
    """Verification-only company check. 'ok' = a distinctive firm token of the lead stands as a whole word in the
    profile company, never counting the person's own name tokens, never a single generic/name-like word alone;
    'none' = no overlap at all (a different firm); 'weak' = overlap that is not enough (single generic word)."""
    own = set(_tokens(person))
    pcw = [w for w in re.split(r'[^a-z0-9]+', unicodedata.normalize('NFKD', fold(profile_company))) if w and w not in own]
    if not pcw:
        return 'none'
    dom = core.domain(lead.get('website'))
    label = set(re.sub(r'[^a-z0-9]+', ' ', fold(dom.rsplit('.', 1)[0])).split()) if dom else set()
    name_w = {w for w in re.sub(r'[^a-z0-9]+', ' ', fold(lead.get('name'))).split()}
    firm = match_tokens(lead) - own                         # lead name + website label; never Impressum/(c) noise
    if name_like is None:
        name_like = name_like_words(db) if db is not None else set()
    short_ok = short_tokens(lead, db)
    whole = {w for w in pcw if w in firm}
    short = {w for w in _short_words(' '.join(pcw)) if w in short_ok and w not in own}
    own_hit = [w for w in re.split(r'[^a-z0-9]+', unicodedata.normalize('NFKD', fold(profile_company)))
               if w in own and w in match_tokens(lead)]
    if not (whole | short | {w for w in pcw if len(w) >= 5 and any(t.startswith(w) or w.startswith(t) for t in firm if len(t) >= 5)}):
        return 'weak' if own_hit else 'none'                # only the person's own surname matches: a firm named after them
    paths = short_paths(lead, db)
    hit = {w for w in whole if w in name_w} | {w for w in short if paths.get(w) in ('a', 'c', 'd') or w in name_w}
    strong = {w for w in hit if w not in GENERIC_TOKENS and w not in _SHORT_SKIP_WORDS
              and (len(w) >= 6 or w in short or (w in label and w in name_w))}
    if not strong:
        return 'weak'                                        # nothing but the website label / a generic word overlaps
    if len(hit) == 1:                                        # a single overlapping word must carry the match alone
        w = next(iter(strong))
        if not (set(pcw) & SECTOR_WORDS):
            extra = [x for x in pcw if len(x) >= 4 and x != w and x not in GENERIC_TOKENS and x not in _SHORT_SKIP_WORDS
                     and x not in SECTOR_WORDS and x not in STATE_TOKENS and not any(n.startswith(x) for n in name_w)]
            if extra:
                return 'weak'                                # 'Walter Tools' / 'Zapf Umzuege': probably another business
    return 'ok'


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
                company_ok(lead['name'], it.get('company_on_profile') or '', lead, db):
            return url
    return None


def _accept(contact: dict, lead: dict, it: dict, seen: set, db=None) -> str | None:
    url = search.clean_url(it.get('url') or '').rstrip('/')
    if not PROFILE_RX.match(url + '/') or not search._seen_match(url, seen):
        return None
    if name_ok(contact['person'], it.get('name_on_profile') or '', url) and \
            company_ok(lead['name'], it.get('company_on_profile') or '', lead, db, person=contact['person']):
        return url
    return None


def find_profiles_lead(db, lead: dict, contacts: list[dict], *, client=None, classify: bool | None = None,
                       unsure_out: dict | None = None, prompt_fn=None, fmt=None, step: str = 'search.linkedin') -> dict[str, str | None]:
    """One search call for all given (senior) contacts of a lead. Returns {person: url or None}.
    classify (default LS_LINKEDIN_CLASSIFY=1): verify-not-reject: only 'verified' candidates are returned; 'plausible'
    ones with an independent evidence line are put into `unsure_out` {person: (url, evidence)}."""
    people = [(c['person'], c.get('role_text')) for c in contacts]
    rec = search.run_search(db, step, lead['id'], (prompt_fn(lead, people) if prompt_fn else lead_prompt(people, lead['name'], lead.get('city'))),
                            fmt or LINKEDIN_LEAD_FMT, city=lead.get('city'), client=client, model=MODEL)
    seen = search._seen(rec)
    out = {}
    if CLASSIFY if classify is None else classify:
        for c in contacts:
            best = classify_lead_person(db, lead, c['person'], rec)
            dec = write_decision(best[1], best[2]) if best else None
            out[c['person']] = best[0] if dec == 'sure' else None
            if dec == 'unsure' and unsure_out is not None:
                unsure_out[c['person']] = (best[0], best[2])
        return out
    for c in contacts:
        out[c['person']] = next((u for it in rec.get('items') or [] if (u := _accept(c, lead, it, seen, db))), None)
    return out


VERIFY_STEP = 'search.linkedin_verify'
VERIFY_CAP_USD = float(os.environ.get('LS_LINKEDIN_VERIFY_CAP', '8.00'))      # hard cap of the verification run (16 Dec 2026)
VERIFY_MAX_CANDS = 3


# 'company' values that name no employer: neither confirm nor contradict
NO_COMPANY = {'selbststaendig', 'selbstaendig', 'self-employed', 'self employed', 'freelance', 'freiberuflich',
              'freelancer', 'not shown in the search result', 'not shown', 'n/a', 'unknown', 'none'}


class VerifyBudgetExceeded(RuntimeError):
    pass


def verify_spent(db) -> float:
    """USD recorded in the usage table for the verification step (all runs, so a restart cannot reset the cap)."""
    return float(db.execute('SELECT COALESCE(SUM(cost_usd),0) FROM usage WHERE step=?', (VERIFY_STEP,)).fetchone()[0] or 0)


def verify_prompt(cands: list[tuple[str, str]], company: str, city: str | None) -> str:
    who = '; '.join(f'{p}: {u}' for p, u in cands)
    return (f'Look up these exact LinkedIn profile URLs (linkedin.com/in/<slug>), each claimed to belong to a person of '
            f'{company}{" in " + city if city else ""}: {who}. For every URL return: person (as written above), url '
            '(exactly as given), the name as shown on that profile, and the headline / current company as shown on '
            'that profile. Return an entry only for profiles you actually found in the search results; leave out the others.')


def _slug(url: str) -> str:
    m = re.search(r'/in/([^/?#]+)', url or '')
    return unquote(m.group(1)).lower() if m else ''


def verify_candidates_lead(db, lead: dict, cands: list[tuple[str, str]], client=None) -> dict[str, str]:
    """One search call for up to 3 (person, candidate profile url) pairs of a lead. -> {url: outcome}:
    'verified' (url in the search trace, name and company as shown on the profile match the lead),
    'contradicted' (the profile is shown with another company), 'inconclusive' (profile not found / no company shown).
    LinkedIn itself is never fetched. Raises VerifyBudgetExceeded once the verification spend reached the cap."""
    cands = cands[:VERIFY_MAX_CANDS]
    if verify_spent(db) >= VERIFY_CAP_USD:
        raise VerifyBudgetExceeded(f'verification spend >= ${VERIFY_CAP_USD:.2f}')
    rec = search.run_search(db, VERIFY_STEP, lead['id'], verify_prompt(cands, lead['name'], lead.get('city')),
                            LINKEDIN_LEAD_FMT, city=lead.get('city'), client=client, model=MODEL)
    seen = search._seen(rec)
    seen_slugs = {_slug(u) for u in seen if PROFILE_RX.match(search.clean_url(u).rstrip('/') + '/')}
    out = {}
    for person, url in cands:
        res = 'inconclusive'
        for it in rec.get('items') or []:
            iu = search.clean_url(it.get('url') or '').rstrip('/')
            if _slug(iu) != _slug(url) or not PROFILE_RX.match(iu + '/'):
                continue
            if not (search._seen_match(iu, seen) or _slug(iu) in seen_slugs):
                continue
            pcomp = it.get('company_on_profile') or ''
            if not name_ok(person, it.get('name_on_profile') or '', iu):
                res = 'contradicted'
            elif not pcomp.strip() or fold(pcomp).strip(' .') in NO_COMPANY:
                continue
            else:
                m = company_match_strict(lead, person, pcomp, db)
                if m == 'ok':
                    res = 'verified'
                    break
                if m == 'none':
                    res = 'contradicted'
        out[url] = res
    return out


# ---------------------------------------------------------------- verify, do not reject (16 Dec 2026)
# Principle: no hard reject on company text. A candidate is a profile url seen in the search trace whose name plausibly is
# the person (tolerant: umlaut/oe/ue, ss/ss, hyphens, middle names and initials, titles). It is then VERIFIED with evidence:
#   verified      strong evidence that the profile is this person at this firm  -> written as sure
#   plausible     name matches, company absent / related / ambiguous            -> written as unsure only with an independent line
#   contradicted  profile of another person, or company clearly another firm AND another city
# Evidence codes: NP/NS = full name on the profile / in the slug, NI = surname + first initial only, NX = profile name is
# another person; CO/CA/CI/CL = profile company matches the lead name+website / alnum brand / Impressum company / a related
# lead of the same person; CW = weak company overlap, CG = only generic words, C0 = no company shown, CD = a different firm;
# PL = the firm's own pages link the profile, CT = citation title names the firm, SF = slug carries a firm token,
# GS = profile seen in another (firm-focused) search trace of the lead, CQ = the firm's LinkedIn company page is in the
# same traces, PT/PC = slug recovered from a post url tied to the firm by title/own link or by company page, XL = same
# profile already on the same person at another lead, AMB = several different verified profiles (never written).
CLASSIFY = os.environ.get('LS_LINKEDIN_CLASSIFY') == '1'
_TITLE_TOK = {'dr', 'prof', 'herr', 'frau', 'dipl', 'ing', 'mag', 'mba', 'rer', 'nat', 'jur', 'med', 'phd', 'ra', 'rae',
              'bsc', 'msc', 'bwl', 'ba', 'ma', 'jun', 'sen', 'kfm', 'oec', 'betriebsw', 'volksw', 'wirt', 'pol', 'soz',
              'arch', 'techn', 'phil', 'habil', 'fh', 'univ', 'cpa', 'mrics', 'rics', 'cfa', 'cmc', 'ius', 'iur', 'hons',
              'pastor', 'pfarrer', 'assessor', 'assessorin', 'rechtsanwaeltin', 'architektin', 'doktor', 'notar', 'rechtsanwalt', 'steuerberater', 'architekt', 'dekan', 'junior', 'senior', 'sr'}
_XLIT = str.maketrans({'\u0131': 'i', '\u0142': 'l', '\u00f8': 'o', '\u0111': 'd', '\u00e6': 'ae', '\u00f0': 'd', '\u0153': 'oe'})


def _fx(s: str | None) -> str:
    return fold((s or '').translate(_XLIT))
_GENERIC_STEMS = ('verwalt', 'immobil', 'haus', 'wohn', 'manage', 'bau', 'invest', 'gruppe', 'group', 'real', 'estate',
                  'propert', 'makler', 'service', 'consult', 'gmbh', 'holding', 'partner')
_PARTICLE = {'von', 'van', 'de', 'der', 'den', 'zu', 'zur', 'vom', 'la', 'le', 'di', 'da', 'ten', 'ter'}
STRONG_EV = {'CO', 'CA', 'CI', 'CL', 'PL', 'CT'}
INDEP_EV = {'GS', 'CQ', 'PC', 'PT', 'SF', 'XL', 'CW', 'CJ'}


def _variants(tok: str) -> set[str]:
    """Spelling variants of a folded name token: umlaut written ue/oe/ae or dropped, ss/s."""
    v = {tok, re.sub(r'ae|oe|ue', lambda m: m.group(0)[0], tok), re.sub(r'ae|oe|ue', '', tok)}
    v |= {x.replace('ss', 's') for x in list(v)}
    return {x for x in v if len(x) >= 2}


def _edit1(a: str, b: str) -> bool:
    """True when a and b differ by exactly one substitution, insertion or deletion."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    a, b = (a, b) if len(a) < len(b) else (b, a)
    return any(a == b[:i] + b[i + 1:] for i in range(len(b)))


def _name_parts(person: str | None) -> tuple[list[str], list[str]]:
    """(first-name parts, last-name parts) of a person: titles dropped, hyphen parts split, middle names ignored."""
    txt = re.split(r'\b(?:geb|geborene|nee)\b', _fx(person))[0].strip(' ,')      # 'Tanja Amm, geb. Hertel'
    if txt.count(',') == 1:                                  # 'Last, First' register order
        left, right = txt.split(',')
        rt = [t for t in re.split(r'[^a-z\-]+', right) if t.strip('-') and t not in _TITLE_TOK]
        if rt and 1 <= len(left.split()) <= 3 and not set(rt) <= {'jr', 'sen', 'jun', 'mba', 'msc', 'bsc'}:
            txt = right + ' ' + left
    toks = [t.strip('-') for t in re.split(r'[^a-z\-]+', txt) if t.strip('-')]
    toks = [t for t in toks if t not in _TITLE_TOK]
    while len(toks) > 1 and (toks[-1] in _PARTICLE or len(toks[-1]) <= 2):      # 'von', 'M.Sc.' at the end
        toks.pop()
    if len(toks) < 2:
        return [], []
    return [p for p in toks[0].split('-') if p], [p for p in toks[-1].split('-') if p]


def _name_tokens(person: str | None) -> list[str]:
    txt = _fx(person)
    return [t.strip('-') for t in re.split(r'[^a-z\-]+', txt) if t.strip('-') and t.strip('-') not in _TITLE_TOK]


def _slug_hay(url: str) -> tuple[set[str], str]:
    slug = _fx(unquote(re.sub(r'[?#].*$', '', url.rsplit('/in/', 1)[-1])).strip('/'))
    slug = re.sub(r'-?(?=[0-9a-f]*\d)[0-9a-f]{6,}$', '', slug)
    return {t for t in re.split(r'[^a-z]+', slug) if t}, re.sub(r'[^a-z]', '', slug)


def name_class(person: str, profile_name: str = '', url: str = '') -> str:
    """'full' (first and last name found in the profile name and/or the url slug), 'partial' (surname plus the first
    name's initial only), 'lastinit' (first name plus the surname's initial only), 'first' (first name only: another
    surname) or 'none'. Tolerant to umlaut spelling, ss, hyphenated names, middle names, titles."""
    first, last = _name_parts(person)
    if not last:
        return 'none'
    ntoks = {t for t in re.split(r'[^a-z0-9]+', _fx(profile_name)) if t}
    stoks, compact = _slug_hay(url) if url else (set(), '')

    def hit(part: str) -> bool:
        return any(v in ntoks or v in stoks or (len(v) >= 4 and v in compact) for v in _variants(part))

    last_hit = all(hit(p) for p in last) or any(len(p) >= 3 and hit(p) for p in last)

    def first_hit() -> bool:
        if not first or len(first[0]) < 2:
            return False
        if hit(first[0]) or all(hit(p) for p in first) or hit(''.join(first)):
            return True
        f0 = first[0]                                          # Chris / Christian, Alex / Alexander
        return len(f0) >= 5 and any(len(t) >= 4 and (f0.startswith(t) or t.startswith(f0)) for t in ntoks | stoks)

    if not last_hit:
        if len(toks_all := _name_tokens(person)) >= 3 and first_hit() and any(len(p) >= 3 and hit(p) for p in toks_all[-2].split('-')):
            return 'full'                                      # double surname / middle name used as surname
        if first and len(ntoks) >= 2 and ntoks <= {first[0][:1], last[-1][:1]} and len(ntoks) == 2:
            return 'partial'                                   # initials only ('J. Z.')
        if first_hit() and any(len(v) >= 7 and any(len(t) >= 7 and _edit1(v, t) for t in ntoks | stoks) for p in last for v in _variants(p)):
            return 'partial'                                   # one-letter typo in a long surname (register or profile)
        li = last[-1][:1]
        one = {t for t in ntoks | stoks if len(t) == 1}        # surname abbreviated on the profile: 'Emanuel L.'
        return 'lastinit' if first_hit() and li in one else 'first' if first_hit() else 'none'
    if first_hit():
        return 'full'
    ini = fold(first[0])[:1] if first else ''
    lastv = {v for p in last for v in _variants(p)}
    pref = lambda t: (len(first[0]) == 1 or len(t) >= 3 and len(os.path.commonprefix([first[0], t])) >= 3) and t.startswith(ini)  # noqa: E731
    if ini and (ini in {t for t in ntoks | stoks if len(t) == 1} or any(pref(t) for t in ntoks | stoks if t not in lastv)
                or any(compact.startswith(ini + v) or compact.endswith(v + ini) for p in last for v in _variants(p) if len(v) >= 4)):
        return 'partial'                                       # initial, or a short form / nickname with the same first letter
    return 'none'


_GENERIC_CO = GENERIC_TOKENS | SECTOR_WORDS | set(_LEGAL_DROP) | NO_COMPANY | {'gmbh', 'mbh'}


def company_evidence(lead: dict, person: str, profile_company: str | None, db=None, imprint: list[str] | None = None,
                     related: list[str] | tuple = ()) -> tuple[str, list[str]]:
    """-> (state, codes). state: 'match' | 'weak' | 'none' (no company shown) | 'diff' (clearly another firm)."""
    pc = (profile_company or '').strip()
    if not pc or fold(pc).strip(' .') in NO_COMPANY:
        return 'none', ['C0']
    codes = []
    strict = company_match_strict(lead, person, pc, db)
    if strict == 'ok':
        codes.append('CO')
    if alnum_or_contain_path(lead, pc, person):
        codes.append('CA')
    name_w = {w for w in re.sub(r'[^a-z0-9]+', ' ', fold(lead.get('name'))).split() if len(w) >= 4 and w not in GENERIC_TOKENS}
    dom = core.domain(lead.get('website'))
    label = set(re.sub(r'[^a-z0-9]+', ' ', fold(dom.rsplit('.', 1)[0])).split()) if dom else set()
    for tag, names in (('CI', imprint or []), ('CL', related)):
        for n in names:
            if n and company_match_strict({'name': n, 'city': lead.get('city'), 'website': None}, person, pc, None, set()) == 'ok':
                if tag == 'CI':      # Impressum text only counts when the lead's website is plausibly its own (label or Impressum name shares a name token)
                    itok = {w for w in re.sub(r'[^a-z0-9]+', ' ', fold(n)).split() if len(w) >= 4 and w not in GENERIC_TOKENS}
                    tag = 'CI' if (itok | label) & name_w else 'CJ'
                codes.append(tag)
                break
    if set(codes) - {'CJ'}:
        return 'match', codes
    if codes:
        return 'weak', codes
    cl = ''.join(w for w in _alnum_words(lead.get('name')) if w not in _LEGAL_DROP)
    cp = ''.join(w for w in _alnum_words(pc) if w not in _LEGAL_DROP)
    if len(cp) >= 8 and len(cl) >= 8 and (cp in cl or cl in cp) and min(len(cp), len(cl)) / max(len(cp), len(cl)) >= 0.6 and cp not in _GENERIC_CO:
        return 'match', ['CO']                                  # same name, other word breaks: 'Beamten-Wohnungs-Verein' / 'Beamtenwohnungsverein'
    words = [w for w in re.split(r'[^a-z0-9]+', fold(pc)) if w]
    if all(w in _GENERIC_CO or len(w) < 3 or any(g in w for g in _GENERIC_STEMS) for w in words):
        return 'weak', ['CG']
    cw = [w for w in re.split(r'[^a-z0-9]+', fold(lead.get('city'))) if len(w) >= 4]
    if any(w.startswith(c) or c.startswith(w) for w in words for c in cw):
        return 'weak', ['CW']                                   # firm named after its city / region: only that overlaps
    return ('weak', ['CW']) if strict == 'weak' else ('diff', ['CD'])


def classify_candidate(lead: dict, person: str, url: str, *, profile_name: str = '', profile_company: str = '',
                       title: str = '', location: str = '', db=None, imprint: list[str] | None = None,
                       related: list[str] | tuple = (), own_links: set[str] | frozenset = frozenset(),
                       ties: set[str] | frozenset = frozenset()) -> tuple[str, list[str]]:
    """Classify one candidate profile of `person` at `lead` -> (class, evidence codes); class is 'verified' | 'plausible' |
    'contradicted' | 'none' (name does not fit: not a candidate). Never rejects on company text alone: a company that is
    clearly another firm only contradicts when the profile location is known and differs from the lead's city."""
    pn = name_class(person, profile_name, '') if profile_name.strip() else None
    sn = name_class(person, '', url)
    state, cc = company_evidence(lead, person, profile_company, db, imprint, related)
    if pn in ('none', 'first'):                         # the name shown on the profile is another person
        return 'contradicted', ['NX']
    nc = ('full' if 'full' in (pn, sn) else 'partial' if 'partial' in (pn, sn)
          else 'lastinit' if 'lastinit' in (pn, sn) else 'none')
    if nc == 'none':
        return 'none', []
    ev = ['NP'] if pn == 'full' else []
    ev += ['NS'] if sn == 'full' else []
    ev += ['NI'] if nc == 'partial' else ['NL'] if nc == 'lastinit' else []
    ev += cc
    slug = _slug(url)
    if any(_slug(u) == slug for u in own_links):
        ev.append('PL')
    if title and company_match_strict(lead, person, title, db) == 'ok':
        ev.append('CT')
    own = set(_tokens(person))
    _, compact = _slug_hay(url)
    if any(len(t) >= 5 and t in compact for t in match_tokens(lead) - own):
        ev.append('SF')
    ev += sorted(ties)
    ev = list(dict.fromkeys(ev))
    city = fold(lead.get('city'))
    loc = re.sub(r'\b(?:deutschland|germany|austria|oesterreich|schweiz|switzerland)\b', '', fold(location)).strip(' ,')
    if state == 'diff' and loc and city and city not in loc:        # a country-only location contradicts nothing
        return 'contradicted', ev
    strong = bool(STRONG_EV & set(ev)) or ('SF' in ev and bool({'GS', 'CQ', 'PC'} & set(ev)))
    if (nc == 'full' and strong) or (nc in ('lastinit', 'partial') and {'CO', 'CA'} & set(ev)) or (nc == 'lastinit' and 'CI' in ev):
        return 'verified', ev
    return 'plausible', ev


def write_decision(cls: str, ev: list[str]) -> str | None:
    """'sure' (verified), 'unsure' (plausible with an independent evidence line, full name, company not another firm), else None."""
    if cls == 'verified':
        return 'sure'
    if cls == 'plausible' and not ({'NI', 'NL', 'NX', 'CD', 'AMB'} & set(ev)) and INDEP_EV & set(ev):
        return 'unsure'
    return None


_PROFILE_LOC_RX = re.compile(r'^(https?://(?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com/in/[^/?#]+?)(?:/[a-z]{2}(?:[-_][A-Za-z]{2})?)?/?$', re.I)


def canon_profile(url: str | None) -> str | None:
    """Profile url without the language suffix LinkedIn appends (.../in/<slug>/de), None when it is not a personal profile."""
    m = _PROFILE_LOC_RX.match(search.clean_url(url or '').rstrip('/') + '/')
    return m.group(1) if m else None


def _trace_candidate_urls(rec: dict, person: str) -> dict[str, str]:
    """{profile url: citation title} of /in/ urls in the record's trace whose slug carries the person's full name."""
    titles = {c.get('url'): c.get('title') or '' for c in rec.get('citations') or [] if isinstance(c, dict)}
    out = {}
    for u in list(rec.get('sources') or []) + list(rec.get('opened') or []) + list(titles):
        cu = canon_profile(u) if isinstance(u, str) else None
        if cu and name_class(person, '', cu) == 'full':
            out.setdefault(cu, titles.get(u, ''))
    return out


def classify_lead_person(db, lead: dict, person: str, rec: dict, *, related=(), ties=frozenset()):
    """Best candidate of one search record for a person: -> (url, class, evidence) or None. Candidates are the model's
    returned items (seen in the trace) and any /in/ url of the trace with the person's full name in the slug."""
    seen = search._seen(rec)
    cands: dict[str, dict] = {}
    for it in rec.get('items') or []:
        raw = search.clean_url(it.get('url') or '').rstrip('/')
        url = canon_profile(raw)
        if url and (search._seen_match(raw, seen) or search._seen_match(url, seen)):
            if name_class(person, it.get('name_on_profile') or '', url) != 'none':
                cands[url] = it
            elif it.get('person') and name_class(person, it['person'], '') != 'none':
                cands[url] = it                                   # attributed to this person but the profile is another name
    for url, title in _trace_candidate_urls(rec, person).items():
        cands.setdefault(url, {'title': title})
    if not cands:
        return None
    imprint = imprint_names(db, lead['id']) if db is not None and lead.get('id') else []
    own = None
    found = []
    rank = {'verified': 3, 'plausible': 2, 'contradicted': 1, 'none': 0}
    for url, it in cands.items():
        if own is None:
            own = {search.clean_url(u).rstrip('/') for u in page_links(db, lead['id'])} if db is not None else set()
        cls, ev = classify_candidate(lead, person, url, profile_name=it.get('name_on_profile') or '',
                                     profile_company=it.get('company_on_profile') or '', title=it.get('title') or '',
                                     location=it.get('location_on_profile') or '', db=db, imprint=imprint, related=related,
                                     own_links=own, ties=ties)
        if cls != 'none':
            found.append((url, cls, ev))
    if not found:
        return None
    best = max(found, key=lambda x: (rank[x[1]], len(x[2])))
    if best[1] in ('verified', 'plausible') and sum(x[1] == best[1] for x in found) > 1:
        return best[0], 'plausible', best[2] + ['AMB']             # several different profiles fit: never written
    return best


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
            if not rec.get('lead_id') or str(rec.get('step')).startswith('search.linkedin') or 'sources' not in rec:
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


def match_public(db, lead: dict, links: set[str] | None = None, classify: bool | None = None) -> int:
    """Set LinkedIn URLs from public links for every named contact (all roles) still without one.
    A link is used only when exactly one link carries the contact's first and last name."""
    if links is None:
        links = page_links(db, lead['id']) | trace_links(lead['id'])
    links = {u for u in (canon_profile(x) for x in links) if u}
    n = 0
    cs = core.rows(db, "SELECT DISTINCT person FROM contacts WHERE lead_id=? AND COALESCE(status,'found')='found' "
                       "AND person IS NOT NULL AND person<>'' AND COALESCE(linkedin,'')=''", (lead['id'],))
    for c in cs:
        hits = [u for u in links if (name_class(c['person'], '', u) == 'full' if (CLASSIFY if classify is None else classify)
                                     else name_ok(c['person'], '', u))]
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


# --- route 3 (18 Dec 2026): second search by employer to turn 'unsicher' candidates into verified ---
EMPLOYER_STEP = 'search.linkedin_employer'
EMPLOYER_FMT = search._schema('linkedin_employer_search', {
    'person': {'type': 'string'},
    'url': {'type': 'string'},
    'name_on_profile': {'type': 'string'},
    'headline': {'type': 'string'},
    'company_on_profile': {'type': 'string'},
    'location_on_profile': {'type': 'string'},
})


def prompt_employer(lead: dict, people: list[tuple[str, str | None]]) -> str:
    """Route 3: search each person together with the employer (firm name and city) and read employer, headline and location
    from the search result."""
    who = '; '.join(f'{p}{" (" + r + ")" if r else ""}' for p, r in people)
    city = lead.get('city')
    return (f'Find the LinkedIn profile (linkedin.com/in/...) of {who}, who works for {lead["name"]}'
            f'{" in " + city if city else ""}. Search the person together with the employer, e.g. '
            f'"<full name>" "{lead["name"]}" and site:linkedin.com/in <full name> {lead["name"]}{" " + city if city else ""}. '
            'For each person return: person (as written above), url (the full linkedin.com/in/<slug> address exactly as it '
            'appeared in the search results), name_on_profile, headline (position text as shown), company_on_profile (current '
            'employer as shown) and location_on_profile (as shown, empty if not shown). Never guess or construct a url. '
            'If nothing is found return an empty list.')


def employer_verdict(db, lead: dict, person: str, cand_url: str, rec: dict, *, imprint: list[str] | None = None,
                     related=()) -> tuple[str, list[str], dict | None]:
    """Route 3 verdict for one person from the employer search record -> (verdict, evidence, item).
    verified: the returned profile url equals the candidate url and its company/headline names this firm (EQ) and the location
    (if shown) does not name another city. inconclusive: same url but no company text, another firm or another city.
    different: another profile of this name whose company names this firm. none: no usable item."""
    seen = search._seen(rec)
    cu = canon_profile(cand_url)
    city = fold(lead.get('city'))
    same, other = None, None
    for it in rec.get('items') or []:
        raw = search.clean_url(it.get('url') or '').rstrip('/')
        url = canon_profile(raw)
        if not url or not (search._seen_match(raw, seen) or search._seen_match(url, seen)):
            continue
        if name_class(person, it.get('name_on_profile') or '', url) == 'none' and not (
                it.get('person') and name_class(person, it['person'], '') != 'none'):
            continue
        if url == cu:
            same = it
        elif other is None and name_class(person, it.get('name_on_profile') or '', url) == 'full':
            other = it

    def texts(it):
        return [t for t in (it.get('company_on_profile'), it.get('headline')) if (t or '').strip()]

    def firm(it):
        codes = []
        for t in texts(it):
            state, cc = company_evidence(lead, person, t, db, imprint, related)
            if state == 'match':
                codes += cc
        return list(dict.fromkeys(codes))

    if same is not None:
        codes = firm(same)
        loc = re.sub(r'\b(?:deutschland|germany|austria|oesterreich|schweiz|switzerland)\b', '',
                     fold(same.get('location_on_profile'))).strip(' ,')
        loc_ok = not loc or not city or city in loc
        if codes and loc_ok:
            return 'verified', ['EQ'] + codes, same
        return 'inconclusive', (['EQ'] if codes else []) + (['LX'] if codes and not loc_ok else []) + \
            ([] if texts(same) else ['C0']), same
    if other is not None and firm(other):
        return 'different', firm(other), other
    return 'none', [], None
