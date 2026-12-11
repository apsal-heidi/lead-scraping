"""Stage 1 second source (PLAN 4.2 Sources, row "OpenStreetMap (Overpass)"): OSM offices -> leads.

    python -m lead_scraper.osm --batch hamburg [--refresh] [--dry-run]

One Overpass query per batch, over the same bbox the Overture step uses (discovery.batch_city).
The city filter is discovery.in_city on addr:*; elements without postcode and city (most OSM
offices) count when they lie inside the city's boundary area (CITY_AREAS, same query).
Elements become leads with source 'osm' and go through discovery's shared loader
(discovery.load_source), so the exclusion rule and the batch-wide dedup (registrable domain ->
phone -> name + postcode, PLAN 4.3) are the ones Overture rows get. An OSM element of a firm that
Overture already has ends up as 'duplicate of <Overture id>' (discovery.SOURCE_RANK keeps the
Overture row as representative); the kept row then gets the contact fields only OSM had and the
OSM id in its source_ids. A discovery rerun refreshes base fields from Overture, so run this
step after discovery.

Overpass usage policy: one query per batch, an honest User-Agent (core.UA), a server timeout,
the raw JSON cached under core.CACHE / 'osm' keyed by bbox (plus a short query hash), and at most
two retries spaced 30 s and 60 s apart. Responses are parsed as JSON only, never executed.

Attribution (ODbL 1.0): contains information from OpenStreetMap, (c) OpenStreetMap contributors,
available under the Open Database License, https://www.openstreetmap.org/copyright. Any
published export with OSM-derived rows must carry this notice; a derived database that is shared
must be offered under the ODbL.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

from lead_scraper import core
from lead_scraper import discovery as disc

OVERPASS_URL = 'https://overpass-api.de/api/interpreter'
# Public mirrors tried in turn when the main instance is overloaded (HTTP 502 on 11 Dec 2026). Env LS_OVERPASS_URLS
# (comma-separated) overrides the whole list.
OVERPASS_MIRRORS = ('https://overpass.kumi.systems/api/interpreter', 'https://overpass.private.coffee/api/interpreter')
CACHE_DIR = core.CACHE / 'osm'
SERVER_TIMEOUT = 120                     # [timeout:] inside the query, seconds
HTTP_TIMEOUT = SERVER_TIMEOUT + 30
RETRY_WAITS = (30, 60)                   # max 2 retries, never faster than 30 s
RETRY_STATUS = {429, 502, 503, 504}

# Server-side prefilter only; the real name rule is discovery's (MGMT_NAME_RX / MGMT_TERM_RX).
NAME_PREFILTER = 'verwalt|bewirtschaft|management|wohnungs|genossenschaft|bauverein'
OFFICE_CATEGORY = {'property_management': 'property_management',
                   'housing_cooperative': 'housing_cooperative',
                   'estate_agent': 'real_estate_agent'}
NAMED_KEYS = ('office', 'shop', 'company')    # any of these + a management name counts

# Most OSM offices carry no addr:* tags, so the bbox alone can't tell Hamburg from Norderstedt.
# The same query also lists which elements lie inside the city's boundary area; it decides for
# elements without postcode and city. Cities without an entry use the address rule only.
# M4b (7 Dec 2026): the NRW cities by amtlicher Gemeindeschluessel (checked on Overpass:
# Duesseldorf and Koeln admin_level 6, Hilden and Langenfeld (Rheinland) admin_level 8).
CITY_AREAS = {'hamburg': '["ISO3166-2"="DE-HH"]["boundary"="administrative"]',
              **{k: f'["boundary"="administrative"]["de:amtlicher_gemeindeschluessel"="{ags}"]'
                 for k, ags in (('duesseldorf', '05111000'), ('koeln', '05315000'),
                                ('hilden', '05158016'), ('langenfeld', '05158020'))}}
AREA_MARKER = 'in_city_area'
AGS_TAG = 'de:amtlicher_gemeindeschluessel'


def area_filter(ags: str) -> str:
    """Overpass area selector by official key (M2, Germany-wide): a municipality is an exact 8-digit key, a county
    (Kreis, 5 digits) matches the 5-digit key and its kreisfreie-Stadt form (5 digits + 000)."""
    if len(ags) == 8:
        return f'["boundary"="administrative"]["{AGS_TAG}"="{ags}"]'
    return f'["boundary"="administrative"]["{AGS_TAG}"~"^{ags}(000)?$"]'


class OverpassError(RuntimeError):
    pass


# ---------------------------------------------------------------- 1. query + fetch
def build_query(bbox: tuple[float, float, float, float], area: str | None = None) -> str:
    """Overpass QL for one bbox (lon_min, lat_min, lon_max, lat_max) and optional city area filter."""
    x0, y0, x1, y1 = (float(v) for v in bbox)
    offices = '|'.join(OFFICE_CATEGORY)
    named = '\n'.join(f'  nwr["{k}"]["name"~"{NAME_PREFILTER}",i];' for k in NAMED_KEYS)
    q = (f'[out:json][timeout:{SERVER_TIMEOUT}][bbox:{y0},{x0},{y1},{x1}];\n'
         f'(\n  nwr["office"~"^({offices})$"];\n{named}\n)->.all;\n.all out tags center;\n')
    if area:
        q += (f'area{area}->.city;\nnwr.all(area.city);\n'
              f'make {AREA_MARKER} members=set(type() + "/" + id());\nout;\n')
    return q


def cache_path(bbox, area: str | None = None, cache_dir: Path | None = None) -> Path:
    key = '_'.join(f'{float(v):g}' for v in bbox)
    return Path(cache_dir or CACHE_DIR) / f'{key}-{core.digest(build_query(bbox, area))[:8]}.json'


def _check(data: dict) -> dict:
    """Overpass reports timeouts / memory errors as a 200 with a 'remark': never use a partial result."""
    remark = data.get('remark') or ''
    if 'error' in remark.lower():
        raise OverpassError(f'Overpass remark: {remark[:200]}')
    if not isinstance(data.get('elements'), list):
        raise OverpassError('Overpass response without elements')
    return data


def overpass_urls() -> list[str]:
    env = os.environ.get('LS_OVERPASS_URLS')
    return [u.strip() for u in env.split(',') if u.strip()] if env else [OVERPASS_URL, *OVERPASS_MIRRORS]


def _post(query: str, url: str | None = None) -> dict:
    r = requests.post(url or OVERPASS_URL, data={'data': query}, headers={'User-Agent': core.UA},
                      timeout=HTTP_TIMEOUT)
    if r.status_code in RETRY_STATUS:
        raise OverpassError(f'HTTP {r.status_code}')
    r.raise_for_status()
    return _check(r.json())


def fetch(bbox, area: str | None = None, refresh: bool = False, cache_dir: Path | None = None,
          sleep=time.sleep) -> dict:
    """Raw Overpass JSON for the bbox: from cache, else one query (max 2 spaced retries)."""
    path = cache_path(bbox, area, cache_dir)
    if path.exists() and not refresh:
        return _check(json.loads(path.read_text(encoding='utf-8')))
    query = build_query(bbox, area)
    urls = overpass_urls()
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            data = _post(query, urls[attempt % len(urls)])        # next mirror on each retry
            break
        except (OverpassError, requests.RequestException, ValueError) as e:
            if attempt == len(RETRY_WAITS):
                raise OverpassError(f'Overpass failed after {attempt + 1} tries: {e}') from e
            sleep(RETRY_WAITS[attempt])
    core.atomic_write(path, json.dumps(data, ensure_ascii=False))
    return data


# ---------------------------------------------------------------- 2. relevance + address
def relevance(tags: dict) -> str | None:
    """'category' | 'name' | None, with discovery's name rules (PLAN 4.2)."""
    name = disc.fold(tags.get('name'))
    if not name:
        return None
    office = tags.get('office')
    if office in ('property_management', 'housing_cooperative'):
        return 'category'
    if office == 'estate_agent':          # brokers by default: only with a management word
        return 'category' if disc.MGMT_TERM_RX.search(name) else None
    if any(tags.get(k) for k in NAMED_KEYS) and disc.MGMT_NAME_RX.search(name):
        return 'name'
    return None


def address(tags: dict) -> dict:
    """OSM addr:* in the shape discovery.in_city expects (Overture address)."""
    return {'country': (tags.get('addr:country') or 'DE').upper(),
            'locality': tags.get('addr:city') or tags.get('addr:suburb'),
            'postcode': tags.get('addr:postcode'), 'region': ''}


def _values(tags: dict, *keys: str) -> list[str]:
    """All values of the keys, split on OSM's ';' list separator."""
    return [v.strip() for k in keys for v in (tags.get(k) or '').split(';') if v.strip()]


def category(tags: dict) -> str:
    if tags.get('office') in OFFICE_CATEGORY:
        return OFFICE_CATEGORY[tags['office']]
    k = next(k for k in NAMED_KEYS if tags.get(k))
    return f'osm:{k}={tags[k]}'


# ---------------------------------------------------------------- 3. element -> lead
def osm_id(el: dict) -> str:
    return f"{el['type']}/{el['id']}"


def to_lead(el: dict, city: disc.City, batch: str, timestamp: str | None = None) -> dict:
    tags = el.get('tags') or {}
    pos = el if 'lat' in el else (el.get('center') or {})
    street = ' '.join(p for p in (tags.get('addr:street') or tags.get('addr:place'),
                                  tags.get('addr:housenumber')) if p)
    phones = _values(tags, 'phone', 'contact:phone', 'contact:mobile', 'mobile')
    emails = [e.lower() for e in _values(tags, 'email', 'contact:email') if '@' in e]
    oid = osm_id(el)
    postcode = (tags.get('addr:postcode') or '').strip() or None
    return {
        'id': core.ident('osm', oid),
        'name': core.norm(tags.get('name')),
        'street': core.norm(street) or None,
        'postcode': (tags.get('addr:postcode') or '').strip() or None,
        'city': city.name, 'state': city.state,
        'website': disc.pick_website(_values(tags, 'website', 'contact:website', 'url')),
        'main_phone': next((v for p in phones if (v := core.clean_phone_value(p, postcode))), None),
        'general_email': emails[0] if emails else None,
        'lat': pos.get('lat'), 'lon': pos.get('lon'),
        'category': category(tags),
        'source': 'osm',
        'source_ids': core.jdump([{'source': 'osm', 'id': oid, 'timestamp': timestamp}]),
        'raw_json': json.dumps(el, ensure_ascii=False, sort_keys=True),
        'wave': city.wave, 'batch': batch,
    }


def element_ags(el: dict, b=None) -> str | None:
    """Municipality of an OSM element by point-in-polygon on its position (node lat/lon or way/relation centre)."""
    from lead_scraper import geo
    pos = el if 'lat' in el else (el.get('center') or {})
    return (b or geo.boundaries()).locate(pos.get('lon'), pos.get('lat'))


def in_city(tags: dict, oid: str, city: disc.City, area_ids: set[str] | None, el: dict | None = None) -> bool:
    """discovery's address rule; without postcode and city, inside the city boundary area.
    A generic city (city.ags): inside the OSM boundary area of the query, or inside the BKG polygon."""
    if city.ags:
        return (area_ids is not None and oid in area_ids) or (el is not None and element_ags(el) == city.ags)
    a = address(tags)
    if not (a['locality'] or a['postcode']) and area_ids is not None:
        return oid in area_ids
    return disc.in_city({'addresses': [a]}, city)


def split_marker(data: dict) -> tuple[list[dict], set[str] | None]:
    """OSM elements and the ids inside the city area (None if the query had no area part)."""
    els, area_ids = [], None
    for el in data['elements']:
        if el.get('type') == AREA_MARKER:
            area_ids = {m for m in ((el.get('tags') or {}).get('members') or '').split(';') if m}
        else:
            els.append(el)
    return els, area_ids


def select(data: dict, city: disc.City, batch: str) -> tuple[list[dict], dict]:
    """Relevant, in-city elements as leads (one per OSM id) and filter counts."""
    ts = (data.get('osm3s') or {}).get('timestamp_osm_base')
    els, area_ids = split_marker(data)
    leads, seen = [], set()
    counts = {'fetched': len(els), 'relevant': 0, 'not_in_city': 0}
    for el in els:
        tags = el.get('tags') or {}
        if osm_id(el) in seen or not relevance(tags):
            continue
        seen.add(osm_id(el))
        counts['relevant'] += 1
        if not in_city(tags, osm_id(el), city, area_ids, el):
            counts['not_in_city'] += 1
            continue
        leads.append(to_lead(el, city, batch, ts))
    counts['in_city'] = len(leads)
    return leads, counts


# ---------------------------------------------------------------- 4. load + merge
FILL_FIELDS = ('website', 'main_phone', 'general_email', 'street', 'postcode')


def enrich_kept_rows(db, batch: str) -> int:
    """Give each kept non-OSM row the fields its OSM duplicates have and it lacks, plus their ids.

    Only empty fields are filled and research fields are never touched. Returns rows changed.
    """
    rows = {r['id']: r for r in core.rows(db, 'SELECT * FROM leads WHERE batch=?', (batch,))}
    changed: dict[str, dict] = {}
    for r in rows.values():
        rep = rows.get(r['cluster_id'] or '')
        if r['source'] != 'osm' or not rep or rep['id'] == r['id'] or rep['source'] == 'osm':
            continue
        upd = changed.setdefault(rep['id'], {'source_ids': json.loads(rep['source_ids'] or '[]')})
        for f in FILL_FIELDS:
            if not rep[f] and not upd.get(f) and r[f]:
                upd[f] = core.clean_phone_value(r[f], rep['postcode'] or r['postcode']) if f == 'main_phone' else r[f]
        known = {(s.get('source'), s.get('id')) for s in upd['source_ids']}
        upd['source_ids'] += [s for s in json.loads(r['source_ids'] or '[]')
                              if (s.get('source'), s.get('id')) not in known]
    n = 0
    for rid, upd in changed.items():
        upd['source_ids'] = core.jdump(upd['source_ids'])
        upd = {k: v for k, v in upd.items() if v != rows[rid][k]}
        if upd:
            sets = ', '.join(f'{k}=?' for k in upd)
            db.execute(f'UPDATE leads SET {sets}, updated_at=? WHERE id=?', (*upd.values(), core.now(), rid))
            n += 1
    db.commit()
    return n


def process(db, data: dict, city: disc.City, batch: str) -> dict:
    """Parsed Overpass JSON -> leads -> shared load/dedup/exclusion -> merge. No network."""
    leads, counts = select(data, city, batch)
    loaded = disc.load_source(db, leads, batch, 'osm')
    enriched = enrich_kept_rows(db, batch)
    ids = [l['id'] for l in leads]
    excl = {r['id']: r['excluded'] for r in core.rows(
        db, f'SELECT id, excluded FROM leads WHERE id IN ({",".join("?" * len(ids))})', ids)} if ids else {}
    dup = sum(1 for e in excl.values() if (e or '').startswith('duplicate of '))
    return {**counts,
            'new_leads': sum(1 for e in excl.values() if e is None),
            'merged': dup,
            'excluded': sum(1 for e in excl.values() if e) - dup,
            'inserted': loaded['inserted'], 'stale_removed': len(loaded['stale']),
            'kept_rows_enriched': enriched}


def run_area(db, ags_or_county: str, refresh: bool = False, cache_dir: Path | None = None,
             waves: tuple[int, ...] = (3,)) -> dict:
    """Germany-wide OSM discovery (M2), driven by the municipalities table.

    8-digit AGS (waves 1-2): one Overpass query for the municipality (bbox of its polygon + OSM boundary area by
    de:amtlicher_gemeindeschluessel), loaded into batch = municipality slug.
    5-digit county AGS (wave 3): ONE query for the whole county (bbox of its polygons, no area part); every element is
    assigned to a municipality by point-in-polygon and loaded into that municipality's batch. Only municipalities
    of the county whose plan wave is in `waves` get leads (wave 1-2 municipalities of the county were done by their own
    query); returns the sum of the counts plus per-municipality 'by_municipality'."""
    from lead_scraper import geo
    key = str(ags_or_county).strip()
    if len(key) == 8:
        city = disc.city_for_ags(db, key)
        started = core.now()
        data = fetch(city.bbox, area_filter(key), refresh=refresh, cache_dir=cache_dir)
        rep = process(db, data, city, city.key)
        _log_run(db, city.key, started, {'ags': key, 'bbox': city.bbox, **rep})
        return rep
    if len(key) != 5 or not key.isdigit():
        raise ValueError(f'expected an 8-digit municipality or 5-digit county AGS, got {key!r}')
    b = geo.boundaries()
    started = core.now()
    targets = [m for m in core.rows(db, 'SELECT ags FROM municipalities WHERE county_ags=? ORDER BY ord', (key,))
               if int((geo.municipality(db, m['ags']) or {}).get('wave') or 0) in waves]
    bbox = b.bbox(key)
    data = fetch(bbox, None, refresh=refresh, cache_dir=cache_dir)
    els, _ = split_marker(data)
    owner = dict(zip((osm_id(e) for e in els), (element_ags(e, b) for e in els)))   # one vectorised-by-element pass
    total = {'fetched': len(els), 'municipalities': 0, 'new_leads': 0, 'merged': 0, 'excluded': 0, 'inserted': 0,
             'stale_removed': 0, 'kept_rows_enriched': 0, 'relevant': 0, 'in_city': 0, 'not_in_city': 0}
    by_muni: dict[str, dict] = {}
    for m in targets:
        ags = m['ags']
        mine = [e for e in els if owner.get(osm_id(e)) == ags]
        city = disc.city_for_ags(db, ags)
        if not mine and not core.rows(db, "SELECT 1 FROM leads WHERE batch=? AND source='osm' LIMIT 1", (city.key,)):
            continue
        rep = process(db, {'elements': mine, 'osm3s': data.get('osm3s')}, city, city.key)
        by_muni[ags] = rep
        total['municipalities'] += 1
        for k in total:
            if k in rep:
                total[k] += rep[k]
    total['fetched'] = len(els)
    total['outside_targets'] = sum(1 for e in els if owner.get(osm_id(e)) not in {m['ags'] for m in targets})
    _log_run(db, f'county-{key}', started, {'county': key, 'bbox': bbox, **total})
    return {**total, 'by_municipality': by_muni}


def _log_run(db, tag: str, started: str, report: dict) -> None:
    db.execute('INSERT OR REPLACE INTO runs(id, step, started_at, finished_at, report_json) VALUES(?,?,?,?,?)',
               (core.ident('osm', tag, started), 'osm', started, core.now(), core.jdump({'batch': tag, **report})))
    db.commit()


def run(db, batch: str, refresh: bool = False, cache_dir: Path | None = None) -> dict:
    """Fetch (or reuse) the batch's Overpass result and load it. Counts: fetched, new_leads, merged, excluded."""
    city, bbox = disc.batch_city(batch)
    started = core.now()
    data = fetch(bbox, CITY_AREAS.get(city.key), refresh=refresh, cache_dir=cache_dir)
    rep = process(db, data, city, batch)
    db.execute('INSERT OR REPLACE INTO runs(id, step, started_at, finished_at, report_json) VALUES(?,?,?,?,?)',
               (core.ident('osm', batch, started), 'osm', started, core.now(),
                core.jdump({'batch': batch, 'bbox': bbox, **rep})))
    db.commit()
    return rep


def dry_run(batch: str, refresh: bool = False, cache_dir: Path | None = None) -> dict:
    """Fetch and filter only; no DB writes. Exclusion counted with the keyword rule alone."""
    city, bbox = disc.batch_city(batch)
    data = fetch(bbox, CITY_AREAS.get(city.key), refresh=refresh, cache_dir=cache_dir)
    leads, counts = select(data, city, batch)
    counts['excluded_by_rule'] = sum(1 for l in leads if disc.classify(l['name'], l['category'])[0])
    counts['with_website'] = sum(1 for l in leads if l['website'])
    counts['with_phone'] = sum(1 for l in leads if l['main_phone'])
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Stage 1 leads from OpenStreetMap (Overpass)')
    ap.add_argument('--batch', required=True, help="batch tag, e.g. 'hamburg' or 'hamburg-toy'")
    ap.add_argument('--refresh', action='store_true', help='query Overpass again instead of the cache')
    ap.add_argument('--dry-run', action='store_true', help='fetch and count only, no DB writes')
    a = ap.parse_args(argv)
    if a.dry_run:
        rep = dry_run(a.batch, a.refresh)
    else:
        rep = run(core.connect(), a.batch, a.refresh)
    print(f'osm {a.batch}: ' + ', '.join(f'{k} {v}' for k, v in rep.items()))
    print('Data (c) OpenStreetMap contributors, ODbL (https://www.openstreetmap.org/copyright)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
