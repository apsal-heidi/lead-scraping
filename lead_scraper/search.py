"""OpenAI web search steps (PLAN 4.2 gap fill, 5.1 steps 1 and 7).

Every call uses the Responses API with the built-in `web_search` tool and returns **URLs only**.
The model's short "why" text is a routing hint for the crawler, never evidence (PLAN 6 row 16):
the crawler fetches each page and the extraction/check steps decide what it proves.

Each search response is cached under data/cache/search/<hash>.json (query -> URLs, usage), so a
re-run of the same query costs nothing. Pass refresh=True to search again.

CLI:
  python -m lead_scraper.search find-website --lead ID
  python -m lead_scraper.search gap --lead ID [--kpis 5,7,8,4]
  python -m lead_scraper.search discover --city Hamburg --postcodes 20095,20099 \
      --terms Hausverwaltung,WEG-Verwaltung --max-calls 4
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import core, portals

SEARCH_CACHE = core.CACHE / 'search'
REASONING_EFFORT = 'low'          # web_search does not run with 'minimal'
MAX_OUTPUT_TOKENS = 6000          # includes reasoning tokens
CONTEXT_SIZE = 'low'
# One responses.create may run several web searches (each billed as a tool call). Cap them.
# Not part of the cache key: changing it does not re-spend on cached queries.
# Measured 7 Dec 2026: gpt-5.4-mini runs one search more than the cap (cap 1 -> 2, 2 -> 3, 3 -> 4);
# gpt-6-luna keeps to it. Per-step caps override the default (LS_CAP_<STEP>, e.g. LS_CAP_GAP=2).
MAX_TOOL_CALLS = 3
STEP_CAPS = {step: int(os.environ.get(f'LS_CAP_{step.split(".")[-1].upper()}', cap))
             for step, cap in {'search.gap': 1, 'search.gap2': 1, 'search.gap3': 1,
                                'search.find_website': 3, 'search.linkedin': 2,
                                'search.linkedin_verify': 3}.items()}

# Directory hosts that list a company but are not its own site (single-company lookups only, 4.2).
DIRECTORY_HOSTS = ('gelbeseiten.de', '11880.com', 'dasoertliche.de', 'dastelefonbuch.de',
                   'goyellow.de', 'meinestadt.de', 'cylex.de', 'branchenbuch', 'golocal.de',
                   'yelp.de', 'yelp.com', 'werkenntdenbesten.de', 'firmenwissen.de',
                   'northdata.de', 'northdata.com', 'unternehmensregister.de',
                   'handelsregister.de', 'companyhouse.de', 'firmania.de', 'wlw.de',
                   'stadtbranchenbuch.com', 'hamburg.de', 'berlin.de', 'koeln.de', 'stadt-koeln.de',
                   'duesseldorf.de', 'hilden.de', 'langenfeld.de', 'kununu.com',
                   'vdiv.de', 'bvi-verwalter.de', 'immobilienscout24.de', 'immowelt.de',
                   'immonet.de', 'kleinanzeigen.de', 'wohnungsboerse.net', 'meinsoftware')
# Association member directories: never the company's own site, but good evidence pages for the
# gap search (KPI 10 membership, sometimes size and segment), so gap_urls keeps them.
ASSOCIATION_HOSTS = ('vdiv.de', 'bvi-verwalter.de')
# Hosts never accepted as a company's own site (social, platforms, job boards, maps).
PLATFORM_HOSTS = ('facebook.com', 'instagram.com', 'linkedin.com', 'xing.com', 'twitter.com',
                  'x.com', 'youtube.com', 'tiktok.com', 'google.com', 'google.de', 'goo.gl',
                  'wikipedia.org', 'stepstone.de', 'indeed.com', 'indeed.de', 'jobware.de',
                  'monster.de', 'glassdoor.de', 'jimdo.com', 'jimdosite.com', 'wixsite.com',
                  'business.site', 'tripadvisor.de', 'trustpilot.com', 'provenexpert.com',
                  'openstreetmap.org', 'apple.com', 'bing.com')
JOB_HOSTS = ('stepstone.de', 'indeed.com', 'indeed.de', 'jobware.de', 'monster.de',
             'arbeitsagentur.de', 'kununu.com', 'xing.com', 'linkedin.com', 'glassdoor.de')
TRACKING_PARAMS = re.compile(r'^(utm_|fbclid$|gclid$|mc_|ref$|srsltid$)')


# ---------------------------------------------------------------- URL helpers
def clean_url(url: str | None) -> str:
    """Normalise a URL: http(s) only, drop fragment and tracking params (OpenAI adds utm_source)."""
    u = (url or '').strip().strip('<>()[]"\'.,;')
    if not u or re.match(r'^(mailto|tel|javascript|data):', u, re.I):
        return ''
    if '://' not in u:
        u = 'https://' + u
    try:
        p = urlsplit(u)
    except ValueError:
        return ''
    if p.scheme not in ('http', 'https') or not p.hostname or '.' not in p.hostname:
        return ''
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)]
    path = p.path or '/'
    return urlunsplit((p.scheme, p.netloc.lower(), path, urlencode(q), ''))


def _host_in(dom: str, hosts) -> bool:
    return any(dom == h or dom.endswith('.' + h) or (('.' not in h) and h in dom) for h in hosts)


def host_class(url: str) -> str:
    """'directory' | 'platform' | 'job' | 'web' by domain alone."""
    d = core.domain(url)
    if _host_in(d, JOB_HOSTS):
        return 'job'
    if _host_in(d, DIRECTORY_HOSTS) or portals.is_city_portal(d):      # city / county / regional portals (M3)
        return 'directory'
    if _host_in(d, PLATFORM_HOSTS):
        return 'platform'
    return 'web'


# ---------------------------------------------------------------- response parsing
def _as_dict(resp) -> dict:
    if isinstance(resp, dict):
        return resp
    if hasattr(resp, 'model_dump'):
        return resp.model_dump(mode='json', exclude_none=False)
    raise TypeError(f'unexpected response type {type(resp)!r}')


def parse_response(resp) -> dict:
    """Pull everything URL-shaped out of a Responses API result.

    Returns {text, parsed, citations:[{url,title}], sources:[url], opened:[url], queries:[str],
    web_search_calls:int}. `parsed` is the JSON the model wrote (structured output) or None.
    """
    d = _as_dict(resp)
    texts, citations, sources, opened, queries = [], [], [], [], []
    calls = 0
    for item in d.get('output') or []:
        t = item.get('type')
        if t == 'web_search_call':
            calls += 1
            a = item.get('action') or {}
            if a.get('type') == 'search':
                queries += [q for q in (a.get('queries') or []) if q]
                if a.get('query'):
                    queries.append(a['query'])
                sources += [s.get('url') for s in (a.get('sources') or []) if s.get('url')]
            elif a.get('type') in ('open_page', 'find_in_page') and a.get('url'):
                opened.append(a['url'])
        elif t == 'message':
            for c in item.get('content') or []:
                if c.get('type') != 'output_text':
                    continue
                texts.append(c.get('text') or '')
                for an in c.get('annotations') or []:
                    if an.get('type') == 'url_citation' and an.get('url'):
                        citations.append({'url': an['url'], 'title': an.get('title') or ''})
    text = ''.join(texts)
    parsed = None
    if text.strip():
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r'\{.*\}', text, re.S)      # tolerate prose around the JSON
            if m:
                try:
                    parsed = json.loads(m.group(0))
                except json.JSONDecodeError:
                    parsed = None
    dedup = lambda xs: list(dict.fromkeys(clean_url(x) for x in xs if clean_url(x)))  # noqa: E731
    return {'text': text, 'parsed': parsed,
            'citations': [{'url': clean_url(c['url']), 'title': c['title']} for c in citations
                          if clean_url(c['url'])],
            'sources': dedup(sources), 'opened': dedup(opened), 'queries': list(dict.fromkeys(queries)),
            'web_search_calls': calls}


def _usage_dict(usage) -> dict | None:
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage
    if hasattr(usage, 'model_dump'):
        return usage.model_dump(mode='json')
    return {'input_tokens': getattr(usage, 'input_tokens', None),
            'output_tokens': getattr(usage, 'output_tokens', None)}


class _UsageObj:
    def __init__(self, d: dict):
        self.input_tokens = d.get('input_tokens') or 0
        self.output_tokens = d.get('output_tokens') or 0


# ---------------------------------------------------------------- one cached search call
def _schema(name: str, item_props: dict) -> dict:
    return {'type': 'json_schema', 'name': name, 'strict': True, 'schema': {
        'type': 'object', 'additionalProperties': False, 'required': ['results'],
        'properties': {'results': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': list(item_props), 'properties': item_props}}}}}


INSTRUCTIONS = (
    'You are a research assistant finding web pages about German property-management companies. '
    'Use web search. Only return URLs you actually saw in search results or opened; never guess '
    'or construct URLs. Return JSON only, matching the schema. Keep each "why" under 15 words. '
    'An empty results list is a valid answer.')


def cache_key(model: str, prompt: str, fmt: dict, tool: dict) -> str:
    return core.digest(core.jdump({'model': model, 'prompt': prompt, 'format': fmt, 'tool': tool,
                                   'instructions': INSTRUCTIONS}))[:32]


def _tool(city: str | None) -> dict:
    loc = {'type': 'approximate', 'country': 'DE'}
    if city:
        loc['city'] = city
    return {'type': 'web_search', 'search_context_size': CONTEXT_SIZE, 'user_location': loc}


def cache_path(model: str, prompt: str, fmt: dict, city: str | None) -> Path:
    return SEARCH_CACHE / f'{cache_key(model, prompt, fmt, _tool(city))}.json'


CACHE_ONLY_MISSES: dict[str, int] = {}      # LS_SEARCH_CACHE_ONLY=1: cache misses by step (thread-safe via _MISS_LOCK)
_MISS_LOCK = threading.Lock()


def run_search(db, step: str, lead_id: str | None, prompt: str, fmt: dict, *, city: str | None = None,
               client=None, refresh: bool = False, model: str | None = None) -> dict:
    """One web-search call (or its cached result). Returns the cache record:
    {query, model, step, lead_id, at, cached, items, citations, sources, opened, queries,
     web_search_calls, usage}. `items` is the model's structured list."""
    model = model or core.SEARCH_MODEL
    tool = _tool(city)
    path = cache_path(model, prompt, fmt, city)
    if path.exists() and not refresh:
        rec = json.loads(path.read_text())
        rec['cached'] = True
        return rec
    if os.environ.get('LS_SEARCH_CACHE_ONLY') == '1':     # rerun on cached searches only: no call, no cache file
        with _MISS_LOCK:
            CACHE_ONLY_MISSES[step] = CACHE_ONLY_MISSES.get(step, 0) + 1
        return {'query': prompt, 'model': model, 'step': step, 'lead_id': lead_id, 'at': core.now(), 'status': None,
                'items': [], 'parse_ok': False, 'citations': [], 'sources': [], 'opened': [], 'queries': [],
                'web_search_calls': 0, 'usage': None, 'cached': False, 'skipped': 'cache_only'}
    client = client or core.openai_client()
    resp = core.create_response(
        client, model=model, instructions=INSTRUCTIONS, input=prompt, tools=[tool],
        include=['web_search_call.action.sources'], text={'format': fmt},
        reasoning={'effort': REASONING_EFFORT}, max_output_tokens=MAX_OUTPUT_TOKENS,
        max_tool_calls=STEP_CAPS.get(step, MAX_TOOL_CALLS), store=False)
    usage = getattr(resp, 'usage', None) if not isinstance(resp, dict) else resp.get('usage')
    udict = _usage_dict(usage)
    p = parse_response(resp)
    if udict is not None:
        core.log_usage(db, step, lead_id, model, usage if not isinstance(usage, dict) else _UsageObj(usage),
                       tool_calls=p['web_search_calls'] or 0)
    items = (p['parsed'] or {}).get('results') if isinstance(p['parsed'], dict) else None
    rec = {'query': prompt, 'model': model, 'step': step, 'lead_id': lead_id, 'at': core.now(),
           'status': (_as_dict(resp).get('status')), 'items': items or [],
           'parse_ok': items is not None, 'citations': p['citations'], 'sources': p['sources'],
           'opened': p['opened'], 'queries': p['queries'], 'web_search_calls': p['web_search_calls'],
           'usage': udict}
    SEARCH_CACHE.mkdir(parents=True, exist_ok=True)
    core.atomic_write(path, json.dumps(rec, ensure_ascii=False, indent=1))
    rec['cached'] = False
    return rec


def _seen(rec: dict) -> set[str]:
    return set(rec['sources']) | set(rec['opened']) | {c['url'] for c in rec['citations']}


def _seen_match(url: str, seen: set[str], domain_ok: bool = False) -> bool:
    """URL seen in the search trace (same URL ignoring scheme/www/trailing slash). With
    domain_ok, any page on the same domain counts (search hits are often the Impressum while the
    model returns the home page)."""
    k = lambda u: re.sub(r'^https?://(www\.)?', '', u).rstrip('/')  # noqa: E731
    if k(url) in {k(s) for s in seen}:
        return True
    return domain_ok and core.domain(url) in {core.domain(s) for s in seen}


def _lead(lead) -> dict:
    return dict(lead) if not isinstance(lead, dict) else lead


# ---------------------------------------------------------------- 5.1 step 1
WEBSITE_FMT = _schema('website_search', {
    'url': {'type': 'string'},
    'kind': {'type': 'string', 'enum': ['own_site', 'directory', 'other']},
    'confidence': {'type': 'string', 'enum': ['high', 'medium', 'low']},
    'why': {'type': 'string'}})


def website_prompt(lead: dict) -> str:
    addr = ', '.join(x for x in [lead.get('street'), ' '.join(x for x in [lead.get('postcode'), lead.get('city')] if x)] if x)
    phone = f" Phone: {lead['main_phone']}." if lead.get('main_phone') else ''
    return (
        f'Company: "{lead["name"]}". Address: {addr or "unknown"}.{phone}\n'
        'Find (a) this company\'s own website and (b) its entries on Gelbe Seiten (gelbeseiten.de), '
        '11880 (11880.com) and Das Örtliche (dasoertliche.de). Search by name + street + city.\n'
        'kind: own_site = the company\'s own domain (its Impressum names this company at this '
        'address or city); directory = a listing page for exactly this company; other = any other '
        'page clearly about this company. confidence high only if name AND address/city match what '
        'you saw. Do not return pages about a different company with a similar name. '
        'At most 6 results, best first.')


def find_website(db, lead, *, client=None, refresh: bool = False) -> list[dict]:
    """Search for a lead's own website and directory entries (one call).

    Returns ranked [{url, kind: own_site|directory|other, confidence: high|medium|low, why, seen}].
    `kind` is corrected by code: directory/platform/job hosts are never 'own_site'. 'high' needs
    the URL to appear in the search trace. Use best_website() for the value to put in
    leads.website. Nothing is written to the leads table here.
    """
    lead = _lead(lead)
    rec = run_search(db, 'search.find_website', lead.get('id'), website_prompt(lead), WEBSITE_FMT,
                     city=lead.get('city'), client=client, refresh=refresh)
    seen = _seen(rec)
    out, done = [], set()
    for it in rec['items']:
        url = clean_url(it.get('url'))
        if not url or url in done:
            continue
        done.add(url)
        hc = host_class(url)
        kind = it.get('kind') if it.get('kind') in ('own_site', 'directory', 'other') else 'other'
        conf = it.get('confidence') if it.get('confidence') in ('high', 'medium', 'low') else 'low'
        if hc == 'directory':
            kind = 'directory'
        elif hc in ('platform', 'job') and kind == 'own_site':
            kind = 'other'
        elif hc == 'web' and kind == 'directory':
            kind = 'other'
        is_seen = _seen_match(url, seen, domain_ok=True)
        if not is_seen and conf == 'high':
            conf = 'medium'
        out.append({'url': url, 'kind': kind, 'confidence': conf, 'why': it.get('why', ''), 'seen': is_seen})
    rank = {'own_site': 0, 'directory': 1, 'other': 2}
    crank = {'high': 0, 'medium': 1, 'low': 2}
    out.sort(key=lambda r: (rank[r['kind']], crank[r['confidence']], not r['seen']))
    return out


def best_website(results: list[dict]) -> str | None:
    """Home page (scheme + host) of the top own_site result with high confidence, else None."""
    for r in results:
        if r['kind'] == 'own_site' and r['confidence'] == 'high' and r['seen']:
            p = urlsplit(r['url'])
            return f'{p.scheme}://{p.netloc}/'
    return None


# ---------------------------------------------------------------- 5.1 step 7
KPI_HINTS = {   # every researched KPI (9 = Google reviews has its own step); PLAN 5.1 step 7b
    1: 'number of apartments the company manages or owns (company total, not group)',
    2: 'which segments it manages: WEG (Wohnungseigentum), rental (Mietverwaltung) or own housing stock',
    3: 'direct phone numbers (Durchwahl, mobile) of named staff, especially building managers',
    5: 'how meters are read (Ablesetermin / Ableser notices, Funkzähler or fernablesbar retrofit, '
       'Rauchwarnmelder do NOT count)',
    6: 'which metering company (Messdienst) reads the meters',
    7: 'end of the contract with the metering provider, a planned switch of Messdienst, or a tender',
    8: 'who prepares the Heizkosten-/Betriebskostenabrechnung (in-house team or an external provider)',
    11: 'which property-management software / ERP the company uses (Domus, Haufe, iX-Haus, Wodis, '
        'Karthago, SAP, ...), e.g. named in its job ads',
    10: 'membership in an association (VDIV, BVI, VNW, GdW regional association, Haus & Grund, IVD)',
    4: 'named building managers (Objektbetreuer, Verwalter, Bestandsbetreuer, Hauswart contacts '
       'per building or neighbourhood) with their buildings/districts',
    # context KPIs (7 Dec 2026): asked in round 1 after the metering points; never a reason to search
    14: 'owner or parent company; above all a takeover by Buena, hallo theo, Odevo/Erste Hausverwaltung, '
        'COTINGA or another investor-backed buyer (news, press releases, the buyer\'s own site)',
    15: 'legal events of the last 5 years: takeover, merger, new shareholders or managing director, '
        'renaming, move of seat (news, press, register notices)',
    13: 'offices or branches of this company in other cities (Standorte, Niederlassungen)',
    12: 'digital tools and processes it uses (owner/tenant portal or app such as casavi or facilioo, '
        'online owners\' meetings, digital invoices), e.g. a software vendor\'s customer story',
    16: 'a sister or partner company that does the property management (Hausverwaltung) for this broker',
    17: 'the person (name and job title) behind an unexplained phone number or e-mail address',   # text replaced by channel_hint
}
CHANNEL_KPI = 17     # pseudo-KPI: unclear phone/e-mail values of the lead; may trigger round 1 on its own
EXTRA_KPIS = (12, 13, 14, 15, 16)      # context extras: asked after the priority KPIs, never a trigger
GAP_FMT = _schema('gap_search', {
    'url': {'type': 'string'},
    'kpis': {'type': 'array', 'items': {'type': 'integer', 'enum': sorted(KPI_HINTS)}},
    'why': {'type': 'string'}})


# Gap search in rounds (PLAN 5.1 step 7b, decided 7 Dec 2026): round 1 is broad (every missing KPI,
# every keyword, as many pages about the company as possible, a cheap model); rounds 2 and 3 ask only
# for what is still missing, told which pages were already read (a stronger model).
_ALL_ROUNDS = (
    {'round': 1, 'step': 'search.gap', 'model': os.environ.get('LS_GAP1_MODEL', 'gpt-6-luna'), 'max_urls': 10},
    {'round': 2, 'step': 'search.gap2', 'model': os.environ.get('LS_GAP2_MODEL', 'gpt-5.4-mini'), 'max_urls': 6},
    {'round': 3, 'step': 'search.gap3', 'model': os.environ.get('LS_GAP3_MODEL', 'gpt-5.4-mini'), 'max_urls': 6},
)
# LS_GAP_ROUNDS: how many rounds run (default 2; round 3 stays available, 8 Dec 2026)
GAP_ROUNDS = _ALL_ROUNDS[:max(1, min(3, int(os.environ.get('LS_GAP_ROUNDS', 2))))]
TRIED_IN_PROMPT = 25        # already-read URLs listed in rounds 2 and 3
# One web search per round (decided 7 Dec 2026). Cap 1 alone still gave 2 searches (mini and luna);
# with this sentence mini ran exactly 1 search with several queries.
ONE_SEARCH = ' Use the web search tool exactly once, with several queries in that one search.'


def gap_prompt(lead: dict, missing: list[int], max_urls: int, round_: int = 1,
               tried: list[str] | None = None, channel_hint: str | None = None) -> str:
    site = core.domain(lead.get('website'))
    main = [k for k in missing if k not in EXTRA_KPIS]
    extra = [k for k in missing if k in EXTRA_KPIS]
    # missing scoring KPIs are the priority; context extras only ride along (7 Dec 2026)
    hint = lambda k: (f'{channel_hint}' if k == CHANNEL_KPI and channel_hint else KPI_HINTS[k])
    wanted = 'PRIORITY (most important first):\n' + '\n'.join(f'- KPI {k}: {hint(k)}' for k in main)
    if extra:
        wanted += ('\nALSO USEFUL, lower priority (only after the priority pages, or when a page also covers '
                   'a priority point):\n' + '\n'.join(f'- KPI {k}: {KPI_HINTS[k]}' for k in extra))
    head = (f'Company: "{lead["name"]}", {lead.get("street") or ""} {lead.get("postcode") or ""} '
            f'{lead.get("city") or ""}'.strip() + (f'. Website: {site}' if site else '') + '.\n')
    sources = ('Good sources: tenant notices and Mieterinfo PDFs (Ablesetermin, Heizkostenabrechnung), '
               'tenant FAQ/Mieterservice pages, tenant and member magazines, annual reports, job ads of this '
               'company (Heizkostenabrechnung, Objektbetreuer, Verwaltungssoftware), cooperative neighbourhood/'
               'Quartier contact pages, team/contact pages, news about this company (also on other sites), '
               'association member directories. ')
    skip = ('Skip pages about other companies, general advice articles, directory listings and the plain '
            'home page. "kpis" = which KPI numbers the page may answer.')
    if round_ == 1:
        return (head + 'Find as many public pages ABOUT THIS COMPANY as you can that may state any of the '
                'following:\n' + wanted + '\n' + sources
                + (f'Cover its own site with several site:{site} queries (different keywords, PDFs) and the '
                   'wider web. ' if site else 'Use several different keywords. ')
                + 'One page often answers several points: list every useful page, not one per point. '
                f'At most {max_urls} URLs, pages for PRIORITY points first. ' + skip + ONE_SEARCH)
    seen = '\n'.join(f'- {u}' for u in (tried or [])[:TRIED_IN_PROMPT])
    return (head + f'Search round {round_}. These pages were already read and did NOT answer the points '
            'below; do not return them:\n' + (seen or '- (none)') + '\n'
            'Find OTHER public pages about this company that state:\n' + wanted + '\n' + sources
            + (f'Try site:{site} searches with other keywords, PDFs and sub-pages, then other sites. ' if site else '')
            + f'At most {max_urls} URLs, pages for PRIORITY points first. ' + skip + ONE_SEARCH)


def gap_urls(db, lead, missing_kpis, *, max_urls: int = 6, client=None, refresh: bool = False,
             round_: int = 1, model: str | None = None, step: str = 'search.gap',
             channel_hint: str | None = None) -> list[dict]:
    """One web-search call for a lead's missing priority KPIs and building-manager contacts.

    missing_kpis: KPI numbers (1, 2, 3, 5, 6, 7, 8, 10, 11 = ERP, and 4 for building-manager contacts).
    Returns up to max_urls [{url, why, kpis, seen, host}], skipping directory hosts and pages
    already in the pages table for this lead. The crawler must fetch each URL; nothing here is
    evidence.
    """
    lead = _lead(lead)
    missing = [k for k in dict.fromkeys(int(k) for k in missing_kpis) if k in KPI_HINTS]
    if not missing:
        return []
    have = set()
    if lead.get('id'):
        have = {clean_url(r['url']) for r in core.rows(db, 'SELECT url FROM pages WHERE lead_id=?', (lead['id'],))}
    tried = sorted(u for u in have if u) if round_ > 1 else None
    rec = run_search(db, step, lead.get('id'), gap_prompt(lead, missing, max_urls, round_, tried, channel_hint), GAP_FMT,
                     city=lead.get('city'), client=client, refresh=refresh, model=model)
    seen = _seen(rec)
    out, done = [], set()
    for it in rec['items']:
        url = clean_url(it.get('url'))
        if not url or url in done or url in have:
            continue
        done.add(url)
        hc = host_class(url)
        if hc == 'directory' and not _host_in(core.domain(url), ASSOCIATION_HOSTS):
            continue
        if urlsplit(url).path in ('', '/') and core.domain(url) == core.domain(lead.get('website')):
            continue                                # the crawler always has the home page
        out.append({'url': url, 'why': it.get('why', ''),
                    'kpis': [k for k in it.get('kpis') or [] if k in KPI_HINTS],
                    'seen': _seen_match(url, seen), 'host': hc})
    out.sort(key=lambda r: not r['seen'])           # stable: model order within each group
    return out[:max_urls]


# ---------------------------------------------------------------- 4.2 discovery gap fill
DISCOVERY_FMT = _schema('discovery_search', {
    'url': {'type': 'string'}, 'name': {'type': 'string'}, 'why': {'type': 'string'}})


def discovery_prompt(city: str, postcode: str, term: str) -> str:
    return (
        f'Find websites of property-management companies ({term}) located in or serving postcode '
        f'{postcode} {city}, Germany. Search for "{term} {postcode} {city}" and close variants. '
        'Return the companies\' OWN website home pages (not directory listings, portals, social '
        'media or brokers that only sell/let). name = company name as shown. At most 15 results.')


def known_domains(db) -> set[str]:
    return {core.domain(r['website']) for r in core.rows(db, "SELECT website FROM leads WHERE website IS NOT NULL AND website<>''")} - {''}


def discovery_gap_fill(db, city: str, postcodes, terms, *, max_calls: int, client=None,
                       refresh: bool = False, stats: dict | None = None) -> list[dict]:
    """Per postcode x term one web-search call; returns candidate firms whose domain is not yet in
    leads: [{name_guess, url, domain, postcode, term, seen}]. Does not insert leads.

    max_calls caps the number of *paid* (non-cached) calls; cached queries are always read.
    `stats`, if given, is filled with {calls_made, cached, skipped_cap, urls_seen, candidates}.
    """
    st = {'calls_made': 0, 'cached': 0, 'skipped_cap': 0, 'urls_seen': 0, 'candidates': 0}
    known = known_domains(db)
    found: dict[str, dict] = {}
    for pc in postcodes:
        for term in terms:
            prompt = discovery_prompt(city, pc, term)
            if refresh or not cache_path(core.SEARCH_MODEL, prompt, DISCOVERY_FMT, city).exists():
                if st['calls_made'] >= max_calls:
                    st['skipped_cap'] += 1
                    continue
                st['calls_made'] += 1
            rec = run_search(db, 'search.discovery', None, prompt, DISCOVERY_FMT, city=city,
                             client=client, refresh=refresh)
            if rec['cached']:
                st['cached'] += 1
            seen = _seen(rec)
            for it in rec['items']:
                url = clean_url(it.get('url'))
                st['urls_seen'] += bool(url)
                dom = core.domain(url)
                if not dom or dom in known or dom in found or host_class(url) != 'web':
                    continue
                found[dom] = {'name_guess': core.norm(it.get('name')), 'url': url, 'domain': dom,
                              'postcode': pc, 'term': term, 'seen': _seen_match(url, seen, domain_ok=True)}
    st['candidates'] = len(found)
    if stats is not None:
        stats.update(st)
    return list(found.values())


# ---------------------------------------------------------------- CLI
def _load_lead(db, lead_id: str) -> dict:
    r = core.rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))
    if not r:
        sys.exit(f'lead {lead_id} not found')
    return r[0]


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog='lead_scraper.search')
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('find-website'); a.add_argument('--lead', required=True)
    a.add_argument('--refresh', action='store_true')
    g = sub.add_parser('gap'); g.add_argument('--lead', required=True)
    g.add_argument('--kpis', default='5,7,8,4'); g.add_argument('--refresh', action='store_true')
    d = sub.add_parser('discover'); d.add_argument('--city', required=True)
    d.add_argument('--postcodes', required=True); d.add_argument('--terms', default='Hausverwaltung')
    d.add_argument('--max-calls', type=int, required=True)
    args = ap.parse_args(argv)
    db = core.connect()
    if args.cmd == 'find-website':
        res = find_website(db, _load_lead(db, args.lead), refresh=args.refresh)
        print(json.dumps({'results': res, 'best_website': best_website(res)}, ensure_ascii=False, indent=1))
    elif args.cmd == 'gap':
        kp = [int(x) for x in args.kpis.split(',') if x.strip()]
        print(json.dumps(gap_urls(db, _load_lead(db, args.lead), kp, refresh=args.refresh), ensure_ascii=False, indent=1))
    else:
        st: dict = {}
        res = discovery_gap_fill(db, args.city, args.postcodes.split(','), args.terms.split(','),
                                 max_calls=args.max_calls, stats=st)
        print(json.dumps({'stats': st, 'candidates': res}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
