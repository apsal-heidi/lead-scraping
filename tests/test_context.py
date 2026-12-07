"""Code-only context KPIs 12-14 (PLAN 5.1 step 6c)."""
import json

import pytest

from lead_scraper import context, core


def page(pid, kind, url, *blocks):
    return {'id': pid, 'kind': kind, 'url': url, 'page_date': None,
            'blocks_json': json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(blocks)])}


LEAD = {'id': 'L1', 'name': 'Muster Hausverwaltung GmbH', 'city': 'Köln'}


def test_digital_tools_processes_wording_and_skips():
    pages = [page('p1', 'home', 'https://m.de/', 'Unser Kundenportal mit casavi für Eigentümer.',
                  'Wir setzen auf Digitalisierung und Innovation.', 'Die Berechnung erfolgt jährlich.'),
             page('p2', 'about', 'https://m.de/datenschutz', 'Digitale Cookies und Innovation.'),
             page('p3', 'services', 'https://m.de/weg', 'Hybride Eigentümerversammlung möglich.')]
    f = context.digital_facts(LEAD, pages)
    kinds = [x['value']['kind'] for x in f]
    terms = {x['value']['term'].lower() for x in f}
    assert kinds[:3] == ['tool', 'tool', 'process'] and 'wording' in kinds
    assert 'hybride eigentümerversammlung' in terms
    assert not any('rechnung' in t for t in terms)                       # "Berechnung" is no e-invoice
    assert all(x['page_id'] != 'p2' for x in f)                          # privacy page skipped


def test_offices_outside_home_city_only():
    pages = [page('p1', 'impressum', 'https://m.de/impressum',
                  'Muster GmbH · Ringstr. 1 · 50667 Köln · Tel. 0221 1',
                  'Büro Bonn · Markt 2 · 53111 Bonn · Tel. 0228 2',
                  'Amtsgericht Düsseldorf, Registergericht 40213 Düsseldorf',
                  'Versicherer: Hiscox, 80636 München, Niederlassung für Deutschland'),
             page('p2', 'other', 'https://m.de/standorte', 'Niederlassung · 40210 Düsseldorf'),
             page('p3', 'other', 'https://m.de/objekte', 'Büro: 41061 Mönchengladbach, Baujahr 1970'),
             page('p4', 'kontakt', 'https://m.de/kontakt', 'Büro Porz · 51143 Köln-Porz · Telefon 1')]
    cities = [f['value']['city'] for f in context.office_facts(LEAD, pages)]
    assert cities == ['Bonn', 'Düsseldorf']


@pytest.mark.parametrize('name,text,expect,status', [
    ('Muster HV', 'Ein Unternehmen der Buena Gruppe', ('vc_pe_owned', 'Buena'), 'found'),
    ('Muster HV', 'Die Muster HV ist Teil der Vality Group. Das heißt für Sie', ('group', 'Vality Group'), 'found'),
    ('Muster HV', 'Ein Unternehmen der meravis Immobiliengruppe', ('group', 'meravis Immobiliengruppe'), 'found'),
    ('Wohnungsunternehmen Theo Urbach', 'Herzlich willkommen bei Theo Urbach', None, None),
    ('Friesecke Hausverwaltung', 'Willkommen', ('vc_pe_owned', 'COTINGA Group'), 'found_indirect'),
    ('Friesecke Hausverwaltung', 'Wir sind Teil der COTINGA Group', ('vc_pe_owned', 'COTINGA Group'), 'found'),
    ('Buena Hausverwaltung GmbH', 'Willkommen', ('vc_pe_owned', 'Buena'), 'found'),
])
def test_ownership(name, text, expect, status):
    f = context.ownership_facts({'id': 'L1', 'name': name, 'city': 'Köln'},
                                [page('p1', 'impressum', 'https://m.de/impressum', text)])
    if expect is None:
        assert f == []
    else:
        assert (f[0]['value']['ownership'], f[0]['value']['owner']) == expect and f[0]['status'] == status
        assert f[0]['url']                                                 # always cited


def test_run_lead_replaces_and_forces_tier_c(tmp_path):
    from lead_scraper import score
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id,name,city) VALUES('L1','Muster HV','Köln')")
    p = page('p1', 'impressum', 'https://m.de/impressum', 'Ein Unternehmen der Buena Gruppe · Büro Bonn · 53111 Bonn · Tel 1')
    db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
               (p['id'], 'L1', p['url'], p['kind'], p['blocks_json']))
    db.commit()
    r = context.run_lead(db, 'L1')
    assert r['ownership'] == 'vc_pe_owned' and r['offices'] == ['Bonn']
    context.run_lead(db, 'L1')                                              # idempotent
    assert db.execute("SELECT count(*) FROM facts WHERE pass='context'").fetchone()[0] == 2
    assert score.analyse(db, 'L1')['forced_c'] == 'vc_pe_owned'


def test_digital_apps_and_hybrid_meeting():
    # 7 Dec 2026, M4b: an app named for the management and a 'Hybridversammlung' were missed
    assert context.DIGITAL['tool'].search('Die Immo42 Apps - die mobile Hausverwaltung.')
    assert context.DIGITAL['process'].search('Moderation von Eigentümerversammlungen – auf Wunsch auch als Hybridversammlung')
    assert not context.DIGITAL['tool'].search('Wir sind ein engagiertes Team aus Architekten')
