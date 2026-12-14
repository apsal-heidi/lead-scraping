"""`no_information` exclusion (PLAN 5.1 step 5b, 10 Dec 2026).

A lead with no website of its own and no phone / e-mail anywhere cannot be called or verified: it moves to the
Excluded tab with reason `no_information`. Only leads whose Qualify pass is done are excluded (a lead
not yet searched may still get a website). Run after Qualify, after Deep and before every score / export
(pipeline.step_guard); a lead that later gets a website, phone or e-mail comes back. Idempotent, code only.
Leads excluded for any other reason are never touched."""
from __future__ import annotations

from lead_scraper import core, portals, sitelink

REASON = 'no_information'


def find(db, lead_ids) -> set[str]:
    """Ids among `lead_ids` with no own website, no phone and no e-mail anywhere (research status ignored)."""
    ids = set(lead_ids)
    if not ids:
        return set()
    todo = list(ids)
    parts = [todo[n:n + 400] for n in range(0, len(todo), 400)]

    def sel(sql, part, extra=''):
        return core.rows(db, f"{sql} IN ({','.join('?' * len(part))}){extra}", part)

    # a city / county / regional portal link is a cited listing, not the firm's website (portals.is_city_portal, M3)
    have = set()
    for part in parts:
        have |= {r['id'] for r in sel('SELECT id, website, main_phone, general_email FROM leads WHERE id', part)
                 if (r['main_phone'] or '').strip() or (r['general_email'] or '').strip()
                 or ((r['website'] or '').strip() and not portals.is_city_portal(r['website']))}
    # a stored page counts only when it sits on a domain that confirms the firm (sitelink): search pages of random
    # hosts (news, references, authorities) do not make a lead reachable
    page_ids: set = set()
    for part in parts:
        page_ids |= {r['lead_id'] for r in sel('SELECT DISTINCT lead_id FROM pages WHERE lead_id', part)} & (ids - have)
    page_list = list(page_ids)
    for n in range(0, len(page_list), 400):
        for l in sel('SELECT * FROM leads WHERE id', page_list[n:n + 400]):
            if sitelink.confirm_domain(db, l):
                have.add(l['id'])
    for part in parts:
        have |= {r['lead_id'] for r in sel(
            "SELECT lead_id FROM contacts WHERE COALESCE(status,'found')='found' "
            "AND (TRIM(COALESCE(phone,''))!='' OR TRIM(COALESCE(email,''))!='') AND lead_id", part)}
        have |= {r['lead_id'] for r in sel(
            "SELECT lead_id FROM channels WHERE status='confirmed' AND label!='third_party' "
            "AND TRIM(COALESCE(value,''))!='' AND lead_id", part)}
    return ids - have


def apply(db, batch: str | None = None, lead_ids=None) -> dict:
    """Set / lift `no_information` for the leads of the batch (comma list; None = all) or `lead_ids`.
    Returns {'excluded': [ids], 'lifted': [ids]}."""
    bs = [b for b in str(batch or '').split(',') if b]
    sql = 'SELECT id, excluded, research_status FROM leads WHERE (excluded IS NULL OR excluded=?)'
    args: list = [REASON]
    if bs:
        sql += f" AND batch IN ({','.join('?' * len(bs))})"
        args += bs
    leads = core.rows(db, sql, args)
    if lead_ids is not None:
        keep = set(lead_ids)
        leads = [l for l in leads if l['id'] in keep]
    none = find(db, [l['id'] for l in leads])
    today = core.now()[:10]
    out: dict = {'excluded': [], 'lifted': []}
    for l in leads:
        i = l['id']
        if i in none and l['excluded'] is None and l['research_status'] in ('qualify_done', 'deep_done'):
            db.execute('UPDATE leads SET excluded=?, exclusion_evidence=?, updated_at=? WHERE id=? AND excluded IS NULL',
                       (REASON, f'no website, phone or e-mail found (checked {today})', core.now(), i))
            out['excluded'].append(i)
        elif i not in none and l['excluded'] == REASON:
            db.execute('UPDATE leads SET excluded=NULL, exclusion_evidence=NULL, updated_at=? WHERE id=? AND excluded=?',
                       (core.now(), i, REASON))
            out['lifted'].append(i)
    db.commit()
    return out
