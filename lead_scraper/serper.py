"""Serper (Google results) as an alternative search backend (PLAN 5.1 step 7b search-method test).

Same contract as search.run_search, so every search step (find website, gap search, LinkedIn,
discovery fill) works unchanged with either backend:

1. a model writes the Google queries for the task (no web access; gpt-5.4-mini),
2. Serper runs them (Google results: title, link, snippet),
3. a model picks the URLs from the result list into the step's schema.

The search trace (`sources`) is the list of result links, so the same code checks apply: a URL the
selector returns that is not among the results is not trusted (search._seen_match). Snippets are
never evidence; the crawler fetches the pages.

Switch: LS_SEARCH_BACKEND=serper, or `--search serper` on the pipeline. Key file: serper.key in
the repo root (git-ignored). Every Serper query and both model calls are cached and logged in
`usage` (model 'serper' rows count queries in tool_calls).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from . import core

SERPER_URL = 'https://google.serper.dev/search'
SERPER_KEY_FILE = Path(os.environ.get('SERPER_KEY_FILE', core.ROOT / 'serper.key'))
SERPER_CACHE = core.CACHE / 'serper'
RECORD_CACHE = core.CACHE / 'search' / 'serper'
RESULTS_PER_QUERY = 10
MODEL = core.SEARCH_MODEL
# queries the writer may use per step (each Serper query = 1 credit)
MAX_QUERIES = {'search.gap': 6, 'search.find_website': 2, 'search.linkedin': 2, 'search.discovery': 2}
MAX_SITE_QUERIES = 2            # site:<company domain> queries kept per search
MAX_RESULTS_SHOWN = 40            # results passed to the selector

QUERY_FMT = {'type': 'json_schema', 'name': 'search_queries', 'strict': True, 'schema': {
    'type': 'object', 'additionalProperties': False, 'required': ['queries'],
    'properties': {'queries': {'type': 'array', 'items': {'type': 'string'}}}}}

QUERY_INSTRUCTIONS = (
    'You write Google search queries for a research task about German companies. You cannot search '
    'yourself. Google ANDs every word, so short queries find pages and long ones find nothing.\n'
    'Rules:\n'
    '- 2 to 5 terms per query; one topic per query.\n'
    '- With site:<domain> do not also quote the company name (the domain already fixes the company); '
    'add ONE short keyword or word stem, e.g. site:muster-hv.de Heizkosten (small sites have few '
    'indexed pages; long compounds like Heizkostenabrechnung often match nothing). At most 2 site: '
    'queries: the company site is crawled separately, so search mainly the open web.\n'
    '- Without site:, use a short distinctive name part in quotes plus the city or one keyword, e.g. '
    '"Muster Hausverwaltung" Stellenangebot (drop GmbH, KG, & Co.).\n'
    '- OR only between 2-3 synonyms; no long OR chains.\n'
    '- filetype:pdf for notices and magazines; site:linkedin.com/in "First Last" for a person.\n'
    '- Mix queries on the company site with open-web queries (job boards, press, registers).\n'
    'Each query must be different. Return JSON only.')

SELECT_INSTRUCTIONS = (
    'You pick web pages from a list of Google results for a research task about German '
    'property-management companies. Only use URLs from the list, copied exactly; never construct or '
    'guess URLs. Judge by title, URL and snippet. Return JSON only, matching the schema. Keep each '
    '"why" under 15 words. An empty results list is a valid answer.')


def _key(*parts) -> str:
    return core.digest(core.jdump(parts))[:32]


def _is_redirect(link: str) -> bool:
    """Google redirect links (google.com/goto?url=<opaque token>, /url?...) hide the real URL: drop them."""
    s = urlsplit(link)
    host = s.netloc.lower().removeprefix('www.')
    return host.startswith('google.') and s.path in ('/goto', '/url', '/aclk')


def _usage(db, step, lead_id, resp, model=MODEL):
    u = getattr(resp, 'usage', None)
    if u is not None:
        core.log_usage(db, step, lead_id, model, u)


def write_queries(db, step: str, lead_id: str | None, prompt: str, n: int, client) -> list[str]:
    resp = client.responses.create(
        model=MODEL, instructions=QUERY_INSTRUCTIONS,
        input=f'Write at most {n} Google queries for this task.\n\nTASK:\n{prompt}',
        text={'format': QUERY_FMT}, reasoning={'effort': 'low'}, max_output_tokens=2000, store=False)
    _usage(db, f'{step}.queries', lead_id, resp)
    try:
        qs = json.loads(resp.output_text)['queries']
    except (json.JSONDecodeError, KeyError, TypeError):
        qs = []
    qs = [q.strip() for q in dict.fromkeys(qs) if isinstance(q, str) and q.strip()]
    return _cap_site_queries(qs)[:n]


def _cap_site_queries(qs: list[str], cap: int = MAX_SITE_QUERIES) -> list[str]:
    """Keep at most `cap` site:<own domain> queries (LinkedIn site: queries are not counted).
    Small company sites have few indexed pages and are crawled anyway, so extra ones waste credits."""
    out, k = [], 0
    for q in qs:
        own_site = 'site:' in q and 'linkedin.com' not in q
        if own_site:
            k += 1
            if k > cap:
                continue
        out.append(q)
    return out


def serper_search(q: str, *, session=None, api_key: str | None = None, refresh: bool = False) -> tuple[dict, bool]:
    """One Serper query (cached). -> (response json, from_cache)."""
    body = {'q': q, 'gl': 'de', 'hl': 'de', 'num': RESULTS_PER_QUERY}
    path = SERPER_CACHE / f'{_key(body)}.json'
    if path.exists() and not refresh:
        return json.loads(path.read_text()), True
    if session is None:
        import requests
        session = requests.Session()
    r = session.post(SERPER_URL, json=body, timeout=30,
                     headers={'X-API-KEY': api_key or core.read_key(SERPER_KEY_FILE),
                              'Content-Type': 'application/json'})
    if r.status_code != 200:
        raise RuntimeError(f'serper http {r.status_code}')     # never echo headers (key)
    data = r.json()
    data.pop('credits', None)
    core.atomic_write(path, json.dumps(data, ensure_ascii=False))
    return data, False


def select(db, step: str, lead_id: str | None, prompt: str, fmt: dict, results: list[dict], client) -> list | None:
    lines = '\n'.join(f'[{i}] {r["title"]} | {r["link"]} | {r.get("snippet", "")[:220]}'
                      for i, r in enumerate(results[:MAX_RESULTS_SHOWN]))
    resp = client.responses.create(
        model=MODEL, instructions=SELECT_INSTRUCTIONS,
        input=f'TASK:\n{prompt}\n\nGOOGLE RESULTS (title | url | snippet):\n{lines or "(none)"}',
        text={'format': fmt}, reasoning={'effort': 'low'}, max_output_tokens=4000, store=False)
    _usage(db, f'{step}.select', lead_id, resp)
    try:
        return json.loads(resp.output_text)['results']
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def run_search_serper(db, step: str, lead_id: str | None, prompt: str, fmt: dict, *, city: str | None = None,
                      client=None, refresh: bool = False, session=None, api_key: str | None = None) -> dict:
    """search.run_search with Serper underneath. Same record shape (items, sources, queries, ...)."""
    from .search import clean_url
    path = RECORD_CACHE / f'{_key(MODEL, prompt, fmt, MAX_QUERIES.get(step, 3), QUERY_INSTRUCTIONS, SELECT_INSTRUCTIONS)}.json'
    if path.exists() and not refresh:
        rec = json.loads(path.read_text())
        rec['cached'] = True
        return rec
    client = client or core.openai_client()
    queries = write_queries(db, step, lead_id, prompt, MAX_QUERIES.get(step, 3), client)
    results, sent = [], 0
    seen_links = set()
    for q in queries:
        data, cached = serper_search(q, session=session, api_key=api_key, refresh=refresh)
        sent += not cached
        for o in data.get('organic') or []:
            link = clean_url(o.get('link'))
            if link and not _is_redirect(link) and link not in seen_links:
                seen_links.add(link)
                results.append({'title': core.norm(o.get('title')), 'link': link,
                                'snippet': core.norm(o.get('snippet'))})
    if sent:
        core.log_usage(db, f'{step}.serper', lead_id, 'serper',
                       type('U', (), {'input_tokens': 0, 'output_tokens': 0})(), tool_calls=sent)
    items = select(db, step, lead_id, prompt, fmt, results, client) if results else []
    rec = {'query': prompt, 'model': MODEL, 'backend': 'serper', 'step': step, 'lead_id': lead_id,
           'at': core.now(), 'status': 'completed', 'items': items or [], 'parse_ok': items is not None,
           'citations': [], 'sources': [r['link'] for r in results], 'opened': [], 'queries': queries,
           'web_search_calls': len(queries), 'serper_sent': sent, 'usage': None}
    core.atomic_write(path, json.dumps(rec, ensure_ascii=False, indent=1))
    rec['cached'] = False
    return rec
