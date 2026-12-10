"""Germany-wide city order (PLAN 4.1): Destatis municipality list -> fixed run plan.

The plan is written once and never reordered. Regenerating with a newer Destatis file only appends
municipalities that are not in the table yet (new AGS) and reports changes (population, name,
merged/removed AGS) without touching wave, batch_no or ord of existing rows.

  python -m lead_scraper.geo download [--refresh]     fetch the Destatis xlsx into data/geo/
  python -m lead_scraper.geo plan [--wave1-size 10]   build / refresh the plan in SQLite
  python -m lead_scraper.geo show [--wave N]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import unicodedata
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
WAVE2_SIZE = 20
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
    """(allowed, crawl delay) from the host's robots.txt for core.UA."""
    p = urllib.parse.urlsplit(url)
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(_get(f'{p.scheme}://{p.netloc}/robots.txt').decode('utf-8', 'replace').splitlines())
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


def build_rows(munis: list[dict], wave1_size: int = 10) -> list[dict]:
    """Fresh plan: wave, batch_no, ord for every municipality."""
    w1 = sorted((m for m in munis if wave_of(m['population']) == 1), key=_order_key)
    w2 = sorted((m for m in munis if wave_of(m['population']) == 2), key=_order_key)
    w3 = [m for m in munis if wave_of(m['population']) == 3]
    out: list[dict] = []
    for wave, lst, size in ((1, w1, wave1_size), (2, w2, WAVE2_SIZE)):
        for i, m in enumerate(lst):
            out.append({**m, 'wave': wave, 'batch_no': i // size + 1})
    by_county: dict[str, list[dict]] = {}
    for m in w3:
        by_county.setdefault(m['county_ags'], []).append(m)
    counties = sorted(by_county, key=lambda c: (-sum(x['population'] for x in by_county[c]), c))
    for n, c in enumerate(counties, 1):
        for m in sorted(by_county[c], key=_order_key):
            out.append({**m, 'wave': 3, 'batch_no': n})
    for i, r in enumerate(out, 1):
        r['ord'] = i
    return out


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


def build_plan(db, munis: list[dict], meta: dict | None = None, wave1_size: int = 10) -> dict:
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
        _set_meta(db, 'wave1_size', wave1_size)
        _set_meta(db, 'created_at', core.now())
    else:
        if str(wave1_size) != _meta(db, 'wave1_size', str(wave1_size)):
            rep['wave1_size_ignored'] = f'plan keeps wave1_size={_meta(db, "wave1_size")}; the order is never reshuffled'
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


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.geo')
    p.add_argument('cmd', choices=['download', 'plan', 'show'])
    p.add_argument('--refresh', action='store_true')
    p.add_argument('--wave1-size', type=int, default=10)
    p.add_argument('--wave', type=int)
    a = p.parse_args(argv)
    if a.cmd == 'download':
        print(download(a.refresh))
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
