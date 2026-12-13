"""City / county portals and regional directory portals (M3, 10 Dec 2026).

A portal is a platform, never a firm website: it is not used for dedup or merge, never counts as an own-site page and
a lead whose only website is a portal has no website. Exact rule, on the registrable domain of the host:

  1. The registrable label equals a municipality or county name or its slug (umlauts ae/oe/ue/ss or stripped, with or
     without hyphens): muenchen.de, essen.de, koeln.de, bad-homburg.de, badhomburg.de.
  2. Official prefix + hyphen + place: stadt-, kreis-, landkreis-, gemeinde-, samtgemeinde-, amt-, verbandsgemeinde-
     (stadt-koeln.de, landkreis-mettmann.de).
  3. The host is a state / city government domain or a subdomain of one (nrw.de, bayern.de, hamburg.de, berlin.de, ...).
  4. A short list of regional / local directory portals (meinestadt.de, stadtbranchenbuch.com, cylex, golocal, ...).

A place name inside a longer label (firm-nrw.de, hausverwaltung-hamburg.de, koeln-immobilien.de) stays a firm site, and so
does a domain under a city / region top-level domain (*.koeln, *.hamburg, *.nrw). Place names come from the BKG boundary
files built by `python -m lead_scraper.geo boundaries` (municipalities and counties); without them a built-in list of
the big cities applies.
"""
from __future__ import annotations

import re
import unicodedata

from lead_scraper import core

PLACE_SUFFIXES = {'de', 'com', 'net', 'org', 'info', 'eu', 'biz'}   # *.koeln, *.hamburg, *.nrw etc. never match
PREFIXES = ('stadt', 'kreis', 'landkreis', 'gemeinde', 'samtgemeinde', 'amt', 'verbandsgemeinde')

GOV_DOMAINS = {
    'nrw.de', 'bayern.de', 'hamburg.de', 'berlin.de', 'bremen.de', 'hessen.de', 'niedersachsen.de', 'saarland.de',
    'sachsen.de', 'brandenburg.de', 'thueringen.de', 'sachsen-anhalt.de', 'schleswig-holstein.de',
    'mecklenburg-vorpommern.de', 'regierung-mv.de', 'mv-regierung.de', 'rlp.de', 'rheinland-pfalz.de',
    'baden-wuerttemberg.de', 'bund.de', 'bayern-online.de',
}
REGIONAL_PORTALS = {
    'meinestadt.de', 'stadtbranchenbuch.com', 'cylex.de', 'cylex-branchenbuch.de', 'golocal.de', 'gelbeseiten.de',
    'dasoertliche.de', '11880.com', 'branchenbuch.de', 'werkenntdenbesten.de', 'firmania.de', 'hotfrog.de',
    'yellowmap.de', 'wer-zu-wem.de', 'branchenportal.de', 'infobel.com', 'kompass.com', 'meinestadt.com',
    'branchen-info.net', 'stadtbranchenbuch.de', 'goyellow.de', 'dastelefonbuch.de',
}
LABEL_PREFIXES = ('cylex', 'stadtbranchenbuch', 'meinestadt', 'golocal')    # cylex.com, cylex-firmenbuch.de, ...
BUILTIN_PLACES = (
    'Hamburg', 'Berlin', 'München', 'Köln', 'Frankfurt am Main', 'Stuttgart', 'Düsseldorf', 'Leipzig', 'Dortmund',
    'Essen', 'Bremen', 'Dresden', 'Hannover', 'Nürnberg', 'Duisburg', 'Bochum', 'Wuppertal', 'Bielefeld', 'Bonn',
    'Münster', 'Hilden', 'Langenfeld (Rheinland)', 'Mettmann', 'Rhein-Sieg-Kreis',
)

_tld = None
_places: set[str] | None = None


def _extract(host: str):
    global _tld
    if _tld is None:
        import tldextract
        _tld = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)      # bundled public suffix list, no network
    return _tld(host)


def spellings(name: str) -> set[str]:
    """Lower-case domain-label spellings of a place name: umlauts as ae/oe/ue/ss and stripped, hyphen kept / removed,
    parenthesis dropped ('Halle (Saale)' -> halle, halle-saale)."""
    out: set[str] = set()
    base = re.sub(r'\s*\(.*?\)', '', name).strip()
    # 'Frankfurt am Main', 'Freiburg im Breisgau', 'Bad Homburg v.d.Höhe': the part before the qualifier too
    head = re.split(r'\s+(?:(?:am|im|an der|an|in|ob der|bei|vor der)\s|v\.\s?d\.|i\.\s?d\.|i\.\s)', base, maxsplit=1)[0].strip()
    for n in {name, base, head}:
        for tr in (str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss', 'Ä': 'ae', 'Ö': 'oe', 'Ü': 'ue'}), None):
            s = n.translate(tr) if tr else n
            s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode().lower()
            slug = re.sub(r'[^a-z0-9]+', '-', s).strip('-')
            if slug:
                out |= {slug, slug.replace('-', '')}
    return out


def places() -> set[str]:
    """All place spellings (municipalities, counties); loaded once from data/geo, else the built-in list."""
    global _places
    if _places is None:
        names: set[str] = set()
        try:
            from lead_scraper import geo
            import duckdb
            c = duckdb.connect()
            for p in (geo.BOUNDARIES, geo.COUNTIES):
                if p.exists():
                    names |= {n for (n,) in c.execute('SELECT name FROM read_parquet(?)', [str(p)]).fetchall()}
        except Exception:                                  # noqa: BLE001  fall back to the built-in list
            names = set()
        names |= set(BUILTIN_PLACES)
        _places = {s for n in names for s in spellings(n)}
    return _places


def set_places(names) -> None:
    """Replace the place list (tests, or a refresh after geo.build)."""
    global _places
    _places = None if names is None else {s for n in names for s in spellings(n)}


_PORTAL_CACHE: dict = {}
_PORTAL_CACHE_PLACES = None          # the place set the cached answers were computed with (identity)
_PORTAL_CACHE_MAX = 262144


def is_city_portal(host_or_url: str | None) -> bool:
    """Memoised _is_city_portal. The answer is a pure function of the string and the place list, so the cache is
    dropped whenever the place set object changes (set_places, first load of the BKG names)."""
    global _PORTAL_CACHE_PLACES
    if _places is not _PORTAL_CACHE_PLACES:
        _PORTAL_CACHE.clear()
        _PORTAL_CACHE_PLACES = _places
    if not isinstance(host_or_url, str):
        return _is_city_portal(host_or_url)
    hit = _PORTAL_CACHE.get(host_or_url)
    if hit is None:
        hit = _is_city_portal(host_or_url)
        if len(_PORTAL_CACHE) >= _PORTAL_CACHE_MAX:
            _PORTAL_CACHE.clear()
        _PORTAL_CACHE[host_or_url] = hit
    return hit


def _is_city_portal(host_or_url: str | None) -> bool:
    h = core.domain(host_or_url)
    if not h or '.' not in h:
        return False
    for g in GOV_DOMAINS:
        if h == g or h.endswith('.' + g):
            return True
    ext = _extract(h)
    label, suffix = ext.domain.lower(), ext.suffix.lower()
    reg = f'{label}.{suffix}' if label and suffix else h
    if reg in REGIONAL_PORTALS or (suffix in PLACE_SUFFIXES and label.startswith(LABEL_PREFIXES)):
        return True
    if suffix not in PLACE_SUFFIXES or not label:
        return False
    pl = places()
    if label in pl or label.replace('-', '') in pl:
        return True
    m = re.match(rf'^({"|".join(PREFIXES)})-(.+)$', label)
    return bool(m) and (m.group(2) in pl or m.group(2).replace('-', '') in pl)
