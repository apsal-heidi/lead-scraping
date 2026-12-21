"""Offline tests for lead_scraper.extract with faked model responses (no network)."""
import json
from datetime import date
from types import SimpleNamespace

import pytest

from lead_scraper import core, extract
from lead_scraper.prompts import OUTPUT_SCHEMA

TODAY = date(2026, 12, 2)


class FakeClient:
    def __init__(self, outputs):
        self.outputs = outputs if isinstance(outputs, list) else [outputs]
        self.calls = []
        self.responses = self

    def create(self, **body):
        self.calls.append(body)
        out = self.outputs[min(len(self.calls), len(self.outputs)) - 1]
        return SimpleNamespace(output_text=json.dumps(out), status='completed', incomplete_details=None,
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=200))


@pytest.fixture
def db(tmp_path):
    d = core.connect(tmp_path / 't.sqlite')
    yield d
    d.close()


def add_lead(db, lid='L1', main_phone='040 123456-0', caretaker=None):
    db.execute('INSERT INTO leads(id,name,website,main_phone,city,caretaker_check) VALUES(?,?,?,?,?,?)',
               (lid, 'Muster Hausverwaltung GmbH', 'https://muster.de', main_phone, 'Hamburg', caretaker))


def add_page(db, lid, kind, url, blocks, page_date=None):
    pid = core.ident(lid, url)
    db.execute('INSERT INTO pages(id,lead_id,url,kind,page_date,blocks_json) VALUES(?,?,?,?,?,?)',
               (pid, lid, url, kind, page_date,
                json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(blocks)], ensure_ascii=False)))
    return pid


def seed(db, lid='L1'):
    add_lead(db, lid)
    add_page(db, lid, 'home', 'https://muster.de/', ['Willkommen bei Muster.'])
    add_page(db, lid, 'services', 'https://muster.de/leistungen',
             ['Wir verwalten ca. 1.200 Wohneinheiten in Hamburg.',
              'Die Heizkostenabrechnung erfolgt durch Techem.',
              'WEG-Verwaltung und Mietverwaltung aus einer Hand.',
              'Wir sind Mitglied im VDIV Hamburg.'])
    add_page(db, lid, 'impressum', 'https://muster.de/impressum',
             ['Muster Hausverwaltung GmbH, Hauptstr. 1, 20095 Hamburg', 'Telefon: 040 123456-0',
              'Geschäftsführer: Max Muster'])
    add_page(db, lid, 'tenant', 'https://muster.de/mieter', ['Der Ableser kommt am 10.03.2026. Bitte ermöglichen Sie den Zutritt.'],
             page_date='2026-02-01')
    add_page(db, lid, 'search', 'https://google.example/q', ['Snippet: Muster verwaltet 9.999 Wohnungen'])
    db.commit()


def ref_of(prep, kind):
    return next(r for r, p in prep.ctx.pages.items() if p.kind == kind)


def fact(kpi, ref, quote, **kw):
    base = dict(kpi=kpi, ref=ref, quote=quote, number=None, qualifier=None, unit_type=None, scope=None,
                geography=None, segment=None, setup=None, building_group=None, provider=None, signal=None,
                date=None, billing=None, association=None)
    base.update(kw)
    return base


def model_output(prep, website=None):
    s, i, t = ref_of(prep, 'services'), ref_of(prep, 'impressum'), ref_of(prep, 'tenant')
    return {
        'facts': [
            fact(1, f'{s}:b0', 'ca. 1.200 Wohneinheiten', number=1200, qualifier='approx', scope='company'),
            fact(8, f'{s}:b1', 'Heizkostenabrechnung erfolgt durch Techem', billing='external_provider', provider='Techem'),
            fact(2, f'{s}:b2', 'WEG-Verwaltung und Mietverwaltung', segment='WEG'),
            fact(10, f'{s}:b3', 'Mitglied im VDIV Hamburg', association='VDIV'),
            fact(5, f'{t}:b0', 'Der Ableser kommt am 10.03.2026', setup='not_remote_readable'),
            fact(1, f'{s}:b0', 'ca. 1.500 Wohneinheiten', number=1500, qualifier='approx', scope='company'),  # invented
            fact(1, f'{s}:b0', 'ca. 1.200 Wohneinheiten', number=1500, qualifier='approx', scope='company'),  # wrong number
        ],
        'contacts': [dict(person='Max Muster', role='CEO_owner', role_text='Geschäftsführer', mgmt_type=None,
                          responsibility=None, phone='040 123456-0', phone_type='other', email=None,
                          owner_is_manager=False, ref=f'{i}:b2', quote='Geschäftsführer: Max Muster')],
        'website_check': website or dict(services='residential_management', ref=None, quote=None, caretaker_firm=False,
                                         caretaker_role=None, caretaker_ref=None, caretaker_quote=None),
    }


def test_schema_is_strict():
    def walk(s):
        if s.get('type') == 'object':
            assert s['additionalProperties'] is False and set(s['required']) == set(s['properties'])
            for v in s['properties'].values():
                walk(v)
        if s.get('type') == 'array':
            walk(s['items'])
    walk(OUTPUT_SCHEMA)


def test_input_numbering_priority_and_no_snippets(db):
    seed(db)
    prep = extract.prepare(db, 'L1', today=TODAY)
    kinds = [p.kind for p in prep.ctx.pages.values()]
    assert kinds == ['impressum', 'services', 'tenant', 'home', 'search']  # priority order; fetched search-result pages are evidence too
    assert '[p1:b2] Geschäftsführer: Max Muster' in prep.input_text
    assert '9.999' in prep.input_text                                        # search page text is sent
    body = extract.request_body(prep)
    assert body['text']['format']['strict'] is True and body['model'] == core.QUALIFY_MODEL


def test_budget_truncates_low_priority_pages(db):
    add_lead(db)
    add_page(db, 'L1', 'other', 'https://muster.de/blog', ['Blogtext ' * 200] * 100)
    add_page(db, 'L1', 'impressum', 'https://muster.de/impressum', ['Geschäftsführer: Max Muster'])
    db.commit()
    prep = extract.prepare(db, 'L1', today=TODAY)
    text, _ = extract.build_input(prep.lead, extract.load_pages(db, 'L1'), token_budget=3000)
    assert 'Geschäftsführer: Max Muster' in text and '[... gekürzt]' in text
    assert len(text) < 3000 * extract.CHARS_PER_TOKEN


def test_extract_lead_writes_facts_contacts_and_status(db):
    seed(db)
    prep = extract.prepare(db, 'L1', today=TODAY)
    client = FakeClient(model_output(prep))
    res = extract.extract_lead(db, 'L1', client=client, today=TODAY)
    facts = core.rows(db, 'SELECT * FROM facts WHERE lead_id=?', ('L1',))
    found = {(f['kpi'], f['status']) for f in facts}
    assert {(1, 'found'), (8, 'found'), (2, 'found'), (10, 'found'), (5, 'found')} <= found
    rej = [f for f in facts if f['status'] == 'rejected']
    assert any(f['kpi'] == 1 and f['reason'] == 'number not in quote' for f in rej)
    assert any(f['kpi'] == 1 and f['reason'] == 'quote not found in block' for f in rej)
    assert any(f['kpi'] == 3 and f['reason'] == 'phone not in the same quote as the name' for f in rej)
    c = core.rows(db, 'SELECT * FROM contacts WHERE lead_id=?', ('L1',))
    assert len(c) == 1 and c[0]['role'] == 'CEO_owner' and c[0]['phone'] is None
    assert c[0]['id'].startswith('qualify:')
    lead = core.rows(db, 'SELECT * FROM leads WHERE id=?', ('L1',))[0]
    assert lead['research_status'] == 'qualify_done' and lead['excluded'] is None
    u = core.rows(db, 'SELECT * FROM usage')
    assert u[0]['input_tokens'] == 1000 and u[0]['step'] == 'extract_qualify'
    assert res['facts_found'] == 5


def test_idempotent_rerun(db):
    seed(db)
    prep = extract.prepare(db, 'L1', today=TODAY)
    out = model_output(prep)
    for _ in range(2):
        extract.extract_lead(db, 'L1', client=FakeClient(out), today=TODAY)
    n1 = db.execute('SELECT count(*) FROM facts').fetchone()[0]
    nc = db.execute('SELECT count(*) FROM contacts').fetchone()[0]
    extract.extract_lead(db, 'L1', client=FakeClient(out), today=TODAY)
    assert db.execute('SELECT count(*) FROM facts').fetchone()[0] == n1
    assert db.execute('SELECT count(*) FROM contacts').fetchone()[0] == nc == 1
    # a deep pass keeps the qualify facts and does not downgrade the status later
    extract.extract_lead(db, 'L1', pass_='deep', client=FakeClient({'facts': [], 'contacts': [],
                                                                       'website_check': out['website_check']}), today=TODAY)
    assert db.execute("SELECT count(*) FROM facts WHERE pass='qualify'").fetchone()[0] == n1
    extract.extract_lead(db, 'L1', client=FakeClient(out), today=TODAY)
    assert db.execute("SELECT research_status FROM leads").fetchone()[0] == 'deep_done'


def test_exclusion_set_and_cleared(db):
    seed(db)
    add_page(db, 'L1', 'about', 'https://muster.de/ueber', ['Wir verwalten ausschließlich Gewerbeimmobilien und Büroflächen.'])
    db.commit()
    prep = extract.prepare(db, 'L1', today=TODAY)
    a = ref_of(prep, 'about')
    out = {'facts': [], 'contacts': [], 'website_check': dict(
        services='commercial_only', ref=f'{a}:b0', quote='ausschließlich Gewerbeimmobilien und Büroflächen',
        caretaker_firm=False, caretaker_role=None, caretaker_ref=None, caretaker_quote=None)}
    extract.extract_lead(db, 'L1', client=FakeClient(out), today=TODAY)
    lead = core.rows(db, 'SELECT * FROM leads')[0]
    assert lead['excluded'] == 'commercial_only'
    assert 'Gewerbeimmobilien' in lead['exclusion_evidence'] and 'muster.de/ueber' in lead['exclusion_evidence']
    # re-run where the model finds WEG management: the website exclusion is lifted
    extract.extract_lead(db, 'L1', client=FakeClient(model_output(prep)), today=TODAY)
    assert core.rows(db, 'SELECT excluded FROM leads')[0]['excluded'] is None


def test_caretaker_flag(db):
    add_lead(db, caretaker='flag')
    add_page(db, 'L1', 'services', 'https://h.de/l', ['Hausmeisterservice: Wir übernehmen auch die Hausverwaltung kleiner Wohnanlagen.'])
    db.commit()
    out = {'facts': [], 'contacts': [], 'website_check': dict(
        services='residential_management', ref=None, quote=None, caretaker_firm=True, caretaker_role='manages',
        caretaker_ref='p1:b0', caretaker_quote='Wir übernehmen auch die Hausverwaltung kleiner Wohnanlagen')}
    extract.extract_lead(db, 'L1', client=FakeClient(out), today=TODAY)
    assert core.rows(db, 'SELECT caretaker_check FROM leads')[0]['caretaker_check'] == 'manages'


def test_lead_without_pages_marked_done_without_call(db):
    add_lead(db)
    db.commit()
    client = FakeClient({})
    extract.extract_lead(db, 'L1', client=client, today=TODAY)
    assert client.calls == []
    assert core.rows(db, 'SELECT research_status FROM leads')[0]['research_status'] == 'qualify_done'


def test_extract_many_and_errors(db):
    seed(db, 'L1')
    seed(db, 'L2')

    class Flaky(FakeClient):
        def create(self, **body):
            if 'Muster' in body['input'] and len(self.calls) == 0:
                self.calls.append(body)
                raise RuntimeError('boom')
            return super().create(**body)

    prep = extract.prepare(db, 'L1', today=TODAY)
    res = extract.extract_many(db, ['L1', 'L2', 'nope'], workers=1, client=Flaky(model_output(prep)), today=TODAY)
    assert sum('error' in r for r in res) == 2                      # one call failed + unknown lead
    assert sum(r.get('facts_found', 0) == 5 for r in res) == 1


def test_batch_roundtrip(db, tmp_path, monkeypatch):
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'batches')
    seed(db)
    path = extract.build_batch_requests(db, ['L1'])
    req = json.loads(path.read_text().splitlines()[0])
    assert req['url'] == '/v1/responses' and req['custom_id'] == 'L1|qualify'
    assert req['body']['text']['format']['type'] == 'json_schema'
    prep = extract.prepare(db, 'L1', today=TODAY)
    body = {'status': 'completed', 'model': 'm', 'usage': {'input_tokens': 900, 'output_tokens': 100},
            'output': [{'type': 'reasoning'}, {'type': 'message', 'content': [
                {'type': 'output_text', 'text': json.dumps(model_output(prep))}]}]}
    res_path = tmp_path / 'out.jsonl'
    res_path.write_text(json.dumps({'custom_id': 'L1|qualify', 'response': {'status_code': 200, 'body': body},
                                    'error': None}) + '\n')
    res = extract.ingest_batch_results(db, res_path, today=TODAY)
    assert res[0]['facts_found'] == 5
    assert core.rows(db, 'SELECT step FROM usage')[0]['step'] == 'extract_qualify_batch'


def test_select_blocks_keeps_head_and_kpi_sections():
    filler = [f'[p1:b{i}] Unser Sommerfest war ein voller Erfolg mit vielen Gästen und Musik.' * 3 for i in range(60)]
    lines = filler[:]
    lines[40] = '[p1:b40] Ablesung'                               # short heading before the section
    lines[41] = '[p1:b41] Die Ablesekarte der Firma BRUNATA bitte ausgefüllt zurücksenden.'
    lines[42] = '[p1:b42] Sonst müssen wir den Verbrauch schätzen.'
    keep = extract.select_blocks(lines, 2400)
    assert 0 in keep and {40, 41, 42} <= set(keep)               # head + heading + match + section after
    assert keep == sorted(keep) and sum(len(lines[j]) + 1 for j in keep) <= 2400
    assert extract.select_blocks(lines[:3], 10_000) == [0, 1, 2]  # fits: everything, in order


def test_allocate_shares_leftovers_evenly():
    big = lambda u: {'url': u, 'kind': 'search', 'blocks_json': json.dumps([{'id': 'b1', 'text': 'x' * 50_000}])}
    give = extract._allocate([big('https://a.de/1'), big('https://b.de/22')], 40_000)
    assert abs(give[0] - give[1]) <= 1 and sum(give) == 40_000


NO_WEBSITE = dict(services='residential_management', ref=None, quote=None, caretaker_firm=False,
                  caretaker_role=None, caretaker_ref=None, caretaker_quote=None)


def test_deep_subsets_do_not_wipe_each_other(db):
    """Deep pass: topic pages, then search pages (separate calls). The second call used to delete
    every deep fact of the lead, including the topic-page facts of the first call."""
    seed(db)
    db.commit()
    pid = {r['kind']: r['id'] for r in core.rows(db, 'SELECT id, kind FROM pages')}
    p1 = extract.prepare(db, 'L1', [pid['services']], 'deep', TODAY)
    s = ref_of(p1, 'services')
    out1 = {'facts': [fact(1, f'{s}:b0', 'ca. 1.200 Wohneinheiten', number=1200, qualifier='approx', scope='company')],
            'contacts': [], 'website_check': NO_WEBSITE}
    extract.extract_lead(db, 'L1', [pid['services']], 'deep', client=FakeClient(out1), today=TODAY)
    p2 = extract.prepare(db, 'L1', [pid['tenant']], 'deep', TODAY)
    t = ref_of(p2, 'tenant')
    out2 = {'facts': [fact(5, f'{t}:b0', 'Der Ableser kommt am 10.03.2026', setup='not_remote_readable')],
            'contacts': [], 'website_check': NO_WEBSITE}
    extract.extract_lead(db, 'L1', [pid['tenant']], 'deep', client=FakeClient(out2), today=TODAY)
    kpis = {r['kpi'] for r in core.rows(db, "SELECT kpi FROM facts WHERE pass='deep' AND status='found'")}
    assert kpis == {1, 5}
    # re-running the first subset replaces only its own facts
    extract.extract_lead(db, 'L1', [pid['services']], 'deep', client=FakeClient(out1), today=TODAY)
    assert db.execute("SELECT count(*) FROM facts WHERE pass='deep' AND status='found'").fetchone()[0] == 2


def test_page_groups_long_pages_alone(db):
    add_lead(db)
    long_id = add_page(db, 'L1', 'search', 'https://a.de/report.pdf', ['Ablesung ' * 2000])
    short = [add_page(db, 'L1', 'search', f'https://a.de/s{i}', ['kurz']) for i in range(4)]
    db.commit()
    groups = extract.page_groups(db, 'L1', [long_id, *short])
    assert [long_id] in groups
    assert sorted(sum(groups, [])) == sorted([long_id, *short])
    assert all(len(g) <= extract.BUNDLE_PAGES for g in groups)


def test_deep_effort_only_for_deep(db, monkeypatch):
    monkeypatch.setattr(extract, 'DEEP_EFFORT', 'medium')
    seed(db)
    assert extract.request_body(extract.prepare(db, 'L1', None, 'deep', TODAY))['reasoning'] == {'effort': 'medium'}
    assert extract.request_body(extract.prepare(db, 'L1', None, 'qualify', TODAY))['reasoning'] == {'effort': extract.EFFORT}


def test_kpi_regex_catches_remote_reading_wording():
    for t in ('Fünf Wohnanlagen verfügen über fernauslesbare Technik', 'Probleme bei der Fernauslesung',
              'Nicht fernauslesbare Verbrauchsausstattungen', 'Umrüstung auf Funk', 'Betriebs- & Heizkosten'):
        assert extract.KPI_STRONG_RE.search(t), t
    assert not extract.KPI_STRONG_RE.search('Die Funktion des Portals')
    assert extract.kpi_score('Be\u00adtriebs\u00adkosten') >= 3          # soft hyphens ignored


def test_deep_input_lists_known_contacts_except_own_pages(db):
    """Deep calls get the stored contacts so a big team page is not written out again (7 Dec 2026:
    85 contacts filled the output budget). Contacts this call would replace stay off the list."""
    seed(db)
    pid = {r['kind']: r['id'] for r in core.rows(db, 'SELECT id, kind FROM pages')}
    extract.extract_lead(db, 'L1', None, 'qualify', client=FakeClient(model_output(extract.prepare(db, 'L1', None, 'qualify', TODAY))), today=TODAY)
    db.execute("INSERT INTO contacts(id,lead_id,person,role,email,page_id) VALUES('deep:x','L1','Erika Beispiel',"
               "'building_manager','e@muster.de',?)", (pid['tenant'],))
    db.commit()
    text = extract.prepare(db, 'L1', [pid['services']], 'deep', TODAY).input_text
    assert 'Bereits erfasste Kontakte' in text
    assert 'Max Muster | CEO_owner | Tel nein | E-Mail nein' in text
    assert 'Erika Beispiel' in text
    own = extract.prepare(db, 'L1', [pid['tenant']], 'deep', TODAY).input_text
    assert 'Erika Beispiel' not in own and 'Max Muster' in own
    assert 'Bereits erfasste' not in extract.prepare(db, 'L1', None, 'qualify', TODAY).input_text


class OverflowClient(FakeClient):
    """Answers 'incomplete' while a call has more than one page."""
    def create(self, **body):
        self.calls.append(body)
        many = body['input'].count('\n=== p') > 1
        out = {'facts': [], 'contacts': [], 'website_check': NO_WEBSITE}
        return SimpleNamespace(output_text='' if many else json.dumps(out),
                               status='incomplete' if many else 'completed',
                               incomplete_details=SimpleNamespace(reason='max_output_tokens') if many else None,
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=200))


def test_output_limit_splits_deep_call(db):
    seed(db)
    pids = [r['id'] for r in core.rows(db, "SELECT id FROM pages WHERE kind != 'home'")]
    c = OverflowClient([])
    s = extract.extract_lead(db, 'L1', pids, 'deep', client=c, today=TODAY)
    assert s['pages'] == len(pids)
    assert sum(b['input'].count('\n=== p') == 1 for b in c.calls) == len(pids)


def test_output_limit_single_page_retries_with_more_budget(db):
    seed(db)
    pid = core.rows(db, "SELECT id FROM pages WHERE kind='services'")[0]['id']
    calls = []

    class Once(FakeClient):
        def create(self, **body):
            calls.append(body['max_output_tokens'])
            if len(calls) == 1:
                return SimpleNamespace(output_text='', status='incomplete',
                                       incomplete_details=SimpleNamespace(reason='max_output_tokens'),
                                       usage=SimpleNamespace(input_tokens=1, output_tokens=1))
            return super().create(**body)
    extract.extract_lead(db, 'L1', [pid], 'deep', client=Once({'facts': [], 'contacts': [],
                                                              'website_check': NO_WEBSITE}), today=TODAY)
    assert calls == [extract.MAX_OUTPUT_TOKENS, 2 * extract.MAX_OUTPUT_TOKENS]


def test_deep_pass_keeps_only_relevant_contacts(db):
    seed(db)
    pid = core.rows(db, "SELECT id FROM pages WHERE kind='impressum'")[0]['id']
    prep = extract.prepare(db, 'L1', [pid], 'deep', TODAY)
    assert 'Keine Personen mit role staff' in prep.input_text
    i = ref_of(prep, 'impressum')
    c = dict(person='Max Muster', role='CEO_owner', role_text='Geschäftsführer', mgmt_type=None,
             responsibility=None, phone=None, phone_type=None, email=None, owner_is_manager=False,
             ref=f'{i}:b2', quote='Geschäftsführer: Max Muster')
    out = {'facts': [], 'contacts': [c, {**c, 'role': 'staff', 'role_text': None}], 'website_check': NO_WEBSITE}
    s = extract.extract_lead(db, 'L1', [pid], 'deep', client=FakeClient(out), today=TODAY)
    assert s['contacts'] == 1
    assert [r['role'] for r in core.rows(db, "SELECT role FROM contacts WHERE id LIKE 'deep:%'")] == ['CEO_owner']


def test_broker_website_flags_not_excludes(db):
    """Brokers are kept and flagged, always tier C (PLAN 4.3, 7 Dec 2026)."""
    seed(db)
    add_page(db, 'L1', 'about', 'https://muster.de/ueber', ['Wir sind Ihr Makler für Verkauf und Vermietung von Eigentumswohnungen.'])
    db.commit()
    prep = extract.prepare(db, 'L1', today=TODAY)
    a = ref_of(prep, 'about')
    out = {'facts': [], 'contacts': [], 'website_check': dict(
        services='broker_only', ref=f'{a}:b0', quote='Makler für Verkauf und Vermietung', caretaker_firm=False,
        caretaker_role=None, caretaker_ref=None, caretaker_quote=None)}
    extract.extract_lead(db, 'L1', client=FakeClient(out), today=TODAY)
    lead = core.rows(db, 'SELECT * FROM leads')[0]
    assert lead['excluded'] is None and lead['broker'] == 'website'
    assert lead['broker_state'] == 'suspect'                   # candidate only, never proven here (21 Dec 2026)
    ev = json.loads(lead['broker_link'])['flag_evidence']
    assert 'Makler für Verkauf' in ev['quote'] and ev['url'] == 'https://muster.de/ueber'


def _ctx_run(db, kind, url, blocks, facts_for):
    seed(db)
    pid = add_page(db, 'L1', kind, url, blocks)
    db.commit()
    prep = extract.prepare(db, 'L1', [pid], 'deep', TODAY)
    r = next(iter(prep.ctx.pages))
    out = {'facts': facts_for(r), 'contacts': [], 'website_check': NO_WEBSITE}
    s = extract.extract_lead(db, 'L1', [pid], 'deep', client=FakeClient(out), today=TODAY)
    return s['accepted'], s['rejected_items']


def test_context_kpis_own_site(db):
    acc, rej = _ctx_run(db, 'about', 'https://muster.de/ueber', [
        'Ein Unternehmen der Buena Gruppe.', 'Unser Kundenportal für Eigentümer ist rund um die Uhr erreichbar.',
        'Büro Lübeck, Markt 1, 23552 Lübeck'],
        lambda r: [fact(14, f'{r}:b0', 'Ein Unternehmen der Buena Gruppe', owner='Buena Gruppe', ownership='group'),
                   fact(12, f'{r}:b1', 'Unser Kundenportal für Eigentümer', kind='tool'),
                   fact(13, f'{r}:b2', 'Büro Lübeck, Markt 1, 23552 Lübeck', city='Lübeck'),
                   fact(13, f'{r}:b2', 'Büro Lübeck, Markt 1', city='Hamburg')])
    by = {(a['kpi'], a['value'].get('city')): a for a in acc}
    assert by[(14, None)]['value']['ownership'] == 'vc_pe_owned' and by[(14, None)]['value']['owner'] == 'Buena'
    assert by[(12, None)]['value']['kind'] == 'tool' and by[(12, None)]['value']['source_type'] == 'own_site'
    assert (13, 'Lübeck') in by
    assert any(r['kpi'] == 13 for r in rej)                                   # Hamburg not in quote / own city


def test_context_third_party_needs_company_and_place(db):
    acc, rej = _ctx_run(db, 'search', 'https://news.example/artikel', [
        'Die Muster Hausverwaltung GmbH aus Hamburg wurde im März 2025 von der Odevo-Tochter übernommen.'],
        lambda r: [fact(15, f'{r}:b0', 'wurde im März 2025 von der Odevo-Tochter übernommen', event='takeover',
                        date='2025-03', owner='Odevo', publisher='Example News'),
                   fact(14, f'{r}:b0', 'von der Odevo-Tochter übernommen', owner='Odevo')])
    ev = next(a for a in acc if a['kpi'] == 15)
    assert ev['value']['event'] == 'takeover' and ev['value']['date'] == '2025-03'
    assert ev['value']['source_type'] == 'news' and ev['value']['publisher'] == 'Example News'
    assert next(a for a in acc if a['kpi'] == 14)['value']['ownership'] == 'vc_pe_owned'


def test_context_third_party_namesake_rejected(db):
    acc, rej = _ctx_run(db, 'search', 'https://news.example/b', [
        'Die Muster Hausverwaltung aus München wurde 2025 von Buena übernommen.'],
        lambda r: [fact(14, f'{r}:b0', 'wurde 2025 von Buena übernommen', owner='Buena')])
    assert not acc and 'wrong-company' in rej[0]['reason']


def test_legal_event_older_than_5_years_is_historical(db):
    acc, rej = _ctx_run(db, 'about', 'https://muster.de/chronik', ['2015 Umfirmierung zur Muster Hausverwaltung GmbH.'],
                        lambda r: [fact(15, f'{r}:b0', '2015 Umfirmierung zur Muster Hausverwaltung GmbH',
                                        event='renaming', date='2015')])
    assert acc[0]['status'] == 'not_published' and acc[0]['historical'] == 1


def test_old_static_page_keeps_fact_but_flags_verify(db):
    seed(db)
    pid = core.rows(db, "SELECT id FROM pages WHERE kind='services'")[0]['id']
    db.execute("UPDATE pages SET page_date='2017-05-16', page_date_source='cms_static' WHERE id=?", (pid,))
    db.commit()
    prep = extract.prepare(db, 'L1', [pid], 'deep', TODAY)
    s_ = ref_of(prep, 'services')
    out = {'facts': [fact(2, f'{s_}:b2', 'WEG-Verwaltung und Mietverwaltung', segment='WEG')], 'contacts': [],
           'website_check': NO_WEBSITE}
    acc = extract.extract_lead(db, 'L1', [pid], 'deep', client=FakeClient(out), today=TODAY)['accepted']
    f = [a for a in acc if a['type'] == 'fact'][0]
    assert f['status'] == 'found' and not f['historical'] and 'older than 5 years): verify' in f['reason']
    db.execute("UPDATE pages SET page_date_source='printed' WHERE id=?", (pid,))
    db.commit()
    acc = extract.extract_lead(db, 'L1', [pid], 'deep', client=FakeClient(out), today=TODAY)['accepted']
    assert [a for a in acc if a['type'] == 'fact'][0]['historical'] == 1


# ------------------------------------------------------------------ qualify cleanup + relevance (8 Dec 2026)
def _page(pid, kind, texts, url=None):
    return {'id': pid, 'kind': kind, 'url': url or f'https://muster.de/{pid}', 'page_date': None,
            'blocks_json': json.dumps([{'id': f'b{i}', 'text': t} for i, t in enumerate(texts)], ensure_ascii=False)}


FOOTER = 'Muster Hausverwaltung GmbH · Hauptstr. 1 · 20095 Hamburg · Telefon 040 123456-0'


def test_cleanup_drops_banners_menus_legal_and_repeats_keeps_contacts_and_kpis():
    home = _page('h', 'home', ['Zum Inhalt springen', 'Startseite', 'Leistungen', 'Kontakt',
                               'Wir verwenden Cookies. Sie können alle akzeptieren oder die Einstellungen ändern.',
                               'Wir verwalten 1.200 Wohnungen in Hamburg.', 'Folgen Sie uns auf Facebook',
                               '© 2026 Muster Hausverwaltung', FOOTER])
    imp = _page('i', 'impressum', [FOOTER, 'Geschäftsführer: Max Muster',
                                   'Nach Art. 6 Abs. 1 DSGVO verarbeiten wir Ihre IP-Adresse zur Auswertung mit Google Analytics.',
                                   'Vertreten durch Max Muster, Registergericht Hamburg HRB 1234',
                                   'Die Heizkostenabrechnung erstellt Techem.'])
    out = extract.clean_blocks([imp, home])           # impressum has priority, so it keeps the footer
    texts_i = [b['text'] for b in out['i']]
    texts_h = [b['text'] for b in out['h']]
    assert FOOTER in texts_i and FOOTER not in texts_h
    assert 'Geschäftsführer: Max Muster' in texts_i and any('Registergericht' in t for t in texts_i)
    assert any('Techem' in t for t in texts_i)
    assert not any('DSGVO' in t for t in texts_i)
    assert texts_h == ['Wir verwalten 1.200 Wohnungen in Hamburg.']
    assert [b['id'] for b in out['h']] == ['b5']       # ids preserved


def test_relevance_keeps_kpi_sections_and_marks_gaps():
    filler = [f'Allgemeiner Text Nummer {i} über Immobilien und Wetter.' for i in range(40)]
    page = _page('s', 'services', filler[:20] + ['Wir sind Mitglied im VDIV Hamburg.'] + filler[20:])
    lead = {'name': 'M', 'website': 'x', 'main_phone': '1', 'city': 'H'}
    text, ctx = extract.build_input(lead, [page], select=True)
    assert 'VDIV' in text and '[…]' in text and '[p1:b0]' in text
    assert 'Nummer 15' not in text and 'Nummer 39' not in text
    assert 'b20' in text and len(ctx['p1'].blocks) == 41      # ctx keeps every block


def test_contact_pages_sent_whole():
    team = _page('t', 'team', [f'Mitarbeiter {i}' for i in range(30)])
    lead = {'name': 'M', 'website': 'x', 'main_phone': '1', 'city': 'H'}
    text, _ = extract.build_input(lead, [team], select=True)
    assert 'Mitarbeiter 29' in text and '[…]' not in text


def test_quote_from_selected_block_passes_checks(db):
    add_lead(db)
    add_page(db, 'L1', 'home', 'https://muster.de/', ['Startseite', 'Wir verwalten ca. 1.200 Wohneinheiten in Hamburg.'])
    prep = extract.prepare(db, 'L1', select=True)
    assert 'Startseite' not in prep.input_text and 'b1' in prep.input_text
    out = {'facts': [{'kpi': 1, 'ref': 'p1:b1', 'quote': 'Wir verwalten ca. 1.200 Wohneinheiten', 'number': 1200,
                      'qualifier': 'approx', 'unit_type': 'apartments', 'scope': 'company'}], 'contacts': [],
           'website_check': None}
    out['facts'][0] = {k: out['facts'][0].get(k) for k in OUTPUT_SCHEMA['properties']['facts']['items']['properties']} | out['facts'][0]
    summary = extract.apply(db, prep, out)
    assert summary['facts_found'] + summary['facts_indirect'] >= 1 or summary['rejected']


def test_request_body_model_per_pass(monkeypatch):
    monkeypatch.setattr(extract, 'QUALIFY_MODEL', 'gpt-6-luna')
    monkeypatch.setattr(extract, 'EXTRACT_MODEL', 'gpt-5.4-mini')
    q = SimpleNamespace(pass_='qualify', input_text='x')
    d = SimpleNamespace(pass_='deep', input_text='x')
    assert extract.request_body(q)['model'] == 'gpt-6-luna'
    assert extract.request_body(d)['model'] == 'gpt-5.4-mini'
    monkeypatch.setattr(extract, 'NO_REASONING_MODELS', {'gpt-6-luna'})
    assert 'reasoning' not in extract.request_body(q) and 'reasoning' in extract.request_body(d)


def test_select_mode_switch(db, monkeypatch):
    add_lead(db)
    add_page(db, 'L1', 'home', 'https://muster.de/', ['Startseite', 'Wir verwalten 500 Wohnungen.'])
    monkeypatch.setattr(extract, 'QUALIFY_SELECT', False)
    assert 'Startseite' in extract.prepare(db, 'L1').input_text
    monkeypatch.setattr(extract, 'QUALIFY_SELECT', True)
    assert 'Startseite' not in extract.prepare(db, 'L1').input_text
    assert 'Startseite' in extract.prepare(db, 'L1', pass_='deep').input_text


# ------------------------------------------------------------------ sent blocks, deep rounds (8 Dec 2026)
def _qualified_lead(db, monkeypatch):
    monkeypatch.setattr(extract, 'QUALIFY_SELECT', True)
    add_lead(db)
    texts = ['Startseite'] + [f'Allgemeiner Text Nummer {i} über Immobilien und Wetter.' for i in range(30)]
    texts.insert(15, 'Wir sind Mitglied im VDIV Hamburg.')
    texts += ['Unser Kundenportal steht rund um die Uhr zur Verfügung.']
    pid = add_page(db, 'L1', 'services', 'https://muster.de/leistungen', texts)
    return pid


def test_qualify_records_sent_blocks(db, monkeypatch):
    pid = _qualified_lead(db, monkeypatch)
    extract.extract_lead(db, 'L1', client=FakeClient({'facts': [], 'contacts': [], 'website_check': None}), today=TODAY)
    row = core.rows(db, 'SELECT * FROM page_reads WHERE page_id=?', (pid,))[0]
    sent = set(json.loads(row['block_ids']))
    assert row['pass'] == 'qualify' and 'b0' not in sent and 'b15' in sent and 'b25' not in sent


def test_deep_round1_sends_only_unsent_blocks_round2_sends_all(db, monkeypatch):
    pid = _qualified_lead(db, monkeypatch)
    extract.extract_lead(db, 'L1', client=FakeClient({'facts': [], 'contacts': [], 'website_check': None}), today=TODAY)
    sent = set(json.loads(core.rows(db, 'SELECT block_ids FROM page_reads')[0]['block_ids']))
    r1 = extract.prepare(db, 'L1', [pid], 'deep', deep_mode='unsent')
    import re
    ids1 = set(re.findall(r'\[p1:(b\d+)\]', r1.input_text))
    assert not ids1 & sent                                           # nothing sent twice
    r2 = extract.prepare(db, 'L1', [pid], 'deep', deep_mode='full', model='gpt-5.4-mini')
    ids2 = set(re.findall(r'\[p1:(b\d+)\]', r2.input_text))
    assert 'b25' in ids2 and 'b1' in ids2                           # full page (cleaned), not relevance-cut
    assert len(ids2) > len(sent) and r2.model == 'gpt-5.4-mini' and r2.merge
    assert extract.request_body(r2)['model'] == 'gpt-5.4-mini'


def _fact(ref, quote, **kw):
    f = {k: None for k in OUTPUT_SCHEMA['properties']['facts']['items']['properties']}
    f.update(kpi=10, ref=ref, quote=quote, association='VDIV')
    return f | kw


def test_deep_merge_keeps_earlier_facts(db, monkeypatch):
    pid = _qualified_lead(db, monkeypatch)
    out = lambda *fs: {'facts': list(fs), 'contacts': [], 'website_check': None}
    first = out(_fact('p1:b15', 'Mitglied im VDIV Hamburg'))
    c1 = FakeClient(first)
    extract.extract_lead(db, 'L1', [pid], 'deep', client=c1, today=TODAY, deep_mode='unsent', model='gpt-6-luna')
    n1 = core.rows(db, "SELECT count(*) n FROM facts WHERE pass='deep' AND status IN ('found','found_indirect')")[0]['n']
    assert n1 == 1
    # the mini round finds nothing new for that page: luna's fact stays
    extract.extract_lead(db, 'L1', [pid], 'deep', client=FakeClient(out()), today=TODAY, deep_mode='full', model='gpt-5.4-mini')
    n2 = core.rows(db, "SELECT count(*) n FROM facts WHERE pass='deep' AND status IN ('found','found_indirect')")[0]['n']
    assert n2 == 1
    assert core.rows(db, "SELECT model FROM usage WHERE step='extract_deep' ORDER BY id")[-1]['model'] == 'gpt-5.4-mini'


# ------------------------------------------------------------------ Batch API (fake client, no network)
class FakeBatchClient:
    """files + batches endpoints; answers every request in the uploaded file unless `stall` ids are given."""

    def __init__(self, out, stall=(), fail=(), statuses=('in_progress', 'completed')):
        self.out, self.stall, self.fail, self.statuses = out, set(stall), set(fail), list(statuses)
        self.files = self
        self.batches = self
        self.uploads, self.created, self.cancelled, self.polls = [], [], [], 0
        self._content, self._b = {}, None

    def create(self, file=None, purpose=None, input_file_id=None, endpoint=None, completion_window=None):
        if file is not None:
            self.uploads.append(file.read().decode())
            return SimpleNamespace(id='file1')
        self.created.append(input_file_id)
        return SimpleNamespace(id='batch1', status='validating')

    def _answer(self):
        lines = []
        for raw in self.uploads[-1].splitlines():
            req = json.loads(raw)
            lead = req['custom_id'].split('|')[0]
            if lead in self.stall:
                continue
            if lead in self.fail:
                lines.append({'custom_id': req['custom_id'], 'error': {'code': 'x'}, 'response': None})
                continue
            body = {'status': 'completed', 'model': req['body']['model'], 'usage': {'input_tokens': 1000, 'output_tokens': 100},
                    'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(self.out)}]}]}
            lines.append({'custom_id': req['custom_id'], 'response': {'status_code': 200, 'body': body}})
        return '\n'.join(json.dumps(x) for x in lines)

    def retrieve(self, bid):
        self.polls += 1
        st = self.statuses[min(self.polls, len(self.statuses)) - 1]
        if self.cancelled:
            st = 'cancelled'
        if st in ('completed', 'cancelled'):
            self._content['out1'] = self._answer()
        return SimpleNamespace(id=bid, status=st, output_file_id='out1' if st in ('completed', 'cancelled') else None,
                               error_file_id=None, request_counts=None)

    def cancel(self, bid):
        self.cancelled.append(bid)

    def content(self, fid):
        return SimpleNamespace(text=self._content[fid])


EMPTY = {'facts': [], 'contacts': [], 'website_check': None}


def _batch_leads(db, monkeypatch, tmp_path, n=2):
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'b')
    ids = []
    for i in range(n):
        seed(db, f'L{i}')
        ids.append(f'L{i}')
    return ids


def test_staged_qualify_through_batch(db, monkeypatch, tmp_path):
    from lead_scraper import batchrun
    ids = _batch_leads(db, monkeypatch, tmp_path)
    c = FakeBatchClient(EMPTY)
    res = batchrun.extract_batch(db, ids, client=c, poll_s=0, sleep=lambda s: None, today=TODAY)
    assert len(res) == 2 and not any(r.get('error') for r in res)
    assert core.rows(db, "SELECT research_status FROM leads WHERE id='L0'")[0]['research_status'] == 'qualify_done'
    u = core.rows(db, "SELECT * FROM usage WHERE step='extract_qualify_batch'")
    assert len(u) == 2 and u[0]['model'] == 'gpt-6-luna' and abs(u[0]['cost_usd'] - core.cost_usd('gpt-6-luna', 1000, 100) / 2) < 1e-12
    assert core.rows(db, "SELECT status FROM batch_jobs")[0]['status'] == 'ingested'
    assert len(core.rows(db, 'SELECT * FROM page_reads')) >= 2           # sent blocks recorded on ingest


def test_batch_straggler_cancelled_and_run_synchronously(db, monkeypatch, tmp_path):
    from lead_scraper import batchrun
    ids = _batch_leads(db, monkeypatch, tmp_path)
    c = FakeBatchClient(EMPTY, stall={'L1'}, statuses=('in_progress',) * 50)
    sync = FakeClient(EMPTY)
    clock = iter(range(0, 100000, 400))                                   # each poll: 400 s later
    res = batchrun.extract_batch(db, ids, client=type('C', (), {'files': c, 'batches': c, 'responses': sync})(),
                                 wait_min=15, poll_s=0, sleep=lambda s: None, clock=lambda: next(clock), today=TODAY)
    assert c.cancelled == ['batch1']
    assert len(sync.calls) == 1                                          # only the unfinished lead ran sync
    assert {r['lead_id'] for r in res} == {'L0', 'L1'}


def test_batch_failed_request_retried_sync_once(db, monkeypatch, tmp_path):
    from lead_scraper import batchrun
    ids = _batch_leads(db, monkeypatch, tmp_path)
    c = FakeBatchClient(EMPTY, fail={'L0'}, statuses=('completed',))
    sync = FakeClient(EMPTY)
    res = batchrun.extract_batch(db, ids, client=type('C', (), {'files': c, 'batches': c, 'responses': sync})(),
                                 poll_s=0, sleep=lambda s: None, today=TODAY)
    assert len(sync.calls) == 1 and {r['lead_id'] for r in res} == {'L0', 'L1'}


def test_batch_resume_does_not_resubmit(db, monkeypatch, tmp_path):
    from lead_scraper import batchrun
    ids = _batch_leads(db, monkeypatch, tmp_path)
    c = FakeBatchClient(EMPTY, statuses=('in_progress',))
    clock = iter(range(0, 100000, 400))
    batchrun.extract_batch(db, ids, client=type('C', (), {'files': c, 'batches': c, 'responses': FakeClient(EMPTY)})(),
                           wait_min=1, poll_s=0, sleep=lambda s: None, clock=lambda: next(clock), today=TODAY)
    # the run "crashed" before ingest: job still known; a new run with the same leads reuses it
    db.execute("UPDATE batch_jobs SET status='completed'")
    db.commit()
    c2 = FakeBatchClient(EMPTY, statuses=('completed',))
    c2.uploads = list(c.uploads)
    batchrun.extract_batch(db, ids, client=type('C', (), {'files': c2, 'batches': c2, 'responses': FakeClient(EMPTY)})(),
                           poll_s=0, sleep=lambda s: None, today=TODAY)
    assert c2.created == [] and len(c2.uploads) == len(c.uploads)          # nothing submitted again


# ------------------------------------------------------------------ staged Deep through the Batch API
def _staged_setup(tmp_path, monkeypatch, n=2):
    from lead_scraper import crawl, linkedin, pipeline, search
    dbp = tmp_path / 's.sqlite'
    d = core.connect(dbp)
    monkeypatch.setattr(extract, 'BATCH_DIR', tmp_path / 'b')
    blocks = lambda t: json.dumps([{'id': 'b0', 'text': t}])
    for i in range(n):
        lid = f'S{i}'
        d.execute("INSERT INTO leads(id,name,website,research_status) VALUES(?,?,?,'qualify_done')",
                  (lid, f'Muster {i}', f'https://muster{i}.de'))
        q = core.ident(lid, f'https://muster{i}.de/team')
        d.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                  (q, lid, f'https://muster{i}.de/team', 'team', blocks('Anna Schulz, Objektbetreuerin, Tel 040 1234567-22')))
        d.execute("INSERT INTO page_reads(page_id,pass,block_ids) VALUES(?,'qualify','[]')", (q,))
    d.commit()
    connect = core.connect
    monkeypatch.setattr(core, 'connect', lambda *a, **k: connect(dbp))

    def topic(db, lead):
        u = lead['website'] + '/aktuelles'
        pid = core.ident(lead['id'], u)
        db.execute('INSERT OR REPLACE INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                   (pid, lead['id'], u, 'news', blocks('Die Heizkostenabrechnung erstellt Techem.')))
        db.commit()
        return {'page_ids': [pid]}
    monkeypatch.setattr(crawl, 'topic_crawl', topic)
    monkeypatch.setattr(pipeline, 'missing_kpis', lambda db, lid: [5])
    seq = {1: 'a', 2: 'b', 3: 'c'}
    monkeypatch.setattr(search, 'gap_urls', lambda db, lead, todo, **k: [f"https://other.de/{lead['id']}{seq[k['round_']]}"])

    def fake_fetch(db, lead, us, kind='search'):
        for u in us:
            db.execute('INSERT INTO pages(id,lead_id,url,kind,blocks_json) VALUES(?,?,?,?,?)',
                       (core.ident(lead['id'], u), lead['id'], u, kind, blocks('Wir verwalten 500 Wohnungen.')))
        db.commit()
    monkeypatch.setattr(crawl, 'fetch_urls', fake_fetch)
    monkeypatch.setattr(linkedin, 'match_public', lambda db, lead: 0)
    monkeypatch.setattr(linkedin, 'run', lambda db, pairs: {'found': 0})
    leads = [dict(r) for r in d.execute('SELECT * FROM leads ORDER BY id')]
    return pipeline, d, leads, dbp


def _wrap(batch, sync):
    return type('C', (), {'files': batch, 'batches': batch, 'responses': sync})()


def test_staged_deep_two_rounds_through_batch(tmp_path, monkeypatch):
    pipeline, d, leads, dbp = _staged_setup(tmp_path, monkeypatch)
    c = FakeBatchClient(EMPTY, statuses=('completed',))
    res, secs = pipeline.deep_staged(d, leads, workers=2, client=_wrap(c, FakeClient(EMPTY)),
                                     batch_kw={'poll_s': 0, 'sleep': lambda s: None})
    assert [r.get('error') for r in res] == [None, None] and all(r['search_rounds'] == 2 for r in res)
    assert len(c.uploads) == 3                                  # topic, round 1, round 2: one batch each (no round 3)
    d2 = core.connect(dbp)
    assert {r['research_status'] for r in core.rows(d2, 'SELECT research_status FROM leads')} == {'deep_done'}
    u = core.rows(d2, "SELECT model FROM usage WHERE step='extract_deep_batch' ORDER BY id")
    assert [x['model'] for x in u].count('gpt-6-luna') == 4 and [x['model'] for x in u].count('gpt-5.4-mini') == 2
    assert [r['status'] for r in core.rows(d2, 'SELECT status FROM batch_jobs')] == ['ingested']      # one id in the fake
    assert 'topic_crawl' in secs and 'round2_search' in secs


def test_staged_deep_straggler_runs_sync_and_guard_stops(tmp_path, monkeypatch):
    pipeline, d, leads, dbp = _staged_setup(tmp_path, monkeypatch)
    c = FakeBatchClient(EMPTY, stall={'S1'}, statuses=('in_progress',) * 200)
    sync = FakeClient(EMPTY)
    clock = iter(range(0, 10_000_000, 400))
    res, secs = pipeline.deep_staged(d, leads, workers=1, client=_wrap(c, sync),
                                     batch_kw={'poll_s': 0, 'sleep': lambda s: None, 'wait_min': 15,
                                               'clock': lambda: next(clock)})
    assert all('error' not in r for r in res) and c.cancelled
    assert len(sync.calls) >= 3 and secs['topic_sync_fallback'] == 1      # S1's stalled request, per stage



def test_staged_deep_guard_stops_before_next_stage(tmp_path, monkeypatch):
    class Stop:
        reason = 'budget'
        def can_start(self): return False
        def record(self, ok): pass
    pipeline, d, leads, _ = _staged_setup(tmp_path, monkeypatch)
    c = FakeBatchClient(EMPTY)
    res, _ = pipeline.deep_staged(d, leads, client=_wrap(c, FakeClient(EMPTY)), guard=Stop())
    assert all(r.get('skipped') == 'budget' for r in res) and not c.uploads


def test_large_team_page_sent_whole_with_bigger_budget():
    lines = [f'Mitarbeiter {i}, Objektbetreuer, Tel 040 123456-{i:03d}, ' + 'x' * 150 for i in range(300)]
    team = _page('t', 'team', lines)                       # ~55k chars: over the normal 12k cap
    lead = {'name': 'M', 'website': 'x', 'main_phone': '1', 'city': 'H'}
    text, _ = extract.build_input(lead, [team], select=True)
    assert 'Mitarbeiter 299,' in text and len(text) > 30000      # the whole page, past the 20k-token budget


def test_new_batch_sends_only_missing_leads_after_drain(db, monkeypatch, tmp_path):
    """M8: old open job for A,B,C is ingested by drain_open; the new batch for A,B,C,D contains only D."""
    from lead_scraper import batchrun
    ids = _batch_leads(db, monkeypatch, tmp_path, n=4)
    old_ids, c = ids[:3], FakeBatchClient(EMPTY, statuses=('completed',))
    batchrun.ensure_table(db)
    opath = extract.build_batch_requests(db, old_ids, 'qualify', path=extract.BATCH_DIR / 'extract-qualify-OLD.jsonl')
    j = batchrun.submit(db, c, opath, 'extract_qualify')
    db.execute('UPDATE batch_jobs SET meta_path=? WHERE id=?', (str(opath.with_suffix('.meta.json')), j))
    db.commit()
    res = batchrun.extract_batch(db, ids, client=c, poll_s=0, sleep=lambda s: None, today=TODAY)
    sent_new = [json.loads(x)['custom_id'].split('|')[0] for x in c.uploads[1].splitlines()]
    assert len(c.uploads) == 2 and sent_new == ['L3']
    assert {r['lead_id'] for r in res} == set(ids) and not any(r.get('error') for r in res)
    assert len(core.rows(db, "SELECT * FROM usage WHERE step='extract_qualify_batch'")) == 4   # paid once each


# ------------------------------------------------------------------ M10: Deep checkpoints per stage
def _spy_stages(monkeypatch, fail_stage=None, _real=[]):
    from lead_scraper import batchrun
    if not _real:
        _real.append(batchrun.extract_stage)
    calls, real = [], _real[0]

    def spy(db, jobs, stage, run_key, **kw):
        calls.append((stage, run_key, sorted(j['lead_id'] for j in jobs)))
        if stage == fail_stage:
            raise RuntimeError('crash')
        return real(db, jobs, stage, run_key, **kw)
    monkeypatch.setattr(batchrun, 'extract_stage', spy)
    return calls


def test_deep_resume_after_round1_starts_at_round2_without_resend(tmp_path, monkeypatch):
    pipeline, d, leads, dbp = _staged_setup(tmp_path, monkeypatch)
    kw = {'batch_kw': {'poll_s': 0, 'sleep': lambda s: None}}
    calls = _spy_stages(monkeypatch, fail_stage='round2')
    c = FakeBatchClient(EMPTY, statuses=('completed',))
    with pytest.raises(RuntimeError):
        pipeline.deep_staged(d, leads, workers=2, client=_wrap(c, FakeClient(EMPTY)), **kw)
    assert [x[0] for x in calls] == ['topic', 'round1', 'round2']
    done = {(r['lead_id'], r['stage']) for r in core.rows(d, 'SELECT lead_id, stage FROM deep_progress')}
    assert done == {(l, s) for l in ('S0', 'S1') for s in ('topic', 'round1')}
    uploads = len(c.uploads)
    calls.clear()
    # resume: the stage that crashed is run again, topic and round 1 are not touched
    calls2 = _spy_stages(monkeypatch)
    res, secs = pipeline.deep_staged(core.connect(dbp), leads, workers=2, client=_wrap(c, FakeClient(EMPTY)), **kw)
    assert [x[0] for x in calls2] == ['round2'] and all('error' not in r for r in res)
    assert len(c.uploads) == uploads + 1 and secs['resumed_leads'] == 2
    d2 = core.connect(dbp)
    assert {r['research_status'] for r in core.rows(d2, 'SELECT research_status FROM leads')} == {'deep_done'}


def test_deep_lead_done_mid_run_stays_done(tmp_path, monkeypatch):
    pipeline, d, leads, dbp = _staged_setup(tmp_path, monkeypatch)
    real = pipeline._deep_finish

    def fin(db, lead, st):
        if lead['id'] == 'S1':
            raise RuntimeError('finish crash')
        return real(db, lead, st)
    monkeypatch.setattr(pipeline, '_deep_finish', fin)
    c = FakeBatchClient(EMPTY, statuses=('completed',))
    kw = {'batch_kw': {'poll_s': 0, 'sleep': lambda s: None}}
    res, _ = pipeline.deep_staged(d, leads, workers=2, client=_wrap(c, FakeClient(EMPTY)), **kw)
    assert 'error' in res[1] and 'error' not in res[0]
    d2 = core.connect(dbp)
    st = {r['id']: r['research_status'] for r in core.rows(d2, 'SELECT id, research_status FROM leads')}
    assert st['S0'] == 'deep_done'                                   # S0 done right away, not at the end of the run
    stages = {(r['lead_id'], r['stage']) for r in core.rows(d2, 'SELECT lead_id, stage FROM deep_progress')}
    assert ('S0', 'finish') in stages and ('S1', 'finish') not in stages and ('S1', 'round2') in stages
    monkeypatch.setattr(pipeline, '_deep_finish', real)
    calls = _spy_stages(monkeypatch)
    res, _ = pipeline.deep_staged(d2, [l for l in leads if l['id'] == 'S1'], workers=2, client=_wrap(c, FakeClient(EMPTY)), **kw)
    assert calls == [] and 'error' not in res[0]                    # only the finish stage ran
    assert {r['research_status'] for r in core.rows(core.connect(dbp), 'SELECT research_status FROM leads')} == {'deep_done'}
