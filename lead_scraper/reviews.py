"""Tenant reviews from Google Places (PLAN 5.1 step 8, KPI 9 tenant concerns, +5 Fit).

Runs after the deep pass for every lead that can reach tier A/B (segment found), before scoring.
Only recent complaints count: a review from the last REVIEW_MAX_AGE_YEARS that the classifier
confirms is a tenant complaint about meter reading, heating/utility bills or the metering company.

One Places API (New) Text Search per lead with a fixed field mask (Text Search Enterprise +
Atmosphere SKU, because of places.reviews). The match is accepted only if postcode + street or the
website domain agrees with the lead. Reviews are keyword-filtered, then one small-model call per
lead confirms which are metering-related and labels themes.

Reviewer names are never stored: authorAttribution is stripped before the raw response is cached,
and nothing name-shaped from the review metadata goes into the DB.

CLI:
  python -m lead_scraper.reviews --ids ID1,ID2 --max-requests 2 [--dry-run]
  python -m lead_scraper.reviews --batch sales_test --max-requests 50 --dry-run
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter

from . import core

PLACES_URL = 'https://places.googleapis.com/v1/places:searchText'
FIELD_MASK = ('places.id,places.displayName,places.formattedAddress,places.websiteUri,'
              'places.rating,places.userRatingCount,places.reviews')
PAGE_SIZE = 5                     # billing is per request; fewer results = less to verify
PLACES_CACHE = core.CACHE / 'places'
THEMES_CACHE = PLACES_CACHE / 'themes'
THEMES = ('late_bill', 'estimated_reading', 'back_payment', 'wrong_bill', 'missed_appointment', 'other')
REVIEW_MAX_AGE_YEARS = 2          # older complaints are kept in the count but never scored
PLATFORM_DOMAINS = ('facebook.com', 'instagram.com', 'google.com', 'business.site', 'jimdosite.com',
                    'wixsite.com', 'linkedin.com', 'xing.com')

# Keyword prefilter. German compounds -> substring match; brand names -> word boundaries.
# Lookbehinds drop common false friends (Erzähler, Einschätzung).
KEYWORDS = re.compile(
    r'ables|abgelesen|ablesung|heizkosten|nebenkosten|betriebskosten|nachzahlung|(?<!er)zähler'
    r'|messdienst|(?<!ein)schätzung|geschätzt|\bista\b|\btechem\b|\bbrunata|\bminol\b|\bkalo\b'
    r'|abrechnung|warmwasserkosten|verbrauchs|heizkörper.?(ableser|messer)',
    re.I)


# ---------------------------------------------------------------- helpers
def text_query(lead: dict) -> str:
    return ', '.join(x for x in (core.norm(lead.get('name')), core.norm(lead.get('street')),
                                 core.norm(lead.get('city'))) if x)


def maps_url(place_id: str) -> str:
    return f'https://www.google.com/maps/place/?q=place_id:{place_id}'


def strip_names(data: dict) -> dict:
    """Remove reviewer identity from a Places response in place (authorAttribution and any
    author-ish key on reviews)."""
    for p in data.get('places') or []:
        for r in p.get('reviews') or []:
            for k in list(r):
                if k.lower().startswith('author'):
                    r.pop(k)
    return data


def _fold(s: str | None) -> str:
    s = core.norm(s).lower()
    for a, b in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        s = s.replace(a, b)
    return s


def street_key(s: str | None) -> str:
    """'Mönckebergstr. 7a' -> 'moenckebergstrasse' (house number and punctuation dropped)."""
    s = _fold(s)
    s = re.sub(r'\d.*$', '', s)                       # drop house number and anything after
    s = re.sub(r'\bstr\b\.?|str\.', 'strasse', s)
    s = re.sub(r'[^a-z]', '', s)
    return s


def match_place(lead: dict, places: list[dict]) -> tuple[dict | None, str]:
    """First place whose postcode+street or website domain agrees with the lead."""
    l_pc = core.digits(lead.get('postcode'))[:5]
    l_st = street_key(lead.get('street'))
    l_dom = core.domain(lead.get('website'))
    if any(l_dom == d or l_dom.endswith('.' + d) for d in PLATFORM_DOMAINS):
        l_dom = ''
    for p in places or []:
        addr = p.get('formattedAddress') or ''
        pcs = re.findall(r'\b(\d{5})\b', addr)
        first = addr.split(',')[0]
        if l_pc and l_st and l_pc in pcs and l_st == street_key(first):
            return p, 'postcode+street'
        if l_dom and core.domain(p.get('websiteUri')) == l_dom:
            return p, 'website'
    return None, 'no_match'


def review_text(r: dict) -> str:
    for k in ('originalText', 'text'):
        t = (r.get(k) or {}).get('text')
        if t:
            return t
    return ''


def is_metering(text: str) -> bool:
    return bool(KEYWORDS.search(text or ''))


def excerpt(text: str, max_words: int = 40) -> str:
    """Sentence containing the first keyword hit, cut to max_words around the hit."""
    t = core.norm(text)
    m = KEYWORDS.search(t)
    if not m:
        return ' '.join(t.split()[:max_words])
    starts = [0] + [x.end() for x in re.finditer(r'[.!?]\s+', t) if x.end() <= m.start()]
    s0 = starts[-1]
    e = re.search(r'[.!?](\s|$)', t[m.end():])
    sent = t[s0: m.end() + e.end() if e else len(t)].strip()
    words = sent.split()
    if len(words) <= max_words:
        return sent
    hit = len(t[s0:m.start()].split())
    lo = max(0, min(hit - max_words // 2, len(words) - max_words))
    return ('… ' if lo else '') + ' '.join(words[lo:lo + max_words]) + ' …'


# ---------------------------------------------------------------- complaint classifier (one call per lead)
THEME_FMT = {'type': 'json_schema', 'name': 'review_themes', 'strict': True, 'schema': {
    'type': 'object', 'additionalProperties': False, 'required': ['reviews'],
    'properties': {'reviews': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['idx', 'metering', 'complaint', 'themes'],
        'properties': {'idx': {'type': 'integer'}, 'metering': {'type': 'boolean'},
                       'complaint': {'type': 'boolean'},
                       'themes': {'type': 'array', 'items': {'type': 'string', 'enum': list(THEMES)}}}}}}}}
THEME_PROMPT = (
    'Tenant or owner reviews of a German property manager. For each review decide: metering = true '
    'only if it is about meter reading, heating/water/utility cost bills (Heiz-/Neben-/Betriebskosten'
    'abrechnung) or a metering company (not about repairs, a broken heating, noise or staff in general). '
    'complaint = true only if the reviewer is unhappy about that metering/billing topic (praise or a '
    'neutral mention = false). themes (only if metering): late_bill (bill late or missing), '
    'estimated_reading (consumption estimated, no reading), back_payment (high Nachzahlung), '
    'wrong_bill (bill wrong or not understandable), missed_appointment (reading appointment missed or '
    'not announced), other. Return JSON.')
CLASSIFY_MODEL = core.EXTRACT_MODEL   # mini: nano mislabelled short texts in the name classifier


def label_themes(db, lead_id: str, texts: list[str], client=None) -> list[dict]:
    """[{idx, metering, themes}] for the given review texts; cached by text digest."""
    key = core.digest(core.jdump({'m': CLASSIFY_MODEL, 'p': THEME_PROMPT, 't': texts}))[:32]
    path = THEMES_CACHE / f'{key}.json'
    if path.exists():
        return json.loads(path.read_text())
    client = client or core.openai_client()
    body = '\n\n'.join(f'[{i}] {t[:1500]}' for i, t in enumerate(texts))
    resp = core.create_response(client, model=CLASSIFY_MODEL, instructions=THEME_PROMPT, input=body,
                                   text={'format': THEME_FMT}, reasoning={'effort': 'low'},
                                   max_output_tokens=2000, store=False)
    core.log_usage(db, 'reviews.themes', lead_id, CLASSIFY_MODEL, getattr(resp, 'usage', None))
    try:
        out = json.loads(resp.output_text)['reviews']
    except (json.JSONDecodeError, KeyError, TypeError):
        out = [{'idx': i, 'metering': False, 'complaint': False, 'themes': []} for i in range(len(texts))]  # unsure: never scores
    out = [o for o in out if isinstance(o.get('idx'), int) and 0 <= o['idx'] < len(texts)]
    THEMES_CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out))
    return out


# ---------------------------------------------------------------- KPI 9 fact
def is_recent(r: dict, today=None) -> bool:
    from datetime import date
    today = today or date.today()
    d = (r.get('publishTime') or '')[:10]
    return bool(d) and d >= f'{today.year - REVIEW_MAX_AGE_YEARS:04d}-{today.month:02d}-{today.day:02d}'


def store_fact(db, lead: dict, place: dict, reviews: list[dict], complaints: list[tuple[dict, list[str]]],
               today=None) -> dict:
    """Write (or replace) the KPI 9 review fact. complaints = [(review, themes)] confirmed metering
    complaints; only recent ones count as metering_reviews (scored), older ones are counted apart."""
    older = [x for x in complaints if not is_recent(x[0], today)]
    metering = [x for x in complaints if is_recent(x[0], today)]
    themes = sorted({t for _, ts in metering for t in ts})
    dates = sorted((r.get('publishTime') or '')[:10] for r, _ in metering if r.get('publishTime'))
    value = {'reviews_read': len(reviews), 'metering_reviews': len(metering), 'themes': themes,
             'latest': dates[-1] if dates else None, 'older_complaints': len(older)}
    quote = ev_date = None
    if metering:
        latest = max(metering, key=lambda x: x[0].get('publishTime') or '')[0]
        quote = excerpt(review_text(latest))
        ev_date = (latest.get('publishTime') or '')[:10] or None
        reason = f"review rating {latest.get('rating')}/5"
        status = 'found'
    else:
        status = 'not_published'
        reason = (f'only older metering complaints ({len(older)})' if older else
                  'no metering complaint in reviews' if reviews else 'Google place has no reviews')
    reason += f"; place rating {place.get('rating')} ({place.get('userRatingCount') or 0} ratings)"
    fid = core.ident(lead['id'], 9, 'review')
    db.execute('INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,'
               'evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,NULL,?,NULL,?,?,0,?,?,?)',
               (fid, lead['id'], 9, core.jdump(value), status, maps_url(place['id']), quote, ev_date,
                reason, 'review', core.now()))
    _add_source_id(db, lead['id'], place['id'])
    db.commit()
    return {'status': status, **value}


def _add_source_id(db, lead_id: str, place_id: str) -> None:
    """Record the matched Google place ID among the lead's source IDs (PLAN 2.3)."""
    r = db.execute('SELECT source_ids FROM leads WHERE id=?', (lead_id,)).fetchone()
    if r is None:
        return
    try:
        ids = json.loads(r[0] or '[]')
    except json.JSONDecodeError:
        ids = []
    if not any(isinstance(x, dict) and x.get('source') == 'google_places' for x in ids):
        ids.append({'source': 'google_places', 'id': place_id})
        db.execute('UPDATE leads SET source_ids=?, updated_at=? WHERE id=?', (core.jdump(ids), core.now(), lead_id))


# ---------------------------------------------------------------- main step
def cache_file(lead: dict):
    return PLACES_CACHE / f'{core.ident(text_query(lead), FIELD_MASK, PAGE_SIZE)}.json'


def _post(session, query: str, key: str):
    return session.post(PLACES_URL, timeout=30, json={
        'textQuery': query, 'languageCode': 'de', 'regionCode': 'DE', 'pageSize': PAGE_SIZE},
        headers={'Content-Type': 'application/json', 'X-Goog-Api-Key': key,
                 'X-Goog-FieldMask': FIELD_MASK})


def fetch_reviews(db, leads, max_requests: int, *, dry_run: bool = False, session=None,
                  client=None, api_key: str | None = None) -> dict:
    """Text Search per lead (cached), verify match, filter + label reviews, store KPI 9.

    max_requests is a hard cap on HTTP requests sent in this call (cached leads are free).
    dry_run only counts how many requests would be sent; nothing is sent or written.
    Returns the report dict.
    """
    leads = [dict(x) for x in leads]
    rep = Counter()
    themes = Counter()
    errors: list[dict] = []
    if dry_run:
        need = sum(1 for ld in leads if not cache_file(ld).exists())
        return {'dry_run': True, 'leads': len(leads), 'cached': len(leads) - need,
                'would_send': min(need, max_requests), 'over_cap': max(0, need - max_requests),
                'field_mask': FIELD_MASK}
    sent = 0
    for ld in leads:
        rep['leads'] += 1
        path = cache_file(ld)
        if path.exists():
            data = json.loads(path.read_text())
            rep['cached'] += 1
        else:
            if sent >= max_requests:
                rep['skipped_cap'] += 1
                continue
            if session is None:
                import requests
                session = requests.Session()
            if api_key is None:
                api_key = core.read_key(core.GOOGLE_KEY_FILE)
            sent += 1
            try:
                resp = _post(session, text_query(ld), api_key)
            except Exception as e:  # network error; never echo headers
                errors.append({'lead_id': ld['id'], 'error': type(e).__name__})
                continue
            if resp.status_code != 200:
                try:
                    msg = (resp.json().get('error') or {}).get('message', '')[:200]
                except Exception:
                    msg = ''
                errors.append({'lead_id': ld['id'], 'status': resp.status_code, 'error': msg})
                continue
            data = strip_names(resp.json())
            data['_query'] = text_query(ld)
            data['_fetched_at'] = core.now()
            PLACES_CACHE.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        rep['queried'] += 1
        place, how = match_place(ld, data.get('places') or [])
        if not place:
            rep['unmatched'] += 1
            continue
        rep['matched'] += 1
        rep[f'matched_by_{how}'] += 1
        reviews = place.get('reviews') or []
        rep['with_reviews'] += bool(reviews)
        rep['reviews_read'] += len(reviews)
        cand = [r for r in reviews if is_metering(review_text(r))]
        confirmed: list[tuple[dict, list[str]]] = []
        if cand:
            rep['keyword_hits'] += len(cand)
            labels = {o['idx']: o for o in label_themes(db, ld['id'], [review_text(r) for r in cand], client)}
            for i, r in enumerate(cand):
                o = labels.get(i)
                if o and o.get('metering') and o.get('complaint'):
                    ts = [t for t in o.get('themes') or [] if t in THEMES] or ['other']
                    confirmed.append((r, ts))
        res = store_fact(db, ld, place, reviews, confirmed)
        rep['with_metering_reviews'] += bool(confirmed)
        themes.update(res['themes'])
    rep['requests_sent'] = sent
    return {**dict(rep), 'themes': dict(themes), 'errors': errors, 'field_mask': FIELD_MASK}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog='lead_scraper.reviews')
    ap.add_argument('--ids', help='comma-separated lead ids')
    ap.add_argument('--batch', help='leads.batch value (e.g. the sales-test batch)')
    ap.add_argument('--max-requests', type=int, required=True)
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)
    db = core.connect()
    if a.ids:
        ids = [x for x in a.ids.split(',') if x]
        leads = core.rows(db, f"SELECT * FROM leads WHERE id IN ({','.join('?' * len(ids))})", ids)
    elif a.batch:
        leads = core.rows(db, 'SELECT * FROM leads WHERE batch=? AND excluded IS NULL', (a.batch,))
    else:
        sys.exit('give --ids or --batch')
    print(json.dumps(fetch_reviews(db, leads, a.max_requests, dry_run=a.dry_run), ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
