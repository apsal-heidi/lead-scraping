"""Fact extraction for one lead: pages -> one Structured-Outputs call -> code checks -> DB.

PLAN 5.1 steps 3-6 (extract, check in code, non-target website check, associations), 5.2.

    extract_lead(db, lead_id, page_ids=None, pass_='qualify')     # one lead, synchronous
    extract_many(db, lead_ids, workers=4)                           # pilot default (sync, threaded calls)
    build_batch_requests(db, lead_ids) -> Path                      # Batch API input (.jsonl + .meta.json)
    ingest_batch_results(db, results_path)                          # Batch API output -> DB

Model calls run in worker threads; every DB read/write stays on the caller's thread.
"""
from __future__ import annotations

import functools
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from . import core
from . import checks
from . import prepool
from .checks import Ctx, Page, check_output
from .core import EXTRACT_MODEL, QUALIFY_MODEL, ident, jdump, log_usage, norm, now, rows
from .prompts import FIELD_GUIDE, text_format

TOKEN_BUDGET = int(os.environ.get('LS_EXTRACT_TOKENS', 20000))
CHARS_PER_TOKEN = 3.5                      # German web text, conservative
EFFORT = os.environ.get('LS_EXTRACT_EFFORT', 'low')
# Qualify input: clean the pages and send only the relevant blocks (LS_QUALIFY_SELECT=0 = old path:
# whole pages up to the budget, keyword sections only for long pages).
QUALIFY_SELECT = os.environ.get('LS_QUALIFY_SELECT', '1') == '1'
# models that reject the reasoning.effort parameter (comma list)
NO_REASONING_MODELS = {m for m in os.environ.get('LS_NO_REASONING_MODELS', '').split(',') if m}
DEEP_EFFORT = os.environ.get('LS_DEEP_EFFORT', EFFORT)          # deep pass may reason longer
# deep pass: pages longer than this get their own call (full budget); shorter ones are bundled
DEEP_SPLIT = os.environ.get('LS_DEEP_SPLIT', '0') == '1'
# deep search rounds read with their own model (8 Dec 2026): round 1 luna (cheap, unsent parts + new pages),
# round 2/3 mini (qualify pages in full + new pages)
DEEP_MODELS = {1: os.environ.get('LS_DEEP1_EXTRACT_MODEL', 'gpt-6-luna'),
               2: os.environ.get('LS_DEEP2_EXTRACT_MODEL', 'gpt-5.4-mini'),
               3: os.environ.get('LS_DEEP2_EXTRACT_MODEL', 'gpt-5.4-mini')}
LONG_PAGE_CHARS = 12000
BUNDLE_CHARS, BUNDLE_PAGES = 30000, 3
MAX_OUTPUT_TOKENS = 12000
PRIORITY = ('impressum', 'ansprechpartner', 'team', 'kontakt', 'services', 'tenant', 'pdf',
            'about', 'home', 'other')
FIRST_CAP = {k: 12000 for k in PRIORITY[:7]}      # chars per page in the first allocation round
OTHER_CAP = 4000
BATCH_DIR = core.DATA / 'batches'


# ------------------------------------------------------------------ input building
@dataclass
class Prepared:
    lead: dict
    pass_: str
    ctx: Ctx
    input_text: str
    page_ids: list[str]
    full_scope: bool                       # all pages of the lead were offered (not a subset)
    model: str | None = None               # model for this call (None: model_for(pass_))
    merge: bool = False                    # deep rounds: add to earlier facts instead of replacing them per page

    @property
    def lead_id(self) -> str:
        return self.lead['id']


def _blocks(page: dict) -> list[dict]:
    try:
        bl = json.loads(page.get('blocks_json') or '[]')
    except json.JSONDecodeError:
        return []
    return [b for b in bl if isinstance(b, dict) and b.get('id') and (b.get('text') or '').strip()]


def _prio(page: dict) -> tuple:
    kind = page.get('kind') or 'other'
    return (PRIORITY.index(kind) if kind in PRIORITY else len(PRIORITY), len(page.get('url') or ''))


def load_pages(db, lead_id: str, page_ids=None) -> list[dict]:
    pages = rows(db, 'SELECT * FROM pages WHERE lead_id=?', (lead_id,))
    if page_ids is not None:
        want = set(page_ids)
        pages = [p for p in pages if p['id'] in want]
    # kind='search' pages are full pages fetched from search-result URLs (the snippets themselves are
    # never stored), so they are valid evidence (PLAN 6 row 16).
    pages = [p for p in pages if _blocks(p)]
    return sorted(pages, key=_prio)


def _allocate(pages: list[dict], budget: int, sizes: list[int] | None = None,
              caps: dict | None = None) -> list[int]:
    """Chars per page: priority kinds first (capped), then leftovers in priority order."""
    if sizes is None:
        sizes = [sum(len(norm(b['text'])) + len(b['id']) + 8 for b in _blocks(p)) for p in pages]
    give = [0] * len(pages)
    left = budget
    for i, p in enumerate(pages):
        g = min(sizes[i], (caps or FIRST_CAP).get(p.get('kind'), OTHER_CAP), left)
        give[i], left = g, left - g
    # leftovers shared evenly, so one long page cannot take everything (it used to go first-come)
    while left > 0:
        want = [i for i in range(len(pages)) if sizes[i] > give[i]]
        if not want:
            break
        share = max(left // len(want), 1)
        for i in want:
            g = min(sizes[i] - give[i], share, left)
            give[i], left = give[i] + g, left - g
    return give


# ------------------------------------------------------------------ long pages: KPI sections first
# Long pages (magazine PDFs, annual reports) do not fit the budget. Instead of their first N chars,
# the model gets the page head, then each block that matches a KPI keyword plus the blocks after
# it (the section), strongest matches first, then the rest in document order. Output keeps
# document order; skipped stretches are marked "[…]".
# metering words as pages actually write them ("fernauslesbare Technik", "Fernauslesung",
# "Verbrauchsausstattung", "Umrüstung auf Funk"); 'funk' but not 'Funktion'
METER_WORDS = (r'fernaus?les|fernables|\bfunk(?!tion)|lorawan|smart.?meter|unterjährig|\buvi\b|'
               r'verbrauchsinformation|verbrauchsausstattung|wärmemengen|umrüst|nachrüst|eichfrist|gerätemiete')
BILLING_WORDS = r'heizkosten|betriebskosten|nebenkosten|hausgeld|warmwasser'
KPI_STRONG_RE = re.compile('|'.join([
    checks.METER_READING_WORDS, METER_WORDS, BILLING_WORDS,
    r'ausschreibung|messdienstleist|verwaltungssoftware|wohnungswirtschaftliche software',
    *checks.PROVIDERS, *checks.ERP_SYSTEMS]), re.I)
KPI_WEAK_RE = re.compile('|'.join([
    r'\bwohnungen\b|wohneinheiten|wohnungsbestand|verwalte|bewirtschafte|objektbetreu|bestandsbetreu|'
    r'hauswart|hausmeister|ansprechpartner|durchwahl|weg-verwaltung|wohnungseigentum|mietverwaltung|'
    r'sondereigentum|abrechnung|mitglied|verband',
    *checks.ASSOCIATIONS]), re.I)
HEAD_CHARS = 1500           # page head kept for identity / date
SECTION_AFTER = 2           # blocks kept after a matching block


# Same patterns without re.I, matched on lowercased text: all KPI patterns are lowercase (no uppercase escapes, see
# test), and case-insensitive alternation of 100+ branches is ~2x slower in Python's re (11 Dec 2026, input prep was
# CPU-bound with two batches in one process).
_KPI_STRONG_LC = re.compile(KPI_STRONG_RE.pattern)
_KPI_WEAK_LC = re.compile(KPI_WEAK_RE.pattern)


@functools.lru_cache(maxsize=200_000)
def kpi_score(text: str) -> int:
    """Pure function of the text, cached (called ~2x per block: drop_reason, clean_blocks, relevance_score)."""
    text = text.replace('\u00ad', '').lower()        # soft hyphens split keywords ("Be\u00adtriebskosten")
    return 3 * len(set(m.group(0) for m in _KPI_STRONG_LC.finditer(text))) + \
        len(set(m.group(0) for m in _KPI_WEAK_LC.finditer(text)))


def select_blocks(lines: list[str], room: int) -> list[int]:
    """Indices (document order) of the lines to send when they do not all fit in `room` chars."""
    lens = [len(x) + 1 for x in lines]
    if sum(lens) <= room:
        return list(range(len(lines)))
    chosen, used = set(), 0

    def take(j: int) -> bool:
        nonlocal used
        if j in chosen:
            return True
        if used + lens[j] > room:
            return False
        chosen.add(j)
        used += lens[j]
        return True

    for j in range(len(lines)):                       # head
        if used + lens[j] > HEAD_CHARS or not take(j):
            break
    scores = [kpi_score(x) for x in lines]
    for i in sorted((i for i, sc in enumerate(scores) if sc), key=lambda i: (-scores[i], i)):
        if i > 0 and lens[i - 1] < 200:               # a short line just before is usually the heading
            take(i - 1)
        for j in range(i, min(i + 1 + SECTION_AFTER, len(lines))):
            if not take(j):
                break
    for j in range(len(lines)):                        # fill in document order
        take(j)
    return sorted(chosen)


# ------------------------------------------------------------------ qualify: cleanup + relevance
# Cleanup drops text that cannot carry a KPI or a contact (cookie banners, menus, social buttons,
# copyright lines, generic privacy/legal text, footers repeated on several pages); relevance keeps
# the head of each page, blocks with KPI / contact / segment words and the blocks after them, and
# contact pages whole. Block ids never change and ctx pages keep every block, so quotes verify.
CONTACT_RE = re.compile(
    r'geschäftsführ|inhaber|vorstand|prokur|objektbetreu|bestandsbetreu|verwalter|buchhalt|ansprechpartner|'
    r'kundenbetreu|mieterbetreu|sachbearbeit|abteilungsleit|\bleiter(in)?\b|\bteam\b|\btel\b|telefon|durchwahl|'
    r'e-?mail|\bmobil|\bfax\b|vertreten durch|registergericht|handelsregister|\bhrb\b|verantwortlich', re.I)
TOPIC_RE = re.compile(
    r'\bweg\b|mietverwaltung|sondereigentum|gewerbe|wohnungseigentum|eigentümergemeinschaft|genossenschaft|'
    r'digital|\bapp\b|portal|online|software|papierlos|'
    r'standort|niederlassung|filiale|zweigstelle|büro in|'
    r'gesellschafter|tochter|\bgruppe\b|konzern|übernommen|übernahme|zusammenschluss|fusion|'
    r'gericht|urteil|insolvenz|umfirmier|neuer? geschäftsführ', re.I)
_PROTECT_RE = re.compile(r'@|\b\d{5}\s+[A-ZÄÖÜ][a-zäöüß]|'
                         r'\d[\d.]*\s*(wohn|einheit|\bwe\b|mitglied|objekt|häuser|gebäude)', re.I)
COOKIE_RE = re.compile(r'cookie|consent|tracking|einwilligung|datenschutzeinstellung', re.I)
COOKIE_ACT_RE = re.compile(r'akzeptier|zustimm|ablehn|alle zulassen|auswahl speichern|einstellungen|'
                           r'notwendig|erforderlich|statistik|marketing|funktional|speichern', re.I)
LEGAL_RE = re.compile(      # one hit is enough
    r'dsgvo|datenschutz-?grundverordnung|art\.\s*\d+\s*(abs|dsgvo|lit)|betroffenenrecht|recht auf (auskunft|'
    r'löschung|berichtigung|widerspruch|datenübertragbarkeit|einschränkung)|google analytics|matomo|'
    r'google fonts|server-?log|ip-adresse|rechtsgrundlage|aufsichtsbehörde|haftung für (inhalte|links)|'
    r'urheberrecht|speicherdauer|\bssl\b|\btls\b|cookies?\b|facebook pixel|'
    r'streitbeilegung|verbraucherschlichtung|haftungsausschluss|erhebung und speicherung', re.I)
LEGAL_WEAK_RE = re.compile(r'personenbezogene daten|browser|verarbeitung|newsletter|youtube|google maps|'
                           r'datenschutz|einwilligung|übermittlung|drittland', re.I)        # two hits needed
KEEP_TOPIC_RE = re.compile(r'portal|\bapp\b|standort|niederlassung|filiale|gesellschafter|tochter|übernommen|'
                           r'übernahme|gericht|urteil|insolvenz|umfirmier', re.I)
NAV_WORDS = {
    'home', 'startseite', 'kontakt', 'impressum', 'datenschutz', 'datenschutzerklärung', 'leistungen', 'über uns',
    'menü', 'menu', 'suche', 'login', 'logout', 'karriere', 'jobs', 'news', 'aktuelles', 'downloads', 'links',
    'sitemap', 'agb', 'mehr erfahren', 'weiterlesen', 'mehr', 'zurück', 'nach oben', 'nach oben scrollen',
    'zum inhalt springen', 'skip to content', 'kontaktformular', 'anfahrt', 'öffnungszeiten', 'referenzen',
    'unternehmen', 'service', 'seite bearbeiten', 'logout | seite bearbeiten', 'cookies', 'cookie-einstellungen',
    'webansichtmobile-ansicht', 'kontakt aufnehmen', 'angebot anfordern', 'häufige fragen', 'faq', 'presse',
    'newsletter', 'weiter', 'vor', 'schließen', 'öffnen', 'navigation', 'hauptnavigation', 'mobile navigation',
    'barrierefreiheit', 'haftungsausschluss', 'urheberrecht', 'haftung für links', 'haftung für inhalte',
    'startseite | impressum | datenschutz', 'nachricht', 'anrede', 'name', 'e-mail', 'telefon', 'senden'}
# built once (was rebuilt per block: ~10% of input prep time)
_NAV_RUN_RE = re.compile(r'(\W*(' + '|'.join(re.escape(w) for w in sorted(NAV_WORDS, key=len, reverse=True))
                         + r')\W*)+', re.I)
SOCIAL_RE = re.compile(r'facebook|instagram|linkedin|xing|twitter|youtube|whatsapp|pinterest|tiktok|'
                       r'\bteilen\b|\bshare\b|folgen sie uns|follow us|\bdrucken\b|\bmerken\b', re.I)
COPY_RE = re.compile(r'^\W*(©|\(c\)|copyright)|alle rechte vorbehalten|all rights reserved|realisiert (von|durch)|'
                     r'webdesign (von|by)|powered by|erstellt (von|mit)|umgesetzt (von|durch)', re.I)
_WORD_RE = re.compile(r'\w+')


def _norm_key(text: str) -> str:
    return re.sub(r'\W+', ' ', text.replace('­', '')).strip().casefold()


@functools.lru_cache(maxsize=200_000)
def block_protected(text: str) -> bool:
    """Blocks cleanup must never drop: phone, e-mail, address, role words, any KPI keyword."""
    t = text.replace('­', '')
    if _PROTECT_RE.search(t) or kpi_score(t) or re.search(
            r'geschäftsführ|inhaber|vorstand|prokur|objektbetreu|verwalter|buchhalt|ansprechpartner|'
            r'registergericht|handelsregister|\bhrb\b|verantwortlich|vertreten durch', t, re.I):
        return True
    return any(len(re.sub(r'\D', '', m.group())) >= 6 for m in checks._PHONE.finditer(t))


def drop_reason(text: str) -> str | None:
    """Why a block carries nothing for the extraction (None = keep). Protected blocks are never dropped."""
    t = text.strip()
    if block_protected(t):
        return None
    k = _norm_key(t)
    if k in NAV_WORDS or (len(t) <= 60 and _NAV_RUN_RE.fullmatch(k + ' ')):
        return 'nav'
    if len(t) <= 2000 and COOKIE_RE.search(t) and COOKIE_ACT_RE.search(t):
        return 'cookie'
    if len(t) <= 100 and SOCIAL_RE.search(t):
        return 'social'
    if COPY_RE.search(t) and len(t) <= 200:
        return 'copyright'
    if not KEEP_TOPIC_RE.search(t) and (
            LEGAL_RE.search(t) or len(set(m.lower() for m in LEGAL_WEAK_RE.findall(t))) >= 2):
        return 'legal'
    return None


def clean_blocks(pages: list[dict]) -> dict[str, list[dict]]:
    """page id -> blocks left after cleanup, for the pages of ONE lead (sorted by priority).
    Footers and menus repeated on 2+ pages stay once, on the first page (impressum/contact kinds come first)."""
    seen_on: dict[str, set[str]] = {}
    for p in pages:
        for b in _blocks(p):
            seen_on.setdefault(_norm_key(b['text']), set()).add(p['id'])
    kept_once: set[str] = set()
    out: dict[str, list[dict]] = {}
    for p in pages:
        keep = []
        for b in _blocks(p):
            if drop_reason(b['text']):
                continue
            k = _norm_key(b['text'])
            if len(seen_on[k]) >= 2 and k:
                if k in kept_once:
                    # repeated block: its first copy stays; KPI keyword blocks stay everywhere
                    if not kpi_score(b['text']):
                        continue
                else:
                    kept_once.add(k)
            keep.append(b)
        out[p['id']] = keep
    return out


CONTACT_KINDS = ('impressum', 'ansprechpartner', 'team', 'kontakt')
CONTACT_PAGE_CAP = int(os.environ.get('LS_CONTACT_PAGE_CHARS', 40000))
QUALIFY_BIG_TOKENS = int(os.environ.get('LS_QUALIFY_BIG_TOKENS', 30000))   # total when such a page exists
REL_HEAD_CHARS = 800


def relevance_score(text: str) -> int:
    t = text.replace('­', '')
    return kpi_score(t) + 2 * len(CONTACT_RE.findall(t)[:3]) + len(TOPIC_RE.findall(t)[:3]) + \
        (2 if _PROTECT_RE.search(t) else 0)


def relevant_indices(lines: list[str], kind: str | None) -> list[int]:
    """Indices (document order) of the lines worth sending: contact pages whole; other pages the head,
    each matching block, the short heading before it and SECTION_AFTER blocks after it."""
    if kind in CONTACT_KINDS:
        return list(range(len(lines)))
    chosen, used = set(), 0
    for j, x in enumerate(lines):
        if used + len(x) + 1 > REL_HEAD_CHARS and j:
            break
        chosen.add(j)
        used += len(x) + 1
    for i, x in enumerate(lines):
        if relevance_score(x) <= 0:
            continue
        if i > 0 and len(lines[i - 1]) < 200:
            chosen.add(i - 1)
        chosen.update(range(i, min(i + 1 + SECTION_AFTER, len(lines))))
    return sorted(chosen)


def build_input(lead: dict, pages: list[dict], refs: list[str] | None = None,
                token_budget: int = TOKEN_BUDGET, select: bool = False, clean_only: bool = False,
                skip_ids: dict[str, set] | None = None) -> tuple[str, dict[str, Page]]:
    """select: qualify relevance mode (cleanup, then only relevant blocks of every page).
    clean_only: cleanup but no relevance cut (deep round 2). skip_ids: page id -> block ids not to send again."""
    use_clean = select or clean_only
    budget = int(token_budget * CHARS_PER_TOKEN) - len(FIELD_GUIDE) - 400
    offered_len: list[int] = []
    page_lines: list[list[tuple[int, str]]] = []        # per page: (original index, line) offered to the model
    ctx_pages: dict[str, Page] = {}
    cleaned = clean_blocks(pages) if use_clean else {}
    for i, p in enumerate(pages):
        ref = refs[i] if refs else f'p{i + 1}'
        blocks = _blocks(p)
        ctx_pages[ref] = Page(ref, p['id'], p['url'], p.get('kind'), p.get('page_date'),
                              {b['id']: b['text'] for b in blocks}, [b['id'] for b in blocks],
                              date_source=p.get('page_date_source'))
        offered = cleaned[p['id']] if use_clean else blocks
        if skip_ids and skip_ids.get(p['id']):
            offered = [b for b in offered if b['id'] not in skip_ids[p['id']]]
        offered_len.append(len(offered))
        lines = [(j, f"[{ref}:{b['id']}] {norm(b['text'])}") for j, b in enumerate(offered)]
        if select:
            keep = relevant_indices([x for _, x in lines], p.get('kind'))
            lines = [lines[j] for j in keep]
        page_lines.append(lines)
    sizes = [sum(len(x) + 1 for _, x in ln) for ln in page_lines] if use_clean else None
    caps = None
    if select and any(p.get('kind') in CONTACT_KINDS and sizes[i] > FIRST_CAP.get(p.get('kind'), OTHER_CAP)
                      for i, p in enumerate(pages)):
        # large team / contact pages are sent whole (luna is cheap): bigger cap and total budget (8 Dec 2026)
        caps = {**FIRST_CAP, **{k: CONTACT_PAGE_CAP for k in CONTACT_KINDS}}
        budget = int(QUALIFY_BIG_TOKENS * CHARS_PER_TOKEN) - len(FIELD_GUIDE) - 400
    give = _allocate(pages, max(budget, 2000), sizes, caps)
    out = [f"Firma: {lead.get('name')} | Website: {lead.get('website') or '-'} | "
           f"Zentrale: {lead.get('main_phone') or '-'} | Ort: {lead.get('city') or '-'}"]
    for i, p in enumerate(pages):
        ref = refs[i] if refs else f'p{i + 1}'
        if give[i] <= 0 or (use_clean and not page_lines[i]):
            continue
        out.append(f"\n=== {ref} | {p.get('kind') or 'other'} | {p['url']}"
                   f"{' | Stand ' + p['page_date'] if p.get('page_date') else ''} ===")
        if use_clean:
            idx, texts = [j for j, _ in page_lines[i]], [x for _, x in page_lines[i]]
            total = offered_len[i]
            if sum(len(x) + 1 for x in texts) > give[i] and give[i] >= 2 * HEAD_CHARS:
                texts_i = [texts[k] for k in select_blocks(texts, give[i])]
                idx = [idx[texts.index(x)] for x in texts_i]
                texts = texts_i
            last = -1
            used = 0
            for j, line in zip(idx, texts):
                if j != last + 1:
                    out.append('[…]')
                room = give[i] - used
                if len(line) > room:
                    if room < 60:
                        out.append('[... gekürzt]')
                        last = total
                        break
                    line = line[:room].rsplit(' ', 1)[0] + ' …'
                out.append(line)
                used += len(line) + 1
                last = j
            if last < total - 1:
                out.append('[…]')
            continue
        lines = [x for _, x in page_lines[i]]
        if sum(len(x) + 1 for x in lines) > give[i] and give[i] >= 2 * HEAD_CHARS:
            keep, last = select_blocks(lines, give[i]), -1
            for j in keep:
                if j != last + 1:
                    out.append('[…]')
                out.append(lines[j])
                last = j
            if last != len(lines) - 1:
                out.append('[... gekürzt]')
            continue
        used = 0
        for line in lines:
            room = give[i] - used
            if len(line) > room:
                if room < 60:
                    out.append('[... gekürzt]')
                    break
                line = line[:room].rsplit(' ', 1)[0] + ' …'
            out.append(line)
            used += len(line) + 1
    return '\n'.join(out), ctx_pages


KNOWN_CONTACTS_MAX = 150
# Deep pass: only contacts relevant for the call (7 Dec 2026). Other staff (HR, cleaning, reception,
# trainees) are worth 15 Access points at most and are already recorded by the qualify pass.
DEEP_ROLES = ('building_manager', 'billing_staff', 'head_of_department', 'CEO_owner')
DEEP_CONTACT_RULE = ('\n\n=== Kontakte in diesem Durchgang ===\n'
                     'Gib in "contacts" nur building_manager, billing_staff, head_of_department und CEO_owner aus. '
                     'Keine Personen mit role staff (Personal/HR, Reinigung, Empfang, Azubis, Hausmeister usw.).')


def known_contacts_text(db, lead_id: str, pass_: str, page_ids) -> str:
    """Contacts already stored for the lead, so a deep call returns only new people or new details.
    Team pages with 80+ people otherwise fill the output budget (7 Dec 2026). Contacts this same
    call would replace (same pass, same pages) are left out, so a re-run still returns them."""
    ph = ','.join('?' * len(page_ids)) or "''"
    known = rows(db, f"SELECT person, role, phone, email FROM contacts WHERE lead_id=? AND person IS NOT NULL "
                     f"AND role IN ({','.join('?' * len(DEEP_ROLES))}) "
                     f"AND NOT (id LIKE ? AND page_id IN ({ph})) ORDER BY person",
                 (lead_id, *DEEP_ROLES, f'{pass_}:%', *page_ids))
    best: dict[str, dict] = {}
    for c in known:
        k = norm(c['person']).casefold()
        b = best.setdefault(k, {'person': c['person'], 'role': c['role'], 'phone': None, 'email': None})
        b['phone'] = b['phone'] or c['phone']
        b['email'] = b['email'] or c['email']
    if not best:
        return ''
    lines = [f"- {b['person']} | {b['role'] or '-'} | Tel {'ja' if b['phone'] else 'nein'} | "
             f"E-Mail {'ja' if b['email'] else 'nein'}" for b in list(best.values())[:KNOWN_CONTACTS_MAX]]
    return ('\n\n=== Bereits erfasste Kontakte (nicht erneut ausgeben) ===\n'
            'Gib in "contacts" nur Personen aus, die hier fehlen, oder eine hier gelistete Person, wenn die '
            'Seiten eine fehlende Durchwahl/E-Mail oder eine andere Rolle zeigen.\n' + '\n'.join(lines))


def sent_block_ids(db, page_ids, pass_: str = 'qualify') -> dict[str, set]:
    """page id -> block ids an earlier call of `pass_` already sent to a model (page_reads)."""
    out: dict[str, set] = {}
    for r in rows(db, f"SELECT page_id, block_ids FROM page_reads WHERE pass=? AND page_id IN ({','.join('?' * len(page_ids)) or 'NULL'})",
                  (pass_, *page_ids)):
        out[r['page_id']] = set(json.loads(r['block_ids'] or '[]'))
    return out


_SENT_RE = re.compile(r'^\[(p\d+):([^\]]+)\]', re.M)


def record_reads(db, prep: Prepared, model: str | None = None, pass_: str | None = None) -> None:
    """Remember which blocks of each page the call's input contained (qualify: deep round 1 sends the rest)."""
    by_ref: dict[str, list[str]] = {}
    for ref, bid in _SENT_RE.findall(prep.input_text):
        by_ref.setdefault(ref, []).append(bid)
    pass_ = pass_ or prep.pass_
    with core.write_lock:
        for ref, ids in by_ref.items():
            pg = prep.ctx.pages.get(ref)
            if pg is None:
                continue
            old = set(json.loads((rows(db, 'SELECT block_ids FROM page_reads WHERE page_id=? AND pass=?',
                                       (pg.id, pass_)) or [{'block_ids': '[]'}])[0]['block_ids'] or '[]')) if prep.merge else set()
            db.execute('INSERT OR REPLACE INTO page_reads(page_id,pass,block_ids,model,at) VALUES(?,?,?,?,?)',
                       (pg.id, pass_, json.dumps(sorted(old | set(ids))), model or model_for(prep.pass_), now()))
        db.commit()


def prepare(db, lead_id: str, page_ids=None, pass_: str = 'qualify', today: date | None = None,
            refs_map: dict[str, str] | None = None, select: bool | None = None,
            deep_mode: str | None = None, model: str | None = None) -> Prepared:
    """deep_mode (deep rounds, 8 Dec 2026): 'unsent' = relevant blocks not yet sent by qualify;
    'full' = cleaned pages in full. merge: the call adds to earlier deep facts."""
    lead = rows(db, 'SELECT * FROM leads WHERE id=?', (lead_id,))
    if not lead:
        raise KeyError(f'unknown lead {lead_id}')
    select = QUALIFY_SELECT and pass_ == 'qualify' if select is None else select
    kw: dict = {'select': select}
    if deep_mode:
        kw = {'select': deep_mode == 'unsent', 'clean_only': deep_mode == 'full'}
    if refs_map:                       # batch ingest: rebuild with the refs used at request time
        by_id = {p['id']: p for p in load_pages(db, lead_id, list(refs_map.values()))}
        pairs = [(r, by_id[pid]) for r, pid in refs_map.items() if pid in by_id]
        pages = [p for _, p in pairs]
        refs = [r for r, _ in pairs]
    else:
        pages = load_pages(db, lead_id, page_ids)
        refs = None
    if deep_mode == 'unsent':
        kw['skip_ids'] = sent_block_ids(db, [p['id'] for p in pages])
    text, ctx_pages = prepool.run(build_input, lead[0], pages, refs, **kw,
                                  size=sum(len(p.get('blocks_json') or '') for p in pages))
    if pass_ == 'deep':
        text += DEEP_CONTACT_RULE
        if page_ids is not None:
            text += known_contacts_text(db, lead_id, pass_, [p['id'] for p in pages])
    ctx = Ctx(lead=lead[0], pages=ctx_pages, today=today or date.today())
    return Prepared(lead[0], pass_, ctx, text, [p['id'] for p in pages], page_ids is None,
                    model=model, merge=bool(deep_mode))


def model_for(pass_: str) -> str:
    return QUALIFY_MODEL if pass_ == 'qualify' else EXTRACT_MODEL


def request_body(prep: Prepared, model: str | None = None) -> dict:
    model = model or getattr(prep, 'model', None) or model_for(prep.pass_)
    body = {'model': model, 'instructions': FIELD_GUIDE, 'input': prep.input_text,
            'text': text_format(), 'max_output_tokens': MAX_OUTPUT_TOKENS, 'store': False}
    effort = DEEP_EFFORT if prep.pass_ == 'deep' else EFFORT
    if effort and model not in NO_REASONING_MODELS:
        body['reasoning'] = {'effort': effort}
    return body


# ------------------------------------------------------------------ model call
class ExtractError(RuntimeError):
    pass


def _parse_output(text: str, status: str | None, detail=None) -> dict:
    if status and status != 'completed':
        raise ExtractError(f'response {status}: {detail}')
    if not text:
        raise ExtractError('empty output (refusal?)')
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ExtractError(f'invalid JSON: {e}') from e


def call_model(client, body: dict) -> tuple[dict, object]:
    resp = core.create_response(client, **body)
    detail = getattr(resp, 'incomplete_details', None) or getattr(resp, 'error', None)
    return _parse_output(resp.output_text, getattr(resp, 'status', None), detail), resp.usage


def response_json_output(body: dict) -> tuple[dict, object]:
    """Parse a Responses API body (dict, as in Batch API results)."""
    texts = [c.get('text') or '' for o in body.get('output') or [] if o.get('type') == 'message'
             for c in o.get('content') or [] if c.get('type') == 'output_text']
    u = body.get('usage') or {}
    usage = SimpleNamespace(input_tokens=u.get('input_tokens', 0), output_tokens=u.get('output_tokens', 0))
    return _parse_output(''.join(texts), body.get('status'), body.get('incomplete_details') or body.get('error')), usage


# ------------------------------------------------------------------ writing
def _status_rank(s: str | None) -> int:
    return {'not_started': 0, 'qualify_done': 1, 'deep_done': 2}.get(s or 'not_started', 0)


def apply(db, prep: Prepared, output: dict) -> dict:
    """Run checks and write facts, contacts and lead updates. Idempotent per (lead, pass)."""
    accepted, rejected = check_output(output, prep.ctx)
    if prep.pass_ == 'deep':
        accepted = [a for a in accepted if a['type'] != 'contact' or a['role'] in DEEP_ROLES]
    lead_id, pass_, t = prep.lead_id, prep.pass_, now()
    facts = [a for a in accepted if a['type'] == 'fact']
    contacts = [a for a in accepted if a['type'] == 'contact']
    website = [a for a in accepted if a['type'] == 'website']
    caretaker = [a for a in accepted if a['type'] == 'caretaker']

    if prep.merge:
        pass                  # deep rounds add to what earlier rounds found (ids are deterministic per page/value)
    elif prep.full_scope:
        db.execute('DELETE FROM facts WHERE lead_id=? AND pass=?', (lead_id, pass_))
        db.execute('DELETE FROM contacts WHERE lead_id=? AND id LIKE ?', (lead_id, f'{pass_}:%'))
    else:
        # a subset of pages (deep pass: topic pages, then search pages, then one call per long page)
        # replaces only what came from those pages; earlier calls of the same pass stay
        ph = ','.join('?' * len(prep.page_ids))
        urls = [pg.url for pg in prep.ctx.pages.values()]
        db.execute(f'DELETE FROM facts WHERE lead_id=? AND pass=? AND (page_id IN ({ph}) OR '
                   f"(page_id IS NULL AND url IN ({','.join('?' * len(urls)) or 'NULL'})))",
                   (lead_id, pass_, *prep.page_ids, *urls))
        db.execute(f'DELETE FROM contacts WHERE lead_id=? AND id LIKE ? AND page_id IN ({ph})',
                   (lead_id, f'{pass_}:%', *prep.page_ids))

    def put_fact(kpi, value, status, src, reason):
        fid = ident(lead_id, pass_, kpi, src.get('page_id'), src.get('block_id'), src.get('quote'),
                    jdump(value), status, reason)
        db.execute('INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,'
                   'quote,evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (fid, lead_id, kpi, jdump(value), status, src.get('page_id'), src.get('url'),
                    src.get('block_id'), src.get('quote'), src.get('evidence_date'),
                    src.get('historical', 0), reason, pass_, t))

    for f in facts:
        put_fact(f['kpi'], f['value'], f['status'], f, f['reason'])
    notes = []
    for c in contacts:
        cid = f"{pass_}:{ident(lead_id, c['person'], c['role'], c['mgmt_type'], c['responsibility'], c['page_id'])}"
        db.execute('INSERT OR REPLACE INTO contacts(id,lead_id,person,role,role_text,mgmt_type,responsibility,'
                   'phone,phone_type,email,same_as_owner,page_id,url,block_id,quote,status,created_at) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (cid, lead_id, c['person'], c['role'], c['role_text'], c['mgmt_type'], c['responsibility'],
                    c['phone'], c['phone_type'], c['email'], c['same_as_owner'], c['page_id'], c['url'],
                    c['block_id'], c['quote'], 'found', t))
        notes += c['notes']
        # personal-number audit: a number the model tied to the person but code dropped
        m = c['model']
        if m.get('phone') and not c['phone']:
            why = next((n for n in c['notes'] if 'phone' in n), 'phone dropped')
            put_fact(3, {'phone': m.get('phone'), 'phone_type': m.get('phone_type'), 'person': c['person']},
                     'rejected', c, why)
    for r in rejected:
        if r['type'] == 'fact':
            value = r['value'] or {k: v for k, v in (r.get('model') or {}).items()
                                   if k not in ('ref', 'quote', 'kpi') and v is not None}
            put_fact(r['kpi'] if isinstance(r['kpi'], int) else 0, value, 'rejected', r, r['reason'])
        elif r['type'] == 'contact':
            m = r.get('model') or {}
            put_fact(4, {k: m.get(k) for k in ('person', 'role', 'role_text', 'mgmt_type', 'responsibility',
                                                'phone', 'phone_type', 'email')}, 'rejected', r, r['reason'])

    # lead updates: non-target website check, caretaker role, research status
    lead = rows(db, 'SELECT excluded, exclusion_evidence, caretaker_check, research_status, broker, broker_state, broker_link '
                    'FROM leads WHERE id=?', (lead_id,))[0]
    upd: dict = {'updated_at': t}
    website_broker = [w for w in website if w['verdict'] == 'broker_only']
    website = [w for w in website if w['verdict'] != 'broker_only']
    if website_broker:            # brokers are kept and flagged, always tier C (PLAN 4.3, 7 Dec 2026)
        w = website_broker[0]
        link = json.loads(lead['broker_link'] or '{}')
        link['flag_evidence'] = {'quote': w['quote'], 'url': w['url']}
        upd['broker'] = lead['broker'] or 'website'
        upd['broker_state'] = lead['broker_state'] or 'suspect'      # candidate only; broker.classify_state decides
        upd['broker_link'] = jdump(link)
    if website:
        w = website[0]
        upd['excluded'] = w['verdict']
        upd['exclusion_evidence'] = f'website_check: "{w["quote"]}" ({w["url"]})'
    elif prep.full_scope and pass_ == 'qualify' and (lead['exclusion_evidence'] or '').startswith('website_check:'):
        upd['excluded'] = upd['exclusion_evidence'] = None      # re-run no longer supports the exclusion
    if caretaker:
        upd['caretaker_check'] = caretaker[0]['role']
    elif any(r['type'] == 'caretaker' for r in rejected) and lead['caretaker_check'] is None \
            and (output.get('website_check') or {}).get('caretaker_firm'):
        upd['caretaker_check'] = 'flag'
    target = 'deep_done' if pass_ == 'deep' else 'qualify_done'
    if _status_rank(target) >= _status_rank(lead['research_status']):
        upd['research_status'] = target
    db.execute(f"UPDATE leads SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), lead_id))

    summary = {
        'lead_id': lead_id, 'pass': pass_, 'pages': len(prep.page_ids),
        'facts_found': sum(f['status'] == 'found' for f in facts),
        'facts_indirect': sum(f['status'] == 'found_indirect' for f in facts),
        'facts_historical': sum(f['historical'] for f in facts),
        'contacts': len(contacts), 'personal_numbers': sum(bool(c['phone']) for c in contacts),
        'rejected': [{'type': r['type'], 'kpi': r.get('kpi'), 'reason': r['reason']} for r in rejected],
        'contact_notes': sorted(set(notes)),
        'excluded': upd.get('excluded', lead['excluded']), 'caretaker_check': upd.get('caretaker_check'),
    }
    from . import roles          # lazy: roles imports channels
    roles.dedupe_contacts(db, [lead_id], commit=False)      # one row per person, also for a later deep round
    db.execute('INSERT OR REPLACE INTO runs(id,step,started_at,finished_at,report_json) VALUES(?,?,?,?,?)',
               (ident('extract', lead_id, pass_), f'extract_{pass_}', t, now(), jdump(summary)))
    db.commit()
    summary['accepted'], summary['rejected_items'] = accepted, rejected
    return summary


def _no_pages(db, prep: Prepared) -> dict:
    return apply(db, prep, {'facts': [], 'contacts': [], 'website_check': None})


# ------------------------------------------------------------------ public API
def extract_lead(db, lead_id: str, page_ids=None, pass_: str = 'qualify', client=None,
                 today: date | None = None, overflowed: bool = False, deep_mode: str | None = None,
                 model: str | None = None) -> dict:
    """overflowed: the caller already got max_output_tokens for this exact request (extract_many), so
    go straight to the split / double-budget path instead of repeating the failing call."""
    prep = prepare(db, lead_id, page_ids, pass_, today, deep_mode=deep_mode, model=model)
    if not prep.page_ids:
        return _no_pages(db, prep)
    client = client or core.openai_client()
    body = request_body(prep)
    try:
        if overflowed:
            raise ExtractError('max_output_tokens')
        output, usage = call_model(client, body)
    except ExtractError as e:
        if 'max_output_tokens' not in str(e):
            raise
        # Too many facts for one answer (seen 7 Dec 2026 with the 3-round search): a deep call over
        # several pages is split in half; otherwise one retry with twice the output budget.
        if pass_ == 'deep' and len(prep.page_ids) > 1:
            half = len(prep.page_ids) // 2
            parts = [extract_lead(db, lead_id, page_ids=g, pass_=pass_, client=client, today=today,
                                  deep_mode=deep_mode, model=model)
                     for g in (prep.page_ids[:half], prep.page_ids[half:])]
            return merge_summaries(parts)
        output, usage = call_model(client, {**body, 'max_output_tokens': 2 * body['max_output_tokens']})
    log_usage(db, f'extract_{pass_}', lead_id, body['model'], usage)
    if pass_ == 'qualify':
        record_reads(db, prep, body['model'])
    return apply(db, prep, output)


def merge_summaries(parts: list[dict]) -> dict:
    """One summary for a call that was split: counts added, lists joined, the rest from the last part."""
    out = dict(parts[-1])
    for k, v in parts[0].items():
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, int):
            out[k] = sum(x.get(k) or 0 for x in parts)
        elif isinstance(v, list):
            out[k] = [i for x in parts for i in x.get(k) or []]
    out['contact_notes'] = sorted({n for x in parts for n in x.get('contact_notes') or []})
    return out


def page_groups(db, lead_id: str, page_ids) -> list[list[str]]:
    """Deep-pass call groups: each long page alone, short pages bundled (<= BUNDLE_PAGES, BUNDLE_CHARS)."""
    groups, cur, size = [], [], 0
    for p in load_pages(db, lead_id, page_ids):
        n = sum(len(norm(b['text'])) for b in _blocks(p))
        if n > LONG_PAGE_CHARS:
            groups.append([p['id']])
            continue
        if cur and (len(cur) >= BUNDLE_PAGES or size + n > BUNDLE_CHARS):
            groups.append(cur)
            cur, size = [], 0
        cur.append(p['id'])
        size += n
    if cur:
        groups.append(cur)
    return groups


def budget_groups(db, lead_id: str, page_ids, token_budget: int = TOKEN_BUDGET) -> list[list[str]]:
    """Call groups so each call's cleaned pages fit one input budget (a page larger than the budget goes
    alone; build_input cuts it). Order = page priority."""
    room = int(token_budget * CHARS_PER_TOKEN) - len(FIELD_GUIDE) - 400
    pages = load_pages(db, lead_id, page_ids)
    cleaned = clean_blocks(pages)
    groups, cur, size = [], [], 0
    for p in pages:
        n = sum(len(norm(b['text'])) + len(b['id']) + 8 for b in cleaned[p['id']])
        if not n:
            continue
        if cur and size + n > room:
            groups.append(cur)
            cur, size = [], 0
        cur.append(p['id'])
        size += n
    if cur:
        groups.append(cur)
    return groups


def extract_lead_deep(db, lead_id: str, page_ids, client=None, today: date | None = None,
                      split: bool | None = None, deep_mode: str | None = None, model: str | None = None,
                      budget_split: bool = False) -> list[dict]:
    """Deep-pass extraction of the given pages: one call, or (DEEP_SPLIT) one call per page group.
    deep_mode 'unsent' / 'full' (see prepare); budget_split: one call per input-budget group."""
    split = DEEP_SPLIT if split is None else split
    if budget_split:
        groups = budget_groups(db, lead_id, page_ids)
    else:
        groups = page_groups(db, lead_id, page_ids) if split else [list(page_ids)]
    return [extract_lead(db, lead_id, page_ids=g, pass_='deep', client=client, today=today,
                         deep_mode=deep_mode, model=model) for g in groups if g]


class Skipped(Exception):
    """A guard (budget, failure rate) stopped the step before this lead's call started."""


def _guarded_call(client, body, guard):
    if guard is not None and not guard.can_start():
        raise Skipped(guard.reason)
    try:
        out = call_model(client, body)
    except Exception as e:
        if guard is not None and not _overflow(e):     # an overflow is retried by extract_many: counted there
            guard.record(False)
        raise
    if guard is not None:
        guard.record(True)
    return out


def _overflow(e: Exception) -> bool:
    return isinstance(e, ExtractError) and 'max_output_tokens' in str(e)


def extract_many(db, lead_ids, workers: int = 4, pass_: str = 'qualify', client=None,
                 today: date | None = None, guard=None) -> list[dict]:
    """Synchronous path (pilot default): calls run in threads, DB work on this thread.
    guard (core.Guard): leads whose call has not started when it trips come back as {'skipped': reason}."""
    preps, results = [], []
    for lid in lead_ids:
        try:
            p = prepare(db, lid, None, pass_, today)
        except KeyError as e:
            results.append({'lead_id': lid, 'error': str(e)})
            continue
        if p.page_ids:
            preps.append(p)
        else:
            results.append(_no_pages(db, p))
    if not preps:
        return results
    client = client or core.openai_client()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(_guarded_call, client, request_body(p), guard): p for p in preps}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                output, usage = fut.result()
            except Skipped as e:
                results.append({'lead_id': p.lead_id, 'skipped': str(e)})
                continue
            except Exception as e:                      # one lead's failure never stops the batch
                if _overflow(e):
                    # answer too long for one call: one lead = one call here, so hand it to extract_lead's
                    # split / double-budget path (7 Dec 2026); runs on this thread (DB writes)
                    try:
                        results.append(extract_lead(db, p.lead_id, pass_=pass_, client=client, today=today,
                                                    overflowed=True))
                        ok = True
                    except Exception as e2:
                        results.append({'lead_id': p.lead_id, 'error': f'{type(e2).__name__}: {e2}'[:300]})
                        ok = False
                    if guard is not None:
                        guard.record(ok)
                    continue
                results.append({'lead_id': p.lead_id, 'error': f'{type(e).__name__}: {e}'[:300]})
                continue
            log_usage(db, f'extract_{pass_}', p.lead_id, model_for(pass_), usage)
            if pass_ == 'qualify':
                record_reads(db, p, model_for(pass_))
            try:
                results.append(apply(db, p, output))
            except Exception as e:                      # a bad answer for one lead never stops the batch
                results.append({'lead_id': p.lead_id, 'error': f'{type(e).__name__}: {e}'[:300]})
    return results


def build_batch_requests(db, lead_ids, pass_: str = 'qualify', path: Path | str | None = None) -> Path:
    """Write a Batch API .jsonl (POST /v1/responses) and a .meta.json with the page refs used."""
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    path = Path(path) if path else BATCH_DIR / f"extract-{pass_}-{re.sub(r'[^0-9]', '', now())}.jsonl"
    meta = {}
    with open(path, 'w', encoding='utf-8') as fh:
        for lid in lead_ids:
            prep = prepare(db, lid, None, pass_)
            if not prep.page_ids:
                _no_pages(db, prep)
                continue
            cid = f'{lid}|{pass_}'
            meta[cid] = {'lead_id': lid, 'pass': pass_,
                         'refs': {ref: pg.id for ref, pg in prep.ctx.pages.items()}}
            fh.write(json.dumps({'custom_id': cid, 'method': 'POST', 'url': '/v1/responses',
                                 'body': request_body(prep)}, ensure_ascii=False) + '\n')
    path.with_suffix('.meta.json').write_text(json.dumps(meta, ensure_ascii=False))
    return path


def ingest_batch_results(db, results_path: Path | str, meta_path: Path | str | None = None,
                         today: date | None = None, skip_usage: bool = False) -> list[dict]:
    """Apply a Batch API output file. meta defaults to the newest *.meta.json naming the ids.
    skip_usage: the usage of this output was logged already (re-ingest after a crash): do not log it again."""
    results_path = Path(results_path)
    metas: dict = {}
    cands = [Path(meta_path)] if meta_path else sorted(BATCH_DIR.glob('*.meta.json')) + \
        sorted(results_path.parent.glob('*.meta.json'))
    for m in cands:
        if m.exists():
            metas.update(json.loads(m.read_text()))
    out = []
    for line in results_path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        cid = rec.get('custom_id', '')
        lead_id, _, pass_ = cid.partition('|')
        info = metas.get(cid)
        resp = rec.get('response') or {}
        if rec.get('error') or resp.get('status_code') != 200 or not info:
            out.append({'lead_id': lead_id, 'error': str(rec.get('error') or resp.get('status_code')
                                                         or 'no meta for custom_id')[:300]})
            continue
        try:
            output, usage = response_json_output(resp.get('body') or {})
        except ExtractError as e:
            out.append({'lead_id': lead_id, 'error': str(e)[:300]})
            continue
        if not skip_usage:
            log_usage(db, f'extract_{pass_}_batch', lead_id, (resp.get('body') or {}).get('model') or model_for(pass_ or 'qualify'), usage)
        prep = prepare(db, lead_id, None, pass_ or 'qualify', today, refs_map=info['refs'])
        if (pass_ or 'qualify') == 'qualify':
            record_reads(db, prep)
        out.append(apply(db, prep, output))
    return out
