"""Stage 1 discovery (PLAN 4.1-4.5): Overture Places -> relevance filter -> leads -> dedup -> exclusion.

    python -m lead_scraper.discovery hamburg [--toy] [--refresh]

`--toy` uses a small bbox (one district) so the code can be validated on a few dozen rows.
Everything here is plain code on Overture data: no model calls, no hand-entered facts.
Downloaded Overture data is treated as untrusted (only parsed, never executed).
"""
from __future__ import annotations

import argparse
import csv
import functools
import json
import random
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from lead_scraper import core, portals

RELEASE = '2026-11-18.0'
S3_PLACES = f's3://overturemaps-us-west-2/release/{RELEASE}/theme=places/type=place/*'
OVERTURE_DIR = core.DATA / 'overture'
REPORT_DIR = core.DATA / 'reports'


# ---------------------------------------------------------------- city config
@dataclass(frozen=True)
class City:
    key: str
    name: str
    state: str
    bbox: tuple[float, float, float, float]          # lon_min, lat_min, lon_max, lat_max
    postcode_ranges: tuple[tuple[int, int], ...]
    region: str = ''                                  # ISO 3166-2 code used by Overture addresses
    districts: tuple[str, ...] = ()                   # localities that count as the city
    toy_bbox: tuple[float, float, float, float] | None = None
    wave: str = 'pilot'
    # 7 Dec 2026 (M4b, PLAN 4.2): postcode ranges that belong to no other municipality decide alone,
    # so a record in range counts even when its locality is a district name we do not list.
    postcode_sufficient: bool = False
    aliases: tuple[str, ...] = ()                     # extra locality spellings ('Cologne', ...)
    ags: str = ''                                     # generic (Germany-wide) city: 8-digit AGS, assignment by boundary


HAMBURG_DISTRICTS = (
    # Bezirke
    'Hamburg-Mitte', 'Altona', 'Eimsbüttel', 'Hamburg-Nord', 'Wandsbek', 'Bergedorf', 'Harburg',
    # Stadtteile
    'Hamburg-Altstadt', 'HafenCity', 'Überseequartier', 'Neustadt', 'St. Pauli', 'St. Georg', 'Hammerbrook',
    'Borgfelde', 'Hamm', 'Horn', 'Billstedt', 'Billbrook', 'Rothenburgsort', 'Veddel', 'Wilhelmsburg',
    'Kleiner Grasbrook', 'Steinwerder', 'Waltershof', 'Finkenwerder', 'Neuwerk', 'Altona-Altstadt',
    'Sternschanze', 'Altona-Nord', 'Ottensen', 'Bahrenfeld', 'Groß Flottbek', 'Othmarschen', 'Lurup',
    'Osdorf', 'Nienstedten', 'Blankenese', 'Iserbrook', 'Sülldorf', 'Rissen', 'Rotherbaum',
    'Harvestehude', 'Hoheluft-West', 'Lokstedt', 'Niendorf', 'Schnelsen', 'Eidelstedt', 'Stellingen',
    'Hoheluft-Ost', 'Eppendorf', 'Groß Borstel', 'Alsterdorf', 'Winterhude', 'Uhlenhorst', 'Hohenfelde',
    'Barmbek-Süd', 'Dulsberg', 'Barmbek-Nord', 'Ohlsdorf', 'Fuhlsbüttel', 'Langenhorn', 'Eilbek',
    'Marienthal', 'Jenfeld', 'Tonndorf', 'Farmsen-Berne', 'Bramfeld', 'Steilshoop', 'Wellingsbüttel',
    'Sasel', 'Poppenbüttel', 'Hummelsbüttel', 'Lemsahl-Mellingstedt', 'Duvenstedt', 'Wohldorf-Ohlstedt',
    'Bergstedt', 'Volksdorf', 'Rahlstedt', 'Lohbrügge', 'Curslack', 'Altengamme', 'Neuengamme',
    'Kirchwerder', 'Ochsenwerder', 'Reitbrook', 'Allermöhe', 'Billwerder', 'Moorfleet', 'Tatenberg',
    'Spadenland', 'Neuallermöhe', 'Neuland', 'Gut Moor', 'Wilstorf', 'Rönneburg', 'Langenbek',
    'Sinstorf', 'Marmstorf', 'Eißendorf', 'Heimfeld', 'Moorburg', 'Altenwerder', 'Hausbruch',
    'Neugraben-Fischbek', 'Francop', 'Neuenfelde', 'Cranz',
)

CITIES = {
    'hamburg': City(
        key='hamburg', name='Hamburg', state='Hamburg', region='DE-HH',
        bbox=(9.73, 53.39, 10.33, 53.74),
        # 21150-21999 and 22800+ are Niedersachsen / Schleswig-Holstein; 27499 = Neuwerk.
        postcode_ranges=((20000, 21149), (22000, 22799), (27499, 27499)),
        districts=HAMBURG_DISTRICTS,
        toy_bbox=(9.90, 53.54, 9.96, 53.57),           # Altona
    ),
    # M4b test run, 7 Dec 2026: four NRW cities. Postcode ranges are exclusive to the city
    # (checked against neighbours Leverkusen 51xxx, Meerbusch 40667, Neuss 41xxx, Monheim 40789).
    'koeln': City(
        key='koeln', name='Köln', state='Nordrhein-Westfalen', region='DE-NW', wave='m4b',
        bbox=(6.77, 50.83, 7.17, 51.09),
        postcode_ranges=((50667, 50999), (51061, 51149)),
        postcode_sufficient=True, aliases=('Cologne', 'Koeln'),
        toy_bbox=(6.93, 50.93, 6.97, 50.95),           # Altstadt / Neustadt
    ),
    'duesseldorf': City(
        key='duesseldorf', name='Düsseldorf', state='Nordrhein-Westfalen', region='DE-NW', wave='m4b',
        bbox=(6.68, 51.12, 6.95, 51.36),
        postcode_ranges=((40210, 40629),),
        postcode_sufficient=True, aliases=('Dusseldorf', 'Duesseldorf'),
        toy_bbox=(6.77, 51.21, 6.81, 51.24),           # Stadtmitte / Carlstadt
    ),
    'hilden': City(
        key='hilden', name='Hilden', state='Nordrhein-Westfalen', region='DE-NW', wave='m4b',
        bbox=(6.89, 51.14, 6.99, 51.20),
        postcode_ranges=((40721, 40724),),
        postcode_sufficient=True,
        toy_bbox=(6.93, 51.16, 6.96, 51.18),           # Zentrum
    ),
    'langenfeld': City(
        key='langenfeld', name='Langenfeld', state='Nordrhein-Westfalen', region='DE-NW', wave='m4b',
        bbox=(6.90, 51.06, 7.02, 51.14),
        postcode_ranges=((40764, 40764),),
        postcode_sufficient=True, aliases=('Langenfeld (Rheinland)', 'Langenfeld Rheinland'),
        toy_bbox=(6.94, 51.10, 6.97, 51.12),           # Zentrum
    ),
}


def city_for_ags(db, ags: str) -> City:
    """Generic City of a municipality (municipalities table + VG250 polygon): bbox from the polygon, name and spelling
    aliases, AGS. in_city() then assigns by boundary, not by postcode ranges. The 5 hand-configured cities keep their
    CITIES entry for the legacy batch functions; this works for them as well."""
    from lead_scraper import geo
    m = geo.municipality(db, ags)
    if not m:
        raise KeyError(f'AGS {ags} is not in the municipalities table (python -m lead_scraper.geo plan)')
    aliases = tuple(sorted({n for n in (m['name'], re.sub(r'\s*\(.*?\)', '', m['name']).strip(), *geo.name_variants(m['name']))
                            if n} - {m['name']}))
    return City(key=m['slug'], name=m['name'], state=m['state'] or '', bbox=geo.boundaries().bbox(ags),
                postcode_ranges=(), region=geo.ISO_STATE.get(ags[:2], ''), wave=f"w{m['wave']}", aliases=aliases, ags=ags)


def batch_city(batch: str) -> tuple[City, tuple[float, float, float, float]]:
    """City and bbox of a batch tag as written by run(): '<city>' or '<city>-toy'."""
    toy = batch.endswith('-toy')
    city = CITIES[batch.removesuffix('-toy')]
    return city, (city.toy_bbox if toy else city.bbox)


# ---------------------------------------------------------------- 1. Overture extract
def overture_path(city: City, toy: bool = False) -> Path:
    return OVERTURE_DIR / f'{city.key}{"-toy" if toy else ""}.parquet'


def fetch_overture(city: City, toy: bool = False, refresh: bool = False) -> Path:
    """Copy the Overture places inside the bbox to a local Parquet file (cached)."""
    out = overture_path(city, toy)
    if out.exists() and not refresh:
        return out
    import duckdb
    x0, y0, x1, y1 = city.toy_bbox if toy else city.bbox
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix('.tmp.parquet')
    c = duckdb.connect()
    c.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    c.execute(f"""COPY (
        SELECT * EXCLUDE (geometry)
        FROM read_parquet('{S3_PLACES}', hive_partitioning=1)
        WHERE bbox.xmin >= {float(x0)} AND bbox.xmax <= {float(x1)}
          AND bbox.ymin >= {float(y0)} AND bbox.ymax <= {float(y1)}
    ) TO '{tmp}' (FORMAT parquet)""")
    tmp.replace(out)
    return out


def load_records(path: Path) -> list[dict]:
    import duckdb
    c = duckdb.connect()
    cur = c.execute('SELECT * FROM read_parquet(?)', [str(path)])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------- text helpers
_FOLD_CACHE_MAX_LEN = 300          # names / short strings are cached (merge compares millions of name pairs); page texts not


def fold(s: str | None) -> str:
    """Lower-case, NFKC, umlauts transliterated, single spaces."""
    if s is not None and len(s) <= _FOLD_CACHE_MAX_LEN:
        return _fold_cached(s)
    return _fold(s)


@functools.lru_cache(maxsize=400_000)
def _fold_cached(s: str) -> str:
    return _fold(s)


def _fold(s: str | None) -> str:
    s = core.norm(s).lower()
    for a, b in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        s = s.replace(a, b)
    s = unicodedata.normalize('NFKD', s)
    return ''.join(ch for ch in s if not unicodedata.combining(ch))


def _rx(*parts: str) -> re.Pattern:
    return re.compile('|'.join(parts))


# Names are matched after fold(): umlauts are ae/oe/ue, ß is ss.
MGMT_NAME_RX = _rx(  # relevance by name (PLAN 4.2)
    r'(haus|immobilien|weg|miet|grundstuecks|grundbesitz|objekt|liegenschafts|wohnungs|wohnungseigentums|zinshaus)[\s\-]?verwalt',
    r'hausverwalter',
    r'(haus|immobilien|objekt)[\s\-]?bewirtschaftung',
    r'immobilien[\s\-]?management', r'property[\s\-]?management', r'real estate management',
    r'wohnungsbau', r'wohnungsunternehmen', r'wohnungsgesellschaft', r'wohnungswirtschaft',
    r'(wohn\w*|bau|siedlungs)genossenschaft', r'genossenschaft\w*\b.*\bwohn', r'\bbauverein\b',
)
MGMT_TERM_RX = _rx(r'verwalt', r'management', r'bewirtschaftung', r'property', r'wohnungsbau',
                   r'genossenschaft', r'wohnungsunternehmen', r'wohnungsgesellschaft')
RESIDENTIAL_RX = _rx(r'wohn', r'residential', r'hausverwalt', r'\bweg\b', r'miet', r'privat')
BROKER_RX = _rx(r'makler', r'immobilienvermittlung', r'real estate agent',
                # pure brokerage franchises (name alone is clear)
                r'engel\s*&\s*voelkers', r'von poll', r're/?max\b', r'century\s?21', r'dahler',
                r'mcmakler', r'homeday')
METERING_BRAND_RX = re.compile(
    r'\b(ista|techem|brunata|metrona|minol|kalo|kalorimeta|qundis|engelmann|zenner|sontex)\b')
METERING_TERM_RX = _rx(r'messdienst', r'waermemess', r'heizkostenabrechn', r'heizkostenverteil',
                       r'ablesedienst')
CLEANING_RX = _rx(r'reinigung', r'cleaning', r'putzservice', r'putzdienst')
COMMERCIAL_RX = _rx(r'gewerbeimmobilien', r'bueroimmobilien', r'buerof?laechen', r'logistikimmobilien',
                    r'einzelhandelsimmobilien', r'\bretail\b', r'commercial', r'\boffice\b')
CARETAKER_RX = _rx(r'hausmeister', r'hauswart')

TARGET_CATEGORIES = {'property_management', 'housing_cooperative', 'real_estate_agent',
                     'real_estate_service', 'home_developer'}
# Hierarchy: 'real_estate_service' is the parent of every real-estate leaf (also surveying,
# escrow, commercial_real_estate ...), so in the hierarchy only the specific leaves count.
TARGET_HIERARCHY = TARGET_CATEGORIES - {'real_estate_service'}

OWNED_REASONS = {'broker', 'metering_competitor', 'cleaning', 'commercial_only', 'closed'}


# ---------------------------------------------------------------- 2. relevance + city filter
def relevance(rec: dict) -> str | None:
    """'category' | 'name' | None (PLAN 4.2)."""
    tax = rec.get('taxonomy') or {}
    if tax.get('primary') in TARGET_CATEGORIES:
        return 'category'
    if set(tax.get('alternates') or ()) & TARGET_CATEGORIES:
        return 'category'
    if set(tax.get('hierarchy') or ()) & TARGET_HIERARCHY:
        return 'category'
    name = fold((rec.get('names') or {}).get('primary'))
    if name and MGMT_NAME_RX.search(name):
        return 'name'
    return None


def _loc_key(s: str | None) -> str:
    s = fold(s).replace('sankt ', 'st. ')
    return re.sub(r'[^a-z0-9]', '', s)


def first_address(rec: dict) -> dict:
    a = rec.get('addresses') or []
    return a[0] if a and a[0] else {}


def record_ags(rec: dict) -> str | None:
    """Municipality (AGS) of an Overture record: stored `ags`, else coordinates (bbox centre), else address."""
    if rec.get('ags'):
        return rec['ags']
    from lead_scraper import geo
    a = first_address(rec)
    if (a.get('country') or 'DE').upper() != 'DE':
        return None
    bb = rec.get('bbox') or {}
    lat = (bb['ymin'] + bb['ymax']) / 2 if bb.get('ymin') is not None else None
    lon = (bb['xmin'] + bb['xmax']) / 2 if bb.get('xmin') is not None else None
    return geo.assign(lat, lon, a.get('postcode'), a.get('locality'))[0]


def in_city(rec: dict, city: City) -> bool:
    """German address in the city: locality is the city / one of its districts, postcode in range.
    A generic city (city.ags) is decided by boundary instead: the record's `ags` column (Germany extract), else
    point-in-polygon on its bbox centre, else postcode + town name (geo.assign)."""
    a = first_address(rec)
    if city.ags:
        return record_ags(rec) == city.ags
    if (a.get('country') or '').upper() != 'DE':
        return False
    loc = _loc_key(a.get('locality'))
    cname = _loc_key(city.name)
    pc = (a.get('postcode') or '').strip()
    pc_ok = None
    if re.fullmatch(r'\d{5}', pc):
        n = int(pc)
        pc_ok = any(lo <= n <= hi for lo, hi in city.postcode_ranges)
    if pc_ok is False:
        return False
    names = {cname} | {_loc_key(x) for x in city.aliases}
    loc_is_city = bool(loc) and (any(loc.startswith(n) for n in names)
                                 or loc in {_loc_key(d) for d in city.districts})
    if loc_is_city:
        return True
    if pc_ok and city.postcode_sufficient:  # exclusive postcode range, locality may be any district
        return True
    if not loc and pc_ok:  # no locality: trust a valid postcode only with the state code
        return (a.get('region') or '').upper() in {city.region, ''}
    return False


# ---------------------------------------------------------------- websites / domains
SOCIAL_HOSTS = {  # not a company website: website left empty, URL kept in raw_json
    'facebook.com', 'fb.com', 'fb.me', 'instagram.com', 'linkedin.com', 'xing.com', 'twitter.com',
    'x.com', 'youtube.com', 'tiktok.com', 'google.com', 'google.de', 'goo.gl', 'g.page', 'yelp.de',
    'yelp.com', 'immobilienscout24.de', 'is24.de', 'immowelt.de', 'immonet.de', 'kleinanzeigen.de',
    'ebay-kleinanzeigen.de', 'gelbeseiten.de', 'dasoertliche.de', '11880.com', 'meinestadt.de',
    'golocal.de', 'wa.me', 'linktr.ee', 't.me', 'tripadvisor.de', 'tripadvisor.com', 'pinterest.com',
    # directories / generated listing pages (often one subdomain per listing) and city portals
    'placestars.com', 'eatbu.com', 'eze.network', 'cylex.de', 'cylex-branchenbuch.de', 'firmania.de',
    'werkenntdenbesten.de', 'stadtbranchenbuch.com', 'branchenbuch.de', 'yellowmap.de', 'hotfrog.de',
    'hamburg.de', 'berlin.de',
    'koeln.de', 'stadt-koeln.de', 'duesseldorf.de', 'hilden.de', 'langenfeld.de',
}
SHARED_HOSTS = {  # real site, but the registrable domain is shared: never matched in dedup
    'jimdo.com', 'jimdosite.com', 'jimdofree.com', 'wix.com', 'wixsite.com', 'business.site',
    'wordpress.com', 'blogspot.com', 't-online.de', 'gmx.de', 'gmx.net', 'web.de', 'webnode.de',
    'webnode.com', 'site123.me', 'weebly.com', 'strikingly.com', 'squarespace.com', 'beepworld.de',
    'npage.de', 'de.tl', 'carrd.co', 'godaddysites.com', 'webador.de', 'hpage.com', 'tumblr.com',
    'ionos.de', 'one.com', 'mozellosite.com', 'page.link',
}
FREEMAIL = {
    'gmx.de', 'gmx.net', 'gmx.at', 'web.de', 't-online.de', 'gmail.com', 'googlemail.com', 'yahoo.de',
    'yahoo.com', 'hotmail.de', 'hotmail.com', 'outlook.de', 'outlook.com', 'live.de', 'icloud.com',
    'me.com', 'aol.com', 'aol.de', 'freenet.de', 'arcor.de', 'posteo.de', 'mail.de', 'online.de',
    'email.de', 'kabelmail.de', 'vodafone.de', 'versanet.de', 'alice.de', 'hamburg.de',
    'koeln.de', 'stadt-koeln.de', 'duesseldorf.de', 'hilden.de', 'langenfeld.de', '1und1.de',
    'ewetel.net', 'htp-tel.de', 'wtnet.de', 'mailbox.org', 'protonmail.com', 'proton.me', 'msn.com',
}
INSURER_HOSTS = {  # insurer / bank networks: agent and branch sites hang off one shared domain, never one firm
    'allianz.de', 'ergo.de', 'axa.de', 'generali.de', 'huk.de', 'devk.de', 'provinzial.de', 'r-v.de',
    'signal-iduna.de', 'lvm.de', 'debeka.de', 'wuerttembergische.de', 'gothaer.de', 'zurich.de',
    'continentale.de', 'barmenia.de', 'nuernberger.de', 'alte-leipziger.de', 'hdi.de', 'sparkasse.de',
    'vr.de', 'postbank.de',
}
BANK_HOST_RX = re.compile(r'^volksbank')        # volksbank-<ort>.de: local banks of one network
PLATFORMS = SOCIAL_HOSTS | SHARED_HOSTS | INSURER_HOSTS


def is_platform_domain(d: str) -> bool:
    """Registrable domain that never identifies one firm (subdomains share their registrable domain): social / shared
    hosts, insurer and bank networks, and city / county / regional portals (portals.is_city_portal, M3)."""
    return d in PLATFORMS or bool(BANK_HOST_RX.match(d)) or portals.is_city_portal(d)

_tld = None


_REG_CACHE: dict = {}


def registrable(host_or_url: str | None) -> str:
    """Registrable domain of a host / URL. Pure function of the string (bundled PSL), memoised (bounded)."""
    if not isinstance(host_or_url, str):
        return _registrable(host_or_url)
    hit = _REG_CACHE.get(host_or_url)
    if hit is None:
        hit = _registrable(host_or_url)
        if len(_REG_CACHE) >= 262144:
            _REG_CACHE.clear()
        _REG_CACHE[host_or_url] = hit
    return hit


def _registrable(host_or_url: str | None) -> str:
    global _tld
    h = core.domain(host_or_url)
    if not h:
        return ''
    if _tld is None:
        import tldextract
        _tld = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)  # bundled PSL, no network
    ext = _tld(h)
    return (getattr(ext, 'top_domain_under_public_suffix', None) or ext.registered_domain or h).lower()


def normalise_website(url: str | None) -> str | None:
    """scheme://host, lower-case; None for empty or social/portal URLs."""
    u = (url or '').strip()
    if not u:
        return None
    if re.match(r'^(mailto|tel|javascript|data):', u, re.I):
        return None
    if '://' not in u:
        u = 'https://' + u
    try:
        parts = urlsplit(u)
        host = (parts.hostname or '').rstrip('.')
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ('http', 'https') or parts.username or '.' not in host:
        return None
    if registrable(host) in SOCIAL_HOSTS or portals.is_city_portal(host):
        return None
    return f'{scheme}://{host}'


def pick_website(websites) -> str | None:
    for w in websites or ():
        n = normalise_website(w)
        if n:
            return n
    return None


def domain_keys(website: str | None, email: str | None) -> set[str]:
    """Registrable domains usable for dedup (platform hosts and freemail never count)."""
    keys = set()
    if website:
        d = registrable(website)
        if d and not is_platform_domain(d):
            keys.add(d)
    if email and '@' in email:
        d = registrable(email.rsplit('@', 1)[1].strip().lower())
        if d and not is_platform_domain(d) and d not in FREEMAIL:
            keys.add(d)
    return keys


# Germany-wide extract (M2, 10 Dec 2026): ONE download per Overture release, filtered to the target categories and the
# management name words, all columns except geometry (to_lead and raw_json need them), plus the municipality (`ags`)
# of every record by point-in-polygon on the BKG VG250 boundaries (geo.py). Per-municipality discovery is a local
# query on that column; the same file feeds the cross-city domain index (KPI 13).
GERMANY_BBOX = (5.8, 47.2, 15.1, 55.1)
GERMANY_PARQUET = OVERTURE_DIR / f'germany-{RELEASE}.parquet'
# Server-side name prefilter (SQL regex on the folded name); the precise rule is MGMT_NAME_RX, so every
# stem MGMT_NAME_RX can match must appear here.
GERMANY_NAME_SQL = ('verwalt|bewirtschaft|management|wohnungsbau|wohnungsunternehmen|wohnungswirtschaft|'
                    'wohnungsgesellschaft|genossenschaft|bauverein')
AGS_COLUMNS = ('ags', 'ags_method')              # added by fetch_overture_germany, not Overture fields


def _sql_list(items) -> str:
    return '[' + ', '.join("'" + i.replace("'", "''") + "'" for i in sorted(items)) + ']'


def germany_where() -> str:
    cats, hier = _sql_list(TARGET_CATEGORIES), _sql_list(TARGET_HIERARCHY)
    folded = ("replace(replace(replace(replace(lower(names.primary), 'ä', 'ae'), 'ö', 'oe'), "
              "'ü', 'ue'), 'ß', 'ss')")
    x0, y0, x1, y1 = GERMANY_BBOX
    return (f"bbox.xmin >= {float(x0)} AND bbox.xmax <= {float(x1)} AND bbox.ymin >= {float(y0)} AND bbox.ymax <= {float(y1)} "
            f"AND list_extract(addresses, 1).country = 'DE' "
            f"AND (taxonomy.primary IN {cats} OR list_has_any(taxonomy.alternates, {cats}) "
            f"OR list_has_any(taxonomy.hierarchy, {hier}) OR regexp_matches({folded}, '{GERMANY_NAME_SQL}'))")


def estimate_germany(sample: int = 20000) -> dict:
    """Row count of the Germany filter on the release (reads only the filter columns, no copy)."""
    import duckdb
    c = duckdb.connect()
    c.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    n = c.execute(f"SELECT count(*) FROM read_parquet('{S3_PLACES}', hive_partitioning=1) WHERE {germany_where()}").fetchone()[0]
    return {'release': RELEASE, 'rows': n}


def fetch_overture_germany(refresh: bool = False, out: Path | None = None, db=None, boundaries=None,
                           postcodes: Path | None = None) -> Path:
    """Copy target-category / management-name places in Germany to one local Parquet (cached), sorted by `ags`."""
    out = out or GERMANY_PARQUET
    if out.exists() and not refresh:
        return out
    import duckdb
    out.parent.mkdir(parents=True, exist_ok=True)
    raw, tmp = out.with_suffix('.raw.parquet'), out.with_suffix('.tmp.parquet')
    c = duckdb.connect()
    c.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    c.execute(f"""COPY (
        SELECT * EXCLUDE (geometry)
        FROM read_parquet('{S3_PLACES}', hive_partitioning=1)
        WHERE {germany_where()}
    ) TO '{raw}' (FORMAT parquet, COMPRESSION zstd)""")
    try:
        add_ags(raw, tmp, db=db, boundaries=boundaries, postcodes=postcodes)
        tmp.replace(out)
    finally:
        raw.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
    return out


def add_ags(src: Path, dest: Path, db=None, boundaries=None, postcodes: Path | None = None) -> dict:
    """Write `dest` = `src` + columns ags / ags_method (coordinates = bbox centre, as in to_lead; address fallback
    through the postcode table built from the polygon-located rows). Sorted by ags so a query by AGS reads few row groups."""
    import duckdb
    from lead_scraper import geo
    b = boundaries or geo.boundaries()
    c = duckdb.connect()
    recs = c.execute("SELECT id, (bbox.xmin + bbox.xmax) / 2, (bbox.ymin + bbox.ymax) / 2, "
                     "list_extract(addresses, 1).postcode, list_extract(addresses, 1).locality "
                     "FROM read_parquet(?)", [str(src)]).fetchall()
    ags = b.locate_many([r[1] for r in recs], [r[2] for r in recs])
    c.execute('CREATE TABLE m(id VARCHAR, ags VARCHAR, ags_method VARCHAR)')
    c.executemany('INSERT INTO m VALUES (?,?,?)', [(r[0], a, 'polygon') for r, a in zip(recs, ags) if a])
    # postcode table from the polygon-located rows, then the fallback for the rest
    tmp_pc = dest.with_suffix('.pc.parquet')
    c.execute(f"COPY (SELECT s.*, m.ags FROM read_parquet('{src}') s JOIN m USING (id)) TO '{tmp_pc}' (FORMAT parquet)")
    try:
        pc_rep = geo.build_postcode_table(tmp_pc, db, postcodes or geo.POSTCODES)
    finally:
        tmp_pc.unlink(missing_ok=True)
    geo._PC.pop(str(postcodes or geo.POSTCODES), None)
    table = geo.postcode_table(postcodes)
    fallback = 0
    for r, a in zip(recs, ags):
        if not a and (x := geo.assign_by_address(r[3], r[4], b, table)):
            c.execute("INSERT INTO m VALUES (?,?,'address')", (r[0], x))
            fallback += 1
    c.execute(f"COPY (SELECT s.*, m.ags, m.ags_method FROM read_parquet('{src}') s LEFT JOIN m USING (id) "
              f"ORDER BY m.ags, s.id) TO '{dest}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 20000)")
    return {'records': len(recs), 'polygon': sum(1 for a in ags if a), 'address_fallback': fallback,
            'unassigned': sum(1 for a in ags if not a) - fallback, 'postcodes': pc_rep}


def load_records_for_ags(ags: str, path: Path | None = None) -> list[dict]:
    """Records of the Germany extract that lie in municipality `ags` (local query, no network)."""
    import duckdb
    cur = duckdb.connect().execute('SELECT * FROM read_parquet(?) WHERE ags = ?', [str(path or GERMANY_PARQUET), ags])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def germany_domain_index(path: Path | None = None) -> dict[str, list[dict]]:
    """{registrable domain: [{name, city, postcode, street, id}, ...]} from the Germany extract.

    Domains from websites and emails (platform hosts and freemail never count, see domain_keys);
    the first address gives city and postcode. Rows without a usable domain are skipped.
    """
    index: dict[str, list[dict]] = {}
    import duckdb
    cur = duckdb.connect().execute('SELECT id, names, websites, emails, addresses FROM read_parquet(?)',
                                   [str(path or GERMANY_PARQUET)])
    cols = [d[0] for d in cur.description]
    for rec in (dict(zip(cols, r)) for r in cur.fetchall()):
        a = first_address(rec)
        entry = {'name': (rec.get('names') or {}).get('primary'), 'city': a.get('locality'),
                 'postcode': a.get('postcode'), 'street': a.get('freeform'), 'id': rec.get('id')}
        keys = set()
        for site in rec.get('websites') or ():
            keys |= domain_keys(site, None)
        for email in rec.get('emails') or ():
            keys |= domain_keys(None, email)
        for k in keys:
            index.setdefault(k, []).append(entry)
    return index


# ---------------------------------------------------------------- 3. Overture record -> lead
def to_lead(rec: dict, city: City, batch: str) -> dict:
    a = first_address(rec)
    bb = rec.get('bbox') or {}
    lat = (bb['ymin'] + bb['ymax']) / 2 if bb.get('ymin') is not None else None
    lon = (bb['xmin'] + bb['xmax']) / 2 if bb.get('xmin') is not None else None
    tax = rec.get('taxonomy') or {}
    phones = [p for p in (rec.get('phones') or []) if p]
    emails = [e.strip().lower() for e in (rec.get('emails') or []) if e and '@' in e]
    oid = rec['id']
    return {
        'id': core.ident('overture', oid),
        'name': core.norm((rec.get('names') or {}).get('primary')),
        'street': core.norm(a.get('freeform')) or None,
        'postcode': (a.get('postcode') or '').strip() or None,
        'city': city.name,
        'state': city.state,
        'website': pick_website(rec.get('websites')),
        'main_phone': next((v for p in phones if (v := core.clean_phone_value(p, a.get('postcode')))), None),
        'general_email': emails[0] if emails else None,
        'lat': lat, 'lon': lon,
        'category': tax.get('primary') or rec.get('basic_category'),
        'source': 'overture',
        'source_ids': core.jdump([{'source': 'overture', 'id': oid, 'release': RELEASE}]),
        'raw_json': json.dumps({k: v for k, v in rec.items() if k not in AGS_COLUMNS}, ensure_ascii=False,
                               default=str, sort_keys=True),
        'wave': city.wave, 'batch': batch,
    }


LEAD_COLS = ('id', 'name', 'street', 'postcode', 'city', 'state', 'website', 'main_phone', 'general_email',
             'lat', 'lon', 'category', 'source', 'source_ids', 'raw_json', 'wave', 'batch')


REFRESH_TEXT = ('name', 'street', 'postcode', 'city', 'state', 'category', 'raw_json', 'wave')   # refreshed while not researched
REFRESH_NUM = ('lat', 'lon')
FILL_ONLY = ('website', 'main_phone', 'general_email', 'source')      # only ever filled when empty (all leads)


def _upsert_sql() -> str:
    """Stage 1 re-run never loses data (M4 follow-up, 10 Dec 2026), for every source and every lead:
    an empty new value never overwrites a filled one; website / main_phone / general_email (and source) are only
    filled when empty; name, address, category, lat / lon (and the Overture raw record) are refreshed only while the
    lead is not researched, and only with a non-empty value; the batch never changes once set; source_ids are
    merged in Python (see upsert_leads), never replaced."""
    fresh = "(leads.research_status IS NULL OR leads.research_status = 'not_started')"
    empty = lambda c: f"(leads.{c} IS NULL OR TRIM(leads.{c}) = '')"
    new_text = lambda c: f"NULLIF(TRIM(excluded.{c}), '')"
    sets = []
    for c in REFRESH_TEXT:
        sets.append(f"{c} = CASE WHEN {fresh} AND {new_text(c)} IS NOT NULL THEN excluded.{c} "
                    f"WHEN {empty(c)} THEN COALESCE({new_text(c)}, leads.{c}) ELSE leads.{c} END")
    for c in REFRESH_NUM:
        sets.append(f"{c} = CASE WHEN {fresh} AND excluded.{c} IS NOT NULL THEN excluded.{c} "
                    f"ELSE COALESCE(leads.{c}, excluded.{c}) END")
    for c in FILL_ONLY:
        sets.append(f"{c} = CASE WHEN {empty(c)} THEN COALESCE({new_text(c)}, leads.{c}) ELSE leads.{c} END")
    sets.append(f"batch = CASE WHEN {empty('batch')} THEN COALESCE({new_text('batch')}, leads.batch) ELSE leads.batch END")
    sets += ['source_ids = excluded.source_ids', 'updated_at = excluded.updated_at']
    cols = LEAD_COLS + ('updated_at',)
    return (f'INSERT INTO leads ({", ".join(cols)}) VALUES ({", ".join("?" * len(cols))}) '
            f'ON CONFLICT(id) DO UPDATE SET {", ".join(sets)}')


def upsert_leads(db, leads: list[dict]) -> tuple[int, int]:
    """Insert new leads, or refresh the base fields of existing ones by the never-lose-data rules of _upsert_sql.
    Never touches research fields. Returns (inserted, updated)."""
    leads = list(leads)
    if not leads:
        return 0, 0
    sources = sorted({l['source'] for l in leads})
    existing = {r['id'] for r in core.rows(
        db, f'SELECT id FROM leads WHERE source IN ({",".join("?" * len(sources))})', sources)}
    ts = core.now()
    for l in leads:                                     # choke point of every discovery source (Overture, OSM, directories, search)
        l['main_phone'] = core.clean_phone_value(l.get('main_phone'), l.get('postcode'))
    ids = [l['id'] for l in leads]
    old = {r['id']: r['source_ids'] for i in range(0, len(ids), 500) for r in core.rows(
        db, f"SELECT id, source_ids FROM leads WHERE id IN ({','.join('?' * len(ids[i:i + 500]))})", ids[i:i + 500])}
    for l in leads:                                     # source_ids: union, old entries first
        if l['id'] in old:
            try:
                have = json.loads(old[l['id']] or '[]')
                new = json.loads(l.get('source_ids') or '[]')
                l['source_ids'] = core.jdump(have + [x for x in new if x not in have])
            except ValueError:
                l['source_ids'] = old[l['id']] or l.get('source_ids')
    db.executemany(_upsert_sql(), [tuple(l.get(c) for c in LEAD_COLS) + (ts,) for l in leads])
    db.commit()
    ins = sum(1 for l in leads if l['id'] not in existing)
    return ins, len(leads) - ins


# ---------------------------------------------------------------- 5. exclusion keyword rule
def classify(name: str | None, category: str | None = None, operating_status: str | None = None) -> tuple[str | None, bool]:
    """(exclusion reason or None, caretaker flag). Conservative: only when the name is clear."""
    n = fold(name)
    caretaker = bool(CARETAKER_RX.search(n))
    mgmt = bool(MGMT_TERM_RX.search(n))
    if operating_status and operating_status != 'open':
        return 'closed', caretaker
    if METERING_TERM_RX.search(n) or (METERING_BRAND_RX.search(n) and not mgmt):
        return 'metering_competitor', caretaker
    if CLEANING_RX.search(n) and not mgmt and not caretaker:
        return 'cleaning', caretaker
    if COMMERCIAL_RX.search(n) and not RESIDENTIAL_RX.search(n) and not mgmt:
        return 'commercial_only', caretaker
    return None, caretaker


def is_broker_name(name: str | None) -> bool:
    """Broker by name (Makler, brokerage brand) and no management word. Brokers are kept and
    flagged, always tier C (PLAN 4.3, 7 Dec 2026); they used to be excluded."""
    n = fold(name)
    return bool(BROKER_RX.search(n)) and not MGMT_TERM_RX.search(n)


def _operating_status(row: dict) -> str | None:
    try:
        return json.loads(row.get('raw_json') or '{}').get('operating_status')
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------- 4. dedup
LEGAL_TOKENS = {'gmbh', 'mbh', 'co', 'kg', 'ag', 'ug', 'eg', 'ek', 'e', 'k', 'v', 'ev', 'ohg', 'gbr', 'kgaa',
                'se', 'partg', 'mbb', 'haftungsbeschraenkt', 'inh', 'inhaber', 'und', 'gesellschaft', 'ges'}
GENERIC_TOKENS = LEGAL_TOKENS | {
    'hausverwaltung', 'hausverwaltungen', 'immobilien', 'immobilienverwaltung', 'verwaltung', 'verwaltungs',
    'verwaltungsgesellschaft', 'hamburg', 'hamburger', 'management',
    # M4b cities (7 Dec 2026), folded
    'koeln', 'koelner', 'cologne', 'duesseldorf', 'duesseldorfer', 'hilden', 'hildener', 'langenfeld',
    'langenfelder', 'rheinland', 'rheinische', 'nrw', 'westfalen', 'property', 'service', 'services',
    'the', 'der', 'die', 'das', 'fuer', 'von', 'real', 'estate', 'weg', 'makler', 'immobilienmakler',
    'gruppe', 'group', 'holding', 'consulting', 'partner', 'wohnungsbau', 'wohnungsbaugesellschaft',
    'wohnungsbaugenossenschaft', 'baugenossenschaft', 'genossenschaft', 'grundstuecksverwaltung',
    'mietverwaltung', 'objektverwaltung', 'haus', 'grund', 'invest', 'immo', 'home', 'homes', 'wohnen',
    'facility', 'projekt', 'projektentwicklung', 'bau', 'nord', 'sued', 'ost', 'west', 'deutschland',
}


# Representative choice: a secondary source never displaces an Overture row of the same firm, so
# research already done on the Overture lead stays on the kept row (PLAN 4.2 Sources).
SOURCE_RANK = {'osm': 0, 'directory': 0, 'search': 0}   # default 1 (overture and anything unlisted)


def name_key(name: str | None) -> str:
    toks = re.sub(r'[^a-z0-9]+', ' ', fold(name)).split()
    return ' '.join(t for t in toks if t not in LEGAL_TOKENS)


def name_stem(name: str | None) -> str | None:
    for t in re.sub(r'[^a-z0-9]+', ' ', fold(name)).split():
        if t not in GENERIC_TOKENS and len(t) >= 4 and not t.isdigit():
            return t
    return None


def completeness(r: dict) -> int:
    return sum(bool(r.get(k)) for k in ('website', 'main_phone', 'general_email', 'street', 'postcode')) \
        + (1 if r.get('category') in TARGET_CATEGORIES else 0)


@dataclass
class DedupResult:
    cluster: dict[str, str]                       # id -> representative id
    blocked: list[dict] = field(default_factory=list)   # phone/name matches split by different domains
    group_review: list[dict] = field(default_factory=list)


def _dedup_domain_keys(r: dict):
    return domain_keys(r.get('website'), r.get('general_email'))


def _dedup_phone_keys(r: dict):
    return [core.phone_key(r.get('main_phone'))]


def _dedup_name_keys(r: dict):
    return [f'{name_key(r["name"])}|{r["postcode"]}'] if r.get('postcode') and name_key(r['name']) else []


def dedup_candidates(mine: list[dict], others: list[dict]) -> list[dict]:
    """The members of `others` that can influence dedup(mine + others) as far as the clusters of `mine` go, in the
    original order of `others`.

    Completeness proof. dedup() only ever unions two rows that are members of one groups_by() group, i.e. rows that
    share a key from _dedup_domain_keys, _dedup_phone_keys or _dedup_name_keys (the three keyf of the three link()
    passes; nothing else unions). So every cluster, and every doms / owns set a guard reads, lives inside one connected
    component of the "shares a key" graph. The result for a component depends only on its own members: groups_by
    keeps the sorted-id order inside each group and between groups, link() reads and unions only the members' roots, and
    the rep is a max over the component. Hence dedup(mine + candidates) gives the same clusters, for every row of
    `mine`, as dedup(mine + others) when `candidates` contains every row of `others` that lies in a component
    that contains a row of `mine`. That set is computed here as the transitive closure over shared keys (a chain
    mine -- other A -- other B is followed), so no possible link is dropped. Components without a row of `mine` are
    irrelevant to the callers (they only read clusters that hold a row of `mine`)."""
    keyf = (_dedup_domain_keys, _dedup_phone_keys, _dedup_name_keys)

    def keys(r):
        return [(n, k) for n, f in enumerate(keyf) for k in f(r) if k]

    index: dict = {}                              # key -> positions of `others` carrying it
    okeys = []
    for pos, r in enumerate(others):
        ks = keys(r)
        okeys.append(ks)
        for k in ks:
            index.setdefault(k, []).append(pos)
    seen_keys: set = set()
    take: set[int] = set()
    todo = [k for r in mine for k in keys(r)]
    while todo:
        k = todo.pop()
        if k in seen_keys:
            continue
        seen_keys.add(k)
        for pos in index.get(k, ()):
            if pos not in take:
                take.add(pos)
                todo.extend(okeys[pos])
    return [others[pos] for pos in sorted(take)]


def dedup(rows: list[dict], own_reason: dict[str, str | None] | None = None) -> DedupResult:
    """Cluster rows by registrable domain -> phone key -> name key + postcode (PLAN 4.3.1).

    Phone and name matches are not applied when both sides already carry different non-platform
    domains (likely group vs subsidiary); those pairs are returned in `blocked`. A shared domain key
    (website or e-mail domain) does not join two leads that have different non-empty OWN websites
    (different registrable domains): doubtful, returned in `blocked` with match 'domain' (the caller
    records them as possible duplicates and never merges or excludes them).
    """
    own_reason = own_reason or {}
    by_id = {r['id']: r for r in rows}
    ids = sorted(by_id)
    parent = {i: i for i in ids}
    doms = {i: domain_keys(by_id[i].get('website'), by_id[i].get('general_email')) for i in ids}
    owns = {i: domain_keys(by_id[i].get('website'), None) for i in ids}          # own website domains only

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            ra, rb = sorted((ra, rb))
            parent[rb] = ra
            doms[ra] |= doms[rb]
            owns[ra] |= owns[rb]

    res = DedupResult(cluster={})

    def link(groups: dict, why: str, guard: bool):
        for members in groups.values():
            for other in members[1:]:
                a, b = find(members[0]), find(other)
                if a == b:
                    continue
                # doubtful (10 Dec 2026): a shared key (e.g. an e-mail domain) never joins leads whose own websites differ
                if (guard and doms[a] and doms[b] and not (doms[a] & doms[b])) or \
                        (why == 'domain' and owns[a] and owns[b] and not (owns[a] & owns[b])):
                    res.blocked.append({'match': why, 'ids': [members[0], other],
                                        'names': [by_id[members[0]]['name'], by_id[other]['name']],
                                        'domains': [sorted(doms[a]), sorted(doms[b])]})
                    continue
                union(a, b)

    def groups_by(keyf):
        g: dict[str, list[str]] = {}
        for i in ids:
            for k in keyf(by_id[i]):
                if k:
                    g.setdefault(k, []).append(i)
        return {k: v for k, v in g.items() if len(v) > 1}

    link(groups_by(_dedup_domain_keys), 'domain', guard=False)
    link(groups_by(_dedup_phone_keys), 'phone', guard=True)
    link(groups_by(_dedup_name_keys), 'name_postcode', guard=True)

    clusters: dict[str, list[str]] = {}
    for i in ids:
        clusters.setdefault(find(i), []).append(i)

    def rank(i):
        r = by_id[i]
        conf = 0.0
        try:
            conf = float(json.loads(r.get('raw_json') or '{}').get('confidence') or 0)
        except (ValueError, TypeError, AttributeError):
            pass
        # a researched row always stays the representative (its facts and scores hang on its id)
        return (own_reason.get(i) is None, not CARETAKER_RX.search(fold(r['name'])),
                (r.get('research_status') or 'not_started') != 'not_started',
                SOURCE_RANK.get(r.get('source'), 1), completeness(r), conf)

    for members in clusters.values():
        rep = max(members, key=rank)        # members are id-sorted, so ties go to the smallest id
        for m in members:
            res.cluster[m] = rep

    # Group vs subsidiary review: same name stem, different domains, different clusters.
    stems: dict[str, dict[str, str]] = {}
    for rep in {res.cluster[i] for i in ids}:
        s = name_stem(by_id[rep]['name'])
        if s and doms[find(rep)]:
            stems.setdefault(s, {})[rep] = by_id[rep]['name']
    for s, reps in sorted(stems.items()):
        dsets = {frozenset(doms[find(r)]) for r in reps}
        if len(reps) > 1 and len(dsets) > 1:
            res.group_review.append({'stem': s, 'leads': [{'id': r, 'name': n, 'domains': sorted(doms[find(r)])}
                                                          for r, n in sorted(reps.items())]})
    return res


OFFICE_PREFIX = 'office of '          # excluded = 'office of <main lead id>' (cf. 'duplicate of <id>')
OFFICE_PASS = 'office_match'


def _batch_rank(db) -> dict[str, int]:
    """Batch order = order of first insertion (rowid); the earliest batch owns the main lead."""
    # a re-homed main lead keeps its old (early) rowid but now carries a later batch: it must not
    # pull that batch forward, so it only counts for its batch when the batch has no other lead.
    homed = (f"SELECT DISTINCT lead_id FROM facts WHERE pass='{OFFICE_PASS}' "
             "AND json_extract(value_json, '$.rehomed_to_lead') IS NOT NULL")
    order = core.rows(db, f'SELECT batch, MIN(rowid) AS m FROM leads WHERE batch IS NOT NULL AND id NOT IN ({homed}) '
                          'GROUP BY batch ORDER BY m')
    rank = {r['batch']: n for n, r in enumerate(order)}
    for r in core.rows(db, 'SELECT DISTINCT batch FROM leads WHERE batch IS NOT NULL ORDER BY batch'):
        rank.setdefault(r['batch'], len(rank))
    return rank


_PLZ_CITY = re.compile(r'\b(\d{5})\s+([A-ZÄÖÜ][\wäöüÄÖÜß.\-]*(?:\s+[a-zäöüß(][\wäöüÄÖÜß.\-()]*)*)')


def impressum_hq(db, lead_id: str, city: 'City') -> dict | None:
    """The firm's own legal address on its cached Impressum page, if it lies in `city`.

    Code only: first '<PLZ> <Ort>' on the Impressum page (the provider address comes first), accepted when
    the postcode is in the city's ranges and the place name is the city, an alias or a district (or the
    ranges are postcode_sufficient). Returns {url, quote, postcode, city} or None.
    """
    for pg in core.rows(db, "SELECT url, blocks_json FROM pages WHERE lead_id=? AND kind='impressum' "
                            'ORDER BY fetched_at, url', (lead_id,)):
        try:
            blocks = json.loads(pg['blocks_json'] or '[]')
        except ValueError:
            continue
        for b in blocks:
            text = b.get('text') or ''
            m = _PLZ_CITY.search(text)
            if not m:
                continue
            plz, place = int(m.group(1)), m.group(2)
            if not any(lo <= plz <= hi for lo, hi in city.postcode_ranges):
                return None                              # first address is elsewhere: head office elsewhere
            loc = _loc_key(place)
            names = {_loc_key(city.name)} | {_loc_key(x) for x in city.aliases}
            if city.postcode_sufficient or any(loc.startswith(n) for n in names) or \
                    loc in {_loc_key(x) for x in city.districts}:
                return {'url': pg['url'], 'postcode': m.group(1), 'city': city.name,
                        'quote': core.norm(text[max(0, m.start() - 80):m.end() + 40])}
            return None
    return None


def _match_keys(r: dict) -> list[str]:
    """Cross-batch match keys: registrable domain of the website (not e-mail), main phone."""
    keys = [f'd:{d}' for d in domain_keys(r.get('website'), None)]
    p = core.phone_key(r.get('main_phone'))
    return keys + ([f'p:{p}'] if p else [])


def _fetch_main_impressum(db, main: dict, twin: dict, fetcher=None) -> dict:
    """Code-only: fetch the main lead's Impressum (robots.txt respected, crawler cache) if none is cached.

    Tries the main lead's website, then the twin's when it differs. Network errors only get reported.
    """
    rec = {'fetch_impressum': main['id'], 'fetched': False, 'url': None}
    if core.rows(db, "SELECT 1 FROM pages WHERE lead_id=? AND kind='impressum' LIMIT 1", (main['id'],)):
        rec['cached'] = True
        return rec
    from . import crawl
    sites = [w for w in dict.fromkeys((main.get('website'), twin.get('website'))) if w]
    for site in sites:
        try:
            got = crawl.fetch_impressum(db, {'id': main['id'], 'website': site}, fetcher=fetcher)
        except Exception as e:                           # network trouble must not break cleanup
            rec['error'] = f'{type(e).__name__}: {e}'
            continue
        if got:
            rec.update(fetched=True, url=got)
            break
    return rec


def _rehome_evidence(db, main: dict, batch: str) -> dict | None:
    key = batch.removesuffix('-toy')
    if key not in CITIES:
        return None
    return impressum_hq(db, main['id'], CITIES[key])


def _rehome(db, main: dict, r: dict, hq: dict, kind: str, ts: str) -> dict:
    """The main lead's own Impressum puts the head office in the new city: move the main lead there.

    The main lead keeps its id (facts, contacts, pages, scores stay), takes batch/city/street/postcode/state/
    coordinates of the new-city lead, keeps sample/wave. Its old location becomes a KPI 13 office fact
    (pass office_match), the new-city lead is excluded as its office.
    """
    src = main.get('source') or 'Overture'
    publisher = {'overture': 'Overture Maps Foundation', 'osm': 'OpenStreetMap',
                 'google_places': 'Google Places'}.get(src, src)
    old = {'city': main.get('city'), 'postcode': main.get('postcode'), 'batch': main.get('batch')}
    listing = ', '.join(x for x in (main['name'], main.get('street'), ' '.join(
        x for x in (main.get('postcode'), main.get('city')) if x)) if x)
    value = {'city': old['city'], 'postcode': old['postcode'], 'source_type': 'registry',
             'publisher': publisher, 'match': kind, 'rehomed_from_batch': old['batch'],
             'rehomed_to_lead': r['id'], 'hq_evidence': {'url': hq['url'], 'quote': hq['quote']}}
    quote = f'{listing} (listed in {old["city"]}; head office per Impressum is {hq["city"]})'
    db.execute("INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,"
               "evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (core.ident(main['id'], OFFICE_PASS, 13, 'rehomed'), main['id'], 13, core.jdump(value), 'found', None,
                main.get('website') or f'{src}:{main["id"]}', None, quote,
                RELEASE if src == 'overture' else None, 0,
                f'former listing of the main lead; Impressum puts the head office in {hq["city"]}', OFFICE_PASS, ts))
    db.execute('UPDATE leads SET batch=?, city=?, street=?, postcode=?, state=?, lat=?, lon=?, cluster_id=id, '
               'updated_at=? WHERE id=?',
               (r['batch'], r['city'], r.get('street'), r.get('postcode'), r.get('state'), r.get('lat'),
                r.get('lon'), ts, main['id']))
    db.execute('UPDATE leads SET excluded=?, cluster_id=?, updated_at=? WHERE id=?',
               (OFFICE_PREFIX + main['id'], main['id'], ts, r['id']))
    return {'rehomed': main['id'], 'office': r['id'], 'main': main['id'], 'city': r['city'],
            'from_city': old['city'], 'to_city': r['city'], 'match': kind,
            'evidence': {'quote': hq['quote'], 'url': hq['url']}}


def _reassert_rehomed(db, mine: list[dict]) -> set[str]:
    """Rerun: keep earlier re-homes. The re-homed main stays main, its new-city twin stays its office."""
    kept: set[str] = set()
    ids = {r['id']: r for r in mine}
    for f in core.rows(db, "SELECT lead_id, value_json FROM facts WHERE pass=? AND kpi=13", (OFFICE_PASS,)):
        twin = json.loads(f['value_json']).get('rehomed_to_lead')
        main = ids.get(f['lead_id'])
        if not twin or not main or twin not in ids:
            continue
        db.execute("UPDATE leads SET cluster_id=id, excluded=NULL WHERE id=? AND (excluded IS NULL "
                   "OR excluded LIKE 'duplicate of %')", (main['id'],))
        db.execute('UPDATE leads SET excluded=?, cluster_id=? WHERE id=? AND exclusion_evidence IS NULL',
                   (OFFICE_PREFIX + main['id'], main['id'], twin))
        kept |= {main['id'], twin}
    return kept


def apply_cross_city(db, batch: str, fetch_impressum: bool = False, fetcher=None, only_ids=None) -> list[dict]:
    """Same firm in an earlier batch (domain or main phone) = office, not a new lead (M4b cross-city rule).

    The candidate gets excluded = 'office of <main lead id>' and cluster_id = main lead id; the main
    lead (earliest batch, not excluded) gets a KPI 13 fact for the candidate's city (pass office_match,
    0 Fit points, cited with the source record). Researched candidates are left alone. Re-runnable:
    the batch's earlier office decisions are recomputed from scratch.
    """
    rank = _batch_rank(db)
    if batch not in rank:
        return []
    # undo this batch's previous office decisions (its leads are recomputed below); with only_ids (directory import)
    # nothing existing is undone or recomputed, only the listed new rows are looked at
    if only_ids is None:
        db.execute(f"DELETE FROM facts WHERE pass=? AND json_extract(value_json, '$.office_lead_id') IN "
                   f"(SELECT id FROM leads WHERE batch=?)", (OFFICE_PASS, batch))
    mine = core.rows(db, 'SELECT * FROM leads WHERE batch = ?', (batch,))
    kept = _reassert_rehomed(db, mine) if only_ids is None else set()
    for r in mine:
        if r['id'] in kept or only_ids is not None:
            continue
        if (r.get('excluded') or '').startswith(OFFICE_PREFIX) and not r.get('exclusion_evidence'):
            db.execute('UPDATE leads SET excluded=NULL, cluster_id=id WHERE id=?', (r['id'],))
            r['excluded'] = None
    # light columns for the key index; a matched main lead is loaded in full (_main_full) when it is used
    earlier = [r for r in core.rows(db, 'SELECT id, batch, cluster_id, website, main_phone FROM leads '
                                        'WHERE batch != ? AND excluded IS NULL ORDER BY rowid', (batch,))
               if rank.get(r['batch'], 1e9) < rank[batch]]
    _full: dict[str, dict] = {}

    def _main_full(light: dict) -> dict:
        if light['id'] not in _full:
            _full[light['id']] = core.rows(db, 'SELECT * FROM leads WHERE id=?', (light['id'],))[0]
        return _full[light['id']]

    index: dict[str, dict] = {}
    for r in earlier:                                  # rowid order: first (earliest batch) wins
        if r['cluster_id'] not in (None, r['id']):
            continue
        for k in _match_keys(r):
            index.setdefault(k, r)
    out, ts, tried, phone_only = [], core.now(), set(), []
    for r in mine:
        if r['id'] in kept or r['excluded'] is not None or (r.get('research_status') or 'not_started') != 'not_started':
            continue
        if only_ids is not None and r['id'] not in only_ids:
            continue
        if r.get('cluster_id') not in (None, r['id']):
            continue                                   # same-batch duplicate: its representative decides
        main, via = None, None
        for k in _match_keys(r):
            if k in index:
                main, via = _main_full(index[k]), k
                break
        if not main or not r.get('city') or core.norm(r['city']).casefold() == core.norm(main.get('city')).casefold():
            continue
        kind = 'Domain' if via.startswith('d:') else 'Telefon'
        if kind == 'Telefon':
            from lead_scraper import merge
            if not merge.name_match(r['name'], main['name']):    # phone alone never makes an office: review list
                phone_only.append((r, main))
                continue
        if fetch_impressum and main['id'] not in tried:
            tried.add(main['id'])
            out.append(_fetch_main_impressum(db, main, r, fetcher))
        hq = _rehome_evidence(db, main, batch)
        if hq:
            out.append(_rehome(db, main, r, hq, kind, ts))
            continue
        src = r.get('source') or 'Overture'
        publisher = {'overture': 'Overture Maps Foundation', 'osm': 'OpenStreetMap',
                     'google_places': 'Google Places'}.get(src, src)
        site = r.get('website')
        listing = ', '.join(x for x in (r['name'], r.get('street'), ' '.join(
            x for x in (r.get('postcode'), r.get('city')) if x)) if x)
        value = {'city': r['city'], 'postcode': r.get('postcode'), 'source_type': 'registry', 'publisher': publisher,
                 'office_lead_id': r['id'], 'match': kind, 'match_key': via[2:]}
        quote = f'{listing} ({r["name"]} listed in {r["city"]}, same {kind} {via[2:]})'
        db.execute("INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,"
                   "evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (core.ident(main['id'], OFFICE_PASS, 13, r['id']), main['id'], 13, core.jdump(value), 'found',
                    None, site or f'{src}:{r["id"]}', None, quote, RELEASE if src == 'overture' else None, 0,
                    f'office found by {kind} match with a lead of batch {r["batch"]} ({r["id"]})', OFFICE_PASS, ts))
        db.execute('UPDATE leads SET excluded=?, cluster_id=?, updated_at=? WHERE id=?',
                   (OFFICE_PREFIX + main['id'], main['id'], ts, r['id']))
        out.append({'office': r['id'], 'main': main['id'], 'city': r['city'], 'match': kind})
    if phone_only:
        from lead_scraper import merge
        merge.add_review(db, [{'ids': [r['id'], m['id']], 'reason': 'possible duplicate: same main phone, different name (other city)',
                               'stem': core.phone_key(r.get('main_phone'))} for r, m in phone_only],
                         {x['id']: x for pair in phone_only for x in pair})
    db.commit()
    return out


def apply_cleanup(db, batch: str, fetch_impressum: bool = False, fetcher=None, only_ids=None) -> dict:
    """Run exclusion + dedup over every lead in the batch and write cluster_id / excluded / caretaker_check.

    only_ids: when given (directory import), only these (new) rows are written: they may become duplicates of
    existing leads or of each other, existing leads are never touched, researched ones least of all. A new row
    never displaces an existing active lead as representative of a cluster.

    Only exclusion values this module owns (reason codes above, 'duplicate of ...', NULL) are
    overwritten; reasons set by later stages (website check, other modules) are left alone.
    """
    rows = core.rows(db, 'SELECT * FROM leads WHERE batch = ?', (batch,))
    own, care = {}, {}
    for r in rows:
        own[r['id']], care[r['id']] = classify(r['name'], r.get('category'), _operating_status(r))
    res = dedup(rows, own)
    updates = []
    only = None if only_ids is None else set(only_ids)
    members: dict[str, list[dict]] = {}
    for r in rows:
        members.setdefault(res.cluster[r['id']], []).append(r)
    for r in rows:
        i = r['id']
        if only is not None and i not in only:
            continue
        rep = res.cluster[i]
        if only is not None and rep in only:
            old = sorted((m for m in members[rep] if m['id'] not in only and m.get('excluded') is None),
                         key=lambda m: ((m.get('research_status') or 'not_started') == 'not_started', m['id']))
            rep = old[0]['id'] if old else rep
        new_excl = own[i] if rep == i else f'duplicate of {rep}'
        cur = r.get('excluded')
        owned = cur is None or cur in OWNED_REASONS or cur.startswith(('duplicate of ', OFFICE_PREFIX))
        excl = new_excl if owned and not r.get('exclusion_evidence') else cur
        cc = r.get('caretaker_check')
        if care[i] and cc is None:
            cc = 'flag'
        elif not care[i] and cc == 'flag':
            cc = None
        brk = r.get('broker')
        if is_broker_name(r['name']):
            brk = brk or 'name'
        elif brk == 'name':
            brk = None
        # the name flag is a candidate only (21 Dec 2026): never `proven` here, broker.classify_state decides
        bst = (r.get('broker_state') or 'suspect') if brk else None
        updates.append((rep, excl, cc, brk, bst, core.now(), i))
    db.executemany('UPDATE leads SET cluster_id=?, excluded=?, caretaker_check=?, broker=?, broker_state=?, updated_at=? WHERE id=?',
                   updates)
    db.commit()
    from lead_scraper import merge
    for b in res.blocked:                    # doubtful: same domain key, different own websites -> call-note line, no merge
        if b['match'] == 'domain' and (only is None or set(b['ids']) & only):
            merge.record_possible(db, b['ids'][0], b['ids'][1], 'discovery:domain', ' | '.join(sum(b['domains'], [])), commit=False)
    db.commit()
    offices = apply_cross_city(db, batch, fetch_impressum=fetch_impressum, fetcher=fetcher, only_ids=only)
    merge.match_existing(db, batch, only_ids=only)          # merge point 1 (PLAN 6e): same-city twins of leads in other batches
    fetched = [o for o in offices if 'fetch_impressum' in o]
    offices = [o for o in offices if 'fetch_impressum' not in o]
    rehomed = [{'lead_id': o['rehomed'], 'from_city': o['from_city'], 'to_city': o['to_city'],
                'evidence': o['evidence']} for o in offices if o.get('rehomed')]
    return {'offices': [o for o in offices if not o.get('rehomed')], 'rehomed': rehomed, 'impressum_fetch': fetched, 'blocked': res.blocked, 'group_review': res.group_review,
            'clusters': len(set(res.cluster.values())),
            'multi_clusters': sum(1 for c in set(res.cluster.values())
                                  if sum(1 for v in res.cluster.values() if v == c) > 1)}


# ---------------------------------------------------------------- 7. hand-check sample
def sample_for_review(db, n: int = 50, seed: int = 1, batch: str | None = None) -> list[dict]:
    """n random kept + n random excluded rows (keyword exclusions first, topped up with duplicates)."""
    where, args = ('WHERE batch = ?', (batch,)) if batch else ('', ())
    rows = core.rows(db, f'SELECT id, name, category, excluded, caretaker_check, website, main_phone, '
                         f'general_email, street, postcode, cluster_id FROM leads {where} ORDER BY id', args)
    rnd = random.Random(seed)
    kept = [r for r in rows if r['excluded'] is None]
    rule = [r for r in rows if r['excluded'] and not r['excluded'].startswith(('duplicate of ', OFFICE_PREFIX))]
    dups = [r for r in rows if r['excluded'] and r['excluded'].startswith(('duplicate of ', OFFICE_PREFIX))]
    pick = lambda pool, k: rnd.sample(pool, min(k, len(pool)))
    exc = pick(rule, n)
    exc += pick(dups, n - len(exc))
    out = [{'sample': 'kept', **r} for r in pick(kept, n)] + [{'sample': 'excluded', **r} for r in exc]
    for r in out:
        r['hand_label'] = ''
    return out


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as f:
        if not rows:
            return
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- 6. pipeline + CLI
def load_source(db, leads: list[dict], batch: str, source: str, fetch_impressum: bool = False) -> dict:
    """Upsert one source's leads into a batch, drop that source's stale rows, rerun clean-up.

    Shared by every Stage 1 source (Overture here, OpenStreetMap in osm.py), so all of them go
    through the same exclusion rule and the batch-wide dedup (PLAN 4.3). Stale = a row of this
    source and batch that no longer passes the filter and was never researched, so `leads` must
    be the source's complete result for the batch.
    """
    assert all(l['source'] == source and l['batch'] == batch for l in leads)
    inserted, updated = upsert_leads(db, leads) if leads else (0, 0)
    keep_ids = {l['id'] for l in leads}
    stale = [r['id'] for r in core.rows(db, "SELECT id FROM leads WHERE batch=? AND source=? "
                                            "AND research_status='not_started'", (batch, source))
             if r['id'] not in keep_ids]
    db.executemany('DELETE FROM leads WHERE id=?', [(i,) for i in stale])
    db.commit()
    return {'inserted': inserted, 'updated': updated, 'stale': stale, 'clean': apply_cleanup(db, batch, fetch_impressum=fetch_impressum)}


def process(db, records: list[dict], city: City, batch: str, fetch_impressum: bool = False) -> dict:
    """Filter, upsert, clean up. No network unless fetch_impressum (cross-city main leads only)."""
    rel_counts = {'category': 0, 'name': 0}
    leads, not_city_localities = [], {}
    for rec in records:
        why = relevance(rec)
        if not why:
            continue
        rel_counts[why] += 1
        if not in_city(rec, city):
            loc = first_address(rec).get('locality') or '(none)'
            not_city_localities[loc] = not_city_localities.get(loc, 0) + 1
            continue
        lead = to_lead(rec, city, batch)
        if lead['name']:
            leads.append(lead)
    loaded = load_source(db, leads, batch, 'overture', fetch_impressum=fetch_impressum)
    inserted, updated, stale, clean = loaded['inserted'], loaded['updated'], loaded['stale'], loaded['clean']

    rows = core.rows(db, 'SELECT * FROM leads WHERE batch=?', (batch,))
    kept = [r for r in rows if r['excluded'] is None]
    by_reason: dict[str, int] = {}
    for r in rows:
        if r['excluded'] and not r['excluded'].startswith('duplicate of '):
            by_reason[r['excluded']] = by_reason.get(r['excluded'], 0) + 1
    share = lambda k: round(sum(1 for r in kept if r[k]) / len(kept), 3) if kept else 0.0
    return {
        'city': city.name, 'batch': batch, 'release': RELEASE,
        'raw_rows_in_bbox': len(records),
        'relevant': sum(rel_counts.values()), 'relevant_by': rel_counts,
        'in_city': len(leads),
        'not_in_city_top_localities': dict(sorted(not_city_localities.items(), key=lambda kv: -kv[1])[:15]),
        'inserted': inserted, 'updated': updated, 'stale_removed': len(stale),
        'rows_in_batch': len(rows),
        'duplicates_merged': sum(1 for r in rows if (r['excluded'] or '').startswith('duplicate of ')),
        'multi_row_clusters': clean['multi_clusters'],
        'excluded_by_reason': dict(sorted(by_reason.items())),
        'caretaker_flags': sum(1 for r in rows if r['caretaker_check'] == 'flag' and r['excluded'] is None),
        'broker_flags': sum(1 for r in rows if r['broker'] and r['excluded'] is None),
        'kept': len(kept),
        'kept_share_website': share('website'), 'kept_share_phone': share('main_phone'),
        'kept_share_email': share('general_email'),
        'blocked_merges': clean['blocked'],
        'group_subsidiary_review': clean['group_review'],
    }


def run(city_key: str, toy: bool = False, refresh: bool = False, db=None) -> dict:
    city = CITIES[city_key]
    tag = f'{city.key}{"-toy" if toy else ""}'
    t0 = time.time()
    path = fetch_overture(city, toy=toy, refresh=refresh)
    records = load_records(path)
    db = db or core.connect()
    started = core.now()
    rep = process(db, records, city, batch=tag, fetch_impressum=True)
    rep['bbox'] = city.toy_bbox if toy else city.bbox
    rep['parquet'] = str(path)
    rep['seconds'] = round(time.time() - t0, 1)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / f'discovery-{tag}.json').write_text(json.dumps(rep, ensure_ascii=False, indent=2))
    write_csv(sample_for_review(db, n=50, seed=1, batch=tag), REPORT_DIR / f'hand-check-{tag}.csv')
    db.execute('INSERT OR REPLACE INTO runs(id, step, started_at, finished_at, report_json) VALUES(?,?,?,?,?)',
               (core.ident('discovery', tag, started), 'discovery', started, core.now(),
                core.jdump({k: v for k, v in rep.items() if k not in ('blocked_merges', 'group_subsidiary_review')})))
    db.commit()
    return rep


def run_municipality(db, ags: str, fetch_impressum: bool = True, path: Path | None = None) -> dict:
    """Stage 1 Overture discovery of one municipality from the local Germany extract (no network except the optional
    cross-city Impressum fetch). Batch tag = municipality slug. Records are selected by the extract's `ags` column
    (point-in-polygon on the BKG boundary); the same relevance filter, dedup and exclusion as run()."""
    t0 = time.time()
    city = city_for_ags(db, ags)
    path = path or GERMANY_PARQUET
    if not Path(path).exists():
        raise FileNotFoundError(f'{path} missing: run `python -m lead_scraper.discovery germany` once per release')
    started = core.now()
    rep = process(db, load_records_for_ags(ags, path), city, batch=city.key, fetch_impressum=fetch_impressum)
    rep.update({'ags': ags, 'parquet': str(path), 'seconds': round(time.time() - t0, 1)})
    db.execute('INSERT OR REPLACE INTO runs(id, step, started_at, finished_at, report_json) VALUES(?,?,?,?,?)',
               (core.ident('discovery', city.key, started), 'discovery', started, core.now(),
                core.jdump({k: v for k, v in rep.items() if k not in ('blocked_merges', 'group_subsidiary_review')})))
    db.commit()
    return rep


def summary(rep: dict) -> str:
    pct = lambda x: f'{100 * x:.0f}%'
    return '\n'.join([
        f"discovery {rep['batch']} (Overture {rep['release']})",
        f"  raw rows in bbox     {rep['raw_rows_in_bbox']}",
        f"  relevant             {rep['relevant']}  (category {rep['relevant_by']['category']}, name only {rep['relevant_by']['name']})",
        f"  in city              {rep['in_city']}",
        f"  inserted / updated   {rep['inserted']} / {rep['updated']}  (stale removed {rep['stale_removed']})",
        f"  duplicates merged    {rep['duplicates_merged']}  ({rep['multi_row_clusters']} multi-row clusters, "
        f"{len(rep['blocked_merges'])} blocked merges, {len(rep['group_subsidiary_review'])} group/subsidiary stems)",
        f"  excluded by reason   {rep['excluded_by_reason'] or '-'}",
        f"  caretaker flags      {rep['caretaker_flags']}",
        f"  kept leads           {rep['kept']}  (website {pct(rep['kept_share_website'])}, "
        f"phone {pct(rep['kept_share_phone'])}, email {pct(rep['kept_share_email'])})",
    ])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Stage 1 discovery from Overture Places')
    ap.add_argument('city', choices=sorted(CITIES) + ['germany'],
                    help="hand-configured city, or 'germany' = download / refresh the Germany extract of this release")
    ap.add_argument('--toy', action='store_true', help='small bbox (one district) to validate the code')
    ap.add_argument('--refresh', action='store_true', help='re-download the Overture extract')
    a = ap.parse_args(argv)
    if a.city == 'germany':
        p = fetch_overture_germany(refresh=a.refresh, db=core.connect())
        print(f'{p}  {p.stat().st_size / 1e6:.1f} MB')
        return 0
    rep = run(a.city, toy=a.toy, refresh=a.refresh)
    print(summary(rep))
    tag = f'{a.city}{"-toy" if a.toy else ""}'
    print(f'  report: {REPORT_DIR / f"discovery-{tag}.json"}\n  hand check: {REPORT_DIR / f"hand-check-{tag}.csv"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
