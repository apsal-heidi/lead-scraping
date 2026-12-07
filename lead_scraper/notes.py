"""Call notes (Gesprächsnotizen), PLAN 2.5.

Built by code from fixed German phrases per point type, filled with the lead's values. Only
`found`, direct, current evidence (never indirect or rejected facts). At most 5 points; the "Fragen"
line from the research gaps is the last one and counts within the 5.

Historical facts (page older than 5 years) of the metering and billing KPIs appear only when the KPI
has no current fact, marked "Historisch (source), bitte prüfen" so sales verifies them on the call.
"""
from __future__ import annotations

import re

from datetime import date

from .core import norm
from .score import (ROLE_LABEL, TYPE_LABEL, analyse, context_source, fact_date, fmt_month, is_in_house,
                    source_label, units_text)

MAX_POINTS = 5
BULLET = '• '

# Fixed phrases per point type. Placeholders are filled with the lead's own values only.
PHRASES = {
    'meter_in_person': 'Zähler werden vor Ort abgelesen{group} ({src}): Fernablesepflicht {since} 01.01.2027, '
                       'Mieter dürfen Heizkosten um 3 % kürzen',
    'meter_remote': 'Zähler bereits fernablesbar{group} ({src})',
    'meter_retrofit': 'Umrüstung auf Funkzähler geplant{group} ({src})',
    'contract_end_provider': 'Vertrag mit {provider} endet {when} ({src})',
    'contract_end': 'Messdienstvertrag endet {when} ({src})',
    'contract_switch': 'Wechsel des Messdienstes angekündigt ({src})',
    'contract_tender': 'Ausschreibung des Messdienstes ({src})',
    'tenant_themes': '{m} von {n} Google-Bewertungen: {themes} ({src})',
    'tenant_count': '{m} von {n} Google-Bewertungen betreffen Ablesung oder Abrechnung ({src})',
    'billing_external_provider': 'Abrechnung durch {provider} ({src})',
    'billing_external': 'Abrechnung durch externen Dienstleister ({src})',
    'billing_in_house': 'Heizkostenabrechnung in Eigenregie ({src})',
    'billing_in_house_utility': 'Betriebskostenabrechnung in Eigenregie ({src})',
    'billing_mixed': 'Abrechnung teils intern, teils extern ({src})',
    'erp': 'Verwaltungssoftware: {erp} ({src})',
    'provider': 'Messdienst: {provider} ({src})',
    'provider_in_house': 'Messdienst in Eigenregie ({src})',
    'portfolio': '{units} Wohnungen ({src})',
    'portfolio_key': '{units} Wohnungen ({src}): Key Account',
    'vdiv': 'VDIV-Mitglied ({src}): Heidi ist Kooperationspartner',
    'owner_is_manager': 'Inhaber ist zugleich Verwalter ({src})',
    'type_contact': '{person} ({role}) zuständig für {type}{resp} ({src})',
    'questions': 'Fragen: {gaps}',
    'vc_owner': 'Gehört zu {owner}{since} ({src}): Ausschreibung wahrscheinlich',
    'group_owner': 'Teil der {owner} ({src})',
    'event': '{event}{when} ({src})',
    'digital_tool': 'Digital: {term} ({src})',
    'digital_wording': 'Digital-affin: „{term}“ ({src})',
    'cities': 'Aktiv in {n} Städten: {cities}',
    'broker_sister': 'Makler; Schwesterfirma {name} ({src})',
    'broker_arm': 'Makler mit eigener Verwaltung ({src})',
    'broker_only': 'Makler, keine eigene Verwaltung gefunden',
    'sister_of_broker': 'Schwesterfirma des Maklers {name} ({src})',
    'historical': 'Historisch ({src}), bitte prüfen: {text}',
    'stale_static': 'Seite über 5 Jahre nicht geändert ({src}), bitte prüfen: {kpis}',
}

# Short phrases for historical facts (PLAN 2.5): past tense where the setup may have changed since.
HIST_TEXT = {
    (5, 'not_remote_readable'): 'Zähler wurden vor Ort abgelesen',
    (5, 'retrofit_planned'): 'Umrüstung auf Funkzähler war geplant',
    (5, 'remote_readable'): 'Zähler waren fernablesbar',
    (7, 'switch_intent'): 'Wechsel des Messdienstes war angekündigt',
    (7, 'tender'): 'Ausschreibung des Messdienstes',
    (8, 'external_provider'): 'Abrechnung durch externen Dienstleister',
    (8, 'mixed'): 'Abrechnung teils intern, teils extern',
    (8, 'in_house'): 'Abrechnung in Eigenregie',
}
HIST_KPIS = (5, 7, 8, 6, 11)            # priority order; one point per KPI at most

# Review themes (KPI 9) are labels from a fixed list; unknown labels are dropped, never echoed.
KPI_SHORT_DE = {1: 'Wohnungen', 2: 'Segment', 5: 'Ablesung', 6: 'Messdienst', 7: 'Vertrag', 8: 'Abrechnung',
                10: 'Verband', 11: 'Software', 12: 'Digital', 13: 'Standorte', 14: 'Eigentümer', 15: 'Rechtliches'}
STALE_MARK = 'older than 5 years): verify'

EVENT_DE = {'takeover': 'Übernahme', 'merger': 'Fusion', 'shareholder_change': 'Gesellschafterwechsel',
            'new_managing_director': 'Neuer Geschäftsführer', 'renaming': 'Umfirmierung',
            'seat_change': 'Sitzverlegung', 'other': 'Rechtliche Änderung'}

THEME_DE = {'late_bill': 'verspätete Heizkostenabrechnung', 'estimated_reading': 'geschätzte Ablesung',
            'back_payment': 'hohe Nachzahlung', 'wrong_bill': 'fehlerhafte Abrechnung',
            'missed_appointment': 'verpasster Ablesetermin'}


def _p(kind: str, **kw) -> str:
    return PHRASES[kind].format(**kw)


def _best(facts, order):
    facts = sorted(facts, key=lambda f: fact_date(f), reverse=True)
    for want in order:
        for f in facts:
            if want(f):
                return f
    return None


def _hist_text(kpi: int, v: dict) -> str:
    if kpi == 5:
        return HIST_TEXT.get((5, v.get('setup')), '')
    if kpi == 7:
        if v.get('signal') == 'end_date' and v.get('date'):
            prov = norm(v.get('provider'))
            return f'Messdienstvertrag{" mit " + prov if prov else ""} bis {fmt_month(v.get("date"))}'
        return HIST_TEXT.get((7, v.get('signal')), '')
    if kpi == 8:
        prov = norm(v.get('provider'))
        if v.get('billing') == 'external_provider' and prov:
            return f'Abrechnung durch {prov}'
        return HIST_TEXT.get((8, v.get('billing')), '')
    if kpi == 6:
        prov = norm(v.get('provider'))
        return f'Messdienst: {prov}' if prov and not is_in_house(prov) else ('Messdienst in Eigenregie' if prov else '')
    if kpi == 11:
        return f'Verwaltungssoftware: {v["erp"]}' if v.get('erp') else ''
    return ''


def build_notes(an: dict) -> str:
    """Call notes text from an `score.analyse()` result."""
    valid, today = an['valid'], an['today']
    points: list[tuple[int, str]] = []          # (priority, text): lower = more important

    # 1. Meter reading (KPI 5)
    f = _best(valid.get(5, []), [lambda f, s=s: f['v'].get('setup') == s
                                  for s in ('not_remote_readable', 'retrofit_planned', 'remote_readable')])
    if f:
        grp = norm(f['v'].get('building_group'))
        g = f', {grp}' if grp else ''
        setup, src = f['v']['setup'], source_label(f)
        if setup == 'not_remote_readable':
            since = 'seit' if today >= date(2027, 1, 1) else 'ab'
            points.append((1, _p('meter_in_person', group=g, src=src, since=since)))
        elif setup == 'retrofit_planned':
            points.append((1, _p('meter_retrofit', group=g, src=src)))
        else:
            points.append((1, _p('meter_remote', group=g, src=src)))

    # 2. Contract end or switch (KPI 7; expired dates are already removed by analyse())
    contracts = sorted(valid.get(7, []), key=lambda f: (f['_contract'][0], fact_date(f)), reverse=True)
    if contracts:
        f = contracts[0]
        v, src = f['v'], source_label(f)
        if v.get('signal') == 'switch_intent':
            points.append((2, _p('contract_switch', src=src)))
        elif v.get('signal') == 'end_date':
            when = fmt_month(v.get('date'))
            prov = norm(v.get('provider'))
            points.append((2, _p('contract_end_provider', provider=prov, when=when, src=src) if prov
                           else _p('contract_end', when=when, src=src)))
        else:
            points.append((2, _p('contract_tender', src=src)))

    # 3. Billing setup (KPI 8)
    billing_provider = ''
    f = _best(valid.get(8, []), [lambda f, b=b: f['v'].get('billing') == b
                                  for b in ('external_provider', 'mixed', 'in_house')])
    if f:
        b, src = f['v']['billing'], source_label(f)
        if b == 'external_provider':
            billing_provider = norm(f['v'].get('provider'))
            points.append((3, _p('billing_external_provider', provider=billing_provider, src=src)
                           if billing_provider else _p('billing_external', src=src)))
        elif b == 'mixed':
            points.append((3, _p('billing_mixed', src=src)))
        else:
            heat = re.search(r'heiz|wärme|warmwasser', (f.get('quote') or '').lower())
            points.append((3, _p('billing_in_house' if heat else 'billing_in_house_utility', src=src)))

    # 3b. ERP (KPI 8b, part of the billing setup)
    f = an['scored'].get(11)
    if f:
        points.append((3, _p('erp', erp=f['v']['erp'], src=source_label(f))))

    # 4. Tenant metering complaints (KPI 9)
    f = _best(valid.get(9, []), [lambda f: (f['v'].get('metering_reviews') or 0) >= 1])
    if f:
        v = f['v']
        latest = fmt_month(v.get('latest') or f.get('evidence_date'))
        src = f'Google, {latest}' if latest else 'Google'
        themes = [THEME_DE[t] for t in (v.get('themes') or []) if t in THEME_DE]
        m, n = int(v.get('metering_reviews') or 0), int(v.get('reviews_read') or 0)
        points.append((4, _p('tenant_themes', m=m, n=n, themes=', '.join(dict.fromkeys(themes)), src=src)
                       if themes else _p('tenant_count', m=m, n=n, src=src)))

    # 4. Portfolio size (KPI 1, company scope, most recent)
    f = an['portfolio']
    if f:
        kind = 'portfolio_key' if an['units'] >= 1000 else 'portfolio'
        points.append((4, _p(kind, units=units_text(f['v']), src=source_label(f))))

    # 4. Meter provider (KPI 6), when the billing point does not already name it
    f = _best(valid.get(6, []), [lambda f: not is_in_house(f['v'].get('provider')),
                                  lambda f: bool(f['v'].get('provider'))])
    if f:
        prov = norm(f['v'].get('provider'))
        if is_in_house(prov):
            points.append((4, _p('provider_in_house', src=source_label(f))))
        elif prov.lower() != billing_provider.lower():
            points.append((4, _p('provider', provider=prov, src=source_label(f))))

    # 4. VDIV member (KPI 10)
    f = _best(valid.get(10, []), [lambda f: 'VDIV' in str(f['v'].get('association') or '').upper()])
    if f:
        points.append((4, _p('vdiv', src=source_label(f))))

    # 5. Contact specifics (KPI 4; not a Fit KPI, so last), only what the contact columns do not show already
    best = an['best_contact']
    if best and best.get('same_as_owner'):
        points.append((5, _p('owner_is_manager', src=source_label(best))))
    seen = {best['id']} if best else set()
    for t, e in an['access_by_type'].items():
        c = e['_contact']
        if c is None or c['id'] in seen or e['closeness'] < 50:
            continue
        seen.add(c['id'])
        resp = norm(c.get('responsibility'))
        points.append((5, _p('type_contact', person=norm(c['person']),
                             role='Inhaber/GF, zugleich Verwalter' if c.get('same_as_owner')
                             else ROLE_LABEL.get(c.get('role') or '', 'Mitarbeiter'),
                             type=TYPE_LABEL[t], resp=f': {resp}' if resp else '', src=source_label(c))))

    # Historical facts (older than 5 years) for KPIs without a current point; sales verifies them.
    for k, prio in zip(HIST_KPIS, (1.5, 2.5, 3.5, 4.5, 4.5)):
        if valid.get(k):
            continue
        hist = [f for f in an['by_kpi'].get(k, []) if f.get('historical') and f['status'] in ('found', 'not_published')]
        f = max(hist, key=fact_date, default=None)
        text = _hist_text(k, f['v']) if f else ''
        if text:
            points.append((prio, _p('historical', src=source_label(f), text=text)))

    # Context (KPIs 12-15, broker flag; 0 Fit points). Broker and VC/PE owner explain tier C: first.
    cx = an.get('context') or {}
    f = cx.get('owner')
    if f and f['v'].get('ownership') == 'vc_pe_owned':
        since = fmt_month(f['v'].get('since') or f['v'].get('date'))
        points.append((0.5, _p('vc_owner', owner=f['v']['owner'], since=f' seit {since}' if since else '',
                               src=context_source(f))))
    elif f:
        points.append((4.6, _p('group_owner', owner=f['v']['owner'], src=context_source(f))))
    link = cx.get('broker_link') or {}
    if cx.get('broker'):
        rel = cx.get('broker_relation')
        if rel == 'broker_sister_pm' and link.get('sister'):
            sis = link['sister']
            src = 'Lead, ' + ('Website' if sis.get('source') == 'own_site' else sis.get('evidence') or 'Abgleich')
            points.append((0.6, _p('broker_sister', name=sis['name'], src=src)))
        elif rel == 'broker_pm_arm':
            points.append((0.6, _p('broker_arm', src=(link.get('pm_arm') or {}).get('kind') == 'segment'
                                   and 'Website' or 'Ansprechpartner')))
        else:
            points.append((0.6, _p('broker_only')))
    elif link.get('broker_of'):
        b = link['broker_of']
        points.append((4.6, _p('sister_of_broker', name=b['name'],
                               src='Website' if b.get('url') else b.get('evidence') or 'Abgleich')))
    for f in (cx.get('events') or [])[:1]:
        when = fmt_month(f['v'].get('date'))
        points.append((4.6, _p('event', event=EVENT_DE.get(f['v'].get('event'), 'Rechtliche Änderung'),
                               when=f' {when}' if when else '', src=context_source(f))))
    if len(cx.get('cities') or []) >= 2:
        points.append((4.7, _p('cities', n=len(cx['cities']), cities=', '.join(cx['cities']))))
    f = cx.get('digital')
    if f:
        kind = 'digital_tool' if f['v'].get('kind') in ('tool', 'process') else 'digital_wording'
        points.append((4.8, _p(kind, term=f['v'].get('term') or '', src=context_source(f))))

    # Facts from static pages not changed for over 5 years: still scored, sales verifies (7 Dec 2026)
    stale: dict[str, list[int]] = {}
    for k, fs in valid.items():
        for f in fs:
            if STALE_MARK in (f.get('reason') or '') and k in KPI_SHORT_DE:
                stale.setdefault(source_label(f), []).append(k)
    for src, ks in sorted(stale.items(), key=lambda kv: min(kv[1], key=lambda k: (k not in (5, 7, 8, 2, 1), k))):
        ks = sorted(set(ks), key=lambda k: (k not in (5, 7, 8, 2, 1), k))
        prio = 1.6 if set(ks) & {5, 7, 8, 1, 2} else 4.9
        points.append((prio, _p('stale_static', src=src, kpis=', '.join(KPI_SHORT_DE[k] for k in ks))))

    room = MAX_POINTS - (1 if an['gaps'] else 0)
    points.sort(key=lambda p: p[0])                      # stable: keeps the order built above
    lines = [BULLET + text for _, text in points[:room]]
    if an['gaps']:
        lines.append(BULLET + _p('questions', gaps=', '.join(an['gaps'])))
    return '\n'.join(lines)


def call_notes(db, lead_id: str, today: date | None = None, store: bool = True) -> str:
    """Build the call notes for one lead and store them in scores.call_notes."""
    text = build_notes(analyse(db, lead_id, today))
    if store:
        cur = db.execute('UPDATE scores SET call_notes = ? WHERE lead_id = ?', (text, lead_id))
        if cur.rowcount == 0:
            db.execute('INSERT INTO scores(lead_id, call_notes) VALUES(?, ?)', (lead_id, text))
        db.commit()
    return text
