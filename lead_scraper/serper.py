"""Serper (Google results) as an alternative search backend (PLAN 5.1 step 7b search-method test).

Same contract as search.run_search, so every search step (find website, gap search, LinkedIn,
discovery fill) works unchanged with either backend:

1. template queries per wanted KPI run every time (short company name, domain, German KPI words),
2. a model adds its own queries (no web access; gpt-5.4-mini, medium effort, KPI vocabulary given),
3. gap and LinkedIn steps: a refine round - the writer sees each query's result count and top
   results and writes new queries for the KPIs still uncovered,
4. Serper runs them (Google results: title, link, date, snippet),
5. a model picks the URLs from all results into the step's schema (about THIS company only).

The search trace (`sources`) is the list of result links, so the same code checks apply: a URL the
selector returns that is not among the results is not trusted (search._seen_match). Snippets are
never evidence; the crawler fetches the pages.

Switch: LS_SEARCH_BACKEND=serper, or `--search serper` on the pipeline. Key file: serper.key in
the repo root (git-ignored). Every Serper query and each model call is cached and logged in
`usage` (model 'serper' rows count queries in tool_calls).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import core

SERPER_URL = 'https://google.serper.dev/search'
SERPER_KEY_FILE = Path(os.environ.get('SERPER_KEY_FILE', core.ROOT / 'serper.key'))
SERPER_CACHE = core.CACHE / 'serper'
RECORD_CACHE = core.CACHE / 'search' / 'serper'
RESULTS_PER_QUERY = 10
MODEL = core.SEARCH_MODEL
VERSION = 3                       # bump when the query plan changes (new record-cache keys)
# model-written queries per step (round 1); template queries come on top (each query = 1 credit)
MAX_QUERIES = {'search.gap': 6, 'search.find_website': 2, 'search.linkedin': 2, 'search.discovery': 2}
REFINE_QUERIES = {'search.gap': 4, 'search.linkedin': 2}    # round 2, written after seeing round 1
MAX_SITE_QUERIES = 2              # model-written site:<company domain> queries kept per round
MAX_RESULTS_SHOWN = 90            # results passed to the selector
WRITER_EFFORT = os.environ.get('LS_SERPER_EFFORT', 'medium')    # query writer + refine round
WRITER_MODEL = os.environ.get('LS_SERPER_WRITER_MODEL', MODEL)  # e.g. gpt-5.4-nano; selector stays MODEL

QUERY_FMT = {'type': 'json_schema', 'name': 'search_queries', 'strict': True, 'schema': {
    'type': 'object', 'additionalProperties': False, 'required': ['queries'],
    'properties': {'queries': {'type': 'array', 'items': {'type': 'string'}}}}}

# German vocabulary that actually appears on the pages we want, per KPI (PLAN 2.1)
KPI_VOCAB = {
    1: 'Wohnungen, Wohneinheiten, Bestand, "verwaltet rund", Geschäftsbericht, Mitglieder',
    2: 'WEG-Verwaltung, Wohnungseigentum, Mietverwaltung, Sondereigentum, eigener Bestand, Genossenschaft',
    3: 'Durchwahl, Ansprechpartner, Team, Kontakt, Objektbetreuer Telefon',
    4: 'Objektbetreuer, Bestandsbetreuer, Hausverwalter, Hauswart, Hausmeister, Quartier, Ansprechpartner',
    5: 'Ablesung, Ablesetermin, Ableser, Ablesekarte, Zählerstand, Funkzähler, fernablesbar, Heizkostenverteiler',
    6: 'ista, Techem, Brunata, Metrona, Minol, Kalo, Qundis, Messdienst, Messdienstleister',
    7: 'Messdienst Wechsel, Ausschreibung Messdienstleistung, Vertrag Messdienst, Umrüstung Funk',
    8: 'Heizkostenabrechnung, Betriebskostenabrechnung, Nebenkostenabrechnung, Abrechnungsteam, '
       'Stellenanzeige Betriebskosten',
    10: 'Mitglied, Mitgliedsunternehmen, VNW, VDIV, BVI, GdW, Haus & Grund, IVD',
    11: 'Stellenanzeige with Domus, Haufe, iX-Haus, Wodis, Karthago, SAP, Aareon, Immoware24',
}

QUERY_INSTRUCTIONS = (
    'You write Google search queries for a research task about one German property-management '
    'company. You cannot search yourself; the queries run on Google (Germany) and a second model '
    'picks pages from the results. Google ANDs every word, so short queries find pages and long '
    'ones find nothing.\n'
    'Rules:\n'
    '- 2 to 5 terms per query; one topic per query.\n'
    '- With site:<domain> do not also quote the company name; add one short keyword or word stem '
    '(Heizkosten, Ablesung) or a 2-3 word OR group.\n'
    '- Without site:, put the SHORT NAME in quotes plus one or two keywords, or the city.\n'
    '- OR only between 2-4 synonyms.\n'
    '- Good open-web sources: job boards (stepstone, indeed, immowelt-jobs, studysmarter), '
    'association member pages, annual reports and tenant magazines (filetype:pdf), local press, '
    'Bundesanzeiger, tenders.\n'
    '- Use the vocabulary given per KPI; write the queries for the most important KPIs first.\n'
    '- Do not repeat queries that already ran.\n'
    'Examples for "Muster Hausverwaltung GmbH", muster-hv.de, Hamburg:\n'
    '  GOOD: "Muster Hausverwaltung" Heizkostenabrechnung | "Muster Hausverwaltung" Stellenanzeige '
    'Buchhaltung | site:muster-hv.de Ablesung | "Muster Hausverwaltung" Hamburg Wohnungen | '
    '"Muster Hausverwaltung" Domus OR Wodis OR "iX-Haus" | stepstone "Muster Hausverwaltung"\n'
    '  BAD (too many words, finds nothing): site:muster-hv.de "Muster Hausverwaltung GmbH" '
    'Ablesetermin Ableser PDF Heizkostenabrechnung\n'
    'Return JSON only.')

REFINE_INSTRUCTIONS = QUERY_INSTRUCTIONS + (
    '\nYou now see the queries that already ran, with their result counts and top results. Decide '
    'which wanted KPIs still have no result clearly about this company, and write new queries only '
    'for those: broader where a query found nothing (fewer terms, a word stem, without site:), '
    'narrower where results were about other companies (add the city or street, quote the name). '
    'Return an empty list if every KPI is covered.')

SELECT_INSTRUCTIONS = (
    'You pick web pages from a list of Google results for a research task about one German '
    'property-management company. Only use URLs from the list, copied exactly; never construct or '
    'guess URLs. Pick a page only if title, URL or snippet show it is about THIS company (its name, '
    'domain, street or people) - not a namesake, not general advice, not a portal list. Prefer '
    'pages that likely state a wanted KPI outright: tenant notices and magazines, job ads, member '
    'lists, annual reports, team pages. Prefer recent pages. Return JSON only, matching the schema. '
    'Keep each "why" under 15 words. An empty results list is a valid answer.')

LEGAL_RX = re.compile(r'\b(gmbh|mbh|ag|kg|ohg|gbr|ug|eg|e\.\s?g|e\.\s?v|e\.\s?k|ev|kgaa|se|haftungsbeschränkt)\b\.?', re.I)
TRAILING_CO_RX = re.compile(r'\s*(&|\+|und)\s*co\b\.?\s*$', re.I)      # "& Co." only at the end


def short_name(name: str | None) -> str:
    """Company name without legal form, for "quoted" Google queries."""
    s = LEGAL_RX.sub(' ', name or '')
    s = re.sub(r'[()|,]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip(' -,')
    s = TRAILING_CO_RX.sub('', s)
    return s.strip(' -&+.') or (name or '').strip()


def template_queries(step: str, meta: dict | None) -> list[str]:
    """Fixed queries that run every time (the writer adds to them). meta comes from the caller."""
    if not meta:
        return []
    if step == 'search.gap':
        lead, miss = meta.get('lead') or {}, set(meta.get('missing') or [])
        n, d, city = short_name(lead.get('name')), core.domain(lead.get('website')), lead.get('city') or ''
        q = []
        if d:
            q.append(f'site:{d}')                                   # Google's top pages of the site
            q.append(f'site:{d} filetype:pdf')
            if miss & {5, 6, 7, 8}:
                q.append(f'site:{d} Heizkosten OR Ablesung OR Zähler')
            if 8 in miss:
                q.append(f'site:{d} Betriebskosten OR Nebenkosten OR Abrechnung')
            if miss & {8, 11, 4}:
                q.append(f'site:{d} Stellenangebot OR Karriere OR Stellenausschreibung')
            if miss & {3, 4}:
                q.append(f'site:{d} Ansprechpartner OR Objektbetreuer OR Team')
        if miss & {5, 6, 7}:
            q.append(f'"{n}" Ablesung OR Messdienst OR Funkzähler')
            q.append(f'"{n}" ista OR Techem OR Brunata OR Minol OR Kalo')
        if miss & {8, 11, 4}:
            q.append(f'"{n}" Stellenangebot OR Stellenanzeige OR Karriere')
        if 8 in miss:
            q.append(f'"{n}" Betriebskostenabrechnung OR Heizkostenabrechnung')
        if 1 in miss:
            q.append(f'"{n}" Wohnungen {city}'.strip())
        if 10 in miss:
            q.append(f'"{n}" VNW OR VDIV OR BVI OR "Haus & Grund"')
        return q
    if step == 'search.linkedin':
        p, c = meta.get('person') or '', short_name(meta.get('company'))
        return [f'site:linkedin.com/in "{p}" "{c}"', f'site:linkedin.com/in "{p}" {meta.get("city") or ""}'.strip()]
    return []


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


def _context(step: str, meta: dict | None) -> str:
    if not meta:
        return ''
    if step == 'search.gap':
        lead = meta.get('lead') or {}
        vocab = '\n'.join(f'- KPI {k}: {KPI_VOCAB[k]}' for k in meta.get('missing') or [] if k in KPI_VOCAB)
        return (f'SHORT NAME: "{short_name(lead.get("name"))}"  DOMAIN: {core.domain(lead.get("website")) or "-"}  '
                f'CITY: {lead.get("city") or "-"}\nVOCABULARY PER WANTED KPI:\n{vocab}\n')
    if step == 'search.linkedin':
        return f'SHORT COMPANY NAME: "{short_name(meta.get("company"))}"\n'
    return ''


def _parse_queries(resp) -> list[str]:
    try:
        qs = json.loads(resp.output_text)['queries']
    except (json.JSONDecodeError, KeyError, TypeError):
        qs = []
    return [q.strip() for q in dict.fromkeys(qs) if isinstance(q, str) and q.strip()]


def write_queries(db, step: str, lead_id: str | None, prompt: str, n: int, client, *,
                  meta: dict | None = None, done: list[str] = ()) -> list[str]:
    ran = '\n'.join(f'- {q}' for q in done) or '(none)'
    resp = client.responses.create(
        model=WRITER_MODEL, instructions=QUERY_INSTRUCTIONS,
        input=f'Write at most {n} Google queries for this task.\n\n{_context(step, meta)}'
              f'ALREADY RUNNING:\n{ran}\n\nTASK:\n{prompt}',
        text={'format': QUERY_FMT}, reasoning={'effort': WRITER_EFFORT}, max_output_tokens=4000, store=False)
    _usage(db, f'{step}.queries', lead_id, resp, WRITER_MODEL)
    qs = [q for q in _parse_queries(resp) if q not in done]
    return _cap_site_queries(qs)[:n]


def refine_queries(db, step: str, lead_id: str | None, prompt: str, n: int, client, *,
                   meta: dict | None, runs: list[dict]) -> list[str]:
    """Round 2: the writer sees what each query returned and fills the gaps."""
    lines = []
    for r in runs:
        lines.append(f'- {r["q"]}  -> {r["n"]} results')
        lines += [f'    {t}' for t in r['top'][:3]]
    resp = client.responses.create(
        model=WRITER_MODEL, instructions=REFINE_INSTRUCTIONS,
        input=f'Write at most {n} NEW Google queries.\n\n{_context(step, meta)}'
              f'QUERIES THAT RAN:\n' + '\n'.join(lines) + f'\n\nTASK:\n{prompt}',
        text={'format': QUERY_FMT}, reasoning={'effort': WRITER_EFFORT}, max_output_tokens=4000, store=False)
    _usage(db, f'{step}.refine', lead_id, resp, WRITER_MODEL)
    done = {r['q'] for r in runs}
    return _cap_site_queries([q for q in _parse_queries(resp) if q not in done])[:n]


def _cap_site_queries(qs: list[str], cap: int = MAX_SITE_QUERIES) -> list[str]:
    """Keep at most `cap` site:<own domain> queries (LinkedIn site: queries are not counted).
    Small company sites have few indexed pages and are crawled anyway (the templates cover them)."""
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
    lines = '\n'.join(f'[{i}] {r["title"]} | {r["link"]}{" | " + r["date"] if r.get("date") else ""} | '
                      f'{r.get("snippet", "")[:240]}' for i, r in enumerate(results[:MAX_RESULTS_SHOWN]))
    resp = client.responses.create(
        model=MODEL, instructions=SELECT_INSTRUCTIONS,
        input=f'TASK:\n{prompt}\n\nGOOGLE RESULTS (title | url | date | snippet):\n{lines or "(none)"}',
        text={'format': fmt}, reasoning={'effort': 'low'}, max_output_tokens=4000, store=False)
    _usage(db, f'{step}.select', lead_id, resp)
    try:
        return json.loads(resp.output_text)['results']
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def run_search_serper(db, step: str, lead_id: str | None, prompt: str, fmt: dict, *, city: str | None = None,
                      client=None, refresh: bool = False, session=None, api_key: str | None = None,
                      meta: dict | None = None) -> dict:
    """search.run_search with Serper underneath. Same record shape (items, sources, queries, ...).

    Query plan: template queries (fixed per KPI) + model-written queries (round 1), then for the gap
    and LinkedIn steps a refine round in which the writer sees round 1's results and writes queries
    for what is still missing. One selector call over all results."""
    from .search import clean_url
    path = RECORD_CACHE / f'{_key(VERSION, MODEL, WRITER_MODEL, WRITER_EFFORT, prompt, fmt, meta, MAX_QUERIES.get(step, 3), REFINE_QUERIES.get(step, 0), QUERY_INSTRUCTIONS, REFINE_INSTRUCTIONS, SELECT_INSTRUCTIONS)}.json'
    if path.exists() and not refresh:
        rec = json.loads(path.read_text())
        rec['cached'] = True
        return rec
    client = client or core.openai_client()
    results, seen_links, runs, sent = [], set(), [], 0

    def run(qs):
        nonlocal sent
        for q in qs:
            data, cached = serper_search(q, session=session, api_key=api_key, refresh=refresh)
            sent += not cached
            n, top = 0, []
            for o in data.get('organic') or []:
                link = clean_url(o.get('link'))
                if not link or _is_redirect(link):
                    continue
                n += 1
                top.append(f'{core.norm(o.get("title"))} | {link}')
                if link not in seen_links:
                    seen_links.add(link)
                    results.append({'title': core.norm(o.get('title')), 'link': link,
                                    'snippet': core.norm(o.get('snippet')), 'date': o.get('date') or ''})
            runs.append({'q': q, 'n': n, 'top': top})

    templ = template_queries(step, meta)
    queries = templ + write_queries(db, step, lead_id, prompt, MAX_QUERIES.get(step, 3), client,
                                    meta=meta, done=templ)
    run(queries)
    if REFINE_QUERIES.get(step) and (step != 'search.linkedin' or not results):
        more = refine_queries(db, step, lead_id, prompt, REFINE_QUERIES[step], client, meta=meta, runs=runs)
        run(more)
        queries += more
    if sent:
        core.log_usage(db, f'{step}.serper', lead_id, 'serper',
                       type('U', (), {'input_tokens': 0, 'output_tokens': 0})(), tool_calls=sent)
    items = select(db, step, lead_id, prompt, fmt, results, client) if results else []
    rec = {'query': prompt, 'model': MODEL, 'backend': 'serper', 'step': step, 'lead_id': lead_id,
           'at': core.now(), 'status': 'completed', 'items': items or [], 'parse_ok': items is not None,
           'citations': [], 'sources': [r['link'] for r in results], 'opened': [], 'queries': queries,
           'query_results': [{'q': r['q'], 'n': r['n']} for r in runs],
           'web_search_calls': len(queries), 'serper_sent': sent, 'usage': None}
    core.atomic_write(path, json.dumps(rec, ensure_ascii=False, indent=1))
    rec['cached'] = False
    return rec
