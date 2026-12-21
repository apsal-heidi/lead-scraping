"""Cheap name classifier for borderline names (PLAN 4.4), run before any paid research step.

Only leads whose name has no management term are sent. One gpt-5.4-mini call labels up to 50 names (nano mislabelled bare names in the pilot):
property_manager | broker | not_property_manager | unclear. Only `broker` and
`not_property_manager` exclude a lead, and only when the name alone makes it clear; "XY Immobilien"
stays `unclear` and is decided by the website check in the Qualify pass (5.1 step 5).

    python -m lead_scraper.classify --batch hamburg [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor

from lead_scraper import core
from lead_scraper.discovery import MGMT_TERM_RX, fold

LABELS = ('property_manager', 'broker', 'not_property_manager', 'unclear')
EXCLUDE = {'not_property_manager': 'not_property_manager_name'}   # broker: flag only (7 Dec 2026)
CHUNK = 50
# A broker label needs a strong broker word in the name itself (21 Dec 2026: not vermittl/verkauf/agent alone); "X Immobilien" alone is never enough.
BROKER_WORDS = re.compile(r'makler|immobilienvermittlung|brokerage|engel\s*&\s*v|von poll|re/?max|century\s?21|dahler|mcmakler|homeday', re.I)
# The word that shows another business must be in the name and must not be a real-estate,
# developer or generic word (those stay unclear and go to the website check).
# "Haus" counts only on its own or as Haus-/Hausverwaltung/Hausverwalter(-en), not inside Rathaus, Autohaus, ... (10 Dec 2026).
NOT_EVIDENCE = re.compile(r'(?<![a-zäöüß])haus(?:verwalt(?:ung|er)(?:en)?)?(?![a-zäöüß])|'
                          r'immobil|immo\b|wohn|grund|verwalt|real|estate|property|objekt|miet|'
                          r'bauträger|bautraeger|projekt|entwicklung|development|holding|group|gruppe|invest|'
                          r'gmbh|\bug\b|\bkg\b|\bag\b|\bmbh\b|service|hamburg|gesellschaft', re.I)
RE_NAME = re.compile(r'immobil|wohnungs|grundstück|grundstueck|verwalt|liegenschaft|real estate|property', re.I)
MODEL = core.EXTRACT_MODEL     # nano ignored "when in doubt: unclear" in the first test

INSTRUCTIONS = """You label German company names from a map listing (category from the map data).
Labels:
- property_manager: name says it manages flats/buildings (Verwaltung, Hausverwaltung, Wohnungsbau,
  Genossenschaft, Bewirtschaftung, Property Management) or is a housing company.
- broker: name clearly says it only sells or lets (Makler, Immobilienvermittlung,
  a brokerage franchise such as Engel & Völkers, von Poll, RE/MAX, Century 21, Dahler, McMakler, Homeday).
- not_property_manager: clearly not a real-estate company at all (fashion, shop, restaurant, lawyer,
  architect, bank, insurance, software, construction trade, photographer, ...).
- unclear: anything else, including plain "X Immobilien", "X Real Estate", personal names, holdings.
- unclear: also developers/builders (Bauträger, Projektentwicklung), holdings, groups, investors:
  they may manage what they built or own.
word: for broker / not_property_manager, the word copied from the name that shows the business
(e.g. Makler, Bauunternehmen, Boutique, Kanzlei, Praxis, Hotel). Never a person, place, street or
company name, never GmbH. If no such word is in the name, the label is unclear. Otherwise word = "".
When in doubt use unclear. A wrong exclusion costs a customer; unclear costs one website check."""

SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['labels'],
    'properties': {'labels': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['i', 'label', 'word'],
        'properties': {'i': {'type': 'integer'}, 'label': {'type': 'string', 'enum': list(LABELS)},
                       'word': {'type': 'string'}}}}},
}


def candidates(db, batch: str, limit: int | None = None) -> list[dict]:
    """Kept leads with no management term in the name and no classifier label yet."""
    out = []
    for r in core.rows(db, "SELECT id, name, category, website, raw_json FROM leads WHERE batch=? "
                           "AND excluded IS NULL AND name_label IS NULL ORDER BY id", (batch,)):
        if MGMT_TERM_RX.search(fold(r['name'])):
            continue
        out.append(r)
    return out[:limit] if limit else out


def _alternates(raw: str | None) -> list[str]:
    try:
        return list((json.loads(raw or '{}').get('taxonomy') or {}).get('alternates') or [])
    except ValueError:
        return []


def label_chunk(client, db, chunk: list[dict]) -> dict[str, str]:
    lines = [f"{i}\t{r['name']}\t{r['category'] or ''}{(' / ' + ', '.join(_alternates(r['raw_json']))) if _alternates(r['raw_json']) else ''}"
             f"\t{core.domain(r['website'])}" for i, r in enumerate(chunk)]
    resp = core.create_response(
        client, model=MODEL, instructions=INSTRUCTIONS,
        input='i\tname\tcategory\twebsite domain\n' + '\n'.join(lines),
        text={'format': {'type': 'json_schema', 'name': 'name_labels', 'strict': True, 'schema': SCHEMA}},
        store=False)
    core.log_usage(db, 'classify_names', None, MODEL, resp.usage)
    got = {x['i']: (x['label'], (x.get('word') or '').strip()) for x in json.loads(resp.output_text)['labels']}
    out = {}
    for i, r in enumerate(chunk):
        lab, word = got.get(i, ('unclear', ''))
        name = r['name'] or ''
        if lab == 'broker' and not BROKER_WORDS.search(name):
            lab = 'unclear'
        if lab == 'not_property_manager' and (len(word) < 4 or word.lower() not in name.lower()
                                              or NOT_EVIDENCE.search(word) or RE_NAME.search(name)):
            lab = 'unclear'
        out[r['id']] = lab
    return out


def apply(db, labels: dict[str, str]) -> None:
    for lid, lab in labels.items():
        excl = EXCLUDE.get(lab)
        db.execute('UPDATE leads SET name_label=?, excluded=COALESCE(excluded, ?), '
                   'exclusion_evidence=CASE WHEN ? IS NOT NULL AND excluded IS NULL THEN ? ELSE exclusion_evidence END, '
                   'updated_at=? WHERE id=?',
                   (lab, excl, excl, f'name classifier: {lab}' if excl else None, core.now(), lid))
        if lab == 'broker':                  # kept and flagged; an old broker exclusion is lifted
            db.execute("UPDATE leads SET broker=COALESCE(broker, 'name_classifier'), "
                       "broker_state=CASE WHEN broker_state IS NULL THEN 'suspect' ELSE broker_state END, "
                       "excluded=CASE WHEN excluded='broker_name' THEN NULL ELSE excluded END, "
                       "exclusion_evidence=CASE WHEN excluded='broker_name' THEN NULL ELSE exclusion_evidence END "
                       "WHERE id=?", (lid,))
    db.commit()


def run(db, batch: str, limit: int | None = None, dry_run: bool = False, workers: int = 4) -> dict:
    todo = candidates(db, batch, limit)
    chunks = [todo[i:i + CHUNK] for i in range(0, len(todo), CHUNK)]
    if dry_run:
        return {'candidates': len(todo), 'calls': len(chunks)}
    client = core.openai_client()
    labels: dict[str, str] = {}
    with ThreadPoolExecutor(workers) as ex:
        for res in ex.map(lambda c: label_chunk(client, core.connect(), c), chunks):
            labels.update(res)
            apply(db, res)
    counts: dict[str, int] = {}
    for v in labels.values():
        counts[v] = counts.get(v, 0) + 1
    return {'candidates': len(todo), 'calls': len(chunks), 'labels': counts}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='lead_scraper.classify')
    p.add_argument('--batch', required=True, help='city batch (no default)')
    p.add_argument('--limit', type=int)
    p.add_argument('--dry-run', action='store_true')
    a = p.parse_args(argv)
    print(json.dumps(run(core.connect(), a.batch, a.limit, a.dry_run), indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
