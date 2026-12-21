"""Code checks for extracted facts and contacts (PLAN 5.1 step 4, section 6). No model reviewer.

Every model item carries a ref ("p3:b12") and a short quote copied from that block. Code:
  1. locates the quote in the block (normalised exact match, then strict fuzzy >= 0.9),
  2. slices the stored quote itself: the sentence / list item / table row holding the match,
     at most ~50 words (PLAN 2.2),
  3. applies the rules: values inside the quote, enums, unit words, smoke detectors, indirect
     providers, page age, scope wording, personal-number rule, website-check evidence.

`check_output(output, ctx)` returns (accepted, rejected). Each item is a dict with
`type` in {fact, contact, website, caretaker}; rejected items carry `reason`.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime

from . import roles
from .channels import role_from_title
from .score import portfolio_kind
from .core import (BILLING, CONTRACT_SIGNAL, METER_SETUP, PHONE_TYPE, QUALIFIER, ROLES, SCOPE,
                   SEGMENTS, UNIT_TYPE, clean_phone_value, norm, phone_key)

MAX_WORDS = 50
FUZZY_MIN = 0.85            # quote words found in a window of the block (numbers always exact); stored quote is cut from the page
HISTORICAL_DAYS = 1826          # 5 years (decided 7 Dec 2026; was 2): contracts and setups last longer

# ------------------------------------------------------------------ normalisation + location
_CHARMAP = {'„': '"', '“': '"', '”': '"', '‟': '"', '«': '"', '»': '"', '‚': "'", '‘': "'",
            '’': "'", '‛': "'", '´': "'", '`': "'", '‹': "'", '›': "'",
            '–': '-', '—': '-', '‑': '-', '‐': '-', '−': '-', '­': '', '​': ''}


# Line-break hyphenation from PDFs / narrow columns: "Mit\u00ad gliedern", "Wohnungsunter- nehmen",
# "Abrech- | nung". The hyphen and the break are dropped (on page text and quote alike), so a quote
# with the word re-joined still matches. A hyphen before a capital ("Techem- Zähler") stays.
_SOFT_BREAK_RE = re.compile(r'\u00ad[\s|]*')
_HARD_BREAK_RE = re.compile(r'(?<=[^\W\d_])[-\u2010\u2011](?:\s*\|)?\s+(?=[a-zäöüß])')


def _break_positions(s: str) -> set[int]:
    out: set[int] = set()
    for rx in (_SOFT_BREAK_RE, _HARD_BREAK_RE):
        for m in rx.finditer(s):
            out.update(range(m.start(), m.end()))
    return out


def norm_map(s: str) -> tuple[str, list[int]]:
    """Lower-cased text with unified quotes/dashes and collapsed whitespace, plus a map from each
    normalised char to its index in `s`."""
    out: list[str] = []
    idx: list[int] = []
    space = True
    skip = _break_positions(s or '')
    for i, ch in enumerate(s or ''):
        if i in skip:
            continue
        for c in unicodedata.normalize('NFKC', ch):
            c = _CHARMAP.get(c, c)
            if not c:
                continue
            if c.isspace():
                if space:
                    continue
                c, space = ' ', True
            else:
                space = False
            for cc in c.lower():
                out.append(cc)
                idx.append(i)
    while out and out[-1] == ' ':
        out.pop()
        idx.pop()
    return ''.join(out), idx


def nz(s: str | None) -> str:
    return norm_map(s or '')[0]


def _clean_quote(q: str) -> str:
    return (q or '').strip().strip('"\'„“”‚‘’»«').strip()


_TOK = re.compile(r'\w+')


def locate(block: str, quote: str) -> tuple[int, int, str] | None:
    """(start, end, method) of `quote` in `block` (original offsets), or None."""
    q = nz(_clean_quote(quote)).rstrip('.,;:')
    if not q or '...' in q or '…' in q:
        return None
    nb, idx = norm_map(block)
    pos = nb.find(q)
    if pos >= 0:
        return idx[pos], idx[pos + len(q) - 1] + 1, 'exact'
    qt = _TOK.findall(q)
    if len(qt) < 5:
        return None
    bt = [(m.group(), m.start(), m.end()) for m in _TOK.finditer(nb)]
    need = Counter(qt)
    best = (0.0, None)
    for size in {len(qt) - 1, len(qt), len(qt) + 1}:
        if size <= 0 or size > len(bt):
            continue
        for i in range(len(bt) - size + 1):
            win = Counter(t for t, _, _ in bt[i:i + size])
            if any(t not in win for t in need if any(ch.isdigit() for ch in t)):
                continue                   # a number the block doesn't have: never fuzzy
            score = sum((need & win).values()) / len(qt)
            if score > best[0]:
                best = (score, (bt[i][1], bt[i + size - 1][2]))
    if best[0] >= FUZZY_MIN and best[1]:
        s, e = best[1]
        return idx[s], idx[e - 1] + 1, 'fuzzy'
    return None


# ------------------------------------------------------------------ slicing (sentence / item / row)
_ABBR = {'ca', 'nr', 'str', 'tel', 'bzw', 'dipl', 'ing', 'hr', 'fr', 'dr', 'prof', 'inkl', 'ggf',
         'usw', 'etc', 'evtl', 'mio', 'mrd', 'tsd', 'abs', 'gem', 'vgl', 'sog', 'geb', 'mtl', 'jährl',
         'zzgl', 'max', 'min', 'ca', 'bspw', 'u', 'a', 'z', 'b', 'd', 'h', 's', 'v', 'mwst', 'kfm',
         'immo', 'verw', 'gmbh', 'co', 'kg', 'e', 'st'}
_SENT_END = re.compile(r'[.!?](?=\s+["„(]?[A-ZÄÖÜ0-9])')
_HARD = re.compile(r'\n|\t|\s\|\s|\|| • |•|▪|●|◦|;')


def _boundaries(text: str) -> list[int]:
    cuts = {0, len(text)}
    for m in _HARD.finditer(text):
        cuts.add(m.start())
        cuts.add(m.end())
    for m in _SENT_END.finditer(text):
        before = re.search(r'(\S+)$', text[:m.start()])
        tok = before.group(1).lower().strip('("\'') if before else ''
        if tok in _ABBR or len(tok) == 1 or (tok.isdigit() and len(tok) <= 2) or '.' in tok:
            continue
        cuts.add(m.end())
    return sorted(cuts)


def slice_unit(text: str, start: int, end: int) -> str:
    """The sentence / list item / table row of `text` holding [start, end), at most ~50 words."""
    cuts = _boundaries(text)
    s = max(c for c in cuts if c <= start)
    e = min(c for c in cuts if c >= end)
    # a cut inside the match (match spans two units): keep the union
    unit_s, unit_e = s, e
    words = [(m.start(), m.end()) for m in re.finditer(r'\S+', text[unit_s:unit_e])]
    if len(words) > MAX_WORDS:
        words = [(a + unit_s, b + unit_s) for a, b in words]
        inside = [i for i, (a, b) in enumerate(words) if b > start and a < end]
        lo, hi = (inside[0], inside[-1]) if inside else (0, 0)
        while hi - lo + 1 < MAX_WORDS and (lo > 0 or hi < len(words) - 1):
            if lo > 0:
                lo -= 1
            if hi - lo + 1 < MAX_WORDS and hi < len(words) - 1:
                hi += 1
        unit_s, unit_e = words[lo][0], words[hi][1]
    out = text[unit_s:unit_e].strip()
    return out.strip(' |•▪●◦;-\t').strip()


def widen(text: str, start: int, end: int) -> str:
    """The unit holding the match plus the sentence before and after it, within the same line or
    list item (hard cuts are never crossed), at most ~50 words."""
    cuts = _boundaries(text)
    hard = {0, len(text)} | {x for m in _HARD.finditer(text) for x in (m.start(), m.end())}
    s = max(c for c in cuts if c <= start)
    e = min(c for c in cuts if c >= end)
    if s not in hard:
        s = max(c for c in cuts if c < s)
    if e not in hard:
        e = min(c for c in cuts if c > e)
    if len(text[s:e].split()) > MAX_WORDS:
        return slice_unit(text, start, end)
    return text[s:e].strip().strip(' |•▪●◦;-\t').strip()


def contains(hay: str, needle: str | None) -> bool:
    n = nz(needle)
    return bool(n) and n in nz(hay)


def has(pattern: str, text: str) -> bool:
    return re.search(pattern, nz(text)) is not None


# ------------------------------------------------------------------ numbers, phones, dates, mails
_NUM = re.compile(r"(?<![\d.,])\d{1,3}(?:[.'  ]\d{3})+(?![\d])|\d+")
_PHONE = re.compile(r'\+?\(?\d[\d\s/().\-]{4,}\d')
_MONTHS = {'januar': 1, 'jan': 1, 'februar': 2, 'feb': 2, 'märz': 3, 'maerz': 3, 'mär': 3,
           'april': 4, 'apr': 4, 'mai': 5, 'juni': 6, 'jun': 6, 'juli': 7, 'jul': 7, 'august': 8,
           'aug': 8, 'september': 9, 'sep': 9, 'sept': 9, 'oktober': 10, 'okt': 10,
           'november': 11, 'nov': 11, 'dezember': 12, 'dez': 12}


_SCALED = re.compile(r'(?<![\d.,])(\d{1,3}(?:[.,]\d{1,2})?)\s*(tsd|tausend|mio|millionen?)(?![A-Za-zäöüß])\.?', re.I)
_COMMA_THOUSANDS = re.compile(r'(?<![\d.,])\d{1,3}(?:,\d{3})+(?![\d])')


def scaled_numbers(text: str) -> list[tuple[int, int, int, int]]:
    """(value, start, end, mantissa) for "41 Tsd" / "2,5 Mio." / "3 Tausend" / English "5,000" (= 5000)."""
    out = []
    for m in _SCALED.finditer(text):
        mant = float(m.group(1).replace(',', '.'))
        mult = 1000 if m.group(2).lower() in ('tsd', 'tausend') else 1_000_000
        out.append((round(mant * mult), m.start(), m.end(), int(mant)))
    for m in _COMMA_THOUSANDS.finditer(text):
        out.append((int(m.group().replace(',', '')), m.start(), m.end(), int(m.group().split(',')[0])))
    return out


def numbers_in(text: str) -> list[tuple[int, int, int]]:
    """(value, start, end) for numbers written in German style ("1.200" = 1200), plus scaled forms
    ("41 Tsd" = 41000, "2,5 Mio" = 2500000) and English thousands ("5,000")."""
    out = []
    for m in _NUM.finditer(text):
        out.append((int(re.sub(r'\D', '', m.group())), m.start(), m.end()))
    out += [(v, s_, e_) for v, s_, e_, _ in scaled_numbers(text)]
    return out


def phones_in(text: str) -> set[str]:
    return {k for m in _PHONE.finditer(text) if (k := phone_key(m.group()))}


def phone_in_quote(phone: str | None, quote: str) -> bool:
    k = phone_key(phone)
    return bool(k) and k in phones_in(quote)


def email_in_quote(email: str | None, quote: str) -> bool:
    if not email:
        return False
    q = nz(quote)
    q = re.sub(r'\s*[\[(]\s*(at|ät|@)\s*[\])]\s*', '@', q)
    q = re.sub(r'\s*[\[(]\s*(dot|punkt)\s*[\])]\s*', '.', q)
    return nz(email) in q


def dates_in(text: str) -> set[str]:
    """Date strings found in text, at every precision: 'YYYY', 'YYYY-MM', 'YYYY-MM-DD'."""
    t = nz(text)
    out: set[str] = set()
    for d, m, y in re.findall(r'\b(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})\b', t):
        out |= {y, f'{y}-{int(m):02d}', f'{y}-{int(m):02d}-{int(d):02d}'}
    for y, m, d in re.findall(r'\b(\d{4})-(\d{2})-(\d{2})\b', t):
        out |= {y, f'{y}-{m}', f'{y}-{m}-{d}'}
    for m, y in re.findall(r'\b(\d{1,2})\s?/\s?(\d{4})\b', t):
        out |= {y, f'{y}-{int(m):02d}'}
    for name, y in re.findall(r'([a-zä]+)\.?\s+(\d{4})\b', t):
        if name in _MONTHS:
            out |= {y, f'{y}-{_MONTHS[name]:02d}'}
    out |= set(re.findall(r'\b(20\d{2}|19\d{2})\b', t))
    return out


def parse_page_date(s: str | None) -> date | None:
    if not s:
        return None
    s = s.strip()
    for fmt, size in (('%Y-%m-%d', 10), ('%d.%m.%Y', 10), ('%Y-%m', 7), ('%m/%Y', 7)):
        try:
            return datetime.strptime(s[:size], fmt).date()
        except ValueError:
            pass
    m = re.match(r'^(\d{4})$', s)
    if m:
        return date(int(m.group(1)), 12, 31)   # year only: most generous reading
    return None


# ------------------------------------------------------------------ vocabularies (German wording)
METER_TERMS = (r'ables|zähler|zaehler|heizkostenverteiler|\bhkv\b|wärmemen|wasseruhr|verbrauch|'
               r'funk|fernables|fernausles|messdienst|submeter|heizkosten|abrechnung|messgerät|'
               r'erfassungsgerät|smart meter')
SMOKE = r'rauch\w*melder|rauchmelder|rauchwarn\w*'
ONSITE = r'ableser|ablesetermin|ablesedienst|vor ort|zutritt|zugang|anwesen|betreten|terminkarte|ablesekarte|selbstables'
REMOTE = r'funk|fernables|fernausles|fernauslesbar|ohne betreten|smart meter|lorawan|ferngesteuert|digital ausles'
RETROFIT = r'umrüst|umgerüstet|umstell|austausch|ausgetauscht|nachrüst|geplant|werden .*(funk|fernables)'
BILLING_TERMS = r'abrechnung|abrechn|heizkosten|betriebskosten|nebenkosten|hausgeld'
INHOUSE = r'eigenregie|selbst|eigene|eigenen|hauseigen|intern|in-house|wir erstellen|erstellen wir'
SWITCH = r'wechsel|umstell|neue[nr]? (messdienst|dienstleister|anbieter)|kündig|ausschreib|vergabe'
TENDER = r'ausschreib|vergabe|tender|\bted\b'
PRIVACY = r'datenschutz|privacy|dsgvo|auftragsverarbeit|personenbezogen|empfänger'
EXAMPLE = r'z\.\s?b\.|zum beispiel|beispielsweise|wie etwa|u\.\s?a\.|unter anderem|etc\.|bspw'
SEGMENT_TERMS = {
    'WEG': r'\bweg\b|weg-|wohnungseigentum|eigentümergemeinschaft|eigentümer|sondereigentum|eigentumswohnung|teileigentum|\bweg\w*verwalt',
    'rental': r'miet|zinshaus|vermietete|vermietung von wohn',
    'own_stock': r'genossenschaft|eigenbestand|eigenen? (wohnungs)?bestand|eigene[nrs]? (wohn|einheit)|unsere[nr]? wohnungen|wohnungsunternehmen|wohnungsbaugesellschaft|mitglieder|vermieter|bestand',
}
NONTARGET_TERMS = {
    # strong words only (21 Dec 2026): a bare "Verkauf und Vermietung" quote no longer yields broker_only
    'broker_only': r'makler|immobilienmakler|vermittlung|verkauf von|immobilienvermittlung',
    'commercial_only': r'gewerb|büro|einzelhandel|logistik|commercial|office',
    'cleaning_only': r'reinigung|cleaning|glasreinigung|unterhaltsreinigung',
    'metering_service': r'messdienst|ablese|ablesung|zähler|heizkostenabrechnung|submetering|heizkostenverteiler|verbrauchserfassung',
    # no wording rule (any business); guarded by the residential check: no segment, no building manager
    'not_property_manager': None,
}
MANAGER_CATEGORIES = {'property_management', 'housing_cooperative'}
MGMT_NAME_TERMS = r'verwalt|management|bewirtschaft|property|wohnungsbau|genossenschaft|wohnungsunternehmen|wohnungsgesellschaft|objektbetreu'
PARKED_SITE = (r'domain (ist )?(bereits )?(bei \w+ )?registriert|automatisch erstellt|private seite|'
               r'under construction|im aufbau|coming soon|domain (steht )?zum verkauf|this domain|'
               r'baustelle|wartungsarbeiten|parked|website ist in arbeit')
CARETAKER_TERMS = r'hausmeister|hauswart|hausbetreuung|objektservice|objektbetreuung|facility|gebäudeservice'
GROUP_TERMS = r'unternehmensgruppe|firmengruppe|\bgruppe\b|konzern|holding|tochtergesellschaft|tochterunternehmen|schwestergesellschaft|verbund'
REGION_TERMS = r'mitgliedsunternehmen|mitgliedunternehmen|bundesweit|deutschlandweit|standorten|niederlassungen|in der region|unserer mitglieder|alle mitglieder'
OWNER_WORDS = r'inhaber|geschäftsführ|eigentümer|gründer|vorstand'
MANAGER_WORDS = r'verwalter|objektbetreu|bestandsbetreu|kundenbetreu|hausbewirtschaft|ansprechpartner|betreut'
CONDITIONAL = r'\bsofern\b|\bfalls\b|\bsoweit\b|\bwenn\b|\bbei denen\b|\bsobald\b|\bverpflichtet\b|\bmüssen\b.*\bverordnung|heizkostenverordnung|\bhkvo\b'
# spot check 3 Dec 2026 (47 accepted facts, 20 contacts): rules for the error patterns found
METERING_COMPANY_WORDS = r'messdienst|ables|ablesung|zähler|zaehler|heizkostenabrechnung|verbrauchserfassung|heizkostenverteiler|wärmemengenzähler|submeter'
METER_READING_WORDS = r'ables|ablesung|zähler|zaehler|messdienst|messgerät|heizkostenverteiler|verbrauchserfassung'
MEMBERSHIP_WORDS = r'mitglied|member|prüfungsverband|pruefungsverband|angeschlossen|zugehörig|organisiert im|verbandszugehörig'
NOT_MEMBERSHIP_WORDS = r'schulung|fortbildung|seminar|weiterbildung|veranstaltung|angeboten|tagung|kongress|studie|laut|nach angaben|empfiehlt|zitiert|pressemitteilung des'
TRAINEE_WORDS = r'auszubildend|azubi|ausbildung zum|ausbildung zur|praktikant|werkstudent|trainee|dual(er|e) student'
PERSONAL_LINE_WORDS = r'durchwahl|direktwahl|\bdirekt\b|tel\.?\s*direkt|direct|persönlich|mobil|handy'

PROVIDERS = {  # alias regex -> canonical name
    r'\bista\b': 'ista', r'techem': 'Techem', r'brunata|metrona': 'Brunata-Metrona',
    r'\bminol\b': 'Minol', r'\bkalo\b|kalorimeta': 'Kalo', r'qundis': 'Qundis',
    r'\bbfw\b': 'BFW', r'\bdeltamess\b': 'Deltamess', r'\btechnoterm\b': 'Techno-Term',
    r'wärmemessdienst': 'Wärmemessdienst',
}
ASSOCIATIONS = {  # alias regex -> canonical name
    r'\bvdiv\b|verband der immobilienverwalter': 'VDIV',
    r'\bbvi\b|bundesfachverband der immobilienverwalter': 'BVI',
    r'\bbbu\b|verband berlin-brandenburgischer wohnungsunternehmen': 'BBU',
    r'\bvnw\b|verband norddeutscher wohnungsunternehmen': 'VNW',
    r'vdw bayern|verband bayerischer wohnungsunternehmen': 'VdW Bayern',
    r'vdw[\s-]+rheinland[\s-]*westfalen|\bvdw[\s-]+rw\b|verband der wohnungs- und immobilienwirtschaft rheinland westfalen': 'VdW Rheinland Westfalen',
    r'\bvbw\b|verband baden-württembergischer wohnungs': 'vbw',
    r'\bgdw\b|bundesverband deutscher wohnungs- und immobilienunternehmen': 'GdW',
    r'haus\s*(&|und)\s*grund': 'Haus & Grund',
    r'\bivd\b|immobilienverband deutschland': 'IVD',
    r'\bvdwg\b': 'VdWg',
    # other GdW regional associations (PLAN 2.1 KPI 10: "other GdW regional associations")
    r'\bvdw\b|verband der wohnungs- und immobilienwirtschaft': 'vdw (GdW regional)',
    r'\bvswg\b|verband sächsischer wohnungsgenossenschaften': 'VSWG',
    r'\bvdwg?\s*sachsen\b|verband der wohnungswirtschaft sachsen': 'vdw Sachsen',
    r'\bvtw\b|verband thüringer wohnungs': 'vtw',
    r'\bvdw südwest\b|verband der südwestdeutschen wohnungswirtschaft': 'VdW südwest',
    r'\bwohnungsbaugenossenschaften hamburg|verein hamburger wohnungsbaugenossenschaften': 'WBG-HH',
}


ERP_SYSTEMS = {  # alias regex -> canonical name (property-management software, KPI 8b)
    r'\bdomus\b': 'Domus', r'powerhaus': 'Haufe PowerHaus', r'\baxera\b': 'Haufe axera',
    r'\bix[- ]?haus\b': 'iX-Haus', r'\bwodis\b': 'Wodis', r'\brelion\b': 'RELion',
    r'\bsap\b': 'SAP', r'\bkarthago\b': 'Karthago', r'immoware\s*24|\bimmoware\b': 'Immoware24',
    r'hausperfekt': 'Hausperfekt', r'\bobjego\b': 'objego', r'\bwincasa\b': 'WinCASA',
    r'\bfairwalter\b': 'Fairwalter', r'\bgeswo\b|aareon ges\b|\bges[- ]system': 'GES',
    r'\bimpower\b': 'Impower', r'\balco\b': 'Alco',
    r'\bhaufe\b': 'Haufe', r'\baareon\b': 'Aareon',
}
ERP_CONTEXT = r'software|erp|programm|system|kenntnis|erfahrung|arbeiten mit|umgang mit|anwender|datenbank|verwaltungsprogramm|einsatz'


def canon_erp(name: str | None) -> str | None:
    """Canonical ERP name, or None for anything not on the list (no free-text ERP names)."""
    n = nz(name or '')
    for pat, canon in ERP_SYSTEMS.items():
        if re.search(pat, n):
            return canon
    return None


def erp_in(text: str, erp: str) -> bool:
    return any(has(p, text) for p, c in ERP_SYSTEMS.items() if c == erp)


def erps_named(text: str) -> set[str]:
    return {c for p, c in ERP_SYSTEMS.items() if has(p, text)}


def canon_provider(name: str | None) -> str | None:
    if not name:
        return None
    n = nz(name)
    if n in ('in_house', 'in house', 'inhouse', 'eigenregie'):
        return 'in_house'
    for pat, canon in PROVIDERS.items():
        if canon and re.search(pat, n):
            return canon
    return norm(name)


def provider_in(text: str, provider: str) -> bool:
    if provider == 'in_house':
        return has(INHOUSE, text)
    for pat, canon in PROVIDERS.items():
        if canon == provider:
            return has(pat, text)
    return contains(text, provider)


def providers_named(text: str) -> set[str]:
    return {c for p, c in PROVIDERS.items() if c and has(p, text)}


def canon_association(name: str | None) -> str | None:
    if not name:
        return None
    n = nz(name)
    for pat, canon in ASSOCIATIONS.items():
        if re.search(pat, n):
            # keep a stated VDIV state branch ("VDIV Nord", "VDIV Bayern")
            if canon == 'VDIV':
                m = re.search(r'vdiv[\s-]+([a-zäöü-]+(?:[\s-][a-zäöü]+)?)', n)
                if m and m.group(1) not in ('e', 'ev', 'mitglied', 'deutschland'):
                    return 'VDIV ' + m.group(1).title()
            return canon
    return norm(name)


def association_in(text: str, canon: str) -> bool:
    base = canon.split(' ')[0] if canon.startswith('VDIV') else canon
    for pat, c in ASSOCIATIONS.items():
        if c == base:
            return has(pat, text)
    return contains(text, canon)


# ------------------------------------------------------------------ context
@dataclass
class Page:
    ref: str                     # "p3"
    id: str
    url: str
    kind: str | None
    page_date: str | None
    blocks: dict[str, str]
    order: list[str]
    date_source: str | None = None   # 'cms_static': static page, old CMS date -> verify, not historical

    def next_blocks(self, block_id: str, n: int = 3) -> list[str]:
        if block_id not in self.order:
            return []
        i = self.order.index(block_id)
        return [self.blocks[b] for b in self.order[i + 1:i + 1 + n]]

    def prev_blocks(self, block_id: str, n: int = 3) -> list[str]:
        if block_id not in self.order:
            return []
        i = self.order.index(block_id)
        return [self.blocks[b] for b in self.order[max(0, i - n):i]]


@dataclass
class Ctx:
    lead: dict
    pages: dict[str, Page]       # ref -> Page
    today: date = field(default_factory=date.today)
    names: list = field(default_factory=list)   # all contact names the model returned (card-window stop)


@dataclass
class Anchor:
    page: Page
    block_id: str
    block: str
    quote: str                   # sliced by code
    method: str
    start: int = 0               # match offsets in block
    end: int = 0


def _locate_parts(text: str, quote: str) -> tuple[int, int, str] | None:
    """Quote written as 'part · part · part': every part found exactly, in order -> span of all."""
    parts = [p for p in (x.strip() for x in quote.split('·')) if p]
    if len(parts) < 2:
        return None
    start, pos = None, 0
    for p in parts:
        loc = locate(text[pos:], p)
        if loc is None or loc[2] != 'exact':
            return None
        s, e = loc[0] + pos, loc[1] + pos
        start = s if start is None else start
        pos = e
    return start, pos, 'parts'


def anchor(ctx: Ctx, ref: str | None, model_quote: str | None) -> tuple[Anchor | None, str | None]:
    m = re.match(r'^\s*\[?(p\d+)\s*:\s*(b\w+)\]?\s*$', ref or '')
    if not m:
        return None, f'bad ref {ref!r}'
    page = ctx.pages.get(m.group(1))
    if page is None:
        return None, f'unknown page {m.group(1)}'
    block = page.blocks.get(m.group(2))
    if block is None:
        return None, f'unknown block {ref}'
    # kind='search' pages are full pages fetched from search-result URLs, not snippets (PLAN 6 row 16)
    loc = locate(block, model_quote or '')
    if loc is None:
        # Team grids: name, role, phone and e-mail are separate elements (blocks) of one card and
        # the model quotes them joined. Try the ref block joined with up to 4 following blocks.
        nxt = page.next_blocks(m.group(2), 4)
        for k in range(1, len(nxt) + 1):
            joined = ' · '.join([block, *nxt[:k]])
            loc = locate(joined, model_quote or '') or _locate_parts(joined, model_quote or '')
            if loc is not None:
                block = joined
                break
    if loc is None:
        return None, 'quote not found in block'
    s, e, method = loc
    if len(re.findall(r'\S+', block[s:e])) > 80:
        return None, 'quote too long'
    return Anchor(page, m.group(2), block, slice_unit(block, s, e), method, s, e), None


def _old(ctx: Ctx, page: Page) -> bool:
    d = parse_page_date(page.page_date)
    return bool(d) and (ctx.today - d).days > HISTORICAL_DAYS


def is_historical(ctx: Ctx, page: Page) -> bool:
    return page.date_source != 'cms_static' and _old(ctx, page)


STALE_NOTE = 'static page last changed {d} (older than 5 years): verify'


def is_stale_static(ctx: Ctx, page: Page) -> bool:
    """Static page (Leistungen, Über uns, ...) whose CMS date is older than 5 years: the fact keeps
    scoring (the page is still online) but is flagged for verification in the call notes (7 Dec 2026)."""
    return page.date_source == 'cms_static' and _old(ctx, page)


def _with_stale(ctx: Ctx, page: Page, reason: str | None) -> str | None:
    if not is_stale_static(ctx, page):
        return reason
    note = STALE_NOTE.format(d=page.page_date)
    return f'{reason}; {note}' if reason else note


# ------------------------------------------------------------------ fact rules
_RES = re.compile(r'^(wohn|miet\w*wohn|eigentumswohn|we$|wohneinh|whg)')
_UNIT = re.compile(r'^(einheit|verwaltungseinheit|mieteinheit|wohn-?\s*und)')
_COM = re.compile(r'^(gewerbe|büro|laden|praxis|gewerbl|einzelhandel)')
_PARK = re.compile(r'^(stellpl|garage|tiefgarage|parkpl|carport|duplex)')
_BLD = re.compile(r'^(objekt|häuser|haus$|gebäude|liegenschaft|immobilie|mehrfamilienh|zinsh)')


def _classify(words: list[str]) -> set[str]:
    out = set()
    for w in words:
        w = w.lower().strip('.,:;()"\'')
        if _RES.match(w) or w.endswith('wohnungen') or w.endswith('wohneinheiten'):
            out.add('R')
        elif _COM.match(w) or 'gewerbeeinheit' in w:
            out.add('C')
        elif _PARK.match(w) or 'stellplätze' in w or 'garagen' in w:
            out.add('P')
        elif _UNIT.match(w) or w.endswith('einheiten'):
            out.add('U')
        elif _BLD.match(w):
            out.add('B')
    return out


def unit_words(quote: str, number: int) -> tuple[str | None, str | None]:
    """(unit_type, reject_reason) for the number in quote, from the words next to it."""
    nums = numbers_in(quote)
    hits = [(s, e) for v, s, e in nums if v == number]
    if not hits:
        return None, 'number not in quote'
    reason = 'no unit word next to the number'
    for s, e in hits:
        after = re.split(r'[,;:|()\n]|\d', quote[e:], maxsplit=1)[0].split()[:4]
        before = re.split(r'[,;|()\n]|\d', quote[:s][::-1], maxsplit=1)[0][::-1].split()[-3:]
        cls = _classify(after) or _classify(before)
        if 'R' in cls:
            return ('mixed' if 'C' in cls else 'residential'), None
        if 'U' in cls:
            return ('mixed' if 'C' in cls else 'unspecified'), None
        if 'P' in cls:
            reason = 'parking spaces/garages are not flats'
        elif 'C' in cls:
            reason = 'commercial units only'
        elif 'B' in cls:
            reason = 'buildings/objects are not flats'
    return None, reason


def scope_from_wording(quote: str, model_scope: str | None) -> str:
    if has(GROUP_TERMS, quote):
        return 'group'
    if has(REGION_TERMS, quote):
        return 'region'
    return model_scope if model_scope in ('group', 'region') else 'company'


def _opt_in(text: str, s: str | None) -> str | None:
    """Keep an optional free-text value only if it appears in text."""
    return s if s and contains(text, s) else None


def _enum(v, allowed) -> bool:
    return v in allowed


def check_fact(item: dict, ctx: Ctx) -> dict:
    kpi = item.get('kpi')
    out = {'type': 'fact', 'kpi': kpi, 'model': item, 'ref': item.get('ref'),
           'value': None, 'status': 'rejected', 'reason': None, 'page_id': None, 'url': None,
           'block_id': None, 'quote': item.get('quote'), 'evidence_date': None, 'historical': 0}

    def reject(reason):
        out['reason'] = reason
        return out

    if kpi not in (1, 2, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15):
        return reject(f'kpi {kpi} not extracted by model')
    a, err = anchor(ctx, item.get('ref'), item.get('quote'))
    if a:
        out.update(page_id=a.page.id, url=a.page.url, block_id=a.block_id, quote=a.quote,
                   evidence_date=a.page.page_date)
    else:
        if (m := re.match(r'^\s*\[?(p\d+)', item.get('ref') or '')) and m.group(1) in ctx.pages:
            p = ctx.pages[m.group(1)]
            out.update(page_id=p.id, url=p.url, evidence_date=p.page_date)
        return reject(err)
    q = a.quote
    status, note = 'found', None

    if kpi in (5, 6, 7, 8) and re.search(SMOKE, nz(q)):
        if not has(METER_TERMS, re.sub(SMOKE, ' ', nz(q))):
            return reject('smoke detectors (Rauchwarnmelder) are not meters')     # never widened

    if kpi in CONTEXT_KPIS:
        return check_context_fact(item, ctx, a, out)

    def rules(q: str) -> tuple[dict | None, str | None]:
        if kpi == 1:
            n = item.get('number')
            if not isinstance(n, int) or n <= 0:
                return None, ('portfolio number missing')
            if item.get('qualifier') not in QUALIFIER:
                return None, ('invalid qualifier')
            sc = scaled_numbers(q)
            if n not in {v for v, *_ in sc}:            # "41 Tsd Wohnungen" read as 41: the printed scale wins
                fixed = {v for v, _, _, mant in sc if mant == n}
                if len(fixed) == 1:
                    n = fixed.pop()
            unit_type, why = unit_words(q, n)
            if why:
                return None, (why)
            value = {'number': n, 'qualifier': item['qualifier'], 'unit_type': unit_type,
                     'scope': scope_from_wording(q, item.get('scope')),
                     'geography': _opt_in(q, item.get('geography'))}
            assert value['unit_type'] in UNIT_TYPE and value['scope'] in SCOPE
            if portfolio_kind({'v': value, 'quote': q, 'url': a.page.url}, ctx.lead) == 'excluded':
                return None, ('not a company-wide portfolio (reference, single building or quarter, '
                              'service threshold, sub-network or built units)')
        elif kpi == 2:
            seg = item.get('segment')
            if not _enum(seg, SEGMENTS):
                return None, ('invalid segment')
            if not has(SEGMENT_TERMS[seg], q):
                return None, (f'no {seg} wording in quote')
            value = {'segment': seg}
        elif kpi == 5:
            setup = item.get('setup')
            if not _enum(setup, METER_SETUP):
                return None, ('invalid meter setup')
            if not has(METER_TERMS, re.sub(SMOKE, ' ', nz(q))):
                return None, ('no metering wording in quote')
            need = {'not_remote_readable': ONSITE, 'remote_readable': REMOTE}.get(setup)
            if need and not has(need, q):
                return None, (f'{setup} not supported by wording')
            if setup == 'retrofit_planned' and not (has(REMOTE, q) and has(RETROFIT, q)):
                return None, ('retrofit not supported by wording')
            value = {'setup': setup, 'building_group': _opt_in(a.block, item.get('building_group'))}
        elif kpi == 6:
            prov = canon_provider(item.get('provider'))
            if not prov:
                return None, ('provider missing')
            if not provider_in(q, prov):
                return None, ('provider not in quote')
            if prov == 'in_house' and not has(METER_READING_WORDS, q):
                return None, ('in-house wording is about the bill, not meter reading (KPI 8)')
            value = {'provider': prov}
        elif kpi == 7:
            sig = item.get('signal')
            if not _enum(sig, CONTRACT_SIGNAL):
                return None, ('invalid contract signal')
            d = (item.get('date') or '').strip() or None
            if d and not re.match(r'^\d{4}(-\d{2}(-\d{2})?)?$', d):
                return None, ('bad date format')
            if d and d not in dates_in(q):
                return None, ('date not in quote')
            if sig == 'end_date' and not d:
                return None, ('end_date without date')
            if sig == 'switch_intent' and not has(SWITCH, q):
                return None, ('switch not supported by wording')
            if sig == 'tender' and not has(TENDER, q):
                return None, ('tender not supported by wording')
            prov = canon_provider(item.get('provider'))
            value = {'signal': sig, 'date': d, 'provider': prov if prov and provider_in(q, prov) else None}
        elif kpi == 8:
            b = item.get('billing')
            if not _enum(b, BILLING):
                return None, ('invalid billing value')
            if not has(BILLING_TERMS, q):
                return None, ('no billing wording in quote')
            prov = canon_provider(item.get('provider'))
            if prov == 'in_house':
                prov = None
            if prov and not provider_in(q, prov):
                prov = None
            value = {'billing': b, 'provider': prov}
        elif kpi == 11:
            erp = canon_erp(item.get('erp'))
            if not erp:
                return None, ('ERP not on the known list')
            if not erp_in(q, erp):
                return None, ('ERP not in quote')
            if erp_in(ctx.lead.get('name') or '', erp):
                return None, ('ERP word is part of the company name')
            if erp in ('SAP', 'Haufe', 'Aareon', 'Domus') and not has(ERP_CONTEXT, q):
                return None, ('no software wording next to the ERP name')
            value = {'erp': erp}
        else:  # 10
            assoc = canon_association(item.get('association'))
            if not assoc:
                return None, ('association missing')
            if not association_in(q, assoc):
                return None, ('association not in quote')
            if has(NOT_MEMBERSHIP_WORDS, q) and not has(MEMBERSHIP_WORDS, q):
                return None, ('association named, but not as membership (training, event, citation)')
            value = {'association': assoc}
        return value, None

    value, why = rules(q)
    if why and kpi in (5, 6, 7, 8, 11):
        # topic wording may sit in the neighbouring sentence of the same line ("Der Ableser kommt
        # am ... Bitte ermöglichen Sie den Zutritt."): retry once on the widened span
        wide = widen(a.block, a.start, a.end)
        if wide != q:
            v2, w2 = rules(wide)
            if not w2:
                value, why, q = v2, None, wide
                out['quote'] = wide
    if why:
        return reject(why)

    # numbers in free-text values must be in the quote (never invent numbers)
    for k in ('geography', 'building_group', 'provider'):
        v = value.get(k)
        if v and re.search(r'\d', v) and not all(n in {x for x, _, _ in numbers_in(q + ' ' + a.block)}
                                                 for n, _, _ in numbers_in(v)):
            value[k] = None

    # indirect evidence: privacy notice or example list (PLAN 6 row 9)
    if kpi in (5, 6, 7, 8):
        on_privacy = has(PRIVACY, (a.page.url or '') + ' ' + (a.page.kind or '')) or has(PRIVACY, q)
        names_provider = kpi == 6 or bool(value.get('provider'))
        example = names_provider and (has(EXAMPLE, q) or len(providers_named(q)) >= 2)
        if on_privacy or example:
            status = 'found_indirect'
            note = 'provider only in privacy notice' if on_privacy else 'provider only in an example list'
    # ERP: a processor list in the privacy notice is real use; a list of systems ("z. B. Domus oder
    # Karthago") in a job ad is not
    if kpi == 11 and (has(EXAMPLE, q) or len(erps_named(q) - {'Haufe', 'Aareon'}) >= 2):
        status, note = 'found_indirect', 'ERP only in an example list'
    # a provider name outside the known metering companies counts only next to metering wording
    # (e.g. a heating-optimisation firm is not a Messdienst)
    if kpi == 6 and status == 'found' and value.get('provider') not in set(PROVIDERS.values()) | {'in_house'} \
            and not has(METERING_COMPANY_WORDS, q):
        status, note = 'found_indirect', 'not a known metering company and no metering wording'
    # conditional or legal wording ("sofern Funkzähler verbaut sind") is not a fact about the buildings
    if kpi == 5 and status == 'found' and has(CONDITIONAL, q):
        status, note = 'found_indirect', 'conditional or legal wording, not a statement about the buildings'

    out['value'] = value
    if is_historical(ctx, a.page):
        out.update(status='not_published', historical=1,                # status before kept in the reason, so a
                   reason=f'page older than 5 years ({a.page.page_date}); '  # later threshold change can restore it
                          f'status before: {status}' + (f' ({note})' if note else ''))
        return out
    out.update(status=status, reason=note)
    if a.method == 'fuzzy':
        out['reason'] = ((note + '; ') if note else '') + 'quote matched fuzzily'
    out['reason'] = _with_stale(ctx, a.page, out['reason'])
    return out


# ------------------------------------------------------------------ context KPIs 12-15 (7 Dec 2026)
CONTEXT_KPIS = (12, 13, 14, 15)
EVENT_WORDS = (r'übernahm|übernommen|übernahme|übernimmt|fusion|fusioniert|verschm|zusammenschluss|zusammengeschlossen|'
               r'gesellschafter|geschäftsführ|vorstand|umbenenn|umbenannt|umfirmier|firmiert|neuer name|sitz|verlegt|'
               r'kauft|erwirbt|erworben|verkauft|veräußert|acquir|merger|joins|beteiligung|eingestiegen|nachfolge')
SOURCE_HOSTS = (                     # host pattern -> source type (PLAN 2.2 third-party sources)
    (r'handelsregister|unternehmensregister|northdata|bundesanzeiger', 'register'),
    (r'casavi|facilioo|allthings|aareon|haufe|domus|immoware|wodis|ix-haus|karthago', 'vendor_site'),
    (r'buena\.com|hallotheo|odevo|erste-hausverwaltung|cotinga', 'acquirer_site'),
    (r'gelbeseiten|dasoertliche|11880|yelp|cylex|wlw|firmenwissen|kununu|vdiv|bvi-verband', 'directory'),
)


def _host(url: str | None) -> str:
    m = re.match(r'^[a-z]+://([^/:]+)', url or '', re.I)
    return (m.group(1).lower().removeprefix('www.')) if m else ''


def source_type(url: str | None, lead: dict) -> str:
    h, own = _host(url), _host(lead.get('website') or '') or _host('https://' + (lead.get('website') or ''))
    if own and (h == own or h.endswith('.' + own)):
        return 'own_site'
    for rx, kind in SOURCE_HOSTS:
        if re.search(rx, h):
            return kind
    return 'news'


def _name_tokens(name: str | None) -> list[str]:
    from .discovery import GENERIC_TOKENS, fold
    toks = re.sub(r'[^a-z0-9]+', ' ', fold(name)).split()
    return [t for t in toks if t not in GENERIC_TOKENS and len(t) >= 3 and not t.isdigit()]


def names_company(page: Page, lead: dict) -> bool:
    """Wrong-company guard for third-party pages: the company's distinctive name and its city,
    street or postcode on the same page (PLAN 2.2). Exact tokens: "Theo Urbach" is not "Theo"."""
    from .discovery import fold
    text = ' ' + re.sub(r'[^a-z0-9]+', ' ', fold(' '.join(page.blocks.values()))) + ' '
    toks = _name_tokens(lead.get('name'))
    if toks:
        if not all(f' {t} ' in text for t in toks[:2]):
            return False
    elif f" {' '.join(re.sub(r'[^a-z0-9]+', ' ', fold(lead.get('name'))).split())} " not in text:
        return False
    place = [lead.get('city'), lead.get('postcode'), (lead.get('street') or '').split(' ')[0]]
    return any(p and f" {' '.join(re.sub(r'[^a-z0-9]+', ' ', fold(p)).split())} " in text for p in place)


def check_context_fact(item: dict, ctx: Ctx, a, out: dict) -> dict:
    """KPIs 12-15: flags, fields and call notes only, 0 Fit points. Third-party evidence is cited
    with source type and publisher; the page must name this company (wrong-company guard)."""
    from .context import ACQUIRERS, DIGITAL
    kpi, q, lead = item['kpi'], a.quote, ctx.lead
    st = source_type(a.page.url, lead)
    if st != 'own_site' and not names_company(a.page, lead):
        out['reason'] = 'third-party page does not name this company with its city/address (wrong-company guard)'
        return out
    value = {'source_type': st, 'publisher': (item.get('publisher') or _host(a.page.url)) if st != 'own_site' else None}
    if kpi == 12:
        kind = next((k for k in ('tool', 'process', 'wording') if DIGITAL[k].search(q)), None)
        if not kind:
            out['reason'] = 'no digital tool, process or wording in quote'
            return out
        value.update(digital=True, kind=kind, term=norm(DIGITAL[kind].search(q).group(0)))
    elif kpi == 13:
        city = norm(item.get('city'))
        if not city or not contains(q, city):
            out['reason'] = 'office city missing or not in quote'
            return out
        if nz(city) == nz(lead.get('city')):
            out['reason'] = "office in the lead's own city"
            return out
        value['city'] = city
    elif kpi == 14:
        owner = norm(item.get('owner'))
        acq = next((x for x in ACQUIRERS if re.search(x['alias'], owner + ' ' + q, re.I)), None)
        if acq:
            value.update(ownership='vc_pe_owned', owner=acq['name'], funding=acq['funding'],
                         acquirer_source=acq['source'])
        elif owner and contains(q, owner) and nz(owner) != nz(lead.get('name')):
            value.update(ownership='group', owner=owner)
        else:
            out['reason'] = 'owner missing or not in quote'
            return out
        value['date'] = item.get('date') if item.get('date') and item['date'][:4] in q else None
    else:  # 15
        ev = item.get('event')
        if ev not in ('takeover', 'merger', 'shareholder_change', 'new_managing_director', 'renaming',
                      'seat_change', 'other') or not has(EVENT_WORDS, q):
            out['reason'] = 'no legal event wording in quote'
            return out
        d = item.get('date') if item.get('date') and item['date'][:4] in q + ' ' + (a.page.page_date or '') else None
        value.update(event=ev, date=d, owner=norm(item.get('owner')) or None)
        if d and int(d[:4]) < ctx.today.year - 5:
            out.update(value=value, status='not_published', historical=1,
                       reason=f'event older than 5 years ({d}); status before: found')
            return out
    out['value'] = value
    if is_historical(ctx, a.page) and kpi != 14:          # ownership stays current until replaced (PLAN 2.2)
        out.update(status='not_published', historical=1,
                   reason=f'page older than 5 years ({a.page.page_date}); status before: found')
        return out
    out.update(status='found', reason=_with_stale(ctx, a.page, 'quote matched fuzzily' if a.method == 'fuzzy' else None))
    return out


# ------------------------------------------------------------------ contact rules
_TITLES = re.compile(r'\b(herr|frau|hr|fr|dr|prof|dipl|ing|kfm|kffr|mba|b\.?a|m\.?a|ll\.?m|rechtsanwalt|ra)\b\.?', re.I)


def name_tokens(person: str) -> list[str]:
    n = nz(_TITLES.sub(' ', person or ''))
    return [t for t in re.findall(r'[\wäöüß]+', n) if len(t) > 1]


def name_in(text: str, person: str) -> bool:
    toks = name_tokens(person)
    words = set(re.findall(r'[\wäöüß]+', nz(text)))
    return bool(toks) and all(t in words for t in toks)


def name_key(person: str) -> str:
    return ' '.join(sorted(name_tokens(person)))


MGMT_TERMS = {'WEG': r'\bweg\b|weg-|wohnungseigentum|eigentümer', 'rental': r'miet',
              'own_stock': r'bestand|genossenschaft|mitglieder|wohnungsunternehmen'}


def check_contact(item: dict, ctx: Ctx) -> dict:
    out = {'type': 'contact', 'person': norm(item.get('person')), 'role': item.get('role'),
           'role_text': None, 'mgmt_type': None, 'responsibility': None, 'phone': None,
           'phone_type': None, 'email': None, 'same_as_owner': 0, 'page_id': None, 'url': None,
           'block_id': None, 'quote': item.get('quote'), 'ref': item.get('ref'),
           'model': item, 'notes': [], 'reason': None, 'historical': 0}
    if not out['person']:
        out['reason'] = 'no person name'
        return out
    if out['role'] not in ROLES:
        out['reason'] = f'invalid role {out["role"]!r}'
        return out
    a, err = anchor(ctx, item.get('ref'), item.get('quote'))
    if not a:
        out['reason'] = err
        return out
    q = a.quote
    out.update(page_id=a.page.id, url=a.page.url, block_id=a.block_id, quote=q)
    if not name_in(q, out['person']):
        out['reason'] = 'person name not in quote'
        return out
    if is_historical(ctx, a.page):
        out['historical'] = 1
        out['notes'].append(f'page older than 5 years ({a.page.page_date})')

    # Card window: on team grids name, role, phone and e-mail are often separate elements, so the title
    # and the phone may sit in the next few blocks. Look at up to 3 following blocks, stopping at a block
    # that names another contact or is long running text (PLAN 2.2 "same quote" = one contact card).
    window = []
    others = [n for n in ctx.names if n and name_key(n) != name_key(out['person'])]
    for b in a.page.next_blocks(a.block_id, 3):
        if any(name_in(b, o) for o in others) or len(b.split()) > 60:
            break
        window.append(b)
    context = [q, a.block, *reversed(a.page.prev_blocks(a.block_id))]   # nearest first
    rt = item.get('role_text')
    if rt:
        hit = next((t for t in [*context, *window] if contains(t, rt)), None)
        if hit is not None:
            out['role_text'] = norm(rt)
        else:                                       # close wording: Geschäftsführung ~ Geschäftsführer, Leitung ~ Leiter
            hit = next((t for t in [*context, *window] if roles.close_wording(rt, t)), None)
            if hit is not None:
                out['role_text'] = norm(roles.printed_form(rt, hit))
                out['notes'].append(f'role text {norm(rt)!r} matched by stem on the page')
            else:
                out['notes'].append('role text not on page near the name')
    if not out['role_text']:                        # the printed title right after / below the name
        found = roles.find_title(out['person'], q, [a.block], window)
        if found:
            out['role_text'], out['role'] = norm(found), role_from_title(found)
            out['notes'].append(f'role text {found!r} read from the page next to the name')
    if out['role_text'] and not contains(q, out['role_text']):      # title printed below the name: the quote shows it
        for i, wb in enumerate(window):
            if contains(wb, out['role_text']) or roles.close_wording(out['role_text'], wb):
                out['quote'] = q = norm(' · '.join([q, *window[:i + 1]]))
                out['notes'].append('role text from the following blocks of the same card')
                break
    if out['role'] == 'staff' and out['role_text']:     # model said staff but the printed title is a decision role
        mapped = role_from_title(out['role_text'])
        if mapped in ('CEO_owner', 'head_of_department') or (
                mapped == 'building_manager' and not re.search(r'hausmeister|hauswart', out['role_text'], re.I)):
            out['notes'].append(f'role staff -> {mapped} from the printed title {out["role_text"]!r}')
            out['role'] = mapped
    if out['role'] != 'staff' and not out['role_text']:
        out['notes'].append(f'role {out["role"]} downgraded to staff: no role text near the name')
        out['role'] = 'staff'
    r_, t_, notes_ = roles.clean_role(out['person'], out['role'], out['role_text'], ctx.lead.get('name') or '',
                                      ctx.lead.get('city') or '')
    out['notes'] += notes_
    out['role'], out['role_text'] = r_, t_ or None
    if out['role'] != 'staff' and has(TRAINEE_WORDS, out['role_text'] or ''):
        out['notes'].append(f'role {out["role"]} downgraded to staff: trainee or apprentice')
        out['role'] = 'staff'
    resp = item.get('responsibility')
    if resp and any(contains(t, resp) for t in context):
        out['responsibility'] = norm(resp)
    elif resp:
        out['notes'].append('responsibility not found near the name')
    mt = item.get('mgmt_type')
    if mt in SEGMENTS and any(has(MGMT_TERMS[mt], t) for t in context):
        out['mgmt_type'] = mt
    elif mt:
        out['notes'].append(f'mgmt_type {mt} not stated near the name')

    def _widen(found_in):
        for i in range(len(window)):
            if found_in(window[i]):
                out['quote'] = norm(' · '.join([q, *window[:i + 1]]))
                out['notes'].append('contact detail from the following blocks of the same card')
                return True
        return False

    phone = item.get('phone')
    if phone and not phone_in_quote(phone, q) and _widen(lambda t: phone_in_quote(phone, t)):
        q = out['quote']
    email = item.get('email')
    if email and not email_in_quote(email, q) and _widen(lambda t: email_in_quote(email, t)):
        q = out['quote']
    if phone:
        main = phone_key(ctx.lead.get('main_phone'))
        if not phone_in_quote(phone, q):
            out['notes'].append('phone not in the same quote as the name')
        elif main and phone_key(phone) == main:
            out['notes'].append('phone is the office main line')
        else:
            # A second office number next to a name is not proof of a personal line. Personal only
            # when it is a mobile number or the page itself says so (Durchwahl, direkt, ...).
            clean = clean_phone_value(norm(phone), ctx.lead.get('postcode'))
            if not clean:
                out['notes'].append('phone is no valid number (date, no area code or noise): dropped')
            else:
                out['phone'] = clean
                k = phone_key(clean)
                if re.match(r'^01[567]', k):
                    out['phone_type'] = 'mobile'
                elif has(PERSONAL_LINE_WORDS, q):
                    out['phone_type'] = 'direct_dial'
                else:
                    out['phone_type'] = 'other'
                    out['notes'].append('number next to the name, not confirmed as a personal line')
    if out['phone_type'] == 'direct_dial' and not has(PERSONAL_LINE_WORDS, out['quote'] or ''):
        out['phone_type'] = 'other'                      # the stored quote must show the personal-line label
        out['notes'].append('number next to the name, not confirmed as a personal line')
    email = item.get('email')
    if email:
        if email_in_quote(email, q):
            out['email'] = email.strip().lower()
        else:
            out['notes'].append('email not in the same quote as the name')
    if item.get('owner_is_manager'):
        if has(OWNER_WORDS, q) and has(MANAGER_WORDS, q):
            out['same_as_owner'] = 1
        else:
            out['notes'].append('owner_is_manager not stated in the quote (checked across contacts)')
    return out


def _finish_contacts(contacts: list[dict], rejected: list[dict]) -> list[dict]:
    """Cross-contact rules: shared lines, owner = manager, duplicates."""
    holders: dict[str, set[str]] = {}
    for c in contacts:
        if c['phone']:
            holders.setdefault(phone_key(c['phone']), set()).add(name_key(c['person']))
    for c in contacts:
        if c['phone'] and len(holders[phone_key(c['phone'])]) > 1:
            c['notes'].append('phone shared by several people: not personal')
            c['phone'] = c['phone_type'] = None
    by_name: dict[str, list[dict]] = {}
    for c in contacts:
        by_name.setdefault(name_key(c['person']), []).append(c)
    for group in by_name.values():
        roles = {c['role'] for c in group}
        if 'CEO_owner' in roles and 'building_manager' in roles:
            for c in group:
                c['same_as_owner'] = 1
        if any(c['same_as_owner'] for c in group):
            for c in group:
                c['same_as_owner'] = 1
    # merge exact duplicates (same person, role, type): keep the one with most channels
    seen: dict[tuple, dict] = {}
    for c in contacts:
        k = (name_key(c['person']), c['role'], c['mgmt_type'], c['responsibility'])
        if k in seen:
            keep = seen[k]
            for f in ('phone', 'phone_type', 'email', 'role_text'):
                if not keep[f] and c[f]:
                    keep[f] = c[f]
            if c['phone'] and keep['phone'] != c['phone']:
                rejected.append({**c, 'reason': 'duplicate contact (second number kept as audit only)'})
            continue
        seen[k] = c
    return list(seen.values())


# ------------------------------------------------------------------ website check
def check_website(wc: dict | None, ctx: Ctx, facts_ok: list[dict], contacts_ok: list[dict]) -> tuple[list, list]:
    acc, rej = [], []
    if not wc:
        return acc, rej
    svc = wc.get('services')
    if svc in NONTARGET_TERMS:
        item = {'type': 'website', 'verdict': svc, 'ref': wc.get('ref'), 'quote': wc.get('quote')}
        a, err = anchor(ctx, wc.get('ref'), wc.get('quote'))
        residential = any(f['kpi'] == 2 and f['status'] == 'found' for f in facts_ok) or \
            any(c['role'] == 'building_manager' for c in contacts_ok)
        lead = ctx.lead
        named_manager = lead.get('category') in MANAGER_CATEGORIES or has(MGMT_NAME_TERMS, lead.get('name') or '')
        if not a:
            rej.append({**item, 'reason': err})
        elif a.page.kind == 'search':
            rej.append({**item, 'quote': a.quote, 'reason': 'exclusion needs the lead\'s own site, not a search/directory page'})
        elif has(PARKED_SITE, a.quote):
            rej.append({**item, 'quote': a.quote, 'reason': 'parked or placeholder site: not evidence of the business'})
        elif svc == 'not_property_manager' and named_manager:
            rej.append({**item, 'quote': a.quote,
                        'reason': 'category or name says property manager: kept (website may be wrong or partial)'})
        elif NONTARGET_TERMS[svc] and not has(NONTARGET_TERMS[svc], a.quote):
            rej.append({**item, 'quote': a.quote, 'reason': f'no {svc} wording in quote'})
        elif svc != 'metering_service' and residential:
            rej.append({**item, 'quote': a.quote,
                        'reason': 'residential segment or building manager found: kept as target'})
        else:
            acc.append({**item, 'quote': a.quote, 'url': a.page.url, 'page_id': a.page.id,
                        'block_id': a.block_id})
    elif svc not in (None, 'residential_management', 'unclear'):
        rej.append({'type': 'website', 'verdict': svc, 'reason': 'invalid services value'})

    flagged = ctx.lead.get('caretaker_check') is not None
    if wc.get('caretaker_firm') or flagged:
        role = wc.get('caretaker_role')
        item = {'type': 'caretaker', 'role': role, 'ref': wc.get('caretaker_ref'),
                'quote': wc.get('caretaker_quote')}
        a, err = anchor(ctx, wc.get('caretaker_ref'), wc.get('caretaker_quote')) \
            if wc.get('caretaker_ref') else (None, 'no caretaker evidence')
        if role not in ('manages', 'meter_access', 'neither'):
            reason = 'no caretaker role given'
        elif not a:
            reason = err
        elif not wc.get('caretaker_firm') and not flagged:
            reason = 'not a caretaker firm'
        elif not has(CARETAKER_TERMS, a.quote) and not flagged:
            reason = 'no caretaker wording in quote'
        elif role == 'manages' and not (has(r'verwalt|bewirtschaft', a.quote)
                                         or any(f['kpi'] == 2 and f['status'] == 'found' for f in facts_ok)):
            reason = 'manages-buildings not supported'
        elif role == 'meter_access' and not has(r'ables|zähler|messdienst|heizkosten', a.quote):
            reason = 'meter-access role not supported'
        else:
            reason = None
        if reason:
            rej.append({**item, 'reason': reason, 'fallback': 'flag'})
        else:
            acc.append({**item, 'quote': a.quote, 'url': a.page.url})
    return acc, rej


# ------------------------------------------------------------------ entry point
def check_output(output: dict, ctx: Ctx) -> tuple[list[dict], list[dict]]:
    accepted: list[dict] = []
    rejected: list[dict] = []
    seen = set()
    for item in output.get('facts') or []:
        r = check_fact(item, ctx)
        if r['status'] == 'rejected':
            rejected.append(r)
            continue
        key = (r['kpi'], repr(sorted(r['value'].items())), r['block_id'], r['quote'])
        if key not in seen:
            seen.add(key)
            accepted.append(r)
    # one quote scores in one KPI only: billing wins over provider (PLAN 2.2)
    billing_quotes = {(f['block_id'], f['page_id'], f['quote']) for f in accepted if f['kpi'] == 8}
    for f in accepted:
        if f['kpi'] == 6 and (f['block_id'], f['page_id'], f['quote']) in billing_quotes:
            f['reason'] = ((f['reason'] + '; ') if f['reason'] else '') + 'same quote as billing: billing scores'
    contacts = []
    ctx.names = [norm(i.get('person')) for i in output.get('contacts') or [] if i.get('person')]
    for item in output.get('contacts') or []:
        r = check_contact(item, ctx)
        (rejected if r['reason'] else contacts).append(r)
    contacts = _finish_contacts(contacts, rejected)
    accepted += contacts
    facts_ok = [x for x in accepted if x['type'] == 'fact']
    wa, wr = check_website(output.get('website_check'), ctx, facts_ok, contacts)
    return accepted + wa, rejected + wr


def backfill_spot_check_rules(db) -> dict:
    """Apply the 3 Dec 2026 spot-check rules to facts and contacts stored before them (no model call):
    in-house meter provider without meter-reading wording, unknown provider without metering wording,
    association named but not as membership, trainees as building managers, unlabelled direct dials."""
    import json as _json
    n = {'provider_in_house_rejected': 0, 'provider_unknown_indirect': 0, 'association_rejected': 0,
         'trainee_to_staff': 0, 'direct_dial_to_other': 0}
    known = set(PROVIDERS.values())
    for f in db.execute("SELECT id, kpi, value_json, quote FROM facts WHERE status='found' AND kpi IN (6, 10) "
                        "AND COALESCE(pass,'') <> 'directory'").fetchall():
        v, q = _json.loads(f[2] or '{}'), f[3] or ''
        if f[1] == 6 and v.get('provider') == 'in_house' and not has(METER_READING_WORDS, q):
            db.execute("UPDATE facts SET status='rejected', reason=? WHERE id=?",
                       ('in-house wording is about the bill, not meter reading (KPI 8)', f[0]))
            n['provider_in_house_rejected'] += 1
        elif f[1] == 6 and v.get('provider') not in known | {'in_house'} and not has(METERING_COMPANY_WORDS, q):
            db.execute("UPDATE facts SET status='found_indirect', reason=? WHERE id=?",
                       ('not a known metering company and no metering wording', f[0]))
            n['provider_unknown_indirect'] += 1
        elif f[1] == 10 and has(NOT_MEMBERSHIP_WORDS, q) and not has(MEMBERSHIP_WORDS, q):
            db.execute("UPDATE facts SET status='rejected', reason=? WHERE id=?",
                       ('association named, but not as membership (training, event, citation)', f[0]))
            n['association_rejected'] += 1
    for c in db.execute("SELECT id, role, role_text, phone_type, quote FROM contacts WHERE COALESCE(status,'found')='found'").fetchall():
        if c[1] != 'staff' and has(TRAINEE_WORDS, c[2] or ''):
            db.execute("UPDATE contacts SET role='staff' WHERE id=?", (c[0],))
            n['trainee_to_staff'] += 1
        if c[3] == 'direct_dial' and not has(PERSONAL_LINE_WORDS, c[4] or ''):
            db.execute("UPDATE contacts SET phone_type='other' WHERE id=?", (c[0],))
            n['direct_dial_to_other'] += 1
    db.commit()
    return n
