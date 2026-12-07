"""Shared core: paths, config, OpenAI client, SQLite schema and small helpers.

Every module imports from here. Keep this file the single place for table definitions and
KPI enums so modules built in parallel agree on the data model (PLAN.md sections 2.1-2.5).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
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
SMALL_MODEL = os.environ.get('LS_SMALL_MODEL', 'gpt-5.4-nano')
SEARCH_MODEL = os.environ.get('LS_SEARCH_MODEL', 'gpt-5.4-mini')

UA = 'HeidiLeadResearch/0.1 (public company information; contact via heidisystems.com)'

# ---------------------------------------------------------------- KPI enums (PLAN 2.1)
SEGMENTS = ('WEG', 'rental', 'own_stock')
ROLES = ('building_manager', 'billing_staff', 'head_of_department', 'CEO_owner', 'staff')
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
CREATE TABLE IF NOT EXISTS feedback (
  lead_id TEXT, called_on TEXT, right_person TEXT, fit_as_described TEXT,
  demo_booked TEXT, opening_point TEXT, wrong_facts TEXT, notes TEXT
);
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


def phone_key(p: str | None) -> str:
    """Comparable phone key: German national digits, last 9+ digits."""
    d = digits(p)
    d = re.sub(r'^(0049|49)', '0', d)
    return d if len(d) >= 6 else ''


def domain(url: str | None) -> str:
    u = (url or '').strip()
    if not u:
        return ''
    if '://' not in u:
        u = 'https://' + u
    return (urlsplit(u).hostname or '').lower().removeprefix('www.')


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=120)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=120000')
    db.executescript(SCHEMA)
    # migrations for DBs created before a column existed
    cols = {r[1] for r in db.execute('PRAGMA table_info(usage)')}
    if 'tool_calls' not in cols:
        db.execute('ALTER TABLE usage ADD COLUMN tool_calls INTEGER DEFAULT 0')
    ccols = {r[1] for r in db.execute('PRAGMA table_info(contacts)')}
    if 'linkedin' not in ccols:                    # profile URL, '' = searched, not found (PLAN 5.1 step 8b)
        db.execute('ALTER TABLE contacts ADD COLUMN linkedin TEXT')
    if 'email_guess' not in ccols:                 # guessed e-mail JSON, never evidence (PLAN 5.1 step 8b)
        db.execute('ALTER TABLE contacts ADD COLUMN email_guess TEXT')
    pcols = {r[1] for r in db.execute('PRAGMA table_info(pages)')}
    if 'page_date_source' not in pcols:            # printed | cms | letter | pdf | url | cms_static (7 Dec 2026)
        db.execute('ALTER TABLE pages ADD COLUMN page_date_source TEXT')
    lcols = {r[1] for r in db.execute('PRAGMA table_info(leads)')}
    # name classifier label (4.4); research sample tag; broker flag source and relation (5.1 step 6b)
    for col in ('name_label', 'sample', 'crm_match', 'broker', 'broker_relation', 'broker_link'):
        if col not in lcols:
            db.execute(f'ALTER TABLE leads ADD COLUMN {col} TEXT')
    db.commit()
    return db


def rows(db: sqlite3.Connection, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in db.execute(sql, args)]


def read_key(path: Path) -> str:
    """Read an API key from a file. Never print or log the value."""
    return path.read_text().strip()


def openai_client():
    from openai import OpenAI
    return OpenAI(api_key=read_key(OPENAI_KEY_FILE))


def log_usage(db, step: str, lead_id: str | None, model: str, usage, tool_calls: int = 0) -> None:
    """Record token usage from an OpenAI response.usage object (cost filled later from a price table).
    tool_calls: number of web searches inside the call (billed per search)."""
    if usage is None:
        return
    inp = getattr(usage, 'input_tokens', None) or getattr(usage, 'prompt_tokens', 0) or 0
    out = getattr(usage, 'output_tokens', None) or getattr(usage, 'completion_tokens', 0) or 0
    db.execute('INSERT INTO usage(at,step,lead_id,model,input_tokens,output_tokens,cost_usd,tool_calls) VALUES(?,?,?,?,?,?,NULL,?)',
               (now(), step, lead_id, model, inp, out, tool_calls))
    db.commit()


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
