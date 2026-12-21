import json
from types import SimpleNamespace

from lead_scraper import classify, core, pipeline


def _db(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    rows = [('a', 'Müller Hausverwaltung GmbH', 'property_management'),
            ('b', 'Schmidt Immobilien', 'real_estate_agent'),
            ('c', 'Krause Immobilienmakler', 'real_estate_agent'),
            ('d', 'TOMMY HILFIGER', 'real_estate_agent')]
    for i, n, cat in rows:
        db.execute("INSERT INTO leads(id,name,category,batch) VALUES(?,?,?,'hh')", (i, n, cat))
    db.commit()
    return db


class FakeClient:
    def __init__(self, labels):
        self.labels = labels
        self.responses = self

    def create(self, **kw):
        lines = kw['input'].splitlines()[1:]
        out = []
        for l in lines:
            lab = self.labels[l.split('\t')[1]]
            lab, word = lab if isinstance(lab, tuple) else (lab, '')
            out.append({'i': int(l.split('\t')[0]), 'label': lab, 'word': word})
        return SimpleNamespace(output_text=json.dumps({'labels': out}),
                               usage=SimpleNamespace(input_tokens=10, output_tokens=5))


def test_classifier_only_sends_names_without_management_term_and_excludes_clear_cases(tmp_path):
    db = _db(tmp_path)
    cands = classify.candidates(db, 'hh')
    assert {c['id'] for c in cands} == {'b', 'c', 'd'}
    fake = FakeClient({'Schmidt Immobilien': 'unclear', 'Krause Immobilienmakler': 'broker',
                       'TOMMY HILFIGER': ('not_property_manager', 'HILFIGER')})
    classify.apply(db, classify.label_chunk(fake, db, cands))
    got = {r['id']: (r['name_label'], r['excluded']) for r in core.rows(db, 'SELECT * FROM leads')}
    assert got['b'] == ('unclear', None)
    assert got['c'] == ('broker', None)                  # brokers kept and flagged (7 Dec 2026)
    assert core.rows(db, "SELECT broker, broker_state FROM leads WHERE id='c'")[0] == {'broker': 'name_classifier', 'broker_state': 'suspect'}
    assert got['d'] == ('not_property_manager', 'not_property_manager_name')
    assert got['a'] == (None, None)
    assert classify.candidates(db, 'hh') == []        # labelled leads are not sent again


def test_sample_tags_likely_managers_first(tmp_path):
    db = _db(tmp_path)
    r = pipeline.step_sample(db, 'hh', 'p1', 3)
    tagged = {x['id'] for x in core.rows(db, "SELECT id FROM leads WHERE sample='p1'")}
    assert r['size'] == 3 and 'a' in tagged


def test_broker_label_needs_sales_wording(tmp_path):
    db = _db(tmp_path)
    cands = [c for c in classify.candidates(db, 'hh') if c['id'] == 'b']
    got = classify.label_chunk(FakeClient({'Schmidt Immobilien': 'broker'}), db, cands)
    assert got == {'b': 'unclear'}


def test_not_property_manager_needs_business_word(tmp_path):
    db = _db(tmp_path)
    db.execute("INSERT INTO leads(id,name,category,batch) VALUES('e','De Vries GmbH','real_estate_agent','hh')")
    db.execute("INSERT INTO leads(id,name,category,batch) VALUES('f','Tomczak Bauträger GmbH','home_developer','hh')")
    db.execute("INSERT INTO leads(id,name,category,batch) VALUES('g','Glaserei Iden','real_estate_agent','hh')")
    cands = [c for c in classify.candidates(db, 'hh') if c['id'] in 'efg']
    got = classify.label_chunk(FakeClient({'De Vries GmbH': ('not_property_manager', 'GmbH'),
                                           'Tomczak Bauträger GmbH': ('not_property_manager', 'Bauträger'),
                                           'Glaserei Iden': ('not_property_manager', 'Glaserei')}), db, cands)
    assert got == {'e': 'unclear', 'f': 'unclear', 'g': 'not_property_manager'}


def test_haus_is_real_estate_word_only_on_its_own_or_as_hausverwaltung():
    for w in ('Haus', 'Haus-', 'Hausverwaltung', 'Hausverwalter', 'Hausverwaltungen', 'HAUS'):
        assert classify.NOT_EVIDENCE.search(w), w
    for w in ('Rathaus', 'Autohaus', 'Brauhaus', 'Kaufhaus', 'Modehaus'):
        assert not classify.NOT_EVIDENCE.search(w), w


def test_rathaus_in_name_can_be_excluded(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id,name,category,batch) VALUES('r','Rathaus Düsseldorf-Benrath','real_estate_agent','hh')")
    db.execute("INSERT INTO leads(id,name,category,batch) VALUES('h','Haus Sonnenschein','real_estate_agent','hh')")
    cands = classify.candidates(db, 'hh')
    got = classify.label_chunk(FakeClient({'Rathaus Düsseldorf-Benrath': ('not_property_manager', 'Rathaus'),
                                           'Haus Sonnenschein': ('not_property_manager', 'Haus')}), db, cands)
    assert got == {'r': 'not_property_manager', 'h': 'unclear'}


def test_classifier_broker_without_strong_word_gets_no_flag(tmp_path):
    db = _db(tmp_path)
    cands = [c for c in classify.candidates(db, 'hh') if c['id'] == 'b']       # "Schmidt Immobilien"
    got = classify.label_chunk(FakeClient({'Schmidt Immobilien': 'broker'}), db, cands)
    assert got == {'b': 'unclear'}
    for name in ('Müller Vermittlung', 'Meyer Verkauf', 'Agent Schulz', 'Krause Vermarktung'):
        assert not classify.BROKER_WORDS.search(name)
    for name in ('Krause Immobilienmakler', 'Schmidt Immobilienvermittlung', 'Engel & Völkers Hamburg'):
        assert classify.BROKER_WORDS.search(name)
