"""Crawl a lead's own website into saved pages split into numbered text blocks (PLAN 5.1 step 2).

Pipeline per lead:
  home page -> discover internal links (anchor text + URL path) -> classify into kinds ->
  reserved slots (impressum, ansprechpartner) -> team/kontakt/services/tenant/about/pdf by
  priority up to max_pages -> one extra level below team/ansprechpartner pages -> blocks -> pages.

Fetching (PLAN 4.2 "All fetches"): plain HTTP via requests, honest User-Agent (core.UA),
robots.txt per host, >= 1 s per-host delay (never two requests in parallel to one host),
raw bytes cached under data/cache/http/<sha256(url)>.

Browser fallback (PLAN 5.1 step 2 "browser only as fallback"): when the plain HTML of a page is
JavaScript-only (or the home page gives < 8 blocks with script-heavy markup), the same URL is
rendered once in headless Chromium (Playwright) and the rendered DOM goes through the same
html_to_blocks / link extraction. Same rules as HTTP: robots.txt before rendering and on every
document navigation, the per-host lock and delay, core.UA, no downloads, no form submission or
login (the page is only loaded, never clicked or typed into), images/fonts/media blocked.
Rendered HTML is cached under sha256('render:' + url). LS_BROWSER=0 or Fetcher(browser=False)
turns it off; without Playwright installed it does nothing (logged once).

Fetched pages are untrusted data: they are only parsed (lxml / pdftotext / tesseract), never run
outside the headless browser of the fallback.

Blocks: {"id": "b<n>", "text": ...} in document order. Text is the page text with whitespace
normalised; the only additions are mailto/tel targets appended in parentheses when the link
text does not already show them, association-logo alt text as "[Bild: ...]", " | " between table
cells / parts of a small contact card, and " | " for wide column gaps in PDF layout text.
"""
from __future__ import annotations

import atexit
import gzip
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import lxml.html
import requests
import tldextract

from . import core
from . import prepool

CACHE_DIR = core.CACHE / 'http'
TIMEOUT = (10, 20)                 # connect, read (seconds)
TOTAL_DEADLINE = 45                # whole download incl. slow-drip bodies
HOST_DELAY = 1.0                   # seconds between requests to one host
MAX_CRAWL_DELAY = 10.0             # cap for robots.txt Crawl-delay
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 10 * 1024 * 1024
ROBOTS_MAX_AGE = 24 * 3600         # re-fetch robots.txt from the network after a day
MAX_BLOCK_WORDS = 60
MAX_REDIRECTS = 6
RESERVED_ANSPRECHPARTNER = 3
MAX_CHILD_PAGES = 6                # second-level pages below team / ansprechpartner
PDF_OCR_PAGES = 5
PDF_TEXT_PAGES = 40
RENDER_TIMEOUT = 15.0              # seconds per browser render (load + wait for network idle)
RENDER_HOME_BLOCKS = 8             # home pages with fewer blocks and script-heavy markup are rendered
RENDER_BLOCK_TYPES = ('image', 'media', 'font')   # never loaded by the browser

_TLD = tldextract.TLDExtract(suffix_list_urls=())   # bundled public-suffix snapshot, offline


# ============================================================== URL / domain helpers

def regdom(url: str | None) -> str:
    """Registrable domain ('firma.de' for https://www.mieter.firma.de/x)."""
    host = urlsplit(_with_scheme(url or '')).hostname or ''
    if not host:
        return ''
    ext = _TLD(host)
    rd = getattr(ext, 'top_domain_under_public_suffix', None) or ext.registered_domain
    return (rd or host).lower()


def same_site(url: str, allowed: set[str]) -> bool:
    return regdom(url) in allowed


def _with_scheme(u: str) -> str:
    u = (u or '').strip()
    if u and '://' not in u:
        u = 'https://' + u.lstrip('/')
    return u


def normalize_url(url: str) -> str:
    """Drop fragment, lower-case scheme/host, default path '/'."""
    s = urlsplit(url.strip())
    scheme = s.scheme.lower()
    netloc = s.netloc.lower()
    if (scheme == 'http' and netloc.endswith(':80')) or (scheme == 'https' and netloc.endswith(':443')):
        netloc = netloc.rsplit(':', 1)[0]
    return urlunsplit((scheme, netloc, s.path or '/', s.query, ''))


def _url_key(url: str) -> str:
    """Key for de-duplication: ignore scheme, www., trailing slash, index pages."""
    s = urlsplit(url)
    host = (s.hostname or '').removeprefix('www.')
    path = re.sub(r'/(index|default|home|start)\.(html?|php|aspx?)$', '/', s.path or '/', flags=re.I)
    path = path.rstrip('/') or '/'
    return f'{host}{path}?{s.query}' if s.query else f'{host}{path}'


# ============================================================== link classification

def _fold(s: str) -> str:
    """Lower-case, fold umlauts, separators -> spaces (for keyword matching only)."""
    s = unicodedata.normalize('NFKC', s or '').lower()
    for a, b in (('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue'), ('ß', 'ss'), ('&amp;', '&')):
        s = s.replace(a, b)
    s = re.sub(r'[-_/.,:;+()%=?&#|\[\]]+', ' ', s)
    return ' '.join(s.split())


KIND_PATTERNS: list[tuple[str, re.Pattern]] = [
    ('skip', re.compile(r'\b(datenschutz\w*|privacy|dsgvo|agb|cookie\w*|login|log in|anmelden|einloggen|'
                        r'registrier\w*|warenkorb|cart|newsletter|barrierefreiheit|sitemap|rss|feed|'
                        r'wp admin|wp login|wp json|xmlrpc)\b')),
    ('impressum', re.compile(r'\b(impressum|imprint|anbieterkennzeichnung|legal notice|site notice|'
                             r'rechtliche hinweise)\b')),
    ('ansprechpartner', re.compile(
        r'\b(ansprechpartner\w*|ansprechperson\w*|zustaendig\w*|kontaktperson\w*|hausverwalter(in|innen)?|'
        r'objektbetreu\w*|kundenbetreu\w*|verwalterteam|objektverwalter\w*|immobilienverwalter(in|innen)?|'
        r'wer ist (fuer mich|zustaendig)|hausmeister\w*|hauswart\w*|quartier|quartiere|quartiersbuero\w*|'
        r'nachbarschaftsbuer\w*|servicebuer\w*|geschaeftsstellen?|wohnanlagen)\b')),
    ('team', re.compile(r'\b(team\w*|mitarbeiter\w*|mitarbeitende\w*|unsere menschen|personen|vorstand|'
                        r'geschaeftsfuehrung|geschaeftsleitung|management|wir stellen uns vor)\b')),
    ('kontakt', re.compile(r'\b(kontakt\w*|contact|so erreichen sie uns|erreichbarkeit|anfahrt|'
                           r'oeffnungszeiten|sprechzeiten)\b')),
    ('tenant', re.compile(r'\b((?<!ver)mieter\w*|faq\w*|haeufige fragen|fragen und antworten|download\w*|'
                          r'formular\w*|heizkosten\w*|ablesung\w*|ablesedienst|nebenkosten\w*|'
                          r'betriebskosten\w*|schadensmeldung\w*|schaden melden|reparatur\w*|notdienst\w*|'
                          r'notfall\w*|stoerung\w*|service|kundenservice|mitgliederservice|mitglieder|'
                          r'hausordnung|wohnungsuebergabe)\b')),
    ('services', re.compile(r'\b(leistung\w*|hausverwaltung|weg verwaltung|weg|wohnungseigentum\w*|'
                            r'mietverwaltung|mietshausverwaltung|sondereigentum\w*|sev|immobilienverwaltung|'
                            r'verwaltung|eigentuemer\w*|vermieter\w*|dienstleistung\w*|objektmanagement|'
                            r'property management|facility management|was wir tun)\b')),
    ('about', re.compile(r'\b(ueber uns|uber uns|about|about us|unternehmen|wir ueber uns|philosophie|'
                         r'geschichte|historie|portrait|portraet|profil|wer wir sind|leitbild|chronik|'
                         r'genossenschaft)\b')),
]
PDF_RE = re.compile(r'\b(mieter\w*|hausordnung|mieterzeitung|mitgliederzeitung|zeitung|magazin|journal|'
                    r'heizkosten\w*|ablesung\w*|nebenkosten\w*|betriebskosten\w*|geschaeftsbericht\w*|'
                    r'jahresbericht\w*|lagebericht|info\w*|merkblatt|broschuere|flyer|leitfaden|'
                    r'ansprechpartner\w*|zustaendig\w*|preisliste|leistungsverzeichnis|rauchwarnmelder|'
                    r'wasserzaehler|zaehler\w*|funk\w*)\b')
PDF_SKIP_RE = re.compile(r'\b(datenschutz\w*|privacy|agb|widerruf\w*|dsgvo|bewerbung\w*|stellenanzeige\w*|'
                         r'expose\w*|grundriss\w*)\b')
NEWS_PATH_RE = re.compile(r'/(aktuelles|aktuell|[\w-]*-aktuell|news|neuigkeiten|presse\w*|blog|magazin|artikel|'
                          r'beitrag|beitraege|veranstaltungen?|termine|karriere|jobs?|stellen\w*|ausbildung|'
                          r'referenzen|immobilienangebote|immobiliensuche|expose)(/|$|\.)|/\d{3,}-[\w-]+|/20\d\d[/_-](\d\d)?')
FILE_SKIP_RE = re.compile(r'\.(jpe?g|png|gif|webp|svg|ico|bmp|tiff?|zip|rar|7z|gz|docx?|xlsx?|pptx?|odt|ods|'
                          r'mp3|mp4|mov|avi|wmv|webm|ics|vcf|xml|json|css|js|exe|dmg)$', re.I)

FETCH_KINDS = ('team', 'kontakt', 'services', 'tenant', 'about', 'pdf')   # priority after reserved
KIND_RANK = {k: i for i, k in enumerate(
    ('impressum', 'ansprechpartner', 'team', 'kontakt', 'tenant', 'services', 'about', 'pdf'))}


def is_pdf_url(url: str) -> bool:
    return urlsplit(url).path.lower().endswith('.pdf')


def classify_link(url: str, text: str = '', home_url: str | None = None) -> str:
    """Kind of an internal link from its URL path and anchor text.

    Returns impressum | ansprechpartner | team | kontakt | tenant | services | about | pdf |
    home | other | skip. When anchor and path suggest different kinds, the more specific
    kind (earlier in KIND_PATTERNS) wins.
    """
    s = urlsplit(url)
    if s.scheme not in ('http', 'https', ''):
        return 'skip'
    path = unquote(s.path or '/')
    if home_url and _url_key(url) == _url_key(home_url):
        return 'home'
    if FILE_SKIP_RE.search(path):
        return 'skip'
    words = _fold(text).split()
    anchor = ' '.join(words[:5]) if len(words) > 8 else ' '.join(words)   # long teaser anchors: head only
    hay = f'{anchor} || {_fold(path)} {_fold(unquote(s.query))}'
    if is_pdf_url(url):
        if PDF_SKIP_RE.search(hay):
            return 'skip'
        return 'pdf' if PDF_RE.search(hay) else 'other'
    news = NEWS_PATH_RE.search(path.lower())
    for kind, rx in KIND_PATTERNS:
        if rx.search(hay):
            if news and kind not in ('skip', 'impressum'):
                return 'other'      # news / blog / job posts mention 'Quartier', 'Vorstand', ... in passing
            return kind
    if path.strip('/') == '' and not s.query:
        return 'home'
    return 'other'


def classify_page_title(title: str) -> str | None:
    """Upgrade a fetched page's kind from its <title>/<h1> (only to ansprechpartner/team/impressum)."""
    f = _fold(title)
    for kind, rx in KIND_PATTERNS:
        if kind in ('impressum', 'ansprechpartner', 'team') and rx.search(f):
            return kind
    return None


# ============================================================== HTTP fetching

@dataclass
class FetchResult:
    url: str
    final_url: str = ''
    status: int = 0
    content_type: str = ''
    body: bytes = b''
    error: str | None = None          # dns | tls | timeout | connection | robots | http_<code> | too_large | redirect_loop
    fetched_at: str = ''
    from_cache: bool = False
    detail: str = ''
    cache_path: Path | None = None    # body file in the page cache (so a stored PDF's original can be dropped)

    @property
    def ok(self) -> bool:
        return self.error is None and 200 <= self.status < 300


# ============================================================== connection check on demand (M7)

NET_ERRORS = frozenset({'dns', 'timeout', 'connection'})       # network-level failures (not tls/http)
DEFAULT_NET_CHECK_URLS = ('http://connectivitycheck.gstatic.com/generate_204',
                          'http://www.msftconnecttest.com/connecttest.txt',
                          'https://1.1.1.1/')
NET_STREAK = 10          # failed fetches in a row ...
NET_WINDOW = 40          # ... or more than half of the last 40
NET_CACHE_S = 60.0       # a check result is valid for 60 s
NET_RECHECK_S = 60.0     # offline: look again every minute


class OfflineTimeout(RuntimeError):
    """The connection stayed down for LS_OFFLINE_MAX_MIN minutes: the run stops cleanly (resume later)."""


def net_check_urls() -> list[str]:
    """Connectivity endpoints; LS_NET_CHECK_URLS (comma separated; set but empty = checks off, always online)."""
    env = os.environ.get('LS_NET_CHECK_URLS')
    if env is not None:
        return [u.strip() for u in env.split(',') if u.strip()]
    return list(DEFAULT_NET_CHECK_URLS)


def offline_max_min() -> float:
    try:
        return float(os.environ.get('LS_OFFLINE_MAX_MIN', '30'))
    except ValueError:
        return 30.0


def _net_expect(url: str, status: int, body: str) -> bool:
    if 'generate_204' in url:
        return status == 204
    if 'connecttest' in url:
        return body.strip().startswith('Microsoft Connect Test')
    return 200 <= status < 400


def _net_probe(url: str) -> tuple[int, str]:
    r = requests.get(url, timeout=5, allow_redirects=False, headers={'User-Agent': core.UA}, stream=True)
    try:
        return r.status_code, r.raw.read(200, decode_content=True).decode('utf-8', 'replace')
    finally:
        r.close()


class NetMonitor:
    """On-demand connectivity check shared by all crawl threads of one Fetcher.

    record() is told every real network fetch. ensure_online() is called before a DNS error is believed
    and after a failure streak: it probes the endpoints (cached 60 s). If all are down, every worker is
    paused (gate()), the probe repeats every 60 s, workers continue when it is back, and the leads whose
    fetches failed meanwhile are queued for a re-read (pop_requeue()). After offline_max_min the run
    stops with OfflineTimeout. probe/clock/sleep are injectable for tests."""

    def __init__(self, urls=None, probe=None, clock=time.monotonic, sleep=time.sleep,
                 max_min: float | None = None, cache_s: float = NET_CACHE_S, recheck_s: float = NET_RECHECK_S):
        self._urls = urls
        self.probe = probe or _net_probe
        self.clock, self.sleep = clock, sleep
        self.max_min = max_min
        self.cache_s, self.recheck_s = cache_s, recheck_s
        self._lock = threading.Lock()
        self._online = threading.Event()
        self._online.set()
        self._driver = False
        self._aborted: str | None = None
        self._checked_at: float | None = None
        self._window: list[bool] = []                 # True = failed, last NET_WINDOW fetches
        self._streak = 0
        self._last_success = clock()
        self._fails: list[tuple[float, object]] = []  # (time, lead id) of network failures
        self._requeue: set = set()
        self._local = threading.local()
        self.checks = 0                               # probe rounds run (for reports and tests)
        self.offline_events = 0

    def set_lead(self, lead_id) -> None:
        self._local.lead = lead_id

    def urls(self) -> list[str]:
        return list(self._urls) if self._urls is not None else net_check_urls()

    def _probe_all(self) -> bool:
        urls = self.urls()
        if not urls:
            return True
        self.checks += 1
        for u in urls:
            try:
                status, body = self.probe(u)
            except Exception:  # noqa: BLE001 - an unreachable endpoint is just "not passed"
                continue
            if _net_expect(u, status, body):
                return True
        return False

    def gate(self) -> None:
        """Called before every request: blocks while the connection is down; raises when it stayed down too long."""
        while not self._online.is_set():
            self._online.wait(0.05)
        if self._aborted:
            raise OfflineTimeout(self._aborted)

    def record(self, ok: bool) -> bool:
        """Note one fetch. True when the failure streak (10 in a row / >50% of the last 40) is reached."""
        with self._lock:
            self._window.append(not ok)
            del self._window[:-NET_WINDOW]
            if ok:
                self._streak = 0
                self._last_success = self.clock()
                return False
            self._streak += 1
            lead = getattr(self._local, 'lead', None)
            if lead is not None:
                self._fails.append((self.clock(), lead))
                del self._fails[:-2000]
            return self._streak >= NET_STREAK or (len(self._window) >= NET_WINDOW and sum(self._window) * 2 > len(self._window))

    def ensure_online(self) -> str:
        """'online' (connection fine; the failure is real) or 'recovered' (it was down and is back: retry).
        Raises OfflineTimeout after the maximum offline time."""
        if self._aborted:
            raise OfflineTimeout(self._aborted)
        with self._lock:
            if not self._online.is_set() or self._driver:
                drive = False
            else:
                fresh = self._checked_at is not None and self.clock() - self._checked_at < self.cache_s
                if fresh:
                    return 'online'
                if self._probe_all():
                    self._checked_at = self.clock()
                    self._streak = 0
                    self._window.clear()
                    return 'online'
                self._driver = drive = True
                self._online.clear()
                self.offline_events += 1
                t0 = self.clock()
                since = self._last_success
                self._requeue |= {lead for ts, lead in self._fails if ts >= since}
        if not drive:
            self.gate()
            return 'recovered'
        limit = (offline_max_min() if self.max_min is None else self.max_min) * 60
        print(f'[net] connection down, crawl paused; checking every {self.recheck_s:.0f} s '
              f'(stop after {limit / 60:.0f} min)', file=sys.stderr, flush=True)
        try:
            while True:
                self.sleep(self.recheck_s)
                if self._probe_all():
                    break
                if self.clock() - t0 >= limit:
                    self._aborted = (f'offline for {limit / 60:.0f} minutes: crawl stopped cleanly, '
                                     f'run `resume` when the connection is back')
                    raise OfflineTimeout(self._aborted)
        finally:
            with self._lock:
                self._driver = False
                if not self._aborted:
                    self._checked_at = self.clock()
                    self._streak = 0
                    self._window.clear()
                    self._last_success = self.clock()
            self._online.set()
        print('[net] connection back, crawl continues', file=sys.stderr, flush=True)
        return 'recovered'

    def pop_requeue(self) -> set:
        """Lead ids whose fetches failed while the connection was down (clears the set)."""
        with self._lock:
            out, self._requeue = self._requeue, set()
            return out


class HostThrottle:
    """One lock per host: requests to a host are serial and spaced by >= delay seconds."""

    def __init__(self, default_delay: float = HOST_DELAY):
        self.default_delay = default_delay
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._last: dict[str, float] = {}
        self._delay: dict[str, float] = {}
        self._guard = threading.Lock()

    def lock(self, host: str) -> threading.Lock:
        with self._guard:
            return self._locks[host]

    def set_delay(self, host: str, d: float) -> None:
        self._delay[host] = d

    def wait(self, host: str) -> None:
        """Call while holding lock(host)."""
        d = self._delay.get(host, self.default_delay)
        last = self._last.get(host)
        if last is not None:
            gap = time.monotonic() - last
            if gap < d:
                time.sleep(d - gap)

    def done(self, host: str) -> None:
        self._last[host] = time.monotonic()


def _classify_exc(e: Exception) -> str:
    msg = repr(e)
    if isinstance(e, requests.exceptions.SSLError) or 'SSLError' in msg or 'CERTIFICATE' in msg:
        return 'tls'
    if isinstance(e, requests.exceptions.Timeout) or 'timed out' in msg.lower():
        return 'timeout'
    if re.search(r'NameResolution|getaddrinfo|Name or service not known|nodename nor servname|'
                 r'No address associated|Temporary failure in name resolution|Failed to resolve', msg):
        return 'dns'
    if isinstance(e, requests.exceptions.TooManyRedirects):
        return 'redirect_loop'
    return 'connection'


# ============================================================== page cache files (gzip; plain files from before still read)

def gz_path(body_p: Path) -> Path:
    return body_p.with_name(body_p.name + '.gz')


def read_cached_body(body_p: Path) -> tuple[bytes, bool]:
    """(body, file found). Reads <hash>.gz, else the old plain <hash>."""
    gp = gz_path(body_p)
    if gp.exists():
        with gzip.open(gp, 'rb') as fh:
            return fh.read(), True
    if body_p.exists():
        return body_p.read_bytes(), True
    return b'', False


def drop_cached(body_p: Path | None) -> None:
    """Delete a cache entry (body and meta) so that a later read fetches it again."""
    if body_p is None:
        return
    for p in (body_p, gz_path(body_p), body_p.with_name(body_p.name + '.json')):
        try:
            p.unlink()
        except OSError:
            pass


def cache_max_gb() -> float:
    try:
        return float(os.environ.get('LS_CACHE_MAX_GB', '3'))
    except ValueError:
        return 3.0


def _dir_size(d: Path) -> int:
    with os.scandir(d) as it:
        return sum(e.stat().st_size for e in it if e.is_file())


def prune_cache_size(cache_dir: Path | str | None = None, max_gb: float | None = None, apply: bool = True) -> dict:
    """Delete the oldest page-cache entries (body + meta, by meta mtime) until the directory is under the cap.
    Only the http page cache: search, serper, places, osm and directories caches are never touched."""
    d = Path(cache_dir or CACHE_DIR)
    cap = int((cache_max_gb() if max_gb is None else max_gb) * 1e9)
    if not d.exists():
        return {'dir': str(d), 'cap_gb': cap / 1e9, 'before_mb': 0, 'after_mb': 0, 'deleted_entries': 0}
    groups: dict[str, list[tuple[Path, int, float]]] = {}
    total = 0
    with os.scandir(d) as it:
        for e in it:
            if not e.is_file() or e.name.endswith('.tmp'):
                continue
            st = e.stat()
            h = e.name.split('.', 1)[0]
            groups.setdefault(h, []).append((Path(e.path), st.st_size, st.st_mtime))
            total += st.st_size
    before = total
    deleted = 0
    if total > cap:
        for h, files in sorted(groups.items(), key=lambda kv: max(m for _, _, m in kv[1])):
            if total <= cap:
                break
            for p, size, _ in files:
                total -= size
                if apply:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            deleted += 1
    return {'dir': str(d), 'cap_gb': cap / 1e9, 'before_mb': round(before / 1e6, 1), 'after_mb': round(total / 1e6, 1),
            'deleted_entries': deleted, 'applied': apply}


def compress_cache(cache_dir: Path | str | None = None) -> dict:
    """One-off migration: gzip the plain body files of the page cache in place, file by file (streamed; the
    original is removed right after its .gz is complete, so disk never needs double space)."""
    d = Path(cache_dir or CACHE_DIR)
    out = {'dir': str(d), 'files': 0, 'before_mb': 0.0, 'after_mb': 0.0, 'errors': 0}
    if not d.exists():
        return out
    before = _dir_size(d)
    todo = []
    with os.scandir(d) as it:
        for e in it:
            if e.is_file() and '.' not in e.name:       # plain body files are bare hashes
                todo.append(Path(e.path))
    for p in todo:
        gp, tmp = gz_path(p), p.with_name(p.name + '.gz.tmp')
        try:
            st = p.stat()
            with open(p, 'rb') as src, gzip.GzipFile(tmp, 'wb', 6, mtime=0) as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            os.utime(tmp, (st.st_atime, st.st_mtime))
            os.replace(tmp, gp)
            p.unlink()
            out['files'] += 1
        except OSError:
            out['errors'] += 1
            tmp.unlink(missing_ok=True)
    out['before_mb'] = round(before / 1e6, 1)
    out['after_mb'] = round(_dir_size(d) / 1e6, 1)
    return out


class Fetcher:
    """Polite cached HTTP fetcher shared by all crawl threads."""

    def __init__(self, cache_dir: Path | str | None = None, refresh: bool = False,
                 session_factory=None, delay: float = HOST_DELAY, renderer=None, browser: bool | None = None,
                 net: NetMonitor | None = None):
        """renderer(url, allow) -> (final_url, status, html) renders one page (default: the shared
        headless Chromium); allow(url) says whether the browser may load a document URL.
        browser=False (or LS_BROWSER=0 when None) turns the browser fallback off."""
        self.cache_dir = Path(cache_dir or CACHE_DIR)
        self.browser = browser_enabled() if browser is None else browser
        self._renderer = renderer
        self.refresh = refresh
        self.net = net or NetMonitor()
        self.delay = delay
        self.throttle = HostThrottle(delay)
        self._local = threading.local()
        self._session_factory = session_factory or self._new_session
        self._robots: dict[str, tuple[RobotFileParser | None, str | None]] = {}
        self._robots_lock = threading.Lock()

    # ---------------------------------------------------------------- plumbing
    @staticmethod
    def _new_session() -> requests.Session:
        s = requests.Session()
        s.headers.update({'User-Agent': core.UA,
                          'Accept': 'text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5',
                          'Accept-Language': 'de-DE,de;q=0.9,en;q=0.5'})
        return s

    @property
    def session(self) -> requests.Session:
        s = getattr(self._local, 'session', None)
        if s is None:
            s = self._local.session = self._session_factory()
        return s

    def _cache_paths(self, key: str) -> tuple[Path, Path]:
        h = core.digest(key)
        return self.cache_dir / h, self.cache_dir / f'{h}.json'

    def _cache_get(self, url: str, max_age: float | None = None, key: str | None = None) -> FetchResult | None:
        body_p, meta_p = self._cache_paths(key or url)
        if not meta_p.exists():
            return None
        try:
            meta = json.loads(meta_p.read_text())
            if max_age is not None and time.time() - meta.get('cached_ts', 0) > max_age:
                return None
            body, found = read_cached_body(body_p)
        except (OSError, ValueError, EOFError):
            return None
        return FetchResult(url=url, final_url=meta.get('final_url') or url, status=meta.get('status', 0),
                           content_type=meta.get('content_type', ''), body=body, error=meta.get('error'),
                           fetched_at=meta.get('fetched_at', ''), from_cache=True, detail=meta.get('detail', ''),
                           cache_path=body_p if found else None)

    def _cache_put(self, r: FetchResult, key: str | None = None) -> None:
        # Network-level failures (dns/tls/timeout/connection) are not cached so a later run retries.
        if r.error in ('dns', 'tls', 'timeout', 'connection', 'robots', 'robots_unavailable'):
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        body_p, meta_p = self._cache_paths(key or r.url)
        core.atomic_write(gz_path(body_p), gzip.compress(r.body, 6, mtime=0))
        if body_p.exists():
            body_p.unlink(missing_ok=True)                # an older plain copy is replaced by the .gz
        r.cache_path = body_p
        meta = {'url': r.url, 'final_url': r.final_url, 'status': r.status, 'content_type': r.content_type,
                'error': r.error, 'fetched_at': r.fetched_at, 'cached_ts': time.time(), 'detail': r.detail}
        core.atomic_write(meta_p, json.dumps(meta))

    # ---------------------------------------------------------------- robots
    def robots(self, url: str) -> tuple[RobotFileParser | None, str | None]:
        """Parser for url's host (None = allow all) and an error if robots.txt was unusable."""
        s = urlsplit(url)
        origin = f'{s.scheme}://{s.netloc}'
        with self._robots_lock:
            if origin in self._robots:
                return self._robots[origin]
        robots_url = origin + '/robots.txt'
        res = None if self.refresh else self._cache_get(robots_url, max_age=ROBOTS_MAX_AGE)
        if res is None:
            res = self._raw_get(robots_url, max_bytes=512 * 1024, follow=True)
            self._cache_put(res)
        rp: RobotFileParser | None
        err = None
        if res.error in ('dns', 'tls', 'timeout', 'connection'):
            rp, err = None, None            # site itself is probably unreachable; the page fetch will say why
        elif 200 <= res.status < 300 and 'html' not in res.content_type.lower():
            rp = RobotFileParser()
            rp.parse(res.body.decode('utf-8', 'replace').splitlines())
        elif 200 <= res.status < 300:
            rp = None                       # HTML soft-404 instead of robots.txt -> no rules
        elif 400 <= res.status < 500:
            rp = None                       # RFC 9309: 4xx -> no restrictions
        else:
            rp, err = RobotFileParser(), 'robots_unavailable'   # 5xx -> assume full disallow (RFC 9309)
            rp.parse(['User-agent: *', 'Disallow: /'])
        if rp is not None:
            cd = rp.crawl_delay(core.UA)
            if cd:
                try:
                    self.throttle.set_delay(s.hostname or '', min(max(float(cd), self.delay), MAX_CRAWL_DELAY))
                except (TypeError, ValueError):
                    pass
        with self._robots_lock:
            self._robots[origin] = (rp, err)
        return rp, err

    def allowed(self, url: str) -> tuple[bool, str | None]:
        rp, err = self.robots(url)
        if rp is None:
            return True, None
        ok = rp.can_fetch(core.UA, url)
        return ok, (None if ok else (err or 'robots'))

    def allowed_known(self, url: str) -> bool:
        """Like allowed(), but only from robots.txt already loaded (never fetches). Unknown origin = no."""
        s = urlsplit(url)
        with self._robots_lock:
            entry = self._robots.get(f'{s.scheme}://{s.netloc}')
        if entry is None:
            return False
        rp, _ = entry
        return rp is None or rp.can_fetch(core.UA, url)

    # ---------------------------------------------------------------- raw request
    def _raw_get(self, url: str, max_bytes: int, follow: bool = False) -> FetchResult:
        """One GET (one retry on timeout/connection/5xx/429), throttled per host, size-capped.

        Network failures feed the connection monitor: a DNS error is only believed after a connectivity
        check, and a failure streak triggers one. If the connection was down, the GET is repeated once
        it is back (workers pause meanwhile)."""
        net = self.net
        for round_ in range(2):
            net.gate()
            res = self._get_with_retry(url, max_bytes, follow)
            failed = res.error in NET_ERRORS
            tripped = net.record(not failed)
            if failed and (res.error == 'dns' or tripped) and round_ == 0:
                if net.ensure_online() == 'recovered':
                    continue
            break
        return res

    def _get_with_retry(self, url: str, max_bytes: int, follow: bool) -> FetchResult:
        host = urlsplit(url).hostname or ''
        last: FetchResult | None = None
        for attempt in range(2):
            with self.throttle.lock(host):
                self.throttle.wait(host)
                try:
                    last = self._do_get(url, max_bytes, follow)
                finally:
                    self.throttle.done(host)
            retry = last.error in ('timeout', 'connection') or last.status in (429, 500, 502, 503, 504)
            if not retry or attempt == 1:
                break
            time.sleep(2)
        return last

    def _do_get(self, url: str, max_bytes: int, follow: bool) -> FetchResult:
        r = FetchResult(url=url, final_url=url, fetched_at=core.now())
        try:
            resp = self.session.get(url, timeout=TIMEOUT, stream=True, allow_redirects=follow)
        except Exception as e:  # noqa: BLE001 - every network error is recorded, never raised
            r.error, r.detail = _classify_exc(e), type(e).__name__
            return r
        try:
            r.status = resp.status_code
            r.final_url = resp.url or url
            r.content_type = resp.headers.get('Content-Type', '')
            if 300 <= resp.status_code < 400 and not follow:
                r.detail = urljoin(url, resp.headers.get('Location', ''))
                return r
            clen = resp.headers.get('Content-Length')
            if clen and clen.isdigit() and int(clen) > max_bytes:
                r.error = 'too_large'
                return r
            buf, size, t0 = [], 0, time.monotonic()
            for chunk in resp.iter_content(65536):
                buf.append(chunk)
                size += len(chunk)
                if size > max_bytes:
                    r.error = 'too_large'
                    return r
                if time.monotonic() - t0 > TOTAL_DEADLINE:
                    r.error = 'timeout'
                    return r
            r.body = b''.join(buf)
            if r.status >= 400:
                r.error = f'http_{r.status}'
        except Exception as e:  # noqa: BLE001
            r.error, r.detail = _classify_exc(e), type(e).__name__
        finally:
            resp.close()
        return r

    # ---------------------------------------------------------------- public
    def fetch(self, url: str, max_bytes: int = MAX_HTML_BYTES, refresh: bool | None = None) -> FetchResult:
        """GET url following redirects manually (robots checked on every hop). Cached by URL."""
        url = normalize_url(_with_scheme(url))
        refresh = self.refresh if refresh is None else refresh
        if not refresh:
            c = self._cache_get(url)
            if c is not None:
                return c
        cur, seen = url, set()
        for _ in range(MAX_REDIRECTS):
            ok, why = self.allowed(cur)
            if not ok:
                return FetchResult(url=url, final_url=cur, error=why, fetched_at=core.now())
            res = self._raw_get(cur, max_bytes=max_bytes)
            if 300 <= res.status < 400 and res.detail and not res.error:
                nxt = normalize_url(res.detail)
                if nxt in seen or urlsplit(nxt).scheme not in ('http', 'https'):
                    res.error = 'redirect_loop'
                    break
                seen.add(cur)
                cur = nxt
                continue
            break
        else:
            res = FetchResult(url=url, final_url=cur, error='redirect_loop', fetched_at=core.now())
        res.url = url
        res.final_url = normalize_url(res.final_url or cur)
        if 300 <= res.status < 400 and not res.error:
            res.error = 'redirect_loop'
        self._cache_put(res)
        return res

    def render(self, url: str, refresh: bool | None = None) -> FetchResult:
        """Rendered HTML of url from the headless browser (robots, per-host lock and delay as fetch()).

        Cached separately from the plain fetch. Errors: browser_off | no_browser | robots |
        off_site | render_timeout | render_failed | too_large | http_<code>."""
        url = normalize_url(_with_scheme(url))
        key = 'render:' + url
        refresh = self.refresh if refresh is None else refresh
        if not refresh:
            c = self._cache_get(url, key=key)
            if c is not None:
                return c
        r = FetchResult(url=url, final_url=url, fetched_at=core.now())
        if not self.browser:
            r.error = 'browser_off'
            return r
        renderer = self._renderer or default_renderer()
        if renderer is None:
            r.error = 'no_browser'
            return r
        ok, why = self.allowed(url)
        if not ok:
            r.error = why
            return r
        site = regdom(url)

        def allow(u: str) -> bool:          # asked by the browser for every document request
            return regdom(u) == site and self.allowed_known(u)

        host = urlsplit(url).hostname or ''
        with self.throttle.lock(host):
            self.throttle.wait(host)
            try:
                final, status, html = renderer(url, allow)
            except BrowserUnavailable:
                r.error = 'no_browser'
                return r
            except Exception as e:  # noqa: BLE001 - a failed render falls back to the plain page
                r.error = 'render_timeout' if 'timeout' in f'{type(e).__name__} {e}'.lower() else 'render_failed'
                r.detail = type(e).__name__
                return r
            finally:
                self.throttle.done(host)
        r.final_url = normalize_url(final or url)
        if r.final_url != url and not allow(r.final_url):
            r.error = 'robots' if regdom(r.final_url) == site else 'off_site'
            return r
        r.status, r.content_type = status or 200, 'text/html; charset=utf-8'
        r.body = (html or '').encode('utf-8')
        if len(r.body) > MAX_HTML_BYTES:
            r.error, r.body = 'too_large', b''
        elif r.status >= 400:
            r.error = f'http_{r.status}'
        self._cache_put(r, key=key)
        return r


# ============================================================== headless browser (fallback only)

class BrowserUnavailable(RuntimeError):
    pass


def browser_enabled() -> bool:
    return os.environ.get('LS_BROWSER', '1').strip().lower() not in ('0', 'false', 'no', 'off')


_warned: set[str] = set()


def _warn_once(msg: str) -> None:
    if msg not in _warned:
        _warned.add(msg)
        print(f'  crawl: {msg}', file=sys.stderr)


class BrowserRenderer:
    """One headless Chromium for the process, owned by one dedicated thread.

    Playwright's sync objects belong to the thread that created them, so crawl worker threads hand
    URLs to the browser thread through a queue and wait for the result; renders run one at a time.
    The browser starts on the first render and stops on close() (also at interpreter exit)."""

    def __init__(self, timeout: float = RENDER_TIMEOUT):
        self.timeout = timeout
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._failed: str | None = None

    def __call__(self, url: str, allow) -> tuple[str, int, str]:
        with self._lock:
            if self._failed:
                raise BrowserUnavailable(self._failed)
            if self._thread is None or not self._thread.is_alive():
                self._ready.clear()
                self._q = queue.Queue()
                self._thread = threading.Thread(target=self._run, args=(self._q,), name='crawl-browser',
                                                daemon=True)
                self._thread.start()
                self._ready.wait()
                if self._failed:
                    raise BrowserUnavailable(self._failed)
            fut: Future = Future()
            self._q.put((url, allow, fut))
        return fut.result(timeout=self.timeout + 30)

    def close(self) -> None:
        with self._lock:
            t, self._thread = self._thread, None
            if t is not None and t.is_alive():
                self._q.put(None)
                t.join(timeout=30)

    # ---------------------------------------------------------------- browser thread
    def _run(self, q: queue.Queue) -> None:
        try:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
        except Exception as e:  # noqa: BLE001
            self._failed = f'playwright unavailable ({type(e).__name__}); browser fallback off'
            _warn_once(self._failed)
            self._ready.set()
            return
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001 - e.g. Chromium not downloaded or system libraries missing
            self._failed = f'Chromium does not start ({str(e).splitlines()[0][:160]}); browser fallback off'
            _warn_once(self._failed)
            pw.stop()
            self._ready.set()
            return
        self._ready.set()
        try:
            while True:
                item = q.get()
                if item is None:
                    break
                url, allow, fut = item
                if not fut.set_running_or_notify_cancel():
                    continue
                try:
                    fut.set_result(self._render(browser, url, allow))
                except Exception as e:  # noqa: BLE001 - reported to the caller
                    fut.set_exception(e)
        finally:
            try:
                browser.close()
            finally:
                pw.stop()

    def _render(self, browser, url: str, allow) -> tuple[str, int, str]:
        from playwright.sync_api import TimeoutError as PwTimeout
        ctx = browser.new_context(user_agent=core.UA, locale='de-DE', accept_downloads=False,
                                  service_workers='block',
                                  extra_http_headers={'Accept-Language': 'de-DE,de;q=0.9,en;q=0.5'})
        try:
            page = ctx.new_page()

            def route(rt):
                req = rt.request
                if req.resource_type in RENDER_BLOCK_TYPES:
                    return rt.abort()
                if req.resource_type == 'document' and (req.method != 'GET' or not allow(req.url)):
                    return rt.abort()      # robots, other sites' frames, form posts
                return rt.continue_()

            page.route('**/*', route)
            page.on('dialog', lambda d: d.dismiss())
            deadline = time.monotonic() + self.timeout
            resp = page.goto(url, wait_until='domcontentloaded', timeout=self.timeout * 1000)
            left = deadline - time.monotonic()
            if left > 0.2:
                try:
                    page.wait_for_load_state('networkidle', timeout=left * 1000)
                except PwTimeout:
                    pass                    # long-polling pages never go idle; take what is there
            return page.url, (resp.status if resp else 200), page.content()
        finally:
            ctx.close()


_default_renderer: BrowserRenderer | None = None
_renderer_lock = threading.Lock()


def default_renderer() -> BrowserRenderer | None:
    """The shared browser renderer, or None (logged once) when Playwright is not installed."""
    global _default_renderer
    with _renderer_lock:
        if _default_renderer is None:
            if importlib.util.find_spec('playwright') is None:
                _warn_once('playwright not installed; browser fallback off')
                return None
            _default_renderer = BrowserRenderer()
        return _default_renderer


def close_browser() -> None:
    """Stop the shared browser (it starts again lazily when a page needs it)."""
    with _renderer_lock:
        r = _default_renderer
    if r is not None:
        r.close()


atexit.register(close_browser)


# ============================================================== HTML -> blocks

BLOCK_TAGS = {
    'address', 'article', 'aside', 'blockquote', 'body', 'caption', 'center', 'dd', 'details', 'dialog',
    'dir', 'div', 'dl', 'dt', 'fieldset', 'figcaption', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4',
    'h5', 'h6', 'header', 'hgroup', 'hr', 'html', 'legend', 'li', 'main', 'menu', 'nav', 'ol', 'p', 'pre',
    'section', 'summary', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'ul', 'frameset', 'frame',
}
DROP_TAGS = ('script', 'style', 'noscript', 'template', 'svg', 'iframe', 'object', 'embed', 'canvas',
             'select', 'option', 'button', 'input', 'textarea', 'map', 'video', 'audio', 'head', 'link', 'meta')
CARD_TAGS = {'div', 'li', 'article', 'section', 'td', 'address', 'figure', 'aside', 'p'}
COOKIE_RE = re.compile(r'cookie|consent|gdpr|dsgvo-banner|cmplz|borlabs|usercentrics|cookiebot|klaro|'
                       r'tarteaucitron|onetrust|iubenda|cc-window|cc_banner|privacy-banner', re.I)
NAV_CLASS_RE = re.compile(r'(^|[\s_-])(nav|navbar|navigation|menu|mainmenu|megamenu|submenu|breadcrumbs?|'
                          r'offcanvas|off-canvas|mobile-menu|skip-links?|sidenav|topbar|social|share|sharing)'
                          r'($|[\s_-])', re.I)
ASSOC_ALT_RE = re.compile(r'mitglied|member|vdiv|\bbvi\b|\bvnw\b|\bivd\b|\bbbu\b|\bgdw\b|\bvdw\b|haus ?& ?grund|'
                          r'haus und grund|verband|dda|\bdgfm\b|zertifi|siegel|tüv|tuev', re.I)
PHONE_RE = re.compile(r'(?:\+49|0049|\(0\)|\b0)[\d\s/().-]{5,}\d')
EMAIL_RE = re.compile(r'[\w.+-]+(?:@|\s?\(at\)\s?|\s?\[at\]\s?)[\w-]+(?:\.|\s?\(dot\)\s?)[\w.-]+', re.I)
KEEP = '\x1f'        # prefix: card / table row block, kept whole up to CARD_MAX_WORDS
CARD_SEP = ' · '
CARD_MAX_WORDS = 120
CONTACT_WORD_RE = re.compile(r'\b(Durchwahl|DW|Tel|Telefon|Fon|Mobil|Mobilfunk|Handy|Fax|E-?Mail|Mail)\b', re.I)
SOFT = '\x1e'        # line break inside a block (from <br>/block edges); joined with ' ' unless split
ZERO_WIDTH_RE = re.compile('[\u200b\u200c\u200d\u2060\ufeff\u00ad\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')   # + XML-invalid control chars


def decode_html(body: bytes, content_type: str = '') -> str:
    m = re.search(r'charset=["\']?([\w-]+)', content_type or '', re.I)
    cands = [m.group(1)] if m else []
    m2 = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', body[:4096], re.I)
    if m2:
        cands.append(m2.group(1).decode('ascii', 'ignore'))
    cands += ['utf-8', 'cp1252']
    for enc in cands:
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode('utf-8', 'replace')


def parse_html(html: str | bytes, content_type: str = ''):
    if isinstance(html, bytes):
        html = decode_html(html, content_type)
    html = re.sub(r'^\s*<\?xml[^>]*\?>', '', html)
    html = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', html)  # XML-illegal control chars break lxml text edits
    if not html.strip():
        html = '<html><body></body></html>'
    try:
        return lxml.html.document_fromstring(html)
    except (ValueError, lxml.etree.ParserError):
        return lxml.html.document_fromstring('<html><body></body></html>')


def _tag(el) -> str:
    t = el.tag
    return t.lower() if isinstance(t, str) else ''


def _classes(el) -> str:
    return f"{el.get('id') or ''} {el.get('class') or ''} {el.get('role') or ''}"


def _link_density(el) -> float:
    total = len(' '.join(el.text_content().split()))
    if not total:
        return 1.0
    linked = sum(len(' '.join(a.text_content().split())) for a in el.iter('a'))
    return linked / total


def clean_tree(doc, keep_footer: bool = False) -> None:
    """Remove scripts/styles, nav, cookie banners and (unless keep_footer) footers, in place."""
    for el in list(doc.iter(lxml.etree.Comment, lxml.etree.ProcessingInstruction)):
        _drop(el)
    for el in list(doc.iter(*DROP_TAGS)):
        _drop(el)
    for el in list(doc.iter()):
        if el.getparent() is None or not isinstance(el.tag, str):
            continue
        t = _tag(el)
        if t in ('html', 'body'):
            continue
        cls = _classes(el)
        hidden = el.get('hidden') is not None or el.get('aria-hidden') == 'true' or \
            re.search(r'display\s*:\s*none', el.get('style') or '', re.I)
        if t == 'nav' or 'navigation' in (el.get('role') or ''):
            _drop(el)
        elif t == 'a' and (el.get('href') or '').startswith('#') and \
                re.search(r'springen|skip to|zum (haupt)?inhalt|zur navigation', el.text_content(), re.I):
            _drop(el)
        elif t == 'footer' and not keep_footer:
            _drop(el)
        elif hidden and t in ('div', 'ul', 'span', 'section', 'nav'):
            _drop(el)
        elif COOKIE_RE.search(cls) and len(el.text_content().split()) < 400:
            _drop(el)
        elif t in ('ul', 'ol', 'div', 'aside', 'section') and NAV_CLASS_RE.search(cls) and _link_density(el) > 0.6:
            _drop(el)
        elif not keep_footer and t in ('div', 'section') and re.search(r'(^|[\s_-])(site-?)?footer($|[\s_-])', cls, re.I):
            _drop(el)


def _drop(el) -> None:
    """Remove element but keep its tail text."""
    parent = el.getparent()
    if parent is None:
        return
    tail = el.tail
    if tail:
        prev = el.getprevious()
        if prev is not None:
            prev.tail = (prev.tail or '') + tail
        else:
            parent.text = (parent.text or '') + tail
    parent.remove(el)


def decode_cfemail(hexstr: str | None) -> str | None:
    """Cloudflare e-mail protection: first byte is the XOR key, the rest the address (None if invalid)."""
    h = (hexstr or '').strip()
    try:
        raw = bytes.fromhex(h)
        if len(raw) < 4:
            return None
        addr = bytes(b ^ raw[0] for b in raw[1:]).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return None
    return addr if '@' in addr and ' ' not in addr else None


def _cf_href(el) -> str | None:
    href = (el.get('href') or '').strip()
    if '/cdn-cgi/l/email-protection#' in href:
        return decode_cfemail(href.split('#', 1)[1])
    return None


def _contact_target(a) -> str | None:
    """'tel:' / 'mailto:' target to append when the link text does not already show it."""
    href = (a.get('href') or '').strip()
    low = href.lower()
    text = a.text_content()
    cf = _cf_href(a)
    if cf:
        return None if cf.lower() in text.lower() else cf
    if low.startswith('tel:') or low.startswith('callto:'):
        num = unquote(href.split(':', 1)[1]).strip()
        if not num:
            return None
        nd, td = core.phone_key(num), core.phone_key(text)
        if nd and td and (nd.endswith(td[-6:]) or td.endswith(nd[-6:])):
            return None
        return num
    if low.startswith('mailto:'):
        addr = unquote(href[7:].split('?', 1)[0]).strip()
        if not addr or addr.lower() in text.lower():
            return None
        return addr
    return None


def _img_text(img) -> str:
    alt = ' '.join((img.get('alt') or img.get('title') or '').split())
    return f' [Bild: {alt}] ' if alt and ASSOC_ALT_RE.search(alt) else ''


class _Blocker:
    def __init__(self, doc):
        self.has_block = set()
        for el in doc.iter():
            if isinstance(el.tag, str) and _tag(el) in BLOCK_TAGS:
                for anc in el.iterancestors():
                    if anc in self.has_block:
                        break
                    self.has_block.add(anc)

    # -------------------------------------------------- inline text of an element without block children
    def inline(self, el) -> str:
        out: list[str] = []
        self._inline_into(el, out)
        return ''.join(out)

    def _inline_into(self, el, out: list[str]) -> None:
        t = _tag(el)
        if t == 'br':
            out.append(SOFT)
            return
        if t == 'img':
            out.append(_img_text(el))
            return
        if t in BLOCK_TAGS:
            out.append(SOFT)
        if el.text:
            out.append(el.text)
        for ch in el:
            if isinstance(ch.tag, str):
                self._inline_into(ch, out)
            if ch.tail:
                out.append(ch.tail)
        if t == 'a':
            tgt = _contact_target(el)
            if tgt:
                out.append(f' ({tgt})')
        elif el.get('data-cfemail') and not any(_tag(x) == 'a' and _cf_href(x) for x in el.iterancestors()):
            addr = decode_cfemail(el.get('data-cfemail'))
            if addr:
                out.append(f' ({addr})')
        if t in BLOCK_TAGS or t in ('td', 'th'):
            out.append(SOFT)

    # -------------------------------------------------- block walk
    def blocks(self, el) -> list[str]:
        t = _tag(el)
        if not t:
            return []
        if t == 'tr':
            row = self._row(el)
            if row is not None:
                return [row] if row else []
        if t == 'dl':
            dl = self._dl(el)
            if dl is not None:
                return dl
        if t in CARD_TAGS and (el in self.has_block or el.find('.//br') is not None):
            card = self._card(el)
            if card is not None:
                return card
        if el not in self.has_block:
            txt = self.inline(el)
            return [txt] if _clean(txt) else []
        out: list[str] = []
        cur: list[str] = [el.text or '']
        for ch in el:
            ct = _tag(ch)
            if ct == 'br':
                cur.append(SOFT)
            elif ct == 'img':
                cur.append(_img_text(ch))
            elif ct in BLOCK_TAGS or ch in self.has_block:
                self._flush(cur, out)
                cur = []
                out.extend(self.blocks(ch))
            elif ct:
                cur.append(self.inline(ch))
            if ch.tail:
                cur.append(ch.tail)
        self._flush(cur, out)
        return out

    @staticmethod
    def _flush(cur: list[str], out: list[str]) -> None:
        txt = ''.join(cur)
        if _clean(txt):
            out.append(txt)

    def _row(self, tr) -> str | None:
        """Table row as 'cell | cell'; None = layout row (descend instead)."""
        cells = [c for c in tr if _tag(c) in ('td', 'th')]
        if any(c.find('.//table') is not None for c in cells):
            return None
        texts = [_clean(self.inline(c)) for c in cells]
        words = sum(len(x.split()) for x in texts)
        if words > 80 and len(cells) <= 2:
            return None
        row = ' | '.join(x for x in texts if x)
        return KEEP + row if row else ''

    def _dl(self, dl) -> list[str] | None:
        """Definition list: one block per term, 'term | definition | definition'."""
        items = [c for c in dl if _tag(c) in ('dt', 'dd')]
        if not items or any(c in self.has_block for c in items) or len(items) != len([c for c in dl if _tag(c)]):
            return None
        out: list[list[str]] = []
        for c in items:
            txt = _clean(self.inline(c))
            if not txt:
                continue
            if _tag(c) == 'dt' or not out:
                out.append([txt])
            else:
                out[-1].append(txt)
        return [' | '.join(g) for g in out]

    def _contact_counts(self, el) -> tuple[int, int, bool]:
        """(phones, emails, has_contact_marker) inside el."""
        text = _clean(self.inline(el))
        hrefs = [(a.get('href') or '').lower() for a in el.iter('a')]
        tels = sum(h.startswith(('tel:', 'callto:')) for h in hrefs)
        mails = len({h for h in hrefs if h.startswith('mailto:')})
        phones = max(tels, len(PHONE_RE.findall(text)))
        emails = max(mails, len(set(m.lower() for m in EMAIL_RE.findall(text))))
        marker = bool(phones or emails or CONTACT_WORD_RE.search(text))
        return phones, emails, marker

    def _n_parts(self, el) -> int:
        return sum(1 for x in self._parts(el) if _clean(x))

    def _card(self, el) -> list[str] | None:
        """One person's contact card (name, role, Tel./Durchwahl, E-Mail, ...) -> ONE block 'part · part · ...'.

        The extraction step accepts a personal number only when name and phone are in the same
        block, so cards are kept whole up to CARD_MAX_WORDS. Containers holding several people
        (a grid of cards, several e-mails, two headings at the same level, lists/tables) are not
        merged; the walk descends into them instead."""
        text = _clean(self.inline(el))
        words = len(text.split())
        if words > CARD_MAX_WORDS or words < 3:
            return None
        phones, emails, marker = self._contact_counts(el)
        if not marker or phones > 4 or emails > 1 or (words > 45 and not (phones or emails)):
            return None
        levels = Counter(_tag(d) for d in el.iter('h1', 'h2', 'h3', 'h4', 'h5', 'h6'))
        if any(n > 1 for n in levels.values()):     # two names at the same heading level = two entries
            return None
        if el.find('.//table') is not None or len(el.findall('.//li')) > 1 and _tag(el) != 'li':
            return None
        # grid: two or more children that each look like a card of their own
        cardlike = 0
        for ch in el:
            if _tag(ch) in BLOCK_TAGS or ch in self.has_block:
                if self._contact_counts(ch)[2] and self._n_parts(ch) >= 2:
                    cardlike += 1
        if cardlike >= 2:
            return None
        parts = [p for p in (_clean(x) for x in self._parts(el)) if p]
        if len(parts) < 2:
            return None
        return [KEEP + CARD_SEP.join(parts)]

    def _parts(self, el) -> list[str]:
        out: list[str] = []
        cur: list[str] = [el.text or '']
        for ch in el:
            ct = _tag(ch)
            if ct == 'br':
                out.append(''.join(cur))
                cur = []
            elif ct in BLOCK_TAGS or ch in self.has_block:
                out.append(''.join(cur))
                cur = []
                out.extend(self._parts(ch) if ch in self.has_block else [self.inline(ch)])
            elif ct == 'img':
                cur.append(_img_text(ch))
            elif ct:
                cur.append(self.inline(ch))
            if ch.tail:
                cur.append(ch.tail)
        out.append(''.join(cur))
        res = []
        for x in out:
            res.extend(x.split(SOFT))
        return res


def _clean(s: str) -> str:
    return ' '.join(core.norm(line) for line in s.split(SOFT) if core.norm(line)).strip()


def _strip_invisible(doc) -> None:
    """Remove zero-width chars / soft hyphens (and our SOFT marker) from all text in place."""
    for el in doc.iter():
        if not isinstance(el.tag, str):
            continue
        if el.text and ZERO_WIDTH_RE.search(el.text):
            el.text = ZERO_WIDTH_RE.sub('', el.text)
        if el.tail and ZERO_WIDTH_RE.search(el.tail):
            el.tail = ZERO_WIDTH_RE.sub('', el.tail)


ABBREV = {
    'dr', 'prof', 'str', 'nr', 'tel', 'ca', 'bzw', 'inkl', 'ggf', 'evtl', 'hr', 'fr', 'st', 'dipl', 'ing',
    'sog', 'vgl', 'abs', 'max', 'min', 'mtl', 'gem', 'zzgl', 'usw', 'etc', 'bspw', 'ff', 'kfm', 'oec',
    'jur', 'rer', 'pol', 'med', 'mag', 'jun', 'sen', 'gmbh', 'co', 'mio', 'mrd', 'tsd', 'u', 'z', 'b',
    'd', 'h', 'a', 's', 'o', 'v', 'i', 'e', 'w', 'mo', 'di', 'mi', 'do', 'sa', 'so', 'jan', 'feb', 'mär',
    'apr', 'jun', 'jul', 'aug', 'sep', 'sept', 'okt', 'nov', 'dez', 'tel', 'fax', 'mob', 'allg', 'betr',
    'gegr', 'geb', 'verw', 'ehem', 'eg', 'ug', 'inh', 'ltd', 'vers', 'zt', 'ua', 'uvm', 'rd', 'qm',
}


def split_sentences(text: str) -> list[str]:
    """German-aware sentence split on . ! ? followed by an upper-case start."""
    out, start = [], 0
    for m in re.finditer(r'[.!?]["“”»)]?\s+(?=["„»(]?[A-ZÄÖÜ])', text):
        before = text[start:m.start() + 1]
        tok = re.search(r'(\S+)[.!?]$', before)
        if tok and text[m.start()] == '.':
            w = tok.group(1).lower().strip('("„')
            if w.split('.')[-1] in ABBREV or re.fullmatch(r'\d+|[a-zäöü]', w) or re.fullmatch(r'(\w\.)+\w', w):
                continue
        out.append(text[start:m.end()].strip())
        start = m.end()
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out


def _pack(units: list[str], limit: int = MAX_BLOCK_WORDS) -> list[str]:
    out, cur, n = [], [], 0
    for u in units:
        w = len(u.split())
        if cur and n + w > limit:
            out.append(' '.join(cur))
            cur, n = [], 0
        cur.append(u)
        n += w
    if cur:
        out.append(' '.join(cur))
    return out


def _hard_split(s: str, limit: int = MAX_BLOCK_WORDS) -> list[str]:
    words = s.split()
    if len(words) <= limit:
        return [s]
    # prefer clause boundaries ('; ' or ', ') near the limit
    parts = re.split(r'(?<=[;,])\s+', s)
    if len(parts) > 1 and max(len(p.split()) for p in parts) <= limit:
        return _pack(parts, limit)
    return [' '.join(words[i:i + limit]) for i in range(0, len(words), limit)]


def split_long(raw: str, limit: int = MAX_BLOCK_WORDS) -> list[str]:
    """Raw block text (SOFT line breaks allowed) -> one or more normalised texts <= limit words."""
    lines = [core.norm(l) for l in raw.split(SOFT)]
    lines = [l for l in lines if l]
    whole = ' '.join(lines)
    if len(whole.split()) <= limit:
        return [whole] if whole else []
    units: list[str] = []
    for line in lines:
        if len(line.split()) <= limit:
            units.append(line)
            continue
        for sent in split_sentences(line):
            units.extend(_hard_split(sent, limit))
    if len(lines) == 1:
        return _pack(units, limit)
    # several lines: keep line boundaries but pack small lines together
    return _pack(units, limit)


def html_to_blocks(html: str | bytes, content_type: str = '', keep_footer: bool = False) -> list[dict]:
    doc = parse_html(html, content_type)
    clean_tree(doc, keep_footer=keep_footer)
    _strip_invisible(doc)
    body = doc.find('body')
    root = body if body is not None else doc
    raw = _Blocker(doc).blocks(root)
    return _number(raw)


def _number(raw: list[str]) -> list[dict]:
    texts, seen = [], set()
    for r in raw:
        keep = r.startswith(KEEP)
        r = r.lstrip(KEEP)
        whole = _clean(r) if keep else ''
        pieces = [whole] if keep and len(whole.split()) <= CARD_MAX_WORDS else split_long(r)
        for t in pieces:
            if len(t) < 2 or not re.search(r'\w', t):
                continue
            if t in seen and len(t) > 0:
                continue
            seen.add(t)
            texts.append(t)
    return [{'id': f'b{i}', 'text': t} for i, t in enumerate(texts)]


# ============================================================== links & page facts from HTML

def extract_links(doc, base_url: str) -> list[tuple[str, str]]:
    """[(absolute_url, anchor_text)] in document order, deduped, fragments dropped. Includes frames."""
    base = base_url
    b = doc.find('.//base')
    if b is not None and b.get('href'):
        base = urljoin(base_url, b.get('href'))
    out, seen = [], set()
    for a in doc.iter('a', 'area', 'frame', 'iframe'):
        href = (a.get('href') if _tag(a) in ('a', 'area') else a.get('src')) or ''
        href = href.strip()
        if not href or href.startswith('#') or re.match(r'(mailto|tel|callto|javascript|data|whatsapp|fax):', href, re.I):
            continue
        try:
            u = normalize_url(urljoin(base, href))
        except ValueError:
            continue
        if urlsplit(u).scheme not in ('http', 'https'):
            continue
        text = ' '.join(a.text_content().split()) if _tag(a) in ('a', 'area') else ''
        if not text:
            text = ' '.join(filter(None, [a.get('title'), a.get('aria-label'), a.get('alt')] +
                                   [i.get('alt') for i in a.iter('img')]))
        k = _url_key(u)
        if k in seen:
            continue
        seen.add(k)
        out.append((u, text))
    return out


def page_title(doc) -> str:
    parts = []
    t = doc.find('.//title')
    if t is not None and t.text_content():
        parts.append(t.text_content())
    h = doc.find('.//h1')
    if h is not None:
        parts.append(h.text_content())
    return ' '.join(' '.join(parts).split())


def meta_refresh(doc, base_url: str) -> str | None:
    for m in doc.iter('meta'):
        if (m.get('http-equiv') or '').lower() == 'refresh':
            mm = re.search(r'url\s*=\s*["\']?([^"\'>\s]+)', m.get('content') or '', re.I)
            if mm:
                return normalize_url(urljoin(base_url, mm.group(1)))
    return None


def script_heavy(doc_raw) -> bool:
    """Markup of a page built by JavaScript: SPA mount point, 'enable JavaScript' notice, site
    builder, or >= 3 scripts."""
    scripts = len(doc_raw.findall('.//script'))
    html = lxml.html.tostring(doc_raw, encoding='unicode')[:200000].lower()
    spa = re.search(r'id=["\'](root|app|__next|__nuxt|svelte|ember)', html) or \
        re.search(r'enable javascript|javascript (aktivieren|einschalten)|requires javascript|wix\.com|'
                  r'jimdo|squarespace', html)
    return bool(spa) or scripts >= 3


def looks_js_only(doc_raw, blocks: list[dict]) -> bool:
    words = sum(len(b['text'].split()) for b in blocks)
    return words < 40 and script_heavy(doc_raw)


# ============================================================== dates

MONTHS = {'januar': 1, 'jan': 1, 'jänner': 1, 'februar': 2, 'feb': 2, 'märz': 3, 'maerz': 3, 'mär': 3, 'mrz': 3,
          'april': 4, 'apr': 4, 'mai': 5, 'juni': 6, 'jun': 6, 'juli': 7, 'jul': 7, 'august': 8, 'aug': 8,
          'september': 9, 'sep': 9, 'sept': 9, 'oktober': 10, 'okt': 10, 'november': 11, 'nov': 11,
          'dezember': 12, 'dez': 12, 'january': 1, 'february': 2, 'march': 3, 'may': 5, 'june': 6,
          'july': 7, 'october': 10, 'december': 12}
_MON = '|'.join(sorted(MONTHS, key=len, reverse=True))
_DATE = (rf'(?P<d>\d{{1,2}})\.\s?(?P<m>\d{{1,2}})\.\s?(?P<y>\d{{4}}|\d{{2}}\b)'
         rf'|(?P<d2>\d{{1,2}})\.?\s+(?P<mn>{_MON})\.?\s+(?P<y2>\d{{4}})'
         rf'|(?P<mn3>{_MON})\.?\s+(?P<y3>\d{{4}})'
         rf'|(?P<m4>\d{{1,2}})\s?[/.]\s?(?P<y4>\d{{4}})'
         rf'|(?P<y5>\d{{4}})-(?P<m5>\d{{2}})-(?P<d5>\d{{2}})'
         rf'|(?P<y6>(?:19|20)\d{{2}})\b(?![./]\d)')
DATE_KEY_RE = re.compile(
    rf'(?:\bStand\b(?:\s+(?:vom|am|der\s+Informationen))?|(?:zuletzt\s+)?(?:aktualisiert|geändert|überarbeitet)'
    rf'(?:\s+am)?|letzte\s+(?:Aktualisierung|Änderung)|Last\s+(?:updated|modified)|Updated|'
    rf'veröffentlicht(?:\s+am)?|Erscheinungsdatum)\s*[:\-–]?\s*(?:{_DATE})', re.I)


def detect_page_date(text: str, today_year: int | None = None) -> str | None:
    """Latest 'Stand: ...' / 'aktualisiert am ...' date printed in the text, as YYYY-MM-DD, YYYY-MM or YYYY.

    Copyright years and bare dates are ignored."""
    today_year = today_year or int(core.now()[:4])
    found: list[str] = []
    for m in DATE_KEY_RE.finditer(text):
        g = m.groupdict()
        y = mo = d = None
        if g['y']:
            d, mo, y = int(g['d']), int(g['m']), int(g['y'])
            if y < 100:
                y += 2000
        elif g['y2']:
            d, mo, y = int(g['d2']), MONTHS.get(g['mn'].lower().rstrip('.')), int(g['y2'])
        elif g['y3']:
            mo, y = MONTHS.get(g['mn3'].lower().rstrip('.')), int(g['y3'])
        elif g['y4']:
            mo, y = int(g['m4']), int(g['y4'])
        elif g['y5']:
            y, mo, d = int(g['y5']), int(g['m5']), int(g['d5'])
        elif g['y6']:
            y = int(g['y6'])
        if not y or not 1995 <= y <= today_year + 1:
            continue
        if mo is not None and not 1 <= mo <= 12:
            continue
        if d is not None and not 1 <= d <= 31:
            d = None
        if d and mo:
            found.append(f'{y:04d}-{mo:02d}-{d:02d}')
        elif mo:
            found.append(f'{y:04d}-{mo:02d}')
        else:
            found.append(f'{y:04d}')
    return max(found) if found else None


# More date sources (7 Dec 2026: only 7% of pages had a date). When several dates are found, the
# LATEST wins: an old creation date of a maintained service page must not make its facts historical.
META_DATE_KEYS = {'article:published_time', 'article:modified_time', 'og:updated_time', 'date', 'dc.date',
                  'dc.date.issued', 'dc.date.modified', 'dcterms.date', 'dcterms.modified', 'dcterms.created',
                  'last-modified', 'datepublished', 'datemodified', 'publish_date', 'pubdate'}
LD_DATE_RE = re.compile(r'"date(?:Published|Modified|Created)"\s*:\s*"(\d{4}-\d{2}-\d{2})')
ISO_RE = re.compile(r'((?:19|20)\d{2})-(\d{2})-(\d{2})')
LETTER_DATE_RE = re.compile(r'(?:^|\n|\s{2,}|·)\s*[A-ZÄÖÜ][a-zäöüß]+(?:[\s-][A-ZÄÖÜ][a-zäöüß]+)?,\s*'
                            r'(?:den\s+|im\s+)?(\d{1,2})\.\s?(\d{1,2})\.\s?((?:19|20)\d{2})\b')


def _iso_ok(y: int, m: int, d: int, today_year: int) -> str | None:
    if 1995 <= y <= today_year + 1 and 1 <= m <= 12 and 1 <= d <= 31:
        return f'{y:04d}-{m:02d}-{d:02d}'
    return None


def meta_page_date(doc, html: str = '', today_year: int | None = None) -> str | None:
    """Latest publication/modification date from HTML meta tags and JSON-LD (schema.org)."""
    today_year = today_year or int(core.now()[:4])
    found = []
    for m in doc.iter('meta'):
        key = (m.get('property') or m.get('name') or m.get('itemprop') or '').strip().lower()
        if key in META_DATE_KEYS and (iso := ISO_RE.search(m.get('content') or '')):
            found.append(_iso_ok(*map(int, iso.groups()), today_year))
    for iso in LD_DATE_RE.findall(html or ''):
        found.append(_iso_ok(*map(int, iso.split('-')), today_year))
    found = [f for f in found if f]
    return max(found) if found else None


def letter_date(text: str, today_year: int | None = None) -> str | None:
    """'Köln, den 12.03.2026' at the head of a tenant notice or letter (latest one wins)."""
    today_year = today_year or int(core.now()[:4])
    found = [_iso_ok(int(y), int(m), int(d), today_year) for d, m, y in LETTER_DATE_RE.findall(text or '')]
    found = [f for f in found if f]
    return max(found) if found else None


def pdf_meta_date(path, today_year: int | None = None) -> str | None:
    """Latest of the PDF's CreationDate / ModDate (pdfinfo -isodates)."""
    if not shutil.which('pdfinfo'):
        return None
    try:
        out = subprocess.run(['pdfinfo', '-isodates', str(path)], capture_output=True, timeout=30).stdout.decode('utf-8', 'replace')
    except (subprocess.SubprocessError, OSError):
        return None
    today_year = today_year or int(core.now()[:4])
    found = [_iso_ok(*map(int, m.groups()), today_year) for line in out.splitlines()
             if line.startswith(('CreationDate', 'ModDate')) for m in [ISO_RE.search(line)] if m]
    found = [f for f in found if f]
    return max(found) if found else None


# Static pages (home, Über uns, Leistungen, Impressum, team, contact) are the firm's current
# statement while they are online. Their CMS date is stored with source 'cms_static': facts from a
# static page last changed more than 5 years ago keep scoring but are flagged for verification in
# the call notes (7 Dec 2026). Printed 'Stand' dates and dates of dated content (news, job ads,
# tenant notices, PDFs, search pages) make facts historical as before.
STATIC_KINDS = {'home', 'impressum', 'kontakt', 'about', 'services', 'team', 'ansprechpartner', 'privacy',
                'portfolio'}


def page_dating(kind: str, text: str, doc=None, html: str = '', pdf_body: bytes | None = None) -> tuple[str | None, str | None]:
    """(page_date, source): printed > (dated content: latest of CMS, letter, PDF) | (static: CMS -> 'cms_static')."""
    printed = detect_page_date(text)
    if printed:
        return printed, 'printed'
    meta = meta_page_date(doc, html) if doc is not None else None
    if kind in STATIC_KINDS:
        return (meta, 'cms_static') if meta else (None, None)
    cands = {'cms': meta, 'letter': letter_date(text), 'pdf': pdf_date(pdf_body) if pdf_body else None}
    cands = {k: v for k, v in cands.items() if v}
    if not cands:
        return None, None
    src = max(cands, key=cands.get)
    return cands[src], src


def best_page_date(text_date: str | None, *others: str | None) -> str | None:
    """A printed 'Stand/aktualisiert' date wins; otherwise the latest of the other sources."""
    if text_date:
        return text_date
    others = [o for o in others if o]
    return max(others) if others else None


# ============================================================== PDF -> blocks

def multi_column(layout_text: str) -> bool:
    """True if many lines of `pdftotext -layout` output hold two prose runs side by side."""
    lines = [l for l in layout_text.splitlines() if len(l.strip()) > 20]
    if len(lines) < 10:
        return False
    two = 0
    for line in lines:
        parts = re.split(r'\s{3,}', line.strip(), maxsplit=1)
        if len(parts) == 2 and all(len(x) >= 15 and ' ' in x for x in parts):
            two += 1
    return two / len(lines) > 0.3


def pdf_date(body: bytes) -> str | None:
    with tempfile.TemporaryDirectory(prefix='ls_pdfd_') as td:
        p = Path(td) / 'doc.pdf'
        p.write_bytes(body)
        return pdf_meta_date(p)


def pdf_to_text(body: bytes) -> tuple[str, str]:
    """(text, method) via pdftotext -layout; OCR (tesseract deu) of the first pages if no text layer."""
    with tempfile.TemporaryDirectory(prefix='ls_pdf_') as td:
        p = Path(td) / 'doc.pdf'
        p.write_bytes(body)
        text = ''
        if shutil.which('pdftotext'):
            try:
                text = subprocess.run(['pdftotext', '-layout', '-l', str(PDF_TEXT_PAGES), '-enc', 'UTF-8', str(p), '-'],
                                      capture_output=True, timeout=90).stdout.decode('utf-8', 'replace')
            except (subprocess.SubprocessError, OSError):
                text = ''
        if len(re.sub(r'\s', '', text)) >= 80:
            lay_pages = text.split('\f')
            if any(multi_column(pg) for pg in lay_pages):
                # -layout interleaves the lines of side-by-side text columns; reading order is safer.
                # Decided per page: reports mix one-column pages and tables with two-column prose.
                try:
                    flow = subprocess.run(['pdftotext', '-l', str(PDF_TEXT_PAGES), '-enc', 'UTF-8', str(p), '-'],
                                          capture_output=True, timeout=90).stdout.decode('utf-8', 'replace')
                    flow_pages = flow.split('\f')
                    if len(flow_pages) == len(lay_pages):
                        mixed = [f if multi_column(lp) and len(f) > 0.5 * len(lp.replace(' ', '')) else lp
                                 for lp, f in zip(lay_pages, flow_pages)]
                        return '\f'.join(mixed), 'pdftotext_flow'
                    if multi_column(text) and len(flow) > 0.5 * len(text.replace(' ', '')):
                        return flow, 'pdftotext_flow'
                except (subprocess.SubprocessError, OSError):
                    pass
            return text, 'pdftotext'
        if not (shutil.which('pdftoppm') and shutil.which('tesseract')):
            return text, 'pdftotext'
        try:
            subprocess.run(['pdftoppm', '-r', '200', '-f', '1', '-l', str(PDF_OCR_PAGES), '-png', str(p),
                            str(Path(td) / 'pg')], capture_output=True, timeout=180)
            pages = []
            for img in sorted(Path(td).glob('pg*.png')):
                r = subprocess.run(['tesseract', str(img), '-', '-l', 'deu'], capture_output=True, timeout=120)
                pages.append(r.stdout.decode('utf-8', 'replace'))
            ocr = '\n\f\n'.join(pages)
        except (subprocess.SubprocessError, OSError):
            ocr = ''
        return (ocr, 'ocr') if len(re.sub(r'\s', '', ocr)) > len(re.sub(r'\s', '', text)) else (text, 'pdftotext')


def text_to_blocks(text: str) -> list[dict]:
    """Plain/PDF text -> blocks per line group (groups separated by blank lines / page breaks).

    Wide gaps (3+ spaces, layout columns) become ' | '. In table-like groups each line is a block."""
    text = text.replace('\f', '\n\n').replace('\r', '')
    raw: list[str] = []
    for group in re.split(r'\n\s*\n', text):
        lines = [re.sub(r'\s{3,}', ' | ', l.strip()) for l in group.split('\n') if l.strip()]
        if not lines:
            continue
        tabular = sum(' | ' in l for l in lines) >= max(2, (len(lines) + 1) // 2)
        if tabular:
            raw.extend(lines)
        else:
            raw.append(SOFT.join(lines))
    return _number(raw)


# ============================================================== page building

@dataclass
class Page:
    url: str
    kind: str
    status: int
    fetched_at: str
    blocks: list[dict]
    page_date: str | None = None
    page_date_source: str | None = None   # printed | cms | letter | pdf | url | cms_static
    links: list[tuple[str, str]] = field(default_factory=list)
    title: str = ''
    js_only: bool = False
    is_pdf: bool = False
    refresh_to: str | None = None
    frames: list[str] = field(default_factory=list)
    needs_render: bool = False        # plain HTML is JS-only (or a thin script-heavy home page)
    rendered: bool = False            # blocks come from the headless-browser render
    pdf_cache: Path | None = None     # cached original of a PDF; deleted once the text blocks are stored

    @property
    def content_hash(self) -> str:
        return core.digest('\n'.join(b['text'] for b in self.blocks))


def _is_pdf(res: FetchResult) -> bool:
    ct = res.content_type.lower()
    return 'pdf' in ct or res.body[:5] == b'%PDF-' or (is_pdf_url(res.final_url) and 'html' not in ct)


def _html_page(body: bytes, ct: str, final_url: str, status: int, fetched_at: str, kind: str,
               keep_footer: bool) -> Page:
    """Pure-CPU part of build_page for HTML (runs in the prepool worker process when large)."""
    html = decode_html(body, ct)
    doc_raw = parse_html(html)
    links = extract_links(doc_raw, final_url)
    title = page_title(doc_raw)
    refresh_to = meta_refresh(doc_raw, final_url)
    blocks = html_to_blocks(html, keep_footer=keep_footer)
    full_text = '\n'.join(b['text'] for b in blocks)
    js_only = looks_js_only(doc_raw, blocks)
    thin_home = kind == 'home' and len(blocks) < RENDER_HOME_BLOCKS and script_heavy(doc_raw)
    pd, src = page_dating(kind, full_text, doc_raw, html)
    page = Page(url=final_url, kind=kind, status=status, fetched_at=fetched_at, blocks=blocks,
                page_date=pd, page_date_source=src, links=links, title=title,
                js_only=js_only, needs_render=js_only or thin_home, refresh_to=refresh_to,
                frames=[normalize_url(urljoin(final_url, fr.get('src'))) for fr in doc_raw.iter('frame', 'iframe')
                        if fr.get('src') and not fr.get('src').strip().lower().startswith(('javascript:', 'data:', 'about:'))])
    return page


def build_page(res: FetchResult, kind: str, keep_footer: bool = False) -> tuple[Page | None, str | None]:
    """FetchResult -> Page (or None, error)."""
    if not res.ok:
        return None, res.error or f'http_{res.status}'
    ct = res.content_type.lower()
    if _is_pdf(res):
        text, method = pdf_to_text(res.body)
        blocks = text_to_blocks(text)
        pd, src = page_dating(kind, text, pdf_body=res.body)
        return Page(url=res.final_url, kind=kind, status=res.status, fetched_at=res.fetched_at, blocks=blocks,
                    page_date=pd, page_date_source=src, is_pdf=True, pdf_cache=res.cache_path,
                    title=method), (None if blocks else 'pdf_empty')
    if ct and not any(x in ct for x in ('html', 'xml', 'text/plain')):
        return None, 'non_html'
    if 'text/plain' in ct:
        text = decode_html(res.body, ct)
        blocks = text_to_blocks(text)
        pd, src = page_dating(kind, text)
        return Page(url=res.final_url, kind=kind, status=res.status, fetched_at=res.fetched_at, blocks=blocks,
                    page_date=pd, page_date_source=src), None
    page = prepool.run(_html_page, res.body, ct, res.final_url, res.status, res.fetched_at, kind, keep_footer,
                      size=len(res.body))
    return page, None


def build_page_render(f: Fetcher, res: FetchResult, kind: str,
                      keep_footer: bool = False) -> tuple[Page | None, str | None]:
    """build_page, but a page whose plain HTML needs JavaScript is rendered in the browser once and
    the rendered DOM is used when it yields more blocks. Otherwise the plain page is returned."""
    page, err = build_page(res, kind, keep_footer=keep_footer)
    if page is None or not page.needs_render or not f.browser:
        return page, err
    rres = f.render(res.final_url or res.url)
    if not rres.ok:
        return page, err
    rpage, rerr = build_page(rres, kind, keep_footer=keep_footer)
    if rpage is None or len(rpage.blocks) <= len(page.blocks):
        return page, err
    rpage.rendered = True
    rpage.js_only = False           # the rendered DOM is what a visitor sees, however short
    return rpage, rerr


# ============================================================== crawl one lead

FAIL_KEYS = ('dns', 'tls', 'timeout', 'connection', 'robots', 'robots_unavailable', 'http_404', 'http_4xx',
             'http_5xx', 'too_large', 'non_html', 'redirect_loop', 'pdf_empty', 'off_site', 'login_redirect')

_default_fetcher: Fetcher | None = None
_default_lock = threading.Lock()


def get_fetcher(refresh: bool = False) -> Fetcher:
    global _default_fetcher
    with _default_lock:
        if _default_fetcher is None:
            _default_fetcher = Fetcher()
        _default_fetcher.refresh = refresh
        return _default_fetcher


def _fail_bucket(err: str) -> str:
    if err.startswith('http_'):
        code = int(err[5:]) if err[5:].isdigit() else 0
        return 'http_404' if code in (404, 410) else ('http_5xx' if code >= 500 else 'http_4xx')
    return err


def _lead_get(lead, k):
    try:
        return lead[k]
    except (KeyError, IndexError):
        return None


def _home_candidates(website: str) -> list[str]:
    u = normalize_url(_with_scheme(website))
    s = urlsplit(u)
    host = s.hostname or ''
    alt_host = host[4:] if host.startswith('www.') else 'www.' + host
    other = 'http' if s.scheme == 'https' else 'https'
    out = [u, urlunsplit((other, s.netloc, s.path, s.query, '')),
           urlunsplit(('https', alt_host, s.path, s.query, '')), urlunsplit(('http', alt_host, s.path, s.query, ''))]
    seen, res = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            res.append(x)
    return res


DEAD_HOME_ERRORS = frozenset({'dns', 'http_404', 'http_410'})
_PARKED_RE = re.compile(r'(this domain (is|may be) for sale|domain (is )?(zu verkaufen|steht zum verkauf)|diese domain (steht|ist) '
                        r'(zum verkauf|zu verkaufen|noch frei|geparkt)|domain (parking|geparkt)|buy this domain|'
                        r'domain kaufen|parked (free|domain)|diese webseite ist zu verkaufen)', re.I)


def is_parked_page(home: 'Page') -> bool:
    """A near-empty home page that says the domain is parked or for sale."""
    if len(home.blocks) > 12:
        return False
    text = ' '.join(b['text'] for b in home.blocks) + ' ' + (home.title or '')
    return len(text) < 1500 and bool(_PARKED_RE.search(text))


class _Crawl:
    def __init__(self, lead, fetcher: Fetcher, max_pages: int):
        self.lead_id = _lead_get(lead, 'id')
        self.website = (_lead_get(lead, 'website') or '').strip()
        self.f = fetcher
        self.max_pages = max_pages
        self.pages: list[Page] = []
        self.done_keys: set[str] = set()
        self.failures: list[dict] = []
        self.allowed: set[str] = set()
        self.home_url: str | None = None
        self.report = {'lead_id': self.lead_id, 'website': self.website, 'home_url': None, 'pages': {},
                       'pages_total': 0, 'blocks_total': 0, 'failures': [], 'failure_counts': {},
                       'dead_site': False, 'js_only': False, 'no_website': not self.website,
                       'blocked': False, 'found': {}, 'robots_skipped': [], 'rendered_pages': 0,
                       'elapsed_s': 0}

    # ------------------------------------------------------------------ helpers
    def _fail(self, url, kind, err, status=0):
        self.failures.append({'url': url, 'kind': kind, 'error': err, 'status': status})
        if err in ('robots', 'robots_unavailable'):
            self.report['robots_skipped'].append(url)

    def _get(self, url: str, kind: str, force: bool = False) -> Page | None:
        key = _url_key(url)
        if key in self.done_keys and not force:
            return None
        self.done_keys.add(key)
        maxb = MAX_PDF_BYTES if kind == 'pdf' or is_pdf_url(url) else MAX_HTML_BYTES
        res = self.f.fetch(url, max_bytes=maxb)
        if res.final_url and self.allowed and not same_site(res.final_url, self.allowed):
            self._fail(url, kind, 'off_site', res.status)
            return None
        fkey = _url_key(res.final_url or url)
        if fkey != key:
            if fkey in self.done_keys and any(_url_key(p.url) == fkey for p in self.pages):
                return None
            self.done_keys.add(fkey)
        if res.ok and classify_link(res.final_url) == 'skip':
            self._fail(url, kind, 'login_redirect', res.status)
            return None
        page, err = build_page_render(self.f, res, kind, keep_footer=(kind == 'home'))
        if page is None or err == 'pdf_empty':
            self._fail(url, kind, err or 'unknown', res.status)
            return None
        if any(p.content_hash == page.content_hash for p in self.pages):
            return None     # same content under another URL (e.g. /kontakt/ansprechpartner = /ueber-uns/ansprechpartner)
        if kind not in ('home', 'pdf', 'impressum'):
            up = classify_page_title(page.title)
            if up and KIND_RANK.get(up, 99) < KIND_RANK.get(kind, 99):
                page.kind = up
        self.pages.append(page)
        return page

    def _pages_used(self) -> int:
        return len(self.pages)

    def _candidates(self, links, exclude_kinds=()) -> dict[str, list[tuple[str, str]]]:
        by: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for u, text in links:
            if not same_site(u, self.allowed):
                continue
            k = classify_link(u, text, self.home_url)
            if k in ('skip', 'other', 'home') or k in exclude_kinds:
                continue
            if _url_key(u) in self.done_keys:
                continue
            by[k].append((u, text))
        # prefer anchors whose text names the kind, then shorter paths, then document order
        for k, lst in by.items():
            rx = dict(KIND_PATTERNS).get(k) or PDF_RE
            lst.sort(key=lambda x: (0 if rx.search(_fold(x[1])) else 1, len(urlsplit(x[0]).path.strip('/').split('/'))))
        return by

    # ------------------------------------------------------------------ main
    def run(self) -> tuple[list[Page], dict]:
        t0 = time.monotonic()
        if not self.website:
            return [], self._finish(t0)
        self.allowed.add(regdom(self.website))
        home = None
        home_errs = []
        for cand in _home_candidates(self.website):
            self.allowed.add(regdom(cand))
            res = self.f.fetch(cand)
            if res.ok:
                self.allowed.add(regdom(res.final_url))
                self.home_url = res.final_url
                self.done_keys.update({_url_key(cand), _url_key(res.final_url)})
                home, err = build_page_render(self.f, res, 'home', keep_footer=True)
                if home is not None:
                    break
                home_errs.append((cand, err, res.status))
            else:
                home_errs.append((cand, res.error or f'http_{res.status}', res.status))
                if res.error in ('robots', 'robots_unavailable'):
                    break
        if home is None:
            for cand, err, st in home_errs[:1]:
                self._fail(cand, 'home', err, st)
            blocked = {'robots', 'robots_unavailable', 'http_401', 'http_403', 'http_429'}
            errs = [e for _, e, _ in home_errs]
            self.report['blocked'] = any(e in blocked for e in errs)
            # Dead = the site is gone: DNS failure or 404/410 on every home candidate. Robots, 401/403/429,
            # timeouts, TLS, connection errors, 5xx are 'unreachable': possibly our network or a block.
            self.report['dead_site'] = bool(errs) and all(e in DEAD_HOME_ERRORS for e in errs)
            self.report['unreachable'] = not self.report['dead_site']
            self.report['home_errors'] = errs
            return [], self._finish(t0)
        if is_parked_page(home):
            self.report['dead_site'] = True          # parked / for-sale domain: the firm's site is gone
            self.report['parked'] = True
            self.report['home_errors'] = ['parked']
            return [], self._finish(t0)
        self.pages.append(home)
        self.report['home_url'] = self.home_url
        links = list(home.links)

        # meta refresh / frames: follow to the real start page (counts as home)
        extra_home = []
        if home.refresh_to and len(home.blocks) < 15:
            extra_home.append(home.refresh_to)
            self.allowed.add(regdom(home.refresh_to))
        if len(home.blocks) < 15:
            extra_home.extend(home.frames[:2])
        for u in extra_home[:2]:
            if same_site(u, self.allowed):
                p = self._get(u, 'home')
                if p:
                    links.extend(p.links)
        self.report['js_only'] = bool(home.js_only and sum(len(p.blocks) for p in self.pages) < 8)

        cands = self._candidates(links)
        # 1. reserved slots
        reserved = [(u, 'impressum') for u, _ in cands.get('impressum', [])[:1]] + \
                   [(u, 'ansprechpartner') for u, _ in cands.get('ansprechpartner', [])[:RESERVED_ANSPRECHPARTNER]]
        queue: list[tuple[tuple, str, str]] = []
        for u, kind in reserved:
            p = self._get(u, kind)
            if p and p.kind in ('ansprechpartner', 'team'):
                self._queue_children(p, queue)
        # 2. round-robin by priority
        for r in range(10):
            for ki, k in enumerate(FETCH_KINDS):
                lst = cands.get(k, [])
                if r < len(lst):
                    queue.append(((1 + 2 * r, ki), lst[r][0], k))
        n_children = 0
        while queue and self._pages_used() < self.max_pages:
            queue.sort(key=lambda x: x[0])
            prio, u, k = queue.pop(0)
            if _url_key(u) in self.done_keys:
                continue
            p = self._get(u, k)
            if p is None:
                continue
            if prio[0] == 2:
                n_children += 1
            if p.kind in ('ansprechpartner', 'team') and prio[0] != 2:
                self._queue_children(p, queue)
            if p.kind == 'tenant':
                self._queue_pdfs(p, queue)
            if n_children >= MAX_CHILD_PAGES:
                queue = [q for q in queue if q[0][0] != 2]

        # 3. Impressum not linked from home: look in all fetched pages, then common paths
        if not any(p.kind == 'impressum' for p in self.pages):
            found = None
            for p in self.pages[1:]:
                c = self._candidates(p.links).get('impressum')
                if c:
                    found = c[0][0]
                    break
            guesses = [found] if found else [urljoin(self.home_url, x) for x in
                                              ('/impressum', '/impressum/', '/impressum.html', '/impressum.php', '/imprint')]
            for g in guesses:
                before = len(self.failures)
                p = self._get(g, 'impressum', force=True)
                if p:
                    break
                if not found:   # failed guesses are not real failures
                    del self.failures[before:]
        return self.pages, self._finish(t0)

    def _queue_children(self, parent: Page, queue) -> None:
        """Sub-pages of a team/ansprechpartner page: kinds ansprechpartner/team or URL below the parent."""
        ppath = urlsplit(parent.url).path.rstrip('/') + '/'
        j = 0
        for u, text in parent.links:
            if not same_site(u, self.allowed) or _url_key(u) in self.done_keys:
                continue
            k = classify_link(u, text, self.home_url)
            child = urlsplit(u).path.startswith(ppath) and urlsplit(u).path.rstrip('/') + '/' != ppath
            if k in ('ansprechpartner', 'team') or (child and k not in ('skip', 'pdf', 'home')):
                queue.append(((2, j), u, parent.kind if k not in ('ansprechpartner', 'team') else k))
                j += 1
            elif k == 'pdf':
                queue.append(((3, 50 + j), u, 'pdf'))
                j += 1

    def _queue_pdfs(self, parent: Page, queue) -> None:
        for j, (u, text) in enumerate(parent.links):
            if same_site(u, self.allowed) and _url_key(u) not in self.done_keys and \
                    classify_link(u, text, self.home_url) == 'pdf':
                queue.append(((3, 60 + j), u, 'pdf'))

    def _finish(self, t0) -> dict:
        rep = self.report
        kinds = Counter(p.kind for p in self.pages)
        rep['pages'] = dict(kinds)
        rep['pages_total'] = len(self.pages)
        rep['blocks_total'] = sum(len(p.blocks) for p in self.pages)
        rep['rendered_pages'] = sum(p.rendered for p in self.pages)
        rep['failures'] = self.failures
        rep['failure_counts'] = dict(Counter(_fail_bucket(f['error']) for f in self.failures))
        rep['found'] = {k: kinds.get(k, 0) > 0 for k in ('impressum', 'ansprechpartner', 'team', 'kontakt')}
        rep['elapsed_s'] = round(time.monotonic() - t0, 1)
        # own-site links seen on the pages read but not fetched (page limit): deep round 1 may fetch them
        links = [l for p in self.pages for l in p.links]
        rep['unfetched_links'] = [{'url': u, 'kind': k, 'text': (t or '')[:120]}
                                  for k, lst in self._candidates(links).items() for u, t in lst] if self.allowed else []
        return rep


# ============================================================== storage

_URL_DATE = re.compile(r'/((?:19|20)\d{2})/(0[1-9]|1[0-2])/|[/_\-]((?:19|20)\d{2})[_\-](0[1-9]|1[0-2])?')


def url_date(url: str | None, today_year: int | None = None) -> str | None:
    """Publication date from the URL path (/2018/11/, _2018_04), as YYYY-MM or YYYY; None if absent.
    Used only when the page itself prints no date (PDF newsletters in WordPress uploads)."""
    today_year = today_year or int(core.now()[:4])
    m = _URL_DATE.search(urlsplit(url or '').path)
    if not m:
        return None
    year, month = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    if not (1990 <= int(year) <= today_year):
        return None
    return f'{year}-{month}' if month else year


def store_pages(db: sqlite3.Connection, lead_id: str, pages: list[Page]) -> int:
    """Upsert pages (idempotent: id = ident(lead_id, url)). One short transaction."""
    rows_ = []
    for p in pages:
        pd, src = (p.page_date, p.page_date_source) if p.page_date else (url_date(p.url), 'url' if url_date(p.url) else None)
        rows_.append((core.ident(lead_id, p.url), lead_id, p.url, p.kind, p.fetched_at, p.status, p.content_hash,
                      pd, src, core.jdump(p.blocks)))
    if not rows_:
        return 0
    with db:
        db.executemany(
            '''INSERT INTO pages(id, lead_id, url, kind, fetched_at, status, content_hash, page_date, page_date_source,
                                 blocks_json)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, fetched_at=excluded.fetched_at,
                 status=excluded.status, content_hash=excluded.content_hash, page_date=excluded.page_date,
                 page_date_source=excluded.page_date_source, blocks_json=excluded.blocks_json''', rows_)
    for p in pages:
        if p.is_pdf and p.pdf_cache is not None and p.blocks:
            drop_cached(p.pdf_cache)       # the text is stored now; a later re-read fetches the PDF again
            p.pdf_cache = None
    return len(rows_)


def store_links(db: sqlite3.Connection, lead_id: str, links: list[dict] | None) -> int:
    """Remember own-site links found but not fetched (table site_links, fetched=0). Replaces the lead's
    unfetched rows; rows already marked fetched stay."""
    with db:
        db.execute('DELETE FROM site_links WHERE lead_id=? AND fetched=0', (lead_id,))
        db.executemany('INSERT OR IGNORE INTO site_links(lead_id,url,kind,anchor,fetched) VALUES(?,?,?,?,0)',
                       [(lead_id, l['url'], l['kind'], l.get('text')) for l in links or []])
    return len(links or [])


def unfetched_links(db: sqlite3.Connection, lead_id: str) -> list[dict]:
    """Stored links not (yet) a page of the lead, best candidates first (anchor or path names a topic)."""
    have = {_url_key(normalize_url(r['url'])) for r in core.rows(db, 'SELECT url FROM pages WHERE lead_id=?', (lead_id,))}
    out = [r for r in core.rows(db, 'SELECT url, kind, anchor FROM site_links WHERE lead_id=? AND fetched=0', (lead_id,))
           if _url_key(normalize_url(r['url'])) not in have]
    out.sort(key=lambda r: -topic_score(r['url'], r['anchor'] or '')[0])
    return out


# ============================================================== public API

def crawl_lead_pages(lead, max_pages: int = 10, refresh: bool = False,
                     fetcher: Fetcher | None = None) -> tuple[list[Page], dict]:
    """Network part only (no DB): returns (pages, report). Safe to run in worker threads."""
    f = fetcher or get_fetcher(refresh)
    return _Crawl(lead, f, max_pages).run()


def crawl_lead(db: sqlite3.Connection, lead, max_pages: int = 10, refresh: bool = False,
               fetcher: Fetcher | None = None) -> dict:
    """Crawl lead['website'] into the pages table. Returns the per-lead report."""
    pages, report = crawl_lead_pages(lead, max_pages=max_pages, refresh=refresh, fetcher=fetcher)
    store_pages(db, report['lead_id'], pages)
    store_links(db, report['lead_id'], report.get('unfetched_links'))
    return report


def fetch_impressum(db: sqlite3.Connection, lead, fetcher: Fetcher | None = None) -> str | None:
    """Fetch only the Impressum of lead['website'] (home + Impressum link / common paths) and store it.

    Same crawler, robots.txt and cache as a full crawl; no model call. Returns the Impressum URL or None.
    """
    pages, report = crawl_lead_pages(lead, max_pages=2, fetcher=fetcher)
    imp = [p for p in pages if p.kind == 'impressum']
    store_pages(db, report['lead_id'], imp)
    return imp[0].url if imp else None


def fetch_urls(db: sqlite3.Connection, lead, urls: list[str], kind: str = 'search', refresh: bool = False,
               fetcher: Fetcher | None = None) -> dict:
    """Fetch given URLs (any domain, e.g. from web search) into pages for this lead."""
    f = fetcher or get_fetcher(refresh)
    lead_id = _lead_get(lead, 'id')
    pages, failures = [], []
    seen = set()
    for u in urls:
        if not u or _url_key(normalize_url(_with_scheme(u))) in seen:
            continue
        seen.add(_url_key(normalize_url(_with_scheme(u))))
        maxb = MAX_PDF_BYTES if is_pdf_url(u) else MAX_HTML_BYTES
        res = f.fetch(u, max_bytes=maxb)
        page, err = build_page_render(f, res, kind)
        if page is None or err:
            failures.append({'url': u, 'kind': kind, 'error': err or 'unknown', 'status': res.status})
            continue
        pages.append(page)
    store_pages(db, lead_id, pages)
    return {'lead_id': lead_id, 'pages_total': len(pages), 'blocks_total': sum(len(p.blocks) for p in pages),
            'rendered_pages': sum(p.rendered for p in pages), 'failures': failures, 'failure_counts': dict(Counter(_fail_bucket(x['error']) for x in failures))}


def crawl_many(db: sqlite3.Connection, leads, workers: int = 8, max_pages: int = 10, refresh: bool = False,
               fetcher: Fetcher | None = None, progress=None) -> list[dict]:
    """Crawl many leads in a thread pool. Leads sharing a registrable domain run in one task, so a host
    is never fetched in parallel (the per-host lock enforces this anyway). Only this (calling) thread
    writes to SQLite, one short transaction per lead. A summary is saved to the runs table.
    The shared headless browser (started only if a page needed it) is closed at the end.
    Connection check on demand (fetcher.net, see NetMonitor): when the connection is down all workers
    pause and continue when it is back; leads whose fetches failed meanwhile are re-read at the end so
    they are not marked dead or unreachable. After LS_OFFLINE_MAX_MIN minutes offline OfflineTimeout is
    raised (finished leads are stored; `resume` continues later). Afterwards the page cache is pruned
    to LS_CACHE_MAX_GB.
    Memory: tasks are submitted in a sliding window and each future (with its pages) is dropped as soon as
    its result is stored; only the light reports are kept."""
    f = fetcher or get_fetcher(refresh)
    net = getattr(f, 'net', None)
    by_id = {_lead_get(ld, 'id'): ld for ld in leads}

    def work(group):
        out = []
        for ld in group:
            if net is not None:
                net.set_lead(_lead_get(ld, 'id'))
            try:
                out.append(crawl_lead_pages(ld, max_pages=max_pages, fetcher=f))
            except OfflineTimeout:
                raise
            except Exception as e:  # noqa: BLE001 - one bad site must not stop the batch
                out.append(([], {'lead_id': _lead_get(ld, 'id'), 'website': _lead_get(ld, 'website'),
                                 'error': f'{type(e).__name__}: {e}', 'pages': {}, 'pages_total': 0,
                                 'blocks_total': 0, 'failures': [], 'failure_counts': {'crash': 1},
                                 'dead_site': False, 'js_only': False}))
        return out

    started = core.now()
    reports: list[dict] = []

    def run_groups(batch_leads) -> None:
        groups: dict[str, list] = defaultdict(list)
        for ld in batch_leads:
            groups[regdom(_lead_get(ld, 'website') or '') or f"_nosite_{_lead_get(ld, 'id')}"].append(ld)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            todo = iter(list(groups.values()))
            window = max(2, workers * 2)
            pending: set = set()
            while True:
                while len(pending) < window:
                    g = next(todo, None)
                    if g is None:
                        break
                    pending.add(ex.submit(work, g))
                if not pending:
                    break
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for fut in done:
                    results = fut.result()
                    for pages, rep in results:
                        store_pages(db, rep['lead_id'], pages)
                        store_links(db, rep['lead_id'], rep.pop('unfetched_links', None))
                        reports.append(rep)
                        if progress:
                            progress(rep)
                    results = pages = None      # drop the pages
                done = fut = None

    try:
        run_groups(leads)
        for _ in range(3):                      # re-read leads that failed while the connection was down
            ids = net.pop_requeue() if net is not None else set()
            again = [r['lead_id'] for r in reports if r['lead_id'] in ids and r['lead_id'] in by_id
                     and (r.get('dead_site') or r.get('unreachable') or NET_ERRORS & set(r.get('failure_counts', {})))]
            if not again:
                break
            reports[:] = [r for r in reports if r['lead_id'] not in again]
            run_groups([by_id[i] for i in again])
    finally:
        close_browser()
        try:
            prune_cache_size(f.cache_dir if isinstance(getattr(f, 'cache_dir', None), Path) else None)
        except OSError:
            pass
    summary = {'leads': len(reports), 'pages': sum(r['pages_total'] for r in reports),
               'blocks': sum(r['blocks_total'] for r in reports),
               'dead_sites': sum(bool(r.get('dead_site')) for r in reports),
               'js_only': sum(bool(r.get('js_only')) for r in reports),
               'rendered_pages': sum(r.get('rendered_pages', 0) for r in reports),
               'impressum_found': sum(bool(r.get('found', {}).get('impressum')) for r in reports),
               'kinds': dict(sum((Counter(r['pages']) for r in reports), Counter())),
               'failures': dict(sum((Counter(r['failure_counts']) for r in reports), Counter())),
               'per_lead': reports}
    with db:
        db.execute('INSERT OR REPLACE INTO runs(id, step, started_at, finished_at, report_json) VALUES(?,?,?,?,?)',
                   (core.ident('crawl', started), 'crawl', started, core.now(), core.jdump(summary)))
    return reports


if __name__ == '__main__':   # python -m lead_scraper.crawl https://example-hausverwaltung.de
    import sys
    _db = core.connect()
    for _u in sys.argv[1:]:
        _rep = crawl_lead(_db, {'id': core.ident('adhoc', _u), 'website': _u})
        print(json.dumps({k: v for k, v in _rep.items() if k != 'failures'}, ensure_ascii=False, indent=1))


# ============================================================== topic crawl (deep pass, PLAN 5.1 step 7a)
# Own-site pages the first crawl skips but that hold KPI evidence: job ads (billing, ERP, roles),
# news and tenant notices about meters and bills, tenant/member magazines (PDF), portfolio and
# reference pages. In the Hamburg pilot 83% of the facts the web search found sat on the lead's
# own site, mostly on such pages.

TOPIC_RULES: list[tuple[int, str, re.Pattern]] = [   # (points, page kind, folded path/anchor pattern)
    (5, 'tenant', re.compile(r'\b(ablesung\w*|ablese\w*|heizkosten\w*|nebenkosten\w*|betriebskosten\w*|'
                             r'abrechnung\w*|zaehler\w*|funkzaehler|messdienst\w*|verbrauch\w*|uvi|'
                             r'unterjaehrig\w*|kalorimeter|waermemess\w*|fernables\w*|heizung)\b')),
    (4, 'job', re.compile(r'\b(karriere|jobs?|stellen\w*|stellenangebot\w*|stellenausschreibung\w*|'
                          r'stellenanzeige\w*|offene stellen|job detailseite)\b')),
    (3, 'pdf', re.compile(r'\b(mieterzeitung|mitgliederzeitung|zeitung|magazin|journal|newsletter|'
                          r'mieterinfo\w*|geschaeftsbericht\w*|jahresbericht\w*|aktuell|leistungs\w*|'
                          r'unternehmensflyer|flyer|broschuere)\b')),
    (2, 'services', re.compile(r'\b(wohnungsbestand|bestand|referenz\w*|verwaltungsobjekt\w*|'
                               r'zinshaus\w*|weg verwaltung|mietverwaltung|arbeitsbereiche|selbstverwaltung)\b')),
    (1, 'news', re.compile(r'\b(aktuelles|news|neuigkeiten|nachricht\w*|presse)\b')),
    # pages Google rarely surfaces for small firms but that state KPIs: about (members, association,
    # billing team), privacy policy (named processors: Messdienst, ERP vendor), Impressum
    # (cooperatives name their auditing association, e.g. VNW)
    (3, 'about', re.compile(r'\b(ueber uns|uber uns|wir ueber uns|unternehmen|portrait|portraet|'
                            r'wer wir sind|geschichte|genossenschaft)\b')),
    (3, 'privacy', re.compile(r'\b(datenschutz\w*)\b')),
    (2, 'impressum', re.compile(r'\b(impressum)\b')),
]
PRIVACY_RE = re.compile(r'\bdatenschutz(erklaerung|hinweise|information\w*)?\b')
JOB_DETAIL_RE = re.compile(r'\b(abrechnung\w*|buchhalt\w*|rechnungswesen|objektbetreu\w*|verwalt\w*|'
                           r'sachbearbeit\w*|immobilienkauf\w*|bestandsbetreu\w*|kundenbetreu\w*|'
                           r'hausbewirtschaft\w*|wohnanlagenmanag\w*|immobilienmanag\w*)\b')
TOPIC_SKIP_RE = re.compile(r'\b(expose\w*|immobilienangebote|immobiliensuche|kaufen|bewerbung\w*|'
                           r'initiativbewerbung|praktik\w*|ausbildung\w*|azubi\w*|duales studium|benefits|'
                           r'weiterbildung|muster\w*|bedienungsanleitung|bedienung|'
                           r'login|agb|tag|tags|category|kategorie|author|page \d+|'
                           r'feed|kommentar\w*)\b')
PAGINATION_RE = re.compile(r'(^|&)(start|page|p|seite|offset|paged)=\d+', re.I)
KIND_CAP = {'job': 3, 'pdf': 3, 'tenant': 4, 'services': 2, 'news': 2,   # pages per kind and lead
            'about': 1, 'privacy': 1, 'impressum': 1}
SITEMAP_PATHS = ('/sitemap.xml', '/sitemap_index.xml', '/wp-sitemap.xml')
MAX_SITEMAPS = 6
MAX_SITEMAP_FETCHES = 12            # all attempts, failed ones included: an index listing hundreds of dead child maps
                                    # kept one Deep lead fetching for 40+ min (12 Dec 2026)
MAX_SITEMAP_URLS = 3000
TOPIC_BUDGET = 10
LOC_RE = re.compile(rb'<loc>\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)\s*(?:\]\]>)?\s*</loc>', re.I)


def topic_score(url: str, text: str = '', today_year: int | None = None) -> tuple[int, str]:
    """(points, page kind) of an own-site URL for the topic crawl; (0, '') = not worth fetching."""
    s = urlsplit(url)
    path = unquote(s.path or '/')
    if FILE_SKIP_RE.search(path):
        return 0, ''
    hay = f'{_fold(" ".join(_fold(text).split()[:12]))} || {_fold(path)} {_fold(unquote(s.query))}'
    if PRIVACY_RE.search(_fold(path)) and not is_pdf_url(url) and not PAGINATION_RE.search(s.query or ''):
        return 3, 'privacy'                              # link classifier skips privacy pages; we want one
    if TOPIC_SKIP_RE.search(hay) or classify_link(url, text) == 'skip' or PAGINATION_RE.search(s.query or ''):
        return 0, ''
    d = url_date(url, today_year)
    if not d and (m := re.search(r'/((?:19|20)\d{2})/', path)):
        d = m.group(1)                                   # /aktuelles/2019/... (year folder)
    year = today_year or int(core.now()[:4])
    if d and int(d[:4]) < year - 5:
        return 0, ''                                     # would be historical evidence anyway (5 years)
    pdf = is_pdf_url(url)
    pts, kind = 0, ''
    for p, k, rx in TOPIC_RULES:
        if rx.search(hay):
            if k == 'pdf' and not pdf:
                continue
            if p > pts:
                pts, kind = p, k
            else:
                pts += 1                                 # several topics in one URL
    if kind == 'job' and JOB_DETAIL_RE.search(hay):
        pts += 2                                         # a job ad for billing / building management
    if pdf and kind and kind != 'pdf':
        kind = 'pdf'
    if d and int(d[:4]) >= year - 1:
        pts += 1                                         # recent
    return pts, kind


def sitemap_urls(f: 'Fetcher', home_url: str) -> list[str]:
    """Page URLs from the site's sitemaps (robots.txt Sitemap: lines, then common paths)."""
    s = urlsplit(home_url)
    origin = f'{s.scheme}://{s.netloc}'
    rp, _ = f.robots(home_url)
    todo = list((rp.site_maps() if rp else None) or []) + [origin + p for p in SITEMAP_PATHS]
    seen, out, n, tries = set(), [], 0, 0
    while todo and n < MAX_SITEMAPS and tries < MAX_SITEMAP_FETCHES and len(out) < MAX_SITEMAP_URLS:
        sm = todo.pop(0)
        if sm in seen or sm.endswith('.gz'):
            continue
        seen.add(sm)
        tries += 1
        res = f.fetch(sm, max_bytes=MAX_HTML_BYTES)
        if not res.ok or b'<loc' not in res.body[:200000].lower():
            continue
        n += 1
        locs = [m.decode('utf-8', 'replace').replace('&amp;', '&') for m in LOC_RE.findall(res.body)]
        if b'<sitemapindex' in res.body[:2000].lower():
            # child sitemaps: pages, posts and jobs first; skip image/product/tag maps
            kids = [u for u in locs if not re.search(r'image|product|tag|category|author|attachment', u, re.I)]
            kids.sort(key=lambda u: 0 if re.search(r'page|post|job|karriere|news|seite', u, re.I) else 1)
            todo = kids + todo
        else:
            out.extend(locs)
    return out[:MAX_SITEMAP_URLS]


def topic_crawl_pages(lead, have_urls: list[str], budget: int = TOPIC_BUDGET,
                      fetcher: 'Fetcher | None' = None) -> tuple[list[Page], dict]:
    """Network part: up to `budget` new own-site topic pages for one lead (no DB)."""
    f = fetcher or get_fetcher()
    website = (_lead_get(lead, 'website') or '').strip()
    rep = {'lead_id': _lead_get(lead, 'id'), 'candidates': 0, 'sitemap_urls': 0, 'fetched': 0, 'kinds': {},
           'rendered_pages': 0}
    if not website:
        return [], rep
    home = None
    allowed = {regdom(website)}
    for cand in _home_candidates(website):
        res = f.fetch(cand)                               # usually from the HTTP cache
        if res.ok:
            allowed.add(regdom(res.final_url))
            home, _ = build_page_render(f, res, 'home', keep_footer=True)
            if home:
                break
    if home is None:
        return [], rep
    done = {_url_key(u) for u in have_urls} | {_url_key(home.url)}
    links = list(home.links)
    for u in have_urls[:12]:                              # links on pages already read (cache hits)
        if same_site(u, allowed) and not is_pdf_url(u):
            r = f.fetch(u)
            p, _ = build_page_render(f, r, 'other') if r.ok else (None, None)
            if p:
                links.extend(p.links)
    sm = sitemap_urls(f, home.url)
    rep['sitemap_urls'] = len(sm)
    links.extend((u, '') for u in sm)

    year = int(core.now()[:4])
    best: dict[str, tuple[int, str, str]] = {}
    for u, text in links:
        if not same_site(u, allowed):
            continue
        k = _url_key(u)
        if k in done:
            continue
        pts, kind = topic_score(u, text, year)
        if pts >= 2 and (k not in best or pts > best[k][0]):
            best[k] = (pts, kind, u)
    rep['candidates'] = len(best)
    queue = sorted(best.values(), key=lambda x: (-x[0], len(urlsplit(x[2]).path)))
    pages: list[Page] = []
    listing_children = 0
    per_kind: Counter = Counter()
    while queue and len(pages) < budget:
        pts, kind, u = queue.pop(0)
        if _url_key(u) in done or per_kind[kind] >= KIND_CAP.get(kind, 2):
            continue
        done.add(_url_key(u))
        res = f.fetch(u, max_bytes=MAX_PDF_BYTES if is_pdf_url(u) else MAX_HTML_BYTES)
        if res.final_url and not same_site(res.final_url, allowed):
            continue
        page, err = build_page_render(f, res, kind)
        if page is None or err == 'pdf_empty' or any(p.content_hash == page.content_hash for p in pages):
            continue
        pages.append(page)
        per_kind[kind] += 1
        # job / news listings: follow their detail links that name a topic (one level)
        if kind in ('job', 'news') and listing_children < budget:
            for cu, ct in page.links:
                ck = _url_key(cu)
                if not same_site(cu, allowed) or ck in done or ck in best:
                    continue
                cp, ckind = topic_score(cu, ct, year)
                if cp and kind == 'job' and JOB_DETAIL_RE.search(_fold(ct) + ' ' + _fold(urlsplit(cu).path)):
                    cp, ckind = max(cp, 6), 'job' if not is_pdf_url(cu) else 'pdf'
                if cp >= 4:
                    best[ck] = (cp, ckind, cu)
                    queue.append((cp, ckind, cu))
                    listing_children += 1
            queue.sort(key=lambda x: (-x[0], len(urlsplit(x[2]).path)))
    rep['fetched'] = len(pages)
    rep['kinds'] = dict(Counter(p.kind for p in pages))
    rep['rendered_pages'] = sum(p.rendered for p in pages)
    return pages, rep


def topic_crawl(db: sqlite3.Connection, lead, budget: int = TOPIC_BUDGET, fetcher: 'Fetcher | None' = None) -> dict:
    """Topic crawl for one lead into the pages table; returns the report plus new page ids."""
    lid = _lead_get(lead, 'id')
    have = [r['url'] for r in core.rows(db, 'SELECT url FROM pages WHERE lead_id=?', (lid,))]
    pages, rep = topic_crawl_pages(lead, have, budget=budget, fetcher=fetcher)
    store_pages(db, lid, pages)
    rep['page_ids'] = [core.ident(lid, p.url) for p in pages]
    return rep
