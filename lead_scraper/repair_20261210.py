"""One-off repair of 10 Dec 2026: doubtful merges and the directories cleanup that re-deduped researched leads.

Dry run by default (read-only connection, nothing written); `--apply` writes.

  1. Backup: online sqlite backup to data/leads-before-merge-repair-20261210.sqlite (kept if it already exists).
  2. Undo the discovery-cleanup exclusions of 2026-12-10T20:02 (directories.apply_candidates ran apply_cleanup over the whole
     city): leads of the given batches that were active in the reference snapshot and now carry `duplicate of <id>` with
     that update time get excluded / exclusion_evidence / cluster_id back from the snapshot. The cleanup only wrote the
     leads table (no facts / contacts / channels moved), so nothing else needs restoring. Each restored pair is then
     re-evaluated with the doubtful rule (merge.doubtful_pair + different own websites): same firm -> proper merge
     through merge.apply_merge, doubtful -> possible_duplicates (call-note line in both leads), no merge.
  3. The merges of the final cross-batch pass (2026-12-10T22:01): every one that is doubtful under the new rule is
     unmerged (merge.unmerge: moves back, pair blocked) and recorded as possible duplicate; the others stay.
  4. Both leads of every doubtful pair and every touched survivor are re-scored (call notes regenerate).
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

from lead_scraper import core, merge
from lead_scraper.discovery import domain_keys

BACKUP = core.DATA / 'leads-before-merge-repair-20261210.sqlite'
CLEANUP_TS = '2026-12-10T20:02'
FINAL_PASS_FROM, FINAL_PASS_TO = '2026-12-10T22:01', '2026-12-10T22:03'
BATCHES = ('koeln', 'duesseldorf')


def backup(db: sqlite3.Connection, dest: Path = BACKUP) -> str:
    if dest.exists():
        return f'kept existing {dest.name}'
    dest.parent.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(dest)
    try:
        db.backup(out)
    finally:
        out.close()
    return f'written {dest.name}'


def different_websites(a: dict, b: dict) -> bool:
    da, dbm = domain_keys(a.get('website'), None), domain_keys(b.get('website'), None)
    return bool(da and dbm and not (da & dbm))


def classify(db, a: dict, b: dict, regs: dict, pw_base: set) -> tuple[str, str]:
    """-> ('doubtful' | 'merge', why) for a discovery-cleanup pair."""
    if different_websites(a, b):
        return 'doubtful', 'verschiedene Websites'
    why = merge.doubtful_pair(db, a, b, regs, pw_base)
    return ('doubtful', why) if why else ('merge', '')


def _rule(a: dict, b: dict) -> tuple[str, str]:
    if domain_keys(a.get('website'), None) & domain_keys(b.get('website'), None):
        return 'discovery:domain', sorted(domain_keys(a.get('website'), None))[0]
    pa, pb = core.phone_key(a.get('main_phone')), core.phone_key(b.get('main_phone'))
    if pa and pa == pb:
        return 'discovery:phone', pa
    return 'discovery:name', ''


def cleanup_candidates(db, snapshot: Path, batches=BATCHES) -> list[dict]:
    ref = sqlite3.connect(f'file:{snapshot}?mode=ro', uri=True)
    ref.row_factory = sqlite3.Row
    try:
        snap = {r['id']: dict(r) for r in ref.execute(
            f"SELECT id, excluded, exclusion_evidence, cluster_id FROM leads WHERE excluded IS NULL "
            f"AND batch IN ({','.join('?' * len(batches))})", batches)}
    finally:
        ref.close()
    out = []
    for r in core.rows(db, f"SELECT id, batch, excluded FROM leads WHERE excluded LIKE 'duplicate of %' AND updated_at LIKE ? "
                           f"AND batch IN ({','.join('?' * len(batches))}) ORDER BY id", (CLEANUP_TS + '%', *batches)):
        if r['id'] in snap:
            out.append({'id': r['id'], 'target': r['excluded'][len(merge.DUP_PREFIX):], 'ref_evidence': snap[r['id']]['exclusion_evidence'],
                        'ref_cluster': snap[r['id']]['cluster_id']})
    return out


def final_pass_merges(db) -> list[dict]:
    out = []
    for r in core.rows(db, "SELECT id, excluded, exclusion_evidence FROM leads WHERE excluded LIKE 'duplicate of %' AND updated_at >= ? "
                           "AND updated_at < ? ORDER BY id", (FINAL_PASS_FROM, FINAL_PASS_TO)):
        m = re.match(r'(domain\+address|domain\+director|register): (.*?) \(same legal entity', r['exclusion_evidence'] or '')
        if m:
            out.append({'loser': r['id'], 'survivor': r['excluded'][len(merge.DUP_PREFIX):], 'rule': m.group(1), 'key': m.group(2)})
    return out


def _lead(db, i: str) -> dict | None:
    r = core.rows(db, 'SELECT rowid AS rid, * FROM leads WHERE id=?', (i,))
    return r[0] if r else None


def run(db, snapshot: Path, apply: bool = False, backup_path: Path = BACKUP, batches=BATCHES) -> dict:
    """-> summary {'backup', 'restored', 'merged', 'noted', 'unmerged', 'kept_merges', 'rescored', 'examples': {...}, 'details': [...]}.
    details carry lead ids and rules; names are looked up by the caller for the terminal only."""
    s = {'backup': 'dry run: not written', 'restored': 0, 'merged_properly': 0, 'noted_after_restore': 0, 'restore_only': 0,
         'unmerged': 0, 'kept_merges': 0, 'notes_added': 0, 'rescored': 0, 'details': []}
    if apply:
        s['backup'] = backup(db, backup_path)
        merge.ensure_tables(db)
    regs, pw_base = merge.own_registers(db), merge.place_words(db)
    touched: set[str] = set()
    noted: list[tuple] = []                                   # (a, b, rule, key)

    # 2. undo the cleanup exclusions, then re-evaluate the pairs
    cands = cleanup_candidates(db, snapshot, batches)
    s['restored'] = len(cands)
    for c in cands:
        if apply:
            db.execute('UPDATE leads SET excluded=NULL, exclusion_evidence=?, cluster_id=?, updated_at=? WHERE id=?',
                       (c['ref_evidence'], c['ref_cluster'], core.now(), c['id']))
        touched.add(c['id'])
    if apply:
        db.commit()
    for c in cands:
        a, b = _lead(db, c['id']), _lead(db, c['target'])
        if not a or not b:
            continue
        if b.get('excluded') is not None:                       # target itself no longer active: restore only
            s['restore_only'] += 1
            s['details'].append({'step': 'restore', 'id': a['id'], 'other': b['id'], 'result': 'restore_only'})
            continue
        kind, why = classify(db, a, b, regs, pw_base)
        rule, key = _rule(a, b)
        if kind == 'doubtful':
            s['noted_after_restore'] += 1
            noted.append((a['id'], b['id'], rule, key))
            s['details'].append({'step': 'restore', 'id': a['id'], 'other': b['id'], 'result': 'doubtful', 'rule': rule, 'why': why})
            continue
        s['merged_properly'] += 1
        s['details'].append({'step': 'restore', 'id': a['id'], 'other': b['id'], 'result': 'merge', 'rule': rule})
        if apply:
            la, lb = a, b
            surv = max((la, lb), key=lambda l: merge._rank(db, l, l['rid']))
            lose = lb if surv is la else la
            merge.apply_merge(db, {'loser': lose['id'], 'survivor': surv['id'], 'rule': rule, 'key': key or 'restore after cleanup',
                                   'evidence': 'repair 20261210'})
            touched |= {la['id'], lb['id']}

    # 3. re-evaluate the final cross-batch merges
    for m in final_pass_merges(db):
        lo, su = _lead(db, m['loser']), _lead(db, m['survivor'])
        why = None if m['rule'] == 'register' else merge.doubtful_pair(db, lo, su, regs, pw_base)
        if not why:
            s['kept_merges'] += 1
            continue
        s['unmerged'] += 1
        s['details'].append({'step': 'unmerge', 'id': lo['id'], 'other': su['id'], 'result': 'unmerged', 'rule': m['rule'], 'why': why})
        noted.append((lo['id'], su['id'], m['rule'], m['key']))
        if apply:
            merge.unmerge(db, lo['id'], 'doubtful merge (repair 20261210)')
            touched |= {lo['id'], su['id']}

    s['notes_added'] = len(noted)
    if apply:
        for a, b, rule, key in noted:
            merge.record_possible(db, a, b, rule, key, commit=False)
        db.commit()
        s['rescored'] = merge.rescore(db, touched | {i for a, b, *_ in noted for i in (a, b)})
        merge._log(db, [f'repair_20261210: restored={s["restored"]} merged={s["merged_properly"]} unmerged={s["unmerged"]} '
                        f'notes={s["notes_added"]} rescored={s["rescored"]}'])
    return s


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog='python -m lead_scraper.repair_20261210')
    ap.add_argument('--snapshot', required=True, help='rehearsal-end sqlite snapshot (reference for the restored exclusions)')
    ap.add_argument('--apply', action='store_true', help='write (default: dry run on a read-only connection)')
    a = ap.parse_args(argv)
    if a.apply:
        db = core.connect()
    else:
        db = sqlite3.connect(f'file:{core.DB_PATH}?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
    s = run(db, Path(a.snapshot), apply=a.apply)
    names = {r['id']: r['name'] for r in db.execute('SELECT id, name FROM leads')}
    print(json.dumps({k: v for k, v in s.items() if k != 'details'}, ensure_ascii=False, indent=1))
    for d in s['details']:                                    # terminal only: names for review
        print(f"{d['step']:8} {d['result']:12} {d['id'][:8]} <-> {d['other'][:8]} {d.get('rule', '')} {d.get('why', '')} | "
              f"{names.get(d['id'])} <-> {names.get(d['other'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
