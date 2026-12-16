"""roles.dedupe_contacts: one contacts row per person and lead (16 Dec 2026). Placeholder firms only."""
import pytest

from lead_scraper import core, roles


@pytest.fixture
def db(tmp_path):
    d = core.connect(tmp_path / 't.sqlite')
    d.execute("INSERT INTO leads(id,name,batch,research_status) VALUES('L1','Alpha Wohnwerk','t1','deep_done')")
    d.execute("INSERT INTO leads(id,name,batch,research_status) VALUES('L2','Bravo Haus','t1','deep_done')")
    d.commit()
    return d


def _c(db, cid, person, role='staff', lead='L1', **kw):
    f = {'role_text': None, 'mgmt_type': None, 'phone': None, 'phone_type': None, 'email': None, 'linkedin': None,
         'quote': 'q-' + cid, 'url': 'https://x.example/' + cid, 'page_id': 'p-' + cid, 'created_at': '2026-01-01'}
    f.update(kw)
    db.execute("INSERT INTO contacts(id,lead_id,person,role,role_text,mgmt_type,phone,phone_type,email,linkedin,quote,url,page_id,"
               "status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'found',?)",
               (cid, lead, person, role, f['role_text'], f['mgmt_type'], f['phone'], f['phone_type'], f['email'],
                f['linkedin'], f['quote'], f['url'], f['page_id'], f['created_at']))
    db.commit()


def _ids(db, lead='L1'):
    return sorted(r[0] for r in db.execute('SELECT id FROM contacts WHERE lead_id=?', (lead,)))


def test_same_person_twice_becomes_one_and_fills(db):
    _c(db, 'deep:a', 'Dr. Max Muster', 'CEO_owner', role_text='Geschäftsführer')
    _c(db, 'impressum:b', 'Max Muster', 'CEO_owner', email='m@alpha.example', phone='+49 30 1', phone_type='direct_dial',
       linkedin='https://www.linkedin.com/in/max-muster')
    st = roles.dedupe_contacts(db)
    assert _ids(db) == ['deep:a'] and st['persons_merged'] == 1 and st['rows_deleted'] == 1
    r = dict(db.execute("SELECT * FROM contacts WHERE id='deep:a'").fetchone())
    assert (r['email'], r['phone'], r['phone_type'], r['linkedin']) == ('m@alpha.example', '+49 30 1', 'direct_dial',
                                                                       'https://www.linkedin.com/in/max-muster')
    assert r['quote'] == 'q-deep:a' and r['page_id'] == 'p-deep:a'


def test_different_people_and_short_names_stay(db):
    _c(db, 'a', 'Max Muster', 'CEO_owner')
    _c(db, 'b', 'Anna Muster', 'CEO_owner')
    _c(db, 'c', 'Muster', 'staff')
    _c(db, 'd', 'Muster', 'staff')
    _c(db, 'e', 'M. Muster', 'staff')
    _c(db, 'f', 'M. Muster', 'staff')
    _c(db, 'g', 'Max Muster', 'CEO_owner', lead='L2')          # other lead: not the same person
    roles.dedupe_contacts(db)
    assert _ids(db) == ['a', 'b', 'c', 'd', 'e', 'f'] and _ids(db, 'L2') == ['g']


def test_higher_role_wins(db):
    _c(db, 'a', 'Max Muster', 'staff', email='m@alpha.example')
    _c(db, 'b', 'Max Muster', 'CEO_owner', role_text='Geschäftsführer')
    roles.dedupe_contacts(db)
    r = dict(db.execute('SELECT * FROM contacts').fetchone())
    assert r['id'] == 'b' and r['role'] == 'CEO_owner' and r['email'] == 'm@alpha.example'


def test_mgmt_type_split_kept_null_merges(db):
    _c(db, 'a', 'Max Muster', 'head_of_department', mgmt_type='WEG', role_text='Leiter WEG')
    _c(db, 'b', 'Max Muster', 'head_of_department', mgmt_type='rental', role_text='Leiter Miete')
    _c(db, 'c', 'Max Muster', 'head_of_department', phone='+49 30 2', phone_type='mobile')
    st = roles.dedupe_contacts(db)
    assert len(_ids(db)) == 2 and st['rows_deleted'] == 1
    assert {r[0] for r in db.execute('SELECT mgmt_type FROM contacts')} == {'WEG', 'rental'}


def test_channels_repointed_snapshot_and_idempotent(db):
    _c(db, 'a', 'Max Muster', 'CEO_owner', role_text='Geschäftsführer')
    _c(db, 'b', 'Max Muster', 'staff')
    db.execute("INSERT INTO channels(id,lead_id,kind,value,label,contact_id) VALUES('ch1','L1','phone','+49301','direct','b')")
    db.commit()
    snap = []
    st = roles.dedupe_contacts(db, ['L1'], snapshot=snap)
    assert st['channels_repointed'] == 1
    assert db.execute("SELECT contact_id FROM channels WHERE id='ch1'").fetchone()[0] == 'a'
    assert snap[0]['deleted'][0]['id'] == 'b' and snap[0]['channels_repointed'] == ['ch1']
    assert roles.dedupe_contacts(db)['persons_merged'] == 0


def test_personal_phone_of_other_row_beats_office_phone(db):
    _c(db, 'a', 'Max Muster', 'CEO_owner', role_text='Geschäftsführer', phone='+49 30 1', phone_type='other',
       created_at='2026-01-01')
    _c(db, 'b', 'Max Muster', 'CEO_owner', role_text='Geschäftsführer', phone='+49 30 99', phone_type='direct_dial',
       created_at='2026-02-01')
    roles.dedupe_contacts(db)
    r = db.execute('SELECT id, phone, phone_type FROM contacts').fetchall()
    assert len(r) == 1 and (r[0][1], r[0][2]) == ('+49 30 99', 'direct_dial')
