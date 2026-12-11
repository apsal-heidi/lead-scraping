"""Website write-back and "points to another lead" (PLAN 5.1 step 1, 4.3 step 1; 10 Dec 2026). Code only, no model, no web.

A site found by the website search with less than high confidence, or by Deep, is stored as the lead's website
only when a stored page on that domain confirms the firm: an Impressum page that names the firm (or sits on a page
with the lead's postcode), or the firm name plus street or postcode on any page of the domain. Directory, platform,
register and job hosts never count (search.host_class + EXTRA_NOT_OWN).

If the confirmed domain is the website of another non-excluded lead, the lead is not researched on its own:
  * its name carries the other lead's brand / short name / acronym  -> excluded='branch_of', KPI 13 branch address on
    the head office, contacts moved to it unless already there;
  * otherwise -> possible duplicate on the review list (data/reports/duplicate-review.json), nothing excluded.
Branch offices without website and phone ("X Verwalterbüro Y") are matched to a head office by brand + same city."""
from __future__ import annotations

import functools
import json
import re
from collections import defaultdict

from lead_scraper import core
from lead_scraper.discovery import (GENERIC_TOKENS, LEGAL_TOKENS, OFFICE_PASS, SOCIAL_HOSTS, fold, is_platform_domain,
                                    name_stem, registrable)
from lead_scraper.search import host_class

BRANCH_PASS = 'branch_of'
BRANCH_EXCL = 'branch_of'
# Registers, portals and job boards that host_class does not know; substring match on the host.
EXTRA_NOT_OWN = re.compile(r'handelsregister|northdata|firmenwissen|ebz-stellenboerse|stellenboerse|stellenmarkt|'
                           r'kimeta|jobs?\.|wikipedia|wikimedia|vdiv\.de|immobilienscout|immowelt|dnb\.com|'
                           r'creditreform|bundesanzeiger|opencorporates|moneyhouse|11880|dasoertliche|gelbeseiten|'
                           r'facebook|linkedin|xing|google', re.I)
BRANCH_WORDS = re.compile(r'verwalterb[uü]ro|gesch[aä]ftsstelle|niederlassung|filiale|zweigstelle|regionalb[uü]ro|'
                          r'kundenzentrum|kundenb[uü]ro|servicestelle|\bb[uü]ro\b|\bstandort\b', re.I)


def own_site_host(url: str | None) -> bool:
    """True when the URL is on a company's own site (not a directory, register, portal, social or job host)."""
    host = core.domain(url)
    if not host or '.' not in host:
        return False
    if host_class(url) in ('directory', 'platform', 'job') or EXTRA_NOT_OWN.search(host):
        return False
    return registrable(host) not in SOCIAL_HOSTS


def _tokens(s: str | None) -> list[str]:
    return list(_tokens_t(s)) if s is None or len(s) <= 300 else _tokens_raw(s)


@functools.lru_cache(maxsize=400_000)
def _tokens_t(s: str | None) -> tuple[str, ...]:
    return tuple(_tokens_raw(s))


def _tokens_raw(s: str | None) -> list[str]:
    return [t for t in re.sub(r'[^a-z0-9]+', ' ', fold(s).replace('&', ' ')).split() if t not in LEGAL_TOKENS and t != 'und']


def _blocks_text(row) -> str:
    try:
        blocks = json.loads(row['blocks_json'] or '[]')
    except ValueError:
        return ''
    return fold(' '.join(b.get('text') or '' for b in blocks if isinstance(b, dict)))


_GENERICISH = re.compile(r'immobil|verwalt|wohnung|wohnbau|genoss|baugen|bauverein|gesellschaft|aktien|gruppe|center|centre|'
                         r'zentrum|business|management|managment|geschaeftsstelle|niederlassung|filiale|buero|standort|'
                         r'service|haus$|hausverw')


def _key_tokens(name: str | None) -> list[str]:
    """Distinctive name tokens: not legal form, not a generic real-estate / branch word, not a city."""
    return list(_key_tokens_t(name)) if name is None or len(name) <= 300 else _key_tokens_raw(name)


@functools.lru_cache(maxsize=400_000)
def _key_tokens_t(name: str | None) -> tuple[str, ...]:
    return tuple(_key_tokens_raw(name))


def _key_tokens_raw(name: str | None) -> list[str]:
    return [t for t in _tokens(name) if len(t) >= 3 and t not in GENERIC_TOKENS and not _GENERICISH.match(t)
            and not t.isdigit()]


def dom_related(dom: str, name: str | None) -> bool:
    """The domain's name part and the firm name share a distinctive token (or the domain is the name's acronym)."""
    label = fold(dom.split('.')[0])
    parts = {p for p in label.split('-') if len(p) >= 3}
    flat = ''.join(_tokens(name))
    toks = _key_tokens(name)
    if any(t in label for t in toks if len(t) >= 4) or any(t == p for t in toks for p in parts):
        return True
    if any(p in flat for p in parts if len(p) >= 5 and p not in GENERIC_TOKENS and not _GENERICISH.match(p)):
        return True
    allt = _tokens(name)
    return len(allt) >= 2 and ''.join(t[0] for t in allt) == label.replace('-', '')


def _has(words: set[str], t: str) -> bool:
    return t in words or any(w.startswith(t) for w in words)


def _street_word(street: str | None) -> str:
    ws = [w for w in re.sub(r'[^a-z]+', ' ', fold(street)).split() if len(w) >= 5]
    return max(ws, key=len) if ws else ''


def confirm_domain(db, lead: dict) -> dict | None:
    """Best own-site domain among the lead's stored pages that is confirmed by page content, else None.
    -> {'domain', 'url', 'why'} (url = the confirming page)."""
    by_dom: dict[str, list] = defaultdict(list)
    for r in core.rows(db, 'SELECT url, kind, blocks_json FROM pages WHERE lead_id=?', (lead['id'],)):
        if own_site_host(r['url']):
            by_dom[registrable(r['url'])].append(r)
    name_t = [t for t in _tokens(lead['name']) if len(t) >= 3]
    key_t = [t for t in name_t if t not in GENERIC_TOKENS and len(t) >= 4]
    plz = (lead.get('postcode') or '').strip()
    street = _street_word(lead.get('street'))
    best = None
    for dom, pages in by_dom.items():
        if not dom or is_platform_domain(dom):
            continue
        for p in pages:
            text = _blocks_text(p)
            words = set(text.split())
            has_plz = bool(plz) and re.search(rf'(?<!\d){re.escape(plz)}(?!\d)', text) is not None
            has_street = bool(street) and street in text
            name_all = bool(name_t) and all(_has(words, t) for t in name_t)
            name_key = bool(key_t) and any(_has(words, t) for t in key_t)
            why = ''
            related = dom_related(dom, lead['name'])
            # a domain unrelated to the name (directory, news, reference page) never counts, whatever the page says
            if related and ('impressum' in (p['kind'] or '') or '/impressum' in p['url'].lower()) and (name_key or name_all):
                why = 'Impressum page naming the firm'
            elif related and name_all and (has_plz or has_street):
                why = 'firm name plus ' + ('postcode' if has_plz else 'street') + ' on the page'
            if why:
                cand = {'domain': dom, 'url': p['url'], 'why': why, 'n': len(pages), 'imp': why.startswith('Impressum')}
                if best is None or (cand['imp'], cand['n']) > (best['imp'], best['n']):
                    best = cand
                break
    return {k: best[k] for k in ('domain', 'url', 'why')} if best else None


def _brands(head: dict) -> set[str]:
    """Brand / short name / acronym of a head-office lead: its distinctive name tokens, the domain name and the
    initials of its name."""
    out = set(_key_tokens(head['name']))
    dom = registrable(head.get('website'))
    if dom:
        out.add(dom.split('.')[0])
    toks = _tokens(head['name'])
    if len(toks) >= 2:
        out.add(''.join(t[0] for t in toks))
    return {b for b in out if len(b) >= 3}


def _is_branch(lead: dict, head: dict, first_only: bool = False) -> str | None:
    """The brand shared by the lead's name and the head office (first_only: it must be the lead's first distinctive word) when the lead is a branch / location of it; None for
    the same firm under a variant name (its distinctive tokens are all in the head's name: a duplicate) or when no
    brand is shared."""
    mine = _key_tokens(lead['name'])
    theirs = set(_key_tokens(head['name'])) | _brands(head)
    if mine and all(any(h.startswith(t) or t.startswith(h) for h in theirs) for t in mine):
        return None
    ltoks = set(_tokens(lead['name']))
    for b in sorted(_brands(head), key=len, reverse=True):
        if b in (ltoks if not first_only else set(mine[:1])):
            # a plain name word (Niesen in "Willi Niesen Hausverwaltungen") is not enough: the name must also say
            # branch (Verwalterbüro, Geschäftsstelle, ...) or carry the head's short name / acronym (bgfg)
            if BRANCH_WORDS.search(lead['name'] or '') or b not in set(_key_tokens(head['name'])):
                return b
    return None


def _head_by_domain(db, lead_id: str, dom: str) -> list[dict]:
    return [h for h in core.rows(db, "SELECT * FROM leads WHERE excluded IS NULL AND id!=? AND TRIM(COALESCE(website,''))!=''",
                                 (lead_id,)) if registrable(h['website']) == dom]


def plan(db, batch: str | None = None, lead_ids=None) -> dict:
    """Decide, without writing: {'link': [...], 'branch': [...], 'duplicate': [...]} for leads without a website
    (research status any, not excluded) whose stored pages confirm a domain, plus website-less branch offices."""
    bs = [b for b in str(batch or '').split(',') if b]
    sql = "SELECT * FROM leads WHERE excluded IS NULL AND TRIM(COALESCE(website,''))=''"
    if bs:
        sql += f" AND batch IN ({','.join('?' * len(bs))})"
    leads = core.rows(db, sql + ' ORDER BY id', bs)
    if lead_ids is not None:
        keep = set(lead_ids)
        leads = [l for l in leads if l['id'] in keep]
    out = {'link': [], 'branch': [], 'duplicate': []}
    handled = set()
    for l in leads:
        c = confirm_domain(db, l)
        if not c:
            continue
        handled.add(l['id'])
        heads = _head_by_domain(db, l['id'], c['domain'])
        if not heads:
            out['link'].append({'lead': l, **c})
            continue
        for h in heads:
            brand = _is_branch(l, h)
            if brand:
                out['branch'].append({'lead': l, 'head': h, 'domain': c['domain'], 'url': c['url'], 'why': c['why'],
                                      'match': 'Domain', 'brand': brand})
                break
        else:
            out['duplicate'].append({'lead': l, 'head': heads[0], 'domain': c['domain'], 'url': c['url'], 'why': c['why']})
    # branch offices with neither website nor phone: brand + same city
    heads = core.rows(db, "SELECT * FROM leads WHERE excluded IS NULL AND TRIM(COALESCE(website,''))!=''")
    for l in leads:
        if l['id'] in handled or (l['main_phone'] or '').strip() or not BRANCH_WORDS.search(l['name'] or ''):
            continue
        for h in heads:
            if h['id'] != l['id'] and core.norm(h['city']).casefold() == core.norm(l['city']).casefold() and l['city'] \
                    and (b := _is_branch(l, h, first_only=True)):
                out['branch'].append({'lead': l, 'head': h, 'domain': registrable(h['website']), 'url': None,
                                      'why': f'name carries the brand {b!r} of {h["name"]}, same city', 'match': 'Marke',
                                      'brand': b})
                break
    return out


def _move_contacts(db, lead_id: str, head_id: str) -> int:
    """Move the branch's contacts to the head office unless already there: same person with the same phone / e-mail, or
    the same person again without any number or e-mail. No row is copied."""
    have = {(fold(r['person']), core.phone_key(r['phone']), (r['email'] or '').lower())
            for r in core.rows(db, 'SELECT person, phone, email FROM contacts WHERE lead_id=?', (head_id,))}
    moved = 0
    for r in core.rows(db, 'SELECT * FROM contacts WHERE lead_id=? ORDER BY id', (lead_id,)):
        key = (fold(r['person']), core.phone_key(r['phone']), (r['email'] or '').lower())
        empty = not key[1] and not key[2]
        if key in have or (empty and any(k[0] == key[0] for k in have)):
            continue
        db.execute('UPDATE contacts SET lead_id=? WHERE id=?', (head_id, r['id']))
        have.add(key)
        moved += 1
    return moved


def apply_branch(db, b: dict) -> dict:
    l, h = b['lead'], b['head']
    ts = core.now()
    value = {'city': l.get('city'), 'postcode': l.get('postcode'), 'street': l.get('street'), 'source_type': 'registry',
             'publisher': 'Overture Maps Foundation' if (l.get('source') or 'overture') == 'overture' else l.get('source'),
             'office_lead_id': l['id'], 'match': b['match'], 'match_key': b['domain'] or b['brand']}
    listing = ', '.join(x for x in (l['name'], l.get('street'), ' '.join(x for x in (l.get('postcode'), l.get('city')) if x)) if x)
    quote = f'{listing} (branch office of {h["name"]}; {b["why"]})'
    db.execute("INSERT OR REPLACE INTO facts(id,lead_id,kpi,value_json,status,page_id,url,block_id,quote,"
               "evidence_date,historical,reason,pass,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (core.ident(h['id'], BRANCH_PASS, 13, l['id']), h['id'], 13, core.jdump(value), 'found', None,
                b['url'] or h['website'], None, quote, None, 0,
                f'branch office merged into the head office ({l["id"]})', BRANCH_PASS, ts))
    moved = _move_contacts(db, l['id'], h['id'])
    db.execute('UPDATE leads SET excluded=?, exclusion_evidence=?, cluster_id=?, updated_at=? WHERE id=?',
               (BRANCH_EXCL, f'branch of lead {h["id"]} ({h["name"]}): {b["why"]}', h['id'], ts, l['id']))
    db.commit()
    return {'lead': l['id'], 'head': h['id'], 'contacts_moved': moved}


def duplicate_file(db):
    return core.reports_dir(db) / 'duplicate-review.json'


def add_duplicates(db, dups: list[dict]) -> int:
    """Append possible duplicates to the review list (same shape as the group / subsidiary list of 4.3)."""
    f = duplicate_file(db)
    cur = json.loads(f.read_text()) if f.exists() else []
    seen = {tuple(sorted(x['lead_ids'])) for x in cur}
    n = 0
    for d in dups:
        ids = sorted([d['lead']['id'], d['head']['id']])
        if tuple(ids) in seen:
            continue
        seen.add(tuple(ids))
        cur.append({'stem': d['domain'], 'reason': 'possible duplicate: shared website domain', 'lead_ids': ids,
                    'leads': [{'id': x['id'], 'name': x['name'], 'domains': [d['domain']]} for x in (d['lead'], d['head'])],
                    'evidence_url': d['url'], 'found': core.now()[:10]})
        n += 1
    if n:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
    return n


def link(db, batch: str | None = None, dry_run: bool = False, only_ids=None) -> dict:
    """Write back confirmed websites, merge branches, list possible duplicates. -> counts and the linked lead ids
    (the caller re-crawls those, see pipeline.step_site). only_ids limits the leads handled (e.g. the branch merges)."""
    p = plan(db, batch, lead_ids=only_ids)
    res = {'plan': p, 'linked': [], 'branches': [], 'duplicates': 0}
    if dry_run:
        return res
    for x in p['link']:
        db.execute("UPDATE leads SET website=?, updated_at=? WHERE id=? AND TRIM(COALESCE(website,''))=''",
                   (f'https://{x["domain"]}/', core.now(), x['lead']['id']))
        res['linked'].append(x['lead']['id'])
    db.commit()
    res['branches'] = [apply_branch(db, b) for b in p['branch']]
    res['duplicates'] = add_duplicates(db, p['duplicate'])
    return res


def recrawl(db, lead_ids, workers: int = 4) -> dict:
    """Own-site crawl (Qualify step 2) and channel scan (6d) for freshly linked leads. No model call: pages and
    channels only, so leads that are already extracted / deep_done are not paid for again. A deep_done lead gets the
    confirming scan (as at the end of Deep: confirmed channels fill main_phone / general_email); a lead still in
    Qualify gets the plain rule scan and is extracted by its normal pass."""
    from lead_scraper import channels, crawl
    ids = list(lead_ids)
    if not ids:
        return {'crawled': 0, 'scanned': 0, 'errors': 0}
    leads = [l for l in core.rows(db, f"SELECT * FROM leads WHERE id IN ({','.join('?' * len(ids))})", ids)]
    reports = crawl.crawl_many(db, leads, workers=workers) or []
    scanned = errors = 0
    for l in leads:
        try:
            channels.scan_lead(db, l['id'], 'rule', confirm=l['research_status'] == 'deep_done')
            scanned += 1
        except Exception:  # noqa: BLE001 - a scan must not stop the others
            errors += 1
    return {'crawled': len(reports), 'scanned': scanned, 'errors': errors}
