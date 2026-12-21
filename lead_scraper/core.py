"""Shared core: paths, config, OpenAI client, SQLite schema and small helpers.

Every module imports from here. Keep this file the single place for table definitions and
KPI enums so modules built in parallel agree on the data model (PLAN.md sections 2.1-2.5).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import random
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent          # repo root
DATA = ROOT / 'data'                                     # git-ignored
CACHE = DATA / 'cache'
DB_PATH = Path(os.environ.get('LEAD_DB', DATA / 'leads.sqlite'))
OPENAI_KEY_FILE = Path(os.environ.get('OPENAI_KEY_FILE', ROOT / 'openai.key'))
GOOGLE_KEY_FILE = Path(os.environ.get('GOOGLE_PLACES_KEY_FILE', ROOT / 'google_places.key'))

# Models are config values (PLAN 5.2).
EXTRACT_MODEL = os.environ.get('LS_EXTRACT_MODEL', 'gpt-5.4-mini')
# Qualify extraction has its own model (deep stays on EXTRACT_MODEL); default gpt-6-luna (A/B 8 Dec 2026).
QUALIFY_MODEL = os.environ.get('LS_QUALIFY_MODEL', 'gpt-6-luna')
SMALL_MODEL = os.environ.get('LS_SMALL_MODEL', 'gpt-5.4-nano')
SEARCH_MODEL = os.environ.get('LS_SEARCH_MODEL', 'gpt-5.4-mini')

UA = 'HeidiLeadResearch/0.1 (public company information; contact via heidisystems.com)'

# ---------------------------------------------------------------- KPI enums (PLAN 2.1)
SEGMENTS = ('WEG', 'rental', 'own_stock')
ROLES = ('building_manager', 'billing_staff', 'head_of_department', 'CEO_owner', 'staff')
RELEVANT_ROLES = ROLES[:-1]      # the only contacts that reach the sheet and Access; 'staff' stays in the DB (8 Dec 2026)
METER_SETUP = ('not_remote_readable', 'retrofit_planned', 'remote_readable')
CONTRACT_SIGNAL = ('end_date', 'switch_intent', 'tender')
BILLING = ('in_house', 'external_provider', 'mixed')
QUALIFIER = ('exact', 'approx', 'at_least')
UNIT_TYPE = ('residential', 'mixed', 'unspecified')
SCOPE = ('company', 'group', 'region')
PHONE_TYPE = ('mobile', 'direct_dial', 'other')
STATUS = ('found', 'found_indirect', 'not_published', 'not_researched', 'rejected')
KPI_NAMES = {1: 'portfolio_size', 2: 'segment', 3: 'personal_number', 4: 'contact_role',
             5: 'meter_setup', 6: 'meter_provider', 7: 'contract_end', 8: 'billing_method',
             9: 'tenant_concerns', 10: 'association', 11: 'erp',   # 11 = KPI 8b, under billing
             12: 'digital', 13: 'cities_active', 14: 'ownership', 15: 'legal_history'}   # context, 0 points

# ---------------------------------------------------------------- schema
SCHEMA = '''
CREATE TABLE IF NOT EXISTS leads (
  id TEXT PRIMARY KEY,            -- stable id: ident(source, source_id)
  name TEXT NOT NULL,
  legal_form TEXT,
  street TEXT, postcode TEXT, city TEXT, state TEXT,
  website TEXT, main_phone TEXT, general_email TEXT,
  lat REAL, lon REAL,
  category TEXT,                   -- Overture taxonomy primary
  source TEXT, source_ids TEXT,    -- JSON list of {source, id}
  cluster_id TEXT,                 -- dedup cluster (= id of the kept row)
  excluded TEXT,                   -- NULL or reason (non-target, PLAN 4.3)
  exclusion_evidence TEXT,         -- quote/url when excluded by website check
  caretaker_check TEXT,            -- NULL | 'flag' | 'manages' | 'meter_access' | 'neither'
  research_status TEXT DEFAULT 'not_started',  -- not_started | qualify_done | deep_done
  wave TEXT, batch TEXT,
  name_label TEXT,                 -- name classifier (PLAN 4.4)
  sample TEXT,                     -- research sample tag (e.g. pilot1); NULL = whole batch
  crm_match TEXT,                  -- JSON {monday_id, rule, status} if sales already has it (PLAN 9)
  broker TEXT,                     -- NULL | how the broker flag was set: name | name_classifier | website (PLAN 4.3)
  broker_relation TEXT,            -- broker_pm_arm | broker_sister_pm | broker_only (PLAN 5.1 step 6b)
  broker_link TEXT,                -- JSON: linked lead (sister firm or broker) + evidence
  broker_state TEXT,               -- NULL (not a broker) | proven | suspect (rule R9, 21 Dec 2026; broker set + NULL = suspect)
  broker_evidence TEXT,            -- JSON {rule: 'R9', date, codes: [...]} written by broker.classify_state
  raw_json TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS pages (
  id TEXT PRIMARY KEY,             -- ident(lead_id, url)
  lead_id TEXT NOT NULL,
  url TEXT NOT NULL,
  kind TEXT,                       -- impressum | ansprechpartner | team | kontakt | about | services | tenant | pdf | home | other | search
  fetched_at TEXT, status INTEGER, content_hash TEXT,
  page_date TEXT,                  -- date printed on page if found
  page_date_source TEXT,           -- printed | cms | letter | pdf | url | cms_static (static page: verify, not historical)
  blocks_json TEXT                 -- JSON list of {"id": "b0", "text": "..."}
);
CREATE TABLE IF NOT EXISTS facts (
  id TEXT PRIMARY KEY,
  lead_id TEXT NOT NULL,
  kpi INTEGER NOT NULL,            -- 1..11 (11 = ERP, KPI 8b)
  value_json TEXT NOT NULL,        -- KPI-specific JSON (see FACT_VALUE_DOC)
  status TEXT NOT NULL,            -- STATUS
  page_id TEXT, url TEXT, block_id TEXT,
  quote TEXT,                      -- span sliced by code from the block
  evidence_date TEXT,              -- page/ad date if known
  historical INTEGER DEFAULT 0,
  reason TEXT,                     -- why rejected / indirect / note
  pass TEXT,                       -- qualify | deep | review | directory | manual
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS contacts (
  id TEXT PRIMARY KEY,
  lead_id TEXT NOT NULL,
  person TEXT, role TEXT, role_text TEXT,
  mgmt_type TEXT,                  -- WEG | rental | own_stock | NULL (= all types)
  responsibility TEXT,             -- buildings / addresses / districts as published
  phone TEXT, phone_type TEXT, email TEXT,
  same_as_owner INTEGER DEFAULT 0,
  page_id TEXT, url TEXT, block_id TEXT, quote TEXT,
  status TEXT DEFAULT 'found',
  linkedin TEXT,                   -- senior contacts: profile URL from web search; '' = not found
  linkedin_unsure INTEGER,         -- 1 = link from indirect evidence (<80% sure), shown as '(unsicher)'; NULL/0 = sure
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS scores (
  lead_id TEXT PRIMARY KEY,
  tier TEXT, fit INTEGER, fit_breakdown TEXT,
  access INTEGER, access_label TEXT, access_by_type TEXT,  -- JSON {type: {contact_id, access, label}}
  building_manager_found INTEGER,
  research_gaps TEXT, call_notes TEXT,
  checked TEXT DEFAULT 'not_checked',
  scored_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, step TEXT, started_at TEXT, finished_at TEXT, report_json TEXT
);
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, step TEXT, lead_id TEXT, model TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
  tool_calls INTEGER DEFAULT 0     -- web searches inside the call (billed per search)
);
CREATE TABLE IF NOT EXISTS page_reads (   -- blocks of a page sent to a model, per pass (8 Dec 2026)
  page_id TEXT NOT NULL, pass TEXT NOT NULL, block_ids TEXT, model TEXT, at TEXT,
  PRIMARY KEY (page_id, pass)
);
CREATE TABLE IF NOT EXISTS site_links (   -- own-site links the crawler found; fetched=0: seen, not fetched (max_pages)
  lead_id TEXT NOT NULL, url TEXT NOT NULL, kind TEXT, anchor TEXT, fetched INTEGER DEFAULT 0,
  PRIMARY KEY (lead_id, url)
);
CREATE TABLE IF NOT EXISTS lead_failures (   -- a lead whose step raised; cleared when it succeeds (7 Dec 2026)
  lead_id TEXT NOT NULL, step TEXT NOT NULL, error TEXT, attempts INTEGER DEFAULT 1, at TEXT,
  PRIMARY KEY (lead_id, step)
);
CREATE TABLE IF NOT EXISTS feedback (
  lead_id TEXT, called_on TEXT, right_person TEXT, fit_as_described TEXT,
  demo_booked TEXT, opening_point TEXT, wrong_facts TEXT, notes TEXT
);
CREATE TABLE IF NOT EXISTS channels (   -- company/personal phones and e-mails found by pattern matching (8 Dec 2026)
  id TEXT PRIMARY KEY,             -- ident(lead_id, kind, key)
  lead_id TEXT NOT NULL,
  kind TEXT NOT NULL,              -- phone | email
  value TEXT NOT NULL,             -- normalised as printed (e-mail lower case)
  label TEXT NOT NULL,             -- office | direct | mobile | unclear | third_party
  contact_id TEXT,                 -- person it belongs to (direct / mobile)
  page_id TEXT, url TEXT, block_id TEXT, quote TEXT,
  source TEXT,                     -- rule | deep_rule | llm
  reason TEXT,
  created_at TEXT,
  seen INTEGER DEFAULT 1,          -- blocks that show the value (ranking in the sheet)
  status TEXT DEFAULT 'pending'    -- pending (Qualify-time pattern match) | confirmed (owner established in the Deep step)
);
CREATE INDEX IF NOT EXISTS channels_lead ON channels(lead_id);
CREATE INDEX IF NOT EXISTS facts_lead ON facts(lead_id);
CREATE INDEX IF NOT EXISTS pages_lead ON pages(lead_id);
CREATE INDEX IF NOT EXISTS contacts_lead ON contacts(lead_id);
'''

FACT_VALUE_DOC = '''value_json per KPI:
1 portfolio_size: {"number": int, "qualifier": QUALIFIER, "unit_type": UNIT_TYPE, "scope": SCOPE, "geography": str|null}
2 segment:        {"segment": SEGMENTS}             (one fact per segment)
3 personal_number: stored on contacts (phone, phone_type); no facts row needed
4 contact_role:    stored on contacts; no facts row needed
5 meter_setup:    {"setup": METER_SETUP, "building_group": str|null}
6 meter_provider: {"provider": str}                 ("in_house" allowed)
7 contract_end:   {"signal": CONTRACT_SIGNAL, "date": "YYYY-MM-DD"|"YYYY"|null, "provider": str|null}
8 billing_method: {"billing": BILLING, "provider": str|null}
9 tenant_concerns:{"reviews_read": int, "metering_reviews": int, "themes": [str], "latest": "YYYY-MM-DD"|null}
10 association:   {"association": str}              (VDIV, BVI, BBU, VNW, ..., one fact each)
'''


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def digest(s: str | bytes) -> str:
    return hashlib.sha256(s.encode() if isinstance(s, str) else s).hexdigest()


def ident(*parts: str) -> str:
    return digest('|'.join(str(p) for p in parts))[:20]


def norm(s: str | None) -> str:
    return ' '.join(unicodedata.normalize('NFKC', s or '').split())


def digits(s: str | None) -> str:
    return re.sub(r'\D', '', s or '')


# real 049x area codes (Ostfriesland / Emsland): "+49 4921 ..." must not be read as a doubled country code
_REAL_049 = re.compile(r'^(?:491|492\d|493[1-9]|494[1-9]|495\d|496[1-8]|497[1-7])')
_SEPS = r'[\s\-\u2013/.]*'


def normalize_phone(raw: str | None, postcode: str | None = None) -> str | None:
    """Printed phone number repaired: doubled country code ('+4949 211 ...' -> '+49 211 ...', unless the lead's
    postcode is in the 049x area-code region (26xxx / 49xxx) or, without a postcode, the rest is a real 049x number)
    and a trunk 0 after the country code ('+49 0211', '+ 049 211', '+49 (0) 211' -> '+49 211').
    A number that needs neither is returned unchanged."""
    if not raw or not raw.strip():
        return raw
    s = re.sub(r'\(\s*0\s*\)', ' ', raw.strip())
    m = re.match(r'^\+\s*0?49(?P<rest>.*)$', s, re.S)
    if not m:
        return raw
    rest = m.group('rest')
    changed = s != raw.strip() or bool(re.match(r'^\+\s*049', s))
    if re.match(rf'^{_SEPS}0+{_SEPS}\d', rest):                       # trunk 0 after the country code
        rest, changed = re.sub(rf'^{_SEPS}0+', '', rest), True
    d = re.sub(r'\D', '', rest)
    if d.startswith('49') and len(d) >= 8:                              # doubled country code
        pc = re.sub(r'\D', '', postcode or '')
        genuine = pc[:2] in ('26', '49') if len(pc) >= 2 else bool(_REAL_049.match(d))
        if not genuine:
            rest, changed = re.sub(rf'^{_SEPS}49', '', rest, count=1), True
            rest = re.sub(rf'^{_SEPS}0+(?={_SEPS}\d)', '', rest)
    return '+49' + (' ' if ' ' in raw.strip() else '') + rest.strip() if changed else raw


DATE_RX = re.compile(r'\b\d{1,2}\s*\.\s*\d{1,2}\s*\.\s*(?:\d{4}|\d{2})\b')
_NOISE_PHONE = re.compile(r'^(?:0{4,}|1{6,})')


def sane_phone(raw: str | None) -> bool:
    """Stored value is a phone number at all: no date, starts with 0 or +, and a German number has an area code and
    at least 7 digits. Foreign '+43 ...' numbers and overlong ones pass."""
    r = (raw or '').strip().lstrip('( ')
    if not r or DATE_RX.search(r) or r[0] not in '0+':
        return False
    k = phone_key(raw)
    if _NOISE_PHONE.match(k) or _NOISE_PHONE.match(digits(raw)):
        return False
    german = r.startswith('+49') or (r[0] == '0' and not r.startswith('00')) or r.startswith('+ 49') or r.startswith('+049')
    return len(k) >= 7 and k.startswith('0') if german else len(digits(raw)) >= 7


def clean_phone_value(raw: str | None, postcode: str | None = None) -> str | None:
    """THE gate for every phone that is written to leads.main_phone / contacts.phone: normalised (doubled +4949,
    '+49 0', '(0)') and None when it is no phone number (date, no area code, too short). New writers call this."""
    if not raw or not str(raw).strip():
        return None
    v = normalize_phone(str(raw).strip(), postcode)
    return v.strip() if sane_phone(v) else None


def phone_key(p: str | None) -> str:
    """Comparable phone key: German national digits (country code and a trunk 0 after it dropped, a doubled '4949'
    only when the rest is not a real 049x number)."""
    if p and p.lstrip().startswith('+'):
        p = normalize_phone(p)
    d = re.sub(r'^(0049|49)0*', '0', digits(p))
    return d if len(d) >= 6 else ''


_DOMAIN_CACHE: dict = {}


def domain(url: str | None) -> str:
    """Host of a URL / bare host, lower-case, without 'www.'. Pure function of the string, memoised (bounded)."""
    if not isinstance(url, str):
        return _domain(url)
    hit = _DOMAIN_CACHE.get(url)
    if hit is None:
        hit = _domain(url)
        if len(_DOMAIN_CACHE) >= 262144:
            _DOMAIN_CACHE.clear()
        _DOMAIN_CACHE[url] = hit
    return hit


def _domain(url: str | None) -> str:
    u = (url or '').strip()
    if not u:
        return ''
    if '://' not in u:
        u = 'https://' + u
    return (urlsplit(u).hostname or '').lower().removeprefix('www.')


def safe_tag(tag: str, max_len: int = 120) -> str:
    """Length-safe form of a batch tag for file names. Short tags are returned unchanged; a long one (many city slugs
    joined with '+' or ',') becomes '<first 3 slugs>+<N>-more-<sha1[:8] of the full tag>' (deterministic, no collisions)."""
    tag = str(tag)
    if len(tag.encode('utf-8')) <= max_len:
        return tag
    parts = [p for p in re.split(r'[+,]', tag) if p]
    suffix = f"+{max(len(parts) - 3, 0)}-more-{hashlib.sha1(tag.encode('utf-8')).hexdigest()[:8]}"
    head = '+'.join(parts[:3])
    room = max_len - len(suffix.encode('utf-8'))
    head = head.encode('utf-8')[:max(room, 1)].decode('utf-8', 'ignore')
    return head + suffix


def reports_dir(db) -> Path:
    """data/reports next to the database file (tests use a temp DB, so their reports stay in the temp dir).
    Env LS_REPORTS_DIR overrides it (a test rerun must not overwrite the real reports)."""
    if os.environ.get('LS_REPORTS_DIR'):
        return Path(os.environ['LS_REPORTS_DIR'])
    f = next((r[2] for r in db.execute('PRAGMA database_list') if r[1] == 'main' and r[2]), None)
    return (Path(f).parent if f else DATA) / 'reports'


def connect(path: Path | str = DB_PATH, isolation_level: str | None = '') -> sqlite3.Connection:
    """isolation_level: '' (default, deferred) or 'IMMEDIATE': an implicit transaction then starts with BEGIN IMMEDIATE and
    waits on busy_timeout instead of failing on a read-to-write upgrade (batch threads of the runner, LS_INFLIGHT>1)."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # batch-thread connections (IMMEDIATE) wait up to 10 min: the other batch may hold the write lock for minutes
    # (discover of a big city writes thousands of rows in one transaction; 'database is locked' on 11 Dec 2026)
    # all connections: the runner's main thread also writes (status, backups) next to two batch threads
    bt = 600
    db = sqlite3.connect(path, timeout=bt, isolation_level=isolation_level)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute(f'PRAGMA busy_timeout={bt * 1000}')
    db.executescript(SCHEMA)
    # migrations for DBs created before a column existed
    cols = {r[1] for r in db.execute('PRAGMA table_info(usage)')}
    if 'tool_calls' not in cols:
        db.execute('ALTER TABLE usage ADD COLUMN tool_calls INTEGER DEFAULT 0')
    if 'batch_key' not in cols:                    # runner batch that produced a usage row without a lead (LS_INFLIGHT>1)
        db.execute('ALTER TABLE usage ADD COLUMN batch_key TEXT')
    ccols = {r[1] for r in db.execute('PRAGMA table_info(contacts)')}
    if 'linkedin' not in ccols:                    # profile URL, '' = searched, not found (PLAN 5.1 step 8b)
        db.execute('ALTER TABLE contacts ADD COLUMN linkedin TEXT')
    if 'linkedin_unsure' not in ccols:             # 1 = unsure link (indirect evidence), NULL/0 = sure (16 Dec 2026)
        db.execute('ALTER TABLE contacts ADD COLUMN linkedin_unsure INTEGER')
    if 'email_guess' not in ccols:                 # guessed e-mail JSON, never evidence (PLAN 5.1 step 8b)
        db.execute('ALTER TABLE contacts ADD COLUMN email_guess TEXT')
    if 'seen' not in {r[1] for r in db.execute('PRAGMA table_info(channels)')}:
        db.execute('ALTER TABLE channels ADD COLUMN seen INTEGER DEFAULT 1')
    if 'status' not in {r[1] for r in db.execute('PRAGMA table_info(channels)')}:
        db.execute("ALTER TABLE channels ADD COLUMN status TEXT DEFAULT 'pending'")
    pcols = {r[1] for r in db.execute('PRAGMA table_info(pages)')}
    if 'page_date_source' not in pcols:            # printed | cms | letter | pdf | url | cms_static (7 Dec 2026)
        db.execute('ALTER TABLE pages ADD COLUMN page_date_source TEXT')
    lcols = {r[1] for r in db.execute('PRAGMA table_info(leads)')}
    # name classifier label (4.4); research sample tag; broker flag source and relation (5.1 step 6b)
    for col in ('name_label', 'sample', 'crm_match', 'broker', 'broker_relation', 'broker_link',
                'broker_state', 'broker_evidence'):
        if col not in lcols:
            db.execute(f'ALTER TABLE leads ADD COLUMN {col} TEXT')
    # per-batch lookups (discover / merge / cross-city: WHERE batch=? [AND excluded IS NULL]) were full scans of leads
    if 'batch' in lcols:
        db.execute('CREATE INDEX IF NOT EXISTS leads_batch_excluded ON leads(batch, excluded)')
    db.commit()
    return db


def rows(db: sqlite3.Connection, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in db.execute(sql, args)]


def read_key(path: Path) -> str:
    """Read an API key from a file. Never print or log the value."""
    return path.read_text().strip()


def openai_client():
    from openai import OpenAI
    # max_retries=0: with_retry below is the only retry layer (the SDK default would multiply attempts)
    from openai import Timeout
    # the SDK default waits 600 s per read: a connection that silently died (network blip, 12 Dec 2026) held all 48
    # find_website threads for 30+ min, x5 attempts. 300 s is far above the slowest normal call (web search).
    t = float(os.environ.get('LS_OPENAI_TIMEOUT', '300'))
    return OpenAI(api_key=read_key(OPENAI_KEY_FILE), max_retries=0, timeout=Timeout(t, connect=10.0))


# ---------------------------------------------------------------- retries (7 Dec 2026)
RETRY_ATTEMPTS = 5
RETRY_BASE = 1.0           # seconds; delay doubles per attempt, plus jitter
RETRY_MAX_DELAY = 60.0
_TRANSIENT_NAMES = {'APITimeoutError', 'APIConnectionError', 'Timeout', 'ReadTimeout', 'ConnectTimeout',
                    'ConnectionError', 'RemoteProtocolError', 'ReadError', 'ConnectError'}


def is_transient(e: Exception) -> bool:
    """429, 5xx, timeouts and connection errors; every other 4xx (bad request, auth) is final."""
    status = getattr(e, 'status_code', None)
    if isinstance(status, int):
        return status == 429 or status >= 500
    return isinstance(e, (TimeoutError, ConnectionError)) or type(e).__name__ in _TRANSIENT_NAMES


def retry_after(e: Exception) -> float | None:
    h = getattr(getattr(e, 'response', None), 'headers', None) or {}
    try:
        if h.get('retry-after-ms'):
            return float(h['retry-after-ms']) / 1000
        if h.get('retry-after'):
            return float(h['retry-after'])
    except (TypeError, ValueError):
        pass
    return None


def with_retry(fn, *args, attempts: int = RETRY_ATTEMPTS, sleep=None, **kw):
    """Call fn; retry transient errors with exponential backoff and jitter, honouring Retry-After."""
    for n in range(attempts):
        try:
            return fn(*args, **kw)
        except Exception as e:  # noqa: BLE001
            if n == attempts - 1 or not is_transient(e):
                raise
            delay = retry_after(e)
            if delay is None:
                delay = RETRY_BASE * 2 ** n * (1 + random.random() / 2)
            (sleep or time.sleep)(min(delay, RETRY_MAX_DELAY))


def create_response(client, **body):
    """client.responses.create with retries; the one way to call OpenAI."""
    return with_retry(client.responses.create, **body)


# ---------------------------------------------------------------- cost (7 Dec 2026)
# USD per 1M tokens (input, output): docs/development-log.md "Cheaper-model test"; nano is an estimate.
PRICES = {'gpt-5.4-mini': (0.75, 4.50), 'gpt-5.4-nano': (0.20, 1.25), 'gpt-6-luna': (0.10, 0.50)}
SEARCH_CALL_USD = 0.01     # one web_search tool call (OpenAI list price, $10 per 1k)
QUALIFY_EXTRACT_USD = 0.0015   # measured 8 Dec 2026: A/B on 40 leads, gpt-6-luna with cleanup + relevance selection, sync price (batch: half). Was 0.0098 on mini
FIND_WEBSITE_USD = 0.054       # measured: usage log search.find_website, 183 calls (~4 searches each)
DEEP_EXTRACT_USD = 0.0135      # of DEEP_USD: extraction tokens at sync price (halved in a batch)
DEEP_USD = 0.049               # measured 8 Dec 2026: 10 leads, luna round 1 + mini round 2 extraction, sync (searches ~$0.03). Was 0.103


BATCH_FACTOR = 0.5            # Batch API: half price for tokens


def cost_usd(model: str, inp: int, out: int, tool_calls: int = 0) -> float:
    pin, pout = PRICES.get(model, PRICES['gpt-5.4-mini'])      # unknown model: priced as mini (safe side)
    return (inp * pin + out * pout) / 1e6 + tool_calls * SEARCH_CALL_USD


_spend_lock = threading.Lock()
SPEND = [0.0]               # USD logged by this process; Guard budgets are relative to it


def spent() -> float:
    return SPEND[0]


class Guard:
    """Stops a step from starting new leads: budget cap (USD, relative to now) or failure rate above
    max_fail_pct once min_leads finished. In-flight leads finish. Thread-safe."""

    def __init__(self, budget_usd: float | None = None, max_fail_pct: float | None = None, min_leads: int = 10):
        self.budget, self.pct, self.min_leads = budget_usd, max_fail_pct, min_leads
        self.base, self.done, self.failed, self.skipped, self.reason = spent(), 0, 0, 0, None
        self.lock = threading.Lock()

    def can_start(self) -> bool:
        with self.lock:
            if self.reason is None and self.budget is not None and spent() - self.base >= self.budget:
                self.reason = f'budget ${self.budget:.2f} reached'
            if self.reason is None and self.pct is not None and self.done >= self.min_leads \
                    and 100 * self.failed / self.done > self.pct:
                self.reason = f'failure rate {100 * self.failed / self.done:.1f}% above {self.pct}%'
            if self.reason:
                self.skipped += 1
            return self.reason is None

    def record(self, ok: bool) -> None:
        with self.lock:
            self.done += 1
            self.failed += not ok

    def report(self) -> dict:
        return {'stopped': self.reason, 'not_started': self.skipped, 'failed': self.failed,
                'spent_usd': round(spent() - self.base, 4)}


# ---------------------------------------------------------------- failed leads
def record_failure(db, lead_id: str, step: str, error: str) -> None:
    with write_lock:
        db.execute('INSERT INTO lead_failures(lead_id,step,error,attempts,at) VALUES(?,?,?,1,?) '
                   'ON CONFLICT(lead_id,step) DO UPDATE SET error=excluded.error, attempts=attempts+1, at=excluded.at',
                   (lead_id, step, (error or '')[:300], now()))
        db.commit()


def clear_failures(db, lead_ids, step: str) -> None:
    ids = [(i, step) for i in lead_ids]
    if ids:
        with write_lock:
            db.executemany('DELETE FROM lead_failures WHERE lead_id=? AND step=?', ids)
            db.commit()


MAX_ATTEMPTS = 3      # a lead failing this often is skipped by normal runs; --retry-failed still takes it (7 Dec 2026)


def gave_up_ids(db, step: str) -> set[str]:
    return {r['lead_id'] for r in rows(db, 'SELECT lead_id FROM lead_failures WHERE step=? AND attempts>=?',
                                       (step, MAX_ATTEMPTS))}


def failed_ids(db, step: str) -> set[str]:
    return {r['lead_id'] for r in rows(db, 'SELECT lead_id FROM lead_failures WHERE step=?', (step,))}


# ---------------------------------------------------------------- one writer at a time
# WAL allows one writer; busy_timeout covers waiting, but a read-then-write upgrade can fail at once
# with "database is locked". Short writes from worker threads take this lock (same process).
write_lock = threading.RLock()


BATCH_CTX = threading.local()    # .key = runner batch key of this thread (set by runplan.Runner), stored in usage.batch_key


def log_usage(db, step: str, lead_id: str | None, model: str, usage, tool_calls: int = 0) -> None:
    """Record token usage from an OpenAI response.usage object and its cost (PRICES).
    tool_calls: number of web searches inside the call (billed per search)."""
    if usage is None:
        return
    inp = getattr(usage, 'input_tokens', None) or getattr(usage, 'prompt_tokens', 0) or 0
    out = getattr(usage, 'output_tokens', None) or getattr(usage, 'completion_tokens', 0) or 0
    cost = cost_usd(model, inp, out, tool_calls) * (BATCH_FACTOR if step.endswith('_batch') else 1)
    with _spend_lock:
        SPEND[0] += cost
    bkey = getattr(BATCH_CTX, 'key', None) if lead_id is None else None     # rows with a lead are tied to a batch by the lead
    with write_lock:
        if bkey:
            db.execute('INSERT INTO usage(at,step,lead_id,model,input_tokens,output_tokens,cost_usd,tool_calls,batch_key) VALUES(?,?,?,?,?,?,?,?,?)',
                       (now(), step, lead_id, model, inp, out, cost, tool_calls, bkey))
        else:
            db.execute('INSERT INTO usage(at,step,lead_id,model,input_tokens,output_tokens,cost_usd,tool_calls) VALUES(?,?,?,?,?,?,?,?)',
                       (now(), step, lead_id, model, inp, out, cost, tool_calls))
        db.commit()


def cache_report(root: Path | None = None) -> dict:
    """Size in MB per data/ subdirectory and per cache kind (page cache = cache/http)."""
    def size(p: Path) -> int:
        return sum(f.stat().st_size for f in p.rglob('*') if f.is_file()) if p.exists() else 0
    root = Path(root or DATA)
    return {'data_mb': {d.name: round(size(d) / 1e6, 1) for d in sorted(root.iterdir()) if d.is_dir()},
            'cache_mb': {d.name: round(size(d) / 1e6, 1) for d in sorted((root / 'cache').glob('*')) if d.is_dir()}}


def prune_cache(kind: str, older_than_days: int, apply: bool = False, root: Path | None = None) -> dict:
    """Delete cache files of one kind (e.g. 'http') not modified for N days. Dry run unless apply."""
    cutoff = time.time() - older_than_days * 86400
    base = Path(root or CACHE) / kind
    old = [f for f in base.rglob('*') if f.is_file() and f.stat().st_mtime < cutoff] if base.exists() else []
    mb = round(sum(f.stat().st_size for f in old) / 1e6, 1)
    if apply:
        for f in old:
            f.unlink()
    return {'kind': kind, 'files': len(old), 'mb': mb, 'deleted': apply}


def jdump(o) -> str:
    return json.dumps(o, ensure_ascii=False, sort_keys=True)


def atomic_write(path: Path, data: str | bytes) -> None:
    """Write via a temp file unique to this process and thread, then rename.
    Two runs (or threads) writing the same cache key must not share a temp path."""
    import threading
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    if isinstance(data, bytes):
        tmp.write_bytes(data)
    else:
        tmp.write_text(data, encoding='utf-8')
    tmp.replace(path)
