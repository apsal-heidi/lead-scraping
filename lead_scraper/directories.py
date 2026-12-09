"""Association member directories (PLAN 2.1 KPI 10, 4.2 directory rows, 4.3 step 3 recall check).

Fetches public member lists per city, parses them into candidates, matches candidates to `leads`
(registrable domain -> phone key -> normalised name + postcode), writes KPI-10 facts for matches,
and computes the recall of discovery against the directories.

Usage (from the repo root):
    python -m lead_scraper.directories hamburg            # toy fetch/parse (<= 2 pages, 10 entries per source)
    python -m lead_scraper.directories hamburg --match    # + match to leads, facts, reports
    python -m lead_scraper.directories hamburg --full     # full member lists (all pages, all entries)

Fetched HTML is untrusted data: it is only parsed for text fields, never executed or followed blindly.
Source investigation (Dec 2026), Hamburg:
  vdiv_nord  vdiv-nord.de/verbandsmitglieder/  one page with all SH/HH/MV members; robots allows all.
  bvi        bvi-verwalter.de/verwaltersuche/  one page with all national members; robots has no rules.
  vnw        vnw.de/mitgliedsunternehmen/hamburg  Hamburg member list; robots.txt is 404 (= allowed).
  wbg_hh     wohnungsbaugenossenschaften-hh.de/genossenschaften/  index + one page per cooperative;
             robots disallows only /wp-admin/. Same members as the "Verbund Hamburg" block on
             wohnungsbaugenossenschaften.de/genossenschaften/alle-genossenschaften (not fetched twice).
  vdw_rw     vdw-rw.de/der-verband/mitgliederliste/  (7 Dec 2026) one static TablePress table with all ~450
             members in NRW and northern Rhineland-Palatinate (Firma, PLZ, Ort, Strasse, Internet);
             robots.txt is empty (= allowed). Serves Koeln, Duesseldorf, Hilden, Langenfeld.
Skipped (see SKIPPED): VDIV national search, SAGA website, IVD, VDIV NRW.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlsplit

import requests
import tldextract
from parsel import Selector

from .core import CACHE, DATA, UA, connect, digest, domain, ident, jdump, norm, now, phone_key, clean_phone_value

CACHE_DIR = CACHE / 'directories'
REPORTS = DATA / 'reports'
DELAY = 1.5                     # seconds between requests (any host)
TOY_PAGES, TOY_ENTRIES = 2, 10  # toy path: proves parsers without copying member lists
RECALL_TARGET = 0.8             # PLAN 4.3 step 3

# Association codes written to facts.value_json (KPI 10).
VDIV, BVI, VNW, WBG_HH = 'VDIV', 'BVI', 'VNW', 'WBG-HH'   # WBG-HH = Verein Hamburger Wohnungsbaugenossenschaften e.V.
VDW_RW = 'VdW Rheinland Westfalen'                         # = checks.canon_association('VdW RW')

SKIPPED = {
    'hamburg': [
        {'source': 'vdiv_national', 'url': 'https://vdiv.de/immobilienverwaltung/verwaltersuche',
         'reason': 'No public list: the national VDIV Verwaltersuche is a request form forwarded to members. '
                   'Hamburg members are listed by the state branch VDIV Nord (source vdiv_nord).'},
        {'source': 'saga', 'url': 'https://www.saga.hamburg/robots.txt',
         'reason': 'Bot check: robots.txt and pages return HTTP 401 with a JavaScript challenge, so automated '
                   'access is refused. SAGA is a single company and is listed as a VNW member (source vnw).'},
        {'source': 'ivd', 'url': 'https://ivd.net/robots.txt',
         'reason': 'robots.txt disallows automated access (PLAN 4.2).'},
    ],
}

_NRW_SKIPPED = [
    {'source': 'vdiv_nrw', 'url': 'https://vdiv-nrw.de/robots.txt',
     'reason': 'The member list (936 members, vdiv-nrw.de/verwaltersuche) loads from /DesktopModules/MVC/'
               'NeckHeyn.Verwaltersuche/..., which robots.txt disallows; the page itself shows only 10. '
               'Not fetched (7 Dec 2026).'},
    {'source': 'ivd', 'url': 'https://ivd.net/robots.txt',
     'reason': 'robots.txt disallows automated access (PLAN 4.2).'},
]
SKIPPED.update({c: list(_NRW_SKIPPED) for c in ('koeln', 'duesseldorf', 'hilden', 'langenfeld')})

# ---------------------------------------------------------------- fetching


class Fetcher:
    """robots.txt per host, one delay between requests, raw HTML cached by URL hash per source."""

    def __init__(self, refresh: bool = False, delay: float = DELAY, cache_dir: Path = CACHE_DIR):
        self.s = requests.Session()
        self.s.headers['User-Agent'] = UA
        self.refresh, self.delay, self.cache_dir = refresh, delay, cache_dir
        self.robots: dict[str, robotparser.RobotFileParser] = {}
        self.last = 0.0
        self.fetched = self.cached = 0

    def _wait(self):
        gap = self.delay - (time.monotonic() - self.last)
        if gap > 0:
            time.sleep(gap)
        self.last = time.monotonic()

    def allowed(self, url: str) -> bool:
        p = urlsplit(url)
        base = f'{p.scheme}://{p.netloc}'
        if base not in self.robots:
            rp = robotparser.RobotFileParser(base + '/robots.txt')
            self._wait()
            try:
                r = self.s.get(base + '/robots.txt', timeout=30)
                if r.status_code in (401, 403):
                    rp.disallow_all = True
                elif r.status_code >= 400 or 'html' in r.headers.get('content-type', '').lower():
                    rp.allow_all = True        # no robots.txt (404, or a soft-404 HTML page)
                else:
                    rp.parse(r.text.splitlines())
            except requests.RequestException:
                rp.disallow_all = True         # cannot verify -> do not fetch
            self.robots[base] = rp
        return self.robots[base].can_fetch(UA, url)

    def get(self, source: str, url: str) -> str | None:
        path = self.cache_dir / source / (digest(url)[:24] + '.html')
        if path.exists() and not self.refresh:
            self.cached += 1
            return path.read_text(encoding='utf-8', errors='replace')
        if not self.allowed(url):
            print(f'  robots.txt disallows {url}', file=sys.stderr)
            return None
        self._wait()
        try:
            r = self.s.get(url, timeout=60)
        except requests.RequestException as e:
            print(f'  fetch failed {url}: {e}', file=sys.stderr)
            return None
        if r.status_code != 200:
            print(f'  HTTP {r.status_code} {url}', file=sys.stderr)
            return None
        r.encoding = r.encoding if r.encoding and r.encoding.lower() != 'iso-8859-1' else 'utf-8'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(r.text, encoding='utf-8')
        self.fetched += 1
        return r.text


# ---------------------------------------------------------------- parsing helpers

PLZ_RE = re.compile(r'^(\d{5})\s+(.+)$')
PHONE_RE = re.compile(r'^(?:Telefon|Tel\.?|Fon|T)\s*[:.]?\s*([+()\d][\d\s()/+.\-–]{5,})', re.I)
SKIP_LINK_HOSTS = ('maps.apple.com', 'maps.google', 'goo.gl', 'facebook.com', 'instagram.com', 'linkedin.com',
                   'xing.com', 'twitter.com', 'youtube.com')


def lines_of(node) -> list[str]:
    return [t for t in (norm(x) for x in node.xpath('.//text()').getall()) if t]


def first_website(node, own_host: str = '') -> str:
    for href in node.css('a::attr(href)').getall():
        h = href.strip()
        if not h.lower().startswith(('http://', 'https://')):
            continue
        host = domain(h)
        if not host or (own_host and host.endswith(own_host)) or any(s in host for s in SKIP_LINK_HOSTS):
            continue
        return h
    return ''


def address_from_lines(lines: list[str]) -> tuple[str, str, str]:
    """(street, postcode, city) from the first 'NNNNN City' line and the line before it."""
    for i, ln in enumerate(lines):
        m = PLZ_RE.match(ln)
        if m:
            street = lines[i - 1] if i and re.search(r'\d', lines[i - 1]) else ''
            return street, m.group(1), m.group(2).strip()
    return '', '', ''


def phone_from_lines(lines: list[str]) -> str:
    for ln in lines:
        m = PHONE_RE.match(ln)
        if m:
            return m.group(1).strip(' -–')
    return ''


def cand(source, association, url, name, website='', phone='', street='', postcode='', city='', quote='') -> dict:
    name = norm(name)
    return {'source': source, 'association': association, 'url': url, 'name': name, 'website': website.strip(),
            'phone': norm(phone), 'street': norm(street), 'postcode': postcode, 'city': norm(city),
            'quote': norm(quote or ', '.join(x for x in (name, street, f'{postcode} {city}'.strip()) if x))[:240]}


def is_city(c: dict, city: str) -> bool:
    """City name ('Köln', 'Langenfeld (Rheinland)', 'Hamburg-Altona') or, for batch cities, the postcode."""
    if name_key(c['city']).split(' ')[0] == city.lower():
        return True
    from .discovery import CITIES
    return city in CITIES and bool(c.get('postcode')) and in_batch_city({'postcode': c['postcode']}, CITIES[city])


# ---------------------------------------------------------------- parsers (one per source)


def parse_vdiv_nord(html: str, url: str) -> list[dict]:
    out = []
    for info in Selector(html).css('.vn-member-info'):
        name = norm(' '.join(info.css('h3 ::text').getall()))
        if not name:
            continue
        lines = lines_of(info)
        street, plz, city = address_from_lines(lines)
        site = ''
        for p in info.css('p'):
            if 'Internet' in ' '.join(p.css('::text').getall()):
                site = first_website(p, 'vdiv-nord.de')
        out.append(cand('vdiv_nord', VDIV, url, name, site or first_website(info, 'vdiv-nord.de'),
                        phone_from_lines(lines), street, plz, city))
    return out


def parse_bvi(html: str, url: str) -> list[dict]:
    out = []
    for card in Selector(html).css('div.card-xsmall[data-markerid]'):
        name = norm(' '.join(card.css('p.h-xsmall ::text').getall()))
        if not name:
            continue
        addr = [p for p in card.css('p.txt-blau-100') if 'h-xsmall' not in p.attrib.get('class', '')]
        street, plz, city = address_from_lines(lines_of(addr[0])) if addr else ('', '', '')
        tel_a = card.css('a[href^="tel:"]')
        tel = norm(' '.join(tel_a[0].css('::text').getall())) if tel_a else ''
        out.append(cand('bvi', BVI, url, name, first_website(card, 'bvi-verwalter.de'), tel, street, plz, city))
    return out


def parse_vnw(html: str, url: str) -> list[dict]:
    """Paragraphs '<strong>NAME</strong>[<br><strong>subtitle</strong>]<br>City[<br><a>site</a>]'."""
    out = []
    sel = Selector(html)
    root = sel.css('main') or sel
    for p in root.css('p'):
        name = norm(p.xpath('./strong[1]//text()').get())
        if not name:
            continue
        loose = [t for t in (norm(x) for x in p.xpath('./text()').getall()) if t]
        city = loose[0] if loose else ''
        if not city:          # bold text with no location line is prose, not a member entry
            continue
        out.append(cand('vnw', VNW, url, name, first_website(p, 'vnw.de'), city=city,
                        quote=', '.join(lines_of(p))))
    return out


def wbg_hh_detail_links(html: str, url: str) -> list[str]:
    links, seen = [], set()
    for href in Selector(html).css('a::attr(href)').getall():
        u = urljoin(url, href.strip())
        if re.match(r'^https://(www\.)?wohnungsbaugenossenschaften-hh\.de/genossenschaften/[^/?#]+/?$', u) \
                and u.rstrip('/') != url.rstrip('/') and u not in seen:
            seen.add(u)
            links.append(u)
    return links


def parse_wbg_hh_detail(html: str, url: str) -> list[dict]:
    sel = Selector(html)
    main = sel.css('main') or sel
    name = norm(' '.join(main[0].css('h3 ::text').getall()[:1])) if main.css('h3') else ''
    if not name:
        return []
    for block in main.css('section, div.avia_textblock'):
        lines = lines_of(block)
        street, plz, city = address_from_lines(lines)
        if plz:
            return [cand('wbg_hh', WBG_HH, url, name, first_website(block, 'wohnungsbaugenossenschaften-hh.de'),
                         phone_from_lines(lines), street, plz, city)]
    return [cand('wbg_hh', WBG_HH, url, name, first_website(main[0], 'wohnungsbaugenossenschaften-hh.de'))]


def parse_vdw_rw(html: str, url: str) -> list[dict]:
    """TablePress table: Firma | PLZ | Ort | Strasse | Internet (all members of the association, NRW + RLP)."""
    out = []
    for tr in Selector(html).css('table.tablepress tbody tr'):
        t = [norm(' '.join(td.xpath('.//text()').getall())) for td in tr.css('td')]
        if len(t) < 5 or not t[0]:
            continue
        name = re.sub(r'(?<=[a-zäöüß])- (?!(?:und|oder|bzw)\b)(?=\w)', '', t[0])   # 'Wohnungs- gesellschaft'
        site = t[4] if t[4].lower().startswith('http') else (f'https://{t[4]}' if '.' in t[4] else '')
        plz = t[1] if re.fullmatch(r'\d{5}', t[1]) else ''
        out.append(cand('vdw_rw', VDW_RW, url, name, site, street=t[3], postcode=plz, city=t[2]))
    return out


# source -> (list URL, parser, needs_detail_pages)
SOURCES = {
    'hamburg': {
        'vdiv_nord': ('https://vdiv-nord.de/verbandsmitglieder/', parse_vdiv_nord),
        'bvi': ('https://www.bvi-verwalter.de/verwaltersuche/', parse_bvi),
        'vnw': ('https://www.vnw.de/mitgliedsunternehmen/hamburg', parse_vnw),
        'wbg_hh': ('https://wohnungsbaugenossenschaften-hh.de/genossenschaften/', None),   # index -> details
    },
}
# NRW batch (7 Dec 2026): the national BVI list and the VdW RW list, filtered per city.
for _c in ('koeln', 'duesseldorf', 'hilden', 'langenfeld'):
    SOURCES[_c] = {'bvi': SOURCES['hamburg']['bvi'],
                   'vdw_rw': ('https://vdw-rw.de/der-verband/mitgliederliste/', parse_vdw_rw)}


# Municipal housing companies per city (PLAN 4.2), only entries verified against the company's own website
# and missing from the association lists. Entry: name, website, verify (Impressum URL), street, postcode, city.
# 7 Dec 2026: GAG Immobilien AG (Köln), SWD (Düsseldorf) and WGH Wohnungsbaugesellschaft Hilden are all in the
# VdW RW list already, so nothing is added; Langenfeld has no municipal housing company that could be verified.
MUNICIPAL: dict[str, list[dict]] = {'koeln': [], 'duesseldorf': [], 'hilden': [], 'langenfeld': []}


def municipal_candidates(city: str) -> list[dict]:
    """Hard-coded municipal housing companies as candidates (no association, so no KPI-10 fact)."""
    return [cand('municipal', '', m['verify'], m['name'], m.get('website', ''), street=m.get('street', ''),
                 postcode=m.get('postcode', ''), city=m['city']) for m in MUNICIPAL.get(city, [])]


def collect(city: str, fetcher: Fetcher, max_pages: int | None, limit: int | None,
            only: set[str] | None = None) -> tuple[list[dict], dict]:
    """Fetch (cached) and parse every source for a city. Returns (candidates, per-source stats)."""
    cands, stats = [], {}
    for source, (url, parser) in SOURCES[city].items():
        if only and source not in only:
            continue
        st = {'url': url, 'pages': 0, 'parsed': 0, 'in_city': 0, 'kept': 0, 'error': None}
        stats[source] = st
        html = fetcher.get(source, url)
        if html is None:
            st['error'] = 'fetch failed or disallowed'
            continue
        st['pages'] = 1
        if parser is not None:
            found = parser(html, url)
        else:                                    # wbg_hh: index page, then one page per cooperative
            links = wbg_hh_detail_links(html, url)
            st['detail_links'] = len(links)
            budget = len(links) if max_pages is None else max(0, max_pages - 1)
            found = []
            for u in links[:budget]:
                d = fetcher.get(source, u)
                st['pages'] += 1
                if d:
                    found += parse_wbg_hh_detail(d, u)
        st['parsed'] = len(found)
        # Lists without a city on each entry (wbg_hh pages without address) are Hamburg-only lists.
        local = [c for c in found if is_city(c, city) or (source == 'wbg_hh' and not c['city'])]
        st['in_city'] = len(local)
        if limit is not None:
            local = local[:limit]
        st['kept'] = len(local)
        cands += local
    if (mc := [c for c in municipal_candidates(city) if not only or 'municipal' in only]):
        stats['municipal'] = {'url': 'hard-coded', 'pages': 0, 'parsed': len(mc), 'in_city': len(mc),
                              'kept': len(mc), 'error': None}
        cands += mc
    return cands, stats


# ---------------------------------------------------------------- matching

_EXTRACT = tldextract.TLDExtract(suffix_list_urls=())   # bundled public suffix list, no network

# Never match on shared platform hosts (PLAN 4.3 step 1).
SHARED_HOSTS = {
    'facebook.com', 'instagram.com', 'linkedin.com', 'xing.com', 'twitter.com', 'x.com', 'youtube.com',
    'google.com', 'google.de', 'goo.gl', 'business.site', 'jimdo.com', 'jimdofree.com', 'jimdosite.com',
    'wixsite.com', 'wix.com', 'wordpress.com', 'blogspot.com', 'site123.me', 'webador.de', 'one.com',
    'immobilienscout24.de', 'immoscout24.de', 'immowelt.de', 'ebay-kleinanzeigen.de', 'kleinanzeigen.de',
    'gelbeseiten.de', 'dasoertliche.de', '11880.com', 'yelp.de', 't-online.de', 'web.de', 'gmx.de',
    'gmx.net', 'ionos.de', 'strato.de', 'homepage.t-online.de', 'beepworld.de', 'npage.de',
}


def reg_domain(url: str | None) -> str:
    host = domain(url)
    if not host:
        return ''
    r = _EXTRACT(host)
    rd = f'{r.domain}.{r.suffix}' if r.domain and r.suffix else host
    return '' if rd in SHARED_HOSTS or host in SHARED_HOSTS else rd


LEGAL_RE = re.compile(r'\b(gmbh|mbh|co|kg|kgaa|eg|ag|ug|se|gbr|ohg|ev|ek|haftungsbeschraenkt|inh|inhaber)\b')
GENERIC = {
    'hausverwaltung', 'hausverwaltungen', 'immobilien', 'immobilienverwaltung', 'immobilienverwaltungen',
    'immobilienservice', 'immobilienmanagement', 'verwaltung', 'verwaltungs', 'verwaltungsgesellschaft',
    'grundstuecksverwaltung', 'vermietung', 'vermietungs', 'gesellschaft', 'hamburg', 'hamburger', 'und',
    'koeln', 'koelner', 'duesseldorf', 'duesseldorfer', 'hilden', 'hildener', 'langenfeld', 'langenfelder',
    'rheinland', 'westfalen', 'nrw', 'der', 'die', 'das', 'von', 'fuer', 'am', 'an', 'in', 'weg', 'service', 'management', 'haus', 'grundbesitz',
    'wohnungsbau', 'wohnungsbaugenossenschaft', 'baugenossenschaft', 'wohnungsgenossenschaft', 'genossenschaft',
    'genossenschaftliches', 'wohnungsunternehmen', 'wohnen', 'real', 'estate', 'property', 'partner', 'consulting',
    'gruppe', 'unternehmensgruppe', 'holding', 'objektbetreuung', 'mietverwaltung', 'wegverwaltung', 'bau',
}


def name_key(s: str | None) -> str:
    s = norm(s).lower()
    for a, b in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss')):
        s = s.replace(a, b)
    s = ''.join(ch for ch in unicodedata.normalize('NFKD', s) if not unicodedata.combining(ch))
    s = re.sub(r'\be\.\s*(g|k|v)\b\.?', ' ', s)          # e.G., e.K., e.V.
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    s = LEGAL_RE.sub(' ', s)
    s = re.sub(r'\bund\b', ' ', s)                      # '&' and 'und' are the same
    return ' '.join(s.split())


def distinctive(key: str) -> frozenset[str]:
    return frozenset(t for t in key.split() if t not in GENERIC and len(t) > 1)


def phone_keys(p: str | None) -> set[str]:
    """phone_key plus the variant without the German switchboard suffix '-0'."""
    k = phone_key(p)
    if not k:
        return set()
    ks = {k}
    if k.endswith('0') and len(k) >= 10:
        ks.add(k[:-1])
    return ks


def city_key(c: str | None) -> str:
    return name_key(c).split(' ')[0] if c else ''


class LeadIndex:
    def __init__(self, leads: list[dict]):
        self.leads = {l['id']: l for l in leads}
        self.by_domain: dict[str, set[str]] = {}
        self.by_phone: dict[str, set[str]] = {}
        self.by_name_plz: dict[tuple[str, str], set[str]] = {}
        self.by_name_city: dict[tuple[str, str], set[str]] = {}
        self.by_plz: dict[str, list[tuple[frozenset, str]]] = {}
        self.by_city: dict[str, list[tuple[frozenset, str]]] = {}
        for l in leads:
            lid = l['cluster_id'] or l['id']            # resolve duplicates to the kept row
            if d := reg_domain(l.get('website')):
                self.by_domain.setdefault(d, set()).add(lid)
            for k in phone_keys(l.get('main_phone')):
                self.by_phone.setdefault(k, set()).add(lid)
            nk = name_key(l.get('name'))
            if nk:
                if l.get('postcode'):
                    self.by_name_plz.setdefault((nk, l['postcode']), set()).add(lid)
                    self.by_plz.setdefault(l['postcode'], []).append((distinctive(nk), lid))
                if l.get('city'):
                    self.by_name_city.setdefault((nk, city_key(l['city'])), set()).add(lid)
                    self.by_city.setdefault(city_key(l['city']), []).append((distinctive(nk), lid))

    def match(self, c: dict) -> tuple[list[str], str]:
        """Lead ids matched by the first rule that hits, and the rule name."""
        if (d := reg_domain(c.get('website'))) and d in self.by_domain:
            return sorted(self.by_domain[d]), 'domain'
        hits = set()
        for k in phone_keys(c.get('phone')):
            hits |= self.by_phone.get(k, set())
        if 0 < len(hits) <= 3:                          # a number shared by many rows is not an identity
            return sorted(hits), 'phone'
        nk = name_key(c.get('name'))
        if nk and c.get('postcode'):
            if (nk, c['postcode']) in self.by_name_plz:
                return sorted(self.by_name_plz[(nk, c['postcode'])]), 'name_postcode'
            # Same postcode and the distinctive tokens of one name contain the other's (>= 2 tokens, so
            # 'Schmidt Hausverwaltung' never matches 'Schmidt Immobilien' on a shared surname alone).
            dc = distinctive(nk)
            sub = {lid for dl, lid in self.by_plz.get(c['postcode'], [])
                   if min(len(dl), len(dc)) >= 2 and (dl <= dc or dc <= dl)}
            if 0 < len(sub) <= 2:
                return sorted(sub), 'name_postcode'
        elif nk and c.get('city'):                      # list without postcodes (e.g. VNW): stricter
            ck = city_key(c['city'])
            if (nk, ck) in self.by_name_city:
                return sorted(self.by_name_city[(nk, ck)]), 'name_city'
            dc = distinctive(nk)
            same = {lid for dl, lid in self.by_city.get(ck, []) if len(dc) >= 2 and dl == dc}
            if 0 < len(same) <= 2:
                return sorted(same), 'name_city'
        return [], ''


def load_leads(db: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in db.execute(
        'SELECT id, name, website, main_phone, postcode, city, cluster_id, excluded FROM leads')]


def match_to_leads(db: sqlite3.Connection, candidates: list[dict], city: str = 'hamburg',
                   write_report: bool = True) -> tuple[list[dict], list[dict]]:
    """Match candidates to leads, write one KPI-10 fact per (lead, association), return (matched, unmatched).

    Directory facts from the same directory URLs are replaced, so re-runs are idempotent. Unmatched
    candidates go to a report file; main() then adds them as leads (add_members_as_leads).
    """
    idx = LeadIndex(load_leads(db))
    matched, unmatched = [], []
    urls = sorted({c['url'] for c in candidates})
    db.executemany("DELETE FROM facts WHERE kpi=10 AND pass='directory' AND url=?", [(u,) for u in urls])
    ts = now()
    for c in candidates:
        ids, how = idx.match(c)
        if not ids:
            unmatched.append(c)
            continue
        matched.append({**c, 'lead_ids': ids, 'method': how})
        for lid in ids if c['association'] else ():       # municipal entries are not association members
            db.execute(
                'INSERT OR REPLACE INTO facts(id, lead_id, kpi, value_json, status, url, quote, reason, pass, '
                'created_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (ident(lid, 10, c['association']), lid, 10, jdump({'association': c['association']}), 'found',
                 c['url'], c['quote'], f"{c['source']} member list; matched by {how}", 'directory', ts))
    db.commit()
    if write_report:
        write_json(REPORTS / f'directory-unmatched-{city}.json',
                   {'city': city, 'generated_at': ts, 'count': len(unmatched), 'candidates': unmatched})
    return matched, unmatched


# ---------------------------------------------------------------- members as leads (PLAN 4.2, decided 3 Dec 2026)
MEMBER_CATEGORY = {'vdiv_nord': 'property_management', 'bvi': 'property_management',
                   'wbg_hh': 'housing_cooperative', 'vnw': 'property_management', 'vdw_rw': 'housing_cooperative',
                   'municipal': 'housing_cooperative'}


def in_batch_city(c: dict, city) -> bool:
    """Member belongs to the batch city: postcode in the city's ranges, else the city/district name."""
    pc = re.sub(r'\D', '', str(c.get('postcode') or ''))[:5]
    if len(pc) == 5:
        return any(lo <= int(pc) <= hi for lo, hi in city.postcode_ranges)
    from .discovery import fold
    town = fold(c.get('city'))
    return bool(town) and any(town == fold(n) or town.startswith(fold(n)) for n in (city.name, *city.districts))


def add_members_as_leads(db: sqlite3.Connection, unmatched: list[dict], city_key: str, batch: str) -> dict:
    """Association members the lead list misses become leads (source 'directory'). Leads without a
    website get one in the qualify pass (find_website); the batch dedup runs afterwards, so a member
    that is an existing lead under another spelling is merged into its cluster, not called twice."""
    from .discovery import CITIES, apply_cleanup, name_key, normalise_website, upsert_leads
    city = CITIES[city_key]
    rows_, skipped = [], 0
    for c in unmatched:
        if not in_batch_city(c, city):
            skipped += 1
            continue
        cat = MEMBER_CATEGORY.get(c.get('source'), 'property_management')
        if c.get('source') == 'vnw' and re.search(r'genossenschaft|\beg\b', (c.get('name') or '').lower()):
            cat = 'housing_cooperative'
        rows_.append({
            'id': ident('directory', c.get('source'), name_key(c.get('name')) or c.get('name')),
            'name': norm(c.get('name')), 'street': norm(c.get('street')) or None,
            'postcode': (str(c.get('postcode') or '').strip() or None), 'city': city.name, 'state': city.state,
            'website': normalise_website(c.get('website')), 'main_phone': clean_phone_value(c.get('phone'), c.get('postcode')),
            'general_email': None, 'lat': None, 'lon': None, 'category': cat, 'source': 'directory',
            'source_ids': jdump([{'source': c.get('source'), 'url': c.get('url')}]),
            'raw_json': jdump(c), 'wave': city.wave, 'batch': batch,
        })
    ins, upd = upsert_leads(db, rows_) if rows_ else (0, 0)
    cleanup = apply_cleanup(db, batch) if rows_ else {}
    ids = [r['id'] for r in rows_]
    dup = [r for r in db.execute(f"SELECT id FROM leads WHERE id IN ({','.join('?' * len(ids))}) "
                                 "AND excluded LIKE 'duplicate of %'", ids)] if ids else []
    return {'members_unmatched': len(unmatched), 'outside_city': skipped, 'added': ins, 'refreshed': upd,
            'merged_as_duplicate': len(dup), 'without_website': sum(1 for r in rows_ if not r['website']),
            'clusters': cleanup.get('clusters')}


# ---------------------------------------------------------------- recall (PLAN 4.3 step 3)


def _entity_groups(candidates: list[dict]) -> list[list[int]]:
    """Group candidates that are the same company across sources (domain, phone, name+postcode/city)."""
    parent = list(range(len(candidates)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict[str, int] = {}
    for i, c in enumerate(candidates):
        keys = [f'd:{d}'] if (d := reg_domain(c.get('website'))) else []
        keys += [f'p:{k}' for k in phone_keys(c.get('phone'))]
        if nk := name_key(c.get('name')):
            keys.append(f'n:{nk}|{city_key(c.get("city"))}')
        for k in keys:
            if k in seen:
                parent[find(i)] = find(seen[k])
            else:
                seen[k] = i
    groups: dict[int, list[int]] = {}
    for i in range(len(candidates)):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def recall(db: sqlite3.Connection, candidates: list[dict], city: str = 'hamburg',
           write_report: bool = True, meta: dict | None = None) -> dict:
    """Share of directory members present in leads, per source and overall (unique companies)."""
    idx = LeadIndex(load_leads(db))
    hits = [idx.match(c) for c in candidates]
    per = {}
    for i, c in enumerate(candidates):
        s = per.setdefault(c['source'], {'association': c['association'], 'members': 0, 'matched': 0,
                                         'by_method': {}, 'matched_only_excluded': 0, 'missing': []})
        s['members'] += 1
        ids, how = hits[i]
        if ids:
            s['matched'] += 1
            s['by_method'][how] = s['by_method'].get(how, 0) + 1
            if all(idx.leads.get(x, {}).get('excluded') for x in ids):
                s['matched_only_excluded'] += 1
        else:
            s['missing'].append(c['name'])
    for s in per.values():
        s['recall'] = round(s['matched'] / s['members'], 3) if s['members'] else None
    groups = _entity_groups(candidates)
    found = sum(1 for g in groups if any(hits[i][0] for i in g))
    overall = {'members_unique': len(groups), 'matched': found,
               'recall': round(found / len(groups), 3) if groups else None, 'target': RECALL_TARGET}
    overall['below_target'] = overall['recall'] is not None and overall['recall'] < RECALL_TARGET
    # Same measure restricted to postcodes that discovery has covered so far (partial or toy batches):
    # members with a postcode where at least one lead of this city exists.
    covered = {l['postcode'] for l in idx.leads.values() if l.get('postcode') and city_key(l.get('city')) == city}
    cg = [g for g in groups if any(candidates[i]['postcode'] in covered for i in g)]
    cf = sum(1 for g in cg if any(hits[i][0] for i in g))
    overall['covered_postcodes'] = {'postcodes': len(covered), 'members_unique': len(cg), 'matched': cf,
                                    'recall': round(cf / len(cg), 3) if cg else None}
    rep = {'city': city, 'generated_at': now(), 'leads_in_db': len(idx.leads), 'overall': overall,
           'per_source': per, **(meta or {})}
    if write_report:
        write_json(REPORTS / f'recall-{city}.json', rep)
    return rep


# ---------------------------------------------------------------- CLI


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='python -m lead_scraper.directories', description=__doc__.split('\n')[0])
    ap.add_argument('city', choices=sorted(SOURCES))
    ap.add_argument('--match', action='store_true', help='match to leads, write KPI-10 facts and reports')
    ap.add_argument('--full', action='store_true', help='full member lists (default: toy path)')
    ap.add_argument('--limit', type=int, help=f'entries kept per source (toy default {TOY_ENTRIES})')
    ap.add_argument('--max-pages', type=int, help=f'pages fetched per source (toy default {TOY_PAGES})')
    ap.add_argument('--sources', help='comma-separated subset, e.g. vnw,bvi')
    ap.add_argument('--refresh', action='store_true', help='ignore the HTML cache')
    ap.add_argument('--batch', help='lead batch for new member leads (default: the city key)')
    ap.add_argument('--no-add-leads', action='store_true', help='only match; do not add unmatched members as leads')
    a = ap.parse_args(argv)
    max_pages = a.max_pages if a.max_pages is not None else (None if a.full else TOY_PAGES)
    limit = a.limit if a.limit is not None else (None if a.full else TOY_ENTRIES)
    only = set(a.sources.split(',')) if a.sources else None

    f = Fetcher(refresh=a.refresh)
    cands, stats = collect(a.city, f, max_pages, limit, only)
    mode = 'full' if (max_pages is None and limit is None) else f'toy (max_pages={max_pages}, limit={limit})'
    print(f'{a.city}: {mode}; fetched {f.fetched}, from cache {f.cached}')
    for src, st in stats.items():
        extra = f", detail links {st['detail_links']}" if 'detail_links' in st else ''
        print(f"  {src:10s} pages {st['pages']}, parsed {st['parsed']}, in {a.city} {st['in_city']}, "
              f"kept {st['kept']}{extra}{'  ERROR ' + st['error'] if st['error'] else ''}")
    for sk in SKIPPED.get(a.city, []):
        print(f"  {sk['source']:10s} skipped: {sk['reason'].split(':')[0]}")
    write_json(REPORTS / f'directory-candidates-{a.city}.json',
               {'city': a.city, 'mode': mode, 'generated_at': now(), 'stats': stats,
                'skipped': SKIPPED.get(a.city, []), 'candidates': cands})

    if a.match:
        db = connect()
        matched, unmatched = match_to_leads(db, cands, a.city)
        rep = recall(db, cands, a.city, meta={'mode': mode})
        db.execute('INSERT OR REPLACE INTO runs(id, step, started_at, finished_at, report_json) VALUES (?,?,?,?,?)',
                   (ident('directories', a.city, rep['generated_at']), f'directories:{a.city}',
                    rep['generated_at'], now(), jdump({k: rep[k] for k in ('overall', 'leads_in_db', 'mode')})))
        db.commit()
        print(f"match: {len(matched)} matched, {len(unmatched)} unmatched, leads in db {rep['leads_in_db']}")
        for src, s in rep['per_source'].items():
            print(f"  recall {src:10s} {s['matched']}/{s['members']} = {s['recall']}")
        o = rep['overall']
        print(f"  recall overall    {o['matched']}/{o['members_unique']} = {o['recall']}"
              f"{'  (below target 0.8)' if o['below_target'] else ''}")
        cp = o['covered_postcodes']
        print(f"  recall in the {cp['postcodes']} postcodes discovery covers: "
              f"{cp['matched']}/{cp['members_unique']} = {cp['recall']}")
        if not a.no_add_leads:                     # recall above is measured before members are added
            added = add_members_as_leads(db, unmatched, a.city, a.batch or a.city)
            print('members as leads:', jdump(added))
            match_to_leads(db, cands, a.city)      # membership facts for the new leads
    return 0


if __name__ == '__main__':
    sys.exit(main())
