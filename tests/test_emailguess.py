"""Guessed e-mail (PLAN 5.1 step 8b): pattern from published addresses, never evidence."""
import json

import pytest

from lead_scraper import core, emailguess as eg


@pytest.mark.parametrize('person,email,want', [
    ('Max Mustermann', 'max.mustermann@hv.de', ('first.last', 'ae')),
    ('Dr. Jörg Müller', 'j.mueller@hv.de', ('f.last', 'ae')),
    ('Jörg Müller', 'jmuller@hv.de', ('flast', 'a')),
    ('Anna Schmidt', 'schmidt@hv.de', ('last', 'ae')),
    ('Anna Schmidt', 'info@hv.de', None),
    ('Prof. Dipl.-Ing. Karl Heinz Weber', 'k.weber@hv.de', ('f.last', 'ae')),
])
def test_match_pattern(person, email, want):
    assert eg.match_pattern(person, email) == want


def test_domain_pattern_confidence_and_mixed():
    c = [{'person': 'Max Mustermann', 'email': 'max.mustermann@hv.de'},
         {'person': 'Erika Beispiel', 'email': 'erika.beispiel@hv.de'},
         {'person': 'Erika Beispiel', 'email': 'erika.beispiel@hv.de'},       # duplicate row: one vote
         {'person': 'Büro', 'email': 'info@hv.de'}]
    p = eg.domain_pattern(c, 'hv.de')
    assert p['pattern'] == 'first.last' and p['confidence'] == 'high'
    assert eg.domain_pattern(c[:1], 'hv.de') is None          # one example: no guess (7 Dec 2026)
    assert eg.domain_pattern(c + [{'person': 'Jan Ott', 'email': 'ott@hv.de'}], 'hv.de') is None   # mixed


def test_umlaut_style_follows_the_firm():
    ann = {'person': 'Anna Schmidt', 'email': 'anna.schmidt@hv.de'}
    p = eg.domain_pattern([{'person': 'Jörg Müller', 'email': 'joerg.mueller@hv.de'}, ann], 'hv.de')
    assert eg.guess('Jürgen Größ', 'hv.de', p) == 'juergen.groess@hv.de'
    p = eg.domain_pattern([{'person': 'Jörg Müller', 'email': 'jorg.muller@hv.de'}, ann], 'hv.de')
    assert eg.guess('Jürgen Größ', 'hv.de', p) == 'jurgen.gross@hv.de'


def _db(tmp_path):
    db = core.connect(tmp_path / 't.sqlite')
    db.execute("INSERT INTO leads(id,name) VALUES('L1','Muster HV')")
    for cid, person, email in [('a', 'Max Mustermann', 'max.mustermann@hv.de'),
                               ('b', 'Erika Beispiel', 'erika.beispiel@hv.de'),
                               ('c', 'Dr. Jörg Müller', None), ('d', 'Lisa Lang', None),
                               ('e', 'Lisa Lang', 'l.lang@gmx.de')]:
        db.execute("INSERT INTO contacts(id,lead_id,person,role,email,status) VALUES(?,?,?,?,?,'found')",
                   (cid, 'L1', person, 'building_manager', email))
    db.commit()
    return db


def test_run_lead_stores_guess_apart_and_never_in_email(tmp_path):
    db = _db(tmp_path)
    out = eg.run_lead(db, 'L1', {'WEG': {'contact_id': 'c'}, 'rental': {'contact_id': 'a'}}, mx=lambda d: True)
    assert [o['address'] for o in out] == ['joerg.mueller@hv.de']
    row = core.rows(db, "SELECT email, email_guess FROM contacts WHERE id='c'")[0]
    assert row['email'] is None
    g = json.loads(row['email_guess'])
    assert g['confidence'] == 'high' and g['pattern'] == 'first.last' and len(g['examples']) == 2


def test_no_guess_without_mx_or_when_person_has_a_published_address(tmp_path):
    db = _db(tmp_path)
    assert eg.run_lead(db, 'L1', {'WEG': {'contact_id': 'c'}}, mx=lambda d: False) == []
    assert eg.run_lead(db, 'L1', {'WEG': {'contact_id': 'd'}}, mx=lambda d: True) == []   # has gmx address


def test_generic_address_still_gets_guess():
    # 7 Dec 2026, M4b: best contact with only info@ got no guess
    assert not eg.personal_email('info@kiefer-zehner.de')
    assert not eg.personal_email('Kontakt2@x.de')
    assert eg.personal_email('p.kiefer@kiefer-zehner.de')
