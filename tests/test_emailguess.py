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
    assert p['pattern'] == 'first.last' and p['confidence'] == 'multi' and p['examples'] == 2
    one = eg.domain_pattern(c[:1], 'hv.de')                   # one example is enough since 15 Dec 2026
    assert one['pattern'] == 'first.last' and one['confidence'] == 'single' and one['examples'] == 1
    assert eg.domain_pattern(c + [{'person': 'Jan Ott', 'email': 'ott@hv.de'}], 'hv.de') is None   # mixed
    assert eg.domain_pattern(c[:1] + [{'person': 'Jan Ott', 'email': 'j.o@hv.de'}], 'hv.de') is None   # fits no pattern
    assert eg.derive_pattern([c[3]], 'hv.de') == (None, 'generic_only')


def test_single_example_must_be_unambiguous():
    # first name equals last name: 'anna@' is both 'first' and 'last' -> no pattern from one example
    assert eg.domain_pattern([{'person': 'Anna Anna', 'email': 'anna@hv.de'}], 'hv.de') is None
    assert eg.derive_pattern([{'person': 'Anna Anna', 'email': 'anna@hv.de'}], 'hv.de')[1] == 'ambiguous'
    assert eg.domain_pattern([{'person': 'Anna Schmidt', 'email': 'anna@hv.de'}], 'hv.de')['pattern'] == 'first'
    # two examples that resolve the ambiguity
    p = eg.domain_pattern([{'person': 'Anna Anna', 'email': 'anna@hv.de'},
                           {'person': 'Max Mustermann', 'email': 'max@hv.de'}], 'hv.de')
    assert p['pattern'] == 'first' and p['confidence'] == 'multi'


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
    assert g['confidence'] == 'multi' and g['pattern'] == 'first.last' and g['examples'] == 2
    assert len(g['example_addresses']) == 2


def test_no_guess_without_mx_or_when_person_has_a_published_address(tmp_path):
    db = _db(tmp_path)
    assert eg.run_lead(db, 'L1', {'WEG': {'contact_id': 'c'}}, mx=lambda d: False) == []
    assert eg.run_lead(db, 'L1', {'WEG': {'contact_id': 'd'}}, mx=lambda d: True) == []   # has gmx address


def test_generic_address_still_gets_guess():
    # 7 Dec 2026, M4b: best contact with only info@ got no guess
    assert not eg.personal_email('info@kiefer-zehner.de')
    assert not eg.personal_email('Kontakt2@x.de')
    assert eg.personal_email('p.kiefer@kiefer-zehner.de')


def _senior_db(tmp_path, emails):
    db = core.connect(tmp_path / 's.sqlite')
    db.execute("INSERT INTO leads(id,name) VALUES('L1','Muster HV')")
    for cid, person, role, email in emails:
        db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,email,status) VALUES(?,?,?,?,?,?,'found')",
                   (cid, 'L1', person, role, None, email))
    db.commit()
    return db


def test_single_example_guesses_all_senior_contacts_capped(tmp_path):
    rows_ = [('s0', 'Staff Person', 'staff', 'staff.person@hv.de')]
    rows_ += [(f'c{i}', f'Chef{"abcdefg"[i]} Mustermann', 'CEO_owner', None) for i in range(4)]
    rows_ += [(f'h{i}', f'Head{"abcdefg"[i]} Beispiel', 'head_of_department', None) for i in range(3)]
    rows_ += [('b0', 'Bau Manager', 'building_manager', None), ('n0', 'Nur Vorname', 'CEO_owner', None),
              ('o0', 'Ohne', 'CEO_owner', None), ('p0', 'Pub Lished', 'CEO_owner', 'pub.lished@gmx.de')]
    db = _senior_db(tmp_path, rows_)
    out = eg.run_lead(db, 'L1', {}, mx=lambda d: True)
    assert len(out) == eg.MAX_GUESSES == 5
    assert {o['confidence'] for o in out} == {'single'} and all(o['examples'] == 1 for o in out)
    assert all(o['address'] != 'staff.person@hv.de' for o in out)
    ids = {o['contact_id'] for o in out}
    assert ids <= {'c0', 'c1', 'c2', 'c3', 'h0', 'h1', 'h2', 'n0'} and {'c0', 'c1', 'c2', 'c3'} <= ids   # CEO first
    assert 'p0' not in ids and 'o0' not in ids and 'b0' not in ids                # published / no full name / not senior
    g = json.loads(core.rows(db, "SELECT email_guess FROM contacts WHERE id='c0'")[0]['email_guess'])
    assert g['address'] == 'chefa.mustermann@hv.de' and g['confidence'] == 'single'
    assert core.rows(db, "SELECT count(*) n FROM contacts WHERE email_guess IS NOT NULL")[0]['n'] == 5
    assert core.rows(db, "SELECT count(*) n FROM contacts WHERE email IS NULL")[0]['n'] == 10  # e-mail column untouched
    assert core.rows(db, "SELECT count(*) n FROM channels")[0]['n'] == 0


def test_plan_skip_reasons():
    base = [{'id': 'x', 'person': 'Max Chef', 'role': 'CEO_owner', 'role_text': None, 'email': None}]
    plan = lambda extra, mx=lambda d: True: eg.plan_lead(base + extra, None, mx)[1]
    assert plan([]) == [{'contact_id': 'x', 'reason': 'no_domain'}]
    assert plan([{'id': 'g', 'person': None, 'email': 'info@hv.de'}]) == []        # fallback guess instead of generic_only
    assert plan([{'id': 'g', 'person': None, 'email': 'info@hv.de'}], mx=lambda d: False)[0]['reason'] == 'no_mx'
    ex = {'id': 'e', 'person': 'Eva Muster', 'email': 'eva.muster@hv.de'}
    assert plan([ex], mx=lambda d: False)[0]['reason'] == 'no_mx'
    assert plan([ex, {'id': 'f', 'person': 'Jan Ott', 'email': 'ott@hv.de'}])[0]['reason'] == 'contradicting'
    assert plan([{'id': 'u', 'person': None, 'email': 'eva.muster@hv.de'}]) == []  # fallback guess instead of no_example
    assert plan([ex]) == []


def _staff(n, fmt='{f}.{l}'):
    names = [('Anna', 'Alt'), ('Bernd', 'Bach'), ('Carla', 'Cord'), ('Dieter', 'Dorn'), ('Emma', 'Eck')][:n]
    return [{'id': f's{i}', 'person': f'{a} {b}', 'email': fmt.format(f=a[0].lower(), l=b.lower()) + '@hv.de'}
            for i, (a, b) in enumerate(names)]


def test_role_mailbox_on_three_persons_does_not_veto():
    c = _staff(2)
    c += [{'id': f'r{i}', 'person': p, 'email': 'haustechnik@hv.de'} for i, p in enumerate(['Jan Ott', 'Eva Ruhe', 'Max Neu'])]
    p, why = eg.derive_pattern(c, 'hv.de')
    assert p and p['pattern'] == 'f.last' and p['examples'] == 2
    # a role mailbox on ONE named person (no name token) is no veto either
    assert eg.derive_pattern(_staff(2) + [{'id': 'q', 'person': 'Jan Ott', 'email': 'ausbildung@hv.de'}], 'hv.de')[0]


def test_majority_tolerance_and_strict_with_few_votes():
    outlier = {'id': 'o', 'person': 'Jan Ott', 'email': 'ott.jan.x@hv.de'}      # name-bearing, fits no pattern
    p, _ = eg.derive_pattern(_staff(5) + [outlier], 'hv.de')                   # 5 votes, 1 outlier = 16.7%
    assert p and p['pattern'] == 'f.last' and p['examples'] == 5
    p, _ = eg.derive_pattern(_staff(3) + [outlier], 'hv.de')                   # 25% > 20%
    assert p is None
    assert eg.derive_pattern(_staff(2) + [outlier], 'hv.de') == (None, 'contradicting')
    # outlier of a different pattern counts as outlier too
    mixed = {'id': 'm', 'person': 'Jan Ott', 'email': 'ott@hv.de'}
    assert eg.derive_pattern(_staff(5) + [mixed], 'hv.de')[0]['pattern'] == 'f.last'


def test_shared_mailbox_ignored_even_if_it_fits():
    c = _staff(1) + [{'id': 'a', 'person': 'Jan Ott', 'email': 'j.ott@hv.de'},
                     {'id': 'b', 'person': 'Eva Ott', 'email': 'j.ott@hv.de'}]
    p, _ = eg.derive_pattern(c, 'hv.de')
    assert p and p['examples'] == 1


def test_role_mailbox_on_ceo_is_not_published():
    base = _staff(2) + [{'id': 'x', 'person': 'Max Chef', 'role': 'CEO_owner', 'email': 'haustechnik@hv.de'},
                        {'id': 'y', 'person': 'Eva Chefin', 'role': 'CEO_owner', 'email': 'haustechnik@hv.de'}]
    out, skipped = eg.plan_lead(base, None, lambda d: True)
    assert {g['address'] for g in out} == {'m.chef@hv.de', 'e.chefin@hv.de'} and not skipped


def test_hyphen_rule_without_example_and_mimic():
    ceo = {'id': 'x', 'person': 'Eva Thiele-Lorenzen', 'role': 'CEO_owner', 'email': None}
    fl = [{'id': 'p1', 'person': 'Anna Alt', 'email': 'anna.alt@hv.de'}, {'id': 'p2', 'person': 'Bernd Bach', 'email': 'bernd.bach@hv.de'}]
    out, sk = eg.plan_lead(fl + [ceo], None, lambda d: True)    # first.last, no hyphen example -> rule: kept, sure for first.last
    assert not sk and out[0]['address'] == 'eva.thiele-lorenzen@hv.de'
    assert out[0]['basis'] == 'rule' and out[0]['rule_classes'] == ['hyphen'] and 'unsure' not in out[0]
    # f.last: the rule is only 'unsicher', first part only offered as alternative
    fli = [{'id': 'p1', 'person': 'Anna Alt', 'email': 'a.alt@hv.de'}]
    out, _ = eg.plan_lead(fli + [ceo], None, lambda d: True)
    assert out[0]['address'] == 'e.thiele-lorenzen@hv.de' and out[0]['unsure'] and out[0]['alt_address'] == 'e.thiele@hv.de'
    keep = {'id': 'h', 'person': 'Uwe Meyer-Lang', 'email': 'uwe.meyer-lang@hv.de'}
    out, _ = eg.plan_lead(fl[:1] + [keep, ceo], None, lambda d: True)
    assert out[0]['address'] == 'eva.thiele-lorenzen@hv.de'
    drop = {'id': 'h', 'person': 'Uwe Meyer-Lang', 'email': 'uwe.meyerlang@hv.de'}
    out, _ = eg.plan_lead(fl[:1] + [drop, ceo], None, lambda d: True)
    assert out[0]['address'] == 'eva.thielelorenzen@hv.de'
    # first-initial pattern does not render the hyphen of the first name
    ceo2 = {'id': 'z', 'person': 'Anne-Marie Chef', 'role': 'CEO_owner', 'email': None}
    out, _ = eg.plan_lead(_staff(2) + [ceo2], None, lambda d: True)
    assert out[0]['address'] == 'a.chef@hv.de'


def test_transliteration_forms():
    assert eg.guess('Jörg Müller-Weiß', 'hv.de', {'pattern': 'first.last', 'style': 'ae', 'hyphen': 'keep'}) == 'joerg.mueller-weiss@hv.de'
    assert eg.guess('Jörg Müller', 'hv.de', {'pattern': 'first.last', 'style': 'a'}) == 'jorg.muller@hv.de'
    assert eg.guess('José Álvarez', 'hv.de', {'pattern': 'first.last', 'style': 'ae'}) == 'jose.alvarez@hv.de'
    assert eg.guess("Tom O'Brien", 'hv.de', {'pattern': 'f.last', 'style': 'ae'}) == 't.obrien@hv.de'
    assert eg.match_pattern('Hans Groß', 'h.gross@hv.de') == ('f.last', 'ae')
    assert eg.match_pattern('Eva Thiele-Lorenzen', 'e.thielelorenzen@hv.de') == ('f.last', 'ae')
    assert eg.match_pattern('Eva Thiele-Lorenzen', 'e.thiele-lorenzen@hv.de') == ('f.last', 'ae')


def test_evidence_beats_rule_per_class_and_basis_flags():
    ceo = {'id': 'x', 'person': 'Jörg Groß-Lang', 'role': 'CEO_owner', 'email': None}
    ex = [{'id': 'p1', 'person': 'Uwe Müller', 'email': 'uwe.mueller@hv.de'}]        # umlaut evidence only
    out, _ = eg.plan_lead(ex + [ceo], None, lambda d: True)
    assert out[0]['address'] == 'joerg.gross-lang@hv.de' and out[0]['basis'] == 'rule' and out[0]['rule_classes'] == ['sz', 'hyphen']
    ex = [{'id': 'p1', 'person': 'Uwe Müller-Weiß', 'email': 'uwe.mullerweis@hv.de'}]   # a / s / joined
    out, _ = eg.plan_lead(ex + [ceo], None, lambda d: True)
    assert out[0]['address'] == 'jorg.groslang@hv.de'
    assert out[0]['basis'] == 'domain' and out[0]['rule_classes'] == []
    ex = [{'id': 'p1', 'person': 'Uwe Müller-Weiß', 'email': 'uwe.mueller_weiss@hv.de'}]   # umlaut ae, ss, underscore
    out, _ = eg.plan_lead(ex + [ceo], None, lambda d: True)
    assert out[0]['address'] == 'joerg.gross_lang@hv.de' and out[0]['basis'] == 'domain'


def test_domain_evidence_that_disagrees_skips_contradicting():
    ceo = {'id': 'x', 'person': 'Eva Thiele-Lorenzen', 'role': 'CEO_owner', 'email': None}
    ex = [{'id': 'p1', 'person': 'Uwe Meyer-Lang', 'email': 'uwe.meyer-lang@hv.de'},
          {'id': 'p2', 'person': 'Ina Roth-Klein', 'email': 'ina.rothklein@hv.de'}]
    out, sk = eg.plan_lead(ex + [ceo], None, lambda d: True)
    assert not out and sk == [{'contact_id': 'x', 'reason': 'contradicting'}]
    # a class the name does not need is not checked
    plain = {'id': 'y', 'person': 'Eva Plain', 'role': 'CEO_owner', 'email': None}
    out, sk = eg.plan_lead(ex + [plain], None, lambda d: True)
    assert out[0]['address'] == 'eva.plain@hv.de' and out[0]['basis'] == 'domain' and not sk


def test_rule_umlaut_and_sz_without_example():
    ceo = {'id': 'x', 'person': 'Jürgen Weiß', 'role': 'CEO_owner', 'email': None}
    out, _ = eg.plan_lead(_staff(2, '{f}.{l}') + [ceo], None, lambda d: True)
    assert out[0]['address'] == 'j.weiss@hv.de' and out[0]['rule_classes'] == ['sz']      # f.last: umlaut not rendered
    ceo['person'] = 'Jürgen Müller-Weiß'
    out, _ = eg.plan_lead([{'id': 'a', 'person': 'Anna Alt', 'email': 'anna.alt@hv.de'}] + [ceo], None, lambda d: True)
    assert out[0]['address'] == 'juergen.mueller-weiss@hv.de' and out[0]['rule_classes'] == ['umlaut', 'sz', 'hyphen']


def test_no_example_fallback_guess():
    chef = {'id': 'x', 'person': 'Jörg Müller', 'role': 'CEO_owner', 'role_text': None, 'email': None}
    for extra in ([{'id': 'g', 'person': None, 'email': 'info@hv.de'}],                 # generic_only
                  [{'id': 'u', 'person': None, 'email': 'eva.muster@hv.de'}]):          # no_example
        out, sk = eg.plan_lead([chef] + extra, None, lambda d: True)
        assert sk == [] and len(out) == 1
        g = out[0]
        assert g['address'] == 'joerg.mueller@hv.de' and g['confidence'] == 'fallback' and g['pattern'] == 'first.last'
        assert g['basis'] == 'rule' and g['no_example'] and g['unsure'] and g['share'] == eg.FALLBACK_SHARE
    # no fallback: no domain / no MX / no full name / name published / examples contradict
    assert eg.plan_lead([chef], None, lambda d: True)[0] == []
    assert eg.plan_lead([chef, {'id': 'g', 'person': None, 'email': 'info@hv.de'}], None, lambda d: False)[0] == []
    noname = dict(chef, person='Ohne')
    assert eg.plan_lead([noname, {'id': 'g', 'person': None, 'email': 'info@hv.de'}], None, lambda d: True)[0] == []
    pub = dict(chef, email='joerg.mueller@gmx.de')
    assert eg.plan_lead([pub, {'id': 'g', 'person': None, 'email': 'info@hv.de'}], None, lambda d: True)[0] == []
    bad = [{'id': 'e', 'person': 'Eva Muster', 'email': 'eva.muster@hv.de'}, {'id': 'f', 'person': 'Jan Ott', 'email': 'ott@hv.de'}]
    assert eg.plan_lead([chef] + bad, None, lambda d: True)[0] == []
    # a domain with an example never gets the fallback
    ex = [{'id': 'e', 'person': 'Eva Muster', 'email': 'e.muster@hv.de'}]
    g = eg.plan_lead([chef] + ex, None, lambda d: True)[0][0]
    assert g['confidence'] == 'single' and g['address'] == 'j.mueller@hv.de' and not g.get('no_example')


def test_no_example_fallback_cap_and_order(tmp_path):
    rows_ = [('s0', None, 'staff', 'info@hv.de')]
    rows_ += [(f'c{i}', f'Chef{"abcdefg"[i]} Mustermann', 'CEO_owner', None) for i in range(7)]
    db = _senior_db(tmp_path, rows_)
    out = eg.run_lead(db, 'L1', {}, mx=lambda d: True)
    assert len(out) == 5 and all(o['confidence'] == 'fallback' for o in out)
    assert core.rows(db, "SELECT count(*) n FROM channels")[0]['n'] == 0
    assert core.rows(db, "SELECT count(*) n FROM contacts WHERE email IS NULL")[0]['n'] == 7
    plan, sk = eg.plan_lead([{'id': 'a', 'person': 'Max Chef', 'role': 'CEO_owner', 'role_text': None, 'email': None},
                             {'id': 'i', 'person': None, 'email': 'info@hv.de'}], None, lambda d: True)
    assert len(plan) == 1


def test_no_example_fallback_with_umlaut_rule():
    chef = {'id': 'x', 'person': 'Jörg Müller-Lang', 'role': 'CEO_owner', 'role_text': None, 'email': None}
    g = eg.plan_lead([chef, {'id': 'g', 'person': None, 'email': 'info@hv.de'}], None, lambda d: True)[0][0]
    assert g['address'] == 'joerg.mueller-lang@hv.de' and g['rule_classes'] == ['umlaut', 'hyphen'] and g['unsure']
