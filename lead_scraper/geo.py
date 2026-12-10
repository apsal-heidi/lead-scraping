"""Germany-wide city order (PLAN 4.1): Destatis municipality list -> fixed run plan.

The plan is written once and never reordered. Regenerating with a newer Destatis file only appends
municipalities that are not in the table yet (new AGS) and reports changes (population, name,
merged/removed AGS) without touching wave or ord of existing rows (batch_no only changes in recut_batches, for batches not yet started).

  python -m lead_scraper.geo download [--refresh]     fetch the Destatis xlsx into data/geo/
  python -m lead_scraper.geo plan [--wave1-size 10]   build / refresh the plan in SQLite
  python -m lead_scraper.geo show [--wave N]
  python -m lead_scraper.geo boundaries [--refresh]   BKG VG250 municipality polygons -> data/geo/vg250_gem.parquet

Boundaries (M2, 10 Dec 2026): a lead's municipality (AGS) comes from its coordinates by point-in-polygon on the
BKG VG250 Gemeinden layer; postcode + town name (postcode_ags.parquet) is only the fallback for leads without
coordinates. Licences: VG250 (c) GeoBasis-DE / BKG 2026, dl-de/by-2-0 (https://www.govdata.de/dl-de/by-2-0);
Destatis Gemeindeverzeichnis dl-de/by-2-0; the postcode table is derived from Overture Places (CDLA-Permissive-2.0,
(c) Overture Maps Foundation) and the Destatis postcode column, so no ODbL data is involved.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path

from lead_scraper import core

GEO_DIR = core.DATA / 'geo'
PAGE_URL = ('https://www.destatis.de/DE/Themen/Laender-Regionen/Regionales/Gemeindeverzeichnis/'
            'Administrativ/Archiv/GVAuszugQ/AuszugGV3QAktuell.html')
XLSX_NAME = 'AuszugGV3QAktuell.xlsx'

WAVE1_MIN, WAVE2_MIN = 100_000, 20_000
WAVE2_SIZE = 20                   # legacy (batches used to be cut by city count)
# Batches are cut by estimated lead count (R2, 10 Dec 2026): estimate = population x LEADS_PER_1000 / 1000.
# Re-set both after the dress rehearsal; `geo plan` then re-cuts the not-yet-started batches.
LEADS_PER_1000 = 1.6
BATCH_TARGET = 4000
STATE_FILL = 0.75                 # a batch with at least this share of the target is closed at a state change
LABELS = {1: 'Cities >= 100k', 2: 'Towns 20k-100k', 3: 'Everything else, by county'}

# batches done before the Germany-wide run (leads.batch == slug); AGS from the Gemeindeverzeichnis
DONE_SLUGS = {'02000000': 'hamburg', '05315000': 'koeln', '05111000': 'duesseldorf',
              '05158016': 'hilden', '05158020': 'langenfeld'}

SCHEMA = '''
CREATE TABLE IF NOT EXISTS municipalities (
  ags TEXT PRIMARY KEY, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, state TEXT, county_ags TEXT, county TEXT,
  population INTEGER, wave INTEGER, batch_no INTEGER, ord INTEGER,
  postcode TEXT, lat REAL, lon REAL, done INTEGER DEFAULT 0, plan_version INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS plan_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS municipalities_ord ON municipalities(ord);
'''


def ensure(db) -> None:
    db.executescript(SCHEMA)
    db.commit()


# ---------------------------------------------------------------- download
def _get(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={'User-Agent': core.UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def robots_allows(url: str) -> tuple[bool, float]:
    """(allowed, crawl delay) from the host's robots.txt for core.UA (no robots.txt = allowed)."""
    p = urllib.parse.urlsplit(url)
    rp = urllib.robotparser.RobotFileParser()
    try:
        rp.parse(_get(f'{p.scheme}://{p.netloc}/robots.txt').decode('utf-8', 'replace').splitlines())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False, 0.0
        return True, 0.0
    return rp.can_fetch(core.UA, url), float(rp.crawl_delay(core.UA) or 0)


def download(refresh: bool = False, geo_dir: Path = GEO_DIR) -> Path:
    """Cached xlsx under data/geo/. Finds the current link on the Destatis page; respects robots.txt."""
    geo_dir.mkdir(parents=True, exist_ok=True)
    dest = geo_dir / XLSX_NAME
    if dest.exists() and not refresh:
        return dest
    ok, delay = robots_allows(PAGE_URL)
    if not ok:
        raise RuntimeError('robots.txt of destatis.de disallows the Gemeindeverzeichnis page')
    html = _get(PAGE_URL).decode('utf-8', 'replace')
    m = re.search(r'href="([^"]*AuszugGV3QAktuell\.xlsx[^"]*)"', html)
    if not m:
        raise RuntimeError('xlsx link not found on the Destatis page; update PAGE_URL in geo.py')
    url = urllib.parse.urljoin(PAGE_URL, m.group(1).replace('&amp;', '&'))
    ok, _ = robots_allows(url)
    if not ok:
        raise RuntimeError(f'robots.txt disallows {url}')
    time.sleep(min(delay, 30))                       # honour Crawl-delay between the two requests
    data = _get(url, timeout=300)
    if data[:2] != b'PK':
        raise RuntimeError('downloaded file is not an xlsx')
    dest.write_bytes(data)
    return dest


# ---------------------------------------------------------------- parse
_SLUG_MAP = str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss', 'Ä': 'ae', 'Ö': 'oe', 'Ü': 'ue'})


def slugify(name: str) -> str:
    s = name.translate(_SLUG_MAP)
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-') or 'x'


def clean_name(raw: str) -> str:
    """'Köln, Stadt' -> 'Köln'; 'Halle (Saale), Stadt' -> 'Halle (Saale)'. The tail after the first comma
    (first comma on; some rows carry two, e.g. 'Zwickau, Stadt, Stadt') is always a status word (Stadt, M, Flecken, Landeshauptstadt, ...)."""
    return raw.split(',', 1)[0].strip()


def _num(v) -> float | None:
    try:
        return float(str(v).replace(',', '.'))
    except (TypeError, ValueError):
        return None


def parse_xlsx(path: Path) -> tuple[list[dict], dict]:
    """Municipalities (Satzart 60) with state and county from the Satzart 10 / 40 rows."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = next(w for w in wb.worksheets if w.title.lower().startswith('onlineprodukt'))
    states, counties, out, skipped = {}, {}, [], 0
    title = ''
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            title = str(r[0] or '')
        sa = r[0]
        if sa == '10':
            states[r[2]] = str(r[7]).strip()
        elif sa == '40':
            counties[f'{r[2]}{r[3]}{r[4]}'] = str(r[7]).strip()
        elif sa == '60':
            ags = f'{r[2]}{r[3]}{r[4]}{r[6]}'
            pop = int(_num(r[9]) or 0)
            if len(ags) != 8 or not ags.isdigit() or pop <= 0:
                skipped += 1                          # gemeindefreie Gebiete, no inhabitants
                continue
            out.append({'ags': ags, 'name': clean_name(str(r[7])), 'state': states.get(r[2], ''),
                        'county_ags': ags[:5], 'county': clean_name(counties.get(ags[:5], '')),
                        'population': pop, 'postcode': str(r[13] or '').strip() or None,
                        'lon': _num(r[14]), 'lat': _num(r[15])})
    m = re.search(r'am (\d{2})\.(\d{2})\.(\d{4})', title)
    meta = {'source_file': path.name, 'source_title': title, 'skipped_uninhabited': skipped,
            'source_date': f'{m.group(3)}-{m.group(2)}-{m.group(1)}' if m else ''}
    return out, meta


# ---------------------------------------------------------------- plan
def wave_of(pop: int) -> int:
    return 1 if pop >= WAVE1_MIN else 2 if pop >= WAVE2_MIN else 3


def batch_key(wave: int, no: int) -> str:
    return f'w{wave}-b{no:02d}' if wave == 1 else f'w{wave}-b{no:03d}'


def _assign_slugs(rows: list[dict], taken: set[str]) -> None:
    for r in rows:                                    # rows come in plan order, so collisions resolve deterministically
        base = slugify(r['name'])
        slug = DONE_SLUGS.get(r['ags']) or base
        if r['ags'] in DONE_SLUGS:
            r['slug'] = slug
            continue
        if slug in taken:
            slug = f"{base}-{slugify(r['county'])}"
        if slug in taken:
            slug = f"{base}-{r['ags']}"
        r['slug'] = slug
        taken.add(slug)


def _order_key(r: dict) -> tuple:
    return (-r['population'], r['name'], r['ags'])


def est_leads(pop, per_1000: float | None = None) -> float:
    return (pop or 0) * (LEADS_PER_1000 if per_1000 is None else per_1000) / 1000


def cut_units(units: list[dict], target: int | None = None) -> list[int]:
    """Walk the units in their fixed order and return the batch number (1-based) of each. units: dicts with
    est (estimated leads), state, done. A batch is closed when the next unit would push it over the target
    (a unit that alone exceeds the target gets its own batch), when done and open units would mix, and at a
    state change once the batch is at least STATE_FILL full (so batches stay inside one state where that
    does not break the order much)."""
    target = target or BATCH_TARGET
    out, no, cur, first = [], 1, 0.0, None
    for u in units:
        if first is not None:
            close = (bool(u.get('done')) != bool(first.get('done')) or cur + u['est'] > target
                     or (u.get('state') != first.get('state') and cur >= STATE_FILL * target))
            if close:
                no, cur, first = no + 1, 0.0, None
        if first is None:
            first = u
        cur += u['est']
        out.append(no)
    return out


def _cut_wave(units: list[dict], target: int | None, per_1000: float | None) -> list[int]:
    for u in units:
        u['est'] = 0.0 if u.get('done') else sum(est_leads(m['population'], per_1000) for m in u['munis'])
    return cut_units(units, target)


def build_rows(munis: list[dict], wave1_size: int | None = None, target: int | None = None,
               per_1000: float | None = None) -> list[dict]:
    """Fresh plan: wave, batch_no, ord for every municipality. wave1_size is ignored (kept for old callers):
    batches are cut by estimated lead count."""
    w1 = sorted((m for m in munis if wave_of(m['population']) == 1), key=_order_key)
    w2 = sorted((m for m in munis if wave_of(m['population']) == 2), key=_order_key)
    w3 = [m for m in munis if wave_of(m['population']) == 3]
    out: list[dict] = []
    for wave, lst in ((1, w1), (2, w2)):
        units = [{'munis': [m], 'state': m.get('state'), 'done': m['ags'] in DONE_SLUGS} for m in lst]
        for u, no in zip(units, _cut_wave(units, target, per_1000)):
            out.append({**u['munis'][0], 'wave': wave, 'batch_no': no})
    by_county: dict[str, list[dict]] = {}
    for m in w3:
        by_county.setdefault(m['county_ags'], []).append(m)
    counties = sorted(by_county, key=lambda c: (-sum(x['population'] for x in by_county[c]), c))
    units = [{'munis': sorted(by_county[c], key=_order_key), 'state': by_county[c][0].get('state'),
              'done': all(m['ags'] in DONE_SLUGS for m in by_county[c])} for c in counties]
    for u, no in zip(units, _cut_wave(units, target, per_1000)):
        for m in u['munis']:
            out.append({**m, 'wave': 3, 'batch_no': no})
    for i, r in enumerate(out, 1):
        r['ord'] = i
    return out


def _started_batches(db) -> set[str]:
    """Batch keys that have begun in the runner (any run_state row not pending, or attempted)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_state'").fetchone():
        return set()
    return {r[0] for r in db.execute("SELECT DISTINCT batch_key FROM run_state WHERE status!='pending' OR attempts>0")}


def recut_batches(db, target: int | None = None, per_1000: float | None = None, force: bool = False) -> dict:
    """Re-cut the not-yet-started batches by estimated lead count. Batches that have started (run_state) or hold a
    done city are never touched; cities keep wave and ord, only batch_no changes (new numbers behind the highest one
    of the wave, so no key is reused). Without a change of target / rate (plan_meta) nothing happens. A real change
    bumps plan_version. Returns {changed, batches_before, batches_after, version}."""
    ensure(db)
    target = target or BATCH_TARGET
    per_1000 = LEADS_PER_1000 if per_1000 is None else per_1000
    sig = f'{target}|{per_1000}'
    if not force and _meta(db, 'cut') == sig:
        return {'changed': False}
    started = _started_batches(db)
    before = after = 0
    changes: dict[str, int] = {}
    for wave in (1, 2, 3):
        bs = batches(db, wave)
        top = max([b['batch_no'] for b in bs] or [0])
        seg: list[dict] = []
        segs = []
        for b in bs:
            if b['key'] in started:          # only a batch that has really started is frozen
                if seg:
                    segs.append(seg)
                seg = []
            else:
                seg.append(b)
        if seg:
            segs.append(seg)
        for seg in segs:
            # done cities (researched before the run) leave their batch: they get one batch number of their own,
            # so an unstarted batch that once held them is still re-cut (10 Dec 2026)
            done_c = [c for b in seg for c in b['cities'] if c['done']]
            cities = [c for b in seg for c in b['cities'] if not c['done']]
            if wave == 3:
                groups: dict[str, list[dict]] = {}
                for c in cities:
                    groups.setdefault(c['county_ags'], []).append(c)
                units = [{'munis': g, 'state': g[0]['state']} for g in groups.values()]
            else:
                units = [{'munis': [c], 'state': c['state']} for c in cities]
            nos = _cut_wave(units, target, per_1000)
            new_parts = [[m['ags'] for u, n in zip(units, nos) if n == k for m in u['munis']] for k in range(1, max(nos) + 1)] if nos else []
            if done_c:
                new_parts = [[c['ags'] for c in done_c]] + new_parts
            old_parts = [[c['ags'] for c in b['cities']] for b in seg]
            before += len(old_parts)
            after += len(new_parts)
            if new_parts == old_parts:
                continue
            for k, part in enumerate(new_parts, 1):
                for ags in part:
                    changes[ags] = top + k
            top += len(new_parts)
    version = int(_meta(db, 'plan_version', 1))
    if changes:
        version += 1
        db.executemany('UPDATE municipalities SET batch_no=? WHERE ags=?', [(n, a) for a, n in changes.items()])
        _set_meta(db, 'plan_version', version)
        _set_meta(db, 'plan_hash', plan_hash(db))
    _set_meta(db, 'cut', sig)
    _set_meta(db, 'cut_at', core.now())
    db.commit()
    return {'changed': bool(changes), 'batches_before': before, 'batches_after': after, 'version': version,
            'cities_moved': len(changes)}


def plan_hash(db) -> str:
    h = hashlib.sha256()
    for r in db.execute('SELECT ags, wave, batch_no, ord FROM municipalities ORDER BY ord'):
        h.update(f'{r[0]}|{r[1]}|{r[2]}|{r[3]};'.encode())
    return h.hexdigest()


def _meta(db, key: str, default=None):
    r = db.execute('SELECT value FROM plan_meta WHERE key=?', (key,)).fetchone()
    return r[0] if r else default


def _set_meta(db, key: str, value) -> None:
    db.execute('INSERT INTO plan_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, str(value)))


def build_plan(db, munis: list[dict], meta: dict | None = None, wave1_size: int | None = None) -> dict:
    """Create the plan, or append new AGS to an existing one. Returns a change report."""
    ensure(db)
    meta = meta or {}
    existing = {r['ags']: dict(r) for r in db.execute('SELECT * FROM municipalities')}
    rep: dict = {'created': not existing, 'added': [], 'population_changed': [], 'renamed': [], 'missing': []}
    if not existing:
        rows = build_rows(munis, wave1_size)
        _assign_slugs(rows, set(DONE_SLUGS.values()))
        for r in rows:
            r['done'] = int(r['ags'] in DONE_SLUGS)
            _insert(db, r, 1)
        _set_meta(db, 'plan_version', 1)
        _set_meta(db, 'cut', f'{BATCH_TARGET}|{LEADS_PER_1000}')
        _set_meta(db, 'created_at', core.now())
    else:
        if wave1_size is not None:
            rep['wave1_size_ignored'] = 'batches are cut by estimated lead count (geo.BATCH_TARGET), not by city count'
        new = [m for m in munis if m['ags'] not in existing]
        by_ags = {m['ags']: m for m in munis}
        for ags, old in existing.items():
            cur = by_ags.get(ags)
            if cur is None:
                rep['missing'].append({'ags': ags, 'name': old['name']})
                continue
            if cur['population'] != old['population']:
                rep['population_changed'].append({'ags': ags, 'name': old['name'], 'old': old['population'],
                                                  'new': cur['population'], 'wave_now': wave_of(cur['population']),
                                                  'wave_plan': old['wave']})
            if cur['name'] != old['name']:
                rep['renamed'].append({'ags': ags, 'old': old['name'], 'new': cur['name']})
            db.execute('UPDATE municipalities SET population=?, name=?, state=?, county=?, postcode=?, lat=?, lon=? WHERE ags=?',
                       (cur['population'], cur['name'], cur['state'], cur['county'], cur['postcode'], cur['lat'], cur['lon'], ags))
        if new:
            version = int(_meta(db, 'plan_version', 1)) + 1
            ordmax = db.execute('SELECT max(ord) FROM municipalities').fetchone()[0] or 0
            nextno = {w: (db.execute('SELECT max(batch_no) FROM municipalities WHERE wave=?', (w,)).fetchone()[0] or 0)
                      for w in (1, 2, 3)}
            taken = {r[0] for r in db.execute('SELECT slug FROM municipalities')} | set(DONE_SLUGS.values())
            rows = build_rows(new, wave1_size)
            _assign_slugs(rows, taken)
            # appended batches get fresh numbers behind the existing ones of their wave; wave 3 keeps county groups
            remap: dict[tuple, int] = {}
            for r in rows:
                key = (r['wave'], r['batch_no'])
                if key not in remap:
                    nextno[r['wave']] += 1
                    remap[key] = nextno[r['wave']]
                r['batch_no'] = remap[key]
                ordmax += 1
                r['ord'] = ordmax
                r['done'] = 0
                _insert(db, r, version)
                rep['added'].append({'ags': r['ags'], 'name': r['name'], 'wave': r['wave'], 'batch': batch_key(r['wave'], r['batch_no'])})
            _set_meta(db, 'plan_version', version)
        db.commit()
        rep['recut'] = recut_batches(db)           # only when target / rate changed; started batches stay as they are
    if meta:
        for k in ('source_file', 'source_date', 'source_title'):
            _set_meta(db, k, meta.get(k, ''))
    _set_meta(db, 'plan_hash', plan_hash(db))
    _set_meta(db, 'updated_at', core.now())
    db.commit()
    return rep


def _insert(db, r: dict, version: int) -> None:
    db.execute('INSERT INTO municipalities(ags,name,slug,state,county_ags,county,population,wave,batch_no,ord,postcode,lat,lon,done,plan_version) '
               'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (r['ags'], r['name'], r['slug'], r['state'], r['county_ags'], r['county'], r['population'], r['wave'],
                r['batch_no'], r['ord'], r.get('postcode'), r.get('lat'), r.get('lon'), r.get('done', 0), version))


# ---------------------------------------------------------------- queries
def batches(db, wave: int | None = None) -> list[dict]:
    """Pipeline batches in run order: key, wave, batch_no, cities (rows in ord order), population, done."""
    ensure(db)
    sql = 'SELECT * FROM municipalities' + (' WHERE wave=?' if wave else '') + ' ORDER BY ord'
    out: dict[tuple, dict] = {}
    for r in core.rows(db, sql, (wave,) if wave else ()):
        k = (r['wave'], r['batch_no'])
        b = out.setdefault(k, {'key': batch_key(*k), 'wave': r['wave'], 'batch_no': r['batch_no'], 'cities': [],
                               'population': 0, 'ord': r['ord']})
        b['cities'].append(r)
        b['population'] += r['population'] or 0
    for b in out.values():
        b['done'] = all(c['done'] for c in b['cities'])
    return sorted(out.values(), key=lambda b: b['ord'])


def city_by_slug(db, slug: str) -> dict | None:
    r = core.rows(db, 'SELECT * FROM municipalities WHERE slug=?', (slug,))
    return r[0] if r else None


# ---------------------------------------------------------------- municipality boundaries (BKG VG250)
VG250_URL = ('https://daten.gdz.bkg.bund.de/produkte/vg/vg250_ebenen_0101/aktuell/'
             'vg250_01-01.utm32s.gpkg.ebenen.zip')
BOUNDARIES = GEO_DIR / 'vg250_gem.parquet'
COUNTIES = GEO_DIR / 'vg250_krs.parquet'
POSTCODES = GEO_DIR / 'postcode_ags.parquet'
SIMPLIFY_DEG = 0.0001            # about 8-11 m; point-in-polygon only needs the shape, not the survey line
SNAP_DEG = 0.0005                # a point this close to a polygon (coast, simplification gap) still belongs to it
ISO_STATE = {'01': 'DE-SH', '02': 'DE-HH', '03': 'DE-NI', '04': 'DE-HB', '05': 'DE-NW', '06': 'DE-HE',
             '07': 'DE-RP', '08': 'DE-BW', '09': 'DE-BY', '10': 'DE-SL', '11': 'DE-BE', '12': 'DE-BB',
             '13': 'DE-MV', '14': 'DE-SN', '15': 'DE-ST', '16': 'DE-TH'}


def _download_resumable(url: str, dest: Path, tries: int = 8) -> None:
    """Plain GET with Range resume (the BKG server drops long transfers now and then)."""
    for attempt in range(tries):
        have = dest.stat().st_size if dest.exists() else 0
        req = urllib.request.Request(url, headers={'User-Agent': core.UA, **({'Range': f'bytes={have}-'} if have else {})})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                total = have + int(r.headers.get('Content-Length') or 0) if r.status == 206 else int(r.headers.get('Content-Length') or 0)
                mode = 'ab' if r.status == 206 else 'wb'
                with dest.open(mode) as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
            if not total or dest.stat().st_size >= total:
                return
        except urllib.error.HTTPError as e:
            if e.code == 416:                     # already complete
                return
            if attempt == tries - 1:
                raise
        except (OSError, http.client.HTTPException):
            if attempt == tries - 1:
                raise
        time.sleep(3)


def _gpkg_geometry(blob: bytes):
    """GeoPackage binary header (8 bytes + optional envelope) then plain WKB."""
    import shapely
    env = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[(blob[3] >> 1) & 7]
    return shapely.from_wkb(bytes(blob[8 + env:]))


def build_boundaries(gpkg: Path, out: Path = BOUNDARIES, counties_out: Path = COUNTIES,
                     tolerance: float = SIMPLIFY_DEG) -> dict:
    """VG250 Gemeinden (land part, GF=4) -> simplified WGS84 polygons as WKB in one parquet file.
    Counties (Kreise) keep only name and bbox."""
    import sqlite3

    import duckdb
    import numpy as np
    import shapely
    from pyproj import Transformer
    tr = Transformer.from_crs(25832, 4326, always_xy=True)

    def project(geom):
        return shapely.transform(geom, lambda c: np.column_stack(tr.transform(c[:, 0], c[:, 1])))

    con = sqlite3.connect(f'file:{gpkg}?mode=ro', uri=True)
    d = duckdb.connect()
    d.execute('CREATE TABLE g(ags VARCHAR, name VARCHAR, county_ags VARCHAR, minx DOUBLE, miny DOUBLE, '
              'maxx DOUBLE, maxy DOUBLE, npts INTEGER, wkb BLOB)')
    d.execute('CREATE TABLE k(ags VARCHAR, name VARCHAR, minx DOUBLE, miny DOUBLE, maxx DOUBLE, maxy DOUBLE)')
    n = pts = 0
    for ags, name, blob in con.execute("SELECT AGS, GEN, geom FROM vg250_gem WHERE GF=4 AND geom IS NOT NULL"):
        g = project(_gpkg_geometry(blob)).simplify(tolerance, preserve_topology=True)
        if not g.is_valid:
            g = shapely.make_valid(g)
        b = g.bounds
        k = int(shapely.get_num_coordinates(g))
        pts += k
        d.execute('INSERT INTO g VALUES (?,?,?,?,?,?,?,?,?)', (ags, name, ags[:5], *b, k, shapely.to_wkb(g)))
        n += 1
    for ags, name, blob in con.execute("SELECT AGS, GEN, geom FROM vg250_krs WHERE GF=4 AND geom IS NOT NULL"):
        b = project(_gpkg_geometry(blob)).bounds
        d.execute('INSERT INTO k VALUES (?,?,?,?,?,?)', (ags[:5], name, *b))
    out.parent.mkdir(parents=True, exist_ok=True)
    d.execute(f"COPY (SELECT * FROM g ORDER BY ags) TO '{out}' (FORMAT parquet, COMPRESSION zstd)")
    d.execute(f"COPY (SELECT * FROM k ORDER BY ags) TO '{counties_out}' (FORMAT parquet, COMPRESSION zstd)")
    return {'municipalities': n, 'vertices': pts, 'bytes': out.stat().st_size}


def download_boundaries(refresh: bool = False, out: Path = BOUNDARIES) -> dict:
    """Download VG250 (robots.txt respected), build the compact boundary file, delete zip and gpkg again."""
    import shutil
    import tempfile
    import zipfile
    if out.exists() and not refresh:
        return {'cached': str(out), 'bytes': out.stat().st_size}
    ok, delay = robots_allows(VG250_URL)
    if not ok:
        raise RuntimeError('robots.txt of daten.gdz.bkg.bund.de disallows the VG250 download')
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix='vg250_', dir=out.parent))      # fresh empty dir, removed in finally
    try:
        zp = tmp / 'vg250.zip'
        _download_resumable(VG250_URL, zp)
        with zipfile.ZipFile(zp) as z:
            member = next(m for m in z.namelist() if m.endswith('DE_VG250.gpkg'))
            with z.open(member) as src, (tmp / 'DE_VG250.gpkg').open('wb') as dst:
                shutil.copyfileobj(src, dst)
        zp.unlink()
        rep = build_boundaries(tmp / 'DE_VG250.gpkg', out)
        (out.parent / 'vg250_source.txt').write_text(
            f'{VG250_URL}\n(c) GeoBasis-DE / BKG, dl-de/by-2-0, Stand 01.01.2026; polygons simplified (tolerance {SIMPLIFY_DEG} deg)\n')
        return rep
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_BOUNDARIES: dict = {}


class Boundaries:
    """Municipality polygons in memory (STRtree). locate() = official municipality (AGS) of a point."""

    def __init__(self, path: Path | None = None):
        import duckdb
        import shapely
        path = Path(path or BOUNDARIES)
        if not path.exists():
            raise FileNotFoundError(f'{path} missing: run `python -m lead_scraper.geo boundaries`')
        rows = duckdb.connect().execute('SELECT ags, name, county_ags, wkb FROM read_parquet(?) ORDER BY ags',
                                        [str(path)]).fetchall()
        self.ags = [r[0] for r in rows]
        self.name = {r[0]: r[1] for r in rows}
        self.county = {r[0]: r[2] for r in rows}
        self.geoms = shapely.from_wkb([bytes(r[3]) for r in rows])
        self.index = {a: i for i, a in enumerate(self.ags)}
        self.tree = shapely.STRtree(self.geoms)

    def locate_many(self, lons, lats) -> list[str | None]:
        """AGS per point (None outside every polygon and farther than SNAP_DEG from one). Vectorised."""
        import numpy as np
        import shapely
        lons = np.asarray([np.nan if v is None else v for v in lons], dtype=float)
        lats = np.asarray([np.nan if v is None else v for v in lats], dtype=float)
        ok = np.isfinite(lons) & np.isfinite(lats)
        res: list[str | None] = [None] * len(lons)
        if not ok.any():
            return res
        pos = np.flatnonzero(ok)
        pts = shapely.points(lons[pos], lats[pos])
        pi, gi = self.tree.query(pts, predicate='intersects')
        done = set()
        for p, g in sorted(zip(pi.tolist(), gi.tolist())):       # first polygon by AGS order when borders overlap
            if p not in done:
                res[pos[p]] = self.ags[g]
                done.add(p)
        miss = np.array([p for p in range(len(pos)) if p not in done], dtype=int)
        if len(miss):
            pi, gi = self.tree.query_nearest(pts[miss], max_distance=SNAP_DEG, all_matches=False)
            for p, g in zip(pi.tolist(), gi.tolist()):
                res[pos[miss[p]]] = self.ags[g]
        return res

    def locate(self, lon: float | None, lat: float | None) -> str | None:
        return self.locate_many([lon], [lat])[0]

    def bbox(self, ags: str) -> tuple[float, float, float, float]:
        """(lon_min, lat_min, lon_max, lat_max) of a municipality (8 digits) or a county (5 digits)."""
        import shapely
        if len(ags) == 8:
            return tuple(float(v) for v in self.geoms[self.index[ags]].bounds)
        members = [i for a, i in self.index.items() if a.startswith(ags)]
        if not members:
            raise KeyError(ags)
        b = shapely.total_bounds(self.geoms[members])
        return tuple(float(v) for v in b)

    def municipalities_of(self, county_ags: str) -> list[str]:
        return [a for a in self.ags if a.startswith(county_ags)]


def boundaries(path: Path | None = None) -> Boundaries:
    key = str(path or BOUNDARIES)
    if key not in _BOUNDARIES:
        _BOUNDARIES[key] = Boundaries(path)
    return _BOUNDARIES[key]


# ---------------------------------------------------------------- postcode + town fallback
_PC: dict = {}


def build_postcode_table(germany_parquet: Path, db=None, out: Path = POSTCODES) -> dict:
    """postcode -> AGS counts from the Overture Germany extract (its `ags` column is by coordinates) plus the
    Destatis postcode of every municipality (one vote each, so every municipality has at least one postcode)."""
    import duckdb
    d = duckdb.connect()
    d.execute('CREATE TABLE p(postcode VARCHAR, ags VARCHAR, n INTEGER)')
    d.execute("INSERT INTO p SELECT trim(list_extract(addresses, 1).postcode), ags, count(*) "
              "FROM read_parquet(?) WHERE ags IS NOT NULL AND regexp_matches(trim(list_extract(addresses, 1).postcode), '^[0-9]{5}$') "
              "GROUP BY 1, 2", [str(germany_parquet)])
    seeds = []
    try:
        db = db or core.connect()
        seeds = [(r['postcode'], r['ags'], 1) for r in core.rows(db, 'SELECT ags, postcode FROM municipalities')
                 if r['postcode'] and re.fullmatch(r'\d{5}', r['postcode'])]
    except Exception:                                     # noqa: BLE001  no municipalities table: Overture votes only
        pass
    d.executemany('INSERT INTO p VALUES (?,?,?)', seeds)
    out.parent.mkdir(parents=True, exist_ok=True)
    d.execute(f"COPY (SELECT postcode, ags, sum(n)::INTEGER AS n FROM p GROUP BY 1, 2 ORDER BY 1, 2) "
              f"TO '{out}' (FORMAT parquet, COMPRESSION zstd)")
    return {'postcodes': d.execute('SELECT count(DISTINCT postcode) FROM p').fetchone()[0],
            'pairs': d.execute('SELECT count(*) FROM (SELECT DISTINCT postcode, ags FROM p)').fetchone()[0],
            'bytes': out.stat().st_size}


def postcode_table(path: Path | None = None) -> dict[str, dict[str, int]]:
    path = Path(path or POSTCODES)
    if str(path) not in _PC:
        t: dict[str, dict[str, int]] = {}
        if path.exists():
            import duckdb
            for pc, ags, n in duckdb.connect().execute('SELECT postcode, ags, n FROM read_parquet(?)', [str(path)]).fetchall():
                t.setdefault(pc, {})[ags] = n
        _PC[str(path)] = t
    return _PC[str(path)]


def name_variants(name: str) -> set[str]:
    """Folded spellings of a municipality name: 'Halle (Saale)' -> halle (saale), halle; 'Köln' -> koeln."""
    base = re.sub(r'\s*\(.*?\)', '', name).strip()
    out = {slugify(name), slugify(base)}
    for sep in (' am ', ' im ', ' an der ', ' in ', ' ob der ', ' bei '):      # Frankfurt am Main, Freiburg im Breisgau
        if sep in base:
            out.add(slugify(base.split(sep, 1)[0]))
    return {o for o in out if o}


def locality_key(s: str | None) -> str:
    s = slugify(re.sub(r'^(stadt|gemeinde|markt)\s+', '', (s or '').strip(), flags=re.I))
    return s.replace('sankt-', 'st-')


_NAMES: dict = {}


def _name_index(b: Boundaries) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(exact slug -> AGS set, variant slug -> AGS set): 'Weimar' is exactly Weimar, only a variant of Weimar (Lahn)."""
    if id(b) not in _NAMES:
        exact: dict[str, set[str]] = {}
        var: dict[str, set[str]] = {}
        for a, n in b.name.items():
            exact.setdefault(slugify(n), set()).add(a)
            for v in name_variants(n):
                var.setdefault(v, set()).add(a)
        _NAMES[id(b)] = (exact, var)
    return _NAMES[id(b)]


def _by_state(ags: set[str], states: tuple[str, ...] | None) -> set[str]:
    return {a for a in ags if a[:2] in states} if states else ags


def assign_by_address(postcode: str | None, town: str | None, b: Boundaries | None = None,
                      table: dict | None = None, states: tuple[str, ...] | None = None) -> str | None:
    """Fallback without coordinates: postcode candidates, narrowed by the town name.

    One candidate -> it. Several -> the one whose name equals the town; else the candidate holding >= 80 % of the
    postcode's records (Ortsteil names); else None. No postcode: the town name when it is unique (exact name before
    spelling variants), optionally narrowed to the states (2-digit AGS prefixes) the source covers."""
    b = b or boundaries()
    table = postcode_table() if table is None else table
    pc = re.sub(r'\D', '', str(postcode or ''))[:5]
    town_key = locality_key(town)
    cands = table.get(pc) if len(pc) == 5 else None
    exact, var = _name_index(b)
    if cands:
        if len(cands) == 1:
            return next(iter(cands))
        named = [a for a in cands if town_key and town_key in name_variants(b.name.get(a, ''))] if town_key else []
        if len(named) == 1:
            return named[0]
        top, total = max(cands.items(), key=lambda kv: kv[1]), sum(cands.values())
        return top[0] if top[1] / total >= 0.8 else None
    if town_key:
        for idx in (exact, var):
            hit = _by_state(idx.get(town_key) or set(), states)
            if len(hit) == 1:
                return next(iter(hit))
            if hit:
                return None                              # several municipalities of that name: ambiguous
    return None


def assign(lat, lon, postcode: str | None = None, town: str | None = None, b: Boundaries | None = None,
           states: tuple[str, ...] | None = None) -> tuple[str | None, str]:
    """(AGS, method): 'polygon' by coordinates, else 'address' by postcode + town, else (None, 'none')."""
    b = b or boundaries()
    if lat is not None and lon is not None:
        a = b.locate(lon, lat)
        if a:
            return a, 'polygon'
    a = assign_by_address(postcode, town, b, states=states)
    return (a, 'address') if a else (None, 'none')


def postcodes_for(ags: str, min_share: float = 0.25, table: dict | None = None, db=None) -> list[str]:
    """Postcodes of a municipality for the web-search gap fill ('Hausverwaltung <PLZ>'): every postcode where the
    municipality is the leading AGS of the postcode table, or holds >= min_share of its records; the Destatis seat
    postcode is always included. Sorted. A postcode shared with a neighbour is returned for both (the search results
    are filtered by lead address afterwards)."""
    table = postcode_table() if table is None else table
    out = set()
    for pc, cands in table.items():
        n = cands.get(ags)
        if n and (n / sum(cands.values()) >= min_share or max(cands.values()) == n):
            out.add(pc)
    if db is not None and (m := municipality(db, ags)) and m.get('postcode'):
        out.add(m['postcode'])
    return sorted(out)


def municipality(db, ags: str) -> dict | None:
    r = core.rows(db, 'SELECT * FROM municipalities WHERE ags=?', (ags,))
    return r[0] if r else None


def county_name(ags5: str, path: Path | None = None) -> str | None:
    import duckdb
    r = duckdb.connect().execute('SELECT name FROM read_parquet(?) WHERE ags=?', [str(path or COUNTIES), ags5]).fetchone()
    return r[0] if r else None


def place_names() -> set[str]:
    """Folded/slugged municipality and county names (with variants) for the portal rule; empty when the boundary
    files are not built yet."""
    names: set[str] = set()
    try:
        import duckdb
        c = duckdb.connect()
        for p in (BOUNDARIES, COUNTIES):
            if p.exists():
                for (n,) in c.execute('SELECT name FROM read_parquet(?)', [str(p)]).fetchall():
                    names |= name_variants(n)
    except Exception:                                    # noqa: BLE001  portal rule falls back to its built-in list
        pass
    return names


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.geo')
    p.add_argument('cmd', choices=['download', 'plan', 'show', 'boundaries'])
    p.add_argument('--refresh', action='store_true')
    p.add_argument('--wave1-size', type=int, default=None, help='ignored (batches are cut by lead estimate)')
    p.add_argument('--wave', type=int)
    a = p.parse_args(argv)
    if a.cmd == 'download':
        print(download(a.refresh))
        return 0
    if a.cmd == 'boundaries':
        print(json.dumps(download_boundaries(a.refresh), ensure_ascii=False, indent=2))
        return 0
    db = core.connect()
    if a.cmd == 'plan':
        munis, meta = parse_xlsx(download(a.refresh))
        rep = build_plan(db, munis, meta, a.wave1_size)
        print(json.dumps({k: (v if not isinstance(v, list) else v[:20] + ([f'... {len(v)} total'] if len(v) > 20 else []))
                          for k, v in rep.items()}, ensure_ascii=False, indent=2))
        return 0
    for b in batches(db, a.wave):
        print(b['key'], 'done' if b['done'] else '', b['population'], ', '.join(c['name'] for c in b['cities'][:12]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
