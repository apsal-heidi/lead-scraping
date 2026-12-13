"""One-off, idempotent repair of phone numbers already in the DB (no LLM, no network).

    PYTHONPATH=. .venv/bin/python -m lead_scraper.phone_repair [--dry-run] [--db PATH]

1. leads.main_phone / contacts.phone / channels.value: doubled country code ('+4949 211 ...') and a trunk 0 after
   '+49' repaired (the 049x area-code region 26xxx/49xxx is left alone); dates and numbers without an area code are
   removed (channel row deleted, main_phone / contact phone emptied).
2. channels (kind phone): a number that is a third party's / an emergency line is relabelled `third_party` (reason says
   which rule): the block names an authority / data-protection officer / chamber, the lead's own rescan classifies it
   third_party (privacy page, other business next to the number, emergency line, PDF outside the own switchboard),
   or the same number is shared by >= 3 leads with different website domains and is printed on none of their own
   Impressum / Kontakt pages (leads sharing a name token are a group switchboard and are kept).
3. Such a shared number is also removed as leads.main_phone (Telefon Zentrale starts with it).
Every change is printed and written to data/reports/phone_repair-<timestamp>.log."""
import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from lead_scraper import channels as ch
from lead_scraper import core

GENERIC_NAME = {'immobilien', 'immobilie', 'verwaltung', 'verwaltungs', 'hausverwaltung', 'gmbh', 'baugenossenschaft',
                'wohnungsbaugenossenschaft', 'wohnungsbau', 'grundstuecksverwaltung', 'immobilienverwaltung', 'gruppe',
                'group', 'hamburg', 'koeln', 'duesseldorf', 'berlin', 'muenchen', 'service', 'management', 'haus'}


def _name_tokens(name: str) -> set[str]:
    return {t for t in re.split(r'[^a-z0-9]+', ch.fold(name)) if len(t) >= 5 and t not in GENERIC_NAME}


class SharedIndex:
    """In-memory view of everything shared_numbers() reads (leads' name / website / main_phone, page kinds, phone
    channels). Built with one pass over the DB and kept current with refresh(): a batch step that repairs many towns
    one after the other (pipeline.step_guard_batch) then pays the whole-DB load once instead of once per town, and
    still sees exactly what a fresh shared_numbers(db) would see after each town (its own changes are refreshed)."""

    def __init__(self, db):
        self.leads_of: dict[str, set] = defaultdict(set)      # phone key -> lead ids holding it
        self.own_n: dict[str, int] = defaultdict(int)         # phone key -> (lead, key) pairs printed on an own office page
        self.keys: dict[str, tuple[frozenset, frozenset]] = {}  # lead id -> (keys held, keys on own office pages)
        # channels first, leads second: a lead created in between is then known, never a dangling channel row
        self.pages = {r['id']: r['kind'] for r in core.rows(db, 'SELECT id, kind FROM pages')}
        chans: dict[str, list] = defaultdict(list)
        for r in core.rows(db, "SELECT lead_id, value, page_id, label, url FROM channels WHERE kind='phone'"):
            chans[r['lead_id']].append(r)
        self.leads = {r['id']: r for r in core.rows(db, 'SELECT id, name, website, main_phone FROM leads')}
        for i in set(chans) | set(self.leads):
            self._set(i, chans.get(i, ()))
        self.n_load = 1

    def _set(self, lead_id, chan_rows) -> None:
        held, own = set(), set()
        for r in chan_rows:
            k = core.phone_key(r['value'])
            if not k:
                continue
            if r['label'] != 'third_party':
                held.add(k)
            if self.pages.get(r['page_id']) in ch.OFFICE_KINDS and r['label'] != 'third_party' \
                    and not ch.EMERGENCY_PAGE.search((r['url'] or '').split('://', 1)[-1].split('/', 1)[-1]):
                own.add(k)
        mk = core.phone_key((self.leads.get(lead_id) or {}).get('main_phone'))
        if mk:
            held.add(mk)
        old_held, old_own = self.keys.get(lead_id, (frozenset(), frozenset()))
        for k in old_held - held:
            self.leads_of[k].discard(lead_id)
        for k in held - old_held:
            self.leads_of[k].add(lead_id)
        for k in old_own - own:
            self.own_n[k] -= 1
        for k in own - old_own:
            self.own_n[k] += 1
        self.keys[lead_id] = (frozenset(held), frozenset(own))

    def refresh(self, db, lead_ids, chunk: int = 400) -> None:
        """Re-read leads and phone channels of these leads (after a repair changed them). Page kinds are static."""
        ids = list(lead_ids)
        for n in range(0, len(ids), chunk):
            part = ids[n:n + chunk]
            q = ','.join('?' * len(part))
            for r in core.rows(db, f'SELECT id, name, website, main_phone FROM leads WHERE id IN ({q})', part):
                self.leads[r['id']] = r
            chans: dict[str, list] = defaultdict(list)
            for r in core.rows(db, f"SELECT lead_id, value, page_id, label, url FROM channels WHERE kind='phone' "
                                   f"AND lead_id IN ({q})", part):
                chans[r['lead_id']].append(r)
            for i in part:
                self._set(i, chans.get(i, ()))

    def shared(self, min_domains: int = 3) -> tuple[dict[str, list[dict]], list[tuple[str, list[str]]]]:
        leads = self.leads
        shared, kept = {}, []
        for k, ids in self.leads_of.items():
            if len(ids) < min_domains:
                continue
            ids = [i for i in ids if i in leads]
            doms = {ch.reg_domain(core.domain(leads[i]['website'])) for i in ids if leads[i]['website']}
            if len(doms) < min_domains:
                continue
            toks = [_name_tokens(leads[i]['name']) for i in ids]
            group = any(a & b for n, a in enumerate(toks) for b in toks[n + 1:])
            if group or self.own_n.get(k, 0) > 0:
                kept.append((k, sorted(leads[i]['name'] for i in ids)))
            else:
                shared[k] = [leads[i] for i in ids]
        return shared, kept


def shared_numbers(db, min_domains: int = 3) -> tuple[dict[str, list[dict]], list[tuple[str, list[str]]]]:
    """({key: [leads]} for numbers printed / listed for >= min_domains leads with different website domains and on
    none of their own Impressum / Kontakt pages, [(key, names)] of group switchboards that were kept)."""
    return SharedIndex(db).shared(min_domains)


def _block_text(db, row) -> str:
    """Full text of the block the channel was read from (the stored quote is cut at 300 characters)."""
    if row['page_id'] and row['block_id'] is not None:
        p = core.rows(db, 'SELECT blocks_json FROM pages WHERE id=?', (row['page_id'],))
        try:
            for b in json.loads(p[0]['blocks_json'] or '[]') if p else []:
                if b.get('id') == row['block_id']:
                    return b.get('text') or row['quote'] or ''
        except ValueError:
            pass
    return row['quote'] or ''


def repair(db, apply: bool = True, log=print, batch: str | None = None, rescan: bool = True,
           index: SharedIndex | None = None) -> dict:
    """batch (one tag or a comma list) limits what is changed to those leads (shared numbers are still found over the
    whole DB); rescan=False skips the per-lead page rescan (slow, ~0.2 s per lead: the pipeline's own channel scan has
    just done it) and keeps the SQL-only rules. index: a SharedIndex kept across several repair() calls (one per town of a
    batch step); it is refreshed for this call's leads before and after, so the result equals the one without it."""
    n = defaultdict(int)

    def change(kind: str, lead: dict, old, new, why: str = '') -> None:
        n[kind] += 1
        log(f"{kind}\t{lead['id']}\t{lead['name']}\t{old!r} -> {new!r}\t{why}")

    bs = [b for b in str(batch or '').split(',') if b]
    scope = ' WHERE batch IN (%s)' % ','.join('?' * len(bs)) if bs else ''
    leads = core.rows(db, 'SELECT id, name, postcode, website, main_phone FROM leads' + scope, bs)
    in_scope = {l['id'] for l in leads}
    now = core.now()
    # --- 1. normalise / drop impossible values
    for l in leads:
        mp = l['main_phone']
        if mp and mp.strip():
            new = core.normalize_phone(mp, l['postcode'])
            if not ch.sane_phone(new):
                change('main_phone_dropped', l, mp, None, 'date or number without area code')
                new = None
            elif new != mp:
                change('main_phone_normalised', l, mp, new, 'doubled country code / trunk 0')
            if new != mp and apply:
                db.execute('UPDATE leads SET main_phone=?, updated_at=? WHERE id=?', (new, now, l['id']))
        for c in core.rows(db, "SELECT id, phone FROM contacts WHERE lead_id=? AND phone IS NOT NULL AND phone!=''", (l['id'],)):
            new = core.normalize_phone(c['phone'], l['postcode'])
            if not ch.sane_phone(new):
                new = None
            if new != c['phone']:
                change('contact_phone_fixed', l, c['phone'], new)
                if apply:
                    db.execute('UPDATE contacts SET phone=? WHERE id=?', (new, c['id']))
        for r in core.rows(db, "SELECT * FROM channels WHERE lead_id=? AND kind='phone'", (l['id'],)):
            new = core.normalize_phone(r['value'], l['postcode'])
            if not ch.sane_phone(new):
                change('channel_deleted', l, r['value'], None, 'date or number without area code')
                if apply:
                    db.execute('DELETE FROM channels WHERE id=?', (r['id'],))
                continue
            if new != r['value']:
                change('channel_normalised', l, r['value'], new)
                if apply:
                    nid = core.ident(l['id'], 'phone', core.phone_key(new))
                    if nid != r['id'] and core.rows(db, 'SELECT 1 FROM channels WHERE id=?', (nid,)):
                        db.execute('DELETE FROM channels WHERE id=?', (r['id'],))       # the corrected number already exists
                    else:
                        db.execute('UPDATE channels SET value=?, id=? WHERE id=?', (new, nid, r['id']))
        if apply and db.in_transaction:
            # per lead: never hold the write lock across the scan of the remaining leads (two batches in flight,
            # 12 Dec 2026: Deep writers of the other batch timed out with 'database is locked')
            db.commit()
    if apply:
        db.commit()
    # --- 2. relabel third-party / emergency numbers: A) by the lead's own rescan / the block, B) shared between leads
    leads = core.rows(db, 'SELECT * FROM leads' + scope, bs)

    def relabel(l, r, why):
        if r['source'] == 'llm':
            log(f"skipped_llm_label\t{l['id']}\t{l['name']}\t{r['value']!r}\t{why}")
            return
        change('relabelled_third_party', l, f"{r['value']} [{r['label']}]", 'third_party', why)
        if apply:
            db.execute("UPDATE channels SET label='third_party', status='pending', reason=?, contact_id=NULL WHERE id=?",
                       (why, r['id']))
    for l in leads:
        rows_ = core.rows(db, "SELECT * FROM channels WHERE lead_id=? AND kind='phone' AND label!='third_party'", (l['id'],))
        if not rows_:
            continue
        scan = {}
        if rescan and core.rows(db, 'SELECT 1 FROM pages WHERE lead_id=? LIMIT 1', (l['id'],)):
            scan = {r['key']: r for r in ch.classify_scan(db, l) if r['kind'] == 'phone' and r['label'] == 'third_party'}
        main_k = core.phone_key(l['main_phone'])
        for r in rows_:
            k = core.phone_key(r['value'])
            if k == main_k:
                continue
            if k in scan:
                relabel(l, r, scan[k]['reason'])
            elif ch.THIRD_PARTY_BLOCK.search(_block_text(db, r)):
                relabel(l, r, 'block names an authority / data-protection officer / chamber')
        if apply and db.in_transaction:
            db.commit()
    if apply:
        db.commit()
    if index is not None:
        index.refresh(db, in_scope or [l['id'] for l in leads])       # stage 1 / 2A changed these leads
        shared, kept = index.shared()
    else:
        shared, kept = shared_numbers(db)
    for k, names in kept:
        log(f'shared_number_kept\t{k}\t{len(names)} leads, group switchboard or printed on an own Impressum page\t{names[:5]}')
    for l in leads:
        for r in core.rows(db, "SELECT * FROM channels WHERE lead_id=? AND kind='phone' AND label!='third_party'", (l['id'],)):
            k = core.phone_key(r['value'])
            if k in shared and k != core.phone_key(l['main_phone']):
                relabel(l, r, f'number shared by {len(shared[k])} leads with different domains, on none of their own '
                              'Impressum / Kontakt pages')
        if apply and db.in_transaction:
            db.commit()
    # --- 3. a shared number is no main phone either
    for k, ls in shared.items():
        for l in ls:
            if l['id'] in in_scope and core.phone_key(l['main_phone']) == k:
                change('main_phone_dropped', l, l['main_phone'], None, f'shared by {len(ls)} leads with different domains')
                if apply:
                    db.execute('UPDATE leads SET main_phone=NULL, updated_at=? WHERE id=?', (now, l['id']))
    if apply:
        db.commit()
    if index is not None:
        index.refresh(db, in_scope or [l['id'] for l in leads])       # stage 2B / 3 changed them again
    return dict(n)


def safety_net(db, batch: str | None = None, rescan: bool = False, log=None, index: SharedIndex | None = None) -> dict:
    """The live-run form of the repair: normalise / drop impossible phones, relabel third-party numbers, drop numbers
    shared by >= 3 unrelated leads. Idempotent, SQL only (no page rescan unless rescan=True), restricted to the batch.
    Run by the pipeline before scoring and before export (pipeline.step_guard)."""
    lines: list[str] = []
    res = repair(db, apply=True, log=log or lines.append, batch=batch, rescan=rescan,
                 index=index)
    lines = [x for x in lines if not x.startswith('shared_number_kept')]
    if lines and log is None:
        out = core.reports_dir(db) / 'phone_guard.log'
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open('a') as f:
            f.write(f"# {core.now()} batch={batch}\n" + '\n'.join(lines) + '\n')
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--dry-run', action='store_true', help='log what would change, change nothing')
    ap.add_argument('--db', default=str(core.DB_PATH))
    ap.add_argument('--batch', help='only change leads of this batch (comma list); shared numbers are still found DB-wide')
    ap.add_argument('--no-rescan', action='store_true', help='skip the per-lead page rescan (fast, SQL rules only)')
    a = ap.parse_args(argv)
    db = core.connect(a.db)
    out = Path(a.db).parent / 'reports' / f"phone_repair-{core.now().replace(':', '').replace(' ', '_')}.log"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('w') as f:
        def log(msg):
            print(msg)
            f.write(msg + '\n')
        res = repair(db, apply=not a.dry_run, log=log, batch=a.batch, rescan=not a.no_rescan)
        log(json.dumps(res))
    print('log:', out, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
